"""Encrypted storage for Mercedes account credentials (email, password, PIN).

Same Fernet pattern as FileTokenStore — encrypt when MBCLIENT_KEY is set.
Never log or print the values stored here.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any

LOGGER = logging.getLogger(__name__)


class CredentialStore:
    """JSON file, encrypted with Fernet when MBCLIENT_KEY is set.

    Stored fields: email, password, pin.
    """

    def __init__(self, path: str | Path = "tokens/credentials.json", key: str | None = None) -> None:
        self.path = Path(path)
        key = key or os.environ.get("MBCLIENT_KEY")
        self._fernet = None
        if key:
            from cryptography.fernet import Fernet
            self._fernet = Fernet(key.encode())
        else:
            LOGGER.debug(
                "MBCLIENT_KEY not set — credentials stored as plaintext in %s. "
                "Set the env var for encrypted storage.",
                self.path,
            )

    def load(self) -> dict[str, Any]:
        if not self.path.exists():
            return {}
        raw = self.path.read_bytes()
        if not raw.strip():
            return {}
        if self._fernet:
            raw = self._fernet.decrypt(raw)
        return json.loads(raw)

    def save(self, data: dict[str, Any]) -> None:
        raw = json.dumps(data).encode()
        if self._fernet:
            raw = self._fernet.encrypt(raw)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_bytes(raw)
        os.chmod(tmp, 0o600)
        tmp.replace(self.path)

    def get(self, key: str, default: Any = None) -> Any:
        return self.load().get(key, default)

    def set(self, **kwargs: Any) -> None:
        data = self.load()
        data.update(kwargs)
        self.save(data)
