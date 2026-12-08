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

"""`colab usage` command: display compute unit balance and burn rate."""

from __future__ import annotations

import typer
from typing import Annotated

from better_colab.errors import ExitCode
from better_colab.legacy import (
    emit_error as emit_json_error,
    emit_success as emit_json_success,
    wants_json,
)
from colab_cli.client import ColabRequestError
from colab_cli.consumption import format_consumption_status
from colab_cli.utils import get_status_code


def usage_command(
    output_format: Annotated[
        str,
        typer.Option("--format", help="Output format: text or json"),
    ] = "text",
) -> None:
    """Show Colab compute unit balance and burn rate."""
    from colab_cli.common import state

    json_output = wants_json(output_format)

    try:
        info = state.client.get_consumption_user_info()
    except ColabRequestError as error:
        status_code = get_status_code(error)
        if json_output:
            emit_json_error(
                "AUTHORIZATION_FAILED"
                if status_code in {401, 403}
                else "USAGE_FETCH_FAILED",
                "Failed to fetch Colab compute unit usage",
                exit_code=(
                    ExitCode.AUTH
                    if status_code in {401, 403}
                    else ExitCode.UNAVAILABLE
                ),
                retryable=status_code not in {401, 403},
                suggested_action=(
                    "reauthenticate"
                    if status_code in {401, 403}
                    else "retry_usage"
                ),
                details={"status_code": status_code} if status_code else None,
            )
        typer.echo(
            f"[colab] Failed to fetch compute unit usage (HTTP {status_code or 'error'}).",
            err=True,
        )
        raise typer.Exit(
            code=int(ExitCode.AUTH if status_code in {401, 403} else 1)
        ) from error

    if json_output:
        emit_json_success(
            {
                "paid_compute_units_balance": info.paid_compute_units_balance,
                "consumption_rate_hourly": info.consumption_rate_hourly,
                "assignments_count": info.assignments_count,
            }
        )
        return

    typer.echo(format_consumption_status(info))


def register(app: typer.Typer) -> None:
    app.command(name="usage")(usage_command)
