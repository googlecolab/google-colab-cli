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

import pytest
import session_fakes as fakes
import websocket
from typer.testing import CliRunner

from colab_cli.cli import app
from colab_cli.commands import ssh as ssh_module
from colab_cli.state import StateStore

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
    mocker.patch.object(ssh_module, "_resolve_pubkey", return_value="pk")
    mocker.patch.object(ssh_module, "_install_rm_signal_handlers")
    mocker.patch.object(websocket.WebSocket, "connect")
    real_get, reads = store.get, []

    def get_then_attach(name):
        found = real_get(name)
        if not reads:
            StateStore(store.path).add(fakes.fresh_session(*concurrent))
        reads.append(name)
        return found

    mocker.patch.object(
        ssh_module,
        "_bridge_proxy_mode",
        side_effect=lambda _ws: (
            mocker.patch.object(store, "get", side_effect=get_then_attach) and 0
        ),
    )

    result = runner.invoke(app, ["ssh", "--proxy-mode", "--rm", "-s", "job"])

    assert result.exit_code == 0, result.output
    assert reads == ["job"]
    assert fakes.unassigned_endpoints(real_state) == unassigned
    saved = StateStore(store.path).get(concurrent[0])
    assert saved is not None and saved.attached and saved.endpoint == concurrent[1]
