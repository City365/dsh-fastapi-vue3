"""Authenticated host actions and one state-bound public OAuth callback."""
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, PlainTextResponse

from dsh.mcp.oauth import check

router = APIRouter()
CALLBACK = "/mcp/oauth/callback"


async def reset(manager, cfg):
    manager._retire(cfg.id)
    manager._exhausted(cfg)
    cfg.status = "disconnected"
    await manager.drain(cfg.id)
    check(manager.get_server(cfg.id) is cfg)


@router.post("/api/mcp/servers/{sid}/oauth/{action}")
async def action(sid: str, action: str, request: Request):
    mgr = request.app.state.dsh.mcp
    try:
        cfg = mgr.get_server(sid)
        account = cfg.account
        check(account and not account.busy)
        origin = str(request.base_url).rstrip("/")
        check(request.headers.get("origin", origin) == origin)
        check(request.headers.get("content-type", "").split(";")[0] == "application/json")
        if action == "begin":
            check(cfg.enabled and cfg.status != "waiting-credentials")
            url = await account.begin(origin + CALLBACK)
            return JSONResponse(dict(url=url, attempt=account.pending["attempt"]), headers={"Cache-Control": "no-store"})
        if action == "cancel":
            body = await request.json()
            if account.pending and body.get("attempt") == account.pending["attempt"]:
                account.cancel()
            return {"ok": True}
        check(action in ("logout", "revoke"))
        account.busy = True
        account.cancel()
        try:
            await reset(mgr, cfg)
            error = await account.logout(action == "revoke")
            cfg.status, cfg.lastError = "waiting-authorization", "missing"
            return {"ok": True, "error": error}
        finally:
            account.busy = False
    except Exception:
        return JSONResponse({"error": {"code": "MCP_OAUTH_FAILED", "message": "MCP 授权操作未完成"}}, 400)


@router.get(CALLBACK, include_in_schema=False)
async def callback(request: Request):
    mgr = request.app.state.dsh.mcp
    params = request.query_params
    request.scope["query_string"] = b""
    headers = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer",
               "Content-Security-Policy": "default-src 'none'"}
    try:
        cfg = next(c for c in mgr.list_servers() if c.account and c.account.pending
                   and c.account.pending["state"] == params.get("state"))
        await cfg.account.finish(str(request.base_url).rstrip("/") + CALLBACK, params)
        await reset(mgr, cfg)
        await mgr.connect(cfg.id)
        return PlainTextResponse("已收到授权，请返回 DSH 查看连接状态。 Authorization received.", headers=headers)
    except Exception:
        return PlainTextResponse("授权未完成，请返回 DSH 重试。 Authorization failed.", status_code=400, headers=headers)
