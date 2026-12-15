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

from typing import NoReturn, Optional

import typer
from typing_extensions import Annotated

from colab_cli import auto_update
from colab_cli.auto_update import get_app_version
from colab_cli.common import state


def pay():
    """Open the Colab signup page to manage compute units"""
    import webbrowser

    url = "https://colab.research.google.com/signup"
    typer.echo(f"[colab] Opening {url}...")
    webbrowser.open(url)


def url(
    session: Annotated[
        Optional[str], typer.Option("-s", "--session", help="Session name")
    ] = None,
    host: Annotated[
        str,
        typer.Option(
            "--host",
            help=(
                "Colab frontend host (origin) to use for the URL. The Colab "
                "frontend resolves `dbu` against `window.location.origin`, "
                "so this only changes the page origin, not the embedded "
                "backend path."
            ),
        ),
    ] = "https://colab.research.google.com",
    open_browser: Annotated[
        bool,
        typer.Option(
            "--open",
            help=(
                "After printing the URL, also open it in the system browser. "
                "Off by default so the command remains pipeable "
                "(e.g. `colab url -s s1 | xclip`)."
            ),
        ),
    ] = False,
):
    """Print a browser URL that connects to an existing session.

    Format: ``https://<host>/notebooks/empty.ipynb?dbu=<urlencoded path>#datalabBackendUrl=<host>/tun/m/<endpoint>``,
    where the path is ``/tun/m/<endpoint>``. When opened, the Colab frontend
    skips ``/tun/m/assign`` and attaches the kernel to our existing VM.

    Two backend-URL signals are embedded:

    - ``?dbu=<urlencoded path>`` — the ``datalab_backend_url`` development
      query flag. The frontend resolves the value against
      ``window.location.origin``.

    - ``#datalabBackendUrl=<full URL>`` — the hash-fragment form. Some
      frontend code paths consult this first and ignore ``dbu``, so we
      emit both for robustness. The fragment value is a FULL URL (with
      scheme + host) and is intentionally NOT URL-encoded — browsers do
      not decode the fragment before passing ``location.hash`` to page
      JS, and Colab's hash parser expects the raw string.

    The fragment's host always matches ``--host`` (the page origin), so
    Colab's same-origin enforcement on the embedded backend URL doesn't
    block the connection, and sandbox/dev users get a sandbox fragment
    automatically.
    """
    # Imported here (not at module top) to mirror the lazy-state pattern used
    # elsewhere in this module and avoid a circular import via colab_cli.common.
    from urllib.parse import quote

    from colab_cli.common import state

    name = state.resolve_session(session)
    s = state.store.get(name)
    if not s:
        typer.echo(f"[colab] Session '{name}' not found.", err=True)
        raise typer.Exit(code=1)

    # Strip a trailing slash so we don't produce `https://host//notebooks/...`
    # or `https://host//tun/m/...` in the fragment URL.
    host_clean = host.rstrip("/")
    backend_path = f"/tun/m/{s.endpoint}"
    # `dbu` value is the backend path. URL-encode it (incl. the slashes via
    # `safe=""`) so the value survives any downstream non-strict query-string
    # re-parsing — this is also the form shown in real Colab connect URLs.
    dbu_value = quote(backend_path, safe="")
    # `#datalabBackendUrl=` value is the FULL backend URL, raw (un-encoded):
    # the browser does not decode the fragment before passing it to page JS,
    # and Colab's hash parser calls `new URL(rawString)` directly. Pinning
    # the host to `host_clean` (not hardcoding research.google.com) keeps
    # this aligned with the page origin so same-origin enforcement passes
    # for sandbox / dev hosts too.
    fragment_value = f"{host_clean}{backend_path}"
    connect_url = (
        f"{host_clean}/notebooks/empty.ipynb"
        f"?dbu={dbu_value}"
        f"#datalabBackendUrl={fragment_value}"
    )

    # Print the URL on its own line with no `[colab]` prefix so the output
    # is pipeable (`colab url -s s1 | xclip`, etc.).
    typer.echo(connect_url)

    if open_browser:
        import webbrowser

        webbrowser.open(connect_url)


def log(
    session: Annotated[
        Optional[str],
        typer.Option(
            "-s",
            "--session",
            help="Session name (if omitted, lists all sessions with logs)",
        ),
    ] = None,
    lines: Annotated[
        Optional[int],
        typer.Option(
            "-n", "--lines", help="Number of lines to show/export (default: all)"
        ),
    ] = None,
    type: Annotated[
        Optional[str],
        typer.Option(
            "-t",
            "--type",
            help="Filter by event type (e.g., execution, file_operation)",
        ),
    ] = None,
    output: Annotated[
        Optional[str],
        typer.Option(
            "-o",
            "--output",
            help="Output file path (suffix determines format: .ipynb, .md, .txt, .jsonl)",
        ),
    ] = None,
):
    """Manage and view session history logs"""
    if not session:
        sessions_with_logs = state.history.list_sessions()
        if not sessions_with_logs:
            typer.echo("[colab] No session history found.")
        else:
            typer.echo("[colab] Sessions with history logs:")
            for n in sorted(sessions_with_logs):
                typer.echo(f"  {n}")
        return

    events = state.history.get_history(session)
    if not events:
        typer.echo(f"[colab] No history found for session '{session}'.")
        return

    if type:
        events = [e for e in events if e.get("event_type") == type]

    if lines:
        events = events[-lines:]

    if output:
        from colab_cli.converter import export_history

        export_history(events, session, output)
    else:
        for event in events:
            ts = event.get("timestamp", "").split(".")[0].replace("T", " ")
            etype = event.get("event_type", "unknown")

            if etype == "execution":
                preview = event.get("code", "").strip().split("\n")[0][:60]
                typer.echo(f"[{ts}] EXEC: {preview}...")
            elif etype == "file_operation":
                typer.echo(
                    f"[{ts}] FILE: {event.get('op')} {event.get('path', event.get('remote', ''))}"
                )
            elif etype == "automation":
                typer.echo(f"[{ts}] AUTO: {event.get('op')}")
            elif etype == "stdin_request":
                typer.echo(f"[{ts}] INPT: {event.get('prompt', '').strip()}")
            elif etype == "input_reply":
                typer.echo(f"[{ts}] RPLY: {event.get('value', '').strip()}")
            else:
                typer.echo(f"[{ts}] EVENT: {etype}")


def whoami():
    """[debug] Print the active credentials' identity, scopes, and expiry.

    Mints an access token using the same path the rest of the CLI uses
    (`auth.get_credentials(...)` honoring the global `--auth=...` flag),
    then queries Google's tokeninfo endpoint and prints a human-readable
    summary. Useful when debugging "why is my call to
    colab.pa.googleapis.com 403-ing" — the answer is almost always a
    missing scope or a token whose `email` doesn't match what you
    expected.

    Hidden from `colab --help` because end users shouldn't need it; reach
    it via `colab whoami --help` or by knowing the name.
    """
    import json
    import urllib.error
    import urllib.parse
    import urllib.request

    from colab_cli.auth import get_credentials
    from colab_cli.common import state

    provider = state.auth_provider

    # Mint a fresh token. Some credential types (service-account, GCE, some
    # impersonated creds) don't populate `.token` until refresh() is called,
    # so we always refresh — cheap, ~1 RPC, and avoids a confusing
    # `creds.token is None` failure mode for valid credentials.
    sess = get_credentials(state.client_oauth_config, provider=provider)
    creds = sess.credentials
    try:
        from google.auth.transport.requests import Request as _GoogleAuthRequest

        creds.refresh(_GoogleAuthRequest())
    except Exception as e:
        typer.echo(f"[colab] whoami: failed to refresh credentials: {e}", err=True)
        raise typer.Exit(code=1)

    token = creds.token
    if not token:
        typer.echo(
            "[colab] whoami: credentials have no access token after refresh; "
            "the auth provider may have failed silently.",
            err=True,
        )
        raise typer.Exit(code=1)

    # Hit Google's tokeninfo endpoint. We use stdlib urllib (rather than the
    # already-authorized `sess`) deliberately: tokeninfo accepts the token as
    # a query parameter and does NOT want a Bearer header alongside it.
    qs = urllib.parse.urlencode({"access_token": token})
    url = f"https://oauth2.googleapis.com/tokeninfo?{qs}"
    try:
        with urllib.request.urlopen(url, timeout=10) as resp:
            body = resp.read().decode("utf-8")
            info = json.loads(body)
    except urllib.error.HTTPError as e:
        # tokeninfo returns 400 for invalid/expired/revoked tokens with a
        # JSON body like {"error":"invalid_token","error_description":"..."}.
        # Surface that body so the developer can see *why* it was rejected.
        try:
            err_body = e.read().decode("utf-8")
        except Exception:
            err_body = ""
        typer.echo(
            f"[colab] whoami: tokeninfo returned HTTP {e.code}: {err_body or e.reason}",
            err=True,
        )
        raise typer.Exit(code=1)
    except Exception as e:
        typer.echo(f"[colab] whoami: tokeninfo request failed: {e}", err=True)
        raise typer.Exit(code=1)

    # Format. Provider name from the AuthProvider enum (e.g. "adc"); email
    # may be missing for tokens scoped without `userinfo.email`, in which
    # case we say so explicitly rather than printing "Email: None".
    email = info.get("email") or "<unavailable: token has no userinfo.email scope>"
    expires_in = info.get("expires_in")
    try:
        expires_min = int(expires_in) // 60
        expires_str = f"{expires_min}m"
    except (TypeError, ValueError):
        expires_str = str(expires_in) if expires_in else "<unknown>"

    audience = info.get("audience") or info.get("aud") or "<none>"
    scopes = (info.get("scope") or "").split()

    quota_project = state.settings_store.load().quota_project or "<none>"

    typer.echo(f"Auth provider: {provider.value}")
    typer.echo(f"Quota project: {quota_project}")
    typer.echo(f"Email:         {email}")
    typer.echo(f"Audience:      {audience}")
    typer.echo(f"Expires in:    {expires_str}")
    if scopes:
        typer.echo("Scopes:")
        for s in sorted(scopes):
            typer.echo(f"  - {s}")
    else:
        typer.echo("Scopes:        <none>")


def version_command():
    """Show the version of the Colab CLI"""
    typer.echo(f"Version: {get_app_version()}")


def update_command(
    install: Annotated[
        bool,
        typer.Option(
            "--install",
            help=(
                "After checking, run 'pip install -U google-colab-cli' to "
                "upgrade the CLI in place. No-op if already up to date. "
                "Linux and macOS only."
            ),
        ),
    ] = False,
):
    """Check for latest version and print if an update is available"""
    latest = auto_update.check_for_updates(quiet=False)
    if not install:
        return

    if not auto_update.is_self_install_supported():
        typer.echo(
            "[colab] '--install' self-install is only supported on Linux and macOS.",
            err=True,
        )
        raise typer.Exit(code=1)

    if not auto_update._is_newer(latest, auto_update.get_app_version()):
        return

    auto_update.self_install()


def _print_resource(filename: str) -> None:
    import importlib.resources
    import os

    content = None
    try:
        # Try reading from package resources
        ref = importlib.resources.files("colab_cli").joinpath(filename)
        if ref.is_file():
            content = ref.read_text(encoding="utf-8")
    except Exception:
        pass

    if not content:
        # Fallback to local file for development
        local_path = os.path.abspath(
            os.path.join(os.path.dirname(__file__), f"../../../{filename}")
        )
        if os.path.exists(local_path):
            try:
                with open(local_path, "r", encoding="utf-8") as f:
                    content = f.read()
            except Exception:
                pass

    if content:
        typer.echo(content)
    else:
        typer.echo(f"[colab] {filename} content not available.", err=True)
        raise typer.Exit(code=1)


def readme():
    """Print the bundled README.md file"""
    _print_resource("README.md")


def skill():
    """Print the bundled SKILL.md file"""
    _print_resource("SKILL.md")


COLAB_PUBLIC_API_SERVICE = "colaboratory.googleapis.com"


def _fail(message: str, code: int = 1) -> NoReturn:
    typer.echo(f"[colab] {message}", err=True)
    raise typer.Exit(code=code)


def _gcloud_succeeds(gcloud: str, *args: str) -> bool:
    import subprocess

    result = subprocess.run(
        [gcloud, *args], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
    )
    return result.returncode == 0


def _run_gcloud(gcloud: str, *args: str) -> None:
    import shlex
    import subprocess

    display = shlex.join(["gcloud", *args])
    typer.echo(f"[colab] Running: {display}")
    returncode = subprocess.run([gcloud, *args]).returncode
    if returncode != 0:
        _fail(f"Command failed with exit code {returncode}: {display}", returncode)


def init_gcp_project_for_public_api(
    existing_project: Annotated[
        Optional[str],
        typer.Option(
            "--existing-project",
            help="ID of an existing GCP project to use as the Colab Public API quota project.",
        ),
    ] = None,
    new_project_name: Annotated[
        Optional[str],
        typer.Option(
            "--new-project-name",
            help=(
                "ID of a GCP project to create and use as the Colab Public API quota "
                "project. Defaults to colab-cli-public-api-<8 random hex digits> "
                "when neither flag is passed."
            ),
        ),
    ] = None,
):
    """Set up a GCP quota project for the Colab Public API.

    colab-cli is moving from the legacy tunnel API, which is being turned down
    (https://github.com/googlecolab/google-colab-cli/issues/289), to the Colab
    Public API (colaboratory.googleapis.com). Requests to the Public API are
    counted against a GCP "quota project" that has the Colab API enabled. No
    billing account is required.

    With no flags, creates a project named colab-cli-public-api-<8 random hex
    digits>. Pass --new-project-name to choose the ID, or --existing-project to
    use a project you already have.

    The command then enables the Colab API on the project, makes it the quota
    project for gcloud Application Default Credentials (signing in to gcloud
    when needed), saves it in ~/.config/colab-cli/settings.json and checks
    access like `colab test-public-api`.

    Requires the gcloud CLI. Without it, create the project and enable the
    Colab API in the Cloud Console, then pass --existing-project.
    """
    import secrets
    import shutil

    from colab_cli.auth import ADC_SCOPES
    from colab_cli.common import state

    existing_project = (existing_project or "").strip()
    new_project_name = (new_project_name or "").strip()
    if existing_project and new_project_name:
        _fail("Pass at most one of --existing-project or --new-project-name.", code=2)
    create = not existing_project
    project = (
        existing_project
        or new_project_name
        or f"colab-cli-public-api-{secrets.token_hex(4)}"
    )

    gcloud = shutil.which("gcloud")
    if gcloud:
        adc = ("auth", "application-default")
        login = (*adc, "login", f"--scopes={','.join(ADC_SCOPES)}")
        if _gcloud_succeeds(gcloud, *adc, "print-access-token"):
            typer.echo(
                "[colab] Already authenticated with GCP ADC; skipping initial login."
            )
        else:
            _run_gcloud(gcloud, *login)

        exists = _gcloud_succeeds(gcloud, "projects", "describe", project)
        if create:
            if exists:
                _fail(
                    f"Project '{project}' already exists. To use it, pass "
                    f"--existing-project {project}."
                )
            _run_gcloud(gcloud, "projects", "create", project)
        elif not exists:
            _fail(
                f"Project '{project}' was not found, or the active gcloud account "
                f"cannot access it. To create it, pass --new-project-name {project}."
            )

        _run_gcloud(
            gcloud,
            "services",
            "enable",
            COLAB_PUBLIC_API_SERVICE,
            f"--project={project}",
        )
        _run_gcloud(gcloud, *adc, "set-quota-project", project)
        _run_gcloud(gcloud, *login, f"--billing-project={project}")
    elif create:
        _fail(
            "'gcloud' CLI not found on PATH, so the project cannot be created "
            "automatically.\n\n"
            "To set it up manually (no billing account required):\n"
            "  1. Create the project at:\n"
            "     https://console.cloud.google.com/projectcreate\n"
            f"  2. Enable the Colab API ({COLAB_PUBLIC_API_SERVICE}) on it:\n"
            f"     https://console.cloud.google.com/apis/library/{COLAB_PUBLIC_API_SERVICE}\n"
            "  3. Save the project and verify access with:\n"
            "     colab init-gcp-project-for-public-api --existing-project <PROJECT_ID>\n\n"
            "Or install the Google Cloud SDK and re-run this command."
        )
    else:
        typer.echo(
            f"[colab] 'gcloud' CLI not found on PATH; skipping automated setup and "
            f"assuming '{project}' already has {COLAB_PUBLIC_API_SERVICE} enabled."
        )

    settings = state.settings_store.load()
    settings.quota_project = project
    state.settings_store.save(settings)
    state._client = None
    typer.echo(f"[colab] Saved quota project '{project}' to settings.")

    whoami()
    test_public_api()


def test_public_api():
    """Check access to the Colab Public API and show how to set it up.

    Probes the Colab Public API (colaboratory.googleapis.com) and the legacy
    tunnel API (colab.research.google.com) with your current credentials, and
    prints the setup steps when the Public API is not ready.

    The tunnel API is being turned down; see
    https://github.com/googlecolab/google-colab-cli/issues/289. Until a quota
    project is saved with `colab init-gcp-project-for-public-api`, this check
    also runs (on stderr) before every command that talks to Colab.
    """
    from colab_cli.common import report_public_api_access, state

    state.check_public_api_setup = False
    report_public_api_access(state.client, state.settings_store.load().quota_project)


def logout():
    """Sign out by clearing the local OAuth2 token

    Removes cached OAuth2 credentials and local runtime proxy tokens without
    revoking the shared Google Cloud SDK OAuth grant or stopping running VMs.
    """
    import logging

    from colab_cli.auth import AuthProvider, clear_oauth_token
    from colab_cli.common import state

    if state.auth_provider == AuthProvider.ADC:
        typer.echo(
            "[colab] Using --auth=adc. Run 'gcloud auth application-default "
            "revoke' to sign out."
        )
        return

    try:
        removed = clear_oauth_token()
    except Exception as e:
        logging.getLogger(__name__).warning("Failed to clear OAuth token: %s", e)
        typer.echo(
            f"[colab] Failed to clear OAuth token ({e}).",
            err=True,
        )
        raise typer.Exit(code=1)

    typer.echo("[colab] Logged out." if removed else "[colab] Already logged out.")

    try:
        settings = state.settings_store.load()
        if (
            settings.public_api_supported is not None
            or settings.tunnel_api_supported is not None
        ):
            settings.public_api_supported = None
            settings.tunnel_api_supported = None
            state.settings_store.save(settings)
    except Exception:
        pass

    try:
        active = state.store.list()
        for s in active.values():
            if s.token or s.token_expires_at is not None:
                s.token = ""
                s.token_expires_at = None
                state.store.add(s)
    except Exception as e:
        typer.echo(
            f"[colab] Warning: Could not update local session cache ({e}).",
            err=True,
        )
        return

    if active:
        typer.echo(
            f"[colab] Warning: {len(active)} local session(s) may still be "
            "running on the previous account.",
            err=True,
        )


def register(app: typer.Typer):
    app.command()(pay)
    app.command()(log)
    app.command()(logout)
    app.command(name="url")(url)
    app.command(name="version")(version_command)
    app.command(name="update")(update_command)
    # Developer-only debugging aid; hidden from `colab --help` but still
    # reachable via `colab whoami` / `colab whoami --help`.
    app.command(name="whoami", hidden=True)(whoami)
    app.command(name="test-public-api")(test_public_api)
    app.command(name="init-gcp-project-for-public-api")(init_gcp_project_for_public_api)
    app.command(name="readme")(readme)
    app.command(name="README", hidden=True)(readme)
    app.command(name="skill")(skill)
    app.command(name="SKILL", hidden=True)(skill)
