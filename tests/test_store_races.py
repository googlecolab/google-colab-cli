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

from concurrent.futures import ThreadPoolExecutor
import contextlib
from datetime import datetime, timedelta, timezone
import json
import threading
from unittest.mock import DEFAULT

import pytest
import session_fakes as fakes
import websocket
from typer.testing import CliRunner

from colab_cli import state as state_module
from colab_cli.cli import app
from colab_cli.commands import ssh as ssh_module
from colab_cli.state import AttachConflictError, StateStore, cli_command

runner = CliRunner()
JOB = ("job", "job-ep", False)


def _store_for(real_state, tmp_path, mocker, *assigned):
    store = real_state._store = StateStore(str(tmp_path / "sessions.json"))
    fakes.use_guarded_client(real_state, mocker, fakes.AssignmentsSession(*assigned))
    return store


@pytest.mark.parametrize(
    ("concurrent", "unassigned"),
    [
        (("job", "nb-ep", True), {"job-ep"}),
        (("att", "job-ep", True), set()),
        (("job", "job-ep", True), set()),
    ],
    ids=["same-name-other-ep", "other-name-same-ep", "same-name-same-ep"],
)
def test_rm_reads_store_once_and_keeps_attached(
    real_state, tmp_path, mocker, concurrent, unassigned
):
    store = _store_for(real_state, tmp_path, mocker, "job-ep", "nb-ep")
    store.add(fakes.fresh_session(*JOB))
    mocker.patch.object(ssh_module, "_resolve_pubkey", return_value="pk", autospec=True)
    mocker.patch.object(ssh_module, "_install_rm_signal_handlers", autospec=True)
    mocker.patch.object(websocket.WebSocket, "connect", autospec=True)
    real_get, reads = store.get, []

    def get_then_attach(name):
        found = real_get(name)
        if not reads:
            StateStore(store.path).add(fakes.fresh_session(*concurrent))
        reads.append(name)
        return found

    def _patch_get_during_bridge(_ws: object) -> int:
        mocker.patch.object(
            store,
            "get",
            side_effect=get_then_attach,
            autospec=True,
        )
        return 0

    mocker.patch.object(
        ssh_module,
        "_bridge_proxy_mode",
        side_effect=_patch_get_during_bridge,
        autospec=True,
    )

    result = runner.invoke(app, ["ssh", "--proxy-mode", "--rm", "-s", "job"])

    assert result.exit_code == 0, result.output
    assert reads == ["job"]
    assert fakes.unassigned_endpoints(real_state) == unassigned
    saved = StateStore(store.path).get(concurrent[0])
    assert saved is not None and saved.attached and saved.endpoint == concurrent[1]


def test_prune_keeps_concurrent_attached_record(real_state, tmp_path, mocker):
    store = _store_for(real_state, tmp_path, mocker)
    expired = fakes.fresh_session(*JOB)
    expired.token_expires_at = datetime.now(timezone.utc) - timedelta(hours=1)
    store.add(expired)
    real_req = real_state.client.session.request

    def attach_before_request(method, url, **kwargs):
        StateStore(store.path).add(fakes.fresh_session("job", "nb-ep", True))
        return real_req(method, url, **kwargs)

    real_state.client.session.request = attach_before_request

    assert real_state.get_session("job", ignore_missing_session=True) is None
    saved = StateStore(store.path).get("job")
    assert saved is not None and saved.attached and saved.endpoint == "nb-ep"


def _install_pre_listing(local_state, mocker, write_fn):
    write_fn()
    mocker.patch.object(websocket.WebSocket, "connect", autospec=True)


def _install_during_listing(local_state, mocker, write_fn):
    def write_on_request(*_args, **_kwargs):
        write_fn()
        return DEFAULT

    mocker.patch.object(
        local_state.client.session,
        "request",
        wraps=local_state.client.session.request,
        side_effect=write_on_request,
        autospec=True,
    )
    mocker.patch.object(websocket.WebSocket, "connect", autospec=True)


def _install_during_handshake(local_state, mocker, write_fn):
    mocker.patch.object(
        websocket.WebSocket, "connect", side_effect=write_fn, autospec=True
    )


@pytest.mark.parametrize(
    "install",
    [_install_pre_listing, _install_during_listing, _install_during_handshake],
    ids=["pre-listing", "listing", "handshake"],
)
@pytest.mark.parametrize(
    "record",
    [("att-ep", "m", False), ("mine", "att-ep", False), ("att-ep", "o", True)],
    ids=["cli-name", "cli-endpoint", "attached-name"],
)
def test_attach_refuses_clash_under_lock(real_state, tmp_path, mocker, record, install):
    store = _store_for(real_state, tmp_path, mocker, "att-ep")
    mocker.patch.object(ssh_module, "_resolve_pubkey", return_value="pk", autospec=True)
    bridge = mocker.patch.object(
        ssh_module, "_bridge_proxy_mode", return_value=0, autospec=True
    )
    written = []

    def write(*_args, **_kwargs):
        if not written:
            StateStore(store.path).add(fakes.fresh_session(*record))
            written.append((tmp_path / "sessions.json").read_bytes())

    install(real_state, mocker, write)
    result = runner.invoke(app, ["ssh", "--proxy-mode", "--attach", "att-ep"])

    assert result.exit_code == 1, result.output
    assert cli_command("stop" if record[2] else "ssh", record[0]) in result.output
    assert (tmp_path / "sessions.json").read_bytes() == written[0]
    bridge.assert_not_called()


def _write_keyed(tmp_path, rows):
    p = tmp_path / "sessions.json"
    recs = {k: fakes.fresh_session(*r).model_dump(mode="json") for k, *r in rows}
    p.write_text(json.dumps(recs))
    return StateStore(str(p)), p


@pytest.mark.parametrize(
    ("rows", "expected"),
    [
        ([("s", "s", "x", 1), ("k1", "s", "a", 1)], {"s": "x", "k1": "a"}),
        ([("k1", "s", "a", 1)], {"k1": "a"}),
        ([("x", "s", "1", 1), ("y", "s", "2", 1)], {"x": "1", "y": "2", "a": "a"}),
    ],
    ids=["known-key-differs", "refresh-own-key", "two-keys-share-name"],
)
def test_save_attached_preserves_file_keys(tmp_path, rows, expected):
    store, path = _write_keyed(tmp_path, rows)
    updated = fakes.fresh_session("a", "a", True).model_copy(update={"token": "t2"})
    store.save_attached(updated)

    saved = json.loads(path.read_text())
    assert {k: r["endpoint"] for k, r in saved.items()} == expected
    assert saved[next(k for k, ep in expected.items() if ep == "a")]["token"] == "t2"


@pytest.mark.parametrize(
    ("rows", "verb", "ref"),
    [
        ([("a-ep", "other", "o-ep", 0)], "ssh", "a-ep"),
        ([("other", "a-ep", "o-ep", 0)], "ssh", "other"),
        ([("k", "n", "a-ep", 0)], "ssh", "k"),
        ([("a-ep", "a-ep", "o", 0), ("att", "att", "a-ep", 1)], "ssh", "a-ep"),
        ([("a-ep", "zzz", "x-ep", 1)], "stop", "a-ep"),
        ([("k1", "a-ep", "x-ep", 1)], "stop", "k1"),
    ],
    ids=["cli-key", "cli-name", "cli-ep", "cli-while-known", "att-key", "att-name"],
)
def test_save_attached_refuses_clashes_without_overwriting(tmp_path, rows, verb, ref):
    store, path = _write_keyed(tmp_path, rows)
    before = path.read_bytes()
    with pytest.raises(AttachConflictError) as exc:
        store.save_attached(fakes.fresh_session("a-ep", "a-ep", True))

    assert cli_command(verb, ref) in str(exc.value)
    assert path.read_bytes() == before


def test_concurrent_attached_saves_serialize_under_lock(tmp_path, mocker):
    path, barrier = str(tmp_path / "sessions.json"), threading.Barrier(2, timeout=0.2)
    real_target = state_module.attached_target

    def meet(*args):
        with contextlib.suppress(threading.BrokenBarrierError):
            barrier.wait()
        return real_target(*args)

    def save(ep):
        StateStore(path).save_attached(fakes.fresh_session(ep, ep, True))

    mocker.patch.object(
        state_module, "attached_target", side_effect=meet, autospec=True
    )
    with ThreadPoolExecutor(2) as pool:
        list(pool.map(save, ("a", "b"), timeout=5))
    assert barrier.broken
    assert sorted(json.loads((tmp_path / "sessions.json").read_text())) == ["a", "b"]
