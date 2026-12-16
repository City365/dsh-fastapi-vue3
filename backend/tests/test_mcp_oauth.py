import asyncio
import os

import httpx
import pytest

from dsh.contracts import HarnessError
from dsh.server.app import create_app
from dsh.server.state import build_state
from oauth_fixture import provider
from test_browser_use import context
from test_mcp_live import until

ORIGIN = "http://127.0.0.1:19011"
HOST = "http://127.0.0.1:19012"
CALLBACK = HOST + "/mcp/oauth/callback"
ROUTE = "/api/mcp/servers/east/oauth/"
pytestmark = pytest.mark.asyncio


@pytest.fixture
async def lab(tmp_path, monkeypatch):
    log = []
    app = provider(ORIGIN, log.append)
    client = httpx.AsyncClient
    transport = httpx.ASGITransport(app=app)
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=transport, **kw))
    host = build_state(tmp_path)
    async with client(transport=httpx.ASGITransport(app=create_app(host)), base_url=HOST) as web:
        try:
            yield host, app, web, log
        finally:
            await host.close_async()


def add(host, sid="east", **kwargs):
    return host.mcp.upsert_server(dict(id=sid, transport="http", url=ORIGIN + "/mcp",
                                      oauth=dict(credentialKey="mcp-client/" + sid), **kwargs))


async def consent(web, sid="east", user="Amber"):
    page = await web.post(f"/api/mcp/servers/{sid}/oauth/begin", json={})
    assert page.status_code == 200, page.text
    async with httpx.AsyncClient() as provider_client:
        response = await provider_client.get(page.json()["url"] + "&user=" + user)
    return response.headers["location"]


async def authorize(web, sid="east", user="Amber"):
    url = await consent(web, sid, user)
    assert (await web.get(url)).status_code == 200


def expire(cfg):
    rec = cfg.account.records.read()
    rec["grant"]["expires"] = 1
    cfg.account.records.save(rec)


async def test_two_accounts_refresh_revoke_restart(lab, tmp_path):
    host, app, web, log = lab
    a, b = context(host), context(host)
    east = add(host, sessionIds=[a.session_id])
    west = add(host, "west", sessionIds=[b.session_id])
    await host.mcp.start()
    assert east.status == west.status == "waiting-authorization"
    assert not log and not host.mcp.prompt(a.session)
    await authorize(web)
    await authorize(web, "west", "Blue")
    assert east.status == west.status == "connected"
    assert "Blue" not in str(host.mcp.prompt(a.session))
    tool = host.registry.resolve("mcp__east__who")
    with pytest.raises(HarnessError):
        await tool.execute({}, b)
    expire(east)
    replies = await asyncio.gather(*(tool.execute({}, a) for _ in range(5)))
    assert all(v["content"][0]["text"] == "Amber [redacted]" for v in replies)
    assert log.count("refresh Amber") == 1 and "refresh Blue" not in log
    public = (await web.get("/api/mcp/servers")).text + (tmp_path / "mcp_servers.json").read_text()
    public += str(host.mcp.prompt(a.session))
    if os.name == "nt":
        public += str(east.account.records.path.read_bytes())
    for token in app.state.tokens:
        assert token not in public
    assert (await web.post(ROUTE + "revoke", json={})).json()["error"] is None
    assert log.count("revoke Amber") == 2
    with pytest.raises(HarnessError):
        await tool.execute({}, a)
    expire(west)
    await host.mcp.close_all()
    restored = build_state(tmp_path)
    try:
        await restored.mcp.start()
        assert restored.mcp.get_server("east").status == "waiting-authorization"
        assert restored.mcp.get_server("west").status == "connected"
        assert log.count("refresh Blue") == 1
    finally:
        await restored.close_async()

async def test_callback_binding_replay_cancel_and_logout(lab):
    host, _, web, log = lab
    cfg = add(host)
    await host.mcp.start()
    url = await consent(web)
    first = cfg.account.pending["attempt"]
    again = (await web.post(ROUTE + "begin", json={})).json()
    assert again["attempt"] == first and log == ["register"]
    for bad in (url + "&state=other", url + "&iss=other", url.replace(HOST, "http://localhost:19012")):
        assert (await web.get(bad)).status_code == 400
    result = await web.get(url)
    assert result.status_code == 200 and "code=" not in result.text
    assert (await web.get(url)).status_code == 400
    stale = host.registry.resolve("mcp__east__who")
    cancelled = await consent(web, user="Blue")
    await web.post(ROUTE + "cancel", json={"attempt": first})
    assert cfg.account.pending
    await web.post(ROUTE + "cancel", json={"attempt": cfg.account.pending["attempt"]})
    assert (await web.get(cancelled)).status_code == 400
    assert cfg.status == "connected" and "Amber" in host.mcp.links["east"].instructions
    await authorize(web, user="Blue")
    assert "Blue" in host.mcp.links["east"].instructions
    with pytest.raises(HarnessError, match="account changed"):
        await stale.execute({}, context(host))
    assert (await web.post(ROUTE + "logout", json={})).status_code == 200
    assert cfg.status == "waiting-authorization"
    await authorize(web)
    assert log.count("register") == 1 and not any(x.startswith("revoke") for x in log)


@pytest.mark.parametrize("reason", ["expired", "invalid", "scope", "rejected", "forbidden"])
async def test_invalid_grant_or_resource_refusal(lab, reason):
    host, app, web, log = lab
    cfg = add(host)
    app.state.no_refresh = reason == "expired"
    await authorize(web)
    if reason in ("expired", "invalid"):
        expire(cfg)
        app.state.invalid = True
    else:
        app.state.reject = 401 if reason == "rejected" else 403
        if reason == "scope":
            app.state.challenge = 'Bearer error="insufficient_scope"'
    with pytest.raises(HarnessError):
        await host.mcp.call_tool("east", "who", {})
    if reason == "forbidden":
        assert cfg.status == "connected"
        return
    await until(lambda: cfg.status == "waiting-authorization")
    assert cfg.lastError == ("rejected" if reason == "invalid" else reason)
    assert not cfg.tools and not cfg.attempt
    assert not (await host.mcp.test_connection("east"))["ok"]
    assert log.count("register") == 1


async def test_protected_settings_and_binding(lab):
    host, _, web, log = lab
    cfg = add(host)
    await authorize(web)
    for invalid in [dict(headers={"aUtHoRiZaTiOn": "bad"}), dict(transport="stdio"),
                    dict(url="http://example.org"), dict(id="another"), dict(url="http://user@localhost")]:
        with pytest.raises(HarnessError):
            host.mcp.upsert_server(dict(cfg.to_dict(private=True), **invalid))
    changed = host.mcp.upsert_server(dict(id="east", oauth=dict(cfg.oauth, scope="read other")))
    await host.mcp.connect("east")
    assert changed.status == "waiting-authorization" and changed.lastError == "binding"
    assert log.count("initialize Amber") == 1


async def test_remote_failure_reports_local_removal(lab):
    host, app, web, _ = lab
    cfg = add(host)
    await authorize(web)
    app.state.revoke_failed = True
    outcome = await web.post(ROUTE + "revoke", json={})
    assert outcome.json()["error"] == "remote_revocation_unconfirmed"
    assert "grant" not in cfg.account.records.read()
    assert not cfg.tools

async def test_template_rotation_replaces_only_changed_transport(lab, tmp_path):
    host, app, web, log = lab
    cfg = host.mcp.upsert_server(dict(id="ref", transport="http", url=ORIGIN + "/mcp", expandTemplates=True,
                                      headers={"Authorization": "Bearer ${credential:LAB_OAUTH_TEST}"}))
    await host.mcp.start()
    assert cfg.status == "waiting-credentials" and cfg.attempt == 0
    app.state.tokens.update({"secret-one": "Amber", "secret-two": "Blue"})
    host.credentials.set("LAB_OAUTH_TEST", "secret-one")
    await until(lambda: cfg.status == "connected")
    link = host.mcp.links["ref"]
    assert "Amber" in link.instructions and "secret-one" not in link.instructions
    host.credentials.set("LAB_OAUTH_TEST", "secret-one")
    await asyncio.sleep(.03)
    assert link is host.mcp.links["ref"]
    host.credentials.set("LAB_OAUTH_TEST", "secret-two")
    await until(lambda: log.count("initialize Blue") == 1)
    assert link.stopped
    assert "secret-two" not in (tmp_path / "mcp_servers.json").read_text()
    host.delete_credential("LAB_OAUTH_TEST")
    await until(lambda: cfg.status == "waiting-credentials")
    assert not host.registry.resolve("mcp__ref__who")

async def test_timeout_and_pre_registered_client(lab):
    host, _, web, log = lab
    cfg = host.mcp.upsert_server(dict(id="east", transport="streamable-http", url=ORIGIN + "/mcp",
                                      oauth=dict(credentialKey="mcp-client/east", clientId="public",
                                                 scope="read", authorizationTimeoutMs=150)))
    await host.mcp.start()
    expired = await consent(web)
    await until(lambda: cfg.account.pending is None)
    assert (await web.get(expired)).status_code == 400
    assert not cfg.account.records.path.exists() and not log


async def test_reauthorization_failure_keeps_grant(lab):
    host, _, web, log = lab
    cfg = add(host)
    await authorize(web)
    before = cfg.account.records.read()
    denied = await consent(web, user="Blue")
    assert (await web.get(denied + "&error=access_denied")).status_code == 400
    assert cfg.account.records.read() == before and cfg.status == "connected"
    assert log.count("authorize Blue") == 0
    assert (await web.post(ROUTE + "logout", json={}, headers={"Origin": ORIGIN})).status_code == 400
    assert cfg.account.records.read() == before
