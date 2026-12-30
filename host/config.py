"""Host-local configuration loading without printing secret values."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re

HOST_DIR = Path(__file__).resolve().parent
WORKERS_ENV = "CATHARNESS_WORKERS_PATH"
WORKERS_ENV_ALIASES = (WORKERS_ENV, "CATHARNESS_WORKERS_FILE")
HOST_ENV_KEYS = frozenset({"RELAY_URL", "HOST_TOKEN", "M1_LOOPBACK", *WORKERS_ENV_ALIASES})
PLACEHOLDER_MARKERS = ("CHANGE_ME", "YOUR_")


class ConfigurationError(ValueError):
    pass


def is_placeholder(value):
    if not isinstance(value, str):
        return False
    text = value.strip()
    upper = text.upper()
    return any(marker in upper for marker in PLACEHOLDER_MARKERS) or (
        len(text) >= 2 and text.startswith("<") and text.endswith(">"))


def read_env_file(path):
    path = Path(path)
    if not path.is_file():
        return {}
    values = {}
    for lineno, raw in enumerate(path.read_text(encoding="utf-8-sig").splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        key, sep, value = line.partition("=")
        key = key.strip()
        if not sep or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
            raise ConfigurationError(f"invalid environment assignment on line {lineno}")
        value = value.strip()
        if value[:1] in ("'", '"'):
            if len(value) < 2 or value[-1] != value[0]:
                raise ConfigurationError(f"unterminated quote on line {lineno}")
            value = value[1:-1]
        values[key] = value
    return values


def load_host_env(host_dir=None, path=None):
    target = Path(path) if path is not None else Path(host_dir or HOST_DIR) / "host.env"
    for key, value in read_env_file(target).items():
        if key in HOST_ENV_KEYS and not os.environ.get(key):
            os.environ[key] = value


def require_host_settings():
    problems = []
    for name in ("RELAY_URL", "HOST_TOKEN"):
        value = os.environ.get(name, "")
        if not value.strip():
            problems.append(f"{name} is missing")
        elif is_placeholder(value):
            problems.append(f"{name} is still a placeholder")
    if problems:
        raise ConfigurationError("; ".join(problems))


def resolve_workers_path(host_dir=None, override=None):
    host_dir = Path(host_dir or HOST_DIR).resolve()
    if override is not None:
        raw = str(override)
        source = "workers_path"
    else:
        raw = ""
        source = WORKERS_ENV
        for name in WORKERS_ENV_ALIASES:
            if os.environ.get(name, "").strip():
                raw, source = os.environ[name].strip(), name
                break
        if not raw:
            local = host_dir / "workers.local.json"
            if local.is_file():
                return local
            raise ConfigurationError(
                f"missing worker configuration: copy {host_dir / 'workers.example.json'} "
                f"to {host_dir / 'workers.local.json'} or set {WORKERS_ENV}")
    if is_placeholder(raw):
        raise ConfigurationError(f"{source} is still a placeholder")
    path = Path(raw).expanduser()
    return (path if path.is_absolute() else host_dir / path).resolve()


def load_workers_config(path):
    path = Path(path)
    if not path.is_file():
        raise ConfigurationError("workers configuration file not found")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ConfigurationError(f"invalid workers configuration JSON at line {exc.lineno}") from None
    if not isinstance(data, dict) or not isinstance(data.get("master"), dict) or not isinstance(data.get("executor"), dict):
        raise ConfigurationError("invalid workers configuration: master and executor objects are required")
    placeholders = []

    def walk(node, prefix):
        if isinstance(node, dict):
            for key, value in node.items():
                walk(value, f"{prefix}.{key}" if prefix else str(key))
        elif isinstance(node, list):
            for index, value in enumerate(node):
                walk(value, f"{prefix}[{index}]")
        elif isinstance(node, str) and is_placeholder(node):
            placeholders.append(prefix)

    walk(data, "")
    if placeholders:
        raise ConfigurationError("workers configuration still contains placeholders: " + ", ".join(placeholders))
    return data
