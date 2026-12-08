"""Cost guards, hardware tier ceilings, fail-closed balance checks, and dry-run plans."""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping, Sequence
from typing import Any, ClassVar

from pydantic import Field, ValidationError, field_validator

from better_colab.errors import BetterColabError, ExitCode, api_error
from better_colab.models import PublicModel

# Hardware tier ordering (paid TPU tiers share ranks with comparable GPUs and are
# excluded from the free-tier allowlist).
TIER_RANKS: dict[str, int] = {
    "cpu": 0,
    "t4": 1,
    "l4": 2,
    "v5e1": 2,
    "a100": 3,
    "g4": 4,
    "v6e1": 4,
    "h100": 5,
}

SUPPORTED_TIERS: frozenset[str] = frozenset(TIER_RANKS)
FREE_TIER_HARDWARE: frozenset[str] = frozenset({"cpu", "t4"})

# Indicative standard-memory compute-unit consumption rates (CCU / hour).
ESTIMATED_CCU_PER_HOUR: dict[str, float] = {
    "cpu": 0.07,
    "t4": 1.96,
    "l4": 4.82,
    "v5e1": 3.55,
    "a100": 11.77,
    "g4": 14.0,
    "v6e1": 8.0,
    "h100": 19.0,
}

_HIGH_MEM_CCU_SURCHARGE: float = 0.28

_BALANCE_KEYS: tuple[str, ...] = (
    "current_balance",
    "balance",
    "compute_units_balance",
    "paid_compute_units_balance",
    "remaining_balance",
)

_CONSUMPTION_RATE_KEYS: tuple[str, ...] = (
    "consumption_rate_hourly",
    "consumption_rate",
    "hourly_rate",
    "ccu_rate_hourly",
    "consumption_rate_per_hour",
)


def normalize_hardware_tier(hardware: str | None) -> str:
    """Normalize a Colab hardware name (CPU/NONE/GPU/TPU) to a canonical lowercase tier."""
    if hardware is None:
        return "cpu"
    if not isinstance(hardware, str):
        raise api_error(
            "INVALID_HARDWARE_TIER",
            "Hardware tier must be a string",
            exit_code=ExitCode.USAGE,
            retryable=False,
            suggested_action="choose_supported_hardware_tier",
        )
    normalized = hardware.strip().lower()
    if normalized in {"", "none", "cpu"}:
        return "cpu"
    if normalized not in TIER_RANKS:
        raise api_error(
            "INVALID_HARDWARE_TIER",
            f"Unsupported hardware tier: {hardware}",
            exit_code=ExitCode.USAGE,
            retryable=False,
            suggested_action="choose_supported_hardware_tier",
            details={"supported_tiers": sorted(TIER_RANKS)},
        )
    return normalized


def estimate_ccu_per_hour(hardware: str, *, high_mem: bool = False) -> float | None:
    """Return an approximate hourly compute-unit burn rate for a hardware tier."""
    tier = normalize_hardware_tier(hardware)
    base = ESTIMATED_CCU_PER_HOUR.get(tier)
    if base is None:
        return None
    if high_mem:
        return round(base + _HIGH_MEM_CCU_SURCHARGE, 2)
    return base


def _coerce_finite_float(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if not math.isfinite(number):
        return None
    return number


def _extract_usage_metrics(payload: Any) -> tuple[float | None, float | None]:
    """Extract (current_balance, consumption_rate_hourly) from a usage dict or object."""
    if payload is None:
        return None, None

    def _lookup(keys: tuple[str, ...]) -> float | None:
        for key in keys:
            raw: Any = None
            if isinstance(payload, Mapping):
                if key in payload:
                    raw = payload[key]
            elif hasattr(payload, key):
                raw = getattr(payload, key)
            if raw is not None:
                return _coerce_finite_float(raw)
        return None

    return _lookup(_BALANCE_KEYS), _lookup(_CONSUMPTION_RATE_KEYS)


class CostGuardPolicy(PublicModel):
    """Declarative budget and hardware guardrails applied before VM allocation."""

    free_only: bool = False
    max_tier: str | None = None
    min_balance: float | None = None

    @field_validator("free_only", mode="before")
    @classmethod
    def _validate_free_only(cls, value: Any) -> bool:
        if not isinstance(value, bool):
            raise ValueError("free_only must be a boolean")
        return value

    @field_validator("max_tier", mode="before")
    @classmethod
    def _validate_max_tier(cls, value: Any) -> str | None:
        if value is None:
            return None
        if not isinstance(value, str):
            raise ValueError("max_tier must be a supported tier name")
        normalized = value.strip().lower()
        if not normalized or normalized not in TIER_RANKS:
            raise ValueError(
                f"Unsupported max_tier '{value}'; supported: {', '.join(sorted(TIER_RANKS))}"
            )
        return normalized

    @field_validator("min_balance", mode="before")
    @classmethod
    def _validate_min_balance(cls, value: Any) -> float | None:
        if value is None:
            return None
        coerced = _coerce_finite_float(value)
        if coerced is None or coerced < 0.0:
            raise ValueError("min_balance must be a finite number >= 0")
        return coerced


class CostGuardEvaluation(PublicModel):
    """Result of evaluating a cost guard policy for a requested runtime."""

    wire_mandatory: ClassVar[tuple[str, ...]] = ("allowed", "requested_hardware")

    allowed: bool
    requested_hardware: str
    estimated_ccu_per_hour: float | None = None
    current_balance: float | None = None
    consumption_rate_hourly: float | None = None
    reason: str | None = None


class SessionEnsureDryRunResult(PublicModel):
    """Non-allocating preview of a session ensure request and cost guard evaluation."""

    wire_mandatory: ClassVar[tuple[str, ...]] = (
        "dry_run",
        "will_allocate",
        "reusing_session",
        "cost_guard_passed",
    )

    dry_run: bool = True
    session: str
    will_allocate: bool
    reusing_session: bool
    existing_endpoint: str | None = None
    existing_hardware: str | None = None
    requested_hardware: str
    candidate_hardware: list[str] = Field(default_factory=list)
    high_mem: bool = False
    estimated_ccu_per_hour: float | None = None
    current_balance: float | None = None
    consumption_rate_hourly: float | None = None
    cost_guard_passed: bool = True
    cost_guard_reason: str | None = None
    warnings: list[str] = Field(default_factory=list)


class ExecutionStartDryRunResult(PublicModel):
    """Non-executing preview of a remote execution request."""

    wire_mandatory: ClassVar[tuple[str, ...]] = (
        "dry_run",
        "would_queue",
        "idempotency_conflict",
    )

    dry_run: bool = True
    session: str
    would_queue: bool
    source_sha256: str
    source_bytes: int
    idempotency_key: str | None = None
    existing_execution_id: str | None = None
    idempotency_conflict: bool = False
    secrets_requested: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


def validate_cost_guard_policy(
    policy: CostGuardPolicy | None = None,
    *,
    free_only: bool = False,
    max_tier: str | None = None,
    min_balance: float | None = None,
) -> CostGuardPolicy:
    """Validate and construct a canonical CostGuardPolicy, raising typed USAGE errors."""
    if policy is not None:
        if not isinstance(policy, CostGuardPolicy):
            raise api_error(
                "INVALID_COST_GUARD_POLICY",
                "policy must be a CostGuardPolicy instance",
                exit_code=ExitCode.USAGE,
                retryable=False,
                suggested_action="provide_valid_cost_guard_policy",
            )
        return policy
    try:
        return CostGuardPolicy(
            free_only=free_only,
            max_tier=max_tier,
            min_balance=min_balance,
        )
    except ValidationError as exc:
        first_msg = exc.errors()[0].get("msg", "Invalid cost guard policy")
        raise api_error(
            "INVALID_COST_GUARD_POLICY",
            f"Invalid cost guard policy: {first_msg}",
            exit_code=ExitCode.USAGE,
            retryable=False,
            suggested_action="provide_valid_cost_guard_policy",
        ) from None


def enforce_cost_guard(
    policy: CostGuardPolicy,
    *,
    hardware: str,
    high_mem: bool = False,
    usage_fetcher: Callable[[], Any] | None = None,
) -> CostGuardEvaluation:
    """Enforce free_only, max_tier, and fail-closed min_balance checks."""
    validated_policy = validate_cost_guard_policy(policy)
    tier = normalize_hardware_tier(hardware)
    estimated_ccu = estimate_ccu_per_hour(tier, high_mem=high_mem)

    if validated_policy.free_only:
        if tier not in FREE_TIER_HARDWARE:
            raise api_error(
                "COST_GUARD_REJECTED",
                (
                    f"Hardware tier '{tier}' is blocked by free_only policy "
                    f"(allowed: {', '.join(sorted(FREE_TIER_HARDWARE))})"
                ),
                exit_code=ExitCode.USAGE,
                retryable=False,
                suggested_action="choose_allowed_hardware_or_relax_guard",
                details={
                    "guard": "free_only",
                    "requested_hardware": tier,
                    "allowed_hardware": sorted(FREE_TIER_HARDWARE),
                },
            )
        if high_mem:
            raise api_error(
                "COST_GUARD_REJECTED",
                "High-memory runtime (high_mem=True) is blocked by free_only policy",
                exit_code=ExitCode.USAGE,
                retryable=False,
                suggested_action="choose_allowed_hardware_or_relax_guard",
                details={
                    "guard": "free_only",
                    "requested_hardware": tier,
                    "high_mem": True,
                },
            )

    if validated_policy.max_tier is not None:
        requested_rank = TIER_RANKS[tier]
        max_rank = TIER_RANKS[validated_policy.max_tier]
        if requested_rank > max_rank:
            raise api_error(
                "COST_GUARD_REJECTED",
                (
                    f"Hardware tier '{tier}' (rank {requested_rank}) exceeds "
                    f"max_tier '{validated_policy.max_tier}' (rank {max_rank})"
                ),
                exit_code=ExitCode.USAGE,
                retryable=False,
                suggested_action="choose_allowed_hardware_or_relax_guard",
                details={
                    "guard": "max_tier",
                    "requested_hardware": tier,
                    "requested_rank": requested_rank,
                    "max_tier": validated_policy.max_tier,
                    "max_rank": max_rank,
                },
            )

    current_balance: float | None = None
    consumption_rate: float | None = None

    if validated_policy.min_balance is not None:
        if usage_fetcher is None:
            raise api_error(
                "USAGE_UNKNOWN",
                "Cannot verify compute unit balance: usage_fetcher is unavailable",
                exit_code=ExitCode.UNAVAILABLE,
                retryable=True,
                suggested_action="verify_usage_before_allocating",
                details={"min_balance": validated_policy.min_balance},
            )
        try:
            usage_payload = usage_fetcher()
        except Exception as exc:
            # Never include raw exception text in errors (may contain transport metadata).
            raise api_error(
                "USAGE_UNKNOWN",
                "Failed to fetch compute unit balance; allocation blocked (fail-closed)",
                exit_code=ExitCode.UNAVAILABLE,
                retryable=True,
                suggested_action="verify_usage_before_allocating",
                details={
                    "min_balance": validated_policy.min_balance,
                    "error_type": type(exc).__name__,
                },
            ) from None

        current_balance, consumption_rate = _extract_usage_metrics(usage_payload)
        if current_balance is None:
            raise api_error(
                "USAGE_UNKNOWN",
                "Compute unit balance is missing from usage response; allocation blocked (fail-closed)",
                exit_code=ExitCode.UNAVAILABLE,
                retryable=True,
                suggested_action="verify_usage_before_allocating",
                details={"min_balance": validated_policy.min_balance},
            )
        if current_balance < validated_policy.min_balance:
            raise api_error(
                "BALANCE_BELOW_FLOOR",
                (
                    f"Compute unit balance {current_balance:.2f} is below "
                    f"min_balance {validated_policy.min_balance:.2f}"
                ),
                exit_code=ExitCode.CONFLICT,
                retryable=False,
                suggested_action="top_up_or_lower_min_balance",
                details={
                    "current_balance": current_balance,
                    "min_balance": validated_policy.min_balance,
                    "requested_hardware": tier,
                },
            )

    return CostGuardEvaluation(
        allowed=True,
        requested_hardware=tier,
        estimated_ccu_per_hour=estimated_ccu,
        current_balance=current_balance,
        consumption_rate_hourly=consumption_rate,
        reason=None,
    )


def build_ensure_dry_run_plan(
    *,
    session: str,
    requested_hardware: str,
    candidate_hardware: Sequence[str] | None = None,
    high_mem: bool = False,
    existing_endpoint: str | None = None,
    existing_hardware: str | None = None,
    policy: CostGuardPolicy | None = None,
    usage_fetcher: Callable[[], Any] | None = None,
) -> SessionEnsureDryRunResult:
    """Compute a dry-run session ensure plan without allocating any VM."""
    tier = normalize_hardware_tier(requested_hardware)
    normalized_candidates = (
        [normalize_hardware_tier(item) for item in candidate_hardware]
        if candidate_hardware is not None and len(candidate_hardware) > 0
        else [tier]
    )
    normalized_existing_hw = (
        normalize_hardware_tier(existing_hardware)
        if existing_hardware is not None
        else None
    )
    reusing_session = existing_endpoint is not None
    effective_policy = validate_cost_guard_policy(policy) if policy is not None else CostGuardPolicy()

    warnings: list[str] = []
    usage_payload: Any = None
    usage_error: Exception | None = None
    current_balance: float | None = None
    consumption_rate: float | None = None

    if usage_fetcher is not None:
        try:
            usage_payload = usage_fetcher()
            current_balance, consumption_rate = _extract_usage_metrics(usage_payload)
            if current_balance is None:
                warnings.append("Compute unit balance was absent from usage response")
        except Exception as exc:
            usage_error = exc
            warnings.append(f"Unable to fetch compute unit usage ({type(exc).__name__})")

    def _cached_usage_fetcher() -> Any:
        if usage_error is not None:
            raise usage_error
        return usage_payload

    cost_guard_passed = True
    cost_guard_reason: str | None = None
    estimated_ccu = estimate_ccu_per_hour(tier, high_mem=high_mem)

    try:
        evaluation = enforce_cost_guard(
            effective_policy,
            hardware=tier,
            high_mem=high_mem,
            usage_fetcher=_cached_usage_fetcher if usage_fetcher is not None else None,
        )
        estimated_ccu = evaluation.estimated_ccu_per_hour
        if evaluation.current_balance is not None:
            current_balance = evaluation.current_balance
        if evaluation.consumption_rate_hourly is not None:
            consumption_rate = evaluation.consumption_rate_hourly
    except BetterColabError as error:
        cost_guard_passed = False
        cost_guard_reason = error.error.message

    if (
        reusing_session
        and normalized_existing_hw is not None
        and normalized_existing_hw not in normalized_candidates
    ):
        warnings.append(
            f"Existing session '{session}' uses '{normalized_existing_hw}', "
            f"which does not match requested candidates {normalized_candidates}"
        )

    will_allocate = (not reusing_session) and cost_guard_passed

    return SessionEnsureDryRunResult(
        dry_run=True,
        session=session,
        will_allocate=will_allocate,
        reusing_session=reusing_session,
        existing_endpoint=existing_endpoint,
        existing_hardware=normalized_existing_hw,
        requested_hardware=tier,
        candidate_hardware=normalized_candidates,
        high_mem=high_mem,
        estimated_ccu_per_hour=estimated_ccu,
        current_balance=current_balance,
        consumption_rate_hourly=consumption_rate,
        cost_guard_passed=cost_guard_passed,
        cost_guard_reason=cost_guard_reason,
        warnings=warnings,
    )
