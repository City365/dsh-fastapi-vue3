"""Connector-specific integration with the host registry, OAuth, scopes and MCP."""
import json
from urllib.parse import parse_qs, urlsplit

import pytest

from dsh.contracts import HarnessError
from dsh.plugins.connectors import CATALOG
from dsh.server.state import build_state
from test_browser_use import context
from test_mcp_oauth import ORIGIN, authorize, consent, lab  # noqa: F401

pytestmark = pytest.mark.asyncio
ROOT = "/api/plugins"


async def install(web, name, **config):
    result = await web.post(f"{ROOT}/connectors/{name}", json={"config": {"url": ORIGIN + "/mcp", **config}})
    assert result.status_code == 200, result.text
    assert result.json()["plugin"]["backendLoaded"]


@pytest.mark.parametrize("key", ["notion", "linear", "tencent-docs"])
async def test_connector_lifecycle(lab, key, tmp_path):
    host, app, web, events = lab
    allowed, excluded = context(host), context(host)
    options = dict(sessionIds=[allowed.session_id])
    await install(web, key, **options)
    sid = "plugin:" + key
    mgr = host.mcp
    cfg = mgr.get_server(sid)
    prefix = f"mcp__{key}__"
    assert cfg.oauth == {"credentialKey": "mcp-client/" + key}
    assert cfg.toolLoading == "on-demand" and not events
    assert prefix in str(mgr.prompt(allowed.session))
    assert not mgr.prompt(excluded.session)
    await authorize(web, sid)
    assert not mgr.allowed(prefix + "who", allowed.session)
    loader = host.registry.resolve(prefix + "load_tools")
    with pytest.raises(HarnessError):
        await loader.execute({"tools": ["who"]}, excluded)
    await loader.execute({"tools": ["who"]}, allowed)
    tool = host.registry.resolve(prefix + "who")
    assert (await tool.execute({}, allowed))["content"][0]["text"] == "Amber [redacted]"
    with pytest.raises(HarnessError):
        await tool.execute({}, excluded)
    await web.post(ROOT + "/reload")
    assert mgr.get_server(sid) is cfg and host.registry.resolve(tool.name) is tool
    assert mgr.allowed(tool.name, allowed.session)
    mgr.upsert_server(dict(id="other", transport="http", url=ORIGIN + "/mcp", enabled=False))
    assert [r["id"] for r in json.loads((tmp_path / "mcp_servers.json").read_text())] == ["other"]
    assert (await web.delete("/api/mcp/servers/" + sid)).status_code == 400
    assert (await web.post("/api/mcp/servers", json=dict(id=sid, enabled=False))).status_code == 400
    ref = mgr.links[sid]
    pending = await consent(web, sid)
    assert (await web.delete(ROOT + "/" + key)).status_code == 200
    assert ref.stopped and ref.task.done()
    assert not mgr.prompt(allowed.session) and not host.registry.resolve(tool.name)
    assert not mgr.loaded and not host.registry.resolve("read_mcp_resource")
    assert (await web.get(pending)).status_code == 400
    assert cfg.account.records.read()["grant"]
    with pytest.raises(HarnessError):
        await tool.execute({}, allowed)
    assert not host.plugins.get(key)
    await install(web, key, **options)
    assert mgr.get_server(sid).status == "connected"
    assert events.count("register") == 1
    assert not mgr.allowed(tool.name, allowed.session)
    await web.post(f"/api/mcp/servers/{sid}/oauth/logout", json={})
    await web.delete(ROOT + "/" + key)
    await install(web, key, **options)
    assert mgr.get_server(sid).status == "waiting-authorization"

async def test_multiple_plugins_and_host_restart(lab, tmp_path):
    host, _, web, events = lab
    a, b = context(host), context(host)
    await install(web, "linear", toolLoading="eager", sessionIds=[a.session_id])
    await install(web, "notion", toolLoading="eager", sessionIds=[b.session_id])
    await authorize(web, "plugin:linear", "Blue")
    await authorize(web, "plugin:notion", "Amber")
    linear = host.registry.resolve("mcp__linear__who")
    assert "Blue" in str(await linear.execute({}, a))
    with pytest.raises(HarnessError):
        await linear.execute({}, b)
    assert "Amber" not in str(host.mcp.prompt(a.session))
    assert "Blue" not in str(host.mcp.prompt(b.session))
    assert (await web.put(ROOT + "/linear/enabled", json={"enabled": False})).is_success
    assert not host.registry.resolve(linear.name)
    assert "Amber" in str(await host.registry.resolve("mcp__notion__who").execute({}, b))
    await host.close_async()
    restored = build_state(tmp_path)
    try:
        await restored.mcp.start()
        assert not restored.registry.resolve(linear.name)
        assert restored.registry.resolve("mcp__notion__who")
        restored.plugins.set_enabled("linear", True)
        await restored.mcp.connect("plugin:linear")
        assert restored.registry.resolve(linear.name)
        assert events.count("register") == 2
    finally:
        await restored.close_async()


async def test_conflict_and_bad_config_are_isolated(lab):
    host, _, web, _ = lab
    original = host.mcp.upsert_server(dict(id="custom", name="notion", transport="http",
                                           url=ORIGIN + "/mcp", enabled=False))
    result = await web.post(ROOT + "/connectors/notion", json={"config": {}})
    assert result.status_code == 400
    assert not host.plugins.get("notion") and host.mcp.get_server("custom") is original
    await install(web, "linear")
    for config in (dict(url="http://example.org"), dict(oauth={}), dict(toolLoading="unknown")):
        assert (await web.put(ROOT + "/linear/config", json={"config": config})).status_code == 400
    assert host.mcp.get_server("plugin:linear").url == ORIGIN + "/mcp"


async def test_grant_not_reused_by_other_scopes_or_manual_mcp(lab):
    host, _, web, _ = lab
    await install(web, "notion", sessionIds=["isolated"])
    await authorize(web, "plugin:notion")
    await web.delete(ROOT + "/notion")
    cfg = host.mcp.upsert_server(dict(id="manual", transport="http", url=ORIGIN + "/mcp",
                                      oauth=dict(credentialKey="mcp-client/notion")))
    await host.mcp.connect("manual")
    assert cfg.lastError == "missing"
    host.mcp.delete_server("manual")
    await install(web, "notion")
    assert host.mcp.get_server("plugin:notion").lastError == "binding"

async def test_tencent_metadata_scopes_and_query(lab):
    host, provider, web, _ = lab
    provider.state.tencent = True
    await install(web, "tencent-docs")
    response = await web.post("/api/mcp/servers/plugin:tencent-docs/oauth/begin", json={})
    query = parse_qs(urlsplit(response.json()["url"]).query)
    assert query["scope"] == ["docs:read docs:write docs:manage"]
    assert query["authType"] == ["2"]
    await authorize(web, "plugin:tencent-docs")
    assert host.mcp.get_server("plugin:tencent-docs").status == "connected"


async def test_official_packages_are_executable_and_passive(lab):
    host, _, web, events = lab
    catalog = (await web.get(ROOT + "/connectors")).json()["connectors"]
    assert {c["id"]: c["url"] for c in catalog} == {
        "notion": "https://mcp.notion.com/mcp",
        "linear": "https://mcp.linear.app/mcp",
        "tencent-docs": "https://docs.qq.com/openapi/mcp",
    }
    for key, adapter in CATALOG.items():
        result = await web.post(ROOT + "/install", json={"path": adapter.package})
        assert result.status_code == 200
        assert result.json()["plugin"]["backendLoaded"]
        cfg = host.mcp.get_server("plugin:" + key)
        assert cfg.status == "waiting-authorization" and cfg.url == adapter.url
        assert not cfg.tools and not events
