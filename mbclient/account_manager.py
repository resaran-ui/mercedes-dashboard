"""Multi-account manager for Mercedes BFF operations.

Each account is stored as  tokens/{account_id}.json
Active BFF account is in   tokens/active_bff_account  (plain text, no extension)

The email is saved inside the token file (key "email") when the user
runs:  python -m mbclient add-account --email foo@bar.com
"""
from __future__ import annotations

import os
import re
from pathlib import Path

from .token_store import FileTokenStore
from .oauth import Oauth

_TOKENS_DIR = Path(os.environ.get("MBCLIENT_STORE", "tokens/account.json")).parent
_ACTIVE_FILE = _TOKENS_DIR / "active_bff_account"
_SKIP = {"account", "users", "apps_catalog", "credentials"}

REGION_EU = "Europe"


def safe_id(email: str) -> str:
    """Convert email to a safe filename stem: foo@bar.com → foo_bar_com"""
    return re.sub(r"[^a-z0-9]", "_", email.lower())


def list_accounts() -> list[dict]:
    """Return all registered accounts that have a token file."""
    active = get_active_account_id()
    result = []
    for f in sorted(_TOKENS_DIR.glob("*.json")):
        if f.stem in _SKIP:
            continue
        try:
            data = FileTokenStore(f).load()
            tok = data.get("token") or {}
            if not (tok.get("access_token") or tok.get("refresh_token")):
                continue
            result.append({
                "id": f.stem,
                "email": data.get("email") or f.stem,
                "active": f.stem == active,
            })
        except Exception:
            continue
    return result


def get_active_account_id() -> str | None:
    if _ACTIVE_FILE.exists():
        return _ACTIVE_FILE.read_text().strip() or None
    return None


def set_active_account(account_id: str) -> None:
    _TOKENS_DIR.mkdir(parents=True, exist_ok=True)
    _ACTIVE_FILE.write_text(account_id)


async def get_access_token(account_id: str) -> str:
    """Return a valid (auto-refreshed) access token for the given account."""
    path = _TOKENS_DIR / f"{account_id}.json"
    if not path.exists():
        raise FileNotFoundError(f"Token bulunamadı: {account_id}")
    oauth = Oauth(region=REGION_EU, store=FileTokenStore(path))
    if not oauth.has_token:
        raise ValueError(
            f"Token yok: {account_id}. "
            f"Şu komutu çalıştır: python -m mbclient add-account --email EMAIL"
        )
    return await oauth.async_get_access_token()
