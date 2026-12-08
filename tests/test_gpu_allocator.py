"""Tests for smart GPU allocator: candidate parsing, error classification, pruning, backoff, VRAM probe."""

from __future__ import annotations

import contextlib
import io
import subprocess
from unittest.mock import MagicMock

import pytest
from pydantic import ValidationError

from better_colab.errors import BetterColabError, ExitCode, api_error
from better_colab.gpu_allocator import (
    AllocationFailureKind,
    AllocationOutcome,
    AllocationPolicy,
    allocate_with_policy,
    build_vram_probe_source,
    classify_allocation_error,
    parse_gpu_candidates,
    parse_vram_probe_mb,
)
from better_colab.models import SessionSummary


def _summary(hw: str = "A100", ep: str = "m-s-ep1") -> SessionSummary:
    return SessionSummary(
        name="train",
        endpoint=ep,
        hardware=hw,
        variant="GPU" if hw != "CPU" else "DEFAULT",
        status="ready",
    )


def test_parse_gpu_candidates_comma_and_fallback_deduplication() -> None:
    assert parse_gpu_candidates(None, None) == [None]
    assert parse_gpu_candidates("H100,G4,A100", None) == ["H100", "G4", "A100"]
    assert parse_gpu_candidates("H100", ["G4,A100"]) == ["H100", "G4", "A100"]
    assert parse_gpu_candidates("h100, g4", ["G4", "a100,h100", "t4"]) == [
        "H100",
        "G4",
        "A100",
        "T4",
    ]
    assert parse_gpu_candidates(None, ["l4,t4"]) == ["L4", "T4"]


@pytest.mark.parametrize(
    ("gpu", "fallback"),
    [
        ("", None),
        (" , ", None),
        ("V100", None),
        ("H100,UNKNOWN", None),
        (None, []),
        (None, [" , "]),
        ("T4", ["RTX4090"]),
    ],
)
def test_parse_gpu_candidates_rejects_invalid_inputs(
    gpu: str | None, fallback: list[str] | None
) -> None:
    with pytest.raises(BetterColabError) as exc_info:
        parse_gpu_candidates(gpu, fallback)
    assert exc_info.value.exit_code == ExitCode.USAGE
    assert exc_info.value.error.code == "INVALID_GPU"


def test_classify_allocation_error_categories() -> None:
    # Entitlement rejections
    entitlement_errors = [
        api_error(
            "ALLOCATION_UNCERTAIN",
            "Failed to assign",
            exit_code=ExitCode.CONFLICT,
            retryable=False,
            suggested_action="check",
            details={"status_code": 400},
        ),
        api_error(
            "INVALID_ACCELERATOR",
            "Backend rejected accelerator H100",
            exit_code=ExitCode.USAGE,
            retryable=False,
            suggested_action="choose_another",
        ),
        api_error(
            "ENTITLEMENT_REJECTED",
            "Tier entitlement denied",
            exit_code=ExitCode.CONFLICT,
            retryable=False,
            suggested_action="upgrade",
        ),
    ]
    for err in entitlement_errors:
        assert classify_allocation_error(err) is AllocationFailureKind.ENTITLEMENT_REJECTED

    # Rate limited
    rate_limit_errors = [
        api_error(
            "ALLOCATION_RETRYABLE_FAILED",
            "Too many requests",
            exit_code=ExitCode.UNAVAILABLE,
            retryable=True,
            suggested_action="retry",
            details={"status_code": 429},
        ),
        api_error(
            "ALLOCATION_FAILED",
            "Colab allocation refused due to quota cooldown",
            exit_code=ExitCode.UNAVAILABLE,
            retryable=True,
            suggested_action="retry",
        ),
        api_error(
            "RATE_LIMITED",
            "Hit rate limit",
            exit_code=ExitCode.UNAVAILABLE,
            retryable=True,
            suggested_action="retry",
        ),
    ]
    for err in rate_limit_errors:
        assert classify_allocation_error(err) is AllocationFailureKind.RATE_LIMITED

    # Transient capacity
    transient_errors = [
        api_error(
            "GPU_CAPACITY_UNAVAILABLE",
            "No capacity",
            exit_code=ExitCode.UNAVAILABLE,
            retryable=True,
            suggested_action="retry",
            details={"status_code": 503},
        ),
        api_error(
            "ALLOCATION_RETRYABLE_FAILED",
            "Gateway timeout",
            exit_code=ExitCode.UNAVAILABLE,
            retryable=True,
            suggested_action="retry",
            details={"status_code": 504},
        ),
        api_error(
            "BACKEND_ERROR",
            "Upstream 502",
            exit_code=ExitCode.UNAVAILABLE,
            retryable=True,
            suggested_action="retry",
            details={"status_code": 502},
        ),
        api_error(
            "TIMEOUT_ERROR",
            "Request timed out",
            exit_code=ExitCode.UNAVAILABLE,
            retryable=True,
            suggested_action="retry",
        ),
    ]
    for err in transient_errors:
        assert classify_allocation_error(err) is AllocationFailureKind.TRANSIENT_CAPACITY

    # Fatal
    fatal_errors = [
        api_error(
            "AUTHORIZATION_REQUIRED",
            "Auth required",
            exit_code=ExitCode.AUTH,
            retryable=False,
            suggested_action="login",
        ),
        api_error(
            "SESSION_HARDWARE_CONFLICT",
            "Session already exists",
            exit_code=ExitCode.CONFLICT,
            retryable=False,
            suggested_action="rename",
        ),
        api_error(
            "ALLOCATION_UNCERTAIN",
            "Uncertain outcome",
            exit_code=ExitCode.CONFLICT,
            retryable=False,
            suggested_action="reconcile",
            details={"status_code": 503},
        ),
        api_error(
            "INVALID_GPU",
            "Bad GPU",
            exit_code=ExitCode.USAGE,
            retryable=False,
            suggested_action="fix",
        ),
    ]
    for err in fatal_errors:
        assert classify_allocation_error(err) is AllocationFailureKind.FATAL


def test_allocation_policy_validation() -> None:
    policy = AllocationPolicy(retries=3, min_vram_gb=40.0)
    assert policy.refusal_backoff_seconds == 120.0
    assert policy.refusal_backoff_max_seconds == 600.0

    with pytest.raises(ValidationError):
        AllocationPolicy(retries=-1)
    with pytest.raises(ValidationError):
        AllocationPolicy(backoff_seconds=0)
    with pytest.raises(ValidationError):
        AllocationPolicy(min_vram_gb=0)
    with pytest.raises(ValidationError):
        AllocationPolicy(min_vram_gb=float("nan"))
    with pytest.raises(ValidationError):
        AllocationPolicy(refusal_backoff_seconds=700.0, refusal_backoff_max_seconds=600.0)


def test_entitlement_pruning_skips_pruned_hardware_on_subsequent_cycles() -> None:
    calls: list[str | None] = []
    sleeps: list[float] = []

    def _attempt(hw: str | None) -> SessionSummary:
        calls.append(hw)
        if hw == "H100":
            raise api_error(
                "INVALID_ACCELERATOR",
                "Backend rejected accelerator H100",
                exit_code=ExitCode.USAGE,
                retryable=False,
                suggested_action="choose_another",
                details={"status_code": 400},
            )
        if len(calls) == 2:
            raise api_error(
                "GPU_CAPACITY_UNAVAILABLE",
                "Temporary exhaustion",
                exit_code=ExitCode.UNAVAILABLE,
                retryable=True,
                suggested_action="retry",
                details={"status_code": 503},
            )
        return _summary(hw="A100")

    outcome = allocate_with_policy(
        candidates=["H100", "A100"],
        policy=AllocationPolicy(retries=2, backoff_seconds=5.0),
        attempt_fn=_attempt,
        sleep_fn=sleeps.append,
    )
    assert isinstance(outcome, AllocationOutcome)
    assert outcome.summary.hardware == "A100"
    # H100 was tried only once, then pruned for cycle 1
    assert calls == ["H100", "A100", "A100"]
    assert outcome.attempts_made == 3
    assert outcome.pruned_hardware == ["H100"]
    assert sleeps == [5.0]


def test_all_candidates_entitlement_pruned_stops_immediately_without_sleeping() -> None:
    sleeps: list[float] = []

    def _attempt(hw: str | None) -> SessionSummary:
        raise api_error(
            "INVALID_ACCELERATOR",
            f"Backend rejected accelerator {hw}",
            exit_code=ExitCode.USAGE,
            retryable=False,
            suggested_action="choose_another",
            details={"status_code": 400},
        )

    with pytest.raises(BetterColabError) as exc_info:
        allocate_with_policy(
            candidates=["H100", "G4"],
            policy=AllocationPolicy(retries=5),
            attempt_fn=_attempt,
            sleep_fn=sleeps.append,
        )
    err = exc_info.value
    assert err.error.code == "ENTITLEMENT_REJECTED"
    assert err.error.retryable is False
    assert err.error.details is not None
    assert err.error.details["pruned_hardware"] == ["H100", "G4"]
    assert sleeps == []


def test_rate_limit_uses_exponential_refusal_backoff_with_600s_cap() -> None:
    sleeps: list[float] = []

    def _attempt(_hw: str | None) -> SessionSummary:
        raise api_error(
            "ALLOCATION_RETRYABLE_FAILED",
            "HTTP 429 allocation refused",
            exit_code=ExitCode.UNAVAILABLE,
            retryable=True,
            suggested_action="retry",
            details={"status_code": 429},
        )

    with pytest.raises(BetterColabError):
        allocate_with_policy(
            candidates=["A100"],
            policy=AllocationPolicy(
                retries=4,
                refusal_backoff_seconds=120.0,
                refusal_backoff_max_seconds=600.0,
            ),
            attempt_fn=_attempt,
            sleep_fn=sleeps.append,
        )
    assert sleeps == [120.0, 240.0, 480.0, 600.0]


def test_transient_capacity_uses_backoff_capped_at_60s() -> None:
    sleeps: list[float] = []

    def _attempt(_hw: str | None) -> SessionSummary:
        raise api_error(
            "GPU_CAPACITY_UNAVAILABLE",
            "No capacity",
            exit_code=ExitCode.UNAVAILABLE,
            retryable=True,
            suggested_action="retry",
            details={"status_code": 503},
        )

    with pytest.raises(BetterColabError):
        allocate_with_policy(
            candidates=["A100"],
            policy=AllocationPolicy(retries=5, backoff_seconds=5.0),
            attempt_fn=_attempt,
            sleep_fn=sleeps.append,
        )
    assert sleeps == [5.0, 10.0, 20.0, 40.0, 60.0]


def test_fatal_error_reraises_immediately() -> None:
    calls = 0
    sleeps: list[float] = []

    def _attempt(_hw: str | None) -> SessionSummary:
        nonlocal calls
        calls += 1
        raise api_error(
            "AUTHORIZATION_REQUIRED",
            "Login required",
            exit_code=ExitCode.AUTH,
            retryable=False,
            suggested_action="login",
        )

    with pytest.raises(BetterColabError) as exc_info:
        allocate_with_policy(
            candidates=["A100", "L4"],
            policy=AllocationPolicy(retries=3),
            attempt_fn=_attempt,
            sleep_fn=sleeps.append,
        )
    assert exc_info.value.error.code == "AUTHORIZATION_REQUIRED"
    assert calls == 1
    assert sleeps == []


def test_min_vram_gb_releases_undersized_vm_and_accepts_sufficient_vram() -> None:
    released: list[str] = []
    sleeps: list[float] = []
    ep_counter = 0
    vram_sequence = [40960, 81920]

    def _attempt(_hw: str | None) -> SessionSummary:
        nonlocal ep_counter
        ep_counter += 1
        return _summary(hw="A100", ep=f"m-s-ep{ep_counter}")

    def _probe(_summary_obj: SessionSummary) -> int | None:
        return vram_sequence[ep_counter - 1]

    def _release(summary_obj: SessionSummary) -> None:
        released.append(summary_obj.endpoint)

    outcome = allocate_with_policy(
        candidates=["A100"],
        policy=AllocationPolicy(retries=2, backoff_seconds=2.0, min_vram_gb=70.0),
        attempt_fn=_attempt,
        vram_probe_fn=_probe,
        release_fn=_release,
        sleep_fn=sleeps.append,
    )
    assert outcome.summary.endpoint == "m-s-ep2"
    assert outcome.vram_mb_observed == 81920
    assert outcome.vram_rejections == 1
    assert released == ["m-s-ep1"]
    assert sleeps == [2.0]


def test_vram_probe_source_leaves_zero_globals_and_parses_output(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_completed = MagicMock(returncode=0, stdout="40960\n81920\n", stderr="")
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: fake_completed)

    src = build_vram_probe_source()
    ns: dict[str, object] = {}
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        exec(compile(src, "<vram-probe>", "exec"), ns, ns)  # noqa: S102

    assert set(ns.keys()) - {"__builtins__"} == set()
    assert parse_vram_probe_mb(buf.getvalue()) == 81920

    # Also test parsing raw nvidia-smi output and empty/invalid output
    assert parse_vram_probe_mb("40960\n") == 40960
    assert parse_vram_probe_mb("15360\n24576\n") == 24576
    assert parse_vram_probe_mb('{"vram_mb": null}\n') is None
    assert parse_vram_probe_mb("nvidia-smi: command not found\n") is None


def test_min_vram_gb_exhaustion_releases_all_undersized_vms_and_reports_details() -> None:
    released: list[str] = []
    sleeps: list[float] = []
    counter = 0

    def _attempt(_hw: str | None) -> SessionSummary:
        nonlocal counter
        counter += 1
        return _summary(hw="A100", ep=f"m-s-small-{counter}")

    with pytest.raises(BetterColabError) as exc_info:
        allocate_with_policy(
            candidates=["A100"],
            policy=AllocationPolicy(retries=1, backoff_seconds=3.0, min_vram_gb=70.0),
            attempt_fn=_attempt,
            vram_probe_fn=lambda _s: 40960,
            release_fn=lambda s: released.append(s.endpoint),
            sleep_fn=sleeps.append,
        )
    err = exc_info.value
    assert err.error.code == "VRAM_INSUFFICIENT"
    assert err.exit_code == ExitCode.UNAVAILABLE
    assert err.error.details is not None
    assert err.error.details["vram_rejections"] == 2
    assert err.error.details["vram_mb_observed"] == 40960
    assert released == ["m-s-small-1", "m-s-small-2"]
    assert sleeps == [3.0]


def test_cpu_candidate_uses_fallback_label_and_no_pruning_option() -> None:
    outcome = allocate_with_policy(
        candidates=[None],
        policy=AllocationPolicy(retries=0),
        attempt_fn=lambda _hw: _summary(hw="CPU", ep="m-s-cpu"),
    )
    assert outcome.hardware_tried == ["CPU"]
    assert outcome.summary.hardware == "CPU"

    attempts: list[str | None] = []

    def _always_400(hw: str | None) -> SessionSummary:
        attempts.append(hw)
        raise api_error(
            "INVALID_ACCELERATOR",
            "Backend rejected accelerator",
            exit_code=ExitCode.USAGE,
            retryable=False,
            suggested_action="choose_another",
            details={"status_code": 400},
        )

    with pytest.raises(BetterColabError):
        allocate_with_policy(
            candidates=["H100"],
            policy=AllocationPolicy(retries=1, backoff_seconds=1.0, prune_entitlement_errors=False),
            attempt_fn=_always_400,
            sleep_fn=lambda _d: None,
        )
    assert attempts == ["H100", "H100"]

