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
from dataclasses import dataclass
from enum import Enum, StrEnum
import json
import logging
import re
from typing import Any
from urllib.parse import urljoin, urlparse, urlsplit, urlunsplit
import uuid

from colab_cli.consumption import (
    CcuInfo,
    ConsumptionUserInfo,
    consumption_user_info_from_tunnel,
)
from colab_cli.utils import get_status_code
from pydantic import BaseModel, Field, TypeAdapter
import requests

# Standard Colab Headers
ACCEPT_JSON_HEADER = {"key": "Accept", "value": "application/json"}
COLAB_CLIENT_AGENT_HEADER = {
    "key": "X-Colab-Client-Agent",
    "value": "colab-cli",
}
COLAB_XSRF_TOKEN_HEADER = {"key": "X-Goog-Colab-Token", "value": ""}
# Marks a request as one that should be resolved through the Colab tunnel
# (Tunnel Frontend). Required by TFE-intercepted paths such as the keep-alive
# ping; without it the front-door rejects the request with HTTP 400.
COLAB_TUNNEL_HEADER = {"key": "X-Colab-Tunnel", "value": "Google"}

# Per-request timeout (seconds) for the keep-alive tunnel ping. TFE records the
# activity as soon as the request arrives, so we do not need to wait long for
# the (often non-responding) VM. A short timeout keeps the keep-alive daemon
# responsive on its 60s cadence.
KEEP_ALIVE_TIMEOUT = 10
DEFAULT_HTTP_TIMEOUT: tuple[float, float] = (15.0, 60.0)


@dataclass
class ColabEnvironment(abc.ABC):
    domain: str
    api: str


@dataclass
class Prod(ColabEnvironment):
    domain: str = "https://colab.research.google.com"
    api: str = "https://colab.pa.googleapis.com"


def uuid_to_web_safe_base64(uuid_val: uuid.UUID) -> str:
    uuid_str = str(uuid_val)
    transformed = uuid_str.replace("-", "_")
    padding = "." * (44 - len(uuid_str))
    return transformed + padding


class Accelerator(StrEnum):
    NONE = "NONE"
    G4 = "G4"
    T4 = "T4"
    L4 = "L4"
    A100 = "A100"
    H100 = "H100"
    V5E1 = "V5E1"
    V6E1 = "V6E1"


class Variant(StrEnum):
    DEFAULT = "DEFAULT"
    GPU = "GPU"
    TPU = "TPU"


class AssignmentVariant(int, Enum):
    DEFAULT = 0
    GPU = 1
    TPU = 2


class Shape(int, Enum):
    STANDARD = 0
    HIGHMEM = 1
    HIGH_RAM = 1


def resolve_assign_shape(
    variant: Variant | None,
    accelerator: Accelerator | None,
    high_mem: bool,
) -> Shape:
    """Resolve the requested machine shape for a Colab assignment.

    Returns ``Shape.HIGHMEM`` when ``high_mem`` is True and ``Shape.STANDARD``
    otherwise. Rejects contradictory variant/accelerator pairs.
    """
    if (
        variant == Variant.DEFAULT
        and accelerator is not None
        and accelerator != Accelerator.NONE
    ):
        raise ValueError(
            f"Accelerator '{accelerator.value}' cannot be combined with DEFAULT variant"
        )
    if high_mem:
        return Shape.HIGHMEM
    return Shape.STANDARD


class RuntimeProxyInfo(BaseModel):
    token: str
    token_expires_in_seconds: int = Field(..., alias="tokenExpiresInSeconds")
    url: str


class RuntimeProxyTokenResponse(BaseModel):
    token: str
    token_expires_in_seconds: int = Field(..., alias="tokenExpiresInSeconds")
    url: str | None = None


class ListedAssignment(BaseModel):
    accelerator: Accelerator
    endpoint: str
    variant: AssignmentVariant
    machine_shape: Shape = Field(..., alias="machineShape")
    runtime_proxy_info: RuntimeProxyInfo = Field(..., alias="runtimeProxyInfo")


class ListedAssignments(BaseModel):
    assignments: list[ListedAssignment]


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
_ENDPOINT_RE = re.compile(r"[A-Za-z0-9_-]{1,256}")


def _validate_endpoint(endpoint: str) -> str:
    if not isinstance(endpoint, str) or not _ENDPOINT_RE.fullmatch(endpoint):
        raise ValueError("Invalid assignment endpoint")
    return endpoint


class ColabRequestError(Exception):
    def __init__(self, message, request, response, response_body=None):
        super().__init__(message)
        self.request = request
        self.response = response
        self.response_body = response_body


class TooManyAssignmentsError(Exception):
    pass


class Client:
    def __init__(self, env: ColabEnvironment, session, logger=None):
        self.colab_domain = env.domain
        self.colab_api_domain = env.api
        self.session = session
        self.logger = logger or logging.getLogger(__name__)

    def _strip_xssi_prefix(self, v: str) -> str:
        if not v.startswith(XSSI_PREFIX):
            return v
        return v[len(XSSI_PREFIX) :]

    def _issue_request(
        self,
        endpoint: str,
        method: str = "GET",
        headers: dict[str, str] | None = None,
        params: dict[str, str] | None = None,
        schema: Any = None,
        **kwargs: Any,
    ) -> Any:
        parsed_endpoint = urlparse(endpoint)
        colab_hostname = urlparse(self.colab_domain).hostname
        if (
            parsed_endpoint.hostname
            and parsed_endpoint.hostname == colab_hostname
        ):
            if params is None:
                params = {}
            params["authuser"] = "0"

        request_headers = headers.copy() if headers else {}
        request_headers[ACCEPT_JSON_HEADER["key"]] = ACCEPT_JSON_HEADER["value"]
        request_headers[COLAB_CLIENT_AGENT_HEADER["key"]] = COLAB_CLIENT_AGENT_HEADER[
            "value"
        ]

        parsed_log_url = urlsplit(endpoint)
        safe_endpoint = urlunsplit(
            (parsed_log_url.scheme, parsed_log_url.netloc, parsed_log_url.path, "", "")
        )
        self.logger.debug(f"Request: {method} {safe_endpoint}")

        # Upstream PR #316: Google's frontend rejects body-less POST requests
        # (e.g. /tun/m/assign, /tun/m/unassign) with HTTP 411 Length Required.
        if (
            method.upper() == "POST"
            and "data" not in kwargs
            and "json" not in kwargs
            and "files" not in kwargs
        ):
            kwargs["json"] = {}

        kwargs.setdefault("timeout", DEFAULT_HTTP_TIMEOUT)
        response = self.session.request(
            method, endpoint, headers=request_headers, params=params, **kwargs
        )

        response_content = getattr(response, "content", None)
        response_size = (
            len(response_content)
            if isinstance(response_content, bytes)
            else len((response.text or "").encode("utf-8"))
        )
        self.logger.debug(
            f"Response: status={response.status_code} "
            f"reason={response.reason} bytes={response_size}"
        )
        if not response.ok:
            raise ColabRequestError(
                f"Failed to issue request {method} {safe_endpoint}: {response.reason}",
                request=response.request,
                response=response,
                response_body=response.text,
            )

        body = self._strip_xssi_prefix(response.text)
        if not body:
            return
        # Some endpoints (e.g. KeepAliveAssignment) return a non-empty body
        # but the caller doesn't care about the response content — skip
        # pydantic validation entirely when no schema was supplied.
        if schema is None:
            return
        return TypeAdapter(schema).validate_python(json.loads(body))

    def list_assignments(self) -> list[ListedAssignment]:
        url = urljoin(self.colab_domain, f"{TUN_ENDPOINT}/assignments")
        assignments = self._issue_request(url, schema=ListedAssignments)
        return assignments.assignments

    def refresh_runtime_proxy_info(self, endpoint: str) -> RuntimeProxyInfo | None:
        """Mint a fresh runtime proxy token (and URL) for an active assignment."""
        endpoint = _validate_endpoint(endpoint)
        url = urljoin(self.colab_domain, f"{TUN_ENDPOINT}/runtime-proxy-token")
        headers = {COLAB_TUNNEL_HEADER["key"]: COLAB_TUNNEL_HEADER["value"]}
        params = {"endpoint": endpoint, "port": "8080"}
        try:
            token_resp = self._issue_request(
                url,
                method="GET",
                headers=headers,
                params=params,
                schema=RuntimeProxyTokenResponse,
            )
        except ColabRequestError as error:
            status = get_status_code(error)
            if status == 404:
                return None
            if status in {400, 405, 501}:
                for item in self.list_assignments():
                    if str(item.endpoint) == endpoint:
                        return item.runtime_proxy_info
                return None
            raise

        if token_resp is None:
            return None
        proxy_url = token_resp.url
        if not proxy_url:
            for item in self.list_assignments():
                if str(item.endpoint) == endpoint:
                    proxy_url = item.runtime_proxy_info.url
                    break
        if not proxy_url:
            return None
        return RuntimeProxyInfo(
            token=token_resp.token,
            tokenExpiresInSeconds=token_resp.token_expires_in_seconds,
            url=proxy_url,
        )

    def unassign(self, endpoint: str):
        endpoint = _validate_endpoint(endpoint)
        url = urljoin(self.colab_domain, f"{TUN_ENDPOINT}/unassign/{endpoint}")
        resp = self._issue_request(url, schema=GetUnassignRequest)
        headers = {COLAB_XSRF_TOKEN_HEADER["key"]: resp.token}
        return self._issue_request(
            url, method="POST", headers=headers, schema=BaseModel
        )

    def get_consumption_user_info(self) -> ConsumptionUserInfo:
        """Fetch compute unit balance, burn rate, and assignment count via TFE."""
        url = urljoin(self.colab_domain, f"{TUN_ENDPOINT}/ccu-info")
        ccu = self._issue_request(url, method="GET", schema=CcuInfo)
        if ccu is None:
            ccu = CcuInfo(
                currentBalance=0.0,
                consumptionRateHourly=0.0,
                assignmentsCount=0,
            )
        return consumption_user_info_from_tunnel(ccu)

    def assign(
        self,
        notebook_hash: uuid.UUID,
        variant: Variant | None = None,
        accelerator: Accelerator | None = None,
        shape: Shape | None = None,
    ) -> PostAssignmentResponse | Assignment:
        assignment = self._get_assignment(
            notebook_hash, variant, accelerator, shape=shape
        )
        if isinstance(assignment, Assignment):
            return assignment

        try:
            res = self._post_assignment(
                notebook_hash,
                assignment.token,
                variant,
                accelerator,
                shape=shape,
            )
        except ColabRequestError as e:
            if get_status_code(e) == 412:
                raise TooManyAssignmentsError(str(e)) from e
            raise e

        return res

    def _build_assign_url(
        self,
        notebook_hash: uuid.UUID,
        variant: Variant | None = None,
        accelerator: Accelerator | None = None,
        shape: Shape | None = None,
    ) -> str:
        url = urljoin(self.colab_domain, f"{TUN_ENDPOINT}/assign")
        params: dict[str, str] = {"nbh": uuid_to_web_safe_base64(notebook_hash)}
        if variant:
            params["variant"] = variant.value
        if accelerator:
            params["accelerator"] = accelerator.value
        if shape is not None and shape != Shape.STANDARD:
            params["shape"] = str(shape.value)

        req = requests.Request("GET", url, params=params)
        prep = req.prepare()
        if prep.url is None:
            raise ValueError("Failed to prepare assignment request URL")
        return prep.url

    def _get_assignment(
        self,
        notebook_hash: uuid.UUID,
        variant: Variant | None = None,
        accelerator: Accelerator | None = None,
        shape: Shape | None = None,
    ) -> GetAssignmentResponse | Assignment:
        url = self._build_assign_url(
            notebook_hash, variant, accelerator, shape=shape
        )
        return self._issue_request(url, schema=GetAssignmentResponse | Assignment)

    def _post_assignment(
        self,
        notebook_hash: uuid.UUID,
        xsrf_token: str,
        variant: Variant | None = None,
        accelerator: Accelerator | None = None,
        shape: Shape | None = None,
    ) -> PostAssignmentResponse:
        url = self._build_assign_url(
            notebook_hash, variant, accelerator, shape=shape
        )
        headers = {COLAB_XSRF_TOKEN_HEADER["key"]: xsrf_token}
        return self._issue_request(
            url, method="POST", headers=headers, schema=PostAssignmentResponse
        )

    def keep_alive_assignment(self, endpoint: str):
        """Refreshes the idle timer for the given assignment endpoint.

        TFE notes the activity as soon as the request arrives, then forwards it
        to the VM, which does not always respond on this path — so the request
        commonly read-times-out even though the keep-alive succeeded. A read
        timeout is therefore treated as success; only an actual HTTP error
        response (4xx/5xx, e.g. 404 for a deleted assignment) is surfaced.
        """
        endpoint = _validate_endpoint(endpoint)
        url = urljoin(self.colab_domain, f"{TUN_ENDPOINT}/{endpoint}/keep-alive/")
        headers = {COLAB_TUNNEL_HEADER["key"]: COLAB_TUNNEL_HEADER["value"]}
        try:
            return self._issue_request(
                url, method="GET", headers=headers, timeout=KEEP_ALIVE_TIMEOUT
            )
        except requests.exceptions.ReadTimeout:
            # The activity was recorded by TFE before the request was forwarded;
            # the VM simply didn't answer in time. This is the normal,
            # successful case for this path.
            return None
