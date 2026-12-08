import contextlib
import io
import json
import os
import threading
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import urlopen

import pytest

import better_colab.drive_readonly as drive_readonly
from better_colab.drive_readonly import (
    DRIVE_READONLY_SCOPE,
    REMOTE_RESULT_PREFIX,
    REMOTE_SECRET_PROMPT,
    AuthorizationGrant,
    DriveReadonlyProvider,
    DriveRuntimeExecutor,
    RuntimeTarget,
    _REMOTE_AUTHORIZE,
    _REMOTE_CLEAR,
    _REMOTE_REVOKE,
    _REMOTE_STATUS,
    build_authorization_url,
    capture_authorization_code,
    load_oauth_client_config,
)
from better_colab.errors import BetterColabError
from better_colab.client import BetterColabClient
from better_colab.models import SessionHealthResult
from better_colab.storage import StatePaths


def _oauth_config(path: Path, *, secret: str = "client-secret") -> Path:
    path.write_text(
        json.dumps(
            {
                "installed": {
                    "client_id": ("1234567890-reader.apps.googleusercontent.com"),
                    "client_secret": secret,
                    "auth_uri": "https://accounts.google.com/o/oauth2/auth",
                    "token_uri": "https://oauth2.googleapis.com/token",
                    "redirect_uris": ["http://localhost"],
                }
            }
        ),
        encoding="utf-8",
    )
    path.chmod(0o600)
    return path


def _remote_status(**overrides):
    status = {
        "ok": True,
        "credential_present": True,
        "kernel_bound": True,
        "refresh_token_present": True,
        "refresh_valid": True,
        "scope": DRIVE_READONLY_SCOPE,
        "oauth_config_sha256": "sha256:" + ("a" * 64),
        "provider_mode": "development",
    }
    status.update(overrides)
    return status


def _runtime_payload(**overrides):
    payload = {
        "authorization_code": "authorization-code",
        "code_verifier": "v" * 64,
        "redirect_uri": "http://127.0.0.1:49152/callback",
        "client_id": "1234567890-reader.apps.googleusercontent.com",
        "client_secret": "client-secret",
        "token_uri": "https://oauth2.googleapis.com/token",
        "scope": DRIVE_READONLY_SCOPE,
        "oauth_config_sha256": "sha256:" + ("a" * 64),
        "provider_mode": "development",
    }
    payload.update(overrides)
    return payload


class _FakeHttpResponse:
    def __init__(self, body, *, status=200):
        self.status = status
        self._body = body if isinstance(body, bytes) else json.dumps(body).encode()

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return None

    def read(self, _limit):
        return self._body


def _run_isolated_remote(
    source,
    tmp_path,
    *,
    monkeypatch,
    include_namespace=False,
):
    runtime_root = tmp_path / "better-colab"
    isolated = source.replace("/dev/shm/better-colab", str(runtime_root))
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", "before-test")
    output = io.StringIO()
    namespace = {}
    with redirect_stdout(output):
        exec(  # noqa: S102
            compile(isolated, "<drive-readonly-runtime>", "exec"),
            namespace,
        )
    records = [
        json.loads(line[len(REMOTE_RESULT_PREFIX) :])
        for line in output.getvalue().splitlines()
        if line.startswith(REMOTE_RESULT_PREFIX)
    ]
    assert len(records) == 1
    result = (
        records[0],
        runtime_root / "credentials" / "google-drive-readonly.json",
    )
    return (*result, namespace) if include_namespace else result


def test_authorization_url_requests_only_exact_drive_readonly_scope(tmp_path):
    config = load_oauth_client_config(_oauth_config(tmp_path / "oauth.json"))
    verifier = "v" * 64

    url = build_authorization_url(
        config,
        redirect_uri="http://127.0.0.1:49152/callback",
        state="state-value",
        code_verifier=verifier,
    )

    parsed = urlsplit(url)
    query = parse_qs(parsed.query)
    assert parsed.scheme == "https"
    assert parsed.hostname == "accounts.google.com"
    assert query["scope"] == [DRIVE_READONLY_SCOPE]
    assert query["response_type"] == ["code"]
    assert query["access_type"] == ["offline"]
    assert query["prompt"] == ["consent"]
    assert query["code_challenge_method"] == ["S256"]
    assert query["state"] == ["state-value"]
    assert "client-secret" not in url
    assert "drive.file" not in url
    assert "cloud-platform" not in url


@pytest.mark.parametrize(
    "source",
    [_REMOTE_AUTHORIZE, _REMOTE_STATUS, _REMOTE_REVOKE, _REMOTE_CLEAR],
)
def test_remote_provider_sources_compile_without_host_interpolation(source):
    compile(source, "<drive-readonly-runtime>", "exec")
    assert "CANARY" not in source


def test_loopback_capture_rejects_wrong_state_then_accepts_exact_callback(
    mocker,
    tmp_path,
):
    config = load_oauth_client_config(_oauth_config(tmp_path / "oauth.json"))
    requests = []

    def open_browser(authorization_url):
        query = parse_qs(urlsplit(authorization_url).query)
        redirect_uri = query["redirect_uri"][0]
        state = query["state"][0]

        def callback():
            try:
                urlopen(  # noqa: S310
                    redirect_uri
                    + "?"
                    + urlencode({"state": "wrong", "code": "wrong-code"}),
                    timeout=2,
                )
            except HTTPError as error:
                assert error.code == 400
            with urlopen(  # noqa: S310
                redirect_uri + "?" + urlencode({"state": state, "code": "right-code"}),
                timeout=2,
            ) as response:
                requests.append(response.status)

        threading.Thread(target=callback, daemon=True).start()
        return True

    mocker.patch(
        "better_colab.drive_readonly.webbrowser.open",
        side_effect=open_browser,
    )
    emitted = []

    grant = capture_authorization_code(
        config,
        open_browser=True,
        timeout=2,
        emit_url=emitted.append,
    )

    assert grant.code == "right-code"
    assert len(grant.code_verifier) >= 43
    assert requests == [200]
    assert emitted == []


def test_oauth_config_must_be_private_installed_google_client(tmp_path):
    config_path = _oauth_config(tmp_path / "oauth.json")
    config_path.chmod(0o644)

    config = load_oauth_client_config(config_path)

    assert config.client_id.endswith(".apps.googleusercontent.com")
    assert config_path.stat().st_mode & 0o777 == 0o600

    unsafe = tmp_path / "unsafe.json"
    unsafe.symlink_to(config_path)
    with pytest.raises(BetterColabError) as failure:
        load_oauth_client_config(unsafe)
    assert failure.value.error.code == "UNSAFE_OAUTH_CONFIG"


def test_development_provider_never_claims_production_authority(tmp_path):
    canary_secret = "CANARY-client-secret"
    config_path = _oauth_config(tmp_path / "oauth.json", secret=canary_secret)
    target = RuntimeTarget(
        name="reader",
        url="https://runtime.example",
        token="runtime-token",
    )
    captured = {}

    class Executor:
        def authorize(self, observed_target, payload, *, timeout):
            captured["target"] = observed_target
            captured["payload"] = dict(payload)
            captured["timeout"] = timeout
            return _remote_status(
                oauth_config_sha256=payload["oauth_config_sha256"],
                provider_mode="development",
                production_authorized=True,
            )

    def capture(_config, *, open_browser, timeout, emit_url):
        captured["open_browser"] = open_browser
        captured["capture_timeout"] = timeout
        captured["emit_url"] = emit_url
        return AuthorizationGrant(
            code="authorization-code",
            code_verifier="z" * 64,
            redirect_uri="http://127.0.0.1:49152/callback",
        )

    provider = DriveReadonlyProvider(
        runtime_executor=Executor(),
        authorization_capture=capture,
    )
    result = provider.authorize(
        target,
        oauth_config_path=config_path,
        open_browser=False,
        timeout=321,
    )

    assert result.action == "authorized"
    assert result.provider_mode == "development"
    assert result.production_authorized is False
    assert result.scope == DRIVE_READONLY_SCOPE
    assert captured["payload"]["client_secret"] == canary_secret
    assert captured["payload"]["scope"] == DRIVE_READONLY_SCOPE
    assert captured["timeout"] == 321
    assert captured["open_browser"] is False
    assert canary_secret not in result.model_dump_json()
    assert "authorization-code" not in result.model_dump_json()


def test_provider_rejects_runtime_fingerprint_or_mode_mismatch(tmp_path):
    config_path = _oauth_config(tmp_path / "oauth.json")
    target = RuntimeTarget(
        name="reader",
        url="https://runtime.example",
        token="runtime-token",
    )

    class Executor:
        def authorize(self, _target, _payload, *, timeout):
            assert timeout == 60
            return _remote_status(
                oauth_config_sha256="sha256:" + ("f" * 64),
                provider_mode="production",
            )

    provider = DriveReadonlyProvider(
        runtime_executor=Executor(),
        authorization_capture=lambda *_args, **_kwargs: AuthorizationGrant(
            code="authorization-code",
            code_verifier="v" * 64,
            redirect_uri="http://127.0.0.1:49152/callback",
        ),
    )

    with pytest.raises(BetterColabError) as failure:
        provider.authorize(
            target,
            oauth_config_path=config_path,
            timeout=60,
        )

    assert failure.value.error.code == "DRIVE_AUTH_INCOMPLETE"


def test_provider_without_bundled_verified_config_fails_closed():
    provider = DriveReadonlyProvider(
        runtime_executor=object(),
        authorization_capture=lambda *_args, **_kwargs: None,
    )
    target = RuntimeTarget(
        name="reader",
        url="https://runtime.example",
        token="runtime-token",
    )

    with pytest.raises(BetterColabError) as failure:
        provider.authorize(target, oauth_config_path=None)

    assert failure.value.error.code == "PRODUCTION_OAUTH_UNAVAILABLE"
    assert failure.value.exit_code == 3


def test_only_exact_bundled_config_can_activate_production_mode(
    mocker,
    tmp_path,
):
    bundled = _oauth_config(tmp_path / drive_readonly.PRODUCTION_OAUTH_CONFIG_RESOURCE)
    parsed = load_oauth_client_config(bundled)
    mocker.patch.object(
        drive_readonly,
        "PRODUCTION_OAUTH_CONFIG_SHA256",
        parsed.sha256,
    )
    mocker.patch.object(
        drive_readonly.resources,
        "files",
        return_value=tmp_path,
    )
    provider = DriveReadonlyProvider()

    production = provider.prepare_authorization(None, timeout=600)
    development = provider.prepare_authorization(bundled, timeout=600)

    assert production.provider_mode == "production"
    assert production.config.sha256 == parsed.sha256
    assert development.provider_mode == "development"
    assert development.config.sha256 == parsed.sha256

    bundled.write_text(bundled.read_text(encoding="utf-8") + "\n", encoding="utf-8")
    with pytest.raises(BetterColabError) as failure:
        provider.prepare_authorization(None, timeout=600)
    assert failure.value.error.code == "PRODUCTION_OAUTH_CONFIG_INVALID"


def test_exact_bundled_config_produces_authorized_production_receipt(
    mocker,
    tmp_path,
):
    bundled = _oauth_config(tmp_path / drive_readonly.PRODUCTION_OAUTH_CONFIG_RESOURCE)
    parsed = load_oauth_client_config(bundled)
    mocker.patch.object(
        drive_readonly,
        "PRODUCTION_OAUTH_CONFIG_SHA256",
        parsed.sha256,
    )
    mocker.patch.object(
        drive_readonly.resources,
        "files",
        return_value=tmp_path,
    )

    class Executor:
        def authorize(self, _target, payload, *, timeout):
            assert timeout == 60
            assert payload["provider_mode"] == "production"
            assert payload["oauth_config_sha256"] == parsed.sha256
            return _remote_status(
                oauth_config_sha256=parsed.sha256,
                provider_mode="production",
            )

    provider = DriveReadonlyProvider(
        runtime_executor=Executor(),
        authorization_capture=lambda *_args, **_kwargs: AuthorizationGrant(
            code="authorization-code",
            code_verifier="v" * 64,
            redirect_uri="http://127.0.0.1:49152/callback",
        ),
    )
    result = provider.authorize(
        RuntimeTarget(
            name="reader",
            url="https://runtime.example",
            token="runtime-token",
        ),
        oauth_config_path=None,
        timeout=60,
    )

    assert result.provider_mode == "production"
    assert result.production_authorized is True
    assert result.oauth_config_sha256 == parsed.sha256


def test_oauth_fingerprint_is_over_exact_file_bytes(tmp_path):
    config_path = _oauth_config(tmp_path / "oauth.json")
    encoded = config_path.read_bytes().replace(b"\n", b"\r\n")
    config_path.write_bytes(encoded)
    config_path.chmod(0o600)

    config = load_oauth_client_config(config_path)

    import hashlib

    assert config.sha256 == "sha256:" + hashlib.sha256(encoded).hexdigest()


def test_runtime_executor_sends_secret_payload_once_via_password_stdin():
    canary = "CANARY-one-time-code"
    sent = []
    created = []
    persisted = []

    class FakeRuntime:
        def __init__(self, url, token, **kwargs):
            self.url = url
            self.token = token
            self.kwargs = kwargs
            self._raw_client = SimpleNamespace(input=sent.append)
            self.stopped = False
            created.append(self)

        def execute_code(
            self,
            code,
            *,
            allow_stdin=False,
            stdin_hook=None,
            timeout=None,
        ):
            assert canary not in code
            assert allow_stdin is True
            self.kwargs["on_kernel_started"]("kernel-new")
            self.kwargs["on_session_started"]("jupyter-new")
            stdin_hook(
                {
                    "msg_type": "input_request",
                    "content": {
                        "prompt": REMOTE_SECRET_PROMPT,
                        "password": True,
                    },
                }
            )
            return [
                {"text": REMOTE_RESULT_PREFIX + json.dumps(_remote_status()) + "\n"}
            ]

        def stop(self):
            self.stopped = True

    target = RuntimeTarget(
        name="reader",
        url="https://runtime.example",
        token="runtime-token",
        persist_identity=lambda kernel, session: persisted.append((kernel, session)),
    )
    executor = DriveRuntimeExecutor(runtime_factory=FakeRuntime)

    result = executor.authorize(
        target,
        {
            "authorization_code": canary,
            "code_verifier": "v" * 64,
            "redirect_uri": "http://127.0.0.1:49152/callback",
            "client_id": "client-id",
            "client_secret": "client-secret",
            "token_uri": "https://oauth2.googleapis.com/token",
            "scope": DRIVE_READONLY_SCOPE,
            "oauth_config_sha256": "sha256:" + ("a" * 64),
            "provider_mode": "development",
        },
        timeout=600,
    )

    assert result["credential_present"] is True
    assert len(sent) == 1
    assert canary in sent[0]
    assert persisted[-1] == ("kernel-new", "jupyter-new")
    assert created[0].stopped is True


def test_runtime_executor_does_not_persist_mixed_old_and_new_identity():
    persisted = []

    class FakeRuntime:
        def __init__(self, *_args, **kwargs):
            self.kwargs = kwargs

        def execute_code(self, *_args, **_kwargs):
            self.kwargs["on_kernel_started"]("kernel-new")
            assert persisted == []
            self.kwargs["on_session_started"]("jupyter-new")
            return [
                {"text": REMOTE_RESULT_PREFIX + json.dumps(_remote_status()) + "\n"}
            ]

        def stop(self):
            pass

    executor = DriveRuntimeExecutor(runtime_factory=FakeRuntime)
    target = RuntimeTarget(
        name="reader",
        url="https://runtime.example",
        token="runtime-token",
        kernel_id="kernel-old",
        session_id="jupyter-old",
        persist_identity=lambda kernel, session: persisted.append((kernel, session)),
    )

    executor.status(target, timeout=30)

    assert persisted == [("kernel-new", "jupyter-new")]


def test_runtime_executor_rejects_duplicate_secret_requests():
    sent = []

    class FakeRuntime:
        def __init__(self, *_args, **_kwargs):
            self._raw_client = SimpleNamespace(input=sent.append)

        def execute_code(self, _code, *, stdin_hook=None, **_kwargs):
            message = {
                "msg_type": "input_request",
                "content": {
                    "prompt": REMOTE_SECRET_PROMPT,
                    "password": True,
                },
            }
            stdin_hook(message)
            stdin_hook(message)
            return []

        def stop(self):
            pass

    executor = DriveRuntimeExecutor(runtime_factory=FakeRuntime)
    target = RuntimeTarget(
        name="reader",
        url="https://runtime.example",
        token="runtime-token",
    )

    with pytest.raises(BetterColabError) as failure:
        executor.authorize(
            target,
            {"authorization_code": "secret"},
            timeout=600,
        )

    assert failure.value.error.code == "DRIVE_AUTH_SECRET_HANDOFF_FAILED"
    assert len(sent) == 1


def test_runtime_executor_requires_explicit_success_marker():
    status_without_marker = _remote_status()
    status_without_marker.pop("ok")

    class FakeRuntime:
        def __init__(self, *_args, **_kwargs):
            pass

        def execute_code(self, *_args, **_kwargs):
            return [
                {
                    "text": REMOTE_RESULT_PREFIX
                    + json.dumps(status_without_marker)
                    + "\n"
                }
            ]

        def stop(self):
            pass

    executor = DriveRuntimeExecutor(runtime_factory=FakeRuntime)
    target = RuntimeTarget(
        name="reader",
        url="https://runtime.example",
        token="runtime-token",
    )

    with pytest.raises(BetterColabError) as failure:
        executor.status(target, timeout=30)

    assert failure.value.error.code == "DRIVE_AUTH_RUNTIME_FAILED"


def test_runtime_constructor_errors_are_redacted():
    canary = "CANARY-runtime-constructor"

    class FailingRuntime:
        def __init__(self, *_args, **_kwargs):
            raise RuntimeError(canary)

    executor = DriveRuntimeExecutor(runtime_factory=FailingRuntime)
    target = RuntimeTarget(
        name="reader",
        url="https://runtime.example",
        token="runtime-token",
    )

    with pytest.raises(BetterColabError) as failure:
        executor.status(target, timeout=30)

    assert failure.value.error.code == "DRIVE_AUTH_RUNTIME_FAILED"
    assert canary not in str(failure.value)
    assert canary not in failure.value.error.model_dump_json()


@pytest.mark.parametrize(
    ("initial_scope", "refresh_scope"),
    [
        (None, DRIVE_READONLY_SCOPE),
        (
            DRIVE_READONLY_SCOPE + " https://www.googleapis.com/auth/drive.file",
            DRIVE_READONLY_SCOPE,
        ),
        (DRIVE_READONLY_SCOPE, None),
        (
            DRIVE_READONLY_SCOPE,
            DRIVE_READONLY_SCOPE + " https://www.googleapis.com/auth/cloud-platform",
        ),
    ],
)
def test_remote_authorize_rejects_absent_or_combined_granted_scopes(
    mocker,
    monkeypatch,
    tmp_path,
    initial_scope,
    refresh_scope,
):
    mocker.patch(
        "getpass.getpass",
        return_value=json.dumps(_runtime_payload()),
    )
    mocker.patch(
        "urllib.request.urlopen",
        side_effect=[
            _FakeHttpResponse(
                {
                    "access_token": "access-token",
                    "refresh_token": "refresh-token",
                    "token_type": "Bearer",
                    "scope": initial_scope,
                }
            ),
            _FakeHttpResponse(
                {
                    "access_token": "refreshed-token",
                    "token_type": "Bearer",
                    "scope": refresh_scope,
                }
            ),
        ],
    )

    result, credential_path = _run_isolated_remote(
        _REMOTE_AUTHORIZE,
        tmp_path,
        monkeypatch=monkeypatch,
    )

    assert result == {"ok": False, "error_code": "AUTHORIZATION_FAILED"}
    assert not credential_path.exists()


def test_remote_authorize_writes_only_refresh_credential_with_private_mode(
    mocker,
    monkeypatch,
    tmp_path,
):
    payload = _runtime_payload()
    mocker.patch("getpass.getpass", return_value=json.dumps(payload))
    mocker.patch(
        "urllib.request.urlopen",
        side_effect=[
            _FakeHttpResponse(
                {
                    "access_token": "CANARY-initial-access-token",
                    "refresh_token": "CANARY-refresh-token",
                    "token_type": "Bearer",
                    "scope": DRIVE_READONLY_SCOPE,
                }
            ),
            _FakeHttpResponse(
                {
                    "access_token": "CANARY-refreshed-access-token",
                    "token_type": "Bearer",
                    "scope": DRIVE_READONLY_SCOPE,
                }
            ),
        ],
    )

    result, credential_path, namespace = _run_isolated_remote(
        _REMOTE_AUTHORIZE,
        tmp_path,
        monkeypatch=monkeypatch,
        include_namespace=True,
    )

    credential = json.loads(credential_path.read_text(encoding="utf-8"))
    assert result["ok"] is True
    assert result["scope"] == DRIVE_READONLY_SCOPE
    assert credential_path.stat().st_mode & 0o777 == 0o600
    assert credential_path.parent.stat().st_mode & 0o777 == 0o700
    assert credential["refresh_token"] == "CANARY-refresh-token"
    assert "access_token" not in credential
    assert "CANARY" not in json.dumps(result)
    assert os.environ["GOOGLE_APPLICATION_CREDENTIALS"] == str(credential_path)
    for variable in (
        "_bc_payload",
        "_bc_token",
        "_bc_refresh_token",
        "_bc_access_token",
        "_bc_refreshed",
        "_bc_credential",
        "_bc_bytes",
        "_bc_view",
    ):
        assert namespace.get(variable) is None


def test_remote_revoke_retains_credential_unless_http_200_is_proven(
    mocker,
    monkeypatch,
    tmp_path,
):
    runtime_root = tmp_path / "better-colab"
    credential_path = runtime_root / "credentials" / "google-drive-readonly.json"
    credential_path.parent.mkdir(parents=True, mode=0o700)
    credential_path.write_text(
        json.dumps(
            {
                "client_id": "client-id",
                "client_secret": "client-secret",
                "refresh_token": "refresh-token",
                "better_colab_scope": DRIVE_READONLY_SCOPE,
                "better_colab_oauth_config_sha256": "sha256:" + ("a" * 64),
                "better_colab_provider_mode": "development",
            }
        ),
        encoding="utf-8",
    )
    credential_path.chmod(0o600)
    canary = "CANARY-revocation-transport"
    mocker.patch(
        "urllib.request.urlopen",
        side_effect=URLError(canary),
    )

    result, observed_path, namespace = _run_isolated_remote(
        _REMOTE_REVOKE,
        tmp_path,
        monkeypatch=monkeypatch,
        include_namespace=True,
    )

    assert observed_path == credential_path
    assert credential_path.exists()
    assert result == {"ok": False, "error_code": "REVOCATION_FAILED"}
    assert canary not in json.dumps(result)
    assert namespace.get("_bc_credential") is None
    assert namespace.get("_bc_request") is None
    assert namespace.get("_bc_response") is None


def test_remote_status_clears_refreshed_tokens_from_kernel_namespace(
    mocker,
    monkeypatch,
    tmp_path,
):
    runtime_root = tmp_path / "better-colab"
    credential_path = runtime_root / "credentials" / "google-drive-readonly.json"
    credential_path.parent.mkdir(parents=True, mode=0o700)
    credential_path.write_text(
        json.dumps(
            {
                "client_id": "client-id",
                "client_secret": "client-secret",
                "refresh_token": "CANARY-refresh-token",
                "better_colab_scope": DRIVE_READONLY_SCOPE,
                "better_colab_oauth_config_sha256": "sha256:" + ("a" * 64),
                "better_colab_provider_mode": "development",
            }
        ),
        encoding="utf-8",
    )
    credential_path.chmod(0o600)
    mocker.patch(
        "urllib.request.urlopen",
        return_value=_FakeHttpResponse(
            {
                "access_token": "CANARY-status-access-token",
                "token_type": "Bearer",
                "scope": DRIVE_READONLY_SCOPE,
            }
        ),
    )

    result, observed_path, namespace = _run_isolated_remote(
        _REMOTE_STATUS,
        tmp_path,
        monkeypatch=monkeypatch,
        include_namespace=True,
    )

    assert observed_path == credential_path
    assert result["ok"] is True
    assert result["refresh_valid"] is True
    assert "CANARY" not in json.dumps(result)
    assert namespace.get("_bc_credential") is None
    assert namespace.get("_bc_refresh") is None


def test_remote_revoke_deletes_credential_after_proven_http_200(
    mocker,
    monkeypatch,
    tmp_path,
):
    runtime_root = tmp_path / "better-colab"
    credential_path = runtime_root / "credentials" / "google-drive-readonly.json"
    credential_path.parent.mkdir(parents=True, mode=0o700)
    credential_path.write_text(
        json.dumps(
            {
                "client_id": "client-id",
                "client_secret": "client-secret",
                "refresh_token": "refresh-token",
                "better_colab_scope": DRIVE_READONLY_SCOPE,
                "better_colab_oauth_config_sha256": "sha256:" + ("a" * 64),
                "better_colab_provider_mode": "development",
            }
        ),
        encoding="utf-8",
    )
    credential_path.chmod(0o600)
    mocker.patch(
        "urllib.request.urlopen",
        return_value=_FakeHttpResponse(b"", status=200),
    )

    result, observed_path = _run_isolated_remote(
        _REMOTE_REVOKE,
        tmp_path,
        monkeypatch=monkeypatch,
    )

    assert observed_path == credential_path
    assert not credential_path.exists()
    assert result["ok"] is True
    assert result["credential_present"] is False


def test_client_missing_production_config_fails_before_session_probe(
    mocker,
    tmp_path,
):
    client = BetterColabClient(
        config_path=tmp_path / "sessions.json",
        oauth_config_path=tmp_path / "control-oauth.json",
        paths=StatePaths(
            state_dir=tmp_path / "state",
            runtime_dir=tmp_path / "run",
        ),
    )
    probe = mocker.patch.object(client, "session_probe")
    lease = mocker.patch.object(client, "session_lease")

    with pytest.raises(BetterColabError) as failure:
        client.drive_auth_authorize("reader")

    assert failure.value.error.code == "PRODUCTION_OAUTH_UNAVAILABLE"
    probe.assert_not_called()
    lease.assert_not_called()


def test_client_unsafe_development_config_fails_before_session_probe(
    mocker,
    tmp_path,
):
    private_config = _oauth_config(tmp_path / "oauth.json")
    unsafe_config = tmp_path / "oauth-link.json"
    unsafe_config.symlink_to(private_config)
    client = BetterColabClient(
        config_path=tmp_path / "sessions.json",
        oauth_config_path=tmp_path / "control-oauth.json",
        paths=StatePaths(
            state_dir=tmp_path / "state",
            runtime_dir=tmp_path / "run",
        ),
    )
    probe = mocker.patch.object(client, "session_probe")
    lease = mocker.patch.object(client, "session_lease")

    with pytest.raises(BetterColabError) as failure:
        client.drive_auth_authorize(
            "reader",
            oauth_config_path=unsafe_config,
        )

    assert failure.value.error.code == "UNSAFE_OAUTH_CONFIG"
    probe.assert_not_called()
    lease.assert_not_called()


def test_runtime_errors_do_not_expose_remote_canaries():
    canary = "CANARY-remote-traceback"

    class FakeRuntime:
        def __init__(self, *_args, **_kwargs):
            pass

        def execute_code(self, *_args, **_kwargs):
            return [
                {
                    "output_type": "error",
                    "ename": "RuntimeError",
                    "evalue": canary,
                    "traceback": [canary],
                }
            ]

        def stop(self):
            pass

    executor = DriveRuntimeExecutor(runtime_factory=FakeRuntime)
    target = RuntimeTarget(
        name="reader",
        url="https://runtime.example",
        token="runtime-token",
    )

    with pytest.raises(BetterColabError) as failure:
        executor.status(target, timeout=30)

    assert failure.value.error.code == "DRIVE_AUTH_RUNTIME_FAILED"
    assert canary not in str(failure.value)
    assert canary not in failure.value.error.model_dump_json()


def test_typed_client_probes_leases_and_persists_drive_kernel_identity(
    mocker,
    tmp_path,
):
    client = BetterColabClient(
        config_path=tmp_path / "sessions.json",
        oauth_config_path=tmp_path / "control-oauth.json",
        paths=StatePaths(
            state_dir=tmp_path / "state",
            runtime_dir=tmp_path / "run",
        ),
    )
    from better_colab.storage import StoredSession

    stored = StoredSession(
        variant="DEFAULT",
        profile_id=client.profile.profile_id,
        created_at="now",
        updated_at="now",
        name="reader",
        endpoint="endpoint",
        backend_url="https://runtime.example",
        runtime_token="runtime-secret",
        hardware="NONE",
        kernel_id="kernel-old",
        jupyter_session_id="jupyter-old",
    )
    mocker.patch.object(client, "_session_connection", return_value=stored)
    update = mocker.patch.object(client, "_update_session_connection")
    health = SessionHealthResult(
        name="reader",
        endpoint="endpoint",
        hardware="CPU",
        variant="DEFAULT",
        controller_alive=True,
        backend_alive=True,
        kernel_connected=True,
        kernel_execution_ready=True,
        kernel_probe_at="2026-08-28T00:00:00Z",
        kernel_probe_latency_ms=1,
        kernel_probe_error=None,
    )
    probe = mocker.patch.object(client, "session_probe", return_value=health)
    lease = mocker.patch.object(
        client,
        "session_lease",
        return_value=contextlib.nullcontext(),
    )
    provider = mocker.patch.object(client, "_drive_provider").return_value
    provider.status.return_value = DriveReadonlyProvider._normalize_status(
        "reader",
        _remote_status(),
    )

    result = client.drive_auth_status("reader")

    assert result.session == "reader"
    probe.assert_called_once_with("reader", timeout=10)
    lease.assert_called_once_with("reader", reconnect=True)
    target = provider.status.call_args.args[0]
    assert target.kernel_id == "kernel-old"
    assert target.session_id == "jupyter-old"
    target.persist_identity("kernel-new", "jupyter-new")
    update.assert_called_once_with(
        stored, kernel_id="kernel-new", jupyter_session_id="jupyter-new"
    )


def test_typed_client_reports_session_removed_during_probe(mocker, tmp_path):
    client = BetterColabClient(
        config_path=tmp_path / "sessions.json",
        oauth_config_path=tmp_path / "control-oauth.json",
        paths=StatePaths(
            state_dir=tmp_path / "state",
            runtime_dir=tmp_path / "run",
        ),
    )
    from better_colab.storage import StoredSession

    stored = StoredSession(
        variant="DEFAULT",
        profile_id=client.profile.profile_id,
        created_at="now",
        updated_at="now",
        name="reader",
        endpoint="endpoint",
        backend_url="https://runtime.example",
        runtime_token="runtime-secret",
        hardware="NONE",
        kernel_id="kernel-old",
        jupyter_session_id="jupyter-old",
    )
    mocker.patch.object(
        client,
        "_session_connection",
        side_effect=[stored, None],
    )
    mocker.patch.object(
        client,
        "session_probe",
        return_value=SessionHealthResult(
            name="reader",
            endpoint="endpoint",
            hardware="CPU",
            variant="DEFAULT",
            controller_alive=True,
            backend_alive=True,
            kernel_connected=True,
            kernel_execution_ready=True,
            kernel_probe_at="2026-08-28T00:00:00Z",
            kernel_probe_latency_ms=1,
            kernel_probe_error=None,
        ),
    )

    with pytest.raises(BetterColabError) as failure:
        client.drive_auth_status("reader")

    assert failure.value.error.code == "SESSION_NOT_FOUND"
    assert "after probe" in failure.value.error.message
