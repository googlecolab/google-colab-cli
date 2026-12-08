"""Tests for cost guard policies, fail-closed balance enforcement, and dry-run plans."""

from __future__ import annotations

from dataclasses import dataclass

import pytest
from pydantic import ValidationError

from better_colab.cost_guards import (
    ESTIMATED_CCU_PER_HOUR,
    FREE_TIER_HARDWARE,
    TIER_RANKS,
    CostGuardEvaluation,
    CostGuardPolicy,
    ExecutionStartDryRunResult,
    SessionEnsureDryRunResult,
    build_ensure_dry_run_plan,
    enforce_cost_guard,
    validate_cost_guard_policy,
)
from better_colab.errors import BetterColabError, ExitCode


@dataclass
class _FakeUsage:
    current_balance: float | None
    consumption_rate_hourly: float | None = 1.96


def test_tier_ordering_and_free_allowlist() -> None:
    assert TIER_RANKS["cpu"] < TIER_RANKS["t4"]
    assert TIER_RANKS["t4"] < TIER_RANKS["l4"]
    assert TIER_RANKS["l4"] < TIER_RANKS["a100"]
    assert TIER_RANKS["a100"] < TIER_RANKS["g4"]
    assert TIER_RANKS["g4"] < TIER_RANKS["h100"]
    assert TIER_RANKS["v5e1"] == 2
    assert TIER_RANKS["v6e1"] == 4
    assert set(FREE_TIER_HARDWARE) == {"cpu", "t4"}
    assert "t4" in ESTIMATED_CCU_PER_HOUR


def test_validate_cost_guard_policy_accepts_valid_inputs() -> None:
    policy = validate_cost_guard_policy(
        free_only=True,
        max_tier="L4",
        min_balance=12.5,
    )
    assert policy == CostGuardPolicy(
        free_only=True,
        max_tier="l4",
        min_balance=12.5,
    )

    zero_floor = validate_cost_guard_policy(min_balance=0.0)
    assert zero_floor.min_balance == 0.0

    passthrough = validate_cost_guard_policy(policy)
    assert passthrough == policy


@pytest.mark.parametrize("bad_tier", ["", "v100", "rtx4090", "tpu"])
def test_validate_cost_guard_policy_rejects_unknown_tier(bad_tier: str) -> None:
    with pytest.raises(BetterColabError) as exc_info:
        validate_cost_guard_policy(max_tier=bad_tier)
    assert exc_info.value.exit_code == ExitCode.USAGE
    assert exc_info.value.error.code == "INVALID_COST_GUARD_POLICY"


@pytest.mark.parametrize(
    "bad_balance",
    [-0.01, -10.0, float("nan"), float("inf"), float("-inf"), True],
)
def test_validate_cost_guard_policy_rejects_invalid_min_balance(
    bad_balance: object,
) -> None:
    with pytest.raises(BetterColabError) as exc_info:
        validate_cost_guard_policy(min_balance=bad_balance)  # type: ignore[arg-type]
    assert exc_info.value.exit_code == ExitCode.USAGE
    assert exc_info.value.error.code == "INVALID_COST_GUARD_POLICY"


def test_cost_guard_policy_model_forbids_extra_and_is_frozen() -> None:
    with pytest.raises(ValidationError):
        CostGuardPolicy(unknown_field=1)  # type: ignore[call-arg]
    policy = CostGuardPolicy(free_only=True)
    with pytest.raises(ValidationError):
        policy.free_only = False


@pytest.mark.parametrize("hardware", ["cpu", "CPU", "NONE", "t4", "T4"])
def test_free_only_allows_cpu_and_t4_standard_mem(hardware: str) -> None:
    policy = CostGuardPolicy(free_only=True)
    result = enforce_cost_guard(policy, hardware=hardware, high_mem=False)
    assert isinstance(result, CostGuardEvaluation)
    assert result.allowed is True
    assert result.requested_hardware in {"cpu", "t4"}


@pytest.mark.parametrize("hardware", ["l4", "a100", "g4", "h100", "v5e1", "v6e1"])
def test_free_only_rejects_paid_gpu_and_tpu_tiers(hardware: str) -> None:
    policy = CostGuardPolicy(free_only=True)
    with pytest.raises(BetterColabError) as exc_info:
        enforce_cost_guard(policy, hardware=hardware)
    err = exc_info.value
    assert err.exit_code == ExitCode.USAGE
    assert err.error.code == "COST_GUARD_REJECTED"
    assert err.error.retryable is False
    assert err.error.suggested_action == "choose_allowed_hardware_or_relax_guard"


def test_free_only_rejects_high_mem_even_on_cpu_or_t4() -> None:
    policy = CostGuardPolicy(free_only=True)
    for hw in ("cpu", "t4"):
        with pytest.raises(BetterColabError) as exc_info:
            enforce_cost_guard(policy, hardware=hw, high_mem=True)
        assert exc_info.value.exit_code == ExitCode.USAGE
        assert exc_info.value.error.code == "COST_GUARD_REJECTED"


def test_max_tier_allows_equal_or_lower_and_rejects_higher() -> None:
    policy = CostGuardPolicy(max_tier="l4")
    for allowed_hw in ("cpu", "t4", "l4", "v5e1"):
        res = enforce_cost_guard(policy, hardware=allowed_hw)
        assert res.allowed is True

    for blocked_hw in ("a100", "g4", "v6e1", "h100"):
        with pytest.raises(BetterColabError) as exc_info:
            enforce_cost_guard(policy, hardware=blocked_hw)
        assert exc_info.value.exit_code == ExitCode.USAGE
        assert exc_info.value.error.code == "COST_GUARD_REJECTED"


def test_min_balance_fail_closed_when_usage_fetcher_missing() -> None:
    policy = CostGuardPolicy(min_balance=10.0)
    with pytest.raises(BetterColabError) as exc_info:
        enforce_cost_guard(policy, hardware="t4", usage_fetcher=None)
    err = exc_info.value
    assert err.exit_code == ExitCode.UNAVAILABLE
    assert err.error.code == "USAGE_UNKNOWN"
    assert err.error.retryable is True
    assert err.error.suggested_action == "verify_usage_before_allocating"


def test_min_balance_fail_closed_when_usage_fetcher_raises_and_no_secret_leaked() -> None:
    canary = "ya29.SUPER_SECRET_BEARER_CANARY_999"

    def _boom() -> dict[str, object]:
        raise RuntimeError(f"HTTP 500 Authorization: Bearer {canary}")

    policy = CostGuardPolicy(min_balance=5.0)
    with pytest.raises(BetterColabError) as exc_info:
        enforce_cost_guard(policy, hardware="a100", usage_fetcher=_boom)
    err = exc_info.value
    assert err.exit_code == ExitCode.UNAVAILABLE
    assert err.error.code == "USAGE_UNKNOWN"
    assert err.error.retryable is True
    assert canary not in err.error.message
    assert canary not in str(err.error.details)


@pytest.mark.parametrize(
    "payload",
    [
        None,
        {},
        {"current_balance": None},
        {"current_balance": "not-a-number"},
        {"current_balance": float("nan")},
        {"current_balance": True},
        _FakeUsage(current_balance=None),
    ],
)
def test_min_balance_fail_closed_when_balance_missing_or_invalid(
    payload: object,
) -> None:
    policy = CostGuardPolicy(min_balance=0.0)
    with pytest.raises(BetterColabError) as exc_info:
        enforce_cost_guard(policy, hardware="t4", usage_fetcher=lambda: payload)
    assert exc_info.value.exit_code == ExitCode.UNAVAILABLE
    assert exc_info.value.error.code == "USAGE_UNKNOWN"
    assert exc_info.value.error.retryable is True


def test_min_balance_rejects_below_floor_and_allows_at_or_above() -> None:
    policy = CostGuardPolicy(min_balance=25.0)

    with pytest.raises(BetterColabError) as exc_info:
        enforce_cost_guard(
            policy,
            hardware="a100",
            usage_fetcher=lambda: {
                "current_balance": 24.99,
                "consumption_rate_hourly": 11.77,
            },
        )
    err = exc_info.value
    assert err.exit_code == ExitCode.CONFLICT
    assert err.error.code == "BALANCE_BELOW_FLOOR"
    assert err.error.retryable is False
    assert err.error.suggested_action == "top_up_or_lower_min_balance"
    assert err.error.details is not None
    assert err.error.details["current_balance"] == 24.99
    assert err.error.details["min_balance"] == 25.0

    ok = enforce_cost_guard(
        policy,
        hardware="a100",
        usage_fetcher=lambda: _FakeUsage(
            current_balance=25.0, consumption_rate_hourly=11.77
        ),
    )
    assert ok.allowed is True
    assert ok.current_balance == 25.0
    assert ok.consumption_rate_hourly == 11.77


def test_enforce_cost_guard_skips_usage_fetcher_when_min_balance_not_set() -> None:
    called = False

    def _fetcher() -> dict[str, float]:
        nonlocal called
        called = True
        return {"current_balance": 100.0}

    result = enforce_cost_guard(
        CostGuardPolicy(max_tier="a100"),
        hardware="l4",
        usage_fetcher=_fetcher,
    )
    assert result.allowed is True
    assert called is False


def test_build_ensure_dry_run_plan_allocating_vs_reusing_and_guard_failure() -> None:
    # Fresh allocation passing guard
    plan = build_ensure_dry_run_plan(
        session="train",
        requested_hardware="A100",
        candidate_hardware=["A100", "L4"],
        high_mem=True,
        policy=CostGuardPolicy(max_tier="a100", min_balance=20.0),
        usage_fetcher=lambda: {
            "current_balance": 85.0,
            "consumption_rate_hourly": 11.77,
        },
    )
    assert isinstance(plan, SessionEnsureDryRunResult)
    assert plan.dry_run is True
    assert plan.will_allocate is True
    assert plan.reusing_session is False
    assert plan.cost_guard_passed is True
    assert plan.current_balance == 85.0
    assert plan.consumption_rate_hourly == 11.77
    assert plan.candidate_hardware == ["a100", "l4"]
    wire = plan.to_wire()
    for mandatory in ("dry_run", "will_allocate", "reusing_session", "cost_guard_passed"):
        assert mandatory in wire

    # Reusing existing session
    reused = build_ensure_dry_run_plan(
        session="train",
        requested_hardware="t4",
        existing_endpoint="m-s-abc123",
        existing_hardware="T4",
        policy=CostGuardPolicy(free_only=True),
    )
    assert reused.reusing_session is True
    assert reused.will_allocate is False
    assert reused.cost_guard_passed is True
    assert reused.existing_endpoint == "m-s-abc123"
    assert reused.existing_hardware == "t4"

    # Guard failure reflected without raising
    rejected = build_ensure_dry_run_plan(
        session="train",
        requested_hardware="h100",
        policy=CostGuardPolicy(free_only=True),
    )
    assert rejected.cost_guard_passed is False
    assert rejected.will_allocate is False
    assert rejected.cost_guard_reason is not None

    # Usage unavailable warning when min_balance is NOT set
    warned = build_ensure_dry_run_plan(
        session="train",
        requested_hardware="t4",
        policy=CostGuardPolicy(),
        usage_fetcher=lambda: (_ for _ in ()).throw(RuntimeError("network down")),
    )
    assert warned.cost_guard_passed is True
    assert warned.will_allocate is True
    assert warned.current_balance is None
    assert len(warned.warnings) == 1

    # Usage unavailable fails cost guard when min_balance IS set
    fail_closed = build_ensure_dry_run_plan(
        session="train",
        requested_hardware="t4",
        policy=CostGuardPolicy(min_balance=10.0),
        usage_fetcher=lambda: (_ for _ in ()).throw(RuntimeError("network down")),
    )
    assert fail_closed.cost_guard_passed is False
    assert fail_closed.will_allocate is False
    assert fail_closed.cost_guard_reason is not None


def test_execution_start_dry_run_result_wire_mandatory_and_secret_names_only() -> None:
    res = ExecutionStartDryRunResult(
        session="s1",
        would_queue=True,
        source_sha256="abc123",
        source_bytes=42,
        idempotency_key="key-1",
        secrets_requested=["HF_TOKEN", "WANDB_API_KEY"],
    )
    wire = res.to_wire()
    assert wire["dry_run"] is True
    assert wire["would_queue"] is True
    assert wire["idempotency_conflict"] is False
    assert wire["secrets_requested"] == ["HF_TOKEN", "WANDB_API_KEY"]
