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

"""Colab Compute Units (CCU) models, formatting, and reference rate estimates."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field


class CcuInfo(BaseModel):
    """Response payload from ``GET /tun/m/ccu-info``."""

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    current_balance: float = Field(0.0, alias="currentBalance")
    consumption_rate_hourly: float = Field(0.0, alias="consumptionRateHourly")
    assignments_count: int = Field(0, alias="assignmentsCount")


class ConsumptionUserInfo(BaseModel):
    """Normalized compute-unit consumption info for a Colab account."""

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    paid_compute_units_balance: float = Field(0.0, alias="paidComputeUnitsBalance")
    consumption_rate_hourly: float = Field(0.0, alias="consumptionRateHourly")
    assignments_count: int = Field(0, alias="assignmentsCount")


def consumption_user_info_from_tunnel(ccu: CcuInfo) -> ConsumptionUserInfo:
    """Convert a tunnel ``/tun/m/ccu-info`` payload into ``ConsumptionUserInfo``."""
    return ConsumptionUserInfo(
        paidComputeUnitsBalance=ccu.current_balance,
        consumptionRateHourly=ccu.consumption_rate_hourly,
        assignmentsCount=ccu.assignments_count,
    )


def format_consumption_status(info: ConsumptionUserInfo) -> str:
    """Render compute unit balance, burn rate, and assignment count for humans."""
    lines = [
        f"Compute units balance: {info.paid_compute_units_balance:.2f} CCU",
        f"Consumption rate: {info.consumption_rate_hourly:.2f} CCU/hr",
        f"Active assignments: {info.assignments_count}",
    ]
    if info.consumption_rate_hourly > 0 and info.paid_compute_units_balance > 0:
        hours = info.paid_compute_units_balance / info.consumption_rate_hourly
        lines.append(f"Estimated remaining: {hours:.1f}h")
    return "\n".join(lines)


# Conservative reference CCU/hour estimates by accelerator label.
# Actual consumption is dynamic and controlled by Google Colab.
ESTIMATED_CCU_PER_HOUR: dict[str, float] = {
    "CPU": 0.0,
    "T4": 1.96,
    "L4": 4.82,
    "A100": 6.77,
    "G4": 10.05,
    "H100": 15.0,
    "V5E1": 2.0,
    "V6E1": 5.0,
}

_HIGH_MEM_MULTIPLIER: float = 1.5
_HIGH_MEM_CPU_RATE: float = 0.08
_INHERENTLY_HIGH_MEM: frozenset[str] = frozenset({"A100", "G4", "H100"})


def estimate_ccu_per_hour(
    hardware: str,
    *,
    high_mem: bool = False,
) -> float | None:
    """Return a conservative documented reference CCU/hour estimate.

    Accepts ``"CPU"`` or ``"NONE"`` for CPU runtimes, or an accelerator name
    (case-insensitive). Returns ``None`` for unrecognized hardware labels.
    """
    normalized = hardware.strip().upper()
    if normalized == "NONE":
        normalized = "CPU"
    if normalized not in ESTIMATED_CCU_PER_HOUR:
        return None
    base = ESTIMATED_CCU_PER_HOUR[normalized]
    if not high_mem:
        return base
    if normalized == "CPU":
        return _HIGH_MEM_CPU_RATE
    if normalized in _INHERENTLY_HIGH_MEM:
        return base
    return round(base * _HIGH_MEM_MULTIPLIER, 2)
