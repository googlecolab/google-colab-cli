"""Eight real client processes, five simulated kernels, shutdown and restart."""

from __future__ import annotations

import asyncio
import json
import queue
import sqlite3
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path
from types import SimpleNamespace

from better_colab.client import BetterColabClient
from better_colab.controller import ControllerServer
from better_colab.controller_client import ControllerClient
from better_colab.kernel_transport import KernelEvent, PreparedExecution
from better_colab.session_manager import SessionManager
from better_colab.storage import DurableStore, ProfileSpec, StatePaths


def config(root):
    paths = StatePaths(root / "state", root / "run")
    profile = ProfileSpec.from_values(
        config_path=root / "legacy.json", auth_provider="oauth2", oauth_config_path=None
    )
    return paths, profile


class Transport:
    kernel_id = "kernel"
    jupyter_session_id = "jupyter"

    def __init__(self, _session):
        self.events = queue.Queue()

    def prepare_execution(self, code):
        mid = str(uuid.uuid4())
        return PreparedExecution(message_id=mid, message={"content": {"code": code}})

    def send(self, prepared):
        for channel, kind, content in (
            ("shell", "execute_reply", {"status": "ok"}),
            ("iopub", "status", {"execution_state": "idle"}),
        ):
            self.events.put(
                KernelEvent(
                    channel=channel,
                    message={
                        "header": {"msg_type": kind},
                        "parent_header": {"msg_id": prepared.message_id},
                        "content": content,
                    },
                )
            )

    def next_event(self, timeout):
        try:
            return self.events.get(timeout=timeout)
        except queue.Empty:
            raise TimeoutError from None

    def interrupt(self):
        pass

    def close(self):
        pass


async def serve(root):
    paths, _profile = config(root)
    assignments = [SimpleNamespace(endpoint=f"endpoint-{i}") for i in range(5)]
    SessionManager._control_client = lambda self: SimpleNamespace(
        list_assignments=lambda: assignments,
        keep_alive_assignment=lambda endpoint: None,
    )
    server = ControllerServer(
        paths=paths, transport_factory=Transport, exit_on_deadline=True
    )
    await server.run()


def client(root, index):
    paths, profile = config(root)
    public = BetterColabClient(paths=paths, config_path=profile.config_path)
    controller = ControllerClient(paths=paths, connect_timeout=5)
    for iteration in range(5):
        name = f"s{(index + iteration) % 5}"
        started = public.start_execution(
            session=name,
            source="pass",
            provenance={"kind": "stdin"},
            idempotency_key=f"client-{index}-{iteration}",
            detach=True,
        )
        assert (
            public.wait_execution(started.execution_id, timeout=5).state.value
            == "finished"
        )
        assert len(public.list_sessions().sessions) == 5
        params = controller._profile_params(profile)
        params.update(
            name=name,
            endpoint=f"endpoint-{(index + iteration) % 5}",
            generation="legacy",
        )
        assert controller.request("session.keep_alive", params)["continue"]
        assert public.list_executions(limit=100).next_cursor is None


def main(root):
    paths, profile = config(root)
    with DurableStore(paths=paths, profile=profile) as store:
        for i in range(5):
            store.upsert_session(
                name=f"s{i}",
                endpoint=f"endpoint-{i}",
                backend_url="https://runtime.invalid",
                runtime_token="STRESS-CANARY",
                hardware="CPU",
            )
    for _restart in range(2):
        server = subprocess.Popen([sys.executable, __file__, "serve", str(root)])
        control = ControllerClient(paths=paths, startup_timeout=5, connect_timeout=5)
        try:
            import time

            deadline = time.monotonic() + 5
            while True:
                try:
                    control.status()
                    break
                except Exception:
                    if server.poll() is not None:
                        raise RuntimeError(
                            f"simulated server exited: {server.returncode}"
                        ) from None
                    if time.monotonic() > deadline:
                        raise
                    time.sleep(0.02)
            children = [
                subprocess.Popen(
                    [sys.executable, __file__, "client", str(root), str(i)]
                )
                for i in range(8)
            ]
            results = [child.wait(timeout=30) for child in children]
            assert results == [0] * 8
            control.stop()
            control.wait_until_stopped(timeout=6)
        finally:
            if server.poll() is None:
                server.terminate()
            server.wait(timeout=6)
        with sqlite3.connect(paths.database) as connection:
            assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            assert (
                connection.execute("SELECT COUNT(*) FROM executions").fetchone()[0]
                == 40
            )
            assert (
                connection.execute(
                    "SELECT COUNT(*) FROM executions WHERE state='finished'"
                ).fetchone()[0]
                == 40
            )
            assert (
                connection.execute("SELECT COUNT(*) FROM sessions").fetchone()[0] == 5
            )
        connection.close()
    print(
        json.dumps(
            {
                "clients": 8,
                "sessions": 5,
                "executions": 40,
                "restart_replays": 0,
                "integrity": "ok",
            }
        )
    )


if __name__ == "__main__":
    if len(sys.argv) == 1:
        with tempfile.TemporaryDirectory(prefix="bc-stress-") as directory:
            main(Path(directory))
    elif sys.argv[1] == "serve":
        asyncio.run(serve(Path(sys.argv[2])))
    else:
        client(Path(sys.argv[2]), int(sys.argv[3]))
