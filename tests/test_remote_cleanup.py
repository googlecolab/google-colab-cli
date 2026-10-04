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
    assert "PRIVATE-CANARY" not in repr(listed.to_wire())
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
