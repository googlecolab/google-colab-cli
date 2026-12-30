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

"""Local deadlines for runtimes provisioned by this command."""

import re
import time
from datetime import UTC, datetime, timedelta

import typer


def _invalid_duration() -> typer.BadParameter:
    return typer.BadParameter(
        "Expected a positive duration such as 45s, 30m, 2h, 1h30m or integer seconds.",
        param_hint="--max-lifetime",
    )


def parse_duration(value: str | None) -> int | None:
    if value is None:
        return None
    if re.fullmatch(r"[0-9]+", value):
        value += "s"
    match = re.fullmatch(r"(?:([0-9]+)h)?(?:([0-9]+)m)?(?:([0-9]+)s)?", value)
    if not match:
        raise _invalid_duration()
    try:
        hours, minutes, seconds = map(int, match.groups("0"))
    except ValueError:
        raise _invalid_duration() from None
    total = hours * 3600 + minutes * 60 + seconds
    if total == 0:
        raise _invalid_duration()
    return total


class LifetimeExpired(TimeoutError):
    """The creating command has exhausted its runtime lifetime."""


class Lifetime:
    """Persist UTC for inspection, but measure elapsed time on a monotonic clock."""

    def __init__(self, seconds: int):
        try:
            self.expires_at = datetime.now(UTC) + timedelta(seconds=seconds)
        except OverflowError:
            raise _invalid_duration() from None
        self.deadline = time.monotonic() + seconds

    @property
    def expired(self) -> bool:
        return time.monotonic() >= self.deadline

    def remaining(self) -> float:
        left = self.deadline - time.monotonic()
        if left <= 0:
            raise LifetimeExpired("Max lifetime reached")
        return left
