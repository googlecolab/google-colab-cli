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

import datetime
import os
import shutil
import tempfile
import unittest

from colab_cli.common import State
from colab_cli.history import (
    PRUNED,
    SESSION_CREATED,
    SESSION_TERMINATED,
    SSH_AUTO_CREATE,
    SSH_UPGRADED,
    USER_REQUESTED,
    HistoryLogger,
)
import pytest


class TestHistory(unittest.TestCase):
    def setUp(self):
        self.test_dir = tempfile.mkdtemp()
        self.logger = HistoryLogger(log_dir=self.test_dir)

    def tearDown(self):
        shutil.rmtree(self.test_dir)

    def test_log_and_get_history(self):
        self.logger.log_event("test-session", SESSION_CREATED, {"variant": "DEFAULT"})
        self.logger.log_event(
            "test-session", "execution", {"code": "print(1)", "outputs": []}
        )

        history = self.logger.get_history("test-session")
        self.assertEqual(len(history), 2)
        self.assertEqual(history[0]["event_type"], SESSION_CREATED)
        self.assertEqual(history[1]["event_type"], "execution")
        self.assertEqual(history[1]["code"], "print(1)")

    def test_list_sessions(self):
        self.logger.log_event("s1", "event", {})
        self.logger.log_event("s2", "event", {})

        sessions = self.logger.list_sessions()
        self.assertIn("s1", sessions)
        self.assertIn("s2", sessions)
        self.assertEqual(len(sessions), 2)


if __name__ == "__main__":
    unittest.main()


def test_get_history_skips_corrupt_and_non_object_lines(tmp_path):
    logger = HistoryLogger(log_dir=str(tmp_path))
    logger.log_event("s", SESSION_CREATED, {})
    with open(tmp_path / "s.jsonl", "a", encoding="utf-8") as f:
        f.write("not json\n[1]\n\n")
    logger.log_event("s", SESSION_TERMINATED, {"reason": PRUNED})

    events = logger.get_history("s")

    assert [e["event_type"] for e in events] == [
        SESSION_CREATED,
        SESSION_TERMINATED,
    ]


@pytest.mark.parametrize(
    ("events", "reason"),
    [
        ([], None),
        ([(SESSION_CREATED, {})], None),
        ([(SESSION_TERMINATED, {"reason": PRUNED}), ("execution", {})], PRUNED),
        ([(SESSION_TERMINATED, {"reason": PRUNED}), (SESSION_CREATED, {})], None),
    ],
    ids=["empty", "created", "pruned-then-other", "pruned-then-created"],
)
def test_last_termination_reason(tmp_path, events, reason):
    logger = HistoryLogger(log_dir=str(tmp_path))
    for kind, data in events:
        logger.log_event("s", kind, data)

    assert logger.last_termination_reason("s") == reason


def test_uncleared_auto_creates_need_an_upgrade_before_the_user_stop(tmp_path):
    logger = HistoryLogger(log_dir=str(tmp_path))
    logger.log_event("s", SSH_AUTO_CREATE, {})
    logger.log_event("s", SESSION_TERMINATED, {"reason": USER_REQUESTED})
    assert len(logger.uncleared_auto_creates("s")) == 1

    logger.log_event("s", SSH_UPGRADED, {})
    logger.log_event("s", SESSION_TERMINATED, {"reason": USER_REQUESTED})
    assert logger.uncleared_auto_creates("s") == []

    logger.log_event("s", SSH_AUTO_CREATE, {})
    logger.log_event("s", SSH_UPGRADED, {})
    logger.log_event("s", SESSION_TERMINATED, {"reason": PRUNED})
    with open(tmp_path / "s.jsonl", "a", encoding="utf-8") as f:
        f.write(
            '{"event_type": "ssh_auto_create", "timestamp": "2026-10-29T10:00:00"}\n'
        )
        f.write('{"event_type": "ssh_auto_create", "timestamp": "bad"}\n')

    times = logger.uncleared_auto_creates("s")

    assert len(times) == 2
    assert times[1] == datetime.datetime(2026, 10, 29, 10, tzinfo=datetime.timezone.utc)


@pytest.mark.parametrize("given", ["s.json", "~/s.json"], ids=["plain", "tilde"])
def test_history_lives_beside_the_global_sessions_file(tmp_path, monkeypatch, given):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    monkeypatch.chdir(tmp_path)
    state = State()
    state.config_path = given

    state.history.log_event("colab", SSH_AUTO_CREATE, {})

    assert (tmp_path / given).parent.joinpath("history", "colab.jsonl").exists()
    assert not (tmp_path / "home").exists()


@pytest.mark.skipif(os.name != "posix", reason="POSIX permissions only")
def test_history_dir_and_pruned_record_modes(tmp_path):
    (tmp_path / "cfg").mkdir()
    old_umask = os.umask(0o022)
    try:
        state = State()
        state.config_path = str(tmp_path / "cfg" / "sessions.json")

        state.prune_session("box")
    finally:
        os.umask(old_umask)

    history_dir = tmp_path / "cfg" / "history"
    record = history_dir / "box.jsonl"
    assert history_dir.stat().st_mode & 0o777 == 0o700
    assert record.stat().st_mode & 0o777 == 0o600
