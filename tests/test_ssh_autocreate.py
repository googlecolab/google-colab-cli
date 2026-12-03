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

"""Tests for `colab ssh` auto-create + --proxy-mode flag behavior.

Bare `colab ssh` (no -s): ssh into the single existing session, auto-create one
when there are none, or error when there are several. `--gpu/--tpu` pass through
to an auto-created runtime (and are ignored otherwise); `--rm` stops a runtime
this command created. In --proxy-mode every flag still applies: `-s NAME`
creates the session if missing, and --rm stops the bridged session on
disconnect (installing SIGHUP/SIGTERM/SIGINT handlers so teardown survives the
way OpenSSH ends a ProxyCommand).
"""

from unittest.mock import MagicMock, create_autospec

from click import unstyle
from colab_cli.cli import app
from colab_cli.commands import session as session_cmd
from colab_cli.commands import ssh as ssh_module
from colab_cli.runtime import ColabRuntime
from colab_cli.state import SessionState, StateStore
import pytest
from typer.testing import CliRunner
import typer

runner = CliRunner()


def _make_session(
    name: str = "auto1",
    url: str = "https://abc.colab.googleusercontent.com",
    token: str = "TOK",
    endpoint: str = "ep1",
):
    s = MagicMock()
    s.name = name
    s.url = url
    s.token = token
    s.endpoint = endpoint
    s.attached = False
    return s


def _patch_interactive(mocker):
    mocker.patch.object(
        ssh_module, "_resolve_pubkey", return_value="ssh-ed25519 AAAA u@h"
    )
    return mocker.patch.object(ssh_module, "_run_interactive_ssh", return_value=0)


def _patch_proxy(mocker, *, patch_bridge: bool = True):
    mocker.patch.object(
        ssh_module, "_resolve_pubkey", return_value="ssh-ed25519 AAAA u@h"
    )
    mocker.patch.object(ssh_module, "_connect_websocket", return_value=MagicMock())
    if patch_bridge:
        mocker.patch.object(
            ssh_module, "_bridge_proxy_mode", return_value=0, autospec=True
        )


# --- bare `colab ssh`: create / reuse / ambiguous ---------------------------


@pytest.mark.parametrize(
    ("sessions", "resolve_raises", "gpu", "expect_create", "expect_ok"),
    [
        ({}, False, None, True, True),
        ({}, False, "T4", True, True),
        ({"only": 1}, False, None, False, True),
        ({"a": 1, "b": 1}, True, None, False, False),
    ],
    ids=["zero-creates", "zero-creates-gpu", "one-reuses", "many-errors"],
)
def test_bare_ssh_session_resolution(
    mock_common_state,
    mocker,
    sessions,
    resolve_raises,
    gpu,
    expect_create,
    expect_ok,
):
    mock_common_state.store.list.return_value = sessions
    sess = _make_session()
    mock_common_state.store.get.return_value = sess
    if resolve_raises:
        mock_common_state.resolve_session.side_effect = typer.Exit(1)
    else:
        mock_common_state.resolve_session.return_value = "only"

    new = mocker.patch("colab_cli.commands.session.new")
    interactive = _patch_interactive(mocker)

    args = ["ssh"] + (["--gpu", gpu] if gpu else [])
    result = runner.invoke(app, args)

    if expect_ok:
        assert result.exit_code == 0
        interactive.assert_called_once_with(sess, None, session_key="only")
    else:
        assert result.exit_code != 0
        interactive.assert_not_called()

    if expect_create:
        new.assert_called_once()
        assert new.call_args.kwargs.get("gpu") == gpu
        assert new.call_args.kwargs.get("tpu") is None
        assert new.call_args.kwargs.get("high_mem") is False
    else:
        new.assert_not_called()


def test_bare_ssh_forwards_high_mem_on_autocreate(mock_common_state, mocker):
    mock_common_state.store.list.return_value = {}
    sess = _make_session()
    mock_common_state.store.get.return_value = sess
    new = mocker.patch("colab_cli.commands.session.new")
    _patch_interactive(mocker)

    result = runner.invoke(app, ["ssh", "--gpu", "A100", "--high-mem"])
    assert result.exit_code == 0
    new.assert_called_once()
    assert new.call_args.kwargs == {
        "session": new.call_args.kwargs["session"],
        "gpu": "A100",
        "tpu": None,
        "high_mem": True,
    }


# --- --proxy-mode -s NAME: create-if-missing / reuse ------------------------


@pytest.mark.parametrize(
    ("exists", "gpu", "expect_new"),
    [
        (False, None, True),
        (False, "T4", True),
        (True, None, False),
    ],
    ids=["missing-creates", "missing-creates-gpu", "existing-reuses"],
)
def test_proxy_mode_create_or_reuse(mock_common_state, mocker, exists, gpu, expect_new):
    created = _make_session("colab")
    if exists:
        mock_common_state.store.get.return_value = created
        mock_common_state.resolve_session.return_value = "colab"
    else:
        mock_common_state.store.get.return_value = None

    def after_new(*a, **k):
        mock_common_state.store.get.return_value = created

    new = mocker.patch("colab_cli.commands.session.new", side_effect=after_new)
    _patch_proxy(mocker)

    args = ["ssh", "--proxy-mode", "-s", "colab"]
    if gpu:
        args += ["--gpu", gpu]
    result = runner.invoke(app, args)
    assert result.exit_code == 0

    if expect_new:
        new.assert_called_once()
        assert new.call_args.kwargs.get("session") == "colab"
        assert new.call_args.kwargs.get("gpu") == gpu
    else:
        new.assert_not_called()


def test_proxy_mode_no_session_does_not_autocreate(mock_common_state, mocker):
    """--proxy-mode with no -s does not auto-create (nothing to name)."""
    mock_common_state.store.list.return_value = {}
    mock_common_state.resolve_session.side_effect = typer.Exit(2)
    new = mocker.patch("colab_cli.commands.session.new")
    connect = mocker.patch.object(ssh_module, "_connect_websocket")
    mocker.patch.object(
        ssh_module, "_resolve_pubkey", return_value="ssh-ed25519 AAAA u@h"
    )

    result = runner.invoke(app, ["ssh", "--proxy-mode"])
    assert result.exit_code != 0
    new.assert_not_called()
    connect.assert_not_called()


# --- --gpu/--tpu ignored when not creating ----------------------------------


@pytest.mark.parametrize(
    ("extra_args", "expect_msg"),
    [
        (
            ["--proxy-mode", "-s", "colab", "--gpu", "T4"],
            "only applies to a created runtime",
        ),
        (
            ["-s", "colab", "--tpu", "v5e1"],
            "only applies to a created runtime",
        ),
    ],
    ids=["proxy-existing", "interactive-reuse"],
)
def test_gpu_tpu_ignored_when_not_creating(
    mock_common_state, mocker, extra_args, expect_msg
):
    sess = _make_session("colab")
    mock_common_state.store.get.return_value = sess
    mock_common_state.store.list.return_value = {"colab": sess}
    mock_common_state.resolve_session.return_value = "colab"
    _patch_proxy(mocker)
    mocker.patch.object(ssh_module, "_run_interactive_ssh", return_value=0)

    result = runner.invoke(app, ["ssh", *extra_args])
    assert result.exit_code == 0
    assert expect_msg in result.stderr


# --- --rm teardown ----------------------------------------------------------


@pytest.mark.parametrize(
    ("rm", "expect_stop"),
    [(True, True), (False, False)],
    ids=["rm-stops", "no-rm-keeps"],
)
def test_proxy_mode_rm_teardown(mock_common_state, mocker, rm, expect_stop):
    created = _make_session("colab-ephem")
    mock_common_state.store.get.return_value = None

    def after_new(*a, **k):
        mock_common_state.store.get.return_value = created
        mock_common_state.resolve_session.return_value = "colab-ephem"

    mocker.patch("colab_cli.commands.session.new", side_effect=after_new)
    stop = mocker.patch("colab_cli.commands.session.stop_session", autospec=True)
    mocker.patch("signal.signal")  # don't install real handlers during tests
    _patch_proxy(mocker)

    args = ["ssh", "--proxy-mode", "-s", "colab-ephem"]
    if rm:
        args.append("--rm")
    result = runner.invoke(app, args)
    assert result.exit_code == 0
    if expect_stop:
        stop.assert_called_once_with("colab-ephem")
    else:
        stop.assert_not_called()


@pytest.mark.parametrize(
    ("has_existing", "expect_stop"),
    [(False, True), (True, False)],
    ids=["autocreated-stops", "reused-keeps"],
)
def test_interactive_rm_teardown(mock_common_state, mocker, has_existing, expect_stop):
    """Interactive --rm stops only a runtime `colab ssh` auto-created."""
    if has_existing:
        sess = _make_session("only")
        mock_common_state.store.list.return_value = {"only": sess}
        mock_common_state.resolve_session.return_value = "only"
    else:
        sess = _make_session("auto-rm")
        mock_common_state.store.list.return_value = {}
        mock_common_state.resolve_session.return_value = "auto-rm"
    mock_common_state.store.get.return_value = sess

    mocker.patch("colab_cli.commands.session.new")
    stop = mocker.patch("colab_cli.commands.session.stop_session", autospec=True)
    _patch_interactive(mocker)

    result = runner.invoke(app, ["ssh", "--rm"])
    assert result.exit_code == 0
    if expect_stop:
        stop.assert_called_once_with("auto-rm")
    else:
        stop.assert_not_called()


# --- signal-handler installation (proxy-mode --rm) --------------------------


@pytest.mark.parametrize(
    ("rm", "expect_installed"),
    [(True, True), (False, False)],
    ids=["rm-installs", "no-rm-none"],
)
def test_proxy_mode_signal_handler_installation(
    mock_common_state, mocker, rm, expect_installed
):
    """--rm installs SIGHUP/SIGTERM/SIGINT handlers so teardown runs when
    OpenSSH HUPs the ProxyCommand on disconnect; without --rm, none."""
    import signal as _signal

    mock_common_state.store.get.return_value = _make_session("colab")
    mock_common_state.resolve_session.return_value = "colab"
    sigmock = mocker.patch("signal.signal")
    mocker.patch("colab_cli.commands.session.stop_session", autospec=True)
    _patch_proxy(mocker)

    args = ["ssh", "--proxy-mode", "-s", "colab"]
    if rm:
        args.append("--rm")
    result = runner.invoke(app, args)
    assert result.exit_code == 0
    if expect_installed:
        registered = {c.args[0] for c in sigmock.call_args_list}
        expected = {
            getattr(_signal, name)
            for name in ("SIGHUP", "SIGTERM", "SIGINT")
            if hasattr(_signal, name)
        }
        assert expected <= registered
    else:
        sigmock.assert_not_called()


# --- help --------------------------------------------------------------------


@pytest.mark.parametrize("force_color", [False, True])
def test_ssh_help_advertises_autocreate_flags(mocker, force_color):
    """`colab ssh --help` advertises --rm, --gpu, and --tpu."""
    mocker.patch("typer.rich_utils.FORCE_TERMINAL", force_color)
    mocker.patch("colab_cli.cli.auto_update.run_background_check")
    result = runner.invoke(app, ["ssh", "--help"])
    assert result.exit_code == 0
    for flag in ("--rm", "--gpu", "--tpu"):
        assert flag in unstyle(result.output)


def test_ssh_rm_removes_attached_session_without_stopping_runtime(
    mock_common_state, tmp_path, mocker
):
    store = StateStore(str(tmp_path / "sessions.json"))
    mock_common_state.store = store
    mock_common_state.resolve_session.side_effect = lambda name, **_: name
    mock_common_state.get_session.side_effect = lambda name, **_: store.get(name)
    created_names = []

    def attach_on_create(session=None, **_):
        assert session is not None
        created_names.append(session)
        store.add(
            SessionState(
                name=session,
                token="t",
                url="https://u",
                endpoint="ep-nb1",
                attached=True,
            )
        )

    mocker.patch(
        "colab_cli.commands.session.new", side_effect=attach_on_create, autospec=True
    )
    runtime = mocker.patch(
        "colab_cli.commands.session.ColabRuntime", create_autospec(ColabRuntime)
    )
    _patch_interactive(mocker)

    result = runner.invoke(app, ["ssh", "--rm"])

    assert result.exit_code == 0, result.output
    assert len(created_names) == 1
    name = created_names[0]
    runtime.assert_not_called()
    mock_common_state.client.unassign.assert_not_called()
    assert store.get(name) is None
    assert session_cmd.attached_not_stopped_message(name) in result.output


def test_ssh_rm_proxy_removes_shared_attached_endpoint(
    mock_common_state, tmp_path, mocker
):
    store = StateStore(str(tmp_path / "sessions.json"))
    store.add(SessionState(name="cli2", token="t", url="https://u", endpoint="ep1"))
    mock_common_state.store = store
    mock_common_state.resolve_session.side_effect = lambda name, **_: name
    mock_common_state.get_session.side_effect = lambda name, **_: store.get(name)
    runtime = mocker.patch(
        "colab_cli.commands.session.ColabRuntime", create_autospec(ColabRuntime)
    )
    mocker.patch.object(ssh_module.signal, "signal", autospec=True)
    _patch_proxy(mocker, patch_bridge=False)

    def attach_during_bridge(*_, **__):
        store.add(
            SessionState(
                name="nb1",
                token="t",
                url="https://u",
                endpoint="ep1",
                attached=True,
            )
        )
        return 0

    mocker.patch.object(
        ssh_module,
        "_bridge_proxy_mode",
        side_effect=attach_during_bridge,
        autospec=True,
    )

    result = runner.invoke(app, ["ssh", "--proxy-mode", "-s", "cli2", "--rm"])

    assert result.exit_code == 0, result.output
    runtime.assert_not_called()
    mock_common_state.client.unassign.assert_not_called()
    assert store.get("cli2") is None
    assert store.get("nb1") is not None
    assert session_cmd.attached_not_stopped_message("cli2") in result.stderr
