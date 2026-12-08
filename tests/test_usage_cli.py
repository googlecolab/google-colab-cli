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

"""Unit tests for `colab usage` and `better-colab usage`."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import typer
from typer.testing import CliRunner

from better_colab import usage_commands
from better_colab.errors import ExitCode, api_error
from colab_cli.cli import app as colab_app
from colab_cli.client import ColabRequestError
from colab_cli.consumption import ConsumptionUserInfo

runner = CliRunner()


def _make_better_app() -> typer.Typer:
    cli = typer.Typer()

    @cli.callback()
    def _root() -> None:
        pass

    usage_commands.register(cli)
    return cli


# ---------------------------------------------------------------------------
# Legacy `colab usage`
# ---------------------------------------------------------------------------


def test_colab_usage_text_output(mock_common_state):
    mock_common_state.client.get_consumption_user_info.return_value = (
        ConsumptionUserInfo(
            paidComputeUnitsBalance=88.5,
            consumptionRateHourly=1.96,
            assignmentsCount=1,
        )
    )

    result = runner.invoke(colab_app, ["usage"])
    assert result.exit_code == 0, result.output
    assert "88.50" in result.output
    assert "1.96" in result.output
    assert "1" in result.output


def test_colab_usage_json_output(mock_common_state):
    mock_common_state.client.get_consumption_user_info.return_value = (
        ConsumptionUserInfo(
            paidComputeUnitsBalance=12.0,
            consumptionRateHourly=0.0,
            assignmentsCount=0,
        )
    )

    result = runner.invoke(colab_app, ["usage", "--format", "json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["ok"] is True
    assert payload["result"]["paid_compute_units_balance"] == 12.0
    assert payload["result"]["consumption_rate_hourly"] == 0.0
    assert payload["result"]["assignments_count"] == 0


def test_colab_usage_auth_error_json(mock_common_state):
    resp = MagicMock(status_code=401, reason="Unauthorized")
    mock_common_state.client.get_consumption_user_info.side_effect = ColabRequestError(
        "unauthorized", request=MagicMock(), response=resp
    )

    result = runner.invoke(colab_app, ["usage", "--format", "json"])
    assert result.exit_code == int(ExitCode.AUTH)
    payload = json.loads(result.output)
    assert payload["ok"] is False
    assert payload["error"]["code"] == "AUTHORIZATION_FAILED"


def test_colab_usage_invalid_format(mock_common_state):
    result = runner.invoke(colab_app, ["usage", "--format", "yaml"])
    assert result.exit_code == int(ExitCode.USAGE)


# ---------------------------------------------------------------------------
# `better-colab usage [--all] [--format text|json]`
# ---------------------------------------------------------------------------


def test_better_colab_usage_single_text(mocker):
    fake_client = MagicMock()
    fake_client.__enter__.return_value = fake_client
    fake_client.get_usage.return_value = ConsumptionUserInfo(
        paidComputeUnitsBalance=50.0,
        consumptionRateHourly=4.82,
        assignmentsCount=2,
    )
    mocker.patch(
        "better_colab.usage_commands._client_from_cli_state",
        return_value=fake_client,
    )

    cli = _make_better_app()
    result = runner.invoke(cli, ["usage"])
    assert result.exit_code == 0, result.output
    assert "50.00" in result.output
    assert "4.82" in result.output
    fake_client.get_usage.assert_called_once()


def test_better_colab_usage_single_json(mocker):
    fake_client = MagicMock()
    fake_client.__enter__.return_value = fake_client
    fake_client.get_usage.return_value = usage_commands.UsageResult(
        paid_compute_units_balance=25.0,
        consumption_rate_hourly=0.0,
        assignments_count=0,
    )
    mocker.patch(
        "better_colab.usage_commands._client_from_cli_state",
        return_value=fake_client,
    )

    cli = _make_better_app()
    result = runner.invoke(cli, ["usage", "--format", "json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["ok"] is True
    assert payload["result"]["paid_compute_units_balance"] == 25.0
    assert payload["result"]["consumption_rate_hourly"] == 0.0
    assert payload["result"]["assignments_count"] == 0


def test_better_colab_usage_all_text_and_json(mocker):
    fake_client = MagicMock()
    fake_client.__enter__.return_value = fake_client
    fake_client.get_usage_all.return_value = usage_commands.UsageAllResult(
        accounts=[
            usage_commands.AccountUsageEntry(
                account="work",
                ok=True,
                paid_compute_units_balance=100.0,
                consumption_rate_hourly=1.96,
                assignments_count=1,
            ),
            usage_commands.AccountUsageEntry(
                account="personal",
                ok=False,
                error="token expired",
            ),
        ],
        total_balance=100.0,
        total_consumption_rate_hourly=1.96,
        total_assignments_count=1,
    )
    mocker.patch(
        "better_colab.usage_commands._client_from_cli_state",
        return_value=fake_client,
    )

    cli = _make_better_app()
    res_text = runner.invoke(cli, ["usage", "--all"])
    assert res_text.exit_code == 0, res_text.output
    assert "work" in res_text.output
    assert "100.00" in res_text.output
    assert "personal" in res_text.output
    assert "token expired" in res_text.output

    res_json = runner.invoke(cli, ["usage", "--all", "--format", "json"])
    assert res_json.exit_code == 0, res_json.output
    payload = json.loads(res_json.output)
    assert payload["ok"] is True
    assert len(payload["result"]["accounts"]) == 2
    assert payload["result"]["total_balance"] == 100.0


def test_better_colab_usage_all_supports_usage_all_alias(mocker):
    class DuckClient:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def usage_all(self):
            return SimpleNamespace(
                accounts=[
                    SimpleNamespace(
                        account="acct1",
                        ok=True,
                        paid_compute_units_balance=33.0,
                        consumption_rate_hourly=0.0,
                        assignments_count=0,
                        error=None,
                    )
                ],
                total_balance=33.0,
                total_consumption_rate_hourly=0.0,
                total_assignments_count=0,
            )

    mocker.patch(
        "better_colab.usage_commands._client_from_cli_state",
        return_value=DuckClient(),
    )

    cli = _make_better_app()
    res = runner.invoke(cli, ["usage", "--all", "--format", "json"])
    assert res.exit_code == 0, res.output
    payload = json.loads(res.output)
    assert payload["ok"] is True
    assert payload["result"]["accounts"][0]["account"] == "acct1"


def test_better_colab_usage_propagates_better_colab_error(mocker):
    fake_client = MagicMock()
    fake_client.__enter__.return_value = fake_client
    fake_client.get_usage.side_effect = api_error(
        "AUTHORIZATION_FAILED",
        "Credentials expired",
        exit_code=ExitCode.AUTH,
        retryable=False,
        suggested_action="reauthenticate",
    )
    mocker.patch(
        "better_colab.usage_commands._client_from_cli_state",
        return_value=fake_client,
    )

    cli = _make_better_app()
    res = runner.invoke(cli, ["usage", "--format", "json"])
    assert res.exit_code == int(ExitCode.AUTH)
    payload = json.loads(res.output)
    assert payload["ok"] is False
    assert payload["error"]["code"] == "AUTHORIZATION_FAILED"


def test_better_colab_usage_fallback_and_missing_all_support(mocker):
    class MinimalClient:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def _control_client(self):
            ctrl = MagicMock()
            ctrl.get_consumption_user_info.return_value = ConsumptionUserInfo(
                paidComputeUnitsBalance=15.5,
                consumptionRateHourly=1.96,
                assignmentsCount=1,
            )
            return ctrl

    mocker.patch(
        "better_colab.usage_commands._client_from_cli_state",
        return_value=MinimalClient(),
    )

    cli = _make_better_app()
    res = runner.invoke(cli, ["usage", "--format", "json"])
    assert res.exit_code == 0, res.output
    payload = json.loads(res.output)
    assert payload["ok"] is True
    assert payload["result"]["paid_compute_units_balance"] == 15.5

    res_all = runner.invoke(cli, ["usage", "--all", "--format", "json"])
    assert res_all.exit_code == int(ExitCode.UNAVAILABLE)
    payload_all = json.loads(res_all.output)
    assert payload_all["ok"] is False
    assert payload_all["error"]["code"] == "MULTI_ACCOUNT_UNAVAILABLE"

