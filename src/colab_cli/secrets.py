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

import json
import logging

import keyring
from keyring.errors import PasswordDeleteError

logger = logging.getLogger(__name__)

KEYRING_SECRETS_SERVICE = "google-colab-cli-secrets"
KEYRING_INDEX_KEY = "__secret_keys__"


class SecretStore:
    def __init__(self, service: str = KEYRING_SECRETS_SERVICE):
        self._service = service

    def get(self, key: str):
        return keyring.get_password(self._service, key)

    def set(self, key: str, value: str):
        if key == KEYRING_INDEX_KEY:
            raise ValueError(f"{key!r} is reserved and cannot be used as a secret name.")
        keyring.set_password(self._service, key, value)
        self._add_to_index(key)

    def delete(self, key: str) -> bool:
        if self.get(key) is None:
            return False
        try:
            keyring.delete_password(self._service, key)
        except PasswordDeleteError:
            return False
        self._remove_from_index(key)
        return True

    def list_keys(self) -> list[str]:
        raw = keyring.get_password(self._service, KEYRING_INDEX_KEY)
        if not raw:
            return []
        try:
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, list) else []
        except (json.JSONDecodeError, TypeError):
            return []

    def get_all(self) -> dict[str, str]:
        result = {}
        for key in self.list_keys():
            val = self.get(key)
            if val is not None:
                result[key] = val
        return result

    def _add_to_index(self, key: str):
        keys = self.list_keys()
        if key not in keys:
            keys.append(key)
        keyring.set_password(self._service, KEYRING_INDEX_KEY, json.dumps(keys))

    def _remove_from_index(self, key: str):
        keys = self.list_keys()
        if key in keys:
            keys.remove(key)
        keyring.set_password(self._service, KEYRING_INDEX_KEY, json.dumps(keys))
