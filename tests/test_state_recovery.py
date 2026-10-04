import hashlib

import pytest

from better_colab.errors import BetterColabError
from better_colab.storage import DurableStore, ProfileSpec, StatePaths


def test_recovery_requires_exit_and_preserves_evidence(tmp_path):
    from better_colab.recovery import recover_state

    paths = StatePaths(tmp_path / "state", tmp_path / "run")
    profile = ProfileSpec.from_values(
        config_path=tmp_path / "legacy.json",
        auth_provider="oauth2",
        oauth_config_path=None,
    )
    store = DurableStore(paths=paths, profile=profile)
    store.upsert_session(
        name="s",
        endpoint="e",
        backend_url="https://vm",
        runtime_token="RECOVERY-CANARY",
        hardware="CPU",
    )
    with pytest.raises(BetterColabError):
        recover_state(paths, tmp_path / "blocked")
    store.close()
    before = hashlib.sha256(paths.database.read_bytes()).hexdigest()
    result = recover_state(paths, tmp_path / "export")
    assert result.candidate_sessions == 1
    assert not result.promoted and not result.lost_history_restored
    assert hashlib.sha256(paths.database.read_bytes()).hexdigest() == before
    assert (
        "RECOVERY-CANARY"
        not in (tmp_path / "export" / "candidate-sessions.json").read_text()
    )


def test_check_does_not_report_missing_database_as_healthy(tmp_path):
    from better_colab.recovery import check_state

    paths = StatePaths(tmp_path / "state", tmp_path / "run")
    with pytest.raises(BetterColabError) as caught:
        check_state(paths)
    assert caught.value.error.code == "STATE_NOT_FOUND"
    assert not paths.database.exists()


def test_unreadable_database_is_quarantined_without_modifying_original(tmp_path):
    import json

    from better_colab.recovery import check_state, recover_state

    paths = StatePaths(tmp_path / "state", tmp_path / "run")
    paths.ensure()
    evidence = b"not a sqlite database" * 100
    paths.database.write_bytes(evidence)
    assert check_state(paths).integrity == ["database unreadable"]
    result = recover_state(paths, tmp_path / "export")
    assert not result.promoted and not result.lost_history_restored
    assert paths.database.read_bytes() == evidence
    assert (
        tmp_path / "export" / "evidence" / paths.database.name
    ).read_bytes() == evidence
    diagnostics = json.loads((tmp_path / "export" / "diagnostics.json").read_text())
    assert diagnostics


def test_native_salvage_exports_surviving_rows_from_rebuilt_copy(tmp_path, monkeypatch):
    import json
    import subprocess

    from better_colab import recovery

    paths = StatePaths(tmp_path / "state", tmp_path / "run")
    paths.ensure()
    paths.database.write_bytes(b"unreadable")
    monkeypatch.setattr(recovery.shutil, "which", lambda _: "sqlite3")

    def salvage(args, *, stdout, **kwargs):
        stdout.write(
            b"CREATE TABLE sessions(profile_id,name,endpoint,variant,hardware,created_at,updated_at);"
            b"INSERT INTO sessions VALUES('p','survivor','e',NULL,'CPU','t','t');"
        )
        return subprocess.CompletedProcess(args, 0)

    monkeypatch.setattr(recovery.subprocess, "run", salvage)
    result = recovery.recover_state(paths, tmp_path / "export")
    assert result.candidate_sessions == 1
    candidates = json.loads(
        (tmp_path / "export" / "candidate-sessions.json").read_text()
    )
    assert candidates[0]["name"] == "survivor"
    assert paths.database.read_bytes() == b"unreadable"
