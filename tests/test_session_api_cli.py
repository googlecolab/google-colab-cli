import json
import logging
from types import SimpleNamespace

import pytest
from pydantic import ValidationError
from typer.testing import CliRunner

from better_colab import (
    BetterColabError,
    SessionListResult,
    SessionStopResult,
    SessionSummary,
)
from better_colab.cli import app
from better_colab.errors import ExitCode, api_error
from better_colab.storage import DurableStore, StatePaths
from colab_cli.client import ColabRequestError, PostAssignmentResponse
from datetime import UTC


runner = CliRunner()


@pytest.fixture
def client(tmp_path):
    from unittest.mock import Mock
    from better_colab.storage import ProfileSpec
    from better_colab.session_manager import SessionManager

    store = DurableStore(
        paths=StatePaths(tmp_path / "state", tmp_path / "run"),
        profile=ProfileSpec.from_values(
            config_path=tmp_path / "sessions.json",
            auth_provider="oauth2",
            oauth_config_path=tmp_path / "oauth.json",
        ),
    )
    manager = SessionManager(store.view(store.profile), Mock())
    yield manager
    store.close()


def _assignment():
    return SimpleNamespace(
        endpoint="endpoint",
        runtime_proxy_info=SimpleNamespace(
            url="https://runtime.example",
            token="secret",
        ),
    )


def _request_error(status_code):
    response = SimpleNamespace(status_code=status_code)
    return ColabRequestError(
        f"HTTP {status_code}",
        request=SimpleNamespace(),
        response=response,
    )


def test_typed_session_ensure_allocates_only_when_missing(mocker, client):
    control = mocker.patch.object(client, "_control_client").return_value
    control.assign.return_value = _assignment()
    control.list_assignments.return_value = [_assignment()]
    spawn = mocker.patch.object(client, "_spawn_keep_alive", return_value=321)

    created = client.ensure_session("training", gpu="T4")
    existing = client.ensure_session("training", gpu="T4")

    assert created == SessionSummary(
        name="training",
        endpoint="endpoint",
        hardware="T4",
        variant="GPU",
        status="ready",
    )
    assert existing == created
    control.assign.assert_called_once()
    assert control.list_assignments.call_count == 2
    control.keep_alive_assignment.assert_called_once_with("endpoint")
    spawn.assert_called_once_with(
        "training", "endpoint", client.store.get_session("training").generation
    )
    with client.store.view(client.profile) as store:
        stored = store.get_session("training")
        assert stored is not None
        assert stored.keep_alive_pid == 321
        assert stored.runtime_token == "secret"


def test_typed_session_ensure_rejects_conflicting_hardware(client):
    with pytest.raises(BetterColabError) as conflict:
        client.ensure_session("training", gpu="T4", tpu="v5e1")

    assert conflict.value.error.code == "CONFLICTING_HARDWARE"
    assert conflict.value.exit_code == 2


def test_typed_session_list_and_stop_use_durable_profile(mocker, client):
    with client.store.view(client.profile) as store:
        store.upsert_session(
            name="training",
            endpoint="endpoint",
            backend_url="https://runtime.example",
            runtime_token="secret",
            hardware="NONE",
        )
        store.update_session_keep_alive_pid("training", 987)
    terminate = mocker.patch.object(client, "_terminate_keep_alive")
    control = mocker.patch.object(client, "_control_client").return_value
    control.list_assignments.return_value = [_assignment()]
    lease = client.coordinator.acquire_session_lease
    control.list_assignments.side_effect = [[_assignment()], []]

    listed = client.list_sessions()
    stopped = client.stop_session("training")

    assert listed == SessionListResult(
        sessions=[
            SessionSummary(
                name="training",
                endpoint="endpoint",
                hardware="CPU",
                variant="DEFAULT",
            )
        ]
    )
    assert stopped == SessionStopResult(name="training", stopped=True)
    terminate.assert_called_once_with(987)
    control.unassign.assert_called_once_with("endpoint")
    lease.assert_called_once_with(client.profile, "training")
    with client.store.view(client.profile) as store:
        assert store.get_session("training") is None


def test_typed_session_list_prunes_server_absent_records(mocker, client):
    with client.store.view(client.profile) as store:
        store.upsert_session(
            name="active",
            endpoint="active-endpoint",
            backend_url="https://active.example",
            runtime_token="active-secret",
            hardware="NONE",
        )
        store.upsert_session(
            name="stale",
            endpoint="stale-endpoint",
            backend_url="https://stale.example",
            runtime_token="stale-secret",
            hardware="NONE",
        )
        store.update_session_keep_alive_pid("stale", 654)
    terminate = mocker.patch.object(client, "_terminate_keep_alive")
    control = mocker.patch.object(client, "_control_client").return_value
    control.list_assignments.return_value = [
        SimpleNamespace(endpoint="active-endpoint")
    ]

    listed = client.list_sessions()

    assert [session.name for session in listed.sessions] == ["active"]
    terminate.assert_called_once_with(654)
    with client.store.view(client.profile) as store:
        assert store.get_session("active") is not None
        assert store.get_session("stale") is None


def test_typed_session_list_preserves_state_when_server_listing_fails(
    mocker,
    client,
):
    with client.store.view(client.profile) as store:
        store.upsert_session(
            name="unverified",
            endpoint="unverified-endpoint",
            backend_url="https://unverified.example",
            runtime_token="secret",
            hardware="NONE",
        )
        store.update_session_keep_alive_pid("unverified", 765)
    terminate = mocker.patch.object(client, "_terminate_keep_alive")
    control = mocker.patch.object(client, "_control_client").return_value
    control.list_assignments.side_effect = _request_error(401)

    with pytest.raises(ColabRequestError):
        client.list_sessions()

    terminate.assert_not_called()
    with client.store.view(client.profile) as store:
        assert store.get_session("unverified") is not None


def test_typed_session_ensure_replaces_server_absent_record(mocker, client):
    with client.store.view(client.profile) as store:
        store.upsert_session(
            name="training",
            endpoint="stale-endpoint",
            backend_url="https://stale.example",
            runtime_token="stale-secret",
            hardware="NONE",
        )
        store.update_session_keep_alive_pid("training", 876)
    terminate = mocker.patch.object(client, "_terminate_keep_alive")
    control = mocker.patch.object(client, "_control_client").return_value
    control.list_assignments.return_value = []
    control.assign.return_value = _assignment()
    spawn = mocker.patch.object(client, "_spawn_keep_alive", return_value=321)

    ensured = client.ensure_session("training", gpu="T4")

    assert ensured.endpoint == "endpoint"
    assert ensured.hardware == "T4"
    assert ensured.status == "ready"
    terminate.assert_called_once_with(876)
    control.assign.assert_called_once()
    spawn.assert_called_once_with(
        "training", "endpoint", client.store.get_session("training").generation
    )
    with client.store.view(client.profile) as store:
        stored = store.get_session("training")
        assert stored is not None
        assert stored.endpoint == "endpoint"


def test_typed_session_stop_removes_local_record_when_server_is_absent(
    mocker,
    client,
):
    with client.store.view(client.profile) as store:
        store.upsert_session(
            name="stale",
            endpoint="stale-endpoint",
            backend_url="https://stale.example",
            runtime_token="stale-secret",
            hardware="NONE",
        )
        store.update_session_keep_alive_pid("stale", 987)
    terminate = mocker.patch.object(client, "_terminate_keep_alive")
    control = mocker.patch.object(client, "_control_client").return_value
    control.unassign.side_effect = _request_error(404)
    control.list_assignments.return_value = []

    stopped = client.stop_session("stale")

    assert stopped == SessionStopResult(name="stale", stopped=True)
    terminate.assert_called_once_with(987)
    with client.store.view(client.profile) as store:
        assert store.get_session("stale") is None


def test_typed_session_stop_preserves_local_record_on_server_failure(
    mocker,
    client,
):
    with client.store.view(client.profile) as store:
        store.upsert_session(
            name="uncertain",
            endpoint="uncertain-endpoint",
            backend_url="https://uncertain.example",
            runtime_token="secret",
            hardware="NONE",
        )
        store.update_session_keep_alive_pid("uncertain", 1098)
    terminate = mocker.patch.object(client, "_terminate_keep_alive")
    control = mocker.patch.object(client, "_control_client").return_value
    control.unassign.side_effect = _request_error(500)
    control.list_assignments.return_value = []

    with pytest.raises(ColabRequestError):
        client.stop_session("uncertain")

    terminate.assert_not_called()
    with client.store.view(client.profile) as store:
        assert store.get_session("uncertain") is not None


def test_session_commands_share_typed_json_models(mocker):
    ensure = mocker.patch(
        "better_colab.durable_commands.BetterColabClient.ensure_session",
        return_value=SessionSummary(
            name="training",
            endpoint="endpoint",
            hardware="CPU",
            variant="DEFAULT",
            status="ready",
        ),
    )
    mocker.patch(
        "better_colab.durable_commands.BetterColabClient.list_sessions",
        return_value=SessionListResult(sessions=[]),
    )
    mocker.patch(
        "better_colab.durable_commands.BetterColabClient.stop_session",
        return_value=SessionStopResult(name="training", stopped=True),
    )

    created = runner.invoke(
        app,
        ["session", "ensure", "training", "--format=json"],
    )
    listed = runner.invoke(app, ["session", "list", "--format=json"])
    stopped = runner.invoke(
        app,
        ["session", "stop", "training", "--format=json"],
    )

    assert created.exit_code == 0
    assert listed.exit_code == 0
    assert stopped.exit_code == 0
    assert json.loads(created.stdout)["result"]["status"] == "ready"
    assert json.loads(listed.stdout)["result"] == {"sessions": []}
    assert json.loads(stopped.stdout)["result"]["stopped"] is True
    ensure.assert_called_once_with("training", gpu=None, tpu=None)


def test_typed_session_ensure_allocation_error_captures_redacted_details(
    mocker, client, caplog
):
    canary = "CANARY-assign-secret-999"
    control = mocker.patch.object(client, "_control_client").return_value
    control.list_assignments.side_effect = [[], RuntimeError("remote list failed")]
    control.assign.side_effect = ColabRequestError(
        f"Authorization: Bearer {canary}",
        request=SimpleNamespace(),
        response=SimpleNamespace(status_code=503, reason="Service Unavailable"),
        response_body=f"<html>secret={canary}</html>",
    )

    with (
        caplog.at_level(logging.WARNING, logger="better_colab"),
        pytest.raises(BetterColabError) as raised,
    ):
        client.ensure_session("training", gpu="G4")

    err = raised.value
    assert err.error.code == "ALLOCATION_UNCERTAIN"
    assert err.exit_code == 5
    assert err.error.details is not None
    assert err.error.details["error_type"] == "ColabRequestError"
    assert err.error.details["status_code"] == 503
    assert err.error.details["reason"] == "Service Unavailable"
    assert isinstance(err.error.details["elapsed_s"], float)
    assert client.store.allocation_intent("training")["state"] == "ambiguous"
    assert canary not in repr(err.error.to_wire())
    assert canary not in caplog.text


def test_typed_session_ensure_validation_error_captures_field_locations_without_inputs(
    mocker, client, caplog
):
    canary = "CANARY-validation-secret-888"
    with pytest.raises(ValidationError) as validation_exc:
        PostAssignmentResponse.model_validate({"endpoint": "ep", "accelerator": canary})

    control = mocker.patch.object(client, "_control_client").return_value
    control.assign.side_effect = validation_exc.value

    with (
        caplog.at_level(logging.WARNING, logger="better_colab"),
        pytest.raises(BetterColabError) as raised,
    ):
        client.ensure_session("training", gpu="G4")

    err = raised.value
    assert err.error.code == "ALLOCATION_UNCERTAIN"
    assert err.error.details is not None
    assert err.error.details["error_type"] == "ValidationError"
    assert isinstance(err.error.details["validation_errors"], list)
    assert err.error.details["validation_errors"]
    assert canary not in repr(err.error.to_wire())
    assert canary not in caplog.text


def test_session_ensure_text_error_includes_details(mocker):
    mocker.patch(
        "better_colab.durable_commands.BetterColabClient.ensure_session",
        side_effect=api_error(
            "ALLOCATION_UNCERTAIN",
            "Allocation outcome is uncertain; no VM retry is permitted",
            exit_code=ExitCode.CONFLICT,
            retryable=False,
            suggested_action="list_remote_sessions_and_cleanup",
            details={
                "error_type": "ColabRequestError",
                "status_code": 503,
                "reason": "Service Unavailable",
            },
        ),
    )

    result = runner.invoke(app, ["session", "ensure", "training", "--gpu", "G4"])

    assert result.exit_code == int(ExitCode.CONFLICT)
    assert "Allocation outcome is uncertain" in result.stderr
    assert "status_code=503" in result.stderr
    assert "error_type=ColabRequestError" in result.stderr


def test_ensure_session_persists_runtime_token_expires_at(mocker, client):
    control = mocker.patch.object(client, "_control_client").return_value
    control.assign.return_value = SimpleNamespace(
        endpoint="ep-ttl",
        runtime_proxy_info=SimpleNamespace(
            url="https://runtime.example",
            token="tok-ttl",
            token_expires_in_seconds=3600,
        ),
    )
    mocker.patch.object(client, "_spawn_keep_alive", return_value=321)

    client.ensure_session("training", gpu="T4")

    stored = client.store.get_session("training")
    assert stored is not None
    assert stored.runtime_token == "tok-ttl"
    assert stored.runtime_token_expires_at is not None


def test_reconcile_sessions_rotates_runtime_token_and_url(mocker, client):
    with client.store.view(client.profile) as store:
        store.upsert_session(
            name="training",
            endpoint="ep-1",
            backend_url="https://old.example",
            runtime_token="old-token",
            hardware="NONE",
        )
    control = mocker.patch.object(client, "_control_client").return_value
    control.list_assignments.return_value = [
        SimpleNamespace(
            endpoint="ep-1",
            runtime_proxy_info=SimpleNamespace(
                url="https://new.example",
                token="rotated-token",
                token_expires_in_seconds=3600,
            ),
        )
    ]

    reconciled = client._reconcile_sessions()

    assert len(reconciled) == 1
    assert reconciled[0].runtime_token == "rotated-token"
    assert reconciled[0].backend_url == "https://new.example"
    assert reconciled[0].runtime_token_expires_at is not None
    stored = client.store.get_session("training")
    assert stored.runtime_token == "rotated-token"
    assert stored.backend_url == "https://new.example"


def test_token_needs_refresh_handles_expiry_margin_and_legacy_fallback():
    from datetime import datetime, timedelta
    from better_colab.session_manager import token_is_expired, token_needs_refresh
    from better_colab.storage import StoredSession

    now = datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC)
    iso = lambda dt: dt.isoformat().replace("+00:00", "Z")  # noqa: E731

    fresh_without_ttl = StoredSession(
        profile_id="p",
        name="s",
        endpoint="ep",
        backend_url="https://u",
        runtime_token="t",
        variant="DEFAULT",
        hardware="NONE",
        created_at=iso(now - timedelta(minutes=5)),
        updated_at=iso(now - timedelta(minutes=5)),
        runtime_token_expires_at=None,
    )
    stale_without_ttl = fresh_without_ttl.model_copy(
        update={"updated_at": iso(now - timedelta(minutes=51))}
    )
    near_expiry = fresh_without_ttl.model_copy(
        update={"runtime_token_expires_at": iso(now + timedelta(minutes=5))}
    )
    plenty_remaining = fresh_without_ttl.model_copy(
        update={"runtime_token_expires_at": iso(now + timedelta(minutes=25))}
    )
    expired = fresh_without_ttl.model_copy(
        update={"runtime_token_expires_at": iso(now - timedelta(seconds=1))}
    )

    assert token_needs_refresh(fresh_without_ttl, now=now) is False
    assert token_needs_refresh(stale_without_ttl, now=now) is True
    assert token_needs_refresh(near_expiry, now=now) is True
    assert token_needs_refresh(plenty_remaining, now=now) is False
    assert token_is_expired(near_expiry, now=now) is False
    assert token_is_expired(expired, now=now) is True


def test_refresh_session_token_rotates_and_sanitizes_failures(mocker, client, caplog):
    from datetime import datetime, timedelta

    soon = (datetime.now(UTC) + timedelta(minutes=2)).isoformat().replace(
        "+00:00", "Z"
    )
    with client.store.view(client.profile) as store:
        store.upsert_session(
            name="training",
            endpoint="ep-1",
            backend_url="https://old.example",
            runtime_token="old-token",
            hardware="A100",
            variant="GPU",
            runtime_token_expires_at=soon,
        )

    control = mocker.patch.object(client, "_control_client").return_value
    canary = "CANARY-refresh-secret-777"
    control.refresh_runtime_proxy_info.side_effect = ColabRequestError(
        f"Bearer {canary}",
        request=SimpleNamespace(),
        response=SimpleNamespace(status_code=503, reason="Service Unavailable"),
        response_body=f"token={canary}",
    )

    with (
        caplog.at_level(logging.WARNING, logger="better_colab"),
        pytest.raises(BetterColabError) as raised,
    ):
        client.refresh_session_token("training")
    assert raised.value.error.code == "TOKEN_REFRESH_FAILED"
    assert raised.value.error.retryable is True
    assert raised.value.error.details["status_code"] == 503
    assert canary not in repr(raised.value.error.to_wire())
    assert canary not in caplog.text

    control.refresh_runtime_proxy_info.side_effect = None
    control.refresh_runtime_proxy_info.return_value = SimpleNamespace(
        url="https://new.example",
        token="fresh-token",
        token_expires_in_seconds=3600,
    )
    refreshed = client.refresh_session_token("training")
    assert refreshed.runtime_token == "fresh-token"
    assert refreshed.backend_url == "https://new.example"
    assert refreshed.runtime_token_expires_at is not None

    control.refresh_runtime_proxy_info.return_value = None
    with pytest.raises(BetterColabError) as gone:
        client.refresh_session_token("training", force=True)
    assert gone.value.error.code == "SESSION_NOT_FOUND"


def test_ensure_session_clean_503_releases_intent_and_ignores_unrelated_cpu_vm(
    mocker, client
):
    client._allocation_settle_seconds = 0.0
    client._sleep = lambda _s: None
    canary = "CANARY-503-SECRET"
    control = mocker.patch.object(client, "_control_client").return_value
    # Before assign: empty; after 503: unrelated CPU VM spawned concurrently
    cpu_vm = SimpleNamespace(
        endpoint="m-s-concurrent-cpu",
        variant=0,
        accelerator="NONE",
    )
    control.list_assignments.side_effect = [[], [cpu_vm], [cpu_vm]]
    control.assign.side_effect = [
        ColabRequestError(
            f"Bearer {canary}",
            request=SimpleNamespace(),
            response=SimpleNamespace(status_code=503, reason="Service Unavailable"),
            response_body=canary,
        ),
        _assignment(),
    ]
    mocker.patch.object(client, "_spawn_keep_alive", return_value=321)

    with pytest.raises(BetterColabError) as cap_err:
        client.ensure_session("training", gpu="A100")

    assert cap_err.value.error.code == "GPU_CAPACITY_UNAVAILABLE"
    assert cap_err.value.exit_code == ExitCode.UNAVAILABLE
    assert cap_err.value.error.retryable is True
    assert cap_err.value.error.details["status_code"] == 503
    assert canary not in repr(cap_err.value.error.to_wire())
    assert client.store.allocation_intent("training")["state"] == "released"

    # Reusing the SAME session name immediately succeeds on next attempt
    created = client.ensure_session("training", gpu="A100")
    assert created.status == "ready"
    assert created.hardware == "A100"


def test_ensure_session_503_with_matching_new_endpoint_marks_ambiguous(
    mocker, client
):
    client._allocation_settle_seconds = 0.0
    client._sleep = lambda _s: None
    control = mocker.patch.object(client, "_control_client").return_value
    phantom_gpu = SimpleNamespace(
        endpoint="gpu-a100-phantom",
        variant=1,
        accelerator="A100",
    )
    control.list_assignments.side_effect = [[], [phantom_gpu]]
    control.assign.side_effect = ColabRequestError(
        "HTTP 503",
        request=SimpleNamespace(),
        response=SimpleNamespace(status_code=503, reason="Service Unavailable"),
    )

    with pytest.raises(BetterColabError) as raised:
        client.ensure_session("training", gpu="A100")

    assert raised.value.error.code == "ALLOCATION_UNCERTAIN"
    assert raised.value.error.retryable is False
    assert raised.value.error.details["new_matching_endpoints"] == ["gpu-a100-phantom"]
    assert client.store.allocation_intent("training")["state"] == "ambiguous"


def test_public_client_ensure_session_retries_with_gpu_fallback_and_never_retries_uncertain(
    mocker,
):
    from better_colab import BetterColabClient

    pub = BetterColabClient()
    mocker.patch.object(pub, "_control_client")
    rpc = mocker.patch.object(pub, "_rpc")
    sleep = mocker.patch("better_colab.client.time.sleep")

    rpc.side_effect = [
        api_error(
            "GPU_CAPACITY_UNAVAILABLE",
            "Unavailable",
            exit_code=ExitCode.UNAVAILABLE,
            retryable=True,
            suggested_action="retry_or_fallback_hardware",
            details={"status_code": 503},
        ),
        {
            "name": "training",
            "endpoint": "gpu-l4-1",
            "hardware": "L4",
            "variant": "GPU",
            "status": "ready",
        },
    ]

    summary = pub.ensure_session(
        "training", gpu="A100", gpu_fallback=["L4", "G4"], retries=1, backoff=0.5
    )
    assert summary.hardware == "L4"
    assert summary.endpoint == "gpu-l4-1"
    sleep.assert_not_called()  # fell back immediately within cycle 0
    assert [c.kwargs["gpu"] for c in rpc.call_args_list] == ["A100", "L4"]

    # Non-retryable ALLOCATION_UNCERTAIN stops immediately even with retries > 0
    rpc.reset_mock()
    rpc.side_effect = api_error(
        "ALLOCATION_UNCERTAIN",
        "Uncertain",
        exit_code=ExitCode.CONFLICT,
        retryable=False,
        suggested_action="reconcile_allocation_intents_or_cleanup",
    )
    with pytest.raises(BetterColabError) as unc:
        pub.ensure_session("training", gpu="A100", gpu_fallback=["L4"], retries=3)
    assert unc.value.error.code == "ALLOCATION_UNCERTAIN"
    assert rpc.call_count == 1

    # CLI flag forwarding check
    cli_ensure = mocker.patch(
        "better_colab.durable_commands.BetterColabClient.ensure_session",
        return_value=summary,
    )
    res = runner.invoke(
        app,
        [
            "session",
            "ensure",
            "training",
            "--gpu",
            "A100",
            "--gpu-fallback",
            "L4,G4",
            "--retries",
            "2",
            "--backoff",
            "1.5",
            "--format=json",
        ],
    )
    assert res.exit_code == 0
    cli_ensure.assert_called_once_with(
        "training",
        gpu="A100",
        tpu=None,
        gpu_fallback=["L4", "G4"],
        retries=2,
        backoff=1.5,
    )


def test_reconcile_allocation_intents_list_and_clear(mocker, client):
    intent_gone = client.store.begin_allocation("gone", "GPU", "A100")
    client.store.update_allocation(
        "gone", intent_gone["generation"], state="ambiguous"
    )
    intent_live = client.store.begin_allocation("present", "GPU", "A100")
    client.store.update_allocation(
        "present",
        intent_live["generation"],
        state="ambiguous",
        endpoint="gpu-a100-untracked",
    )

    control = mocker.patch.object(client, "_control_client").return_value
    control.list_assignments.return_value = [
        SimpleNamespace(endpoint="gpu-a100-untracked", variant=1, accelerator="A100")
    ]

    listed = client.list_allocation_intents()
    assert len(listed.intents) == 2

    dry = client.reconcile_allocation_intents(dry_run=True)
    assert dry.cleared == ["gone"]
    assert dry.kept == ["present"]
    assert client.store.allocation_intent("gone")["state"] == "ambiguous"

    reconciled = client.reconcile_allocation_intents()
    assert reconciled.cleared == ["gone"]
    assert reconciled.kept == ["present"]
    assert reconciled.remote_match_endpoints["present"] == ["gpu-a100-untracked"]
    assert client.store.allocation_intent("gone")["state"] == "released"
    assert client.store.allocation_intent("present")["state"] == "ambiguous"

    forced = client.reconcile_allocation_intents(name="present", force=True)
    assert forced.cleared == ["present"]
    assert client.store.allocation_intent("present")["state"] == "released"


def test_session_intents_cli_list_and_reconcile(mocker):
    from better_colab import (
        AllocationIntentListResult,
        AllocationIntentReconcileResult,
    )
    from better_colab.models import AllocationIntentSummary

    list_mock = mocker.patch(
        "better_colab.durable_commands.BetterColabClient.list_allocation_intents",
        return_value=AllocationIntentListResult(
            intents=[
                AllocationIntentSummary(
                    name="stuck",
                    generation="gen-1",
                    variant="GPU",
                    hardware="A100",
                    state="ambiguous",
                    created_at="2026-11-30T00:00:00Z",
                    updated_at="2026-11-30T00:00:30Z",
                )
            ]
        ),
    )
    rec_mock = mocker.patch(
        "better_colab.durable_commands.BetterColabClient.reconcile_allocation_intents",
        return_value=AllocationIntentReconcileResult(
            dry_run=False, cleared=["stuck"], kept=[]
        ),
    )

    listed = runner.invoke(
        app, ["session", "intents", "list", "--state", "ambiguous", "--format=json"]
    )
    reconciled = runner.invoke(
        app, ["session", "intents", "reconcile", "--format=json"]
    )

    assert listed.exit_code == 0
    assert json.loads(listed.stdout)["result"]["intents"][0]["name"] == "stuck"
    list_mock.assert_called_once_with(state="ambiguous")
    assert reconciled.exit_code == 0
    assert json.loads(reconciled.stdout)["result"]["cleared"] == ["stuck"]
    rec_mock.assert_called_once_with(name=None, force=False, dry_run=False)


def test_ensure_session_redacts_sensitive_reason_phrase(mocker, client):
    client._allocation_settle_seconds = 0.0
    client._sleep = lambda _s: None
    canary = "SECRET-CANARY"
    control = mocker.patch.object(client, "_control_client").return_value
    control.list_assignments.side_effect = [[], []]
    control.assign.side_effect = ColabRequestError(
        f"503 {canary}",
        request=SimpleNamespace(),
        response=SimpleNamespace(
            status_code=503,
            reason=f"https://evil.example/?token={canary}",
        ),
        response_body=canary,
    )

    with pytest.raises(BetterColabError) as raised:
        client.ensure_session("training", gpu="A100")

    wire = raised.value.error.to_wire()
    assert wire["code"] == "GPU_CAPACITY_UNAVAILABLE"
    assert wire["details"]["status_code"] == 503
    assert "reason" not in wire["details"]
    assert canary not in json.dumps(wire)
