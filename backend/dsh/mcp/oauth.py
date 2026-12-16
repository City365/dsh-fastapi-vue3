"""Host-owned MCP OAuth. Only explicit authorization can discover or register."""
import asyncio
import base64
import hashlib
import json
import os
import re
import secrets
import tempfile
import time
from pathlib import Path
from urllib.parse import urlencode, urlsplit

import httpx

from dsh.contracts import HarnessError


class Required(HarnessError):
    def __init__(self, reason):
        self.reason = reason
        super().__init__("MCP OAuth requires authorization: " + reason, "MCP_AUTH_REQUIRED")


def check(condition):
    if not condition:
        raise HarnessError("Invalid MCP OAuth configuration or response", "MCP_OAUTH_INVALID")


def safe(url):
    check(isinstance(url, str) and "\\" not in url and url.isprintable())
    try:
        u = urlsplit(url)
        check(u.hostname and not u.username and "@" not in u.netloc and not u.fragment and u.port != 0)
        check(u.scheme == "https" or (u.scheme == "http" and u.hostname in ("localhost", "127.0.0.1", "::1")))
    except ValueError:
        check(False)
    return url


def options(data, transport, url, headers):
    if data is None:
        return None
    check(isinstance(data, dict) and transport == "http" and safe(url))
    check(not any(k.lower().strip() in ("authorization", "cookie", "proxy-authorization") for k in headers))
    check(isinstance(data.get("credentialKey"), str) and
          re.fullmatch(r"mcp-client/[A-Za-z0-9_.-]{1,128}", data["credentialKey"]))
    check(not data.keys() - {"credentialKey", "scope", "clientId", "requestTimeoutMs", "authorizationTimeoutMs"})
    for key in ("requestTimeoutMs", "authorizationTimeoutMs"):
        check(key not in data or type(data[key]) is int and 0 < data[key] <= 2147483647)
    for key in ("scope", "clientId"):
        check(key not in data or isinstance(data[key], str) and data[key].isprintable() and data[key].strip())
    return data


def protect(data, decode=False):
    if os.name != "nt":
        return data
    import ctypes as c

    class Blob(c.Structure):
        _fields_ = [("size", c.c_uint32), ("data", c.c_void_p)]

    buf = c.create_string_buffer(data)
    src, dst = Blob(len(data), c.addressof(buf)), Blob()
    api = c.windll.crypt32
    fn = api.CryptUnprotectData if decode else api.CryptProtectData
    if not fn(c.byref(src), None, None, None, None, 1, c.byref(dst)):
        raise OSError("MCP credential storage unavailable")
    try:
        return c.string_at(dst.data, dst.size)
    finally:
        c.windll.kernel32.LocalFree(c.c_void_p(dst.data))


def digest(s):
    return hashlib.sha256(s.encode()).hexdigest()


class Records:
    def __init__(self, home, cfg):
        self.path = Path(home) / ".mcp-accounts" / digest(cfg.oauth["credentialKey"])
        binding = [cfg.id, cfg.url, cfg.oauth.get("clientId"), cfg.oauth.get("scope")]
        if cfg.owner:
            self.path = self.path.with_name("plugin-" + self.path.name)
            binding.extend([cfg.owner, sorted(cfg.sessionIds) if cfg.sessionIds is not None else None])
        self.binding = digest(json.dumps(binding))

    def read(self):
        if not self.path.exists():
            return {}
        return json.loads(protect(self.path.read_bytes(), True))

    def save(self, record):
        self.path.parent.mkdir(mode=0o700, exist_ok=True)
        tmp = tempfile.NamedTemporaryFile(dir=self.path.parent, delete=False)
        try:
            with tmp:
                tmp.write(protect(json.dumps(record).encode()))
                tmp.flush()
                os.fsync(tmp.fileno())
            os.replace(tmp.name, self.path)
        finally:
            Path(tmp.name).unlink(missing_ok=True)


def bearer(value):
    check(isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9._~+/-]+=*", value))
    return value


def grant(data, previous=None):
    check(str(data.get("token_type", "Bearer")).lower() == "bearer")
    life = data.get("expires_in")
    check(life is None or type(life) in (int, float) and 0 <= life <= 10**12)
    refresh = data.get("refresh_token", previous)
    check(refresh is None or isinstance(refresh, str) and refresh)
    return dict(access=bearer(data.get("access_token")), refresh=refresh,
                expires=time.time() + life if life is not None else None)


async def fetch(url, *, optional=False, **kwargs):
    async with httpx.AsyncClient(trust_env=False, follow_redirects=False, timeout=None) as client:
        method = "POST" if "data" in kwargs or "json" in kwargs else "GET"
        async with client.stream(method, safe(url), **kwargs) as response:
            if optional and response.status_code in (404, 405):
                return {}
            body = bytearray()
            async for chunk in response.aiter_bytes():
                body.extend(chunk)
                check(len(body) <= 1 << 20)
            if response.status_code in (400, 401):
                error = json.loads(body).get("error") if body else None
                if error in ("invalid_grant", "invalid_client"):
                    raise Required("rejected")
            check(response.is_success)
            obj = json.loads(body) if body else {}
            check(isinstance(obj, dict))
            return obj


async def discover(url, resource_scopes=()):
    uri = urlsplit(url)
    origin = f"{uri.scheme}://{uri.netloc}"
    path = "/.well-known/oauth-protected-resource"
    challenge = ""
    async with httpx.AsyncClient(trust_env=False, timeout=None) as client:
        async with client.stream("GET", safe(url), headers={"Accept": "text/event-stream"}) as res:
            check(not res.is_redirect)
            challenge = res.headers.get("www-authenticate", "")
    match = re.search(r'resource_metadata="([^"]+)"', challenge, re.I)
    metadata = await fetch(match[1]) if match else await fetch(origin + path + uri.path.rstrip("/"), optional=True)
    if not metadata and uri.path.rstrip("/"):
        metadata = await fetch(origin + path, optional=True)
    resource = safe(metadata.get("resource", url))
    check(resource.rstrip("/") == url.rstrip("/"))
    issuer = safe(metadata.get("authorization_servers", [origin])[0])
    parsed = urlsplit(issuer)
    check(not parsed.query)
    base = f"{parsed.scheme}://{parsed.netloc}"
    doc = await fetch(base + "/.well-known/oauth-authorization-server" + parsed.path.rstrip("/"), optional=True)
    if not doc:
        doc = await fetch(issuer.rstrip("/") + "/.well-known/openid-configuration", optional=True)
    check(not doc or doc.get("issuer") == issuer)
    check("S256" in doc.get("code_challenge_methods_supported", ["S256"]))
    scope = re.search(r'scope="([^"]+)"', challenge, re.I)
    # Tencent Docs publishes scopes in protected-resource metadata instead of the challenge.
    requested = scope[1] if scope else ""
    if not requested and resource_scopes:
        supported = metadata.get("scopes_supported", [])
        check(isinstance(supported, list))
        requested = " ".join(name for name in resource_scopes if name in supported)
    return dict(issuer=issuer, resource=resource, scope=requested,
                authorize=safe(doc.get("authorization_endpoint", base + "/authorize")),
                token=safe(doc.get("token_endpoint", base + "/token")),
                register=safe(doc.get("registration_endpoint", base + "/register")),
                revoke=safe(doc["revocation_endpoint"]) if doc.get("revocation_endpoint") else None,
                requireIssuer=bool(doc.get("authorization_response_iss_parameter_supported")))


async def exchange(meta, fields, revoke=False):
    client = meta["client"]
    data = dict(fields)
    kwargs = {}
    if client["method"] == "client_secret_basic":
        kwargs["auth"] = (client["id"], client["secret"])
    else:
        data["client_id"] = client["id"]
        if client["method"] == "client_secret_post":
            data["client_secret"] = client["secret"]
    if not revoke:
        data["resource"] = meta["resource"]
    return await fetch(meta["revoke" if revoke else "token"], data=data, **kwargs)


class Account:
    def __init__(self, home, cfg):
        self.url = cfg.url
        self.resource_scopes = cfg.resource_scopes
        self.opt = cfg.oauth
        self.records = Records(home, cfg)
        self.lock = asyncio.Lock()
        self.pending = None
        self.error = None
        self.closed = False
        self.busy = False
        self.timeout = self.opt.get("requestTimeoutMs", 10000) / 1000
        self.secrets = set()
        self.identity = object()

    def view(self):
        try:
            rec = self.records.read()
        except Exception:
            return {"error": "storage"}
        grant = rec.get("grant") if rec.get("binding") == self.records.binding else None
        return dict(authorized=bool(grant), pending=self.pending and self.pending["attempt"],
                    expiresAt=grant and grant["expires"], error=self.error,
                    canRevoke=bool(grant and rec["meta"].get("revoke")))

    def cancel(self):
        if self.pending:
            self.pending["timer"].cancel()
            self.pending = None

    def close(self):
        self.closed = True
        self.cancel()


    def live(self):
        check(not self.closed and not self.busy)

    async def begin(self, callback):
        safe(callback)
        async with self.lock:
            self.live()
            if self.pending:
                return self.pending["url"]
            async with asyncio.timeout(self.timeout):
                meta = await discover(self.url, self.resource_scopes)
                rec = self.records.read()
                previous = rec.get("meta", {})
                if self.opt.get("clientId"):
                    client = dict(id=self.opt["clientId"], method="none")
                elif (rec.get("binding") == self.records.binding and previous.get("callback") == callback
                      and all(previous.get(k) == meta[k] for k in ("issuer", "register", "token"))):
                    client = previous["client"]
                else:
                    result = await fetch(meta["register"], json=dict(client_name="DSH", redirect_uris=[callback],
                                         grant_types=["authorization_code", "refresh_token"], response_types=["code"],
                                         token_endpoint_auth_method="none"))
                    method = result.get("token_endpoint_auth_method", "none")
                    check(method in ("none", "client_secret_basic", "client_secret_post"))
                    client = dict(id=result["client_id"], method=method)
                    if method != "none":
                        client["secret"] = result["client_secret"]
            self.live()
            meta.update(client=client, callback=callback)
            verifier = secrets.token_urlsafe(48)
            challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
            state = secrets.token_urlsafe()
            params = dict(response_type="code", client_id=client["id"], redirect_uri=callback,
                          code_challenge_method="S256", code_challenge=challenge, state=state, resource=meta["resource"])
            scope = self.opt.get("scope", meta["scope"])
            if scope:
                params["scope"] = scope
            url = meta["authorize"] + ("&" if "?" in meta["authorize"] else "?") + urlencode(params)
            timer = asyncio.get_running_loop().call_later(self.opt.get("authorizationTimeoutMs", 600000) / 1000,
                                                         self.cancel)
            self.pending = dict(meta=meta, state=state, verifier=verifier, url=url, timer=timer,
                                attempt=secrets.token_urlsafe(), used=False)
            self.error = None
            return url

    async def finish(self, callback, params):
        p = self.pending
        check(p and not p["used"] and callback == p["meta"]["callback"])
        meta = p["meta"]
        check(params.getlist("state") == [p["state"]])
        check(params.getlist("iss") == [meta["issuer"]] or ("iss" not in params and not meta["requireIssuer"]))
        p["used"] = True
        try:
            check("error" not in params and len(params.getlist("code")) == 1 and params["code"])
            async with self.lock, asyncio.timeout(self.timeout):
                self.live()
                check(self.pending is p)
                result = await exchange(meta, dict(grant_type="authorization_code", code=params["code"],
                                                   redirect_uri=callback, code_verifier=p["verifier"]))
                self.live()
                check(self.pending is p)
                self.records.save(dict(binding=self.records.binding, meta=meta, grant=grant(result)))
                self.identity = object()
                self.error = None
        except Exception:
            if self.pending is p:
                self.error = "authorization_failed"
            raise
        finally:
            if self.pending is p:
                self.cancel()

    async def access(self):
        async with self.lock:
            self.live()
            rec = self.records.read()
            if not rec.get("grant"):
                raise Required("missing")
            if rec["binding"] != self.records.binding:
                raise Required("binding")
            g = rec["grant"]
            if rec.get("blocked"):
                raise Required(rec["blocked"])
            if g["expires"] is not None and time.time() >= g["expires"]:
                if not g["refresh"]:
                    raise Required("expired")
                try:
                    async with asyncio.timeout(self.timeout):
                        data = await exchange(rec["meta"], dict(grant_type="refresh_token", refresh_token=g["refresh"]))
                except Required:
                    self.live()
                    rec["blocked"] = "rejected"
                    self.records.save(rec)
                    raise
                self.live()
                g = rec["grant"] = grant(data, g["refresh"])
                self.records.save(rec)
            self.secrets.add(g["access"])
            return g["access"]

    def reject(self, token, reason):
        rec = self.records.read()
        if not self.closed and rec.get("grant", {}).get("access") == token:
            rec["blocked"] = reason
            self.records.save(rec)
            raise Required(reason)
        raise HarnessError("Stale MCP response", "MCP_STALE_RESPONSE")

    def clean(self, text):
        for secret in sorted(self.secrets, key=len, reverse=True):
            text = text.replace(secret, "[redacted]")
        return text

    async def logout(self, remote):
        async with self.lock:
            check(not self.closed)
            rec = self.records.read()
            check(rec.get("binding") == self.records.binding)
            g = rec.pop("grant", None)
            rec.pop("blocked", None)
            self.records.save(rec)
            self.identity = object()
            self.secrets.clear()
            self.error = None
            if remote and g:
                try:
                    async with asyncio.timeout(self.timeout):
                        for key in ("refresh", "access"):
                            if g[key]:
                                await exchange(rec["meta"], dict(token=g[key], token_type_hint=key + "_token"), True)
                except Exception:
                    self.error = "remote_revocation_unconfirmed"
            return self.error
