"""Agent-facing compute unit usage command (`better-colab usage`)."""

from __future__ import annotations

from typing import Any, ClassVar

import typer
from pydantic import BaseModel
from typing import Annotated

from better_colab.commands import _emit_json_operation
from better_colab.durable_commands import _client_from_cli_state
from better_colab.errors import BetterColabError, ExitCode, api_error
from better_colab.models import PublicModel
from colab_cli.consumption import ConsumptionUserInfo, format_consumption_status


class UsageResult(PublicModel):
    """Single-account compute unit balance and burn rate."""

    wire_mandatory: ClassVar[tuple[str, ...]] = (
        "paid_compute_units_balance",
        "consumption_rate_hourly",
        "assignments_count",
    )

    paid_compute_units_balance: float
    consumption_rate_hourly: float
    assignments_count: int
    account: str | None = None
    estimated_hours_remaining: float | None = None


class AccountUsageEntry(PublicModel):
    """One account's usage result in a multi-account query."""

    wire_mandatory: ClassVar[tuple[str, ...]] = ("account", "ok")

    account: str
    ok: bool = True
    paid_compute_units_balance: float | None = None
    consumption_rate_hourly: float | None = None
    assignments_count: int | None = None
    error: str | None = None


class UsageAllResult(PublicModel):
    """Aggregated compute unit usage across configured accounts."""

    wire_mandatory: ClassVar[tuple[str, ...]] = (
        "accounts",
        "total_balance",
        "total_consumption_rate_hourly",
        "total_assignments_count",
    )

    accounts: list[AccountUsageEntry]
    total_balance: float = 0.0
    total_consumption_rate_hourly: float = 0.0
    total_assignments_count: int = 0


def _read_attr(obj: Any, *names: str, default: Any = None) -> Any:
    for name in names:
        if isinstance(obj, dict) and name in obj:
            return obj[name]
        if hasattr(obj, name):
            return getattr(obj, name)
    return default


def _normalize_single_usage(raw: Any) -> UsageResult:
    if isinstance(raw, UsageResult):
        return raw
    if isinstance(raw, PublicModel):
        data = raw.model_dump()
        return _normalize_single_usage(data)
    if isinstance(raw, BaseModel):
        data = raw.model_dump()
        return _normalize_single_usage(data)

    balance = float(
        _read_attr(raw, "paid_compute_units_balance", "current_balance", "balance", default=0.0)
    )
    rate = float(
        _read_attr(raw, "consumption_rate_hourly", "rate_hourly", default=0.0)
    )
    assignments = int(_read_attr(raw, "assignments_count", default=0))
    account = _read_attr(raw, "account", default=None)
    estimated = _read_attr(raw, "estimated_hours_remaining", default=None)
    if estimated is None and rate > 0 and balance > 0:
        estimated = round(balance / rate, 2)
    return UsageResult(
        paid_compute_units_balance=balance,
        consumption_rate_hourly=rate,
        assignments_count=assignments,
        account=str(account) if account is not None else None,
        estimated_hours_remaining=float(estimated) if estimated is not None else None,
    )


def _normalize_all_usage(raw: Any) -> UsageAllResult:
    if isinstance(raw, UsageAllResult):
        return raw
    raw_accounts = _read_attr(raw, "accounts", default=[]) or []
    entries: list[AccountUsageEntry] = []
    total_balance = 0.0
    total_rate = 0.0
    total_assignments = 0

    for item in raw_accounts:
        if isinstance(item, AccountUsageEntry):
            entry = item
        else:
            ok_val = bool(_read_attr(item, "ok", default=True))
            bal = _read_attr(item, "paid_compute_units_balance", "current_balance", default=None)
            rate = _read_attr(item, "consumption_rate_hourly", default=None)
            count = _read_attr(item, "assignments_count", default=None)
            err = _read_attr(item, "error", default=None)
            entry = AccountUsageEntry(
                account=str(_read_attr(item, "account", "name", default="default")),
                ok=ok_val,
                paid_compute_units_balance=float(bal) if bal is not None else None,
                consumption_rate_hourly=float(rate) if rate is not None else None,
                assignments_count=int(count) if count is not None else None,
                error=str(err) if err is not None else None,
            )
        entries.append(entry)
        if entry.ok:
            total_balance += entry.paid_compute_units_balance or 0.0
            total_rate += entry.consumption_rate_hourly or 0.0
            total_assignments += entry.assignments_count or 0

    explicit_balance = _read_attr(raw, "total_balance", default=None)
    explicit_rate = _read_attr(raw, "total_consumption_rate_hourly", default=None)
    explicit_assignments = _read_attr(raw, "total_assignments_count", default=None)
    return UsageAllResult(
        accounts=entries,
        total_balance=(
            float(explicit_balance)
            if explicit_balance is not None
            else round(total_balance, 4)
        ),
        total_consumption_rate_hourly=(
            float(explicit_rate)
            if explicit_rate is not None
            else round(total_rate, 4)
        ),
        total_assignments_count=(
            int(explicit_assignments)
            if explicit_assignments is not None
            else total_assignments
        ),
    )


def _render_usage(result: UsageResult | UsageAllResult) -> None:
    if isinstance(result, UsageAllResult):
        if not result.accounts:
            typer.echo("No configured accounts.")
            return
        for entry in result.accounts:
            if entry.ok:
                bal = entry.paid_compute_units_balance or 0.0
                rate = entry.consumption_rate_hourly or 0.0
                count = entry.assignments_count or 0
                typer.echo(
                    f"[{entry.account}] {bal:.2f} CCU | {rate:.2f} CCU/hr | "
                    f"{count} assignment(s)"
                )
            else:
                typer.echo(f"[{entry.account}] ERROR: {entry.error or 'unavailable'}")
        typer.echo(
            f"Total: {result.total_balance:.2f} CCU | "
            f"{result.total_consumption_rate_hourly:.2f} CCU/hr | "
            f"{result.total_assignments_count} assignment(s)"
        )
        return

    info = ConsumptionUserInfo(
        paidComputeUnitsBalance=result.paid_compute_units_balance,
        consumptionRateHourly=result.consumption_rate_hourly,
        assignmentsCount=result.assignments_count,
    )
    if result.account:
        typer.echo(f"Account: {result.account}")
    typer.echo(format_consumption_status(info))


def _fetch_usage(*, all_accounts: bool) -> UsageResult | UsageAllResult:
    with _client_from_cli_state() as client:
        if all_accounts:
            if hasattr(client, "get_usage_all"):
                return _normalize_all_usage(client.get_usage_all())
            if hasattr(client, "usage_all"):
                return _normalize_all_usage(client.usage_all())
            raise api_error(
                "MULTI_ACCOUNT_UNAVAILABLE",
                "Multi-account usage is not supported by this client",
                exit_code=ExitCode.UNAVAILABLE,
                retryable=False,
                suggested_action="run_usage_without_all",
            )

        if hasattr(client, "get_usage"):
            return _normalize_single_usage(client.get_usage())
        if hasattr(client, "usage"):
            return _normalize_single_usage(client.usage())
        info = client._control_client().get_consumption_user_info()
        return _normalize_single_usage(info)


def usage_command(
    all_accounts: Annotated[
        bool,
        typer.Option("--all", help="Show compute unit usage across all accounts"),
    ] = False,
    output_format: Annotated[
        str,
        typer.Option("--format", help="Output format: text or json"),
    ] = "text",
) -> None:
    """Show Colab compute unit balance and burn rate."""
    normalized = output_format.lower()
    if normalized == "json":
        _emit_json_operation(lambda: _fetch_usage(all_accounts=all_accounts))
        return
    if normalized != "text":
        typer.echo("format must be 'text' or 'json'", err=True)
        raise typer.Exit(code=int(ExitCode.USAGE))
    try:
        result = _fetch_usage(all_accounts=all_accounts)
    except BetterColabError as error:
        typer.echo(error.error.message, err=True)
        raise typer.Exit(code=int(error.exit_code)) from error
    _render_usage(result)


def register(app: typer.Typer) -> None:
    app.command(name="usage")(usage_command)
