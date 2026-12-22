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

import json
import uuid
from unittest.mock import MagicMock

import pytest
import requests

from colab_cli.client import (
    ASSIGN_POST_TIMEOUT_SECONDS,
    Accelerator,
    Assignment,
    AssignmentVariant,
    Client,
    ColabRequestError,
    ConnectionInfo,
    GetAssignmentResponse,
    ListedAssignment,
    Operation,
    PostAssignmentResponse,
    Prod,
    Shape,
    Status,
    TooManyAssignmentsError,
    Variant,
    resolve_assign_shape,
)


@pytest.fixture
def mock_session():
    return MagicMock()


@pytest.fixture
def client(mock_session):
    return Client(Prod(), mock_session)


def test_request_timeout_override_and_explicit_precedence(
    client, mock_session, monkeypatch
):
    monkeypatch.setenv("COLAB_CLI_REQUEST_TIMEOUT", "300")
    mock_session.request.return_value.text = ""
    client._issue_request("https://colab.research.google.com/test")
    assert mock_session.request.call_args.kwargs["timeout"] == 300
    client._issue_request("https://colab.research.google.com/test", timeout=12)
    assert mock_session.request.call_args.kwargs["timeout"] == 12


def test_request_default_timeout_is_preserved(client, mock_session, monkeypatch):
    monkeypatch.delenv("COLAB_CLI_REQUEST_TIMEOUT", raising=False)
    mock_session.request.return_value.text = ""
    client._issue_request("https://colab.research.google.com/test")
    assert "timeout" not in mock_session.request.call_args.kwargs


def pending_assignment(token="initial"):
    return GetAssignmentResponse(acc="NONE", nbh="same", token=token, variant="DEFAULT")


def allocated_assignment():
    return Assignment(
        endpoint="recovered",
        runtimeProxyInfo={
            "token": "proxy",
            "tokenExpiresInSeconds": 3600,
            "url": "http://backend",
        },
    )


@pytest.mark.parametrize("status", [None, 502, 503, 504])
def test_assign_recovers_before_another_post(client, mocker, monkeypatch, status):
    monkeypatch.setenv("COLAB_CLI_ASSIGN_RETRIES", "3")
    monkeypatch.setenv("COLAB_CLI_RETRY_BACKOFF", "10")
    recovered = allocated_assignment()
    get = mocker.patch.object(
        client, "_get_assignment", side_effect=[pending_assignment(), recovered]
    )
    mocker.patch.object(client, "list_assignments", return_value=[])
    error = (
        requests.exceptions.ReadTimeout("allocation pending")
        if status is None
        else ColabRequestError(
            "transient", request=None, response=MagicMock(status_code=status)
        )
    )
    post = mocker.patch.object(client, "_post_assignment", side_effect=error)
    mocker.patch("random.uniform", return_value=1.0)
    sleep = mocker.patch("time.sleep")
    notebook = uuid.uuid4()
    assert client.assign(notebook) is recovered
    assert get.call_count == 2
    assert all(call.args[0] == notebook for call in get.call_args_list)
    post.assert_called_once()
    sleep.assert_called_once_with(10.0)


def test_assign_refreshes_token_and_uses_bounded_backoff(client, mocker, monkeypatch):
    monkeypatch.setenv("COLAB_CLI_ASSIGN_RETRIES", "3")
    monkeypatch.setenv("COLAB_CLI_RETRY_BACKOFF", "10")
    mocker.patch.object(
        client,
        "_get_assignment",
        side_effect=[pending_assignment(str(i)) for i in range(4)],
    )
    mocker.patch.object(client, "list_assignments", return_value=[])
    post = mocker.patch.object(
        client,
        "_post_assignment",
        side_effect=requests.exceptions.ReadTimeout("pending"),
    )
    mocker.patch("random.uniform", return_value=1.0)
    sleep = mocker.patch("time.sleep")
    notebook = uuid.uuid4()
    with pytest.raises(requests.exceptions.ReadTimeout):
        client.assign(notebook)
    assert [call.args[:2] for call in post.call_args_list] == [
        (notebook, str(i)) for i in range(4)
    ]
    assert [call.args[0] for call in sleep.call_args_list] == [10.0, 20.0, 40.0]


def test_assign_retries_503_until_success_and_logs(client, mocker, monkeypatch, caplog):
    monkeypatch.delenv("COLAB_CLI_ASSIGN_RETRIES", raising=False)
    monkeypatch.delenv("COLAB_CLI_RETRY_BACKOFF", raising=False)
    mocker.patch.object(
        client,
        "_get_assignment",
        side_effect=[pending_assignment(f"t{i}") for i in range(3)],
    )
    mocker.patch.object(client, "list_assignments", return_value=[])
    err_503 = ColabRequestError(
        "Service Unavailable", request=None, response=MagicMock(status_code=503)
    )
    success = PostAssignmentResponse(
        accelerator="L4",
        endpoint="l4-endpoint",
        variant=1,
        runtimeProxyInfo={
            "token": "proxy",
            "tokenExpiresInSeconds": 3600,
            "url": "http://backend",
        },
    )
    post = mocker.patch.object(
        client, "_post_assignment", side_effect=[err_503, err_503, success]
    )
    mocker.patch("random.uniform", return_value=0.8)
    sleep = mocker.patch("time.sleep")

    with caplog.at_level("WARNING"):
        res = client.assign(
            uuid.uuid4(), variant=Variant.GPU, accelerator=Accelerator.L4
        )

    assert res is success
    assert post.call_count == 3
    assert [call.args[0] for call in sleep.call_args_list] == [8.0, 16.0]
    assert "attempt 1/8" in caplog.text
    assert "HTTP 503" in caplog.text
    assert "8.0s" in caplog.text
    assert "attempt 2/8" in caplog.text
    assert "16.0s" in caplog.text


def test_assign_default_retry_count_and_cap(client, mocker, monkeypatch):
    monkeypatch.delenv("COLAB_CLI_ASSIGN_RETRIES", raising=False)
    monkeypatch.delenv("COLAB_CLI_RETRY_BACKOFF", raising=False)
    monkeypatch.delenv("COLAB_CLI_RETRY_MAX_BACKOFF", raising=False)
    mocker.patch.object(
        client,
        "_get_assignment",
        side_effect=[pending_assignment(str(i)) for i in range(8)],
    )
    mocker.patch.object(client, "list_assignments", return_value=[])
    post = mocker.patch.object(
        client,
        "_post_assignment",
        side_effect=ColabRequestError(
            "Service Unavailable", request=None, response=MagicMock(status_code=503)
        ),
    )
    mocker.patch("random.uniform", return_value=1.0)
    sleep = mocker.patch("time.sleep")

    with pytest.raises(ColabRequestError):
        client.assign(uuid.uuid4(), variant=Variant.GPU, accelerator=Accelerator.L4)

    assert post.call_count == 8
    assert [call.args[0] for call in sleep.call_args_list] == [
        10.0,
        20.0,
        40.0,
        60.0,
        60.0,
        60.0,
        60.0,
    ]


def test_assign_read_timeout_recovers_orphan_vm_without_second_post(
    client, mocker, monkeypatch, caplog
):
    monkeypatch.setenv("COLAB_CLI_ASSIGN_RETRIES", "3")
    mocker.patch.object(client, "_get_assignment", return_value=pending_assignment())
    post = mocker.patch.object(
        client,
        "_post_assignment",
        side_effect=requests.exceptions.ReadTimeout("timed out after 120s"),
    )
    orphan = ListedAssignment(
        accelerator=Accelerator.L4,
        endpoint="orphan-l4-ep",
        variant=AssignmentVariant.GPU,
        machineShape=Shape.STANDARD,
        runtimeProxyInfo={
            "token": "orphan-token",
            "tokenExpiresInSeconds": 3600,
            "url": "http://orphan-backend",
        },
    )
    other = ListedAssignment(
        accelerator=Accelerator.T4,
        endpoint="other-t4-ep",
        variant=AssignmentVariant.GPU,
        machineShape=Shape.STANDARD,
        runtimeProxyInfo={
            "token": "other-token",
            "tokenExpiresInSeconds": 3600,
            "url": "http://other-backend",
        },
    )
    list_mock = mocker.patch.object(
        client, "list_assignments", return_value=[other, orphan]
    )
    sleep = mocker.patch("time.sleep")

    with caplog.at_level("WARNING"):
        res = client.assign(
            uuid.uuid4(), variant=Variant.GPU, accelerator=Accelerator.L4
        )

    assert isinstance(res, Assignment)
    assert res.endpoint == "orphan-l4-ep"
    assert res.runtime_proxy_info.token == "orphan-token"
    post.assert_called_once()
    list_mock.assert_called_once()
    sleep.assert_not_called()
    assert "orphan-l4-ep" in caplog.text


def test_post_assignment_uses_120s_default_timeout(client, mock_session, monkeypatch):
    monkeypatch.delenv("COLAB_CLI_REQUEST_TIMEOUT", raising=False)
    get_resp = MagicMock()
    get_resp.ok = True
    get_resp.text = ")]}'\n" + json.dumps(
        {"acc": "L4", "nbh": "some_nbh", "token": "xsrf_token", "variant": "GPU"}
    )
    post_resp = MagicMock()
    post_resp.ok = True
    post_resp.text = ")]}'\n" + json.dumps(
        {
            "accelerator": "L4",
            "endpoint": "l4_ep",
            "runtimeProxyInfo": {
                "token": "proxy_token",
                "tokenExpiresInSeconds": 3600,
                "url": "http://backend",
            },
            "variant": 1,
        }
    )
    mock_session.request.side_effect = [get_resp, post_resp]

    client.assign(uuid.uuid4(), variant=Variant.GPU, accelerator=Accelerator.L4)

    assert "timeout" not in mock_session.request.call_args_list[0].kwargs
    assert (
        mock_session.request.call_args_list[1].kwargs["timeout"]
        == ASSIGN_POST_TIMEOUT_SECONDS
    )
    assert ASSIGN_POST_TIMEOUT_SECONDS == 120.0


@pytest.mark.parametrize(
    "accelerator", [Accelerator.L4, Accelerator.G4, Accelerator.H100]
)
def test_assign_strips_high_mem_for_single_shape_gpus(
    client, mock_session, caplog, accelerator
):
    get_resp = MagicMock()
    get_resp.ok = True
    get_resp.text = ")]}'\n" + json.dumps(
        {
            "acc": accelerator.value,
            "nbh": "some_nbh",
            "token": "xsrf_token",
            "variant": "GPU",
        }
    )
    post_resp = MagicMock()
    post_resp.ok = True
    post_resp.text = ")]}'\n" + json.dumps(
        {
            "accelerator": accelerator.value,
            "endpoint": "new_ep",
            "runtimeProxyInfo": {
                "token": "proxy_token",
                "tokenExpiresInSeconds": 3600,
                "url": "http://backend",
            },
            "variant": 1,
        }
    )
    mock_session.request.side_effect = [get_resp, post_resp]

    with caplog.at_level("WARNING"):
        client.assign(
            uuid.uuid4(),
            variant=Variant.GPU,
            accelerator=accelerator,
            shape=Shape.HIGH_RAM,
        )

    get_url = mock_session.request.call_args_list[0].args[1]
    post_url = mock_session.request.call_args_list[1].args[1]
    assert "shape=hm" not in get_url
    assert "shape=hm" not in post_url
    assert (
        f"Stripping shape=hm for single-shape accelerator {accelerator.value}"
        in caplog.text
    )


@pytest.mark.parametrize(
    "accelerator", [Accelerator.L4, Accelerator.G4, Accelerator.H100]
)
def test_build_assign_url_strips_high_mem_for_single_shape_gpus(
    client, caplog, accelerator
):
    with caplog.at_level("WARNING"):
        url = client._build_assign_url(
            uuid.uuid4(),
            variant=Variant.GPU,
            accelerator=accelerator,
            shape=Shape.HIGH_RAM,
        )

    assert "shape=hm" not in url
    assert accelerator.value in caplog.text


@pytest.mark.parametrize("status", [400, 401, 403])
def test_assign_does_not_retry_nontransient_errors(client, mocker, status):
    get = mocker.patch.object(
        client, "_get_assignment", return_value=pending_assignment()
    )
    post = mocker.patch.object(
        client,
        "_post_assignment",
        side_effect=ColabRequestError(
            "permanent", request=None, response=MagicMock(status_code=status)
        ),
    )
    sleep = mocker.patch("time.sleep")
    with pytest.raises(ColabRequestError):
        client.assign(uuid.uuid4())
    get.assert_called_once()
    post.assert_called_once()
    sleep.assert_not_called()


def test_assign_succeeds_after_recovery_refreshes_token(client, mocker, monkeypatch):
    monkeypatch.setenv("COLAB_CLI_ASSIGN_RETRIES", "1")
    monkeypatch.setenv("COLAB_CLI_RETRY_BACKOFF", "0")
    get = mocker.patch.object(
        client,
        "_get_assignment",
        side_effect=[pending_assignment("first"), pending_assignment("fresh")],
    )
    result = PostAssignmentResponse(
        accelerator="NONE",
        endpoint="new",
        variant=0,
        runtimeProxyInfo={
            "token": "proxy",
            "tokenExpiresInSeconds": 3600,
            "url": "http://backend",
        },
    )
    post = mocker.patch.object(
        client,
        "_post_assignment",
        side_effect=[requests.exceptions.ReadTimeout("pending"), result],
    )
    mocker.patch("time.sleep")
    notebook = uuid.uuid4()
    assert client.assign(notebook) is result
    assert get.call_count == 2
    assert [call.args[:2] for call in post.call_args_list] == [
        (notebook, "first"),
        (notebook, "fresh"),
    ]


def test_assign_retries_can_be_disabled(client, mocker, monkeypatch):
    monkeypatch.setenv("COLAB_CLI_ASSIGN_RETRIES", "0")
    get = mocker.patch.object(
        client, "_get_assignment", return_value=pending_assignment()
    )
    post = mocker.patch.object(
        client,
        "_post_assignment",
        side_effect=requests.exceptions.ReadTimeout("pending"),
    )
    sleep = mocker.patch("time.sleep")
    with pytest.raises(requests.exceptions.ReadTimeout):
        client.assign(uuid.uuid4())
    get.assert_called_once()
    post.assert_called_once()
    sleep.assert_not_called()


def test_client_assign_new(client, mock_session):
    # Mock _get_assignment (GET)
    get_resp = MagicMock()
    get_resp.ok = True
    get_resp.text = ")]}'\n" + json.dumps(
        {"acc": "NONE", "nbh": "some_nbh", "token": "xsrf_token", "variant": "DEFAULT"}
    )

    # Mock _post_assignment (POST)
    post_resp = MagicMock()
    post_resp.ok = True
    post_resp.text = ")]}'\n" + json.dumps(
        {
            "accelerator": "NONE",
            "endpoint": "new_endpoint",
            "runtimeProxyInfo": {
                "token": "proxy_token",
                "tokenExpiresInSeconds": 3600,
                "url": "http://backend",
            },
            "variant": 0,
        }
    )

    mock_session.request.side_effect = [get_resp, post_resp]

    res = client.assign(uuid.uuid4())

    assert isinstance(res, PostAssignmentResponse)
    assert res.endpoint == "new_endpoint"
    assert res.runtime_proxy_info.token == "proxy_token"

    # Check POST request headers for XSRF token
    assert mock_session.request.call_count == 2
    last_call_args = mock_session.request.call_args_list[1]
    assert last_call_args.kwargs["headers"]["X-Goog-Colab-Token"] == "xsrf_token"
    assert last_call_args.kwargs["data"] == b"{}"


def test_client_assign_412_raises_too_many_assignments(client, mock_session):
    """A 412 on the POST /assign step should surface as
    TooManyAssignmentsError, not the raw ColabRequestError."""
    get_resp = MagicMock()
    get_resp.ok = True
    get_resp.text = ")]}'\n" + json.dumps(
        {"acc": "NONE", "nbh": "some_nbh", "token": "xsrf_token", "variant": "DEFAULT"}
    )

    post_resp = MagicMock()
    post_resp.ok = False
    post_resp.status_code = 412
    post_resp.reason = "Precondition Failed"
    post_resp.text = "Precondition Failed"

    mock_session.request.side_effect = [get_resp, post_resp]

    with pytest.raises(TooManyAssignmentsError):
        client.assign(uuid.uuid4())


def test_client_unassign(client, mock_session):
    # Mock GET for XSRF token
    get_resp = MagicMock()
    get_resp.ok = True
    get_resp.text = ")]}'\n" + json.dumps({"token": "unassign_xsrf_token"})

    # Mock POST for unassign
    post_resp = MagicMock()
    post_resp.ok = True
    post_resp.text = ""  # 204 No Content typically

    mock_session.request.side_effect = [get_resp, post_resp]

    client.unassign("my_endpoint")

    assert mock_session.request.call_count == 2
    last_call_args = mock_session.request.call_args_list[1]
    assert (
        last_call_args.kwargs["headers"]["X-Goog-Colab-Token"] == "unassign_xsrf_token"
    )
    assert last_call_args.kwargs["data"] == b"{}"
    assert "unassign/my_endpoint" in last_call_args.args[1]


def test_post_without_body_defaults_to_minimal_json_body(client, mock_session):
    resp = MagicMock()
    resp.ok = True
    resp.text = ""
    mock_session.request.return_value = resp

    client._issue_request("https://colab.research.google.com/test", method="POST")
    assert mock_session.request.call_args.kwargs["data"] == b"{}"


def test_post_with_explicit_body_is_not_overwritten(client, mock_session):
    resp = MagicMock()
    resp.ok = True
    resp.text = ""
    mock_session.request.return_value = resp

    client._issue_request(
        "https://colab.research.google.com/test", method="POST", json={"k": "v"}
    )
    assert "data" not in mock_session.request.call_args.kwargs
    assert mock_session.request.call_args.kwargs["json"] == {"k": "v"}

    client._issue_request(
        "https://colab.research.google.com/test", method="POST", data=b"raw"
    )
    assert mock_session.request.call_args.kwargs["data"] == b"raw"


def test_get_does_not_attach_default_post_body(client, mock_session):
    resp = MagicMock()
    resp.ok = True
    resp.text = ""
    mock_session.request.return_value = resp

    client._issue_request("https://colab.research.google.com/test", method="GET")
    assert "data" not in mock_session.request.call_args.kwargs


def test_client_assign_existing(client, mock_session):
    # Mock _get_assignment (GET) returning existing Assignment
    get_resp = MagicMock()
    get_resp.ok = True
    get_resp.text = ")]}'\n" + json.dumps(
        {
            "endpoint": "existing_endpoint",
            "runtimeProxyInfo": {
                "token": "existing_token",
                "tokenExpiresInSeconds": 3600,
                "url": "http://existing-backend",
            },
        }
    )

    mock_session.request.return_value = get_resp

    res = client.assign(uuid.uuid4())

    assert isinstance(res, Assignment)
    assert res.endpoint == "existing_endpoint"
    assert mock_session.request.call_count == 1


def test_client_list_assignments(client, mock_session):
    resp = MagicMock()
    resp.ok = True
    resp.text = ")]}'\n" + json.dumps(
        {
            "assignments": [
                {
                    "accelerator": "NONE",
                    "endpoint": "e1",
                    "variant": 0,
                    "machineShape": 0,
                    "runtimeProxyInfo": {
                        "token": "t1",
                        "tokenExpiresInSeconds": 3600,
                        "url": "u1",
                    },
                }
            ]
        }
    )

    mock_session.request.return_value = resp

    res = client.list_assignments()

    assert len(res) == 1
    assert res[0].endpoint == "e1"
    assert "tun/m/assignments" in mock_session.request.call_args.args[1]


def test_public_client_list_assignments(mock_session):
    public_client = Client(Prod(), mock_session, use_public_api=True)
    resp = MagicMock()
    resp.ok = True
    resp.text = json.dumps(
        {
            "runtimes": [
                {
                    "name": "runtimes/r1",
                    "connectionInfo": {
                        "expireTime": "2026-09-24T19:00:00Z",
                        "endpoint": "e1",
                        "url": "u1",
                        "token": "t1",
                    },
                    "runtimeSpec": {
                        "variant": "VARIANT_CPU",
                        "accelerator": "NONE",
                        "shape": "SHAPE_STANDARD",
                    },
                }
            ]
        }
    )

    mock_session.request.return_value = resp

    res = public_client.list_assignments()

    assert len(res) == 1
    assert res[0].endpoint == "e1"
    assert "/v1beta/runtimes" in mock_session.request.call_args.args[1]


def test_client_assign_url_includes_shape_hm(client, mock_session):
    get_resp = MagicMock()
    get_resp.ok = True
    get_resp.text = ")]}'\n" + json.dumps(
        {"acc": "NONE", "nbh": "some_nbh", "token": "xsrf_token", "variant": "DEFAULT"}
    )
    post_resp = MagicMock()
    post_resp.ok = True
    post_resp.text = ")]}'\n" + json.dumps(
        {
            "accelerator": "A100",
            "endpoint": "new_endpoint",
            "runtimeProxyInfo": {
                "token": "proxy_token",
                "tokenExpiresInSeconds": 3600,
                "url": "http://backend",
            },
            "variant": 1,
        }
    )
    mock_session.request.side_effect = [get_resp, post_resp]

    client.assign(
        uuid.uuid4(),
        variant=Variant.GPU,
        accelerator=Accelerator.A100,
        shape=Shape.HIGH_RAM,
    )

    get_url = mock_session.request.call_args_list[0].args[1]
    assert "shape=hm" in get_url
    post_url = mock_session.request.call_args_list[1].args[1]
    assert "shape=hm" in post_url


@pytest.mark.parametrize("shape", [None, Shape.STANDARD])
def test_client_assign_url_omits_shape_for_standard(client, mock_session, shape):
    get_resp = MagicMock()
    get_resp.ok = True
    get_resp.text = ")]}'\n" + json.dumps(
        {"acc": "NONE", "nbh": "some_nbh", "token": "xsrf_token", "variant": "DEFAULT"}
    )
    post_resp = MagicMock()
    post_resp.ok = True
    post_resp.text = ")]}'\n" + json.dumps(
        {
            "accelerator": "NONE",
            "endpoint": "new_endpoint",
            "runtimeProxyInfo": {
                "token": "proxy_token",
                "tokenExpiresInSeconds": 3600,
                "url": "http://backend",
            },
            "variant": 0,
        }
    )
    mock_session.request.side_effect = [get_resp, post_resp]

    client.assign(uuid.uuid4(), shape=shape)

    get_url = mock_session.request.call_args_list[0].args[1]
    assert "shape=" not in get_url
    post_url = mock_session.request.call_args_list[1].args[1]
    assert "shape=" not in post_url


@pytest.mark.parametrize(
    "accelerator,high_mem,expected",
    [
        (Accelerator.T4, True, Shape.HIGH_RAM),
        (Accelerator.A100, True, Shape.HIGH_RAM),
        (Accelerator.NONE, True, Shape.HIGH_RAM),
        (Accelerator.L4, True, Shape.STANDARD),
        (Accelerator.V5E1, True, Shape.STANDARD),
        (Accelerator.V6E1, True, Shape.STANDARD),
        (Accelerator.T4, False, Shape.STANDARD),
    ],
)
def test_resolve_assign_shape(accelerator, high_mem, expected):
    assert resolve_assign_shape(accelerator, high_mem=high_mem) == expected


def test_public_models_connection_info_and_operation():
    info = ConnectionInfo(
        expireTime="2026-09-24T19:00:00Z", url="https://u1", token="t1"
    )
    assert info.endpoint is None

    op = Operation(
        name="operations/op1",
        done=True,
        error=Status(
            code=9, message="quota exceeded", details=[{"reason": "NO_RUNTIMES"}]
        ),
    )
    assert op.name == "operations/op1"
    assert op.done is True
    assert op.error.code == 9
    assert op.error.details[0]["reason"] == "NO_RUNTIMES"


def test_check_api_access_caches_results(tmp_path, mock_session):
    from colab_cli.state import SettingsStore

    store = SettingsStore(str(tmp_path / "settings.json"))
    c = Client(Prod(), mock_session, settings_store=store)

    pub_resp = MagicMock(ok=False, status_code=403, reason="Forbidden", text="denied")
    tun_resp = MagicMock(ok=True, text=")]}'\n" + json.dumps({"assignments": []}))
    mock_session.request.side_effect = [pub_resp, tun_resp]

    pub_ok, tun_ok = c.check_api_access()

    assert pub_ok is False
    assert tun_ok is True
    saved = store.load()
    assert saved.public_api_supported is False
    assert saved.tunnel_api_supported is True


def test_issue_request_auth_error_uses_cached_support_for_hint(tmp_path, mock_session):
    from colab_cli.state import Settings, SettingsStore

    store = SettingsStore(str(tmp_path / "settings.json"))
    store.save(Settings(public_api_supported=True, tunnel_api_supported=True))
    c = Client(Prod(), mock_session, settings_store=store)

    resp = MagicMock(ok=False, status_code=403, reason="Forbidden", text="denied")
    mock_session.request.return_value = resp

    with pytest.raises(ColabRequestError) as exc:
        c._issue_request("https://colaboratory.googleapis.com/v1beta/runtimes")

    assert "--no-public-api" in str(exc.value)
    assert store.load().public_api_supported is False

    store.save(Settings(public_api_supported=True, tunnel_api_supported=True))
    with pytest.raises(ColabRequestError) as exc2:
        c._issue_request("https://colab.research.google.com/tun/m/assignments")

    assert "--public-api" in str(exc2.value)
    assert store.load().tunnel_api_supported is False


def test_requests_supports_socks5_proxy_adapter():
    adapter = requests.adapters.HTTPAdapter()
    manager = adapter.proxy_manager_for("socks5://127.0.0.1:1080")
    assert manager is not None
