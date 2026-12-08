"""Smart GPU allocation policy engine with entitlement pruning, adaptive backoff, and VRAM probing."""

from __future__ import annotations

import json
import math
import time
from collections.abc import Callable, Sequence
from enum import StrEnum
from typing import Any

from pydantic import Field, field_validator, model_validator

from better_colab.errors import BetterColabError, ExitCode, api_error
from better_colab.models import PublicModel, SessionSummary

SUPPORTED_GPUS: tuple[str, ...] = ("a100", "h100", "l4", "t4", "g4")
_SUPPORTED_GPU_SET: frozenset[str] = frozenset(SUPPORTED_GPUS)

_ENTITLEMENT_CODES: frozenset[str] = frozenset(
    {
        "ENTITLEMENT_REJECTED",
        "INVALID_ACCELERATOR",
        "ACCELERATOR_NOT_ALLOWED",
        "TIER_ENTITLEMENT_DENIED",
    }
)

_ENTITLEMENT_MARKERS: tuple[str, ...] = (
    "backend rejected accelerator",
    "invalid_accelerator",
    "entitlement",
    "not entitled",
    "tier denial",
    "not available for your tier",
    "accelerator not allowed",
)

_RATE_LIMIT_CODES: frozenset[str] = frozenset(
    {
        "RATE_LIMITED",
        "ALLOCATION_RATE_LIMITED",
        "TOO_MANY_REQUESTS",
    }
)

_RATE_LIMIT_MARKERS: tuple[str, ...] = (
    "allocation refused",
    "rate limit",
    "rate-limit",
    "too many requests",
)

_TRANSIENT_CODES: frozenset[str] = frozenset(
    {
        "GPU_CAPACITY_UNAVAILABLE",
        "ALLOCATION_RETRYABLE_FAILED",
        "RUNTIME_CAPACITY_UNAVAILABLE",
        "VRAM_INSUFFICIENT",
    }
)

_TRANSIENT_STATUS_CODES: frozenset[int] = frozenset({502, 503, 504})

_TRANSIENT_ERROR_TYPES: frozenset[str] = frozenset(
    {
        "Timeout",
        "ReadTimeout",
        "ConnectTimeout",
        "ConnectionError",
        "TimeoutError",
    }
)


class AllocationFailureKind(StrEnum):
    """Normalized classification of a runtime allocation failure."""

    ENTITLEMENT_REJECTED = "entitlement_rejected"
    RATE_LIMITED = "rate_limited"
    TRANSIENT_CAPACITY = "transient_capacity"
    FATAL = "fatal"


def parse_gpu_candidates(
    gpu: str | None,
    gpu_fallback: list[str] | None,
) -> list[str | None]:
    """Parse, validate, and deduplicate GPU candidates while preserving priority order.

    Supports both comma-separated `--gpu H100,G4,A100` and `--gpu H100 --gpu-fallback G4,A100`.
    Returns `[None]` when neither `gpu` nor `gpu_fallback` is specified (CPU runtime).
    """
    if gpu is None and gpu_fallback is None:
        return [None]

    raw_entries: list[str] = []
    if gpu is not None:
        parts = [part.strip() for part in gpu.split(",") if part.strip()]
        if not parts:
            raise api_error(
                "INVALID_GPU",
                "gpu must specify at least one supported GPU model",
                exit_code=ExitCode.USAGE,
                retryable=False,
                suggested_action="choose_a_supported_gpu",
            )
        raw_entries.extend(parts)

    if gpu_fallback is not None:
        fallback_parts: list[str] = []
        for entry in gpu_fallback:
            for part in entry.split(","):
                trimmed = part.strip()
                if trimmed:
                    fallback_parts.append(trimmed)
        if not fallback_parts and gpu is None:
            raise api_error(
                "INVALID_GPU",
                "gpu_fallback must contain at least one supported GPU model",
                exit_code=ExitCode.USAGE,
                retryable=False,
                suggested_action="choose_a_supported_gpu",
            )
        raw_entries.extend(fallback_parts)

    seen: set[str] = set()
    candidates: list[str | None] = []
    for token in raw_entries:
        lowered = token.lower()
        if lowered not in _SUPPORTED_GPU_SET:
            raise api_error(
                "INVALID_GPU",
                f"Unsupported GPU: {token}",
                exit_code=ExitCode.USAGE,
                retryable=False,
                suggested_action="choose_a_supported_gpu",
                details={"supported_gpus": [g.upper() for g in SUPPORTED_GPUS]},
            )
        canonical = lowered.upper()
        if canonical not in seen:
            seen.add(canonical)
            candidates.append(canonical)

    return candidates


def classify_allocation_error(error: BetterColabError) -> AllocationFailureKind:
    """Classify a BetterColabError raised during VM allocation."""
    code = error.error.code.upper()
    message = error.error.message.lower()
    details = error.error.details or {}
    raw_status = details.get("status_code")
    status_code = (
        raw_status
        if isinstance(raw_status, int) and not isinstance(raw_status, bool)
        else None
    )
    reason = str(details.get("reason") or "").lower()
    error_type = str(details.get("error_type") or "")
    combined_text = f"{message} {reason}"

    if error.exit_code == ExitCode.AUTH or code == "AUTHORIZATION_REQUIRED":
        return AllocationFailureKind.FATAL

    if (
        code in _ENTITLEMENT_CODES
        or status_code == 400
        or any(marker in combined_text for marker in _ENTITLEMENT_MARKERS)
    ):
        return AllocationFailureKind.ENTITLEMENT_REJECTED

    # Ambiguous allocation outcomes (other than explicit 400/entitlement rejection)
    # must never be retried to avoid leaking orphaned billable VMs.
    if code == "ALLOCATION_UNCERTAIN":
        return AllocationFailureKind.FATAL

    if (
        code in _RATE_LIMIT_CODES
        or status_code == 429
        or any(marker in combined_text for marker in _RATE_LIMIT_MARKERS)
    ):
        return AllocationFailureKind.RATE_LIMITED

    if (
        code in _TRANSIENT_CODES
        or status_code in _TRANSIENT_STATUS_CODES
        or (
            error.error.retryable
            and (
                "timeout" in combined_text
                or "timed out" in combined_text
                or error_type in _TRANSIENT_ERROR_TYPES
            )
        )
    ):
        return AllocationFailureKind.TRANSIENT_CAPACITY

    return AllocationFailureKind.FATAL


def _validate_positive_finite(value: Any, *, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite positive number")
    num = float(value)
    if not math.isfinite(num) or num <= 0.0:
        raise ValueError(f"{name} must be a finite positive number")
    return num


class AllocationPolicy(PublicModel):
    """Retry, adaptive backoff, entitlement pruning, and minimum VRAM policy."""

    retries: int = 0
    backoff_seconds: float = 5.0
    refusal_backoff_seconds: float = 120.0
    refusal_backoff_max_seconds: float = 600.0
    min_vram_gb: float | None = None
    prune_entitlement_errors: bool = True

    @field_validator("retries", mode="before")
    @classmethod
    def _validate_retries(cls, value: Any) -> int:
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValueError("retries must be a non-negative integer")
        return value

    @field_validator("backoff_seconds", mode="before")
    @classmethod
    def _validate_backoff(cls, value: Any) -> float:
        return _validate_positive_finite(value, name="backoff_seconds")

    @field_validator("refusal_backoff_seconds", mode="before")
    @classmethod
    def _validate_refusal_backoff(cls, value: Any) -> float:
        return _validate_positive_finite(value, name="refusal_backoff_seconds")

    @field_validator("refusal_backoff_max_seconds", mode="before")
    @classmethod
    def _validate_refusal_backoff_max(cls, value: Any) -> float:
        return _validate_positive_finite(value, name="refusal_backoff_max_seconds")

    @field_validator("min_vram_gb", mode="before")
    @classmethod
    def _validate_min_vram_gb(cls, value: Any) -> float | None:
        if value is None:
            return None
        return _validate_positive_finite(value, name="min_vram_gb")

    @field_validator("prune_entitlement_errors", mode="before")
    @classmethod
    def _validate_prune(cls, value: Any) -> bool:
        if not isinstance(value, bool):
            raise ValueError("prune_entitlement_errors must be a boolean")
        return value

    @model_validator(mode="after")
    def _validate_backoff_bounds(self) -> AllocationPolicy:
        if self.refusal_backoff_max_seconds < self.refusal_backoff_seconds:
            raise ValueError(
                "refusal_backoff_max_seconds must be >= refusal_backoff_seconds"
            )
        return self


class AllocationOutcome(PublicModel):
    """Successful allocation result annotated with retry, pruning, and VRAM metadata."""

    summary: SessionSummary
    attempts_made: int
    hardware_tried: list[str] = Field(default_factory=list)
    pruned_hardware: list[str] = Field(default_factory=list)
    vram_mb_observed: int | None = None
    vram_rejections: int = 0


def build_vram_probe_source() -> str:
    """Build namespace-clean VM kernel source to probe GPU VRAM in MiB."""
    return """def _bc_probe_vram():
    import json
    import subprocess

    max_mb = None
    try:
        proc = subprocess.run(
            [
                "nvidia-smi",
                "--query-gpu=memory.total",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if proc.returncode == 0:
            values = []
            for line in proc.stdout.splitlines():
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    val = int(float(stripped))
                except ValueError:
                    continue
                if val > 0:
                    values.append(val)
            if values:
                max_mb = max(values)
    except Exception:
        max_mb = None

    print(json.dumps({"vram_mb": max_mb}, sort_keys=True))


try:
    _bc_probe_vram()
finally:
    del _bc_probe_vram
"""


def parse_vram_probe_mb(stdout: str) -> int | None:
    """Parse total GPU VRAM in MiB from probe JSON or raw nvidia-smi output."""
    # First look for structured JSON output from build_vram_probe_source().
    for line in reversed(stdout.splitlines()):
        stripped = line.strip()
        if not stripped or not stripped.startswith("{"):
            continue
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict) and "vram_mb" in parsed:
            raw = parsed["vram_mb"]
            if (
                isinstance(raw, (int, float))
                and not isinstance(raw, bool)
                and math.isfinite(float(raw))
                and int(raw) > 0
            ):
                return int(raw)
            return None

    # Fallback: raw numeric lines from nvidia-smi --query-gpu=memory.total
    values: list[int] = []
    for line in stdout.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            val = int(float(stripped))
        except ValueError:
            continue
        if val > 0:
            values.append(val)
    return max(values) if values else None


def allocate_with_policy(
    *,
    candidates: Sequence[str | None],
    policy: AllocationPolicy,
    attempt_fn: Callable[[str | None], SessionSummary],
    vram_probe_fn: Callable[[SessionSummary], int | None] | None = None,
    release_fn: Callable[[SessionSummary], None] | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    fallback_label: str = "CPU",
) -> AllocationOutcome:
    """Allocate a runtime across prioritized candidates with pruning, backoff, and VRAM checks."""
    if not candidates:
        raise api_error(
            "INVALID_GPU",
            "At least one allocation candidate is required",
            exit_code=ExitCode.USAGE,
            retryable=False,
            suggested_action="choose_a_supported_gpu",
        )

    active_candidates: list[str | None] = list(candidates)
    attempts_made = 0
    hardware_tried: list[str] = []
    pruned_hardware: list[str] = []
    vram_rejections = 0
    rate_limit_strikes = 0
    last_error: BetterColabError | None = None
    last_vram_mb: int | None = None

    min_vram_mib: int | None = (
        int(math.ceil(policy.min_vram_gb * 1024.0))
        if policy.min_vram_gb is not None
        else None
    )

    for cycle in range(policy.retries + 1):
        cycle_rate_limited = False
        for candidate in list(active_candidates):
            label = candidate if candidate is not None else fallback_label
            attempts_made += 1
            hardware_tried.append(label)

            try:
                summary = attempt_fn(candidate)
            except BetterColabError as error:
                kind = classify_allocation_error(error)
                if kind is AllocationFailureKind.FATAL:
                    raise

                last_error = error
                if kind is AllocationFailureKind.ENTITLEMENT_REJECTED:
                    if policy.prune_entitlement_errors:
                        if candidate in active_candidates:
                            active_candidates.remove(candidate)
                        if label not in pruned_hardware:
                            pruned_hardware.append(label)
                        if not active_candidates:
                            merged_details = dict(error.error.details or {})
                            merged_details["attempts_made"] = attempts_made
                            merged_details["hardware_tried"] = hardware_tried
                            merged_details["pruned_hardware"] = pruned_hardware
                            raise api_error(
                                "ENTITLEMENT_REJECTED",
                                error.error.message,
                                exit_code=error.exit_code,
                                retryable=False,
                                suggested_action="choose_entitled_hardware_or_upgrade_tier",
                                details=merged_details,
                            ) from error
                    continue

                if kind is AllocationFailureKind.RATE_LIMITED:
                    cycle_rate_limited = True
                    continue

                # AllocationFailureKind.TRANSIENT_CAPACITY
                continue

            if min_vram_mib is not None:
                if vram_probe_fn is None:
                    if release_fn is not None:
                        release_fn(summary)
                    raise api_error(
                        "VRAM_PROBE_UNAVAILABLE",
                        "Cannot enforce min_vram_gb without a VRAM probe function",
                        exit_code=ExitCode.UNAVAILABLE,
                        retryable=False,
                        suggested_action="provide_vram_probe_or_omit_min_vram_gb",
                    )

                observed_mb = vram_probe_fn(summary)
                last_vram_mb = observed_mb
                if observed_mb is None or observed_mb < min_vram_mib:
                    vram_rejections += 1
                    if release_fn is not None:
                        release_fn(summary)
                    last_error = api_error(
                        "VRAM_INSUFFICIENT",
                        (
                            f"Allocated {label} has {observed_mb} MiB VRAM, below "
                            f"required {policy.min_vram_gb:g} GiB ({min_vram_mib} MiB)"
                        ),
                        exit_code=ExitCode.UNAVAILABLE,
                        retryable=True,
                        suggested_action="retry_or_lower_min_vram_gb",
                        details={
                            "hardware": label,
                            "observed_vram_mb": observed_mb,
                            "required_vram_mb": min_vram_mib,
                            "min_vram_gb": policy.min_vram_gb,
                        },
                    )
                    continue

                return AllocationOutcome(
                    summary=summary,
                    attempts_made=attempts_made,
                    hardware_tried=hardware_tried,
                    pruned_hardware=pruned_hardware,
                    vram_mb_observed=observed_mb,
                    vram_rejections=vram_rejections,
                )

            return AllocationOutcome(
                summary=summary,
                attempts_made=attempts_made,
                hardware_tried=hardware_tried,
                pruned_hardware=pruned_hardware,
                vram_mb_observed=None,
                vram_rejections=vram_rejections,
            )

        if cycle < policy.retries and active_candidates:
            if cycle_rate_limited:
                delay = min(
                    policy.refusal_backoff_seconds * (2**rate_limit_strikes),
                    policy.refusal_backoff_max_seconds,
                )
                rate_limit_strikes += 1
            else:
                delay = min(policy.backoff_seconds * (2**cycle), 60.0)
            sleep_fn(delay)

    if last_error is None:
        raise api_error(
            "ALLOCATION_FAILED",
            "Runtime allocation failed without a recorded error",
            exit_code=ExitCode.UNAVAILABLE,
            retryable=True,
            suggested_action="retry_session_ensure",
            details={
                "attempts_made": attempts_made,
                "hardware_tried": hardware_tried,
                "pruned_hardware": pruned_hardware,
            },
        )
    merged_details = dict(last_error.error.details or {})
    merged_details["attempts_made"] = attempts_made
    merged_details["hardware_tried"] = hardware_tried
    merged_details["pruned_hardware"] = pruned_hardware
    if vram_rejections > 0:
        merged_details["vram_rejections"] = vram_rejections
        merged_details["vram_mb_observed"] = last_vram_mb
    raise api_error(
        last_error.error.code,
        last_error.error.message,
        exit_code=last_error.exit_code,
        retryable=last_error.error.retryable,
        suggested_action=last_error.error.suggested_action,
        details=merged_details,
    ) from last_error
