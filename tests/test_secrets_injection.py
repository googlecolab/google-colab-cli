"""Unit tests for safe secrets loading, kernel env injection, and multi-sink scrubbing."""

from __future__ import annotations

import base64
import json
import os
import traceback
from pathlib import Path
from urllib.parse import quote, quote_plus

import pytest

from better_colab.errors import BetterColabError, ExitCode
from better_colab.secrets import (
    DEFAULT_SECRETS_FILE_ENV,
    REDACTED_PLACEHOLDER,
    SecretScrubber,
    build_secret_injected_source,
    load_named_secrets,
    parse_env_file,
    redact_source_for_storage,
    validate_secret_names,
)


def _write_private_env(path: Path, text: str, mode: int = 0o600) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    path.chmod(mode)
    return path


def test_validate_secret_names_accepts_valid_and_rejects_invalid_or_duplicate():
    assert validate_secret_names([]) == []
    assert validate_secret_names(["API_KEY", "_PRIVATE_1", "HF_TOKEN"]) == [
        "API_KEY",
        "_PRIVATE_1",
        "HF_TOKEN",
    ]

    canary = "CANARY_INVALID_ARG_VAL_998877"
    for bad in ("", "123START", "BAD-DASH", "HAS SPACE", f"API_KEY={canary}"):
        with pytest.raises(BetterColabError) as exc_info:
            validate_secret_names([bad])
        assert exc_info.value.error.code == "INVALID_SECRET_NAME"
        assert exc_info.value.exit_code == ExitCode.USAGE
        assert canary not in exc_info.value.error.message
        assert canary not in json.dumps(exc_info.value.error.to_wire())

    with pytest.raises(BetterColabError) as dup:
        validate_secret_names(["API_KEY", "OTHER", "API_KEY"])
    assert dup.value.error.code == "INVALID_SECRET_NAME"
    assert dup.value.exit_code == ExitCode.USAGE


def test_parse_env_file_supports_standard_syntax_and_preserves_values(tmp_path: Path):
    env_file = _write_private_env(
        tmp_path / "secrets.env",
        "\n".join(
            [
                "# Full-line comment",
                "   ",
                "PLAIN=simple_value",
                "export EXPORTED_KEY=exported_value",
                "INLINE_COMMENT=hello_world   # trailing comment",
                "HASH_IN_VALUE=abc#123456",
                "EQUALS_IN_VALUE=a=b=c==",
                "SINGLE='literal # not a comment \\n kept'",
                'DOUBLE="line1\\nline2\\t\\"quoted\\"\\\\slash" # inline',
                "EMPTY=",
            ]
        )
        + "\n",
    )

    parsed = parse_env_file(env_file)
    assert parsed == {
        "PLAIN": "simple_value",
        "EXPORTED_KEY": "exported_value",
        "INLINE_COMMENT": "hello_world",
        "HASH_IN_VALUE": "abc#123456",
        "EQUALS_IN_VALUE": "a=b=c==",
        "SINGLE": "literal # not a comment \\n kept",
        "DOUBLE": 'line1\nline2\t"quoted"\\slash',
        "EMPTY": "",
    }


def test_parse_env_file_enforces_permissions_regular_files_and_no_leak(tmp_path: Path):
    canary = "CANARY_INSECURE_SECRET_445566"
    open_file = _write_private_env(
        tmp_path / "open.env", f"MY_KEY={canary}\n", mode=0o644
    )

    with pytest.raises(BetterColabError) as perm_err:
        parse_env_file(open_file)
    assert perm_err.value.error.code == "INSECURE_SECRETS_FILE"
    assert perm_err.value.exit_code == ExitCode.USAGE
    assert perm_err.value.error.suggested_action == "chmod_600_secrets_file"
    assert canary not in perm_err.value.error.message
    assert canary not in json.dumps(perm_err.value.error.to_wire())

    # Opt-in override allows reading
    assert parse_env_file(open_file, allow_insecure_permissions=True) == {
        "MY_KEY": canary
    }

    # Symlink rejected
    private_target = _write_private_env(
        tmp_path / "real.env", f"MY_KEY={canary}\n", mode=0o600
    )
    link_path = tmp_path / "link.env"
    link_path.symlink_to(private_target)
    with pytest.raises(BetterColabError) as link_err:
        parse_env_file(link_path)
    assert link_err.value.error.code == "UNSAFE_SECRETS_FILE"
    assert link_err.value.exit_code == ExitCode.USAGE
    assert canary not in link_err.value.error.message

    # Directory rejected
    dir_path = tmp_path / "envdir"
    dir_path.mkdir()
    with pytest.raises(BetterColabError) as dir_err:
        parse_env_file(dir_path)
    assert dir_err.value.error.code == "UNSAFE_SECRETS_FILE"

    # Malformed line must never leak line content / canary
    malformed = _write_private_env(
        tmp_path / "bad.env", f'KEY="{canary}_unclosed\n', mode=0o600
    )
    with pytest.raises(BetterColabError) as syntax_err:
        parse_env_file(malformed)
    assert syntax_err.value.error.code == "INVALID_SECRETS_FILE"
    assert syntax_err.value.exit_code == ExitCode.USAGE
    assert canary not in syntax_err.value.error.message
    assert canary not in json.dumps(syntax_err.value.error.to_wire())


def test_load_named_secrets_resolution_missing_and_least_privilege(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    secret_a = "CANARY_SECRET_A_112233"
    secret_b = "CANARY_SECRET_B_445566"
    secret_env = "CANARY_SECRET_ENV_778899"
    secret_default = "CANARY_SECRET_DEF_001122"

    # Empty request returns {} without touching disk
    monkeypatch.setenv("HOME", str(tmp_path / "empty_home"))
    monkeypatch.delenv(DEFAULT_SECRETS_FILE_ENV, raising=False)
    assert load_named_secrets([]) == {}

    # Missing default file -> SECRETS_FILE_NOT_FOUND
    with pytest.raises(BetterColabError) as missing_file:
        load_named_secrets(["WANTED"])
    assert missing_file.value.error.code == "SECRETS_FILE_NOT_FOUND"
    assert missing_file.value.exit_code == ExitCode.NOT_FOUND

    # Default ~/.config/better-colab/secrets.env
    default_file = _write_private_env(
        tmp_path / "empty_home" / ".config" / "better-colab" / "secrets.env",
        f"WANTED={secret_default}\nOTHER_UNREQUESTED={secret_b}\n",
    )
    assert default_file.exists()
    assert load_named_secrets(["WANTED"]) == {"WANTED": secret_default}

    # Env var overrides default
    env_override = _write_private_env(
        tmp_path / "from_env.env",
        f"WANTED={secret_env}\nOTHER_ENV_KEY={secret_b}\n",
    )
    monkeypatch.setenv(DEFAULT_SECRETS_FILE_ENV, str(env_override))
    assert load_named_secrets(["WANTED"]) == {"WANTED": secret_env}

    # Explicit arg overrides env var
    explicit = _write_private_env(
        tmp_path / "explicit.env",
        f"WANTED={secret_a}\nUNREQUESTED_SENSITIVE_KEY={secret_b}\n",
    )
    loaded = load_named_secrets(["WANTED"], secrets_file=explicit)
    assert loaded == {"WANTED": secret_a}
    assert "UNREQUESTED_SENSITIVE_KEY" not in loaded

    # Missing key error mentions ONLY requested missing key, never other keys or values
    with pytest.raises(BetterColabError) as missing_key:
        load_named_secrets(["MISSING_TARGET"], secrets_file=explicit)
    assert missing_key.value.error.code == "SECRET_NOT_FOUND"
    assert missing_key.value.exit_code == ExitCode.NOT_FOUND
    err_wire = json.dumps(missing_key.value.error.to_wire())
    assert "MISSING_TARGET" in missing_key.value.error.message
    assert "UNREQUESTED_SENSITIVE_KEY" not in err_wire
    assert "WANTED" not in err_wire
    assert secret_a not in err_wire
    assert secret_b not in err_wire


def test_build_secret_injected_source_exec_success_restores_env_and_leaves_zero_globals(
    monkeypatch: pytest.MonkeyPatch,
):
    canary_existing = "bc_canary_existing_9f8e7d6c5b4a"
    canary_fresh = "bc_canary_fresh_1a2b3c4d5e6f"
    monkeypatch.setenv("BC_TEST_EXISTING_SECRET", "original_prior_value")
    monkeypatch.delenv("BC_TEST_FRESH_SECRET", raising=False)

    assert build_secret_injected_source("x = 1\n", {}) == "x = 1\n"

    import hashlib

    existing_sha = hashlib.sha256(canary_existing.encode()).hexdigest()
    fresh_sha = hashlib.sha256(canary_fresh.encode()).hexdigest()
    clean_user_source = (
        "from __future__ import annotations\n"
        "import hashlib, os\n"
        "def _digest(k: str) -> str:\n"
        "    return hashlib.sha256(os.environ[k].encode()).hexdigest()\n"
        f"seen_existing = (_digest('BC_TEST_EXISTING_SECRET') == {existing_sha!r})\n"
        f"seen_fresh = (_digest('BC_TEST_FRESH_SECRET') == {fresh_sha!r})\n"
        "no_helper_during_exec = not any(k.startswith('__bc_sec') for k in globals())\n"
        "del _digest\n"
        "user_result = 42\n"
    )

    wrapped = build_secret_injected_source(
        clean_user_source,
        {
            "BC_TEST_EXISTING_SECRET": canary_existing,
            "BC_TEST_FRESH_SECRET": canary_fresh,
        },
        restore_env=True,
    )
    namespace: dict[str, object] = {}
    exec(compile(wrapped, "<test-cell>", "exec"), namespace)  # noqa: S102

    assert namespace["seen_existing"] is True
    assert namespace["seen_fresh"] is True
    assert namespace["no_helper_during_exec"] is True
    assert namespace["user_result"] == 42

    # Environment fully restored
    assert os.environ.get("BC_TEST_EXISTING_SECRET") == "original_prior_value"
    assert "BC_TEST_FRESH_SECRET" not in os.environ

    # Rule 33: Zero secret values, encoded forms, or helper variables remain in globals
    assert not any(k.startswith("__bc_sec") for k in namespace)
    ns_repr = repr(namespace)
    for canary in (canary_existing, canary_fresh):
        assert canary not in ns_repr
        assert base64.b64encode(canary.encode()).decode("ascii") not in ns_repr


def test_build_secret_injected_source_exec_exception_still_restores_and_cleans_globals(
    monkeypatch: pytest.MonkeyPatch,
):
    canary = "bc_canary_fail_7a8b9c0d1e2f"
    monkeypatch.setenv("BC_TEST_FAIL_EXISTING", "keep_old")
    monkeypatch.delenv("BC_TEST_FAIL_FRESH", raising=False)

    failing_source = (
        "import os\n"
        "saw_len = len(os.environ['BC_TEST_FAIL_FRESH'])\n"
        "raise RuntimeError('intentional_user_failure')\n"
    )
    wrapped = build_secret_injected_source(
        failing_source,
        {
            "BC_TEST_FAIL_EXISTING": canary,
            "BC_TEST_FAIL_FRESH": canary,
        },
        restore_env=True,
    )
    namespace: dict[str, object] = {}
    with pytest.raises(RuntimeError, match="intentional_user_failure") as exc_info:
        exec(compile(wrapped, "<test-cell-fail>", "exec"), namespace)  # noqa: S102

    assert namespace["saw_len"] == len(canary)
    assert os.environ.get("BC_TEST_FAIL_EXISTING") == "keep_old"
    assert "BC_TEST_FAIL_FRESH" not in os.environ
    assert not any(k.startswith("__bc_sec") for k in namespace)
    ns_repr = repr(namespace)
    tb_text = "".join(traceback.format_exception(exc_info.value))
    assert canary not in ns_repr
    assert base64.b64encode(canary.encode()).decode("ascii") not in ns_repr
    assert canary not in tb_text
    assert base64.b64encode(canary.encode()).decode("ascii") not in tb_text

    # SyntaxError in user source also restores env and cleans globals
    syntax_wrapped = build_secret_injected_source(
        "def broken(:\n",
        {"BC_TEST_FAIL_FRESH": canary},
        restore_env=True,
    )
    syntax_ns: dict[str, object] = {}
    with pytest.raises(SyntaxError):
        exec(compile(syntax_wrapped, "<test-cell-syntax>", "exec"), syntax_ns)  # noqa: S102
    assert "BC_TEST_FAIL_FRESH" not in os.environ
    assert not any(k.startswith("__bc_sec") for k in syntax_ns)
    assert canary not in repr(syntax_ns)


def test_build_secret_injected_source_restore_env_false_keeps_env_but_cleans_globals(
    monkeypatch: pytest.MonkeyPatch,
):
    canary = "bc_canary_persist_5544332211"
    monkeypatch.delenv("BC_TEST_PERSIST_SECRET", raising=False)

    wrapped = build_secret_injected_source(
        "import os\nran = 'BC_TEST_PERSIST_SECRET' in os.environ\n",
        {"BC_TEST_PERSIST_SECRET": canary},
        restore_env=False,
    )
    namespace: dict[str, object] = {}
    try:
        exec(compile(wrapped, "<test-persist>", "exec"), namespace)  # noqa: S102
        assert namespace["ran"] is True
        assert os.environ.get("BC_TEST_PERSIST_SECRET") == canary
        assert not any(k.startswith("__bc_sec") for k in namespace)
        assert canary not in repr(namespace)
        assert base64.b64encode(canary.encode()).decode("ascii") not in repr(namespace)
    finally:
        os.environ.pop("BC_TEST_PERSIST_SECRET", None)


def test_secret_scrubber_all_encodings_bytes_mapping_and_storage_redaction(
    tmp_path: Path,
):
    short_ignored = "abc"
    four_char_secret = "s3cr"
    rich_secret = "tok+slash/eq=space &quote\"end_9988"

    scrubber = SecretScrubber(["", short_ignored, four_char_secret, rich_secret])

    # Short (<4) values are ignored so common short strings aren't corrupted
    assert scrubber.scrub_text("abc stays abc") == "abc stays abc"
    assert scrubber.scrub_text(f"val={four_char_secret}") == f"val={REDACTED_PLACEHOLDER}"

    # All encoded variants of >=6 byte secret are scrubbed
    b64_std = base64.b64encode(rich_secret.encode("utf-8")).decode("ascii")
    b64_unpadded = b64_std.rstrip("=")
    b64_url = base64.urlsafe_b64encode(rich_secret.encode("utf-8")).decode("ascii")
    url_strict = quote(rich_secret, safe="")
    url_plus = quote_plus(rich_secret)
    json_escaped = json.dumps(rich_secret)[1:-1]

    variants = [
        rich_secret,
        b64_std,
        b64_unpadded,
        b64_url,
        url_strict,
        url_plus,
        json_escaped,
    ]
    sample_log = "\n".join(f"sink_{i}={v}" for i, v in enumerate(variants))
    scrubbed_log = scrubber.scrub_text(sample_log)
    for variant in variants:
        assert variant not in scrubbed_log
    assert scrubbed_log.count(REDACTED_PLACEHOLDER) == len(variants)

    # scrub_bytes handles both UTF-8 text and arbitrary binary payloads safely
    utf8_bytes = f"header={rich_secret}&b64={b64_std}".encode()
    scrubbed_utf8 = scrubber.scrub_bytes(utf8_bytes)
    assert rich_secret.encode() not in scrubbed_utf8
    assert b64_std.encode("ascii") not in scrubbed_utf8
    assert REDACTED_PLACEHOLDER.encode() in scrubbed_utf8

    binary_payload = b"\x89PNG\r\n\x1a\n" + rich_secret.encode() + b"\xff\xfe\x00"
    scrubbed_bin = scrubber.scrub_bytes(binary_payload)
    assert rich_secret.encode() not in scrubbed_bin
    assert scrubbed_bin.startswith(b"\x89PNG\r\n\x1a\n")
    assert scrubbed_bin.endswith(b"\xff\xfe\x00")

    # Regex metacharacters in secret values are matched literally
    regex_secret = r"a+b*(c)?[d]^$|\canary"
    regex_scrubber = SecretScrubber.from_mapping({"REGEX_KEY": regex_secret})
    assert regex_scrubber.scrub_text(f"val={regex_secret}") == f"val={REDACTED_PLACEHOLDER}"
    assert regex_scrubber.scrub_text("val=aaabccd") == "val=aaabccd"

    # scrub_mapping recursively scrubs nested dicts (keys + values), lists, tuples, sets
    nested = {
        "stdout": f"printed {rich_secret}",
        "stderr": f"url={url_strict}",
        "traceback": [f"line 1: {b64_std}", "clean line"],
        "meta": {"count": 3, "ok": True, "none": None, rich_secret: ("tuple", url_plus)},
        "raw": utf8_bytes,
    }
    cleaned = scrubber.scrub_mapping(nested)
    serialized = json.dumps(
        {k: v for k, v in cleaned.items() if k != "raw"}
    )
    for variant in variants:
        assert variant not in serialized
    assert rich_secret.encode("utf-8") not in cleaned["raw"]
    assert cleaned["meta"]["count"] == 3
    assert cleaned["meta"]["ok"] is True
    assert cleaned["meta"]["none"] is None

    # redact_source_for_storage strips wrapper secret payload and scrubs literal secrets
    clean_src = "import os\nprint(len(os.environ['API_KEY']))\n"
    wrapped_src = build_secret_injected_source(clean_src, {"API_KEY": rich_secret})
    stored_from_wrapped = scrubber.redact_source_for_storage(wrapped_src)
    assert stored_from_wrapped == clean_src
    for variant in variants:
        assert variant not in stored_from_wrapped
    # Also ensure dict-level base64 JSON payload is absent from stored snapshot
    dict_b64 = base64.b64encode(
        json.dumps({"API_KEY": rich_secret}, separators=(",", ":")).encode("utf-8")
    ).decode("ascii")
    assert dict_b64 not in stored_from_wrapped

    # Module-level helper also works directly
    stored_module = redact_source_for_storage(wrapped_src, scrubber)
    assert stored_module == clean_src
    assert dict_b64 not in stored_module

    # Multi-sink persistence verification (Rule 26)
    artifact_file = tmp_path / "artifact.txt"
    source_file = tmp_path / "source.py"
    log_file = tmp_path / "events.jsonl"
    artifact_file.write_bytes(scrubber.scrub_bytes(utf8_bytes))
    source_file.write_text(scrubber.redact_source_for_storage(wrapped_src), encoding="utf-8")
    log_file.write_text(serialized + "\n", encoding="utf-8")

    for sink_path in (artifact_file, source_file, log_file):
        sink_text = sink_path.read_text(encoding="utf-8")
        for variant in variants:
            assert variant not in sink_text
        assert dict_b64 not in sink_text
