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

"""Account-level compute-unit display for `colab usage`."""

from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator


def _coerce_accelerator_list(value: Any) -> Any:
    return [] if value is None else value


class CcuInfo(BaseModel):
    """Response from ``GET /tun/m/ccu-info`` (session backend)."""

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    current_balance: float = Field(..., alias="currentBalance")
    consumption_rate_hourly: float = Field(..., alias="consumptionRateHourly")
    assignments_count: int = Field(..., alias="assignmentsCount")
    eligible_gpus: list[str] = Field(default_factory=list, alias="eligibleGpus")
    ineligible_gpus: list[str] = Field(default_factory=list, alias="ineligibleGpus")
    eligible_tpus: list[str] = Field(default_factory=list, alias="eligibleTpus")
    ineligible_tpus: list[str] = Field(default_factory=list, alias="ineligibleTpus")

    @field_validator(
        "eligible_gpus",
        "ineligible_gpus",
        "eligible_tpus",
        "ineligible_tpus",
        mode="before",
    )
    @classmethod
    def _none_to_empty_list(cls, value: Any) -> Any:
        return _coerce_accelerator_list(value)


class ConsumptionUserInfo(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    paid_compute_units_balance: float = Field(..., alias="paidComputeUnitsBalance")
    consumption_rate_hourly: float = Field(..., alias="consumptionRateHourly")
    assignments_count: int = Field(..., alias="assignmentsCount")
    eligible_gpus: list[str] = Field(default_factory=list, alias="eligibleGpus")
    ineligible_gpus: list[str] = Field(default_factory=list, alias="ineligibleGpus")
    eligible_tpus: list[str] = Field(default_factory=list, alias="eligibleTpus")
    ineligible_tpus: list[str] = Field(default_factory=list, alias="ineligibleTpus")

    @field_validator(
        "eligible_gpus",
        "ineligible_gpus",
        "eligible_tpus",
        "ineligible_tpus",
        mode="before",
    )
    @classmethod
    def _none_to_empty_list(cls, value: Any) -> Any:
        return _coerce_accelerator_list(value)


def consumption_user_info_from_tunnel(ccu: CcuInfo) -> ConsumptionUserInfo:
    """Map tunnel ccu-info into the display container."""
    return ConsumptionUserInfo(
        paid_compute_units_balance=ccu.current_balance,
        consumption_rate_hourly=ccu.consumption_rate_hourly,
        assignments_count=ccu.assignments_count,
        eligible_gpus=ccu.eligible_gpus,
        ineligible_gpus=ccu.ineligible_gpus,
        eligible_tpus=ccu.eligible_tpus,
        ineligible_tpus=ccu.ineligible_tpus,
    )


def format_consumption_status(info: ConsumptionUserInfo) -> str:
    """Format balance, rate, active-assignment count, and accelerator eligibility."""
    lines = [
        f"Current balance: {info.paid_compute_units_balance:.2f} compute units",
        f"Usage rate: {info.consumption_rate_hourly:.2f}/hr",
        f"Active assignments: {info.assignments_count:.0f}",
    ]
    for label, items in (
        ("Eligible GPUs", info.eligible_gpus),
        ("Ineligible GPUs", info.ineligible_gpus),
        ("Eligible TPUs", info.eligible_tpus),
        ("Ineligible TPUs", info.ineligible_tpus),
    ):
        if items:
            lines.append(f"{label}: {', '.join(items)}")
    return "\n".join(lines)
