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

"""Tests for the account-level compute-unit display shown by `colab usage`."""

from colab_cli.consumption import (
    CcuInfo,
    ConsumptionUserInfo,
    consumption_user_info_from_tunnel,
    format_consumption_status,
)


def _info(**kwargs) -> ConsumptionUserInfo:
    defaults = {
        "paid_compute_units_balance": 0.0,
        "consumption_rate_hourly": 0.07,
        "assignments_count": 0,
    }
    defaults.update(kwargs)
    return ConsumptionUserInfo(**defaults)


def test_format_consumption_status():
    info = _info(
        paid_compute_units_balance=298.53,
        consumption_rate_hourly=0.07,
        assignments_count=2,
    )
    assert format_consumption_status(info) == (
        "Current balance: 298.53 compute units\n"
        "Usage rate: 0.07/hr\n"
        "Active assignments: 2"
    )


def test_format_consumption_status_zero_balance_and_rate():
    info = _info(
        paid_compute_units_balance=0.0,
        consumption_rate_hourly=0.0,
        assignments_count=0,
    )
    assert format_consumption_status(info) == (
        "Current balance: 0.00 compute units\n"
        "Usage rate: 0.00/hr\n"
        "Active assignments: 0"
    )


def test_format_consumption_status_with_accelerators():
    info = _info(
        paid_compute_units_balance=199.28,
        consumption_rate_hourly=1.32,
        assignments_count=1,
        eligible_gpus=["G4", "A100", "L4", "T4"],
        ineligible_gpus=["H100"],
        eligible_tpus=["V6E1", "V5E1"],
    )
    assert format_consumption_status(info) == (
        "Current balance: 199.28 compute units\n"
        "Usage rate: 1.32/hr\n"
        "Active assignments: 1\n"
        "Eligible GPUs: G4, A100, L4, T4\n"
        "Ineligible GPUs: H100\n"
        "Eligible TPUs: V6E1, V5E1"
    )


def test_format_consumption_status_with_all_accelerator_lists():
    info = _info(
        paid_compute_units_balance=0.0,
        consumption_rate_hourly=0.0,
        assignments_count=0,
        eligible_gpus=["T4"],
        ineligible_gpus=["H100", "G4", "A100", "L4"],
        eligible_tpus=["V5E1"],
        ineligible_tpus=["V6E1"],
    )
    assert format_consumption_status(info) == (
        "Current balance: 0.00 compute units\n"
        "Usage rate: 0.00/hr\n"
        "Active assignments: 0\n"
        "Eligible GPUs: T4\n"
        "Ineligible GPUs: H100, G4, A100, L4\n"
        "Eligible TPUs: V5E1\n"
        "Ineligible TPUs: V6E1"
    )


def test_ccu_info_normalizes_missing_and_null_accelerators():
    ccu = CcuInfo.model_validate(
        {
            "currentBalance": 10.5,
            "consumptionRateHourly": 0.0,
            "assignmentsCount": 0,
            "eligibleGpus": None,
            "ineligibleTpus": ["V6E1"],
        }
    )
    info = consumption_user_info_from_tunnel(ccu)
    assert info.eligible_gpus == []
    assert info.ineligible_gpus == []
    assert info.eligible_tpus == []
    assert info.ineligible_tpus == ["V6E1"]
