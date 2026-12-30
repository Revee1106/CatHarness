"""Single-process trusted relay. No persistence, no replay, loopback bind only."""
from __future__ import annotations

import asyncio
import base64
from collections import deque
from dataclasses import dataclass
import getpass
import hashlib
import hmac
import json
import logging
import os
from pathlib import Path
import re
import secrets
import sys
import time
from urllib.parse import urlsplit

from aiohttp import WSMsgType, web

MAX_FRAME = 8 * 1024 * 1024
MAX_SESSIONS = 16
COOKIE = "catharness"
RELAY = web.AppKey("relay", object)
ENV_FILE = Path(__file__).with_name(".env")
ENV_KEYS = frozenset({"HOST_TOKEN", "PASSWORD_HASH", "ALLOWED_ORIGINS", "SESSION_TTL_SECONDS", "PORT", "M1_LOOPBACK"})
PLACEHOLDER_MARKERS = ("CHANGE_ME", "YOUR_")


def is_placeholder(value):
    if not isinstance(value, str):
        return False
    text = value.strip()
    upper = text.upper()
    return any(marker in upper for marker in PLACEHOLDER_MARKERS) or (
        len(text) >= 2 and text.startswith("<") and text.endswith(">"))


def read_env_file(path=None):
    target = ENV_FILE if path is None else Path(path)
    if not target.is_file():
        return {}
    values = {}
    for lineno, raw in enumerate(target.read_text(encoding="utf-8-sig").splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        key, sep, value = line.partition("=")
        key = key.strip()
        if not sep or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
            raise ValueError(f"invalid environment assignment on line {lineno}")
        value = value.strip()
        if value[:1] in ("'", '"'):
            if len(value) < 2 or value[-1] != value[0]:
                raise ValueError(f"unterminated quote on line {lineno}")
            value = value[1:-1]
        values[key] = value
    return values


def load_local_env(path=None):
    for key, value in read_env_file(path).items():
        if key in ENV_KEYS:
            os.environ.setdefault(key, value)


def derive(password, salt):
    return hashlib.scrypt(password.encode(), salt=salt, n=2**17, r=8, p=1,
                          maxmem=256 * 1024 * 1024, dklen=32)


def password_hash(password):
    if not 12 <= len(password) <= 256 or not password.strip():
        raise ValueError("password length must be 12..256")
    salt = secrets.token_bytes(16)
    return "scrypt$17$8$1$" + salt.hex() + "$" + derive(password, salt).hex()


@dataclass(frozen=True)
class Config:
    host_token: str
    password_hash: str
    origins: frozenset[str]
    ttl: int = 3600
    local: bool = False

    def __post_init__(self):
        if (not isinstance(self.host_token, str) or is_placeholder(self.host_token)
                or not re.fullmatch(r"[\w-]{43,128}", self.host_token, re.ASCII)
                or len(set(self.host_token)) < 16):
            raise ValueError("HOST_TOKEN is missing, invalid, or still a placeholder; generate it with secrets.token_urlsafe(32)")
        if (not isinstance(self.password_hash, str) or is_placeholder(self.password_hash)
                or not re.fullmatch(r"scrypt\$17\$8\$1\$[0-9a-f]{32}\$[0-9a-f]{64}", self.password_hash)):
            raise ValueError("PASSWORD_HASH is missing, invalid, or still a placeholder")
        if not self.origins or not 1 <= self.ttl <= 86400:
            raise ValueError("invalid origins or TTL")
        for origin in self.origins:
            if is_placeholder(origin):
                raise ValueError("ALLOWED_ORIGINS is missing, invalid, or still a placeholder")
            u = urlsplit(origin)
            if (not u.hostname or origin != f"{u.scheme}://{u.netloc}" or
                    not re.fullmatch(r"[a-z0-9.-]+(?::[0-9]{1,5})?", u.netloc) or u.port == 0
                    or self.local and u.hostname not in ("localhost", "127.0.0.1")
                    or not (u.scheme == "https" or self.local and u.scheme == "http")):
                raise ValueError("invalid origin")

    @classmethod
    def env(cls):
        load_local_env()
        return cls(os.environ["HOST_TOKEN"], os.environ["PASSWORD_HASH"],
                   frozenset(x.strip() for x in os.environ["ALLOWED_ORIGINS"].split(",")),
                   int(os.getenv("SESSION_TTL_SECONDS", "3600")), os.getenv("M1_LOOPBACK") == "1")


def parse(raw):
    def unique(pairs):
        d = dict(pairs)
        if len(d) != len(pairs):
            raise ValueError
        return d
    value = json.loads(raw, object_pairs_hook=unique)
    if not isinstance(value, dict):
        raise ValueError
    return value


class Relay:
    def __init__(self, config):
        self.cfg = config
        self.sessions = {}
        self.clients = {}
        self.host = None
        self.claimed = self.checking = False
        self.failures = deque()
        self.index = Path(__file__).with_name("static").joinpath("index.html").read_text("utf-8")
        hashes = []
        for tag in ("script", "style"):
            body, = re.findall(fr"<{tag}>(.*?)</{tag}>", self.index, re.S)
            digest = base64.b64encode(hashlib.sha256(body.encode()).digest()).decode()
            hashes.append(f"{tag}-src 'sha256-{digest}'")
        self.headers = {
            "Content-Security-Policy": "; ".join(["default-src 'none'", *hashes,
                "connect-src 'self' " + " ".join("ws" + x[4:] for x in sorted(config.origins)),
                "img-src blob:", "object-src 'none'", "frame-ancestors 'none'", "base-uri 'none'",
                "form-action 'none'"]),
            "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "no-referrer", "X-Frame-Options": "DENY",
            "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
        }

    def browser(self, request):
        origins = request.headers.getall("Origin", [])
        if len(origins) != 1 or origins[0] not in self.cfg.origins:
            raise web.HTTPForbidden()

    def valid(self, sid):
        return self.sessions.get(sid, 0) > time.monotonic()

    async def revoke(self, sid):
        self.sessions.pop(sid, None)
        await asyncio.gather(*(ws.close(code=4001, message=b"session ended")
                               for ws, key in list(self.clients.values()) if key == sid),
                             return_exceptions=True)

    async def home(self, request):
        return web.Response(text=self.index, content_type="text/html")

    async def login(self, request):
        self.browser(request)
        if request.content_type != "application/json":
            raise web.HTTPUnsupportedMediaType()
        try:
            data = parse((await request.read()).decode())
            password = data["password"]
            if set(data) != {"password"} or type(password) is not str or not 1 <= len(password) <= 256:
                raise ValueError
            password.encode()
        except (KeyError, ValueError, RecursionError):
            raise web.HTTPBadRequest() from None
        now = time.monotonic()
        while self.failures and self.failures[0] <= now - 60:
            self.failures.popleft()
        # One user, one failure budget. Never trust forwarded IP headers.
        if self.checking or len(self.failures) >= 5:
            raise web.HTTPTooManyRequests(headers={"Retry-After": "60"})
        self.checking = True
        try:
            salt, digest = self.cfg.password_hash.split("$")[-2:]
            computed = await asyncio.to_thread(derive, password, bytes.fromhex(salt))
            if not hmac.compare_digest(computed, bytes.fromhex(digest)):
                self.failures.append(time.monotonic())
                raise web.HTTPUnauthorized()
            old = request.cookies.get(COOKIE)
            if old in self.sessions:
                await self.revoke(old)
            if len(self.sessions) >= MAX_SESSIONS:
                await self.revoke(next(iter(self.sessions)))
            sid = secrets.token_urlsafe(32)
            self.sessions[sid] = time.monotonic() + self.cfg.ttl
        finally:
            self.checking = False
        response = web.json_response({"ok": True, "ttl": self.cfg.ttl})
        response.set_cookie(COOKIE, sid, max_age=self.cfg.ttl, httponly=True, secure=not self.cfg.local,
                            samesite="Strict", path="/")
        return response

    async def session(self, request):
        if not self.valid(request.cookies.get(COOKIE)):
            raise web.HTTPUnauthorized()
        return web.json_response({"ok": True})

    async def logout(self, request):
        self.browser(request)
        await self.revoke(request.cookies.get(COOKIE))
        response = web.json_response({"ok": True})
        response.del_cookie(COOKIE, path="/")
        return response

    async def send(self, ws, data):
        try:
            async with asyncio.timeout(5):
                await ws.send_json(data, dumps=lambda x: json.dumps(x, ensure_ascii=False, allow_nan=False))
        except (TimeoutError, ConnectionError, RuntimeError, ValueError):
            await ws.close(code=1011)

    async def publish(self, payload, to=None):
        await asyncio.gather(*(self.send(ws, payload) for key, (ws, sid) in list(self.clients.items())
                               if (to is None or key == to) and self.valid(sid)), return_exceptions=True)

    def status(self):
        return {"type": "relay", "online": self.host is not None and not self.host.closed}

    async def host_socket(self, request):
        auth = request.headers.getall("X-Host-Token", [])
        if (len(auth) != 1 or "Origin" in request.headers or not hmac.compare_digest(
                auth[0].encode("utf-8", "replace"), self.cfg.host_token.encode())):
            raise web.HTTPUnauthorized()
        if self.claimed:
            raise web.HTTPConflict()
        self.claimed = True
        ws = web.WebSocketResponse(heartbeat=20, timeout=2, max_msg_size=MAX_FRAME, compress=False)
        try:
            await ws.prepare(request)
            self.host = ws
            await self.publish(self.status())
            async for msg in ws:
                if msg.type != WSMsgType.TEXT:
                    break
                try:
                    data = parse(msg.data)
                    dest, payload = data["to"], data["payload"]
                    if (dest is not None and not isinstance(dest, str)) or not isinstance(payload, dict):
                        raise ValueError
                    if payload.get("type") == "heartbeat":
                        await self.send(ws, {"type": "pong"})
                    else:
                        await self.publish(payload, dest)
                except (KeyError, ValueError, RecursionError):
                    await ws.close(code=1007)
                    break
        finally:
            self.host = None
            self.claimed = False
            await self.publish(self.status())
        return ws

    async def client_socket(self, request):
        self.browser(request)
        sid = request.cookies.get(COOKIE)
        if not self.valid(sid):
            raise web.HTTPUnauthorized()
        if len(self.clients) >= MAX_SESSIONS * 2:
            raise web.HTTPTooManyRequests()
        ws = web.WebSocketResponse(heartbeat=20, timeout=2, max_msg_size=12288, compress=False)
        await ws.prepare(request)
        if not self.valid(sid):
            await ws.close(code=4001)
            return ws
        key = secrets.token_hex(16)
        self.clients[key] = (ws, sid)
        window = deque()
        try:
            await self.send(ws, self.status())
            async for msg in ws:
                if not self.valid(sid):
                    await ws.close(code=4001)
                    break
                now = time.monotonic()
                while window and now - window[0] >= 10:
                    window.popleft()
                if msg.type != WSMsgType.TEXT or len(window) >= 60:
                    await ws.close(code=1008)
                    break
                window.append(now)
                try:
                    command = parse(msg.data)
                    json.dumps(command, ensure_ascii=False, allow_nan=False).encode()
                except (ValueError, RecursionError):
                    await self.send(ws, {"type": "error", "code": "INVALID_REQUEST"})
                    continue
                if self.host is None or self.host.closed:
                    await self.send(ws, {"type": "error", "code": "HOST_OFFLINE"})
                else:
                    await self.send(self.host, {"from": key, "command": command})
        finally:
            self.clients.pop(key, None)
        return ws

    async def lifecycle(self, app):
        async def expire():
            while True:
                await asyncio.sleep(0.25)
                for sid in list(self.sessions):
                    if not self.valid(sid):
                        await self.revoke(sid)
        task = asyncio.create_task(expire())
        yield
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    async def shutdown(self, app):
        sockets = [ws for ws, _ in self.clients.values()]
        if self.host is not None:
            sockets.append(self.host)
        await asyncio.gather(*(ws.close(code=1001) for ws in sockets), return_exceptions=True)
        self.sessions.clear()


def create_app(config=None):
    relay = Relay(config or Config.env())

    @web.middleware
    async def fence(request, handler):
        if request.query_string or request.headers.get("Content-Encoding"):
            raise web.HTTPBadRequest()
        return await handler(request)

    async def headers(request, response):
        response.headers.update(relay.headers)

    logger = logging.getLogger("catharness.silent")
    logger.disabled = True
    app = web.Application(client_max_size=4096, middlewares=[fence], logger=logger)
    app[RELAY] = relay
    app.on_response_prepare.append(headers)
    app.cleanup_ctx.append(relay.lifecycle)
    app.on_shutdown.append(relay.shutdown)
    app.add_routes([web.get("/", relay.home), web.post("/api/login", relay.login),
                    web.get("/api/session", relay.session), web.post("/api/logout", relay.logout),
                    web.get("/ws/host", relay.host_socket), web.get("/ws/client", relay.client_socket)])
    return app


def main():
    if sys.argv[1:] == ["--hash-password"]:
        print(password_hash(getpass.getpass("New password: ")))
        return 0
    logging.disable(logging.CRITICAL)
    try:
        app = create_app()
    except KeyError as exc:
        missing = exc.args[0] if exc.args else "required setting"
        print(f"Relay startup refused: missing required configuration: {missing}", file=sys.stderr)
        return 2
    except ValueError as exc:
        print(f"Relay startup refused: {exc}", file=sys.stderr)
        return 2
    web.run_app(app, host="127.0.0.1", port=int(os.getenv("PORT", "8765")),
                print=None, access_log=None, handler_cancellation=False)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
