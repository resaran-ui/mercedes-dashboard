"""Offline test of the CIAM login + refresh flow against a fake server."""
import asyncio, base64, hashlib, json
from urllib.parse import parse_qs
from aiohttp import web
from mbclient import MemoryTokenStore
from mbclient import oauth as oauth_mod
from mbclient.oauth import Oauth

seen = {}

async def authorize(r):
    seen["challenge"] = r.query["code_challenge"]
    assert r.cookies.get("CIAM.DEVICE")
    raise web.HTTPFound("/ciam/auth/login?resume=/as/abc/resume.ping")
async def login_page(r): return web.Response(text="<html/>")
async def ua(r): return web.json_response({})
async def user(r): assert (await r.json())["username"] == "a@b.c"; return web.json_response({})
async def pw(r):
    d = await r.json()
    if d["password"] != "secret": return web.json_response({"error": "bad"}, status=401)
    return web.json_response({"result": "RESUME2OIDCP", "token": "pre-token"})
async def resume(r):
    assert (await r.post())["token"] == "pre-token"
    return web.Response(status=302, headers={"Location": "rismycar://login-callback?code=AUTHCODE"})
async def token(r):
    d = parse_qs(await r.text())
    if d["grant_type"][0] == "authorization_code":
        v = d["code_verifier"][0]
        ch = base64.urlsafe_b64encode(hashlib.sha256(v.encode()).digest()).decode().rstrip("=")
        assert ch == seen["challenge"] and d["code"][0] == "AUTHCODE"
        return web.json_response({"access_token": "A1", "refresh_token": "R1", "expires_in": 3600})
    assert d["refresh_token"][0] == "R1"
    return web.json_response({"access_token": "A2", "expires_in": 3600})
async def config(r): return web.json_response({})

async def main():
    app = web.Application()
    app.router.add_get("/as/authorization.oauth2", authorize)
    app.router.add_get("/ciam/auth/login", login_page)
    app.router.add_post("/ciam/auth/ua", ua)
    app.router.add_post("/ciam/auth/login/user", user)
    app.router.add_post("/ciam/auth/login/pass", pw)
    app.router.add_post("/as/abc/resume.ping", resume)
    app.router.add_post("/as/token.oauth2", token)
    app.router.add_get("/v1/config", config)
    runner = web.AppRunner(app); await runner.setup(); await web.TCPSite(runner, "127.0.0.1", 8766).start()
    base = "http://127.0.0.1:8766"
    oauth_mod.helper.Login_Base_Url = staticmethod(lambda r: base)
    oauth_mod.helper.Rest_url = staticmethod(lambda r: base)

    store = MemoryTokenStore()
    o = Oauth("Europe", store)
    async def nover(*a, **k): return False
    o._app_version.async_refresh = nover
    try:
        await o.async_login("a@b.c", "wrong"); raise AssertionError
    except oauth_mod.MBAuthError as e: print("wrong password ->", str(e)[:60])
    await o.async_login("a@b.c", "secret")
    print("login -> access", o.token["access_token"], "| stored keys:", sorted(store.load()))
    assert "secret" not in json.dumps(store.load())
    o.token["expires_at"] = 0
    print("refresh ->", await o.async_get_access_token(), "refresh_token kept:", o.token["refresh_token"])
    await o.close(); await runner.cleanup(); print("OAUTH OK")
asyncio.run(main())
