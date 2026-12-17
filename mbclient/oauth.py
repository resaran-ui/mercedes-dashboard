"""Mercedes me OAuth2 (CIAM) login - ported from mbapi2020 oauth.py without Home Assistant.

Flow (same as the Mercedes iOS app's web login):
  1. GET  /as/authorization.oauth2 (PKCE)      -> "resume" URL
  2. POST /ciam/auth/ua                         (browser info)
  3. POST /ciam/auth/login/user                 (e-mail)
  4. POST /ciam/auth/login/pass                 (password)  -> pre-login token
  5. POST <resume>                              -> 302 rismycar://login-callback?code=...
  6. POST /as/token.oauth2                      -> access_token / refresh_token
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import secrets
import time
from typing import Any
import urllib.parse
import uuid

import aiohttp

from .app_version import AppVersionManager
from .const import DEFAULT_LOCALE, LOGIN_BROWSER_USER_AGENT, RIS_OS_NAME, RIS_OS_VERSION, RIS_SDK_VERSION, \
    SYSTEM_PROXY, VERIFY_SSL, WEBSOCKET_USER_AGENT
from .errors import MBAuth2FAError, MBAuthError, MBAuthTemporaryError, MBLegalTermsError
from .token_store import TokenStore
from .urls import UrlHelper as helper

LOGGER = logging.getLogger(__name__)

AUTH_REJECTED_CODES = (400, 401, 403)
GATEWAY_ERROR_CODES = (502, 503, 504)
LOGIN_MAX_ATTEMPTS = 3
LOGIN_RETRY_BACKOFF_SECONDS = 5
CONFIG_PREFLIGHT_TIMEOUT = aiohttp.ClientTimeout(total=20)
REDIRECT_URI = "rismycar://login-callback"
SCOPE = "email profile ciam-uid phone openid offline_access"


def _new_session(device_guid: str) -> aiohttp.ClientSession:
    jar = aiohttp.CookieJar()
    jar.update_cookies({"CIAM.DEVICE": device_guid})
    return aiohttp.ClientSession(cookie_jar=jar, connector=aiohttp.TCPConnector(ssl=VERIFY_SSL))


class Oauth:
    """Login + token refresh for one Mercedes me account."""

    def __init__(self, region: str, store: TokenStore, app_version: AppVersionManager | None = None) -> None:
        self._region = region
        self._store = store
        self._app_version = app_version or AppVersionManager(region)
        self._client_id = helper.Login_App_Id(region)
        self._lock = asyncio.Lock()
        self._sessionid = str(uuid.uuid4())
        self._session: aiohttp.ClientSession | None = None

        state = store.load()
        self.token: dict[str, Any] | None = state.get("token")
        # A stable per-account device id, like the real app keeps per install.
        self.device_guid: str = state.get("device_guid") or str(uuid.uuid4())
        self._code_verifier: str | None = None
        self._code_challenge: str | None = None

    # ------------------------------------------------------------------ session
    @property
    def session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = _new_session(self.device_guid)
        return self._session

    async def close(self) -> None:
        if self._session and not self._session.closed:
            await self._session.close()

    # ------------------------------------------------------------------ public API
    @property
    def has_token(self) -> bool:
        return bool(self.token and self.token.get("refresh_token"))

    async def async_login(self, email: str, password: str) -> dict[str, Any]:
        """Full e-mail/password login. The password is used once and not stored."""
        LOGGER.info("Starting OAuth2 login")
        await self.close()  # fresh cookie jar
        self._code_verifier, self._code_challenge = self._pkce()
        try:
            resume_url = await self._get_authorization_resume()
            await self._send_user_agent_info()
            await self._submit_username(email)

            rid = secrets.token_urlsafe(24)
            pre = await self._submit_password(email, password, rid)

            if pre and pre.get("passkeyDemoEnabled"):
                LOGGER.debug("Declining passkey setup prompt")
                pre = await self._disable_passkey_demo(email, password, rid)

            result = (pre or {}).get("result", "")
            if result != "RESUME2OIDCP":
                if result == "GOTO_LOGIN_OTP":
                    raise MBAuth2FAError("Two-factor authentication (2FA) is not supported.")
                if result == "GOTO_LOGIN_LEGAL_TEXTS":
                    pre = await self._submit_legal_consent(pre.get("homeCountry", ""), pre.get("consentCountry", ""))
                    if pre.get("result", "") != "RESUME2OIDCP":
                        raise MBLegalTermsError(f"Problem accepting legal terms: {pre}")
                else:
                    raise MBAuthError(f"Unexpected login result: {pre}")

            code = await self._resume_authorization(resume_url, pre["token"])
            token = await self._exchange_code_for_tokens(code)
        except (MBAuth2FAError, MBLegalTermsError):
            raise
        except MBAuthError:
            raise
        except Exception as err:  # noqa: BLE001
            raise MBAuthError(f"Login failed: {err}") from err
        finally:
            self._code_verifier = self._code_challenge = None

        self._set_token(token)
        LOGGER.info("OAuth2 login successful")
        return token

    async def async_get_access_token(self) -> str:
        """Return a valid access token, refreshing it when it is about to expire."""
        if not self.token:
            raise MBAuthError("No token - login required")
        if self._expired(self.token):
            async with self._lock:
                if self._expired(self.token):
                    await self.async_refresh()
        return self.token["access_token"]

    async def async_refresh(self) -> dict[str, Any]:
        if not self.token or "refresh_token" not in self.token:
            raise MBAuthError("Refresh token missing - login required")
        refresh_token = self.token["refresh_token"]
        LOGGER.info("Refreshing access token")

        # app_version.async_refresh zaten /v1/config çeker; tekrar çekmiyoruz
        await self._app_version.async_refresh(self.session, force=True)

        headers = self._get_header()
        headers["Content-Type"] = "application/x-www-form-urlencoded"
        headers["X-Device-Id"] = self.device_guid
        headers["X-Request-Id"] = str(uuid.uuid4())
        data = f"grant_type=refresh_token&refresh_token={refresh_token}"

        try:
            token = await self._request("post", f"{helper.Login_Base_Url(self._region)}/as/token.oauth2",
                                        data=data, headers=headers)
        except MBAuthError:
            # Refresh token rejected -> drop it so the caller asks for a new login
            self.token = None
            self._persist()
            raise
        token.setdefault("refresh_token", refresh_token)
        self._set_token(token)
        return token

    # ------------------------------------------------------------------ helpers
    @staticmethod
    def _pkce() -> tuple[str, str]:
        verifier = base64.urlsafe_b64encode(secrets.token_bytes(32)).decode().rstrip("=")
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        return verifier, challenge

    @staticmethod
    def _expired(token: dict[str, Any] | None) -> bool:
        return token is None or token.get("expires_at", 0) - int(time.time()) < 60

    def _set_token(self, token: dict[str, Any]) -> None:
        token["expires_at"] = int(time.time()) + int(token["expires_in"])
        self.token = token
        self._persist()

    def _persist(self) -> None:
        self._store.save({"token": self.token, "device_guid": self.device_guid})

    def _browser_headers(self, accept: str = "application/json, text/plain, */*", referer: bool = True) -> dict:
        base = helper.Login_Base_Url(self._region)
        h = {
            "accept": accept,
            "content-type": "application/json",
            "origin": base,
            "accept-language": "de-DE,de;q=0.9",
            "user-agent": LOGIN_BROWSER_USER_AGENT,
        }
        if referer:
            h["referer"] = f"{base}/ciam/auth/login"
        return h

    def _get_header(self) -> dict[str, str]:
        header = {
            "Ris-Os-Name": RIS_OS_NAME,
            "Ris-Os-Version": RIS_OS_VERSION,
            "Ris-Sdk-Version": RIS_SDK_VERSION,
            "X-Locale": DEFAULT_LOCALE,
            "X-Trackingid": str(uuid.uuid4()),
            "X-Sessionid": self._sessionid,
            "User-Agent": WEBSOCKET_USER_AGENT,
            "Content-Type": "application/json",
            "Accept-Language": "en-GB",
        }
        return self._app_version.apply_oauth_headers(header)

    async def _login_request(self, method: str, url: str, step: str, **kw) -> tuple[int, str, str]:
        kw.setdefault("proxy", SYSTEM_PROXY)
        for attempt in range(1, LOGIN_MAX_ATTEMPTS + 1):
            async with self.session.request(method, url, **kw) as r:
                if r.status in GATEWAY_ERROR_CODES and attempt < LOGIN_MAX_ATTEMPTS:
                    LOGGER.warning("%s failed with %s - retry %s", step, r.status, attempt)
                else:
                    return r.status, str(r.url), await r.text()
            await asyncio.sleep(LOGIN_RETRY_BACKOFF_SECONDS * attempt)
        raise MBAuthError(f"{step} failed after {LOGIN_MAX_ATTEMPTS} attempts")

    async def _get_authorization_resume(self) -> str:
        params = {
            "client_id": self._client_id,
            "code_challenge": self._code_challenge,
            "code_challenge_method": "S256",
            "redirect_uri": REDIRECT_URI,
            "response_type": "code",
            "scope": SCOPE,
        }
        headers = {
            "user-agent": LOGIN_BROWSER_USER_AGENT,
            "accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "accept-language": "de-DE,de;q=0.9",
        }
        status, final_url, _ = await self._login_request(
            "get", f"{helper.Login_Base_Url(self._region)}/as/authorization.oauth2", "Authorization request",
            params=params, headers=headers, allow_redirects=True,
        )
        if status >= 400:
            raise MBAuthError(f"Authorization request failed: {status}")
        resume = urllib.parse.parse_qs(urllib.parse.urlparse(final_url).query).get("resume", [None])[0]
        if not resume:
            raise MBAuthError("Resume parameter not found in authorization response")
        return resume

    async def _send_user_agent_info(self) -> None:
        data = {"browserName": "Mobile Safari", "browserVersion": "15.6.6", "osName": "iOS"}
        async with self.session.post(f"{helper.Login_Base_Url(self._region)}/ciam/auth/ua", json=data,
                                     headers=self._browser_headers("*/*", referer=False), proxy=SYSTEM_PROXY) as r:
            if r.status >= 400:
                LOGGER.warning("User agent info submission failed: %s", r.status)

    async def _submit_username(self, email: str) -> None:
        status, _, body = await self._login_request(
            "post", f"{helper.Login_Base_Url(self._region)}/ciam/auth/login/user", "Username submission",
            json={"username": email}, headers=self._browser_headers(),
        )
        if status >= 400:
            raise MBAuthError(f"Username submission failed: {status} - {body}")

    async def _submit_password(self, email: str, password: str, rid: str) -> dict[str, Any]:
        data = {"username": email, "password": password, "rememberMe": False, "rid": rid}
        status, _, body = await self._login_request(
            "post", f"{helper.Login_Base_Url(self._region)}/ciam/auth/login/pass", "Password submission",
            json=data, headers=self._browser_headers(),
        )
        if status >= 400:
            raise MBAuthError(f"Password submission failed: {status} - {body}")
        return json.loads(body)

    async def _disable_passkey_demo(self, email: str, password: str, rid: str) -> dict[str, Any]:
        data = {"username": email, "password": password, "rememberMe": False, "rid": rid,
                "disablePasskeyDemo": True}
        status, _, body = await self._login_request(
            "post", f"{helper.Login_Base_Url(self._region)}/ciam/auth/disablePasskeyDemo", "Passkey prompt skip",
            json=data, headers=self._browser_headers(),
        )
        if status >= 400:
            raise MBAuthError(f"Passkey prompt skip failed: {status} - {body}")
        return json.loads(body)

    async def _submit_legal_consent(self, home_country: str, consent_country: str) -> dict[str, Any]:
        data = {"texts": {}, "homeCountry": home_country, "consentCountry": consent_country}
        async with self.session.post(f"{helper.Login_Base_Url(self._region)}/ciam/auth/toas/saveLoginConsent",
                                     json=data, headers=self._browser_headers(), proxy=SYSTEM_PROXY) as r:
            if r.status >= 400:
                raise MBAuthError(f"Legal consent failed: {r.status} - {await r.text()}")
            return await r.json()

    async def _resume_authorization(self, resume_url: str, token: str) -> str:
        headers = self._browser_headers()
        headers["accept"] = "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
        headers["content-type"] = "application/x-www-form-urlencoded"
        try:
            async with self.session.post(f"{helper.Login_Base_Url(self._region)}{resume_url}",
                                         data=aiohttp.FormData({"token": token}), headers=headers,
                                         proxy=SYSTEM_PROXY, allow_redirects=False) as r:
                location = r.headers.get("location", "")
                if r.status in (301, 302) and location.startswith("rismycar://"):
                    return self._code_from_url(location)
                raise MBAuthError(f"Unexpected response during authorization: {r.status}")
        except aiohttp.InvalidURL as err:  # aiohttp may choke on the custom scheme
            text = str(err)
            if "rismycar://" in text:
                start = text.find("'") + 1
                return self._code_from_url(text[start:text.find("'", start)])
            raise MBAuthError(f"Unexpected URL error: {err}") from err

    @staticmethod
    def _code_from_url(url: str) -> str:
        code = urllib.parse.parse_qs(urllib.parse.urlparse(url).query).get("code", [None])[0]
        if not code:
            raise MBAuthError("Authorization code not found in redirect URL")
        return code

    async def _exchange_code_for_tokens(self, code: str) -> dict[str, Any]:
        headers = self._get_header()
        headers["Content-Type"] = "application/x-www-form-urlencoded"
        data = urllib.parse.urlencode({
            "client_id": self._client_id,
            "code": code,
            "code_verifier": self._code_verifier,
            "grant_type": "authorization_code",
            "redirect_uri": REDIRECT_URI,
        })
        async with self.session.post(f"{helper.Login_Base_Url(self._region)}/as/token.oauth2", data=data,
                                     headers=headers, proxy=SYSTEM_PROXY) as r:
            if r.status >= 400:
                raise MBAuthError(f"Token exchange failed: {r.status} - {await r.text()}")
            return await r.json()

    async def _request(self, method: str, url: str, data: str = "", **kw) -> Any:
        kw.setdefault("proxy", SYSTEM_PROXY)
        async with self.session.request(method, url, data=data, **kw) as r:
            if r.status >= 400:
                text = await r.text()
                if r.status not in AUTH_REJECTED_CODES:
                    raise MBAuthTemporaryError(f"Temporary error requesting {url} - HTTP {r.status}")
                raise MBAuthError(f"Error requesting {url} - HTTP {r.status} - {text[:300]}")
            return await r.json(content_type=None)
