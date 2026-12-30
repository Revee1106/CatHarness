"""M1 deployment contracts and Windows batch smoke test. No worker requests."""
from __future__ import annotations

import ast
import asyncio
import configparser
import contextlib
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import aiohttp
from aiohttp import web

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from cloud import relay_server
from host import config as host_config
from host import dispatch
from host.bridge import Bridge

LOOP = "127.0.0.1"
DOMAIN = "YOUR_DOMAIN"
HEADER = "X-Host-Token"
ENV_FILE = "cloud/.env.example"
GUIDE = "docs/M1_CLOUD_DEPLOY.md"
BAT = "host/start_host.bat"
DEPLOY = "cloud/deploy/"


def read(path):
    return (ROOT / path).read_text(encoding="utf-8")


def check(ok, label):
    # Never include an unexpected value, environment, subprocess output or response.
    if not ok:
        raise AssertionError(label)


def assignments(text):
    result = {}
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        key, sep, value = line.partition("=")
        check(sep and key not in result and re.fullmatch("[A-Z_]+", key), "invalid or duplicate env key")
        result[key] = value
    return result


def source_env(tree):
    required, defaults = set(), {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Subscript) and ast.unparse(node.value) == "os.environ":
            required.add(ast.literal_eval(node.slice))
        if isinstance(node, ast.Call) and ast.unparse(node.func) in {"os.getenv", "os.environ.get"}:
            default = ast.literal_eval(node.args[1]) if len(node.args) > 1 else None
            defaults[ast.literal_eval(node.args[0])] = default
    return required, defaults


def call_options(tree, function):
    call, = (n for n in ast.walk(tree) if isinstance(n, ast.Call) and ast.unparse(n.func) == function)
    return {kw.arg: ast.unparse(kw.value) for kw in call.keywords}


def directives(path):
    return "\n".join(line.partition("#")[0].strip() for line in read(path).splitlines())


class Deployment(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.guide = read(GUIDE)
        cls.relay = ast.parse(read("cloud/relay_server.py"))
        cls.bridge = ast.parse(read("host/bridge.py"))

    def test_environment(self):
        required, defaults = source_env(self.relay)
        check(required == {"HOST_TOKEN", "PASSWORD_HASH", "ALLOWED_ORIGINS"}, "relay required keys")
        check(defaults == {"PORT": "8765", "SESSION_TTL_SECONDS": "3600", "M1_LOOPBACK": None},
              "relay defaults")
        check((ROOT / ENV_FILE).is_file(), "missing cloud/.env.example")
        example = assignments(read(ENV_FILE))
        ini, = re.findall(r"```ini\n(.*?)```", self.guide, re.S)
        check(example == assignments(ini), "guide and env template differ")
        check(set(example) == required | {"PORT", "SESSION_TTL_SECONDS"}, "production env keys")
        for key in ("PORT", "SESSION_TTL_SECONDS"):
            check(example[key] == defaults[key], f"{key} differs from relay default")
        check(example["HOST_TOKEN"] == "CHANGE_ME_HOST_TOKEN" and
              example["PASSWORD_HASH"] == "CHANGE_ME_PASSWORD_HASH", "credential placeholders")
        check(example["ALLOWED_ORIGINS"] == f"https://{DOMAIN}", "production origin")
        check(all(relay_server.is_placeholder(example[key]) for key in ("HOST_TOKEN", "PASSWORD_HASH", "ALLOWED_ORIGINS")),
              "cloud template placeholders")
        check("cloud/.env" in self.guide and "系统环境变量优先" in self.guide, "cloud local env precedence documented")
        check("../" + ENV_FILE in self.guide and "M1_LOOPBACK=1" in self.guide, "env guide")
        required, defaults = source_env(self.bridge)
        check(required == {"RELAY_URL", "HOST_TOKEN"} and defaults == {"M1_LOOPBACK": None}, "bridge env")
        check(set(re.findall(r"(?im)^if not defined (\w+)", read(BAT))) == required, "batch env guards")
        check("tempfile.gettempdir()" in ast.unparse(self.bridge)
              and r"%TEMP%\catharness-m1" in self.guide, "temporary sandbox location")
        check(set(re.findall(r"(?m)^\$env:(\w+)\s*=", self.guide)) == required, "PowerShell env keys")
        check(re.search(r"(?m)^\$env:HOST_TOKEN = Read-Host .+ -MaskInput$", self.guide), "masked input")
        check(f"$env:RELAY_URL = 'wss://{DOMAIN}/ws/host'" in self.guide, "host endpoint")
        check(r".\host\start_host.bat" in self.guide and r".venv\Scripts\python.exe" in read(BAT),
              "Windows launcher paths")
        host_example = assignments(read("host/host.env.example"))
        check(host_example == {"RELAY_URL": f"wss://{DOMAIN}/ws/host", "HOST_TOKEN": "CHANGE_ME_HOST_TOKEN"},
              "host env template")
        check(all(relay_server.is_placeholder(value) for value in host_example.values()), "host template placeholders")
        workers = json.loads(read("host/workers.example.json"))
        check(all(relay_server.is_placeholder(workers["executor"][key]) for key in ("model", "model_group"))
              and relay_server.is_placeholder(workers["locked_on"]), "worker template placeholders")

    def test_service(self):
        name = "catharness-relay.service"
        unit = configparser.ConfigParser(interpolation=None)
        unit.optionxform = str
        unit.read_string(read(DEPLOY + name))
        service = unit["Service"]
        check(service["WorkingDirectory"] == "/opt/catharness/cloud", "service directory")
        check(service["EnvironmentFile"] == "/etc/catharness/relay.env" and "Environment" not in service,
              "service environment")
        check(service["ExecStart"].split() == ["/opt/catharness/.venv/bin/python", "-B", "-I",
                                              "/opt/catharness/cloud/relay_server.py"], "service command")
        check(service["User"] == service["Group"] == "catharness", "service identity")
        for item in (service["WorkingDirectory"], service["EnvironmentFile"], "cloud/relay_server.py",
                     ".venv/bin/python", "../" + DEPLOY + name, "/etc/systemd/system/" + name):
            check(item in self.guide, "service paths in deployment guide")

    def test_proxies(self):
        options = call_options(self.relay, "web.run_app")
        check(options["host"] == repr(LOOP) and options["port"] == "int(os.getenv('PORT', '8765'))",
              "relay listener")
        upstream = f"{LOOP}:8765"
        check(upstream in self.guide, "documented upstream")
        caddy = directives(DEPLOY + "Caddyfile")
        nginx = directives(DEPLOY + "nginx.conf.example")
        check(re.findall(r"(?m)^(\S+) \{$", caddy) == [DOMAIN], "Caddy site")
        check(re.findall(r"(?m)^reverse_proxy\s+(.+)$", caddy) == [upstream], "Caddy upstream")
        check(re.findall(r"(?m)^server_name\s+(.+);$", nginx) == [DOMAIN, DOMAIN], "nginx sites")
        check(re.findall(r"(?m)^proxy_pass\s+(.+);$", nginx) == ["http://" + upstream], "nginx upstream")
        for line in ("listen 443 ssl;", "location / {", "proxy_http_version 1.1;",
                     "map $http_upgrade $catharness_connection {", "default upgrade;",
                     "'' close;", f"return 308 https://{DOMAIN}$uri;"):
            check(any(s.split() == line.split() for s in nginx.splitlines()), "nginx TLS or WebSocket routing")
        for cert in ("fullchain.pem", "privkey.pem"):
            check(f"/etc/letsencrypt/live/{DOMAIN}/{cert};" in nginx, "nginx certificate paths")
        # Both proxies forward request headers and Set-Cookie by default.
        check(all(line in {DOMAIN + " {", "}", "reverse_proxy " + upstream}
                  or line.startswith("header Strict-Transport-Security ")
                  for line in caddy.splitlines() if line),
              "Caddy must preserve headers and paths")
        headers = re.findall(r"(?i)\bproxy_set_header\s+([^;]+);", nginx)
        check(sorted(shlex.split(h) for h in headers) == [
            ["Connection", "$catharness_connection"], ["Host", "$host"], ["Upgrade", "$http_upgrade"],
        ], "nginx may only set Host and WebSocket upgrade headers")
        check(not re.search(r"(?i)\b(?:proxy_(?:pass_request_headers|hide_header|cookie_\w+)|rewrite)\b", nginx),
              "nginx must preserve headers and paths")
        for name in ("Caddyfile", "nginx.conf.example"):
            check("../" + DEPLOY + name in self.guide, "proxy template link")

    def test_auth_and_cookie(self):
        relay, bridge = ast.unparse(self.relay), ast.unparse(self.bridge)
        check(call_options(self.bridge, "client.ws_connect")["headers"] == "{'X-Host-Token': self.token}",
              "host handshake header")
        check(f"request.headers.getall('{HEADER}', [])" in relay, "relay host header")
        for source in (relay, bridge):
            check("os.getenv('M1_LOOPBACK') == '1'" in source, "explicit loopback flag")
        check("web.get('/ws/host', relay.host_socket)" in relay and "u.path != '/ws/host'" in bridge,
              "host socket path")
        check("web.get('/ws/client', relay.client_socket)" in relay
              and "sid = request.cookies.get(COOKIE)" in relay, "browser socket cookie")
        check("COOKIE = 'catharness'" in relay and "response.set_cookie(COOKIE, sid," in relay
              and "response.del_cookie(COOKIE, path='/')" in relay,
              "session cookie name")
        check(call_options(self.relay, "response.set_cookie") == {
            "httponly": "True", "secure": "not self.cfg.local", "samesite": "'Strict'",
            "path": "'/'", "max_age": "self.cfg.ttl",
        }, "session cookie attributes")
        lines = self.guide.splitlines()
        check(any(all(h in line for h in ("Origin", HEADER, "Cookie", "Set-Cookie")) for line in lines),
              "proxy forwarding documentation")
        auth = next((line for line in lines if "`/ws/client`" in line), "")
        check("`/ws/host`" in auth and HEADER in auth and "Cookie `catharness`" in auth, "documented socket auth")
        policy = next((s for s in auth.split("。") if "HttpOnly" in s), "")
        for item in ("HttpOnly", "Secure", "SameSite=Strict", "Path=/", "Max-Age=SESSION_TTL_SECONDS"):
            check(f"`{item}`" in policy, f"missing production cookie documentation for {item}")
        check(any("M1_LOOPBACK=1" in s and "省略 `Secure`" in s for s in auth.split("。")),
              "documented loopback cookie exception")

    def test_no_embedded_credentials(self):
        forbidden = re.compile(r"(?i)\bauthor[i]zation\b|\bbe[a]rer\b")
        secret = re.compile(
            r"(?i)-----BEGIN (?:[A-Z ]+)?PRIVATE KEY-----|scrypt\$\d+\$\d+\$\d+\$[a-f0-9]{32}\$"
            r"|(?:https?|wss?)://[^/\s]+@|(?:sk-|gh[pousr]_|github_pat_|AKIA)[\w-]{16,}"
            r"""|(?:token|password(?:_hash)?|passwd|secret|api[_-]?key)["']?\s*[:=]\s*"""
            r"""(?:["'][^"'\r\n]+["']|[\w+/.$-]{12,})"""
        )
        suffixes = {".py", ".bat", ".md", ".json", ".example", ".service", ".html", ".txt", ".js", ".css"}
        for folder in ("cloud", "host", "tests", "docs"):
            for path in (ROOT / folder).rglob("*"):
                if not path.is_file() or (path.suffix not in suffixes and path.name != "Caddyfile"):
                    continue
                if path.name in {".env", "host.env", "workers.local.json", "workers.json"}:
                    continue
                text = read(path.relative_to(ROOT))
                check(not forbidden.search(text), "disallowed authentication literal in " + path.name)
                scanned = re.sub(r"(?i)(?:CHANGE_ME|YOUR_)[A-Z0-9_]*", "PLACEHOLDER", text)
                if path.name in {"bridge.py", "config.py", "relay_server.py", "start_host.bat", "M1_CLOUD_DEPLOY.md",
                                  ".env.example", "host.env.example", "workers.example.json"} or path.parent == ROOT / DEPLOY:
                    check(not secret.search(scanned), "possible hardcoded credential in " + path.name)
        check(not re.search(r"(?im)^\s*set\s+\"?(?:HOST_TOKEN|RELAY_URL|M1_LOOPBACK)=", read(BAT)),
              "batch must inherit settings")


def minimal_env(**extra):
    env = {key: os.environ[key] for key in ("SystemRoot", "PATH", "TEMP", "TMP") if key in os.environ}
    env.update(extra)
    return env


class Configuration(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.password_hash = relay_server.password_hash("local-test-password-123")

    def test_cloud_env_precedence(self):
        token_env = secrets.token_urlsafe(32)
        token_file = secrets.token_urlsafe(32)
        with tempfile.TemporaryDirectory(prefix="m1-config-") as tmp:
            env_path = Path(tmp) / "cloud.env"
            env_path.write_text(
                "# local cloud settings\n"
                f"HOST_TOKEN={token_file}\n"
                f"PASSWORD_HASH={self.password_hash}\n"
                "ALLOWED_ORIGINS=https://file.invalid\n"
                "SESSION_TTL_SECONDS=321\n"
                "PORT=9999\n"
                "UNRELATED=ignored\n",
                encoding="utf-8")
            with patch.object(relay_server, "ENV_FILE", env_path):
                with patch.dict(os.environ, {"HOST_TOKEN": token_env, "ALLOWED_ORIGINS": "https://env.invalid"}, clear=True):
                    relay_server.load_local_env()
                    cfg = relay_server.Config.env()
                    check(cfg.host_token == token_env and cfg.origins == frozenset({"https://env.invalid"}),
                          "process environment must override cloud/.env")
                    check(cfg.ttl == 321 and cfg.local is False, "cloud/.env defaults loaded")
                    check(os.environ["PASSWORD_HASH"] == self.password_hash and "UNRELATED" not in os.environ,
                          "cloud local env loading")
                with patch.dict(os.environ, {}, clear=True):
                    relay_server.load_local_env()
                    cfg = relay_server.Config.env()
                    check(cfg.host_token == token_file and cfg.origins == frozenset({"https://file.invalid"}),
                          "cloud/.env fallback")
                    check(cfg.ttl == 321 and cfg.local is False and cfg.password_hash == self.password_hash,
                          "cloud file defaults")

    def test_cloud_placeholder_and_missing_refusal(self):
        valid = {
            "HOST_TOKEN": secrets.token_urlsafe(32),
            "PASSWORD_HASH": self.password_hash,
            "ALLOWED_ORIGINS": "https://file.invalid",
        }
        placeholders = {
            "HOST_TOKEN": "CHANGE_ME_HOST_TOKEN",
            "PASSWORD_HASH": "CHANGE_ME_PASSWORD_HASH",
            "ALLOWED_ORIGINS": f"https://{DOMAIN}",
        }
        with tempfile.TemporaryDirectory(prefix="m1-config-") as tmp:
            env_path = Path(tmp) / "cloud.env"
            for key, value in placeholders.items():
                data = valid | {key: value}
                env_path.write_text("".join(f"{name}={item}\n" for name, item in data.items()), encoding="utf-8")
                with patch.object(relay_server, "ENV_FILE", env_path), patch.dict(os.environ, {}, clear=True):
                    relay_server.load_local_env()
                    with self.assertRaises(ValueError) as caught:
                        relay_server.Config.env()
                    message = str(caught.exception)
                    check(key in message and "placeholder" in message.lower(), "cloud placeholder guard " + key)
                    check(value not in message, "placeholder error echoes value")
            script = Path(tmp) / "relay_server.py"
            shutil.copyfile(ROOT / "cloud/relay_server.py", script)
            for extra, expected, hidden in (
                    ({}, "HOST_TOKEN", None),
                    (placeholders, "HOST_TOKEN", "CHANGE_ME_HOST_TOKEN"),
                    ({"HOST_TOKEN": valid["HOST_TOKEN"]}, "PASSWORD_HASH", None)):
                result = subprocess.run([sys.executable, "-B", str(script)], cwd=tmp, env=minimal_env(**extra),
                                        capture_output=True, timeout=20)
                err = result.stderr.decode("utf-8", "replace")
                check(result.returncode == 2 and "Relay startup refused" in err and expected in err,
                      "cloud startup refusal " + expected)
                check(result.stdout == b"", "cloud refusal stdout")
                if hidden:
                    check(hidden.encode() not in result.stderr, "cloud refusal echoes configured value")

    def test_host_env_precedence_and_guards(self):
        valid_token = secrets.token_urlsafe(32)
        env_token = secrets.token_urlsafe(16)
        file_token = secrets.token_urlsafe(16)
        with tempfile.TemporaryDirectory(prefix="m1-config-") as tmp:
            env_path = Path(tmp) / "host.env"
            env_path.write_text(
                "# local host settings\n"
                "export RELAY_URL='wss://file.invalid/ws/host'\n"
                f'HOST_TOKEN="{file_token}"\n'
                "M1_LOOPBACK=1\n"
                "CATHARNESS_WORKERS_PATH=workers.local.json\n"
                "UNRELATED=ignored\n",
                encoding="utf-8")
            with patch.dict(os.environ, {"RELAY_URL": "wss://env.invalid/ws/host", "HOST_TOKEN": env_token}, clear=True):
                host_config.load_host_env(path=env_path)
                check(os.environ["RELAY_URL"] == "wss://env.invalid/ws/host"
                      and os.environ["HOST_TOKEN"] == env_token, "process environment must override host.env")
                check(os.environ["M1_LOOPBACK"] == "1"
                      and os.environ["CATHARNESS_WORKERS_PATH"] == "workers.local.json"
                      and "UNRELATED" not in os.environ, "host.env loading")
                host_config.require_host_settings()
            with patch.dict(os.environ, {}, clear=True):
                host_config.load_host_env(path=env_path)
                check(os.environ["RELAY_URL"] == "wss://file.invalid/ws/host"
                      and os.environ["HOST_TOKEN"] == file_token, "host.env fallback")
                host_config.require_host_settings()
            for values, names in (({}, ("RELAY_URL", "HOST_TOKEN")),
                                  ({"RELAY_URL": f"wss://{DOMAIN}/ws/host", "HOST_TOKEN": "CHANGE_ME_HOST_TOKEN"},
                                   ("RELAY_URL", "HOST_TOKEN"))):
                with patch.dict(os.environ, values, clear=True):
                    with self.assertRaises(host_config.ConfigurationError) as caught:
                        host_config.require_host_settings()
                    message = str(caught.exception)
                    check(all(name in message for name in names), "host guard names")
                    check(("missing" if not values else "placeholder") in message.lower(), "host guard reason")
            with self.assertRaises(ValueError) as caught:
                Bridge(None, f"wss://{DOMAIN}/ws/host", valid_token, local=False)
            check("RELAY_URL" in str(caught.exception) and "placeholder" in str(caught.exception).lower(),
                  "bridge relay placeholder refusal")
            with self.assertRaises(ValueError) as caught:
                Bridge(None, "wss://relay.invalid/ws/host", "CHANGE_ME_HOST_TOKEN", local=False)
            check("HOST_TOKEN" in str(caught.exception) and "placeholder" in str(caught.exception).lower(),
                  "bridge token placeholder refusal")

    def test_worker_config_resolution(self):
        with tempfile.TemporaryDirectory(prefix="m1-config-") as tmp:
            host_dir = Path(tmp) / "host"
            host_dir.mkdir()
            local = host_dir / "workers.local.json"
            custom = Path(tmp) / "workers.custom.json"
            local.write_text(fixture_workers_text(), encoding="utf-8")
            custom.write_text(fixture_workers_text(), encoding="utf-8")
            with patch.dict(os.environ, {}, clear=True):
                check(host_config.resolve_workers_path(host_dir) == local, "default local worker config")
            with patch.dict(os.environ, {host_config.WORKERS_ENV: str(custom)}, clear=True):
                resolved = host_config.resolve_workers_path(host_dir)
                check(resolved == custom.resolve(), "environment worker config override")
                data = host_config.load_workers_config(resolved)
                check(data["executor"]["model"] == "fixture-agy-model"
                      and data["executor"]["model_group"] == "fixture-agy-model-group", "fixture worker config")
            env_path = host_dir / "host.env"
            env_path.write_text("CATHARNESS_WORKERS_PATH=workers.local.json\n", encoding="utf-8")
            with patch.dict(os.environ, {}, clear=True):
                host_config.load_host_env(path=env_path)
                check(host_config.resolve_workers_path(host_dir) == local.resolve(), "host.env worker config path")
            with patch.dict(os.environ, {host_config.WORKERS_ENV: "YOUR_WORKERS_JSON_PATH"}, clear=True):
                with self.assertRaises(host_config.ConfigurationError) as caught:
                    host_config.resolve_workers_path(host_dir)
                check(host_config.WORKERS_ENV in str(caught.exception)
                      and "placeholder" in str(caught.exception).lower(), "worker path placeholder refusal")
            local.unlink()
            with patch.dict(os.environ, {}, clear=True):
                with self.assertRaises(host_config.ConfigurationError) as caught:
                    host_config.resolve_workers_path(host_dir)
                check("missing worker configuration" in str(caught.exception), "missing worker config refusal")
            with self.assertRaises(host_config.ConfigurationError) as caught:
                host_config.load_workers_config(ROOT / "host" / "workers.example.json")
            check("placeholder" in str(caught.exception).lower() and "executor.model" in str(caught.exception),
                  "worker config template placeholder refusal")

    def test_child_environment_isolation(self):
        blocked = ("HOST_TOKEN", "CATHARNESS_OPERATOR_TOKEN", "CATHARNESS_WORKERS_PATH", "CATHARNESS_UNRELATED_TEST",
                   "M1_LOOPBACK", "PASSWORD_HASH", "ALLOWED_ORIGINS", "RELAY_URL", "SESSION_TTL_SECONDS")
        proxies = {
            "HTTP_PROXY": "http://127.0.0.1:18080",
            "HTTPS_PROXY": "http://127.0.0.1:18443",
            "ALL_PROXY": "socks5://127.0.0.1:18081",
            "NO_PROXY": "localhost,.synthetic.invalid",
        }
        synthetic_values = {key: secrets.token_urlsafe(24) for key in (
            "HOST_TOKEN", "CATHARNESS_OPERATOR_TOKEN", "CATHARNESS_WORKERS_PATH", "CATHARNESS_UNRELATED_TEST",
            "PASSWORD_HASH", "ALLOWED_ORIGINS", "RELAY_URL", "SESSION_TTL_SECONDS", "GIT_CONFIG_GLOBAL")}
        samples = {
            **synthetic_values,
            "M1_LOOPBACK": "1",
            "KEEP_ME": "keep-this-value",
        } | proxies
        with patch.dict(os.environ, samples, clear=False):
            for child in (dispatch.isolated_env(), dispatch.isolated_env(dict(samples))):
                check(all(key not in child for key in blocked), "platform environment removed")
                check(all(child[key] == value for key, value in proxies.items()), "proxy environment retained")
                check(child["KEEP_ME"] == "keep-this-value", "ordinary environment retained")
                check(child["AGY_CLI_DISABLE_AUTO_UPDATE"] == "1" and child["GIT_TERMINAL_PROMPT"] == "0",
                      "child safety flags")
                check(child["GIT_CONFIG_GLOBAL"] == os.devnull, "Git global config disabled")
        names = ("HOST_TOKEN", "CATHARNESS_OPERATOR_TOKEN", "CATHARNESS_WORKERS_PATH", "HTTP_PROXY",
                 "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY", "KEEP_ME")
        probe = "import os; print(','.join(sorted(k for k in %r if k in os.environ)))" % (names,)
        result = dispatch.run_to_files([sys.executable, "-I", "-S", "-c", probe], env=minimal_env(**samples),
                                       text=True, timeout=20)
        check(result.returncode == 0, "child probe exit")
        present = set(filter(None, result.stdout.strip().split(",")))
        check(not (present & {"HOST_TOKEN", "CATHARNESS_OPERATOR_TOKEN", "CATHARNESS_WORKERS_PATH"}),
              "subprocess did not inherit platform credentials")
        check({"HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY", "KEEP_ME"} <= present,
              "subprocess retained proxy and ordinary settings")
        check(not any(value in result.stdout + result.stderr for value in samples.values()), "subprocess echoed samples")


def fixture_workers_text():
    return re.sub(r"(?i)YOUR_[A-Z0-9_]+", lambda m: "fixture-" + m.group(0)[5:].lower().replace("_", "-"),
                  read("host/workers.example.json"))


def stage_host(root):
    """Copy only the launcher and runtime. Keep the caller, code and state separate."""
    project = root / "项目 & host (!)"
    (project / "host").mkdir(parents=True)
    for name in ("start_host.bat", "bridge.py", "config.py", "dispatch.py", "exports.py",
                 "runtime.py", "sandbox.py"):
        shutil.copyfile(ROOT / "host" / name, project / "host" / name)
    (project / "host" / "workers.local.json").write_text(fixture_workers_text(), encoding="utf-8")
    git = shutil.which("git.exe")
    check(git, "Git for Windows required")
    system = Path(os.environ["SystemRoot"])
    env = {
        "SystemRoot": str(system), "ComSpec": str(system / "System32/cmd.exe"),
        "PATH": os.pathsep.join(map(str, (Path(git).parent, system / "System32", system))),
        "HOME": str(root), "USERPROFILE": str(root), "PYTHONNOUSERSITE": "1",
        "TEMP": str(root), "TMP": str(root), "TMPDIR": str(root),
        "LAUNCHER": str(project / BAT),
    }
    return project, env


def stage_interpreter(project):
    # Use the real venv launcher and packages without copying worker binaries or making junctions.
    source, target = ROOT / ".venv", project / ".venv"
    (target / "Scripts").mkdir(parents=True)
    (target / "Lib/site-packages").mkdir(parents=True)
    for name in ("pyvenv.cfg", "Scripts/python.exe"):
        shutil.copyfile(source / name, target / name)
    (target / "Lib/site-packages/dependencies.pth").write_text(
        str(source / "Lib/site-packages") + "\n", encoding="utf-8")


@contextlib.contextmanager
def batch(root, env):
    hidden = subprocess.STARTUPINFO(dwFlags=subprocess.STARTF_USESHOWWINDOW, wShowWindow=subprocess.SW_HIDE)
    with subprocess.Popen('cmd.exe /d /v:off /s /c ""%LAUNCHER%""', executable=env["ComSpec"],
                          env=env, cwd=root, creationflags=subprocess.CREATE_NEW_CONSOLE, startupinfo=hidden,
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
        started = dispatch.get_create_time(proc.pid)
        try:
            yield proc, started
            check(proc.poll() is not None, "batch did not exit")
            deadline = time.monotonic() + 3
            while dispatch.get_descendants(proc.pid, started):
                check(time.monotonic() < deadline, "batch left a live descendant")
                time.sleep(0.05)
        finally:
            # Force cleanup is only a fallback. The successful path requires a normal exit.
            if proc.poll() is None:
                dispatch.kill_process_tree(proc.pid, started)
            for child in dispatch.get_descendants(proc.pid, started):
                dispatch.kill_process_tree(child["pid"], child["create_time"])


# Never attach the test runner itself to another console. The helper checks membership
# before delivering Ctrl+C to the hidden console created exclusively for this batch.
INTERRUPT = """
import ctypes, os, sys
k = ctypes.windll.kernel32
k.FreeConsole()
target, *children = map(int, sys.argv[1:])
if not k.AttachConsole(target):
    sys.exit(1)
ids = (ctypes.c_ulong * 32)()
n = k.GetConsoleProcessList(ids, len(ids))
if not 1 <= n <= len(ids) or target not in ids[:n] or set(ids[:n]) - {os.getpid(), target, *children}:
    sys.exit(2)
if not k.SetConsoleCtrlHandler(None, True) or not k.GenerateConsoleCtrlEvent(0, 0):
    sys.exit(3)
"""


def stop_batch(proc, started, root, env, token):
    children = dispatch.get_descendants(proc.pid, started)
    check(any(c["name"].lower() == "python.exe" for c in children), "no live bridge process")
    check(not any(c["name"].lower() == "agy.exe" for c in children), "unexpected worker")
    check(dispatch.process_alive(proc.pid, started), "batch exited prematurely")
    result = subprocess.run([sys.executable, "-I", "-S", "-c", INTERRUPT, str(proc.pid),
                             *(str(c["pid"]) for c in children)], cwd=root, env={"SystemRoot": env["SystemRoot"]},
                            creationflags=subprocess.CREATE_NO_WINDOW, capture_output=True, timeout=5)
    check(result.returncode == 0, "could not interrupt isolated console")
    # Let cmd finish the batch and propagate Python's exit code if it prompts.
    out, err = proc.communicate(b"N\r\n", timeout=10)
    check(proc.returncode == 0, "batch failed to exit normally")
    check(token.encode() not in out + err, "credential in launcher output")
    deadline = time.monotonic() + 3
    while any(dispatch.process_alive(c["pid"], c["create_time"]) for c in children):
        check(time.monotonic() < deadline, "tracked child survived batch exit")
        time.sleep(0.05)


@unittest.skipUnless(os.name == "nt", "Windows cmd.exe required for start_host.bat")
class Startup(unittest.TestCase):
    def test_batch_errors(self):
        with tempfile.TemporaryDirectory(prefix="m1-start-") as tmp, socket.socket() as reserved:
            root = Path(tmp).resolve()
            project, env = stage_host(root)
            reserved.bind((LOOP, 0))
            settings = {"RELAY_URL": f"ws://{LOOP}:{reserved.getsockname()[1]}/ws/host",
                        "HOST_TOKEN": secrets.token_urlsafe(32)}
            for missing in ("RELAY_URL", "HOST_TOKEN", ".venv"):
                values = env | settings
                values.pop(missing, None)
                with batch(root, values) as (proc, _):
                    out, err = proc.communicate(timeout=8)
                    check(proc.returncode == 2 and missing.encode() in err, "missing " + missing + " guard")
                    check(settings["HOST_TOKEN"].encode() not in out + err, "credential in error output")
            stage_interpreter(project)
            for override, name in (({"HOST_TOKEN": "CHANGE_ME_HOST_TOKEN"}, "HOST_TOKEN"),
                                   ({"HOST_TOKEN": "YOUR_HOST_TOKEN"}, "HOST_TOKEN"),
                                   ({"RELAY_URL": f"wss://{DOMAIN}/ws/host"}, "RELAY_URL")):
                with batch(root, env | settings | override) as (proc, _):
                    out, err = proc.communicate(timeout=8)
                    check(proc.returncode == 2 and name.encode() in err and b"placeholder" in err.lower(),
                          "placeholder " + name + " guard")
                    check(settings["HOST_TOKEN"].encode() not in out + err, "credential in error output")
            local = project / "host" / "host.env"
            local.write_text(f"RELAY_URL=wss://{DOMAIN}/ws/host\nHOST_TOKEN=CHANGE_ME_HOST_TOKEN\n", encoding="utf-8")
            local_only = dict(env)
            local_only.pop("RELAY_URL", None)
            local_only.pop("HOST_TOKEN", None)
            with batch(root, local_only) as (proc, _):
                out, err = proc.communicate(timeout=8)
                check(proc.returncode == 2 and b"HOST_TOKEN" in err and b"placeholder" in err.lower(),
                      "placeholder host.env guard")
            with batch(root, env | settings) as (proc, _):
                out, err = proc.communicate(timeout=8)
                check(proc.returncode == 1, "process environment must override placeholder host.env")
                check(settings["HOST_TOKEN"].encode() not in out + err, "credential in error output")
            local.unlink()
            with batch(root, env | settings) as (proc, _):
                out, err = proc.communicate(timeout=8)
                check(proc.returncode == 1, "batch must propagate refusal of plaintext without loopback opt-in")
                check(settings["HOST_TOKEN"].encode() not in out + err, "credential in error output")
            check(not (root / "catharness-m1").exists(), "invalid settings created runtime state")

    def test_batch_loopback(self):
        with tempfile.TemporaryDirectory(prefix="m1-start-") as tmp:
            root = Path(tmp).resolve()
            project, env = stage_host(root)
            stage_interpreter(project)
            elapsed = asyncio.run(self.loopback(root, env))
        if __name__ == "__main__":
            print(f"\nloopback pong after {elapsed:.1f}s, idle runs=0, batch exit=0, "
                  "live descendants=0, relay closed, temporary directory removed", flush=True)

    async def loopback(self, root, env):
        password, token = secrets.token_urlsafe(24), secrets.token_urlsafe(32)
        digest = await asyncio.to_thread(relay_server.password_hash, password)
        with socket.socket() as listener:
            listener.bind((LOOP, 0))
            port = listener.getsockname()[1]
            origin = f"http://{LOOP}:{port}"
            settings = {"HOST_TOKEN": token, "M1_LOOPBACK": "1"}
            relay_env = settings | {"ALLOWED_ORIGINS": origin, "SESSION_TTL_SECONDS": "120", "PASSWORD_HASH": digest}
            with patch.dict(os.environ, relay_env):
                app = relay_server.create_app()
            relay = app[relay_server.RELAY]
            runner = web.AppRunner(app, access_log=None)
            await runner.setup()
            try:
                await web.SockSite(runner, listener).start()
                local = root / "项目 & host (!)" / "host" / "host.env"
                local.write_text(f"RELAY_URL=ws://{LOOP}:{port}/ws/host\nHOST_TOKEN={token}\nM1_LOOPBACK=0\n",
                                 encoding="utf-8")
                batch_env = dict(env, M1_LOOPBACK="1")
                batch_env.pop("RELAY_URL", None)
                batch_env.pop("HOST_TOKEN", None)
                elapsed = await self.exchange(root, batch_env, origin, password, relay, token)
            finally:
                await runner.cleanup()
            check(listener.fileno() == -1 and relay.host is None and not relay.clients and not relay.sessions,
                  "relay listener, sockets or sessions left open")
            return elapsed

    async def exchange(self, root, env, origin, password, relay, token):
        # Observe the real application-level reply, distinct from WebSocket control frames.
        pong = asyncio.Event()
        send = relay.send

        async def observe(ws, data):
            await send(ws, data)
            if ws is relay.host and data == {"type": "pong"} and not ws.closed:
                pong.set()

        with patch.object(relay, "send", observe), batch(root, env) as (proc, started):
            async with asyncio.timeout(30):
                while relay.host is None:
                    check(proc.poll() is None, "batch exited before connecting")
                    await asyncio.sleep(0.1)
            connection = relay.host
            connected = time.monotonic()
            state = root / "catharness-m1"
            check((state / "bridge.lock").is_file() and (state / "runtime-state/ledger.json").is_file(),
                  "bridge did not inherit temporary directory")
            await asyncio.wait_for(pong.wait(), 30)
            elapsed = time.monotonic() - connected
            check(relay.host is connection, "unexpected host reconnect")
            # Connect after the initial broadcast so only a routed status reply can satisfy the check.
            async with aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True),
                                             timeout=aiohttp.ClientTimeout(total=10)) as client:
                async with client.post(origin + "/api/login", headers={"Origin": origin},
                                       json={"password": password}, allow_redirects=False) as response:
                    check(response.status == 200, "loopback login")
                    cookie = response.cookies.get("catharness")
                    check(cookie and cookie["httponly"] and not cookie["secure"] and cookie["path"] == "/"
                          and cookie["samesite"] == "Strict" and cookie["max-age"] == "120", "loopback cookie")
                async with client.ws_connect(origin + "/ws/client", origin=origin) as client_ws:
                    check(await client_ws.receive_json(timeout=5) == {"type": "relay", "online": True},
                          "host online")
                    await client_ws.send_json({"type": "status"})
                    check(await client_ws.receive_json(timeout=5) == {
                        "type": "status", "busy": False, "blocked": False, "orphan": None, "total": 0, "runs": [],
                    }, "expected idle status from fresh sandbox")
                    await asyncio.to_thread(stop_batch, proc, started, root, env, token)
                    check(await client_ws.receive_json(timeout=5) == {"type": "relay", "online": False},
                          "host offline")
        return elapsed


if __name__ == "__main__":
    unittest.main(verbosity=2)
