# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

import abc
import json
import logging
import os
import random
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Dict, List, Optional, Union
from urllib.parse import urljoin, urlparse

import requests
from pydantic import BaseModel, Field, TypeAdapter

from colab_cli.consumption import (
    CcuInfo,
    ConsumptionUserInfo,
    consumption_user_info_from_tunnel,
)
from colab_cli.utils import get_status_code

# Standard Colab Headers
ACCEPT_JSON_HEADER = {"key": "Accept", "value": "application/json"}
COLAB_CLIENT_AGENT_HEADER = {
    "key": "X-Colab-Client-Agent",
    "value": "colab-cli",
}
COLAB_XSRF_TOKEN_HEADER = {"key": "X-Goog-Colab-Token", "value": ""}


@dataclass
class ColabEnvironment(abc.ABC):
    domain: str
    api: str
    public_api: str = "https://colaboratory.googleapis.com"


@dataclass
class Prod(ColabEnvironment):
    domain: str = "https://colab.research.google.com"
    api: str = "https://colab.pa.googleapis.com"
    public_api: str = "https://colaboratory.googleapis.com"


def uuid_to_web_safe_base64(uuid_val: uuid.UUID) -> str:
    uuid_str = str(uuid_val)
    transformed = uuid_str.replace("-", "_")
    padding = "." * (44 - len(uuid_str))
    return transformed + padding


class Accelerator(str, Enum):
    NONE = "NONE"
    G4 = "G4"
    T4 = "T4"
    L4 = "L4"
    A100 = "A100"
    H100 = "H100"
    V5E1 = "V5E1"
    V6E1 = "V6E1"


class Variant(str, Enum):
    DEFAULT = "DEFAULT"
    GPU = "GPU"
    TPU = "TPU"


class AssignmentVariant(int, Enum):
    DEFAULT = 0
    GPU = 1
    TPU = 2


class Shape(int, Enum):
    STANDARD = 0
    HIGH_RAM = 1


# Accelerators that offer a distinct high-RAM shape (shape=hm) on /tun/m/assign;
# all other accelerators only have a single shape and reject shape=hm with HTTP 400.
HIGH_MEM_MACHINES = frozenset({Accelerator.NONE, Accelerator.T4, Accelerator.A100})


def resolve_assign_shape(
    accelerator: Optional[Accelerator],
    *,
    high_mem: bool = False,
) -> Shape:
    """Map CLI intent to the machine shape for /tun/m/assign.

    Returns ``Shape.HIGH_RAM`` when high memory was requested and the
    accelerator supports a choice; otherwise ``Shape.STANDARD``.
    """
    if high_mem and (accelerator is None or accelerator in HIGH_MEM_MACHINES):
        return Shape.HIGH_RAM
    return Shape.STANDARD


def shape_display_label(shape: Union[Shape, str, int, None]) -> str:
    """Human-friendly label for sessions/status output."""
    if shape in (Shape.HIGH_RAM, "HIGH_RAM", 1):
        return "High-RAM"
    return "Standard"


class RuntimeProxyInfo(BaseModel):
    token: str
    token_expires_in_seconds: int = Field(..., alias="tokenExpiresInSeconds")
    url: str

    def expires_at(self) -> datetime:
        """Absolute expiry; call right after receiving the response."""
        return datetime.now(timezone.utc) + timedelta(
            seconds=self.token_expires_in_seconds
        )


class ListedAssignment(BaseModel):
    accelerator: Accelerator
    endpoint: str
    variant: AssignmentVariant
    machine_shape: Shape = Field(..., alias="machineShape")
    runtime_proxy_info: RuntimeProxyInfo = Field(..., alias="runtimeProxyInfo")


class ListedAssignments(BaseModel):
    assignments: List[ListedAssignment]


class PublicVariant(str, Enum):
    VARIANT_UNSPECIFIED = "VARIANT_UNSPECIFIED"
    VARIANT_CPU = "VARIANT_CPU"
    VARIANT_GPU = "VARIANT_GPU"
    VARIANT_TPU = "VARIANT_TPU"


class PublicShape(str, Enum):
    SHAPE_UNSPECIFIED = "SHAPE_UNSPECIFIED"
    SHAPE_STANDARD = "SHAPE_STANDARD"
    SHAPE_HIGHMEM = "SHAPE_HIGHMEM"


class ConnectionInfo(BaseModel):
    expire_time: str = Field(..., alias="expireTime")
    endpoint: Optional[str] = None
    url: str
    token: str


class RuntimeSpecKey(BaseModel):
    variant: PublicVariant
    accelerator: str
    shape: PublicShape


class Runtime(BaseModel):
    name: str
    version: Optional[str] = None
    connection_info: ConnectionInfo = Field(..., alias="connectionInfo")
    runtime_spec: RuntimeSpecKey = Field(..., alias="runtimeSpec")


class ListRuntimesResponse(BaseModel):
    runtimes: Optional[List[Runtime]] = None


class Status(BaseModel):
    code: Optional[int] = None
    message: Optional[str] = None
    details: Optional[List[Dict]] = None


class Operation(BaseModel):
    name: Optional[str] = None
    done: Optional[bool] = None
    metadata: Optional[Dict] = None
    error: Optional[Status] = None
    response: Optional[Dict] = None


class PostAssignmentResponse(BaseModel):
    accelerator: Accelerator
    endpoint: str
    runtime_proxy_info: RuntimeProxyInfo = Field(..., alias="runtimeProxyInfo")
    variant: AssignmentVariant


class GetAssignmentResponse(BaseModel):
    acc: str = Field(..., alias="acc")
    nbh: str = Field(..., alias="nbh")
    token: str = Field(..., alias="token")
    variant: Variant = Field(..., alias="variant")


class GetUnassignRequest(BaseModel):
    token: str


class Assignment(BaseModel):
    endpoint: str
    runtime_proxy_info: RuntimeProxyInfo = Field(..., alias="runtimeProxyInfo")


XSSI_PREFIX = ")]}'\n"
TUN_ENDPOINT = "/tun/m"
ASSIGN_POST_TIMEOUT_SECONDS = 120.0
DEFAULT_ASSIGN_RETRIES = 7
DEFAULT_ASSIGN_RETRY_BACKOFF = 10.0
DEFAULT_ASSIGN_RETRY_MAX_BACKOFF = 60.0


class ColabRequestError(Exception):
    def __init__(self, message, request, response, response_body=None):
        super().__init__(message)
        self.request = request
        self.response = response
        self.response_body = response_body


class TooManyAssignmentsError(Exception):
    pass


class Client:
    def __init__(
        self,
        env: ColabEnvironment,
        session,
        logger=None,
        use_public_api: bool = False,
        settings_store=None,
    ):
        self.colab_domain = env.domain
        self.colab_api_domain = env.api
        self.colab_public_api = env.public_api
        self.session = session
        self.logger = logger or logging.getLogger(__name__)
        self.use_public_api = use_public_api
        self.settings_store = settings_store

    def _auth_error_hint(self, endpoint: str, status_code: int) -> str:
        if status_code not in (401, 403) or self.settings_store is None:
            return ""
        host = urlparse(endpoint).hostname
        settings = self.settings_store.load()
        if host == urlparse(self.colab_public_api).hostname:
            settings.public_api_supported = False
            self.settings_store.save(settings)
            if settings.tunnel_api_supported:
                return " (Public API access denied; pass --no-public-api to use the tunnel API)"
        elif host == urlparse(self.colab_domain).hostname:
            settings.tunnel_api_supported = False
            self.settings_store.save(settings)
            if settings.public_api_supported:
                return " (Tunnel API access denied; pass --public-api to use the Public API)"
        return " (Run 'colab test-public-api' or 'colab whoami' to check auth access)"

    def _strip_xssi_prefix(self, v: str) -> str:
        if not v.startswith(XSSI_PREFIX):
            return v
        return v[len(XSSI_PREFIX) :]

    def _issue_request(
        self,
        endpoint: str,
        method: str = "GET",
        headers: Dict[str, str] = None,
        params: Dict[str, str] = None,
        schema: Optional[BaseModel] = None,
        **kwargs,
    ):
        parsed_endpoint = urlparse(endpoint)
        if parsed_endpoint.hostname in urlparse(self.colab_domain).hostname:
            if params is None:
                params = {}
            params["authuser"] = "0"

        request_headers = headers.copy() if headers else {}
        request_headers[ACCEPT_JSON_HEADER["key"]] = ACCEPT_JSON_HEADER["value"]
        request_headers[COLAB_CLIENT_AGENT_HEADER["key"]] = COLAB_CLIENT_AGENT_HEADER[
            "value"
        ]

        # Slow allocations may outlive AuthorizedSession's default read timeout.
        if "timeout" not in kwargs:
            timeout = os.getenv("COLAB_CLI_REQUEST_TIMEOUT")
            if timeout:
                kwargs["timeout"] = float(timeout)

        # Some Google frontend edges reject body-less POSTs with 411 Length
        # Required even when requests emits Content-Length: 0.
        if method.upper() == "POST" and not any(
            kwargs.get(k) is not None for k in ("data", "json", "files")
        ):
            kwargs["data"] = b"{}"

        self.logger.debug(f"Request: {method} {endpoint}")
        self.logger.debug(f"Params: {params}")

        response = self.session.request(
            method, endpoint, headers=request_headers, params=params, **kwargs
        )

        self.logger.debug(f"Request Headers: {response.request.headers}")
        self.logger.debug(f"Response: {response.status_code} {response.reason}")
        self.logger.debug(f"Response Headers: {response.headers}")
        self.logger.debug(f"Response Body: {response.text}")
        if not response.ok:
            hint = self._auth_error_hint(endpoint, response.status_code)
            raise ColabRequestError(
                f"Failed to issue request {method} {endpoint}: {response.reason}{hint}",
                request=response.request,
                response=response,
                response_body=response.text,
            )

        body = self._strip_xssi_prefix(response.text)
        if not body:
            return
        # Some endpoints return a non-empty body but the caller doesn't care
        # about the response content — skip pydantic validation entirely when
        # no schema was supplied.
        if schema is None:
            return
        return TypeAdapter(schema).validate_python(json.loads(body))

    def get_consumption_user_info(self) -> ConsumptionUserInfo:
        """Fetch account-level CCU balance and usage rate from the session backend."""
        url = urljoin(self.colab_domain, f"{TUN_ENDPOINT}/ccu-info")
        ccu = self._issue_request(url, schema=CcuInfo)
        return consumption_user_info_from_tunnel(ccu)

    def check_api_access(self) -> tuple[bool, bool]:
        try:
            self._list_assignments_public()
            pub_ok = True
        except Exception:
            pub_ok = False
        try:
            self._list_assignments_tunnel()
            tun_ok = True
        except Exception:
            tun_ok = False
        if self.settings_store is not None:
            settings = self.settings_store.load()
            settings.public_api_supported = pub_ok
            settings.tunnel_api_supported = tun_ok
            self.settings_store.save(settings)
        return pub_ok, tun_ok

    def list_assignments(self) -> List[ListedAssignment]:
        if self.use_public_api:
            return self._list_assignments_public()
        return self._list_assignments_tunnel()

    def _list_assignments_tunnel(self) -> List[ListedAssignment]:
        url = urljoin(self.colab_domain, f"{TUN_ENDPOINT}/assignments")
        resp = self._issue_request(url, schema=ListedAssignments)
        return resp.assignments if resp else []

    def _list_assignments_public(self) -> List[ListedAssignment]:
        url = urljoin(self.colab_public_api, "/v1beta/runtimes")
        resp = self._issue_request(url, schema=ListRuntimesResponse)
        if not resp or not resp.runtimes:
            return []

        assignments = []
        for r in resp.runtimes:
            if r.runtime_spec.shape == PublicShape.SHAPE_HIGHMEM:
                mapped_shape = Shape.HIGH_RAM
            else:
                mapped_shape = Shape.STANDARD

            if r.runtime_spec.variant == PublicVariant.VARIANT_GPU:
                mapped_variant = AssignmentVariant.GPU
            elif r.runtime_spec.variant == PublicVariant.VARIANT_TPU:
                mapped_variant = AssignmentVariant.TPU
            else:
                mapped_variant = AssignmentVariant.DEFAULT

            try:
                mapped_accelerator = Accelerator(r.runtime_spec.accelerator)
            except ValueError:
                mapped_accelerator = Accelerator.NONE

            expires_in = 3600
            try:
                dt = datetime.fromisoformat(
                    r.connection_info.expire_time.replace("Z", "+00:00")
                )
                now = datetime.now(timezone.utc)
                expires_in = max(0, int((dt - now).total_seconds()))
            except Exception:
                pass

            proxy_info = RuntimeProxyInfo(
                token=r.connection_info.token,
                tokenExpiresInSeconds=expires_in,
                url=r.connection_info.url,
            )

            assignments.append(
                ListedAssignment(
                    accelerator=mapped_accelerator,
                    endpoint=r.connection_info.endpoint
                    or r.name.removeprefix("runtimes/"),
                    variant=mapped_variant,
                    machineShape=mapped_shape,
                    runtimeProxyInfo=proxy_info,
                )
            )
        return assignments

    def unassign(self, endpoint: str):
        url = urljoin(self.colab_domain, f"{TUN_ENDPOINT}/unassign/{endpoint}")
        resp = self._issue_request(url, schema=GetUnassignRequest)
        headers = {COLAB_XSRF_TOKEN_HEADER["key"]: resp.token}
        return self._issue_request(
            url, method="POST", headers=headers, schema=BaseModel
        )

    def _find_matching_assignment(
        self,
        variant: Optional[Variant] = None,
        accelerator: Optional[Accelerator] = None,
    ) -> Optional[Assignment]:
        """Return an active runtime matching the requested accelerator, if any."""
        try:
            active = self.list_assignments()
        except Exception as err:
            self.logger.debug("Orphan-VM check failed: %s", err)
            return None

        target_acc = accelerator or Accelerator.NONE
        variant_map = {
            Variant.DEFAULT: AssignmentVariant.DEFAULT,
            Variant.GPU: AssignmentVariant.GPU,
            Variant.TPU: AssignmentVariant.TPU,
        }
        target_variant = variant_map.get(variant) if variant is not None else None
        for existing in active:
            if existing.accelerator != target_acc:
                continue
            if target_variant is not None and existing.variant != target_variant:
                continue
            self.logger.warning(
                "Found active %s runtime (%s) after failed assign; attaching instead of retrying.",
                existing.accelerator.value,
                existing.endpoint,
            )
            return Assignment(
                endpoint=existing.endpoint,
                runtimeProxyInfo=existing.runtime_proxy_info,
            )
        return None

    def _sanitize_assign_shape(
        self,
        accelerator: Optional[Accelerator],
        shape: Optional[Shape],
    ) -> Optional[Shape]:
        if (
            shape == Shape.HIGH_RAM
            and accelerator is not None
            and accelerator not in HIGH_MEM_MACHINES
        ):
            self.logger.warning(
                "Stripping shape=hm for single-shape accelerator %s",
                accelerator.value,
            )
            return Shape.STANDARD
        return shape

    def assign(
        self,
        notebook_hash: uuid.UUID,
        variant: Optional[Variant] = None,
        accelerator: Optional[Accelerator] = None,
        shape: Optional[Shape] = None,
    ) -> Union[PostAssignmentResponse, Assignment]:
        shape = self._sanitize_assign_shape(accelerator, shape)

        assignment = self._get_assignment(notebook_hash, variant, accelerator, shape)
        if isinstance(assignment, Assignment):
            return assignment

        retries = max(
            0, int(os.getenv("COLAB_CLI_ASSIGN_RETRIES", str(DEFAULT_ASSIGN_RETRIES)))
        )
        backoff = max(
            0.0,
            float(
                os.getenv("COLAB_CLI_RETRY_BACKOFF", str(DEFAULT_ASSIGN_RETRY_BACKOFF))
            ),
        )
        max_backoff = max(
            backoff,
            float(
                os.getenv(
                    "COLAB_CLI_RETRY_MAX_BACKOFF",
                    str(DEFAULT_ASSIGN_RETRY_MAX_BACKOFF),
                )
            ),
        )
        for attempt in range(retries + 1):
            try:
                res = self._post_assignment(
                    notebook_hash, assignment.token, variant, accelerator, shape
                )
                break
            except (ColabRequestError, requests.exceptions.ReadTimeout) as e:
                status = (
                    get_status_code(e) if isinstance(e, ColabRequestError) else None
                )
                if status == 412:
                    raise TooManyAssignmentsError(str(e))
                retryable = isinstance(
                    e, requests.exceptions.ReadTimeout
                ) or status in (502, 503, 504)
                if not retryable:
                    raise
                recovered = self._find_matching_assignment(variant, accelerator)
                if recovered is not None:
                    return recovered
                if attempt >= retries:
                    raise
                base_delay = min(backoff * (2**attempt), max_backoff)
                delay = base_delay * random.uniform(0.7, 1.0)
                error_desc = (
                    f"HTTP {status}" if status is not None else type(e).__name__
                )
                self.logger.warning(
                    "Assignment request failed (attempt %d/%d, %s); retrying in %.1fs",
                    attempt + 1,
                    retries + 1,
                    error_desc,
                    delay,
                )
                time.sleep(delay)
                # Reconcile an uncertain POST before submitting the same request again.
                assignment = self._get_assignment(
                    notebook_hash, variant, accelerator, shape
                )
                if isinstance(assignment, Assignment):
                    return assignment

        return res

    def _build_assign_url(
        self,
        notebook_hash: uuid.UUID,
        variant: Optional[Variant] = None,
        accelerator: Optional[Accelerator] = None,
        shape: Optional[Shape] = None,
    ) -> str:
        url = urljoin(self.colab_domain, f"{TUN_ENDPOINT}/assign")
        params = {"nbh": uuid_to_web_safe_base64(notebook_hash)}
        if variant:
            params["variant"] = variant.value
        if accelerator:
            params["accelerator"] = accelerator.value
        if self._sanitize_assign_shape(accelerator, shape) == Shape.HIGH_RAM:
            params["shape"] = "hm"

        req = requests.Request("GET", url, params=params)
        prep = req.prepare()
        return prep.url

    def _get_assignment(
        self,
        notebook_hash: uuid.UUID,
        variant: Optional[Variant] = None,
        accelerator: Optional[Accelerator] = None,
        shape: Optional[Shape] = None,
    ) -> Union[GetAssignmentResponse, Assignment]:
        url = self._build_assign_url(notebook_hash, variant, accelerator, shape)
        return self._issue_request(url, schema=Union[GetAssignmentResponse, Assignment])

    def _post_assignment(
        self,
        notebook_hash: uuid.UUID,
        xsrf_token: str,
        variant: Optional[Variant] = None,
        accelerator: Optional[Accelerator] = None,
        shape: Optional[Shape] = None,
    ) -> PostAssignmentResponse:
        url = self._build_assign_url(notebook_hash, variant, accelerator, shape)
        headers = {COLAB_XSRF_TOKEN_HEADER["key"]: xsrf_token}
        timeout_override = os.getenv("COLAB_CLI_REQUEST_TIMEOUT")
        timeout = (
            float(timeout_override) if timeout_override else ASSIGN_POST_TIMEOUT_SECONDS
        )
        return self._issue_request(
            url,
            method="POST",
            headers=headers,
            schema=PostAssignmentResponse,
            timeout=timeout,
        )
