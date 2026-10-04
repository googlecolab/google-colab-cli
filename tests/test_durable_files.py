from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from colab_cli.commands import files


@pytest.mark.parametrize("json_output", [False, True])
def test_durable_file_resolution_never_reads_legacy_store(monkeypatch, json_output):
    client = MagicMock()
    client.__enter__.return_value = client
    client._session_connection.return_value = SimpleNamespace(
        name="durable", token="PRIVATE-CANARY"
    )
    state = SimpleNamespace(durable_wrappers=True)
    monkeypatch.setattr(
        "better_colab.durable_commands._client_from_cli_state", lambda: client
    )
    name, connection = files._file_session(state, None, json_output)
    assert name == "durable"
    assert connection is client._session_connection.return_value
    client._session_connection.assert_called_once_with(None)


@pytest.mark.parametrize("json_output", [False, True])
def test_malformed_private_connection_never_exposes_token(
    monkeypatch, capsys, json_output
):
    import typer

    from better_colab.client import BetterColabClient

    client = BetterColabClient()
    monkeypatch.setattr(
        client, "_rpc", lambda *args, **kwargs: {"runtime_token": "PRIVATE-CANARY"}
    )
    monkeypatch.setattr(
        "better_colab.durable_commands._client_from_cli_state", lambda: client
    )
    with pytest.raises(typer.Exit):
        files._file_session(
            SimpleNamespace(durable_wrappers=True), "durable", json_output
        )
    rendered = capsys.readouterr()
    assert "PRIVATE-CANARY" not in rendered.out + rendered.err


def test_edit_transport_failure_does_not_open_editor_or_leak_token(monkeypatch, capsys):
    import typer

    connection = SimpleNamespace(
        name="durable", url="https://vm", token="PRIVATE-CANARY"
    )
    monkeypatch.setattr(files, "_file_session", lambda *args: ("durable", connection))
    contents = MagicMock()
    contents.download.side_effect = RuntimeError("URL?token=PRIVATE-CANARY")
    monkeypatch.setattr(files, "ContentsClient", lambda _: contents)
    editor = MagicMock()
    monkeypatch.setattr(files.click, "edit", editor)
    with pytest.raises(typer.Exit):
        files.edit(session="durable", remote_path="content/file.txt")
    editor.assert_not_called()
    contents.upload.assert_not_called()
    rendered = capsys.readouterr()
    assert "PRIVATE-CANARY" not in rendered.out + rendered.err
