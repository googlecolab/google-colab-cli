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
import json
import os
import shutil
import stat
import tempfile
import unittest
from unittest.mock import MagicMock

import pytest

from colab_cli import common
from colab_cli.client import PostAssignmentResponse, RuntimeProxyInfo
from colab_cli.commands import session as session_cmd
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
from colab_cli.state import SessionState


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
        self.assertEqual(history[0]["event_type"], "session_created")
        self.assertEqual(history[1]["event_type"], "execution")
        self.assertEqual(history[1]["code"], "print(1)")

    def test_list_sessions(self):
        self.logger.log_event("s1", "event", {})
        self.logger.log_event("s2", "event", {})

        sessions = self.logger.list_sessions()
        self.assertIn("s1", sessions)
        self.assertIn("s2", sessions)
        self.assertEqual(len(sessions), 2)


def test_get_history_skips_corrupt_non_object_and_invalid_utf8_lines(tmp_path):
    logger = HistoryLogger(log_dir=str(tmp_path))
    logger.log_event("s", SESSION_CREATED, {})
    with open(tmp_path / "s.jsonl", "ab") as f:
        f.write(b"not json\n[1]\n\n\xff\xfe\n")
        f.write(b'{"event_type":"execution","code":"x\xff"}\n')
    logger.log_event("s", SESSION_TERMINATED, {"reason": PRUNED})

    events = logger.get_history("s")

    assert [e["event_type"] for e in events] == [
        "session_created",
        "session_terminated",
    ]


def test_log_event_recovers_from_truncated_trailing_line(tmp_path):
    logger = HistoryLogger(log_dir=str(tmp_path))
    (tmp_path / "s.jsonl").write_bytes(b'{"event_type":"partial')

    logger.log_event("s", SSH_AUTO_CREATE, {})

    events = logger.get_history("s")
    assert [e["event_type"] for e in events] == [SSH_AUTO_CREATE]


@pytest.mark.parametrize(
    ("events", "reason"),
    [
        pytest.param([], None, id="empty"),
        pytest.param([(SESSION_CREATED, {"reason": PRUNED})], None, id="created"),
        pytest.param(
            [(SESSION_TERMINATED, {"reason": PRUNED}), ("execution", {})],
            PRUNED,
            id="pruned-then-other",
        ),
        pytest.param(
            [
                (SESSION_TERMINATED, {"reason": PRUNED}),
                (SESSION_CREATED, {"reason": PRUNED}),
            ],
            None,
            id="pruned-then-created",
        ),
        pytest.param([(SESSION_TERMINATED, {})], None, id="terminated-no-reason"),
        pytest.param(
            [(SESSION_TERMINATED, {"reason": 123})], None, id="terminated-non-str"
        ),
        pytest.param(
            [
                (SESSION_TERMINATED, {"reason": PRUNED}),
                (SESSION_TERMINATED, {"reason": USER_REQUESTED}),
            ],
            USER_REQUESTED,
            id="pruned-then-user-stop",
        ),
    ],
)
def test_last_termination_reason(tmp_path, events, reason):
    logger = HistoryLogger(log_dir=str(tmp_path))
    for kind, data in events:
        logger.log_event("s", kind, data)

    assert logger.last_termination_reason("s") == reason


@pytest.mark.parametrize(
    ("raw_events", "expected_count"),
    [
        pytest.param(
            [
                {
                    "event_type": SSH_AUTO_CREATE,
                    "timestamp": "2026-10-29T10:00:00+00:00",
                },
                {"event_type": SESSION_TERMINATED, "reason": USER_REQUESTED},
            ],
            1,
            id="user-stop-without-upgrade",
        ),
        pytest.param(
            [
                {
                    "event_type": SSH_AUTO_CREATE,
                    "timestamp": "2026-10-29T10:00:00+00:00",
                },
                {"event_type": SSH_UPGRADED},
                {"event_type": SESSION_TERMINATED, "reason": USER_REQUESTED},
            ],
            0,
            id="upgrade-then-user-stop",
        ),
        pytest.param(
            [
                {
                    "event_type": SSH_AUTO_CREATE,
                    "timestamp": "2026-10-29T09:00:00+00:00",
                },
                {
                    "event_type": SSH_AUTO_CREATE,
                    "timestamp": "2026-10-29T10:00:00+00:00",
                },
                {"event_type": SSH_UPGRADED},
                {"event_type": SESSION_TERMINATED, "reason": USER_REQUESTED},
            ],
            0,
            id="clears-multiple-auto-creates",
        ),
        pytest.param(
            [
                {
                    "event_type": SSH_AUTO_CREATE,
                    "timestamp": "2026-10-29T10:00:00+00:00",
                },
                {"event_type": SSH_UPGRADED},
                {"event_type": SESSION_TERMINATED, "reason": PRUNED},
            ],
            1,
            id="pruned-does-not-clear",
        ),
        pytest.param(
            [
                {
                    "event_type": SSH_AUTO_CREATE,
                    "timestamp": "2026-10-29T10:00:00+00:00",
                },
                {"event_type": SSH_UPGRADED},
                {"event_type": SESSION_TERMINATED, "reason": "run_completed"},
            ],
            1,
            id="other-reason-does-not-clear",
        ),
        pytest.param(
            [
                {
                    "event_type": SSH_AUTO_CREATE,
                    "timestamp": "2026-10-29T10:00:00+00:00",
                },
                {"event_type": SSH_UPGRADED},
                {"event_type": SESSION_TERMINATED},
            ],
            1,
            id="missing-reason-does-not-clear",
        ),
        pytest.param(
            [
                {
                    "event_type": SSH_AUTO_CREATE,
                    "timestamp": "2026-10-29T10:00:00+00:00",
                },
                {"event_type": SSH_UPGRADED},
                {"event_type": SSH_AUTO_CREATE, "timestamp": "bad"},
                {"event_type": SESSION_TERMINATED, "reason": USER_REQUESTED},
            ],
            1,
            id="bad-timestamp-auto-create-resets-upgraded",
        ),
    ],
)
def test_uncleared_auto_creates_clearing_rules(tmp_path, raw_events, expected_count):
    logger = HistoryLogger(log_dir=str(tmp_path))
    with open(tmp_path / "s.jsonl", "w", encoding="utf-8") as f:
        for event in raw_events:
            f.write(json.dumps(event) + "\n")

    assert len(logger.uncleared_auto_creates("s")) == expected_count


@pytest.mark.parametrize(
    ("raw_event", "expected"),
    [
        pytest.param(
            {"event_type": SSH_AUTO_CREATE, "timestamp": "2026-10-29T10:00:00"},
            [datetime.datetime(2026, 10, 29, 10, tzinfo=datetime.timezone.utc)],
            id="naive-utc",
        ),
        pytest.param(
            {"event_type": SSH_AUTO_CREATE, "timestamp": "2026-10-29T10:00:00+02:00"},
            [datetime.datetime(2026, 10, 29, 8, tzinfo=datetime.timezone.utc)],
            id="offset-converted-to-utc",
        ),
        pytest.param(
            {"event_type": SSH_AUTO_CREATE, "timestamp": "bad"},
            [],
            id="bad-string",
        ),
        pytest.param({"event_type": SSH_AUTO_CREATE}, [], id="missing-timestamp"),
        pytest.param(
            {"event_type": SSH_AUTO_CREATE, "timestamp": None},
            [],
            id="null-timestamp",
        ),
        pytest.param(
            {"event_type": SSH_AUTO_CREATE, "timestamp": 123},
            [],
            id="int-timestamp",
        ),
    ],
)
def test_uncleared_auto_creates_timestamp_parsing(tmp_path, raw_event, expected):
    logger = HistoryLogger(log_dir=str(tmp_path))
    (tmp_path / "s.jsonl").write_text(json.dumps(raw_event) + "\n", encoding="utf-8")

    times = logger.uncleared_auto_creates("s")

    assert times == expected
    for parsed in times:
        assert parsed.tzinfo == datetime.timezone.utc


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


@pytest.mark.parametrize("config_path", [None, ""], ids=["none", "empty"])
def test_default_history_dir_uses_home_config(isolated_home, config_path):
    state = State()
    state.config_path = config_path

    assert state.history.log_dir == str(
        isolated_home / ".config" / "colab-cli" / "history"
    )


@pytest.mark.skipif(os.name != "posix", reason="POSIX permissions only")
def test_custom_config_history_does_not_chmod_unrelated_jsonl_files(tmp_path):
    history_dir = tmp_path / "history"
    history_dir.mkdir()
    unrelated = history_dir / "other.jsonl"
    unrelated.write_text('{"note": "user file"}\n', encoding="utf-8")
    unrelated.chmod(0o644)

    state = State()
    state.config_path = str(tmp_path / "sessions.json")
    state.history.log_event("colab", SSH_AUTO_CREATE, {})

    assert stat.S_IMODE(unrelated.stat().st_mode) == 0o644
    assert stat.S_IMODE((history_dir / "colab.jsonl").stat().st_mode) == 0o600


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
    assert stat.S_IMODE(history_dir.stat().st_mode) == 0o700
    assert stat.S_IMODE(record.stat().st_mode) == 0o600
    [event] = [
        json.loads(line) for line in record.read_text(encoding="utf-8").splitlines()
    ]
    assert event["event_type"] == "session_terminated"
    assert event["reason"] == "pruned"


def test_new_and_stop_warn_instead_of_crashing_when_history_path_is_a_file(
    tmp_path, mocker, capsys
):
    (tmp_path / "history").write_text("not a dir", encoding="utf-8")
    real_state = State()
    real_state.config_path = str(tmp_path / "sessions.json")
    real_state._client = MagicMock()
    real_state._client.assign.return_value = PostAssignmentResponse.model_construct(
        endpoint="ep-1",
        runtime_proxy_info=RuntimeProxyInfo(
            token="tok", tokenExpiresInSeconds=3600, url="https://url"
        ),
    )
    mocker.patch.object(common, "state", real_state)

    session_cmd.new(session="box")
    new_err = capsys.readouterr().err
    assert "warning: could not write session history" in new_err
    assert real_state.store.get("box") is not None

    session_cmd.stop(session="box")
    stop_err = capsys.readouterr().err
    assert "warning: could not write session history" in stop_err
    assert real_state.store.get("box") is None
    real_state._client.unassign.assert_called_once_with("ep-1")


@pytest.mark.parametrize(
    "bad_name",
    [
        pytest.param("../escape", id="dotdot-slash"),
        pytest.param("a/b", id="slash"),
        pytest.param(r"a\b", id="backslash"),
        pytest.param("bad\x00name", id="nul"),
        pytest.param("", id="empty"),
        pytest.param(".", id="dot"),
        pytest.param("..", id="dotdot"),
    ],
)
def test_history_rejects_path_traversal_session_names(tmp_path, bad_name):
    work = tmp_path / "work"
    work.mkdir()
    outside = work / "escape.jsonl"
    outside.write_text('{"keep": true}\n', encoding="utf-8")
    if os.name == "posix":
        outside.chmod(0o644)
    log_dir = work / "history"
    logger = HistoryLogger(log_dir=str(log_dir), tighten_existing=False)

    with pytest.raises(ValueError, match="invalid session name for history log"):
        logger.log_event(bad_name, SSH_AUTO_CREATE, {})
    with pytest.raises(ValueError, match="invalid session name for history log"):
        logger.get_history(bad_name)
    with pytest.raises(ValueError, match="invalid session name for history log"):
        logger.last_termination_reason(bad_name)
    with pytest.raises(ValueError, match="invalid session name for history log"):
        logger.uncleared_auto_creates(bad_name)

    assert not log_dir.exists()
    assert outside.read_text(encoding="utf-8") == '{"keep": true}\n'
    if os.name == "posix":
        assert stat.S_IMODE(outside.stat().st_mode) == 0o644
    assert sorted(p.name for p in work.iterdir()) == ["escape.jsonl"]


@pytest.mark.parametrize(
    ("session_name", "block_history_dir"),
    [
        pytest.param("a/b", False, id="invalid-name"),
        pytest.param("box", True, id="unwritable-history-dir"),
    ],
)
def test_prune_session_warns_and_removes_when_history_write_fails(
    tmp_path, capsys, session_name, block_history_dir
):
    if block_history_dir:
        (tmp_path / "history").write_text("not a dir", encoding="utf-8")
    state = State()
    state.config_path = str(tmp_path / "sessions.json")
    session = SessionState(
        name=session_name,
        token="tok",
        url="https://url",
        endpoint="ep-1",
    )
    state.store.add(session)
    state._sessions = {session_name: session}

    state.prune_session(session_name)

    err = capsys.readouterr().err
    assert "warning: could not write session history" in err
    assert state.store.get(session_name) is None
    assert session_name not in state._sessions


@pytest.mark.parametrize("filename", [".jsonl", "..jsonl", "...jsonl"])
def test_history_init_tighten_existing_handles_dot_jsonl_files(tmp_path, filename):
    target = tmp_path / filename
    target.write_text('{"event_type": "execution"}\n', encoding="utf-8")
    if os.name == "posix":
        target.chmod(0o644)

    HistoryLogger(log_dir=str(tmp_path), tighten_existing=True)

    if os.name == "posix":
        assert stat.S_IMODE(target.stat().st_mode) == 0o600
