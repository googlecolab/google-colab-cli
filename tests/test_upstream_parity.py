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

"""Unit tests for upstream parity features:
- HTTP 411 empty-POST fix (PR #316)
- GET /tun/m/ccu-info & consumption models
- --high-mem / Shape assignment support (PR #345)
- Strict GPU/TPU validation (fixing legacy A100/V6E1 silent fallback)
"""

from __future__ import annotations

import json
import uuid
from unittest.mock import MagicMock

import pytest
from typer.testing import CliRunner

from colab_cli.cli import app
from colab_cli.client import (
    Accelerator,
    Client,
    PostAssignmentResponse,
    Prod,
    Shape,
    Variant,
    resolve_assign_shape,
)
from colab_cli.consumption import (
    ESTIMATED_CCU_PER_HOUR,
    CcuInfo,
    ConsumptionUserInfo,
    consumption_user_info_from_tunnel,
    estimate_ccu_per_hour,
    format_consumption_status,
)

runner = CliRunner()


# ---------------------------------------------------------------------------
# 1. HTTP 411 empty-POST fix (PR #316)
# ---------------------------------------------------------------------------


def test_post_without_body_defaults_to_empty_json():
    """Body-less POSTs must send json={} so Google's frontend never returns 411."""
    session = MagicMock()
    resp = MagicMock()
    resp.ok = True
    resp.status_code = 200
    resp.reason = "OK"
    resp.text = ""
    resp.content = b""
    session.request.return_value = resp

    client = Client(Prod(), session)
    client._issue_request("https://colab.research.google.com/tun/m/assign", method="POST")

    call = session.request.call_args
    assert call.args[0] == "POST"
    assert call.kwargs["json"] == {}


def test_post_with_explicit_data_preserves_data_and_does_not_inject_json():
    session = MagicMock()
    resp = MagicMock()
    resp.ok = True
    resp.status_code = 200
    resp.reason = "OK"
    resp.text = ""
    resp.content = b""
    session.request.return_value = resp

    client = Client(Prod(), session)
    client._issue_request(
        "https://colab.research.google.com/tun/m/assign",
        method="POST",
        data="raw-body",
    )

    call = session.request.call_args
    assert call.kwargs["data"] == "raw-body"
    assert "json" not in call.kwargs


def test_post_with_explicit_files_does_not_inject_json():
    session = MagicMock()
    resp = MagicMock()
    resp.ok = True
    resp.status_code = 200
    resp.reason = "OK"
    resp.text = ""
    resp.content = b""
    session.request.return_value = resp

    client = Client(Prod(), session)
    client._issue_request(
        "https://colab.research.google.com/tun/m/upload",
        method="POST",
        files={"file": ("a.txt", b"hello")},
    )

    call = session.request.call_args
    assert "files" in call.kwargs
    assert "json" not in call.kwargs


def test_assign_and_unassign_posts_include_json_body():
    session = MagicMock()
    get_assign = MagicMock(
        ok=True,
        status_code=200,
        reason="OK",
        text=")]}'\n"
        + json.dumps(
            {
                "acc": "NONE",
                "nbh": "nbh1",
                "token": "xsrf1",
                "variant": "DEFAULT",
            }
        ),
    )
    post_assign = MagicMock(
        ok=True,
        status_code=200,
        reason="OK",
        text=")]}'\n"
        + json.dumps(
            {
                "accelerator": "NONE",
                "endpoint": "m-s-ep1",
                "runtimeProxyInfo": {
                    "token": "tok1",
                    "tokenExpiresInSeconds": 3600,
                    "url": "https://8080-m-s-ep1.prod.colab.dev",
                },
                "variant": 0,
            }
        ),
    )
    get_unassign = MagicMock(
        ok=True,
        status_code=200,
        reason="OK",
        text=")]}'\n" + json.dumps({"token": "xsrf2"}),
    )
    post_unassign = MagicMock(ok=True, status_code=204, reason="No Content", text="")
    session.request.side_effect = [get_assign, post_assign, get_unassign, post_unassign]

    client = Client(Prod(), session)
    client.assign(uuid.uuid4())
    client.unassign("m-s-ep1")

    assert session.request.call_args_list[0].args[0] == "GET"
    assert "json" not in session.request.call_args_list[0].kwargs
    assert session.request.call_args_list[1].args[0] == "POST"
    assert session.request.call_args_list[1].kwargs["json"] == {}
    assert session.request.call_args_list[3].args[0] == "POST"
    assert session.request.call_args_list[3].kwargs["json"] == {}


# ---------------------------------------------------------------------------
# 2. Consumption models & GET /tun/m/ccu-info
# ---------------------------------------------------------------------------


def test_ccu_info_parses_aliases_and_ignores_extra_fields():
    ccu = CcuInfo.model_validate(
        {
            "currentBalance": 42.5,
            "consumptionRateHourly": 1.96,
            "assignmentsCount": 2,
            "eligibleGpus": ["T4", "L4"],
            "unknownFutureField": {"nested": True},
        }
    )
    assert ccu.current_balance == pytest.approx(42.5)
    assert ccu.consumption_rate_hourly == pytest.approx(1.96)
    assert ccu.assignments_count == 2

    info = consumption_user_info_from_tunnel(ccu)
    assert isinstance(info, ConsumptionUserInfo)
    assert info.paid_compute_units_balance == pytest.approx(42.5)
    assert info.consumption_rate_hourly == pytest.approx(1.96)
    assert info.assignments_count == 2


def test_ccu_info_handles_proto3_omitted_zero_fields():
    ccu = CcuInfo.model_validate({})
    assert ccu.current_balance == 0.0
    assert ccu.consumption_rate_hourly == 0.0
    assert ccu.assignments_count == 0


def test_format_consumption_status():
    info = ConsumptionUserInfo(
        paidComputeUnitsBalance=100.0,
        consumptionRateHourly=2.0,
        assignmentsCount=1,
    )
    rendered = format_consumption_status(info)
    assert "100.00" in rendered
    assert "2.00" in rendered
    assert "1" in rendered
    assert "50.0h" in rendered

    idle = ConsumptionUserInfo(
        paidComputeUnitsBalance=10.0,
        consumptionRateHourly=0.0,
        assignmentsCount=0,
    )
    rendered_idle = format_consumption_status(idle)
    assert "10.00" in rendered_idle
    assert "0.00" in rendered_idle
    assert "Estimated remaining" not in rendered_idle


def test_estimate_ccu_per_hour():
    assert ESTIMATED_CCU_PER_HOUR["CPU"] == 0.0
    assert ESTIMATED_CCU_PER_HOUR["T4"] > 0
    assert ESTIMATED_CCU_PER_HOUR["A100"] > ESTIMATED_CCU_PER_HOUR["T4"]
    assert estimate_ccu_per_hour("cpu") == 0.0
    assert estimate_ccu_per_hour("NONE") == 0.0
    assert estimate_ccu_per_hour("t4") == pytest.approx(ESTIMATED_CCU_PER_HOUR["T4"])
    assert estimate_ccu_per_hour("T4", high_mem=True) > ESTIMATED_CCU_PER_HOUR["T4"]
    assert estimate_ccu_per_hour("CPU", high_mem=True) > 0.0
    assert estimate_ccu_per_hour("H100", high_mem=True) == pytest.approx(
        ESTIMATED_CCU_PER_HOUR["H100"]
    )
    assert estimate_ccu_per_hour("UNKNOWN_GPU") is None


def test_client_get_consumption_user_info():
    session = MagicMock()
    resp = MagicMock()
    resp.ok = True
    resp.status_code = 200
    resp.reason = "OK"
    resp.text = ")]}'\n" + json.dumps(
        {
            "currentBalance": 75.25,
            "consumptionRateHourly": 4.82,
            "assignmentsCount": 1,
            "extra": "ignored",
        }
    )
    resp.content = resp.text.encode()
    session.request.return_value = resp

    client = Client(Prod(), session)
    info = client.get_consumption_user_info()

    assert isinstance(info, ConsumptionUserInfo)
    assert info.paid_compute_units_balance == pytest.approx(75.25)
    assert info.consumption_rate_hourly == pytest.approx(4.82)
    assert info.assignments_count == 1

    call = session.request.call_args
    assert call.args[0] == "GET"
    assert call.args[1] == "https://colab.research.google.com/tun/m/ccu-info"
    assert call.kwargs["params"]["authuser"] == "0"


# ---------------------------------------------------------------------------
# 3. --high-mem / Shape support (PR #345)
# ---------------------------------------------------------------------------


def test_shape_enum_supports_both_highmem_and_high_ram_aliases():
    assert Shape.STANDARD == 0
    assert Shape.HIGHMEM == 1
    assert Shape.HIGH_RAM == 1
    assert Shape.HIGHMEM is Shape.HIGH_RAM


def test_resolve_assign_shape():
    assert resolve_assign_shape(Variant.DEFAULT, Accelerator.NONE, False) is Shape.STANDARD
    assert resolve_assign_shape(Variant.DEFAULT, Accelerator.NONE, True) is Shape.HIGHMEM
    assert resolve_assign_shape(Variant.GPU, Accelerator.T4, True) is Shape.HIGHMEM
    assert resolve_assign_shape(Variant.GPU, Accelerator.G4, True) is Shape.HIGHMEM
    assert resolve_assign_shape(Variant.GPU, Accelerator.H100, False) is Shape.STANDARD
    assert resolve_assign_shape(Variant.TPU, Accelerator.V5E1, True) is Shape.HIGHMEM
    assert resolve_assign_shape(None, None, True) is Shape.HIGHMEM
    with pytest.raises(ValueError):
        resolve_assign_shape(Variant.DEFAULT, Accelerator.T4, True)


def test_client_assign_passes_shape_param_only_for_highmem():
    session = MagicMock()
    get_resp = MagicMock(
        ok=True,
        status_code=200,
        reason="OK",
        text=")]}'\n"
        + json.dumps(
            {"acc": "T4", "nbh": "nbh", "token": "xsrf", "variant": "GPU"}
        ),
    )
    post_resp = MagicMock(
        ok=True,
        status_code=200,
        reason="OK",
        text=")]}'\n"
        + json.dumps(
            {
                "accelerator": "T4",
                "endpoint": "m-s-hm",
                "runtimeProxyInfo": {
                    "token": "tok",
                    "tokenExpiresInSeconds": 3600,
                    "url": "https://8080-m-s-hm.prod.colab.dev",
                },
                "variant": 1,
            }
        ),
    )
    session.request.side_effect = [get_resp, post_resp]

    client = Client(Prod(), session)
    client.assign(
        uuid.uuid4(),
        variant=Variant.GPU,
        accelerator=Accelerator.T4,
        shape=Shape.HIGHMEM,
    )

    get_url = session.request.call_args_list[0].args[1]
    post_url = session.request.call_args_list[1].args[1]
    assert "shape=1" in get_url
    assert "shape=1" in post_url

    # Standard shape omits the shape query parameter
    session.reset_mock()
    session.request.side_effect = [get_resp, post_resp]
    client.assign(
        uuid.uuid4(),
        variant=Variant.GPU,
        accelerator=Accelerator.T4,
        shape=Shape.STANDARD,
    )
    assert "shape=" not in session.request.call_args_list[0].args[1]
    assert "shape=" not in session.request.call_args_list[1].args[1]


def test_cli_new_high_mem_passes_shape(mock_common_state):
    mock_res = MagicMock()
    mock_res.__class__ = PostAssignmentResponse
    mock_res.runtime_proxy_info.token = "t1"
    mock_res.runtime_proxy_info.url = "u1"
    mock_res.endpoint = "e1"
    mock_common_state.client.assign.return_value = mock_res

    result = runner.invoke(app, ["new", "-s", "hm-sess", "--gpu", "T4", "--high-mem"])
    assert result.exit_code == 0, result.output
    _, kwargs = mock_common_state.client.assign.call_args
    assert kwargs["shape"] is Shape.HIGHMEM
    assert kwargs["accelerator"] is Accelerator.T4


def test_cli_run_high_mem_passes_shape(mock_common_state, mocker, tmp_path):
    script = tmp_path / "hi.py"
    script.write_text("print('hi')\n")
    mock_res = MagicMock()
    mock_res.__class__ = PostAssignmentResponse
    mock_res.runtime_proxy_info.token = "t1"
    mock_res.runtime_proxy_info.url = "u1"
    mock_res.endpoint = "e1"
    mock_common_state.client.assign.return_value = mock_res
    mocker.patch("colab_cli.commands.run.spawn_keep_alive", return_value=123)
    runtime_cls = mocker.patch("colab_cli.commands.run.ColabRuntime")
    runtime_cls.return_value.execute_code.return_value = []

    result = runner.invoke(app, ["run", "--gpu", "L4", "--high-mem", str(script)])
    assert result.exit_code == 0, result.output
    _, kwargs = mock_common_state.client.assign.call_args
    assert kwargs["shape"] is Shape.HIGHMEM
    assert kwargs["accelerator"] is Accelerator.L4


# ---------------------------------------------------------------------------
# 4. Strict GPU / TPU validation (no silent A100 / V6E1 fallback)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_gpu", ["a1000", "V100", "rtx4090", "typo"])
def test_cli_new_rejects_unknown_gpu_without_allocating(mock_common_state, bad_gpu):
    result = runner.invoke(app, ["new", "--gpu", bad_gpu])
    assert result.exit_code == 2
    assert bad_gpu in result.output
    assert "T4" in result.output and "A100" in result.output
    mock_common_state.client.assign.assert_not_called()


def test_cli_new_rejects_unknown_gpu_json_format(mock_common_state):
    result = runner.invoke(app, ["new", "--gpu", "BOGUS", "--format", "json"])
    assert result.exit_code == 2
    payload = json.loads(result.output)
    assert payload["ok"] is False
    assert payload["error"]["code"] == "INVALID_GPU"
    mock_common_state.client.assign.assert_not_called()


@pytest.mark.parametrize("bad_tpu", ["v3", "v4", "tpu-v9"])
def test_cli_new_rejects_unknown_tpu_without_allocating(mock_common_state, bad_tpu):
    result = runner.invoke(app, ["new", "--tpu", bad_tpu])
    assert result.exit_code == 2
    assert bad_tpu in result.output
    assert "V5E1" in result.output and "V6E1" in result.output
    mock_common_state.client.assign.assert_not_called()


def test_cli_new_rejects_both_gpu_and_tpu(mock_common_state):
    result = runner.invoke(app, ["new", "--gpu", "T4", "--tpu", "v5e1"])
    assert result.exit_code == 2
    mock_common_state.client.assign.assert_not_called()


def test_cli_run_rejects_unknown_gpu_without_allocating(mock_common_state, tmp_path):
    script = tmp_path / "script.py"
    script.write_text("print(1)\n")
    result = runner.invoke(app, ["run", "--gpu", "RTX9090", str(script)])
    assert result.exit_code == 2
    assert "RTX9090" in result.output
    mock_common_state.client.assign.assert_not_called()


def test_cli_run_rejects_unknown_tpu_without_allocating(mock_common_state, tmp_path):
    script = tmp_path / "script.py"
    script.write_text("print(1)\n")
    result = runner.invoke(app, ["run", "--tpu", "v2-8", str(script)])
    assert result.exit_code == 2
    assert "v2-8" in result.output
    mock_common_state.client.assign.assert_not_called()
