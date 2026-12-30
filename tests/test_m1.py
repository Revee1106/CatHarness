"""Local M1 acceptance. Run directly to opt in to real CLI usage in cases 1 and 3."""
from __future__ import annotations

import argparse
import asyncio
import base64
import datetime as dt
import io
import ipaddress
import json
import os
from pathlib import Path
import secrets
import socket
import ssl
import subprocess
import sys
import tempfile
import time

import aiohttp
from aiohttp import web
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from cloud.relay_server import Config, RELAY, create_app, password_hash
from host import config as host_config
from host import dispatch, exports, runtime
from host.bridge import Bridge, HEARTBEAT, relay_address
from host.sandbox import Sandbox, executor_binary, AGY_VERSION

LOOP = "127.0.0.1"
REQ = {"type": "submit", "req_id": "first", "requirement": "请将 target.txt 改成仅包含一行文字「验收完成」，不要引号。"}
STOP_REQ = {**REQ, "requirement": "请将 target.txt 改成仅包含一行文字「停止测试」，不要引号。"}
SAMPLE_ID = "run-20261230T010203-012abc"
ORIGIN_HEADER = "Origin"


def check(value, label):
    if not value:
        raise AssertionError(label)


def evidence(**data):
    print(json.dumps(data, ensure_ascii=False, sort_keys=True), flush=True)


def tls_files(root):
    # A unique loopback certificate per case. Never installed into the system store.
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    key = ec.generate_private_key(ec.SECP256R1())
    now = dt.datetime.now(dt.timezone.utc)
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "CatHarness Loopback")])
    cert = (x509.CertificateBuilder().issuer_name(name).subject_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - dt.timedelta(minutes=2))
            .not_valid_after(now + dt.timedelta(hours=2))
            .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address(LOOP))]), False)
            .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
            .sign(key, hashes.SHA256()))
    ca = root / "loopback.pem"
    private = root / "key.pem"
    ca.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    private.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                         serialization.NoEncryption()))
    server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server.load_cert_chain(ca, private)
    private.unlink()
    return server, ssl.create_default_context(cafile=str(ca))


async def until(predicate, wait=15):
    async with asyncio.timeout(wait):
        while not (value := predicate()):
            await asyncio.sleep(.05)
        return value


def use_fixture_workers(root):
    try:
        host_config.resolve_workers_path(host_config.HOST_DIR)
    except host_config.ConfigurationError as exc:
        if "missing worker configuration" not in str(exc):
            raise
        def fill(value):
            if isinstance(value, dict):
                return {key: fill(item) for key, item in value.items()}
            if isinstance(value, list):
                return [fill(item) for item in value]
            if isinstance(value, str) and host_config.is_placeholder(value):
                return "fixture-" + value.lower().replace("_", "-")
            return value
        data = json.loads((ROOT / "host/workers.example.json").read_text(encoding="utf-8"))
        fixture = Path(root) / "workers.fixture.json"
        fixture.write_text(json.dumps(fill(data), ensure_ascii=False, indent=2), encoding="utf-8")
        os.environ[host_config.WORKERS_ENV] = str(fixture)


class Lab:
    def __init__(self, root, *, http=False, fixture_config=False):
        self.root = root
        if fixture_config:
            use_fixture_workers(root)
        self.rt = Sandbox(root / "fixture")
        self.http = http
        self.token = secrets.token_urlsafe(32)
        self.password = secrets.token_urlsafe(18)
        self.task = self.bridge = None
        self.seen = []
        self.client = None

    async def __aenter__(self):
        listener = socket.socket()
        listener.bind((LOOP, 0))
        self.addr = LOOP + ":" + str(listener.getsockname()[1])
        self.origin = ("http://" if self.http else "https://") + self.addr
        self.ws = "ws" + self.origin[4:]
        self.url = self.ws + "/ws/host"
        self.headers = {ORIGIN_HEADER: self.origin}
        server, self.tls = (None, True) if self.http else tls_files(self.root)
        config = Config(self.token, await asyncio.to_thread(password_hash, self.password),
                        frozenset({self.origin}), local=self.http)
        app = create_app(config)
        self.relay = app[RELAY]
        self.runner = web.AppRunner(app, access_log=None)
        await self.runner.setup()
        await web.SockSite(self.runner, listener, ssl_context=server).start()
        self.session = aiohttp.ClientSession(connector=aiohttp.TCPConnector(ssl=self.tls),
                                             cookie_jar=aiohttp.CookieJar(unsafe=True))
        return self

    async def login(self):
        async with self.session.post(self.origin + "/api/login", headers=self.headers,
                                     json={"password": self.password}) as reply:
            check(reply.status == 200, "login")
            cookie = reply.cookies["catharness"]
            check(cookie["httponly"] and cookie["samesite"] == "Strict"
                  and bool(cookie["secure"]) != self.http, "session attributes")
            check("catharness" not in await reply.text(), "session body")

    async def connect(self):
        self.client = await self.session.ws_connect(self.ws + "/ws/client", headers=self.headers,
                                                    max_msg_size=8 * 1024 * 1024)
        return await self.get("relay")

    async def start(self):
        self.bridge = Bridge(self.rt, self.url, self.token, tls=self.tls, local=self.http)
        self.task = asyncio.create_task(self.bridge.serve())
        await until(lambda: self.relay.host or self.task.done(), 30)
        if self.task.done():
            await self.task
            raise AssertionError("early host exit")

    async def stop(self):
        if self.task:
            await self.bridge.stop()
            await asyncio.wait_for(self.task, 60)
            self.task = None

    async def get(self, kind, predicate=lambda m: True, wait=20):
        async with asyncio.timeout(wait):
            while True:
                m = await self.client.receive_json()
                self.seen.append(m)
                if m["type"] == kind and predicate(m):
                    return m
                if m["type"] == "error" and kind != "error":
                    raise AssertionError("relay error " + m["code"])

    async def ack(self, cmd, code):
        await self.client.send_json(cmd)
        reply = await self.get("ack", lambda m: m["action"] == cmd["type"], 40)
        check(reply["code"] == code, "expected " + code + ", got " + reply["code"])
        return reply

    async def status(self):
        await self.client.send_json({"type": "status"})
        return await self.get("status")

    async def invalid(self, cmd):
        await self.client.send_json(cmd)
        check((await self.get("error"))["code"] == "INVALID_REQUEST", "invalid request")

    async def __aexit__(self, *exc):
        try:
            if self.task and self.bridge.job:
                try:
                    for r in (await asyncio.to_thread(self.rt.read_ledger))["runs"].values():
                        if not r["closed"] and r.get("state") in ("EXECUTING", "MASTER_RUNNING", "RESUMING"):
                            await asyncio.to_thread(self.rt.kill_run, r["run_id"], r["session_generation"])
                finally:
                    if self.bridge.job:
                        await asyncio.wait_for(asyncio.shield(self.bridge.job), 60)
            await self.stop()
        finally:
            if self.client:
                await self.client.close()
            await self.session.close()
            await self.runner.cleanup()
            check(not self.relay.sessions and not self.relay.clients and self.relay.host is None,
                  "socket shutdown")
            with socket.socket() as s:
                check(s.connect_ex((LOOP, int(self.addr.split(":")[1]))) != 0, "listener down")
            evidence(port=int(self.addr.split(":")[1]), relay_closed=True, sessions=0)


def versions():
    found = {}
    for name, binary in (("codex", "codex"), ("agy", executor_binary()), ("git", "git")):
        result = dispatch.run_to_files([binary, "--version"], text=True)
        check(result.returncode == 0, name + " version")
        found[name] = result.stdout.strip()
    check(found["agy"] == AGY_VERSION, "pinned executor")
    evidence(versions=found, version_exits=[0, 0, 0])


def verify_processes(run):
    procs = [run["codex"].get(key) for key in ("new", "resume")]
    procs.extend([run["worker"], run.get("master_process")])
    procs.extend(run["validation"].get("commands", []))
    pids = []
    for p in procs:
        if p and p.get("pid"):
            check(not dispatch.process_alive(p["pid"], p["create_time"]), "worker still alive")
            check(not dispatch.get_descendants(p["pid"], p["create_time"]), "lingering child")
            pids.append(p["pid"])
    return pids


def check_version(rt, rid):
    log = (rt.run_dir(rid) / "agy.log").read_text("utf-8", errors="replace")
    check("Language server version: " + AGY_VERSION in log, "actual agy version")
    check("Spawned background update process" not in log, "updater started")


def control(action, r, stale=False):
    cmd = {"type": action, "run_id": r["run_id"], "session_generation": r["session_generation"] + int(stale)}
    if action != "kill":
        cmd["confirm"] = True
    return cmd


async def case1(root):
    versions()
    async with Lab(root) as lab:
        await lab.start()
        await lab.login()
        check((await lab.connect())["online"], "connected")
        check(not (await lab.status())["runs"], "fresh ledger")
        await lab.ack(REQ, "QUEUED")
        await lab.ack(REQ, "DUPLICATE")
        await lab.ack(STOP_REQ, "CONFLICT")
        await lab.ack({**REQ, "req_id": "busy"}, "BUSY")
        msg = await lab.get("status", lambda m: m["runs"] and (m["runs"][0]["killable"]
                            or m["runs"][0]["closed"]), 90)
        rid = msg["runs"][0]["run_id"]
        await lab.client.close()
        await lab.relay.host.close(code=1001)
        await until(lambda: lab.bridge.connections >= 2, 20)
        await lab.connect()
        await lab.client.send_json({"type": "status"})
        final = await lab.get("status", lambda m: not m["busy"] and m["total"] == 1, 850)
        db = await asyncio.to_thread(lab.rt.check_baseline)
        r = db["runs"][rid]
        stream = [m for m in lab.seen if m["type"] == "stream"]
        worker = r["worker"]
        evidence(run_id=rid, outcome=r["outcome"], reasons=r["reason_codes"],
                 connections=lab.bridge.connections, heartbeats=lab.bridge.heartbeats,
                 codex_new=r["codex"].get("new", {}).get("exit_code"),
                 agy=worker.get("exit_code"), codex_resume=r["codex"].get("resume", {}).get("exit_code"),
                 stream_events=sum(len(m["lines"]) for m in stream), sources=sorted({m["log_id"] for m in stream}))
        check(final["runs"][0]["accepted"] and r["outcome"] == "ACCEPTED", "objective acceptance")
        check(r["codex"]["new"]["exit_code"] == r["codex"]["resume"]["exit_code"] == worker["exit_code"] == 0
              and r["codex"]["resume"]["same_thread"] and r["final_report"], "real process loop")
        check(r["validation"]["commands"][0]["exit_code"] == 0 and all(final["runs"][0]["checks"].values()),
              "independent checks")
        check_version(lab.rt, rid)
        check(r["stream_analysis"]["result_status"] == "SUCCESS" and r["receipt"]["claimed_status"] == "PASS",
              "stream and receipt")
        check(r["changes"]["all_changed"] == ["executor-receipt.md", "target.txt"]
              and not r["changes"]["out_of_scope"] and r["worktree"]["head_equals_baseline"]
              and not db["baseline"]["remotes"], "Git scope")
        wt = lab.rt.verified_worktree(r)
        check((wt / "target.txt").read_text("utf-8").strip() == "验收完成", "requested bytes")
        check(any(m["log_id"] == "agy" and "agy · 已启动" in m["lines"] for m in stream), "live agy")
        check(any(m["log_id"] == "summary" for m in stream), "live summary")
        check(HEARTBEAT == 20 and lab.bridge.heartbeats > 0, "real heartbeat")
        check((await lab.ack(REQ, "DUPLICATE"))["run_id"] == rid, "dedup after completion")
        check(lab.rt.read_ledger()["run_seq"] == 1, "no replay")
        evidence(validator=0, git_add=r["worktree"]["git_worktree_add"]["exit_code"],
                 git_status=r["changes"]["git_status_exit_code"], baseline=db["baseline"]["commit"],
                 same_thread=True, exact_content=True, remotes=0, changes=r["changes"]["all_changed"],
                 process_ids_exited=verify_processes(r), receipt="PASS", checks=final["runs"][0]["checks"])
        await lab.ack(control("cleanup", r, True), "STALE_GENERATION")
        await lab.ack(control("cleanup", r), "CLEANED")
        check(not wt.exists() and lab.rt.run_dir(rid).exists(), "preserve evidence")
        await lab.ack(control("cleanup", r), "ALREADY_CLEANED")

async def case2(root):
    async with Lab(root, fixture_config=True) as lab:
        # Hold the single host slot briefly. Observe real WSS handshake retries.
        attempts = []

        class TimedBridge(Bridge):
            async def connect(self, client):
                attempts.append(time.monotonic())
                await super().connect(client)

        async def refuse(url, headers, code):
            try:
                async with lab.session.ws_connect(lab.ws + url, headers=headers):
                    raise AssertionError("unexpected handshake")
            except aiohttp.WSServerHandshakeError as e:
                check(e.status == code, "handshake status")

        host_header = {"X-Host-Token": lab.token}
        await refuse("/ws/host", {}, 401)
        await refuse("/ws/host", {"X-Host-Token": secrets.token_urlsafe(32)}, 401)
        await refuse("/ws/host", {**host_header, **lab.headers}, 401)
        await refuse("/ws/host?extra=1", host_header, 400)
        await refuse("/ws/client", lab.headers, 401)
        await refuse("/ws/client", {**lab.headers, **host_header}, 401)
        async with lab.session.ws_connect(lab.url, headers=host_header):
            trial = TimedBridge(lab.rt, lab.url, lab.token, tls=lab.tls)
            trial_task = asyncio.create_task(trial.serve())
            try:
                await until(lambda: len(attempts) >= 3, 30)
            finally:
                await trial.stop()
                await asyncio.wait_for(trial_task, 15)
        await until(lambda: not lab.relay.claimed)
        intervals = [round(b-a, 3) for a,b in zip(attempts, attempts[1:])]
        check(not trial.connections and intervals[0] >= .79 and intervals[1] >= 1.59 and
              intervals[1] > intervals[0], "exponential backoff")
        async with lab.session.post(lab.origin + "/api/login", json={"password": lab.password}) as res:
            check(res.status == 403, "origin required")
        async with lab.session.post(lab.origin + "/api/login", headers=lab.headers,
                                    json={"password": secrets.token_urlsafe(12)}) as res:
            check(res.status == 401, "invalid password")
        await lab.login()
        await refuse("/ws/client", {ORIGIN_HEADER:"https://invalid.example"}, 403)
        await refuse("/ws/client", {}, 403)
        await refuse("/ws/host", {}, 401)
        check(not (await lab.connect())["online"], "initially offline")
        await lab.client.send_json({"type":"status"})
        check((await lab.get("error"))["code"] == "HOST_OFFLINE", "no offline queue")
        await lab.start()
        await lab.get("relay", lambda m: m["online"])
        await refuse("/ws/host", host_header, 409)
        async with lab.session.ws_connect(lab.ws + "/ws/client", headers=lab.headers) as second:
            await second.receive_json()
            await lab.status()
            await lab.client.send_str('{"type":"status","type":"status"}')
            check((await lab.get("error"))["code"] == "INVALID_REQUEST", "duplicate keys")
            # Replies are routed to the requester. A separate requester can still issue a command.
            await second.send_json({"type":"unknown"})
            check((await second.receive_json())["type"] == "error", "response isolation")
        async with lab.session.post(lab.origin + "/api/logout", headers=lab.headers) as res:
            check(res.status == 200, "logout")
        async with asyncio.timeout(5):
            while (frame := await lab.client.receive()).type == aiohttp.WSMsgType.TEXT:
                check(frame.json()["type"] == "status", "only queued snapshots")
        check(frame.type == aiohttp.WSMsgType.CLOSE and frame.data == 4001
              and not lab.relay.sessions, "logout disconnect")
        await refuse("/ws/client", lab.headers, 401)
        await lab.login()
        await lab.connect()
        # Force an expired deadline in the local clock without waiting for the production TTL.
        lab.relay.sessions[next(iter(lab.relay.sessions))] = time.monotonic() - 1
        async with asyncio.timeout(3):
            check((await lab.client.receive()).type == aiohttp.WSMsgType.CLOSE, "expired disconnect")
        async with lab.session.get(lab.origin + "/api/session") as res:
            check(res.status == 401, "expired cookie")
        for i in range(5):
            async with lab.session.post(lab.origin + "/api/login", headers=lab.headers,
                                        json={"password":secrets.token_urlsafe(12)}) as res:
                check(res.status == (401 if i < 4 else 429), "rate limit")
        check(not lab.rt.read_ledger()["runs"], "no side effects")
        evidence(host_denied=401, duplicate_host=409, origin_denied=403, anonymous_denied=401,
                 scrypt=True, cookie="Secure HttpOnly Strict", rate_limited=429, logout=True,
                 expired=True, routed=True, offline_queue=False, retry_seconds=intervals)


async def crash_host():
    """Dedicated child for M1-3. No production switch to simulate a crash."""
    root = Path(os.environ["M1_TEST_ROOT"]).resolve()
    check(root.parent == Path(tempfile.gettempdir()).resolve() and root.name.startswith("m1-3-"),
          "crash harness root")
    bridge = Bridge(Sandbox(root / "fixture"), os.environ["RELAY_URL"], os.environ["HOST_TOKEN"],
                    tls=ssl.create_default_context(cafile=str(root / "loopback.pem")))
    task = asyncio.create_task(bridge.serve())
    while not task.done():
        if (root / "crash").exists():
            os._exit(73)
        if (root / "finish").exists():
            await bridge.stop()
            break
        await asyncio.sleep(.05)
    await task


async def live_worker(lab, request):
    await lab.ack(request, "QUEUED")
    event = await lab.get("status", lambda m: m["runs"] and m["runs"][0]["req_id"] == request["req_id"]
                          and (m["runs"][0]["state"] == "EXECUTING" or m["runs"][0]["closed"]), 360)
    live = event["runs"][0]
    check(live["killable"] and live["state"] == "EXECUTING", "live agy")
    await lab.get("stream", lambda m: m["run_id"] == live["run_id"] and m["log_id"] == "agy"
                  and "agy · 已启动" in m["lines"], 120)
    check_version(lab.rt, live["run_id"])
    return live


async def case3(root):
    versions()
    async with Lab(root) as lab:
        await lab.login()
        await lab.start()
        await lab.connect()
        live = await live_worker(lab, STOP_REQ)
        rid = live["run_id"]
        r = lab.rt.read_ledger()["runs"][rid]
        check(r["codex"]["new"]["exit_code"] == 0 and r["worktree"]["git_worktree_add"]["exit_code"] == 0,
              "real Codex and Git before kill")
        await lab.ack(control("cleanup_orphan", live), "RUN_ACTIVE")
        await lab.ack(control("cleanup", live), "RUN_ACTIVE")
        await lab.ack(control("kill", live, True), "STALE_GENERATION")
        check(dispatch.process_alive(r["worker"]["pid"], r["worker"]["create_time"]), "stale kill ignored")
        await lab.ack(control("kill", live), "KILLED")
        await lab.get("status", lambda m: not m["busy"])
        r = lab.rt.read_ledger()["runs"][rid]
        check(r["closed"] and not r["accepted"] and r["outcome"] == "KILLED_BY_REQUEST"
              and not r["validation"] and "resume" not in r["codex"], "kill short circuit")
        check(lab.rt.verified_worktree(r).is_dir(), "kill preserves worktree")
        evidence(run_id=rid, codex_new=0, git_add=0, agy_initiated=True,
                 agy_exit=r["worker"]["exit_code"], taskkill=r["kill"]["result"]["taskkill_exit_code"],
                 outcome=r["outcome"], stale_kill_ignored=True, process_ids_exited=verify_processes(r))
        await lab.ack(control("cleanup", live), "CLEANED")
        await lab.stop()
        await lab.get("relay", lambda m: not m["online"])
        env = dict(dispatch.isolated_env(), M1_TEST_ROOT=str(root), HOST_TOKEN=lab.token, RELAY_URL=lab.url)
        with (root / "child.log").open("wb") as f:
            proc = subprocess.Popen([sys.executable, "-B", str(Path(__file__).resolve()), "--crash-host"],
                                    cwd=root, env=env, stdin=subprocess.DEVNULL, stdout=f, stderr=f,
                                    creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
        try:
            await lab.get("relay", lambda m: m["online"], 40)
            live = await live_worker(lab, {**STOP_REQ, "req_id": "crash"})
            rid = live["run_id"]
            (root / "crash").touch()
            check(await asyncio.to_thread(proc.wait, 15) == 73, "abrupt host exit")
            await lab.get("relay", lambda m: not m["online"])
            lab.rt = Sandbox(root / "fixture")
            stale = lab.rt.read_ledger()["runs"][rid]
            worker = stale["worker"]
            check(dispatch.process_alive(worker["pid"], worker["create_time"]), "surviving real worker")
            await lab.start()
            await lab.get("relay", lambda m: m["online"])
            status = await lab.get("status", lambda m: m["orphan"] is not None)
            check(status["blocked"] and status["orphan"]["run_id"] == rid, "blocked on startup")
            await lab.ack({**REQ, "req_id":"blocked"}, "BLOCKED_BY_ORPHAN")
            await lab.ack(control("cleanup_orphan", live, True), "STALE_GENERATION")
            await lab.ack(control("cleanup_orphan", live), "ORPHAN_CLEANED")
            await lab.get("status", lambda m: not m["blocked"] and not m["busy"])
            db = lab.rt.check_baseline()
            cleaned = db["runs"][rid]
            check(db["run_seq"] == 2 and not cleaned["accepted"] and cleaned["closed"]
                  and not cleaned["recovery"]["auto_resume_attempted"] and "resume" not in cleaned["codex"]
                  and not cleaned["validation"], "orphan isolation")
            kills = cleaned["orphan_cleanup"]["kills"]
            check(kills and all(k["killed"] for k in kills), "orphan terminated")
            check(lab.rt.verified_worktree(cleaned).is_dir(), "orphan cleanup preserves evidence")
            await lab.ack(control("cleanup", live), "CLEANED")
            check(not list(lab.rt.worktrees_dir.iterdir()), "worktrees empty")
            evidence(run_id=rid, generation=live["session_generation"], codex_new=cleaned["codex"]["new"]["exit_code"],
                     git_add=cleaned["worktree"]["git_worktree_add"]["exit_code"], host_crash=proc.returncode,
                     agy_exit=None, taskkill=[k["taskkill_exit_code"] for k in kills],
                     recovery=cleaned["outcome"], replay=False, worktrees=0, process_ids_exited=verify_processes(cleaned))
        finally:
            if proc.poll() is None:
                (root / "finish").touch()
                await asyncio.to_thread(proc.wait, 850)
            if proc.returncode == 73:
                rt = Sandbox(root / "fixture")
                for run in rt.read_ledger()["runs"].values():
                    if not run["closed"] and run["req_id"] == "crash":
                        await asyncio.to_thread(rt.cleanup_orphan,run["run_id"],run["session_generation"])


def event(text):
    data = {"event":"result", "result":{"status":"SUCCESS", "response":text}}
    return json.dumps(data, ensure_ascii=False).encode("utf-8") + b"\n"


def stage(rt, rid=SAMPLE_ID, *, proc=None):
    """Local records only for export/UI fixtures. Cases 1 & 3 never use this helper."""
    db = rt.check_baseline()
    wt = rt.worktrees_dir / rid
    rt._git("worktree", "add", "--detach", str(wt), db["baseline"]["commit"], check=True)
    db["run_seq"] += 1
    db["runs"][rid] = {
        "run_id":rid, "req_id":"fixture-" + str(db["run_seq"]), "session_generation":db["run_seq"],
        "worktree_path":str(wt), "closed":proc is None, "accepted":True if not proc else None,
        "state":"EXECUTING" if proc else "CLOSED", "outcome":"IN_PROGRESS" if proc else "ACCEPTED",
        "requirement":"将文件改成「本机验收完成」", "instruction":{"summary":"仅修改指定的文本并写入回执。"},
        "worker":{"pid":proc.pid,"create_time":dispatch.get_create_time(proc.pid)} if proc else {"exit_code":0},
        "reason_codes":[], "checks":{}, "worktree":{"head_equals_baseline":True},
        "final_report":"工作区检查通过。" if not proc else None
    }
    rt._write_ledger(db)
    folder = rt.run_dir(rid)
    folder.mkdir()
    (folder / "artifacts").mkdir()
    (folder / exports.LOGS["agy"]).write_bytes(event("本机日志 <b>纯文本</b>"))
    Image.new("RGB", (96, 64), "#007764").save(folder / "artifacts" / "sample.png")
    return folder


async def case4(root):
    if dispatch.IS_WINDOWS:
        from unittest.mock import patch
        simulated = [{"pid":200,"ppid":100,"name":"older"},
                     {"pid":300,"ppid":100,"name":"newer"},
                     {"pid":400,"ppid":300,"name":"older-than-parent"}]
        def identity(pid, ct=None):
            return {"alive":pid != 100, "create_time":{100:None,200:1,300:5,400:3}[pid]}
        with patch.object(dispatch,"list_processes",return_value=simulated), \
             patch.object(dispatch,"inspect_process",side_effect=identity):
            check([d["pid"] for d in dispatch.get_descendants(100,2)] == [300], "ancestor creation times")
        evidence(pid_reuse_regression=True)
    async with Lab(root, fixture_config=True) as lab:
        old = "run-20261230T010101-ffffff"
        prev = await asyncio.to_thread(stage, lab.rt, old)
        old_id, = exports.artifacts(prev)
        base = await asyncio.to_thread(stage, lab.rt)
        folder = base / "artifacts"
        for ext in ("jpg", "webp"):
            Image.new("RGB", (64, 32), "orange").save(folder / ("sample." + ext))
        (folder / "sample.png").write_bytes((folder / "sample.png").read_bytes() + b"trailing metadata")
        (folder / "truncated.png").write_bytes((folder / "sample.png").read_bytes()[:22])
        (folder / "wrong.jpg").write_bytes((folder / "sample.png").read_bytes())
        (folder / "notes.txt").write_text("local only", "utf-8")
        with (folder / "oversize.png").open("wb") as f:
            f.truncate(exports.MAX_IMAGE + 1)
        outside = root / "local-only.png"
        Image.new("RGB",(2,2)).save(outside)
        os.link(outside, folder / "linked.png")
        await lab.start()
        await lab.login()
        await lab.connect()
        snapshot = await lab.status()
        r, previous = snapshot["runs"]
        check(not previous["artifacts"] and len(r["artifacts"]) == 3, "image allowlist")
        mimes = set()
        for key in r["artifacts"]:
            await lab.client.send_json({"type":"artifact","run_id":SAMPLE_ID,"artifact_id":key})
            data = await lab.get("artifact")
            blob = base64.b64decode(data["data"],validate=True)
            check(b"trailing metadata" not in blob and "path" not in data and len(blob) <= exports.MAX_IMAGE,
                  "raster output")
            with Image.open(io.BytesIO(blob)) as img:
                check(Image.MIME[img.format] == data["mime"], "format matches MIME")
                img.verify()
            mimes.add(data["mime"])
        check(mimes == set(exports.MIME.values()), "three image types")
        cmds = [{"type":"artifact","run_id":rid,"artifact_id":old_id} for rid in (old,SAMPLE_ID)]
        log = {"type":"log","run_id":SAMPLE_ID,"log_id":"agy","lines":5}
        cmds += [{**log,"path":"sample.txt"},{**log,"log_id":"unknown"},{**log,"run_id":"local"},
                 {**log,"lines":101},{**log,"lines":True},{**log,"lines":0},
                 {**REQ,"project":"other"},{**REQ,"requirement":str(Path(tempfile.gettempdir()) / "target.txt")},
                 {**REQ,"validators":[]},{"type":"cleanup","run_id":SAMPLE_ID,"session_generation":2},
                 {**control("cleanup",r),"confirm":False}, {"type":"execute"}]
        for cmd in cmds:
            await lab.invalid(cmd)
        await lab.client.send_json(log)
        check("纯文本" in (await lab.get("log"))["text"], "allowed log id")
        # Content changes invalidate the original handle.
        png_id = exports.artifacts(base)
        (folder / "sample.png").unlink()
        gone, = set(png_id) - set(exports.artifacts(base))
        await lab.invalid({"type":"artifact","artifact_id":gone,"run_id":SAMPLE_ID})
        await lab.ack(control("cleanup", r), "CLEANED")
        check((lab.rt.worktrees_dir / old).exists(), "unrelated worktree preserved")
        await lab.ack(control("cleanup", previous), "CLEANED")
        check(outside.exists() and base.exists(), "only registered worktrees removed")
        for url in ("ws://host.example/ws/host","wss://host.example/ws/client","ws://127.0.0.1/ws/host"):
            try:
                relay_address(url, False)
            except ValueError:
                continue
            raise AssertionError("insecure address allowed")
        evidence(mimes=sorted(mimes), rejected_commands=len(cmds)+1, stale_image_rejected=True,
                 oversized_rejected=True, hardlink_rejected=True, preserved_evidence=True,
                 registered_worktrees_removed=2, insecure_addresses_rejected=3)


async def case5(root):
    # No real user credentials or environment values are printed or retained.
    marker = secrets.token_hex(6)
    long_key = secrets.token_urlsafe(36)
    env_name = "M1_REDACTION_SAMPLE"
    former = os.environ.get(env_name)
    os.environ[env_name] = marker
    try:
        async with Lab(root, fixture_config=True) as lab:
            base = await asyncio.to_thread(stage, lab.rt)
            path = base / exports.LOGS["agy"]
            samples = ["X-Host-Token: shortvalue", "Cookie: catharness=shortvalue", "token=shortvalue",
                       "api_key=shortvalue", long_key, "FAKE_SETTING=shortvalue", marker, lab.token]
            redact = exports.Redactor(lab.token)
            check(all(redact(s) == exports.HIDDEN for s in samples), "all sensitive samples")
            tail = exports.Tail(base,"agy",redact)
            prefix = event("好消息")
            split = prefix.index("好".encode()) + 1
            path.write_bytes(prefix[:split])
            check(tail.poll() == [], "partial UTF-8")
            with path.open("ab") as f:
                f.write(prefix[split:] + b"".join(map(event, samples)))
            rows = tail.poll()
            check(len(rows) == 1 + len(samples) and "好消息" in rows[0] and not tail.poll(),
                  "incremental poll")
            check(all(exports.HIDDEN in x for x in rows[1:]), "live event redaction")
            with path.open("ab") as f:
                f.write(b"x" * (exports.MAX_LINE * 5) + b"\n" + event("尾部正常")[:-1])
            check(not tail.poll() and tail.more and "尾部正常" in tail.poll(True)[0], "oversized event and EOF")
            with path.open("ab") as f:
                f.write(b"\n" + b"".join(map(event,samples)) + event("最后一行"))
            report = {"type":"item.completed","item":{"type":"agent_message","text":"Cookie: shortvalue"}}
            (base / exports.LOGS["summary"]).write_text(json.dumps(report),"utf-8")
            lab.rt._update_run(SAMPLE_ID,lambda r,db: r.update(final_report=marker,requirement="token=shortvalue"))
            await lab.start()
            await lab.login()
            await lab.connect()
            status = (await lab.status())["runs"][0]
            check(status["report"] == status["requirement"] == exports.HIDDEN, "snapshot redaction")
            for name in ("agy","summary"):
                await lab.client.send_json({"type":"log","run_id":SAMPLE_ID,"log_id":name,"lines":100})
                reply = await lab.get("log")
                text = reply["text"]
                check(exports.HIDDEN in text and len(text.encode()) <= exports.MAX_BYTES, "bounded export")
                if name == "agy":
                    check("最后一行" in text and text.count(exports.HIDDEN) == len(samples), "large log tail")
            check(all(s not in json.dumps(lab.seen, ensure_ascii=False) for s in [long_key, marker, lab.token, "shortvalue"]),
                  "no sensitive material")
            child_env = dispatch.isolated_env()
            check(env_name not in child_env and not child_env["GIT_ALLOW_PROTOCOL"], "isolated child environment")
            check(exports.log_text(base,"agy",1,redact).endswith("最后一行"), "line cap")
            evidence(redacted=len(samples), split_utf8=True, oversized_skipped=True,
                     stream=True, log=True, status=True, last_line=True, raw_secrets_returned=0)
    finally:
        if former is None:
            os.environ.pop(env_name, None)
        else:
            os.environ[env_name] = former


async def case6(root):
    """Browser UI on an ephemeral loopback origin, with its own disposable profile."""
    from playwright.async_api import async_playwright
    chrome = next((str(p) for p in (
        Path(os.environ.get("ProgramFiles", "")) / "Google/Chrome/Application/chrome.exe",
        Path(os.environ.get("ProgramFiles(x86)", "")) / "Microsoft/Edge/Application/msedge.exe",
    ) if p.is_file()), None)
    async with Lab(root, http=True) as lab, async_playwright() as pw:
        browser = await pw.chromium.launch(executable_path=chrome, headless=True,
                                           args=["--disable-background-networking"], chromium_sandbox=True)
        errors = []
        probe = subprocess.Popen([sys.executable, "-I", "-c", "import time; time.sleep(300)"], cwd=root,
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                 env=dispatch.isolated_env(),
                                 creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
        try:
            await asyncio.to_thread(stage, lab.rt, proc=probe)
            page = await browser.new_page(viewport={"width":375,"height":812}, is_mobile=True, has_touch=True,
                                          locale="zh-CN", service_workers="block")
            page.on("pageerror",lambda e: errors.append(type(e).__name__))
            page.on("console",lambda m: errors.append("CSP") if "Content Security Policy" in m.text else None)
            page.set_default_timeout(15000)
            await page.goto(lab.origin)
            await page.locator("#password").fill(lab.password)
            await page.click("#signIn")
            await page.wait_for_selector("#connection:text-is('主机离线')")
            check(not await page.evaluate("document.cookie"), "HttpOnly cookie")
            await lab.start()
            await page.wait_for_selector("#connection:text-is('已阻塞')")
            await page.wait_for_selector("#block")
            await page.screenshot(path=root / "orphan.png")
            await page.click("#clearOrphan")
            await page.click("#cancel")
            check(probe.poll() is None, "cancel cleanup")
            await page.click("#clearOrphan")
            await page.click("#remove")
            await page.wait_for_selector("#connection:text-is('空闲')")
            check(probe.poll() is not None, "explicit cleanup")
            await page.click("#logs button")
            await page.wait_for_selector("#logText:visible")
            check("<b>纯文本</b>" in await page.inner_text("#logText")
                  and await page.locator("#logText b").count() == 0, "literal log text")
            await page.click("#closePreview")
            await page.click("#images button")
            await page.wait_for_selector("#image:visible")
            check(await page.locator("#image").evaluate("async img => { await img.decode(); return img.naturalWidth }")
                  == 96, "decoded preview")
            await page.click("#closePreview")
            await page.click("#cleanup")
            await page.click("#remove")
            await page.wait_for_selector("#worktree:text-is('已清理')")
            await page.click("#newSession")
            await page.click("#example")
            check(await page.is_enabled("#submitTask"), "new session")
            await page.click("#submitTask")
            await page.wait_for_selector("#connection:text-is('执行中')")
            await page.wait_for_selector("#generation:text-is('第 2 轮')",timeout=45000)
            await page.wait_for_selector("#kill:enabled", timeout=60000)
            await page.click("#progressTitle")
            check(await page.locator("#steps").is_visible(), "expand progress")
            await page.screenshot(path=root / "running.png")
            await page.wait_for_selector("#connection:text-is('空闲')",timeout=850000)
            r = list(lab.rt.read_ledger()["runs"].values())[-1]
            evidence(browser=browser.version, run_id=r["run_id"], outcome=r["outcome"], reasons=r["reason_codes"])
            check(r["accepted"] and await page.inner_text("#accepted") == "通过", "browser real loop")
            check_version(lab.rt,r["run_id"])
            check(await page.locator("#stream .agy").count() > 0, "rendered agy events")
            check(await page.inner_text("#report") not in ("",exports.HIDDEN), "readable summary")
            for width in (320,375,430,1100):
                await page.set_viewport_size({"width":width,"height":812})
                check(await page.evaluate("document.documentElement.scrollWidth <= window.innerWidth"), "layout overflow")
                if width in (375,1100):
                    await page.screenshot(path=root / f"console-{width}.png", full_page=True)
            await page.set_viewport_size({"width":375,"height":812})
            await page.click("[data-tab=history]")
            await page.click("#runs button:last-child")
            check(await page.inner_text("#runID") == SAMPLE_ID, "history navigation")
            await page.click("#current")
            await page.reload()
            await page.wait_for_selector("#connection:text-is('空闲')")
            await page.click("#progressTitle")
            check("DONE" in await page.inner_text("#steps"), "progress after reload")
            await page.click("#cleanup")
            await page.click("#remove")
            await page.wait_for_selector("#worktree:text-is('已清理')")
            check(await page.evaluate("localStorage.length === 0 && sessionStorage.length === 0"), "no web storage")
            await page.click("#signOut")
            await page.wait_for_selector("#gateMessage:text-is('已退出登录。')")
            check(not lab.relay.sessions and not errors, "browser logout and CSP")
            check(not list(lab.rt.worktrees_dir.iterdir()), "browser worktrees cleaned")
            evidence(layouts=[320,375,430,1100], literal_text=True, image_preview=True, orphan_dialog=True,
                     csp_errors=0, page_errors=0, history=True, logout=True, worktrees=0,
                     process_ids_exited=verify_processes(r), agy_exit=r["worker"]["exit_code"],
                     codex_new=r["codex"]["new"]["exit_code"], codex_resume=r["codex"]["resume"]["exit_code"])
        finally:
            if probe.poll() is None:
                dispatch.kill_process_tree(probe.pid,dispatch.get_create_time(probe.pid))
            probe.wait(timeout=15)
            await browser.close()


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--case", type=int, choices=range(1, 7))
    parser.add_argument("--crash-host", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.crash_host:
        await crash_host()
        return
    for number in [args.case] if args.case else range(1, 7):
        root = Path(tempfile.mkdtemp(prefix=f"m1-{number}-")).resolve()
        t = time.monotonic()
        evidence(case=number, evidence_dir=root.name, started=runtime.now_iso())
        await globals()[f"case{number}"](root)
        evidence(case=number, elapsed=round(time.monotonic() - t, 2), result="PASS")


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    asyncio.run(main())
