import asyncio
import json
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import requests
from typer.testing import CliRunner

from better_colab.cli import app
from better_colab.controller import ControllerServer
from better_colab.controller_client import ControllerClient
from better_colab.keep_alive import KeepAliveManager
from better_colab.models import ControllerStatus, SessionHealthResult
from better_colab.protocol import INTERNAL_PROTOCOL_VERSION
from better_colab.session_manager import SessionManager
from better_colab.storage import DurableStore, ProfileSpec, StatePaths
from colab_cli.client import Client, ColabRequestError, DEFAULT_HTTP_TIMEOUT, Prod


runner = CliRunner()


def _profile(tmp_path, provider: str = "oauth2") -> ProfileSpec:
    return ProfileSpec.from_values(
        config_path=tmp_path / "sessions.json",
        auth_provider=provider,
        oauth_config_path=tmp_path / "oauth.json",
    )


def _rpc(method: str, params: dict) -> dict:
    return {
        "protocol_version": INTERNAL_PROTOCOL_VERSION,
        "request_id": f"req-{method}",
        "method": method,
        "params": params,
    }


def test_keep_alive_manager_pings_idempotently_and_cancels(tmp_path):
    profile = _profile(tmp_path)
    pings: list[tuple[str, str]] = []

    async def scenario():
        loop = asyncio.get_running_loop()
        manager = KeepAliveManager(
            loop=loop,
            verify_session=lambda *_args: True,
            ping=lambda prof, endpoint: pings.append((prof.profile_id, endpoint)),
            interval_seconds=0.02,
        )
        try:
            manager.ensure(profile, "trainer", "ep-1", "gen-1")
            manager.ensure(profile, "trainer", "ep-1", "gen-1")
            assert manager.active_count == 1
            await asyncio.sleep(0.08)
            snap = manager.snapshot(profile, "trainer")
            assert snap is not None
            assert snap["keep_alive_active"] is True
            assert snap["keep_alive_last_at"] is not None
            assert snap["keep_alive_error"] is None
            assert len(pings) >= 2

            manager.cancel(profile, "trainer")
            await asyncio.sleep(0.03)
            count_after_cancel = len(pings)
            await asyncio.sleep(0.05)
            assert manager.active_count == 0
            assert manager.snapshot(profile, "trainer") is None
            assert len(pings) == count_after_cancel
        finally:
            await manager.close()

    asyncio.run(scenario())


def test_keep_alive_manager_sanitizes_errors_backs_off_and_stops_on_4xx(tmp_path):
    profile = _profile(tmp_path)
    canary = "CANARY-bearer-secret-42"
    outcomes = iter(
        [
            requests.ConnectionError(f"https://colab.research.google.com/?token={canary}"),
            ColabRequestError(
                f"Authorization: Bearer {canary}",
                request=SimpleNamespace(),
                response=SimpleNamespace(status_code=503, reason="Unavailable"),
                response_body=canary,
            ),
            None,
            ColabRequestError(
                f"Gone {canary}",
                request=SimpleNamespace(),
                response=SimpleNamespace(status_code=404, reason="Not Found"),
                response_body=canary,
            ),
            ColabRequestError(
                f"Gone again {canary}",
                request=SimpleNamespace(),
                response=SimpleNamespace(status_code=404, reason="Not Found"),
                response_body=canary,
            ),
        ]
    )

    def fake_ping(_profile, _endpoint):
        nxt = next(outcomes)
        if nxt is not None:
            raise nxt

    async def scenario():
        loop = asyncio.get_running_loop()
        manager = KeepAliveManager(
            loop=loop,
            verify_session=lambda *_args: True,
            ping=fake_ping,
            interval_seconds=0.02,
        )
        try:
            manager.ensure(profile, "trainer", "ep-1", "gen-1")
            # Wait through 503 + recovery + two 404s
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                snap = manager.snapshot(profile, "trainer")
                if snap and snap["keep_alive_active"] is False:
                    break
                await asyncio.sleep(0.02)
            snap = manager.snapshot(profile, "trainer")
            assert snap is not None
            assert snap["keep_alive_active"] is False
            assert snap["keep_alive_error"] == "HTTP_404"
            assert canary not in json.dumps(snap)
            assert manager.active_count == 0
        finally:
            await manager.close()

    asyncio.run(scenario())


def test_keep_alive_manager_honors_max_idle_and_touch(tmp_path):
    profile = _profile(tmp_path)

    async def scenario():
        loop = asyncio.get_running_loop()
        manager = KeepAliveManager(
            loop=loop,
            verify_session=lambda *_args: True,
            ping=lambda *_args: None,
            interval_seconds=0.01,
            max_idle_seconds=0.05,
        )
        try:
            manager.ensure(profile, "trainer", "ep-1", "gen-1")
            await asyncio.sleep(0.03)
            manager.touch(profile, "trainer")
            await asyncio.sleep(0.03)
            # Still alive immediately after touch refreshed idle window
            assert manager.snapshot(profile, "trainer")["keep_alive_active"] is True
            await asyncio.sleep(0.08)
            snap = manager.snapshot(profile, "trainer")
            assert snap["keep_alive_active"] is False
            assert snap["keep_alive_error"] == "MAX_DURATION_REACHED"
        finally:
            await manager.close()

    asyncio.run(scenario())


def test_session_manager_with_keep_alive_avoids_subprocess_and_log_files(
    mocker, tmp_path
):
    paths = StatePaths(state_dir=tmp_path / "state", runtime_dir=tmp_path / "run")
    profile = _profile(tmp_path)
    keep_alive = MagicMock()
    with DurableStore(paths=paths, profile=profile) as store:
        coordinator = MagicMock()
        manager = SessionManager(store.view(profile), coordinator, keep_alive=keep_alive)
        control = mocker.patch.object(manager, "_control_client").return_value
        assignment = SimpleNamespace(
            endpoint="ep-1",
            runtime_proxy_info=SimpleNamespace(url="https://vm", token="secret"),
        )
        control.assign.return_value = assignment
        control.list_assignments.return_value = [assignment]
        spawn_spy = mocker.patch.object(manager, "_spawn_keep_alive")

        summary = manager.ensure_session("trainer")
        assert summary.endpoint == "ep-1"
        spawn_spy.assert_not_called()
        keep_alive.ensure.assert_called_once()
        stored = store.get_session("trainer")
        assert stored is not None
        assert stored.keep_alive_pid is None
        assert list(paths.state_dir.glob("keep-alive-*.log")) == []

        control.list_assignments.return_value = []
        manager.stop_session("trainer")
        keep_alive.cancel.assert_called_once_with(profile, "trainer")


def test_controller_rearms_keep_alive_on_restart_and_pings_without_holding_locks(
    tmp_path,
):
    paths = StatePaths(state_dir=tmp_path / "s", runtime_dir=tmp_path / "r")
    profile = _profile(tmp_path)
    with DurableStore(paths=paths, profile=profile) as store:
        store.upsert_session(
            name="trainer",
            endpoint="ep-1",
            backend_url="https://runtime.example",
            runtime_token="secret",
            hardware="CPU",
        )

    entered = threading.Event()
    release = threading.Event()
    ping_calls = 0

    def gated_ping(_profile, _endpoint):
        nonlocal ping_calls
        ping_calls += 1
        entered.set()
        assert release.wait(2)

    async def scenario():
        server = ControllerServer(
            paths=paths,
            keep_alive_interval=0.02,
            keep_alive_ping=gated_ping,
        )
        await server.start()
        try:
            assert server._status()["active_keep_alives"] == 1
            assert await asyncio.to_thread(entered.wait, 2)
            # While the ping is blocked in flight, both the lifecycle lock and
            # session.status on the SAME session must be unblocked.
            lock = server._lifecycle_for(profile, "trainer")
            assert lock.acquire(blocking=False) is True
            lock.release()
            status = await asyncio.wait_for(
                server._dispatch(
                    _rpc(
                        "session.status",
                        {
                            **ControllerClient._profile_params(profile),
                            "name": "trainer",
                        },
                    )
                ),
                timeout=0.5,
            )
            assert status["keep_alive_active"] is True
            release.set()
            await asyncio.sleep(0.04)
            after = await server._dispatch(
                _rpc(
                    "session.status",
                    {
                        **ControllerClient._profile_params(profile),
                        "name": "trainer",
                    },
                )
            )
            assert after["keep_alive_last_at"] is not None
            assert ping_calls >= 1
        finally:
            release.set()
            await server.close()

    asyncio.run(scenario())


def test_cli_rendering_shows_keep_alive_fields(mocker):
    mocker.patch(
        "better_colab.durable_commands.BetterColabClient.session_status",
        return_value=SessionHealthResult(
            name="trainer",
            endpoint="ep-1",
            hardware="CPU",
            variant="DEFAULT",
            controller_alive=True,
            backend_alive=True,
            kernel_connected=True,
            kernel_execution_ready=True,
            kernel_probe_at="2026-11-30T00:00:00Z",
            kernel_probe_latency_ms=10.0,
            kernel_probe_error=None,
            keep_alive_active=True,
            keep_alive_interval_seconds=60.0,
            keep_alive_last_at="2026-11-30T00:01:00Z",
            runtime_token_expires_at="2026-11-30T01:00:00Z",
        ),
    )
    mocker.patch(
        "better_colab.controller_commands.BetterColabClient.controller_status",
        return_value=ControllerStatus(
            controller_alive=True,
            pid=1234,
            protocol_version=INTERNAL_PROTOCOL_VERSION,
            active_executions=0,
            active_keep_alives=2,
        ),
    )

    sess_res = runner.invoke(app, ["session", "status", "trainer"])
    ctrl_res = runner.invoke(app, ["controller", "status"])

    assert sess_res.exit_code == 0
    assert "Keep-alive: active" in sess_res.stdout
    assert "Token expires: 2026-11-30T01:00:00Z" in sess_res.stdout
    assert ctrl_res.exit_code == 0
    assert "Active keep-alives: 2" in ctrl_res.stdout


def test_colab_client_applies_default_http_timeout():
    mock_session = MagicMock()
    resp = MagicMock()
    resp.ok = True
    resp.text = ")]}'\n" + json.dumps({"assignments": []})
    mock_session.request.return_value = resp

    client = Client(Prod(), mock_session)
    client.list_assignments()

    assert mock_session.request.call_args.kwargs["timeout"] == DEFAULT_HTTP_TIMEOUT


def test_legacy_keep_alive_rpc_releases_lifecycle_lock_before_ping(
    tmp_path, monkeypatch
):
    paths = StatePaths(state_dir=tmp_path / "s", runtime_dir=tmp_path / "r")
    profile = _profile(tmp_path)
    with DurableStore(paths=paths, profile=profile) as store:
        stored = store.upsert_session(
            name="trainer",
            endpoint="ep-1",
            backend_url="https://runtime.example",
            runtime_token="secret",
            hardware="CPU",
        )
        generation = stored.generation

    entered = threading.Event()
    release = threading.Event()

    def slow_keep_alive(_endpoint):
        entered.set()
        assert release.wait(2)

    control = MagicMock()
    control.keep_alive_assignment.side_effect = slow_keep_alive
    monkeypatch.setattr(SessionManager, "_control_client", lambda self: control)

    async def scenario():
        server = ControllerServer(paths=paths, keep_alive_interval=60.0)
        await server.start()
        try:
            rpc_task = asyncio.create_task(
                server._dispatch(
                    _rpc(
                        "session.keep_alive",
                        {
                            **ControllerClient._profile_params(profile),
                            "name": "trainer",
                            "endpoint": "ep-1",
                            "generation": generation,
                        },
                    )
                )
            )
            assert await asyncio.to_thread(entered.wait, 2)
            lock = server._lifecycle_for(profile, "trainer")
            assert lock.acquire(blocking=False) is True
            lock.release()
            release.set()
            res = await rpc_task
            assert res == {"continue": True}
        finally:
            release.set()
            await server.close()

    asyncio.run(scenario())


def test_keep_alive_manager_invokes_refresh_token_and_survives_transient_error(
    tmp_path,
):
    profile = _profile(tmp_path)
    calls = 0

    def flaky_refresh(_profile, _name):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise requests.ConnectionError("transient refresh error")

    async def scenario():
        loop = asyncio.get_running_loop()
        manager = KeepAliveManager(
            loop=loop,
            verify_session=lambda *_args: True,
            ping=lambda *_args: None,
            refresh_token=flaky_refresh,
            interval_seconds=0.02,
        )
        try:
            manager.ensure(profile, "trainer", "ep-1", "gen-1")
            await asyncio.sleep(0.08)
            snap = manager.snapshot(profile, "trainer")
            assert snap is not None
            assert snap["keep_alive_active"] is True
            assert snap["keep_alive_error"] is None
            assert calls >= 2
        finally:
            await manager.close()

    asyncio.run(scenario())


def test_controller_refreshes_expiring_token_via_keep_alive_connection_and_health(
    tmp_path, monkeypatch
):
    from datetime import datetime, timedelta, timezone

    paths = StatePaths(state_dir=tmp_path / "s", runtime_dir=tmp_path / "r")
    profile = _profile(tmp_path)
    soon = (datetime.now(timezone.utc) + timedelta(minutes=2)).isoformat().replace(
        "+00:00", "Z"
    )
    canary = "CANARY-FRESH-PROXY-TOKEN"
    with DurableStore(paths=paths, profile=profile) as store:
        store.upsert_session(
            name="trainer",
            endpoint="ep-1",
            backend_url="https://runtime.example",
            runtime_token="old-token",
            hardware="CPU",
            runtime_token_expires_at=soon,
        )

    control = MagicMock()
    control.refresh_runtime_proxy_info.return_value = SimpleNamespace(
        url="https://refreshed.example",
        token=canary,
        token_expires_in_seconds=3600,
    )
    monkeypatch.setattr(SessionManager, "_control_client", lambda self: control)

    async def scenario():
        server = ControllerServer(
            paths=paths,
            keep_alive_interval=0.02,
            keep_alive_ping=lambda *_args: None,
        )
        await server.start()
        try:
            deadline = time.monotonic() + 1.5
            while time.monotonic() < deadline:
                if control.refresh_runtime_proxy_info.call_count >= 1:
                    break
                await asyncio.sleep(0.02)
            assert control.refresh_runtime_proxy_info.call_count >= 1

            status = await server._dispatch(
                _rpc(
                    "session.status",
                    {
                        **ControllerClient._profile_params(profile),
                        "name": "trainer",
                    },
                )
            )
            assert status["runtime_token_expires_at"] is not None
            assert canary not in json.dumps(status)

            conn = await server._dispatch(
                _rpc(
                    "session.connection.refresh",
                    {
                        **ControllerClient._profile_params(profile),
                        "name": "trainer",
                        "force": True,
                    },
                )
            )
            assert conn["runtime_token"] == canary
            assert conn["backend_url"] == "https://refreshed.example"
        finally:
            await server.close()

    asyncio.run(scenario())


def test_session_connection_auto_refreshes_and_client_refresh_calls_rpc(
    tmp_path, monkeypatch, mocker
):
    from datetime import datetime, timedelta, timezone
    from better_colab import BetterColabClient, BetterColabError

    paths = StatePaths(state_dir=tmp_path / "s", runtime_dir=tmp_path / "r")
    profile = _profile(tmp_path)
    now = datetime.now(timezone.utc)
    iso = lambda dt: dt.isoformat().replace("+00:00", "Z")  # noqa: E731
    with DurableStore(paths=paths, profile=profile) as store:
        store.upsert_session(
            name="trainer",
            endpoint="ep-1",
            backend_url="https://runtime.example",
            runtime_token="still-valid-tok",
            hardware="CPU",
            runtime_token_expires_at=iso(now + timedelta(minutes=3)),
        )

    control = MagicMock()
    control.refresh_runtime_proxy_info.side_effect = requests.ConnectionError("net hiccup")
    monkeypatch.setattr(SessionManager, "_control_client", lambda self: control)

    async def scenario():
        server = ControllerServer(paths=paths, keep_alive_interval=60.0)
        await server.start()
        try:
            # Near expiry + transient error -> falls back to still-valid token
            conn = await server._dispatch(
                _rpc(
                    "session.connection",
                    {**ControllerClient._profile_params(profile), "name": "trainer"},
                )
            )
            assert conn["runtime_token"] == "still-valid-tok"

            # Already expired + transient error -> propagates TOKEN_REFRESH_FAILED
            with server._profile_store(profile) as store:
                store.update_session_runtime_token(
                    "trainer",
                    runtime_token="expired-tok",
                    runtime_token_expires_at=iso(now - timedelta(seconds=10)),
                )
            try:
                await server._dispatch(
                    _rpc(
                        "session.connection",
                        {**ControllerClient._profile_params(profile), "name": "trainer"},
                    )
                )
            except BetterColabError as err:
                assert err.error.code == "TOKEN_REFRESH_FAILED"
            else:
                raise AssertionError("Expected TOKEN_REFRESH_FAILED when expired")

            # Recovery once token endpoint succeeds
            control.refresh_runtime_proxy_info.side_effect = None
            control.refresh_runtime_proxy_info.return_value = SimpleNamespace(
                url="https://recovered.example",
                token="recovered-tok",
                token_expires_in_seconds=3600,
            )
            conn2 = await server._dispatch(
                _rpc(
                    "session.connection",
                    {**ControllerClient._profile_params(profile), "name": "trainer"},
                )
            )
            assert conn2["runtime_token"] == "recovered-tok"
            assert conn2["backend_url"] == "https://recovered.example"
        finally:
            await server.close()

    asyncio.run(scenario())

    pub = BetterColabClient(
        config_path=profile.config_path,
        auth_provider=profile.auth_provider,
        oauth_config_path=profile.oauth_config_path,
        paths=paths,
    )
    rpc_mock = mocker.patch.object(
        pub,
        "_rpc",
        return_value={
            "profile_id": profile.profile_id,
            "name": "trainer",
            "endpoint": "ep-1",
            "backend_url": "https://recovered.example",
            "runtime_token": "forced-tok",
            "variant": "DEFAULT",
            "hardware": "CPU",
            "created_at": iso(now),
            "updated_at": iso(now),
            "generation": "legacy",
            "runtime_token_expires_at": iso(now + timedelta(hours=1)),
        },
    )
    refreshed = pub._refresh_session_connection("trainer", force=True)
    assert refreshed.runtime_token == "forced-tok"
    rpc_mock.assert_called_once_with(
        "session.connection.refresh", name="trainer", force=True
    )

