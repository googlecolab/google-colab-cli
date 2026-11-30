from types import SimpleNamespace

import pytest

from better_colab.client import BetterColabClient
from better_colab.errors import BetterColabError
from better_colab.storage import StatePaths


def test_remote_cleanup_bypasses_unusable_local_state(tmp_path, monkeypatch):
    blocked = tmp_path / "not-a-directory"
    blocked.write_text("broken")
    client = BetterColabClient(paths=StatePaths(blocked, blocked))
    assignment = SimpleNamespace(
        endpoint="endpoint-1",
        variant="DEFAULT",
        accelerator="NONE",
        token="PRIVATE-CANARY",
        extra="PRIVATE-CANARY",
    )

    class Control:
        calls = 0

        def list_assignments(self):
            self.calls += 1
            return [assignment] if self.calls == 1 else []

        def unassign(self, endpoint):
            assert endpoint == "endpoint-1"

    monkeypatch.setattr(client, "_control_client", lambda: Control())
    listed = client.list_remote_sessions()
    wire = listed.to_wire()
    assert "PRIVATE-CANARY" not in repr(wire)
    assert len(listed.assignments) == 1
    assert listed.assignments[0].tracked_session_name is None
    assert listed.assignments[0].accelerator == "NONE"
    assert listed.assignments[0].hardware == "CPU"
    assert listed.assignments[0].variant == "DEFAULT"
    assert wire["assignments"][0]["tracked_session_name"] is None
    control = Control()
    control.calls = 1
    monkeypatch.setattr(client, "_control_client", lambda: control)
    stopped = client.stop_remote_endpoint("endpoint-1")
    assert stopped.stopped and not stopped.local_bookkeeping_updated
    assert not blocked.is_dir()


def test_remote_stop_does_not_claim_unconfirmed_success(tmp_path, monkeypatch):
    client = BetterColabClient(paths=StatePaths(tmp_path / "state", tmp_path / "run"))
    control = SimpleNamespace(
        unassign=lambda endpoint: None,
        list_assignments=lambda: [SimpleNamespace(endpoint="e")],
    )
    monkeypatch.setattr(client, "_control_client", lambda: control)
    with pytest.raises(BetterColabError) as failure:
        client.stop_remote_endpoint("e")
    assert failure.value.error.code == "REMOTE_CLEANUP_UNCONFIRMED"


def test_remote_list_correlates_tracked_session_passively_without_autostart(
    tmp_path, monkeypatch
):
    from colab_cli.client import Accelerator, AssignmentVariant, Shape

    client = BetterColabClient(
        paths=StatePaths(tmp_path / "state", tmp_path / "run")
    )
    client.paths.ensure()
    # Pretend a controller socket exists
    client.paths.socket.touch()
    monkeypatch.setattr(
        type(client.paths.socket),
        "is_socket",
        lambda self: self == client.paths.socket,
    )

    assignments = [
        SimpleNamespace(
            endpoint="gpu-a100-tracked",
            variant=AssignmentVariant.GPU,
            accelerator=Accelerator.A100,
            machine_shape=Shape.HIGH_RAM,
        ),
        SimpleNamespace(
            endpoint="m-s-other-cpu",
            variant=AssignmentVariant.DEFAULT,
            accelerator=Accelerator.NONE,
            machine_shape=Shape.STANDARD,
        ),
    ]
    monkeypatch.setattr(
        client,
        "_control_client",
        lambda: SimpleNamespace(list_assignments=lambda: assignments),
    )

    ensure_called = []

    class FakeControllerClient:
        def __init__(self, **_kwargs):
            pass

        def ensure_running(self):
            ensure_called.append(True)
            raise AssertionError("Must NEVER autostart controller!")

        def request(self, method, params=None, timeout=None):
            assert method == "profile.sessions"
            return {
                "sessions": [
                    {
                        "name": "a100-job",
                        "endpoint": "gpu-a100-tracked",
                        "hardware": "A100",
                        "variant": "GPU",
                    }
                ]
            }

    monkeypatch.setattr("better_colab.client.ControllerClient", FakeControllerClient)

    listed = client.list_remote_sessions()
    assert not ensure_called
    assert len(listed.assignments) == 2
    by_ep = {item.endpoint: item for item in listed.assignments}
    assert by_ep["gpu-a100-tracked"].tracked_session_name == "a100-job"
    assert by_ep["gpu-a100-tracked"].accelerator == "A100"
    assert by_ep["gpu-a100-tracked"].hardware == "A100"
    assert by_ep["gpu-a100-tracked"].variant == "GPU"
    assert by_ep["gpu-a100-tracked"].machine_shape == 1
    assert by_ep["m-s-other-cpu"].tracked_session_name is None
    assert by_ep["m-s-other-cpu"].accelerator == "NONE"
    assert by_ep["m-s-other-cpu"].hardware == "CPU"
    assert by_ep["m-s-other-cpu"].variant == "DEFAULT"
    assert by_ep["m-s-other-cpu"].machine_shape == 0
