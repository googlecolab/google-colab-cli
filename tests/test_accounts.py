"""Tests for first-class multi-account profile management and CLI."""

from __future__ import annotations

import json
import stat
import time
from pathlib import Path
from typing import Any

import pytest
import typer
from typer.testing import CliRunner

from better_colab.account_commands import account_app, register
from better_colab.accounts import (
    AccountFanoutEntry,
    AccountListResult,
    AccountOperationResult,
    AccountRecord,
    AccountStore,
    MultiAccountResult,
    run_across_accounts,
    sanitize_error_message,
    validate_account_name,
)
from better_colab.errors import BetterColabError, ExitCode, api_error


runner = CliRunner()


def _make_cli_app() -> typer.Typer:
    root = typer.Typer()
    register(root)
    return root


@pytest.mark.parametrize(
    "valid_name",
    [
        "a",
        "personal",
        "work-1",
        "acct_2.0",
        "A1._-z9",
        "x" * 64,
    ],
)
def test_validate_account_name_accepts_valid_names(valid_name: str) -> None:
    assert validate_account_name(valid_name) == valid_name


@pytest.mark.parametrize(
    "invalid_name",
    [
        "",
        " ",
        ".",
        "..",
        "../escape",
        "a/b",
        "a\\b",
        "-leading-dash",
        ".leading-dot",
        "_leading-underscore",
        "has space",
        "null\x00byte",
        "x" * 65,
        "user@example.com",
    ],
)
def test_validate_account_name_rejects_invalid_names(invalid_name: str) -> None:
    with pytest.raises(BetterColabError) as exc_info:
        validate_account_name(invalid_name)
    assert exc_info.value.error.code == "INVALID_ACCOUNT_NAME"
    assert exc_info.value.exit_code == ExitCode.USAGE


def test_account_store_add_list_permissions_and_non_secret_registry(
    tmp_path: Path,
) -> None:
    base = tmp_path / "colab-cfg"
    store = AccountStore(base_dir=base)

    empty = store.list_accounts()
    assert empty.active_account is None
    assert empty.accounts == []
    assert store.get_active() is None

    added = store.add_account(
        "personal",
        email="alice@example.com",
        auth_provider="oauth2",
        activate=True,
    )
    assert added.name == "personal"
    assert added.email == "alice@example.com"
    assert added.auth_provider == "oauth2"
    assert added.active is True
    assert added.config_path == str(base / "accounts" / "personal" / "sessions.json")
    assert added.token_path == str(base / "accounts" / "personal" / "token.json")

    assert stat.S_IMODE(base.stat().st_mode) == 0o700
    assert stat.S_IMODE((base / "accounts").stat().st_mode) == 0o700
    assert stat.S_IMODE((base / "accounts" / "personal").stat().st_mode) == 0o700
    assert stat.S_IMODE(store.registry_path.stat().st_mode) == 0o600

    raw_registry = json.loads(store.registry_path.read_text(encoding="utf-8"))
    assert raw_registry["active_account"] == "personal"
    assert "refresh_token" not in json.dumps(raw_registry)
    assert "access_token" not in json.dumps(raw_registry)

    listed = store.list_accounts()
    assert listed.active_account == "personal"
    assert len(listed.accounts) == 1
    assert listed.accounts[0].active is True

    active = store.get_active()
    assert active is not None
    assert active.name == "personal"


def test_account_store_rejects_duplicate_and_invalid_provider(tmp_path: Path) -> None:
    store = AccountStore(base_dir=tmp_path / "cfg")
    store.add_account("work")

    with pytest.raises(BetterColabError) as dup_exc:
        store.add_account("work")
    assert dup_exc.value.error.code == "ACCOUNT_ALREADY_EXISTS"
    assert dup_exc.value.exit_code == ExitCode.CONFLICT

    with pytest.raises(BetterColabError) as prov_exc:
        store.add_account("other", auth_provider="cookie")
    assert prov_exc.value.error.code == "INVALID_AUTH_PROVIDER"
    assert prov_exc.value.exit_code == ExitCode.USAGE


def test_account_store_rejects_symlinked_registry(tmp_path: Path) -> None:
    base = tmp_path / "cfg"
    base.mkdir(mode=0o700)
    real_target = tmp_path / "outside.json"
    real_target.write_text("{}", encoding="utf-8")
    (base / "accounts.json").symlink_to(real_target)

    store = AccountStore(base_dir=base)
    with pytest.raises(BetterColabError) as exc_info:
        store.list_accounts()
    assert exc_info.value.error.code == "ACCOUNT_REGISTRY_UNSAFE"


def test_account_store_use_rename_and_remove_lifecycle(tmp_path: Path) -> None:
    base = tmp_path / "cfg"
    store = AccountStore(base_dir=base)
    a1 = store.add_account("alpha", activate=True)
    store.add_account("beta", auth_provider="adc")

    # Place sentinel files inside alpha's isolated directory to verify rename moves it.
    Path(a1.config_path).write_text('{"sessions": []}', encoding="utf-8")
    Path(a1.token_path).write_text('{"marker": "kept"}', encoding="utf-8")

    renamed = store.rename_account("alpha", "gamma")
    assert renamed.name == "gamma"
    assert renamed.active is True
    assert renamed.config_path == str(base / "accounts" / "gamma" / "sessions.json")
    assert renamed.token_path == str(base / "accounts" / "gamma" / "token.json")
    assert Path(renamed.config_path).exists()
    assert Path(renamed.token_path).exists()
    assert not (base / "accounts" / "alpha").exists()
    assert store.get_active() is not None
    assert store.get_active().name == "gamma"  # type: ignore[union-attr]

    # Switching active account
    activated = store.use_account("beta")
    assert activated.name == "beta"
    assert activated.active is True
    assert store.get("gamma").active is False

    # Removing active account requires force=True
    with pytest.raises(BetterColabError) as active_exc:
        store.remove_account("beta")
    assert active_exc.value.exit_code == ExitCode.CONFLICT

    # Non-active removal works without force
    removed_gamma = store.remove_account("gamma")
    assert removed_gamma.name == "gamma"
    assert not (base / "accounts" / "gamma").exists()

    # Forced active removal clears active_account and deletes directory
    removed_beta = store.remove_account("beta", force=True)
    assert removed_beta.name == "beta"
    assert store.get_active() is None
    assert not (base / "accounts" / "beta").exists()


def test_account_store_resolve_precedence_and_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("COLAB_CLI_ACCOUNTS_DIR", str(tmp_path / "env-cfg"))
    monkeypatch.delenv("BETTER_COLAB_ACCOUNT", raising=False)
    monkeypatch.delenv("COLAB_ACCOUNT", raising=False)

    store = AccountStore()
    assert store.base_dir == tmp_path / "env-cfg"
    assert store.resolve() is None

    store.add_account("primary", activate=True)
    store.add_account("secondary")
    store.add_account("tertiary")

    # Falls back to active account
    resolved = store.resolve()
    assert resolved is not None and resolved.name == "primary"

    # COLAB_ACCOUNT overrides active
    monkeypatch.setenv("COLAB_ACCOUNT", "secondary")
    resolved = store.resolve()
    assert resolved is not None and resolved.name == "secondary"

    # BETTER_COLAB_ACCOUNT overrides COLAB_ACCOUNT
    monkeypatch.setenv("BETTER_COLAB_ACCOUNT", "tertiary")
    resolved = store.resolve()
    assert resolved is not None and resolved.name == "tertiary"

    # Explicit name overrides env vars
    resolved = store.resolve("primary")
    assert resolved is not None and resolved.name == "primary"

    # Missing explicit or env name raises ACCOUNT_NOT_FOUND
    with pytest.raises(BetterColabError) as exc_info:
        store.resolve("does-not-exist")
    assert exc_info.value.error.code == "ACCOUNT_NOT_FOUND"
    assert exc_info.value.exit_code == ExitCode.NOT_FOUND

    monkeypatch.setenv("BETTER_COLAB_ACCOUNT", "ghost")
    with pytest.raises(BetterColabError) as env_exc:
        store.resolve()
    assert env_exc.value.error.code == "ACCOUNT_NOT_FOUND"
    assert env_exc.value.exit_code == ExitCode.NOT_FOUND


def test_run_across_accounts_deterministic_order_and_auth_failures_not_empty(
    tmp_path: Path,
) -> None:
    """Rule 27: auth failures must record ok=False + error details, never empty success."""
    store = AccountStore(base_dir=tmp_path / "cfg")
    store.add_account("zeta")
    store.add_account("alpha")
    store.add_account("middle")

    bearer_canary = "CANARY_BEARER_TOKEN_987654321"
    refresh_canary = "CANARY_REFRESH_TOKEN_112233445"
    raw_exc_canary = "CANARY_RAW_EXCEPTION_SECRET_556677"

    def worker(account: AccountRecord) -> dict[str, Any]:
        if account.name == "zeta":
            time.sleep(0.01)
            return {"sessions": ["s1"]}
        if account.name == "alpha":
            time.sleep(0.04)
            raise api_error(
                "AUTH_EXPIRED",
                f"Credentials rejected for Bearer {bearer_canary} "
                f"refresh_token={refresh_canary} https://colab.research.google.com/?token={bearer_canary}",
                exit_code=ExitCode.AUTH,
                retryable=False,
                suggested_action="reauthenticate",
            )
        raise PermissionError(f"401 Unauthorized secret={raw_exc_canary}")

    result = run_across_accounts(store, worker, max_workers=3)
    assert isinstance(result, MultiAccountResult)
    assert [entry.account for entry in result.entries] == ["alpha", "middle", "zeta"]
    assert result.succeeded == 1
    assert result.failed == 2

    alpha_entry, middle_entry, zeta_entry = result.entries
    assert alpha_entry.ok is False
    assert alpha_entry.data is None
    assert alpha_entry.error_code == "AUTH_EXPIRED"
    assert alpha_entry.error_message is not None

    assert middle_entry.ok is False
    assert middle_entry.data is None
    assert middle_entry.error_code == "ACCOUNT_AUTH_FAILED"
    assert middle_entry.error_message is not None

    assert zeta_entry.ok is True
    assert zeta_entry.data == {"sessions": ["s1"]}
    assert zeta_entry.error_code is None

    # Negative canary assertions (Rule 26)
    serialized = json.dumps(result.to_wire())
    for canary in (bearer_canary, refresh_canary, raw_exc_canary):
        assert canary not in serialized
        assert canary not in repr(result)


def test_sanitize_error_message_scrubs_secrets() -> None:
    c1 = "CANARY_YA29_SECRET_AAA"
    c2 = "CANARY_RT_SECRET_BBB"
    c3 = "CANARY_QUERY_SECRET_CCC"
    c4 = "CANARY_HDR_SECRET_DDD"
    raw = (
        f"Authorization: Bearer {c1}; refresh_token={c2}; "
        f"url=https://colab.research.google.com/tun/m/a?authuser=0&token={c3} "
        f"X-Colab-Runtime-Proxy-Token: {c4}"
    )
    cleaned = sanitize_error_message(raw)
    for canary in (c1, c2, c3, c4):
        assert canary not in cleaned
    assert "<redacted>" in cleaned


def test_account_cli_json_and_text_end_to_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("COLAB_CLI_ACCOUNTS_DIR", str(tmp_path / "cli-cfg"))
    monkeypatch.delenv("BETTER_COLAB_ACCOUNT", raising=False)
    monkeypatch.delenv("COLAB_ACCOUNT", raising=False)
    app = _make_cli_app()

    # Empty list
    res = runner.invoke(app, ["account", "list", "--format=json"])
    assert res.exit_code == 0, res.output
    payload = json.loads(res.stdout)
    assert payload["schema_version"] == 1
    assert payload["ok"] is True
    assert payload["result"] == {"active_account": None, "accounts": []}

    # Add two accounts
    res_add = runner.invoke(
        app,
        [
            "account",
            "add",
            "personal",
            "--email",
            "me@example.com",
            "--activate",
            "--format=json",
        ],
    )
    assert res_add.exit_code == 0, res_add.output
    add_data = json.loads(res_add.stdout)
    assert add_data["result"]["action"] == "added"
    assert add_data["result"]["account"]["name"] == "personal"
    assert add_data["result"]["account"]["active"] is True

    res_add2 = runner.invoke(
        app,
        ["account", "add", "work", "--auth", "adc", "--format=text"],
    )
    assert res_add2.exit_code == 0, res_add2.output
    assert "work" in res_add2.stdout

    # Current
    res_cur = runner.invoke(app, ["account", "current", "--format=json"])
    assert res_cur.exit_code == 0, res_cur.output
    cur_data = json.loads(res_cur.stdout)
    assert cur_data["result"]["active_account"] == "personal"
    assert cur_data["result"]["account"]["name"] == "personal"

    # Use
    res_use = runner.invoke(app, ["account", "use", "work", "--format=json"])
    assert res_use.exit_code == 0, res_use.output
    assert json.loads(res_use.stdout)["result"]["action"] == "activated"

    # Rename
    res_ren = runner.invoke(
        app, ["account", "rename", "personal", "home", "--format=json"]
    )
    assert res_ren.exit_code == 0, res_ren.output
    assert json.loads(res_ren.stdout)["result"]["account"]["name"] == "home"

    # Remove active without --force fails with conflict (5)
    res_rm_fail = runner.invoke(app, ["account", "remove", "work", "--format=json"])
    assert res_rm_fail.exit_code == int(ExitCode.CONFLICT)
    err_data = json.loads(res_rm_fail.stdout)
    assert err_data["ok"] is False

    # Remove active with --force succeeds
    res_rm_ok = runner.invoke(
        app, ["account", "remove", "work", "--force", "--format=json"]
    )
    assert res_rm_ok.exit_code == 0, res_rm_ok.output
    assert json.loads(res_rm_ok.stdout)["result"]["action"] == "removed"

    # Invalid format rejected
    res_bad_fmt = runner.invoke(app, ["account", "list", "--format=yaml"])
    assert res_bad_fmt.exit_code == int(ExitCode.USAGE)


def test_account_models_wire_serialization() -> None:
    record = AccountRecord(
        name="dev",
        auth_provider="oauth2",
        config_path="/tmp/dev/sessions.json",
        token_path="/tmp/dev/token.json",
        active=False,
        created_at="2026-01-01T00:00:00+00:00",
    )
    wire = record.to_wire()
    assert wire["active"] is False
    assert "email" not in wire
    assert "oauth_config_path" not in wire

    op = AccountOperationResult(account=record, action="added")
    assert op.to_wire()["action"] == "added"

    lst = AccountListResult(active_account=None, accounts=[record])
    assert lst.to_wire()["active_account"] is None

    entry = AccountFanoutEntry(account="dev", ok=False, error_code="AUTH_FAILED")
    multi = MultiAccountResult(entries=[entry], succeeded=0, failed=1)
    assert multi.to_wire()["succeeded"] == 0
    assert multi.to_wire()["failed"] == 1
    assert account_app is not None
