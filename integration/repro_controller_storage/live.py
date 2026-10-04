"""Live CLI: two disposable CPU VMs, concurrent upload/execution, emergency cleanup."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path


def main():
    root = Path(tempfile.mkdtemp(prefix="bc-live-storage-"))
    env = {
        **os.environ,
        "XDG_STATE_HOME": str(root / "state"),
        "XDG_RUNTIME_DIR": str(root / "run"),
    }
    binary = str(Path(sys.executable).parent / "better-colab")
    prefix = [binary, "--config", str(root / "legacy.json")]
    endpoints = []
    names = ["storage-live-a", "storage-live-b"]
    report = {"allocated_endpoints": endpoints, "work_dir": str(root)}
    upload = None

    def persist():
        target = root / "report.json"
        target.write_text(json.dumps(report, indent=2))
        target.chmod(0o600)

    def command(*args, source=None, timeout=180, environment=env):
        result = subprocess.run(
            [*prefix, *args, "--format=json"],
            input=source,
            capture_output=True,
            text=True,
            env=environment,
            timeout=timeout,
        )
        payload = json.loads(result.stdout)
        if result.returncode or not payload["ok"]:
            raise RuntimeError(
                f"CLI failure: {payload.get('error', {}).get('code', 'unknown')} ({result.returncode})"
            )
        return payload["result"]

    persist()
    try:
        report["initial_remote_endpoints"] = [
            a["endpoint"] for a in command("sessions", "--remote")["assignments"]
        ]
        for name in names:
            result = command("session", "ensure", name)
            endpoints.append(result["endpoint"])
            persist()
            print(
                json.dumps({"allocated": name, "endpoint": result["endpoint"]}),
                flush=True,
            )
            assert command("session", "probe", name, "--timeout", "30")[
                "kernel_execution_ready"
            ]
            report[f"contents_{name}"] = command("ls", "-s", name, "content")["type"]
            persist()
        source = root / "upload.bin"
        with source.open("wb") as file:
            file.truncate(230_000_000)
        digest = hashlib.sha256(source.read_bytes()).hexdigest()
        started = time.monotonic()
        upload = subprocess.Popen(
            [
                *prefix,
                "upload",
                "-s",
                names[0],
                str(source),
                "content/storage-upload.bin",
                "--format=json",
            ],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        execution = command(
            "execution",
            "start",
            "--session",
            names[1],
            "--detach",
            "--idempotency-key",
            "overlap",
            source="import time\ntime.sleep(10)\nprint('overlap-finished')\n",
        )
        report["upload_overlapped_execution"] = upload.poll() is None
        samples = []
        for _ in range(5):
            before = time.monotonic()
            assert command("session", "list")["sessions"]
            samples.append((time.monotonic() - before) * 1000)
            assert command("controller", "status")["storage_health"] == "healthy"
        stdout, _stderr = upload.communicate(timeout=240)
        report["upload_result"] = json.loads(stdout)
        persist()
        assert upload.returncode == 0, "230 MB upload failed"
        assert json.loads(stdout)["ok"]
        assert (
            command("execution", "wait", execution["execution_id"], "--timeout", "60")[
                "state"
            ]
            == "finished"
        )
        validation = command(
            "execution",
            "start",
            "--session",
            names[0],
            "--idempotency-key",
            "validate-upload",
            source="import hashlib, os\np='/content/storage-upload.bin'\n"
            f"assert os.path.getsize(p)==230000000\nassert hashlib.file_digest(open(p,'rb'),'sha256').hexdigest()=={digest!r}\nprint('upload-verified')\n",
        )
        assert validation["state"] == "finished"
        report.update(
            upload_bytes=230_000_000,
            upload_sha256=digest,
            list_latency_ms=samples,
            overlap_seconds=round(time.monotonic() - started, 2),
            verified=True,
        )
        persist()
    finally:
        if upload is not None and upload.poll() is None:
            upload.terminate()
            upload.wait(timeout=8)
        try:
            command("controller", "stop", "--force", timeout=8)
        except Exception:
            report["controller_stop_unconfirmed"] = True
        broken = root / "unusable-state"
        broken.write_text("not a directory")
        bad_env = {**env, "XDG_STATE_HOME": str(broken), "XDG_RUNTIME_DIR": str(broken)}
        # These must bypass startup, local files, leases, and SQLite entirely.
        command("session", "list", "--remote", environment=bad_env)
        report["remote_listing_with_unusable_state"] = True
        for endpoint in list(endpoints):
            try:
                result = command(
                    "session", "stop", "--endpoint", endpoint, environment=bad_env
                )
                assert result["local_bookkeeping_updated"] is False
            except Exception:
                report.setdefault("cleanup_unconfirmed", []).append(endpoint)
                persist()
        remaining = [
            a["endpoint"]
            for a in command("sessions", "--remote", environment=bad_env)["assignments"]
        ]
        assert not set(endpoints) & set(remaining), "test assignments remain allocated"
        report["remaining_remote_endpoints"] = remaining
        report["cleanup_verified"] = True
        persist()
        print(json.dumps(report), flush=True)


if __name__ == "__main__":
    main()
