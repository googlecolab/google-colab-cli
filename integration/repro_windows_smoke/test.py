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

"""Cross-platform offline CLI smoke test runnable in native PowerShell or POSIX shells.

Run from the repository with ``uv run python integration/repro_windows_smoke/test.py``.
Requires no Bash/WSL, no Colab credentials, and no network access; isolates
``HOME``/``USERPROFILE`` and uses throwaway keyring backends so host state and
the OS keyring are never touched and no VMs are allocated.
"""

import base64
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import zlib

EXPECTED_BUNDLED_CLIENT_ID = (
    "764086051850-6qr4p6gpi6hn506pt8ejuq83di341hur.apps.googleusercontent.com"
)
KEYRING_ENTRY = "google-colab-cli/oauth_token"

FILE_KEYRING_SOURCE = """import json
import os

from keyring.backend import KeyringBackend

PATH = os.environ["FILE_KEYRING_PATH"]


class Keyring(KeyringBackend):
    priority = 1

    def _load(self):
        if not os.path.exists(PATH):
            return {}
        with open(PATH, "r", encoding="utf-8") as f:
            return json.load(f)

    def get_password(self, service, username):
        return self._load().get(f"{service}/{username}")

    def set_password(self, service, username, password):
        data = self._load()
        data[f"{service}/{username}"] = password
        with open(PATH, "w", encoding="utf-8") as f:
            json.dump(data, f)

    def delete_password(self, service, username):
        data = self._load()
        data.pop(f"{service}/{username}", None)
        with open(PATH, "w", encoding="utf-8") as f:
            json.dump(data, f)
"""


def _colab_cmd() -> list[str]:
    script_name = "colab.exe" if sys.platform == "win32" else "colab"
    venv_script = Path(sys.executable).with_name(script_name)
    if venv_script.is_file():
        return [str(venv_script)]
    return [sys.executable, "-m", "colab_cli.cli"]


def _seed_offline_settings(home: Path) -> None:
    cfg_dir = home / ".config" / "colab-cli"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    (cfg_dir / "settings.json").write_text(
        json.dumps({"enable_update_check": False}),
        encoding="utf-8",
    )


def _base_env(
    home: Path,
    *,
    keyring_backend: str = "keyring.backends.null.Keyring",
    extra: dict[str, str] | None = None,
) -> dict[str, str]:
    env = os.environ.copy()
    env["HOME"] = str(home)
    env["USERPROFILE"] = str(home)
    env["PYTHONUTF8"] = "0"
    env["PYTHONUNBUFFERED"] = "1"
    env["PYTHON_KEYRING_BACKEND"] = keyring_backend
    if extra:
        env.update(extra)
    return env


def _run(
    cmd: list[str],
    env: dict[str, str],
    *,
    timeout: int = 30,
) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        cmd,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=timeout,
    )


def _fake_token_json(token_value: str) -> str:
    return json.dumps(
        {
            "token": token_value,
            "refresh_token": "r",
            "client_id": "c",
            "client_secret": "s",
            "token_uri": "https://oauth2.googleapis.com/token",
            "expiry": "2099-01-01T00:00:00Z",
        }
    )


def _read_keyring_token(keyring_file: Path) -> str | None:
    if not keyring_file.is_file():
        return None
    data = json.loads(keyring_file.read_text(encoding="utf-8"))
    raw = data.get(KEYRING_ENTRY)
    if raw is None:
        return None
    if raw.startswith("zlib:"):
        raw = zlib.decompress(base64.b64decode(raw[5:])).decode("utf-8")
    return json.loads(raw).get("token")


class SmokeRunner:
    def __init__(self) -> None:
        self.failures: list[str] = []

    def check(self, label: str, condition: bool, detail: str = "") -> None:
        if condition:
            print(f"  [PASS] {label}")
            return
        self.failures.append(label)
        print(f"  [FAIL] {label}")
        if detail:
            for line in detail.splitlines()[:25]:
                print(f"    | {line}")


def _check_cli_commands(smoke: SmokeRunner, colab: list[str], tmp_dir: Path) -> None:
    print(f"[*] Checking CLI entrypoint ({' '.join(colab)}) under PYTHONUTF8=0")
    home = tmp_dir / "cli_home"
    _seed_offline_settings(home)
    env = _base_env(home)

    help_res = _run([*colab, "--help"], env)
    help_out = help_res.stdout.decode("utf-8", errors="replace")
    help_err = help_res.stderr.decode("utf-8", errors="replace")
    smoke.check(
        "colab --help exits 0 and lists core commands",
        help_res.returncode == 0
        and "Usage:" in help_out
        and all(
            name in help_out for name in ("new", "exec", "ssh", "update", "version")
        ),
        f"rc={help_res.returncode}\n{help_out}\n{help_err}",
    )

    ver_res = _run([*colab, "version"], env)
    ver_out = ver_res.stdout.decode("utf-8", errors="replace").strip()
    ver_err = ver_res.stderr.decode("utf-8", errors="replace")
    smoke.check(
        "colab version prints installed version",
        ver_res.returncode == 0
        and ver_out.startswith("Version: ")
        and len(ver_out.removeprefix("Version: ").strip()) > 0,
        f"rc={ver_res.returncode}\n{ver_out}\n{ver_err}",
    )

    readme_res = _run([*colab, "readme"], env)
    try:
        readme_out = readme_res.stdout.decode("utf-8")
        readme_utf8_ok = True
    except UnicodeDecodeError:
        readme_out = readme_res.stdout.decode("utf-8", errors="replace")
        readme_utf8_ok = False
    readme_err = readme_res.stderr.decode("utf-8", errors="replace")
    smoke.check(
        "colab readme emits valid UTF-8 under PYTHONUTF8=0",
        readme_res.returncode == 0 and readme_utf8_ok and "# Colab CLI" in readme_out,
        f"rc={readme_res.returncode}\n{readme_err}",
    )

    skill_res = _run([*colab, "skill"], env)
    try:
        skill_out = skill_res.stdout.decode("utf-8")
        skill_utf8_ok = True
    except UnicodeDecodeError:
        skill_out = skill_res.stdout.decode("utf-8", errors="replace")
        skill_utf8_ok = False
    skill_err = skill_res.stderr.decode("utf-8", errors="replace")
    smoke.check(
        "colab skill emits non-ASCII UTF-8 under PYTHONUTF8=0",
        skill_res.returncode == 0
        and skill_utf8_ok
        and "# Skill: Colab Session Operator" in skill_out
        and "\u2192" in skill_out,
        f"rc={skill_res.returncode}\n{skill_err}",
    )

    upd_res = _run([*colab, "update", "--help"], env)
    upd_out = " ".join(
        upd_res.stdout.decode("utf-8", errors="replace").replace("\u2502", " ").split()
    )
    upd_err = upd_res.stderr.decode("utf-8", errors="replace")
    smoke.check(
        "colab update --help documents Linux and macOS only",
        upd_res.returncode == 0 and "Linux and macOS only." in upd_out,
        f"rc={upd_res.returncode}\n{upd_out}\n{upd_err}",
    )


def _check_bundled_oauth(smoke: SmokeRunner, colab: list[str], tmp_dir: Path) -> None:
    print("[*] Checking bundled OAuth config fallback (offline, null keyring)")
    home = tmp_dir / "oauth_home"
    _seed_offline_settings(home)
    env = _base_env(home, keyring_backend="keyring.backends.null.Keyring")

    res = _run([*colab, "--auth=oauth2", "sessions"], env)
    combined = (
        res.stdout.decode("utf-8", errors="replace")
        + "\n"
        + res.stderr.decode("utf-8", errors="replace")
    )
    smoke.check(
        "bundled OAuth prompt printed when local config missing",
        "To authorize colab-cli, visit this URL" in combined,
        combined,
    )
    smoke.check(
        "bundled OAuth URL contains default client_id",
        f"client_id={EXPECTED_BUNDLED_CLIENT_ID}" in combined,
        combined,
    )


def _check_legacy_token_migration(smoke: SmokeRunner, tmp_dir: Path) -> None:
    print("[*] Checking legacy token.json -> keyring migration (offline)")
    mods_dir = tmp_dir / "mods"
    mods_dir.mkdir(parents=True, exist_ok=True)
    (mods_dir / "filekeyring.py").write_text(FILE_KEYRING_SOURCE, encoding="utf-8")

    test_home = tmp_dir / "mig_home"
    legacy_path = test_home / ".config" / "colab-cli" / "token.json"
    keyring_file = tmp_dir / "keyring.json"

    def reset_state() -> None:
        if test_home.exists():
            shutil.rmtree(test_home)
        if keyring_file.exists():
            keyring_file.unlink()
        _seed_offline_settings(test_home)
        legacy_path.write_text(_fake_token_json("legacy"), encoding="utf-8")

    def run_auth(backend: str) -> subprocess.CompletedProcess[bytes]:
        existing_pythonpath = os.environ.get("PYTHONPATH", "")
        pythonpath = (
            f"{mods_dir}{os.pathsep}{existing_pythonpath}"
            if existing_pythonpath
            else str(mods_dir)
        )
        env = _base_env(
            test_home,
            keyring_backend=backend,
            extra={
                "PYTHONPATH": pythonpath,
                "FILE_KEYRING_PATH": str(keyring_file),
            },
        )
        code = (
            "from colab_cli.auth import AuthProvider, get_credentials; "
            "get_credentials(provider=AuthProvider.OAUTH2)"
        )
        return _run([sys.executable, "-c", code], env)

    reset_state()
    res1 = run_auth("filekeyring.Keyring")
    out1 = (
        res1.stdout.decode("utf-8", errors="replace")
        + "\n"
        + res1.stderr.decode("utf-8", errors="replace")
    )
    smoke.check(
        "migration 1 (empty keyring): exits 0 without OAuth prompt",
        res1.returncode == 0 and "To authorize colab-cli" not in out1,
        f"rc={res1.returncode}\n{out1}",
    )
    smoke.check(
        "migration 1 (empty keyring): legacy token copied to keyring",
        _read_keyring_token(keyring_file) == "legacy",
        f"stored={_read_keyring_token(keyring_file)!r}",
    )
    smoke.check(
        "migration 1 (empty keyring): legacy token.json deleted",
        not legacy_path.exists(),
    )

    reset_state()
    keyring_file.write_text(
        json.dumps({KEYRING_ENTRY: _fake_token_json("keyring")}),
        encoding="utf-8",
    )
    res2 = run_auth("filekeyring.Keyring")
    out2 = (
        res2.stdout.decode("utf-8", errors="replace")
        + "\n"
        + res2.stderr.decode("utf-8", errors="replace")
    )
    smoke.check(
        "migration 2 (keyring populated): exits 0 without OAuth prompt",
        res2.returncode == 0 and "To authorize colab-cli" not in out2,
        f"rc={res2.returncode}\n{out2}",
    )
    smoke.check(
        "migration 2 (keyring populated): keyring token preserved",
        _read_keyring_token(keyring_file) == "keyring",
        f"stored={_read_keyring_token(keyring_file)!r}",
    )
    smoke.check(
        "migration 2 (keyring populated): legacy token.json deleted",
        not legacy_path.exists(),
    )

    reset_state()
    res3 = run_auth("keyring.backends.fail.Keyring")
    err3 = res3.stderr.decode("utf-8", errors="replace")
    out3 = res3.stdout.decode("utf-8", errors="replace") + "\n" + err3
    smoke.check(
        "migration 3 (failing keyring): exits 0 without OAuth prompt",
        res3.returncode == 0 and "To authorize colab-cli" not in out3,
        f"rc={res3.returncode}\n{out3}",
    )
    smoke.check(
        "migration 3 (failing keyring): stderr warns about keyring save failure",
        "Could not save the OAuth token to the OS keyring" in err3,
        err3,
    )
    smoke.check(
        "migration 3 (failing keyring): legacy token.json preserved",
        legacy_path.exists(),
    )


def main() -> int:
    smoke = SmokeRunner()
    colab = _colab_cmd()
    with tempfile.TemporaryDirectory(prefix="colab-windows-smoke-") as tmp:
        tmp_dir = Path(tmp)
        _check_cli_commands(smoke, colab, tmp_dir)
        _check_bundled_oauth(smoke, colab, tmp_dir)
        _check_legacy_token_migration(smoke, tmp_dir)

    if smoke.failures:
        print(f"[FAILURE] {len(smoke.failures)} check(s) failed.")
        return 1
    print("[SUCCESS] All offline cross-platform smoke checks passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
