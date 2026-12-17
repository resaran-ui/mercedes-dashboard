"""Token persistence.

The backend later swaps FileTokenStore for a DB-backed store (one row per
Mercedes account). Only tokens and the device GUID are stored - never the
Mercedes password or PIN.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Protocol


class TokenStore(Protocol):
    """Anything that can load/save the account's auth state."""

    def load(self) -> dict[str, Any]: ...
    def save(self, data: dict[str, Any]) -> None: ...


class MemoryTokenStore:
    """Keeps tokens only in RAM (tests)."""

    def __init__(self) -> None:
        self._data: dict[str, Any] = {}

    def load(self) -> dict[str, Any]:
        return dict(self._data)

    def save(self, data: dict[str, Any]) -> None:
        self._data = dict(data)


class FileTokenStore:
    """JSON file, encrypted with Fernet when MBCLIENT_KEY is set.

    Generate a key once:
        python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
    """

    def __init__(self, path: str | Path, key: str | None = None) -> None:
        self.path = Path(path)
        key = key or os.environ.get("MBCLIENT_KEY")
        self._fernet = None
        if key:
            from cryptography.fernet import Fernet  # optional dependency

            self._fernet = Fernet(key.encode())

    def load(self) -> dict[str, Any]:
        if not self.path.exists():
            return {}
        raw = self.path.read_bytes()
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
