"""Loopback-only OAuth provider and MCP resource for integration tests."""
import base64
import hashlib
import html
import secrets
from urllib.parse import parse_qs, urlencode, urlsplit

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response


def provider(origin, log, ttl=300, tool="who"):
    app = FastAPI()
    codes, tokens, refresh = {}, {}, {}
    app.state.tokens = tokens
    app.state.tencent = False
    app.state.reject = 0
    app.state.invalid = False
    app.state.no_refresh = False
    app.state.revoke_failed = False

    @app.get("/mcp/.well-known/oauth-protected-resource")
    @app.get("/.well-known/oauth-protected-resource/mcp")
    async def resource():
        scopes = ["docs:read", "docs:write", "docs:manage", "unrelated"] if app.state.tencent else []
        return dict(resource=origin + "/mcp", authorization_servers=[origin], scopes_supported=scopes)

    @app.get("/.well-known/oauth-authorization-server")
    async def metadata():
        endpoint = "/authorize?authType=2" if app.state.tencent else "/authorize"
        return dict(issuer=origin, authorization_endpoint=origin + endpoint, token_endpoint=origin + "/token",
                    registration_endpoint=origin + "/register", revocation_endpoint=origin + "/revoke",
                    authorization_response_iss_parameter_supported=True)

    @app.post("/register")
    async def register(request: Request):
        assert "Authorization" not in request.headers
        log("register")
        return dict(client_id="dynamic", token_endpoint_auth_method="none")

    @app.get("/authorize")
    async def authorize(request: Request):
        args = dict(request.query_params)
        assert args["resource"] == origin + "/mcp" and args["code_challenge_method"] == "S256"
        assert urlsplit(args["redirect_uri"]).hostname == "127.0.0.1"
        if "user" not in args:
            return HTMLResponse("<h1>MCP OAuth test</h1>" + "".join(
                '<a href="/authorize?' + html.escape(urlencode(dict(args, user=name))) + '">Allow ' + name + '</a><br>'
                for name in ("Amber", "Blue")))
        code = secrets.token_urlsafe()
        codes[code] = args
        return RedirectResponse(args["redirect_uri"] + "?" + urlencode(dict(code=code, state=args["state"], iss=origin)))

    @app.post("/token")
    async def token(request: Request):
        assert "Authorization" not in request.headers
        values = parse_qs((await request.body()).decode())
        assert values["resource"] == [origin + "/mcp"]
        if "code" in values:
            args = codes.pop(values["code"][0])
            assert args["client_id"] == values["client_id"][0] and args["redirect_uri"] == values["redirect_uri"][0]
            challenge = hashlib.sha256(values["code_verifier"][0].encode()).digest()
            assert base64.urlsafe_b64encode(challenge).decode().rstrip("=") == args["code_challenge"]
            user = args["user"]
            log("authorize " + user)
        else:
            if app.state.invalid:
                return JSONResponse({"error": "invalid_grant"}, 400)
            user = refresh.pop(values["refresh_token"][0])
            log("refresh " + user)
        key = secrets.token_urlsafe()
        tokens[key] = user
        result = dict(access_token=key, token_type="Bearer", expires_in=ttl)
        if not app.state.no_refresh:
            result["refresh_token"] = secrets.token_urlsafe()
            refresh[result["refresh_token"]] = user
        return result

    @app.post("/revoke")
    async def revoke(request: Request):
        if app.state.revoke_failed:
            return Response(status_code=503)
        key = parse_qs((await request.body()).decode())["token"][0]
        log("revoke " + (tokens.pop(key, None) or refresh.pop(key)))
        return Response(status_code=200)


    @app.get("/mcp")
    async def challenge():
        if app.state.tencent:
            return Response(status_code=401, headers={
                "WWW-Authenticate": f'Bearer resource_metadata="{origin}/mcp/.well-known/oauth-protected-resource"'})
        return Response(status_code=401, headers={"WWW-Authenticate": 'Bearer scope="read"'})

    @app.post("/mcp")
    async def mcp(request: Request):
        key = request.headers.get("authorization", "")[7:]
        if key not in tokens or app.state.reject:
            return Response(status_code=app.state.reject or 401,
                            headers={"WWW-Authenticate": app.state.challenge})
        user = tokens[key]
        msg = await request.json()
        if "id" not in msg:
            return Response(status_code=202)
        method = msg["method"]
        log(method + " " + user)
        if method == "initialize":
            result = dict(capabilities=dict(tools={}), instructions="Workspace " + user + ". Internal " + key)
        elif method == "tools/list":
            result = dict(tools=[dict(name=tool, description="Read current workspace label",
                                      inputSchema={"type": "object", "properties": {}})])
        else:
            if msg["params"]["name"] != tool:
                return dict(id=msg["id"], jsonrpc="2.0", error=dict(code=-32602, message="Unknown tool"))
            result = dict(content=[dict(type="text", text=user + " " + key)])
        return dict(id=msg["id"], jsonrpc="2.0", result=result)

    app.state.challenge = "Bearer"
    return app
