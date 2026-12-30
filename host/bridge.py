"""Outbound M1 host. One serialized runner, independent of the relay connection."""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
from pathlib import Path
import random
import re
import sys
import tempfile
import time
from urllib.parse import urlsplit

import aiohttp

if __package__:
    from .config import ConfigurationError, is_placeholder, load_host_env, require_host_settings
    from .exports import LOGS, MAX_LINES, Redactor, Tail, artifacts, log_text, tool_progress
    from .runtime import RUN_ID, file_lock, plain_file
    from .sandbox import Sandbox
else:
    from config import ConfigurationError, is_placeholder, load_host_env, require_host_settings
    from exports import LOGS, MAX_LINES, Redactor, Tail, artifacts, log_text, tool_progress
    from runtime import RUN_ID, file_lock, plain_file
    from sandbox import Sandbox

INTERVAL = 0.275
HEARTBEAT = 20
REQ = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
FIELDS = {
    "status": {"type"}, "submit": {"type", "req_id", "requirement"},
    "log": {"type", "run_id", "log_id", "lines"},
    "artifact": {"type", "run_id", "artifact_id"},
    "kill": {"type", "run_id", "session_generation"},
    "cleanup": {"type", "run_id", "session_generation", "confirm"},
    "cleanup_orphan": {"type", "run_id", "session_generation", "confirm"},
}
# No path arguments. Reject path-like prose too, even if supplied via an encoded URL.
PATH_TEXT = re.compile(r"(?i)[\\/\x00-\x08\x0b\x0c\x0e-\x1f]|[a-z]:[^\s]|%[0-9a-f]{2}|"
                       r"\.\.|~[\\/]|file:|(?:\$\w+|%\w+%)|(?:git\s+push\b)")


def validate(command):
    if (type(command) is not dict or type(command.get("type")) is not str
            or set(command) != FIELDS.get(command["type"])):
        raise ValueError
    for k, v in command.items():
        if k in ("lines", "session_generation"):
            if type(v) is not int or not 1 <= v <= (MAX_LINES if k == "lines" else 2**53 - 1):
                raise ValueError
        elif k == "confirm":
            if v is not True:
                raise ValueError
        elif not isinstance(v, str):
            raise ValueError
    if "run_id" in command and not RUN_ID.fullmatch(command["run_id"]):
        raise ValueError
    if "req_id" in command:
        requirement = command["requirement"]
        if (not REQ.fullmatch(command["req_id"]) or not 1 <= len(requirement) <= 2000
                or not requirement.strip() or PATH_TEXT.search(requirement)):
            raise ValueError
    if "log_id" in command and command["log_id"] not in LOGS:
        raise ValueError
    if "artifact_id" in command and not re.fullmatch("img-[a-f0-9]{24}", command["artifact_id"]):
        raise ValueError


def relay_address(url, local):
    if is_placeholder(url):
        raise ConfigurationError("RELAY_URL is still a placeholder")
    u = urlsplit(url)
    if (not u.hostname or u.username is not None or u.port == 0 or u.path != "/ws/host"
            or url != f"{u.scheme}://{u.netloc}/ws/host"
            or not re.fullmatch(r"[a-zA-Z0-9.-]+(?::[0-9]{1,5})?", u.netloc)
            or not (u.scheme == "wss" or u.scheme == "ws" and local and u.hostname in ("127.0.0.1", "localhost"))):
        raise ValueError("expected wss://host/ws/host")


async def reject_redirect(*args):
    raise aiohttp.ClientConnectionError("relay redirect refused")


class Bridge:
    def __init__(self, runtime, url, token, *, local=False, tls=True):
        if is_placeholder(token):
            raise ConfigurationError("HOST_TOKEN is still a placeholder")
        if is_placeholder(url):
            raise ConfigurationError("RELAY_URL is still a placeholder")
        relay_address(url, local)
        if not re.fullmatch(r"[\w-]{43,128}", token, re.ASCII) or len(set(token)) < 16 or not tls:
            raise ValueError("invalid host settings")
        self.rt, self.url, self.token, self.tls = runtime, url, token, tls
        self.redact = Redactor(token)
        self.ws = None
        self.job = None
        self.active = None
        self.last_pong = 0
        self.connections = self.heartbeats = 0
        self.failed = False
        self.stopping = asyncio.Event()

    async def send(self, payload, to=None):
        ws = self.ws
        if ws is None or ws.closed:
            return
        try:
            async with asyncio.timeout(5):
                await ws.send_json({"to": to, "payload": payload},
                                   dumps=lambda d: json.dumps(d, ensure_ascii=False))
        except (TimeoutError, ConnectionError, RuntimeError, aiohttp.ClientError):
            await ws.close()

    def view(self, r, latest):
        rid = r["run_id"]
        base = self.rt.run_dir(rid)
        worker = r["worker"]
        checks = r["checks"]
        return {
            "run_id": rid, "req_id": r["req_id"], "session_generation": r["session_generation"],
            "closed": r["closed"], "accepted": r["accepted"], "state": r["state"],
            "outcome": r["outcome"], "reasons": r["reason_codes"],
            "cleaned": bool(r.get("worktree_cleaned_at")),
            "worktree": bool((r.get("worktree") or {}).get("head_equals_baseline")),
            "killable": not r["closed"] and r["state"] in ("EXECUTING", "MASTER_RUNNING", "RESUMING")
                        and bool((r.get("master_process") or worker).get("pid")),
            "requirement": self.redact(r.get("requirement"), 2000),
            "plan": self.redact((r.get("instruction") or {}).get("summary")),
            "progress": [text for call in r.get("stream_analysis", {}).get("tool_calls", [])[-30:]
                         if (text := tool_progress(call))],
            "report": self.redact(r.get("final_report"), 4096),
            "checks": {k: checks.get(k) for k in ("verification_passed", "policy_clean",
                       "closed_loop_complete", "ledger_intact", "delivery_complete")},
            "exit_code": worker.get("exit_code"),
            "logs": [k for k, file in LOGS.items() if plain_file(base, base / file, 128 * 1024 * 1024)],
            "artifacts": artifacts(base) if latest and r["closed"] else [],
        }

    def snapshot(self):
        runs = list(self.rt.read_ledger()["runs"].values())
        orphan = next((r for r in runs if not r["closed"]
                       and r.get("recovery", {}).get("status") == "UNCLOSED_ALIVE"), None)
        ref = {k: orphan[k] for k in ("run_id", "session_generation")} if orphan else None
        return {"type": "status", "busy": self.job is not None or any(not r["closed"] for r in runs),
                "blocked": self.failed or bool(orphan), "orphan": ref, "total": len(runs),
                "runs": [self.view(r, i == 0) for i, r in enumerate(reversed(runs[-20:]))]}

    async def status(self, to=None):
        try:
            data = await asyncio.to_thread(self.snapshot)
        except Exception:
            data = {"type": "error", "code": "STATE_UNAVAILABLE"}
        await self.send(data, to)

    async def submit(self, cmd, sender):
        key, text = cmd["req_id"], cmd["requirement"]
        dup = await asyncio.to_thread(self.rt.existing, key, text)
        if dup:
            code, rid = dup["code"], dup.get("run_id", dup.get("existing_run_id"))
        elif self.failed:
            code, rid = "STATE_UNAVAILABLE", None
        elif self.job:
            code, rid = ("DUPLICATE" if self.active == (key, text) else
                         "CONFLICT" if self.active[0] == key else "BUSY"), None
        else:
            db = await asyncio.to_thread(self.rt.read_ledger)
            if any(not r["closed"] for r in db["runs"].values()):
                code, rid = "BLOCKED_BY_ORPHAN", None
            else:
                self.active = (key, text)
                self.job = asyncio.create_task(self.run_job(key, text))
                code, rid = "QUEUED", None
        await self.send({"type": "ack", "action": "submit", "req_id": key, "code": code, "run_id": rid}, sender)

    async def run_job(self, key, requirement):
        # Do not bind the job lifetime to the phone or host socket.
        work = asyncio.create_task(asyncio.to_thread(self.rt.submit_task, key, requirement))
        last_state, tails = None, {}
        try:
            while True:
                done = work.done()
                try:
                    db = await asyncio.to_thread(self.rt.read_ledger)
                    rid = db["requests"].get(key, {}).get("run_id")
                    if rid:
                        run = db["runs"][rid]
                        state = (run["state"], bool((run.get("master_process") or run["worker"]).get("pid")))
                        if last_state != state:
                            last_state = state
                            await self.status()
                        for name in LOGS:
                            if name not in tails:
                                tails[name] = Tail(self.rt.run_dir(rid), name, self.redact)
                            while True:
                                lines = await asyncio.to_thread(tails[name].poll, done)
                                if lines:
                                    await self.send({"type": "stream", "run_id": rid, "log_id": name, "lines": lines})
                                if not done or not tails[name].more:
                                    break
                except (OSError, ValueError, KeyError, RuntimeError):
                    if done:
                        raise
                if done:
                    await work
                    break
                await asyncio.sleep(INTERVAL)
        except Exception:
            self.failed = True
            await self.send({"type": "error", "code": "STATE_UNAVAILABLE"})
        finally:
            await asyncio.gather(work, return_exceptions=True)
            self.active = self.job = None
            await self.status()

    def read_resource(self, cmd):
        db = self.rt.read_ledger()
        rid = cmd["run_id"]
        run = db["runs"][rid]
        base = self.rt.run_dir(rid)
        if cmd["type"] == "log":
            return {**cmd, "text": log_text(base, cmd["log_id"], cmd["lines"], self.redact)}
        if not run["closed"] or rid != next(reversed(db["runs"])):
            raise ValueError
        return {**cmd, **artifacts(base, cmd["artifact_id"])}

    async def handle(self, cmd, sender):
        try:
            validate(cmd)
            kind = cmd["type"]
            if kind == "status":
                return await self.status(sender)
            if kind == "submit":
                return await self.submit(cmd, sender)
            if kind in ("log", "artifact"):
                return await self.send(await asyncio.to_thread(self.read_resource, cmd), sender)
            rid, generation = cmd["run_id"], cmd["session_generation"]
            if kind in ("cleanup", "cleanup_orphan") and self.job:
                code = "RUN_ACTIVE"
            elif kind == "cleanup_orphan":
                run = (await asyncio.to_thread(self.rt.read_ledger))["runs"].get(rid)
                if not run or run["closed"] or run.get("recovery", {}).get("status") != "UNCLOSED_ALIVE":
                    code = "NOT_ORPHAN"
                else:
                    code = (await asyncio.to_thread(self.rt.cleanup_orphan, rid, generation))["code"]
            elif kind == "kill" and not self.job:
                code = "RUN_NOT_EXECUTING"
            else:
                fn = self.rt.kill_run if kind == "kill" else self.rt.cleanup_worktree
                result = await asyncio.to_thread(fn, rid, generation)
                code = result["code"]
            await self.send({"type": "ack", "action": kind, "code": code, "run_id": rid}, sender)
            await self.status()
        except (ValueError, TypeError, KeyError, OSError):
            await self.send({"type": "error", "code": "INVALID_REQUEST"}, sender)
        except Exception:
            await self.send({"type": "error", "code": "STATE_UNAVAILABLE"}, sender)

    async def heartbeat(self, ws):
        self.last_pong = time.monotonic()
        while self.ws is ws and not ws.closed:
            await asyncio.sleep(HEARTBEAT)
            if time.monotonic() - self.last_pong > HEARTBEAT * 2.5:
                await ws.close()
                break
            self.heartbeats += 1
            await self.send({"type": "heartbeat"})

    async def connect(self, client):
        async with client.ws_connect(self.url, headers={"X-Host-Token": self.token},
                                     ssl=self.tls, max_msg_size=32768,
                                     timeout=aiohttp.ClientWSTimeout(ws_close=3)) as ws:
            self.ws = ws
            self.connections += 1
            beat = asyncio.create_task(self.heartbeat(ws))
            try:
                await self.status()
                async for msg in ws:
                    if msg.type != aiohttp.WSMsgType.TEXT:
                        break
                    data = msg.json()
                    if type(data) is not dict:
                        break
                    if data.get("type") == "pong":
                        self.last_pong = time.monotonic()
                    elif re.fullmatch("[0-9a-f]{32}", data.get("from", "")):
                        await self.handle(data["command"], data["from"])
            finally:
                self.ws = None
                beat.cancel()
                await asyncio.gather(beat, return_exceptions=True)

    async def stop(self):
        self.stopping.set()
        if self.ws is not None:
            await self.ws.close()

    async def serve(self):
        trace = aiohttp.TraceConfig()
        trace.on_request_redirect.append(reject_redirect)
        with file_lock(self.rt.root / "bridge.lock"):
            await asyncio.to_thread(self.rt.check_baseline)
            await asyncio.to_thread(self.rt.recover)
            delay = 1
            async with aiohttp.ClientSession(trace_configs=[trace], cookie_jar=aiohttp.DummyCookieJar(),
                                             timeout=aiohttp.ClientTimeout(total=15)) as client:
                try:
                    while not self.stopping.is_set():
                        start = time.monotonic()
                        try:
                            await self.connect(client)
                        except (OSError, aiohttp.ClientError, ValueError, KeyError, TypeError, RecursionError):
                            pass
                        if time.monotonic() - start > HEARTBEAT * 2:
                            delay = 1
                        with contextlib.suppress(TimeoutError):
                            await asyncio.wait_for(self.stopping.wait(), random.uniform(0.8, 1.0) * delay)
                        delay = min(60, 2 * delay)
                finally:
                    if self.job:
                        await asyncio.shield(self.job)


def main():
    # No project selector. Only the dedicated disposable fixture can be operated.
    load_host_env()
    require_host_settings()
    root = Path(tempfile.gettempdir()) / "catharness-m1"
    bridge = Bridge(Sandbox(root), os.environ["RELAY_URL"], os.environ["HOST_TOKEN"],
                    local=os.getenv("M1_LOOPBACK") == "1")
    asyncio.run(bridge.serve())


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
    except ConfigurationError as exc:
        print(f"Host startup refused: {exc}", file=sys.stderr)
        raise SystemExit(2) from None
    except Exception:
        raise SystemExit("Host stopped. Check the relay configuration and local state.") from None
