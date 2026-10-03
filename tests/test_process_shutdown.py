import os
import socket
import subprocess
import sys
import uuid

import pytest

from better_colab.controller_client import ControllerClient
from better_colab.controller_protocol import encode_frame
from better_colab.errors import BetterColabError
from better_colab.process_identity import open_pidfd
from better_colab.protocol import INTERNAL_PROTOCOL_VERSION
from better_colab.storage import StatePaths


@pytest.mark.skipif(sys.platform != "linux", reason="Linux process identity")
def test_socket_absence_does_not_prove_process_exit(tmp_path):
    process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    client = ControllerClient(paths=StatePaths(tmp_path / "state", tmp_path / "run"))
    client._last_pid = process.pid
    client._pidfd = open_pidfd(process.pid)
    try:
        with pytest.raises(BetterColabError) as failure:
            client.wait_until_stopped(timeout=0.02)
        assert failure.value.error.code == "CONTROLLER_STOP_TIMEOUT"
        process.terminate()
        client.wait_until_stopped(timeout=2)
        assert client._exit_verified
    finally:
        if process.poll() is None:
            process.terminate()
        process.wait(timeout=2)
        if client._pidfd is not None:
            os.close(client._pidfd)


@pytest.mark.skipif(sys.platform != "linux", reason="Linux process identity")
def test_broken_shutdown_reply_still_exits_original_controller(tmp_path):
    paths = StatePaths(tmp_path / "state", tmp_path / "run")
    client = ControllerClient(paths=paths)
    status = client.ensure_running()
    client._pidfd = open_pidfd(status["pid"])
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
            connection.connect(str(paths.socket))
            connection.sendall(encode_frame({"protocol_version": INTERNAL_PROTOCOL_VERSION,
                "request_id": str(uuid.uuid4()), "method": "controller.stop",
                "params": {"force": True, "instance_id": status["instance_id"]}}))
            connection.shutdown(socket.SHUT_RDWR)
        client.wait_until_stopped(timeout=6)
        assert client._exit_verified
    finally:
        if not client._exit_verified:
            client.stop(force=True)
            client.wait_until_stopped(timeout=6)
