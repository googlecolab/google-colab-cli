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


import keyring
import pytest
from typer.testing import CliRunner

from colab_cli.secrets import SecretStore, KEYRING_SECRETS_SERVICE
from colab_cli.commands.execution import _build_secrets_prelude


runner = CliRunner()


class TestSecretStore:
    def test_set_and_get(self, monkeypatch):
        store = {}
        monkeypatch.setattr(
            keyring, "get_password",
            lambda svc, user: store.get((svc, user)),
        )
        monkeypatch.setattr(
            keyring, "set_password",
            lambda svc, user, pw: store.__setitem__((svc, user), pw),
        )

        ss = SecretStore()
        ss.set("MY_KEY", "my_value")
        assert ss.get("MY_KEY") == "my_value"

    def test_get_missing_returns_none(self, monkeypatch):
        monkeypatch.setattr(keyring, "get_password", lambda svc, user: None)

        ss = SecretStore()
        assert ss.get("MISSING") is None

    def test_list_empty(self, monkeypatch):
        monkeypatch.setattr(keyring, "get_password", lambda svc, user: None)

        ss = SecretStore()
        assert ss.list_keys() == []

    def test_list_keys(self, monkeypatch):
        store = {}
        monkeypatch.setattr(
            keyring, "get_password",
            lambda svc, user: store.get((svc, user)),
        )
        monkeypatch.setattr(
            keyring, "set_password",
            lambda svc, user, pw: store.__setitem__((svc, user), pw),
        )

        ss = SecretStore()
        ss.set("ALPHA", "a")
        ss.set("BETA", "b")
        keys = ss.list_keys()
        assert sorted(keys) == ["ALPHA", "BETA"]

    def test_delete(self, monkeypatch):
        store = {}
        monkeypatch.setattr(
            keyring, "get_password",
            lambda svc, user: store.get((svc, user)),
        )
        monkeypatch.setattr(
            keyring, "set_password",
            lambda svc, user, pw: store.__setitem__((svc, user), pw),
        )
        monkeypatch.setattr(
            keyring, "delete_password",
            lambda svc, user: store.pop((svc, user), None),
        )

        ss = SecretStore()
        ss.set("KEY", "val")
        assert ss.get("KEY") == "val"
        ss.delete("KEY")
        assert ss.get("KEY") is None

    def test_delete_missing_returns_false(self, monkeypatch):
        monkeypatch.setattr(keyring, "get_password", lambda svc, user: None)

        ss = SecretStore()
        assert ss.delete("NOPE") is False

    def test_keyring_service_name_is_distinct(self):
        assert KEYRING_SECRETS_SERVICE != "google-colab-cli"

    def test_reserved_key_rejected(self, monkeypatch):
        monkeypatch.setattr(keyring, "set_password", lambda *a: None)
        ss = SecretStore()
        with pytest.raises(ValueError, match="reserved"):
            ss.set("__secret_keys__", "bad")

    def test_get_all(self, monkeypatch):
        store = {}
        monkeypatch.setattr(
            keyring, "get_password", lambda svc, user: store.get((svc, user))
        )
        monkeypatch.setattr(
            keyring, "set_password",
            lambda svc, user, pw: store.__setitem__((svc, user), pw),
        )
        ss = SecretStore()
        ss.set("A", "1")
        ss.set("B", "2")
        assert ss.get_all() == {"A": "1", "B": "2"}


class TestSecretsPrelude:
    def test_empty_secrets_returns_empty(self):
        assert _build_secrets_prelude({}) == ""

    def test_prelude_patches_userdata(self):
        prelude = _build_secrets_prelude({"API_KEY": "abc123"})
        assert "google.colab" in prelude
        assert "userdata" in prelude
        assert "API_KEY" in prelude
        assert "abc123" in prelude

    def test_prelude_is_valid_python(self):
        prelude = _build_secrets_prelude({"K1": "v1", "K2": "v2"})
        compile(prelude, "<test>", "exec")

    def test_prelude_handles_special_chars(self):
        prelude = _build_secrets_prelude({"KEY": "val'with\"quotes"})
        compile(prelude, "<test>", "exec")
        assert "val'with\"quotes" not in prelude  # should be repr'd safely


class TestSecretCLI:
    @pytest.fixture(autouse=True)
    def _patch_keyring(self, monkeypatch):
        self._store = {}
        monkeypatch.setattr(
            keyring, "get_password",
            lambda svc, user: self._store.get((svc, user)),
        )
        monkeypatch.setattr(
            keyring, "set_password",
            lambda svc, user, pw: self._store.__setitem__((svc, user), pw),
        )
        monkeypatch.setattr(
            keyring, "delete_password",
            lambda svc, user: self._store.pop((svc, user), None),
        )
        from colab_cli.commands import secrets as secrets_mod
        monkeypatch.setattr(secrets_mod, "_store", SecretStore())

    def test_set_and_list(self):
        from colab_cli.cli import app

        result = runner.invoke(app, ["secret", "set", "MY_KEY", "--value", "abc"])
        assert result.exit_code == 0
        assert "saved" in result.output.lower()

        result = runner.invoke(app, ["secret", "list"])
        assert result.exit_code == 0
        assert "MY_KEY" in result.output

    def test_get_existing(self):
        from colab_cli.cli import app

        runner.invoke(app, ["secret", "set", "KEY1", "--value", "val1"])
        result = runner.invoke(app, ["secret", "get", "KEY1"])
        assert result.exit_code == 0
        assert "val1" in result.output

    def test_get_missing(self):
        from colab_cli.cli import app
        result = runner.invoke(app, ["secret", "get", "MISSING"])
        assert result.exit_code == 1

    def test_delete_existing(self):
        from colab_cli.cli import app

        runner.invoke(app, ["secret", "set", "K", "--value", "v"])
        result = runner.invoke(app, ["secret", "delete", "K"])
        assert result.exit_code == 0
        assert "deleted" in result.output.lower()

    def test_delete_missing(self):
        from colab_cli.cli import app
        result = runner.invoke(app, ["secret", "delete", "NOPE"])
        assert result.exit_code == 1
