"""Process supervision helpers for the thin runner (stdlib only).

All child stdout/stderr go to regular files; only the direct child is awaited.
No PIPE is used, so detached grandchildren such as agy --bg-updater cannot
hold a pipe open and block the runner.
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import json
import os
import signal
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

IS_WINDOWS = os.name == "nt"
STILL_ACTIVE = 259
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
TH32CS_SNAPPROCESS = 0x00000002

if IS_WINDOWS:
    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)

    class FILETIME(ctypes.Structure):
        _fields_ = [("dwLowDateTime", wt.DWORD), ("dwHighDateTime", wt.DWORD)]

    class PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wt.DWORD),
            ("cntUsage", wt.DWORD),
            ("th32ProcessID", wt.DWORD),
            ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", wt.DWORD),
            ("cntThreads", wt.DWORD),
            ("th32ParentProcessID", wt.DWORD),
            ("pcPriClassBase", ctypes.c_long),
            ("dwFlags", wt.DWORD),
            ("szExeFile", wt.WCHAR * 260),
        ]

    _k32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
    _k32.OpenProcess.restype = wt.HANDLE
    _k32.CloseHandle.argtypes = [wt.HANDLE]
    _k32.CloseHandle.restype = wt.BOOL
    _k32.GetExitCodeProcess.argtypes = [wt.HANDLE, ctypes.POINTER(wt.DWORD)]
    _k32.GetExitCodeProcess.restype = wt.BOOL
    _k32.GetProcessTimes.argtypes = [wt.HANDLE] + [ctypes.POINTER(FILETIME)] * 4
    _k32.GetProcessTimes.restype = wt.BOOL
    _k32.CreateToolhelp32Snapshot.argtypes = [wt.DWORD, wt.DWORD]
    _k32.CreateToolhelp32Snapshot.restype = wt.HANDLE
    _k32.Process32FirstW.argtypes = [wt.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
    _k32.Process32FirstW.restype = wt.BOOL
    _k32.Process32NextW.argtypes = [wt.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
    _k32.Process32NextW.restype = wt.BOOL
    _k32.GetCurrentProcess.restype = wt.HANDLE


def _filetime_to_int(ft: "FILETIME") -> int:
    return (int(ft.dwHighDateTime) << 32) | int(ft.dwLowDateTime)


def _create_time_from_handle(handle) -> int:
    created, exited, kernel, user = FILETIME(), FILETIME(), FILETIME(), FILETIME()
    if not _k32.GetProcessTimes(handle, ctypes.byref(created), ctypes.byref(exited), ctypes.byref(kernel), ctypes.byref(user)):
        raise ctypes.WinError(ctypes.get_last_error())
    return _filetime_to_int(created)


def get_create_time(pid: int) -> int:
    """Return the Windows process creation timestamp (100ns FILETIME units)."""
    if not IS_WINDOWS:
        stat = Path(f"/proc/{int(pid)}/stat").read_text(encoding="ascii", errors="replace")
        return int(stat.rsplit(")", 1)[1].split()[19])
    handle = _k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return _create_time_from_handle(handle)
    finally:
        _k32.CloseHandle(handle)


def inspect_process(pid: int, expected_create_time: int | None = None) -> dict:
    """Inspect a PID and, when given, bind liveness to creation time."""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return {"pid": pid, "exists": False, "alive": False, "identity_matches": False, "error": "INVALID_PID"}
    if not IS_WINDOWS:
        try:
            os.kill(pid, 0)
            actual = get_create_time(pid)
            return {"pid": pid, "exists": True, "alive": True, "identity_matches": expected_create_time in (None, actual), "create_time": actual}
        except OSError:
            return {"pid": pid, "exists": False, "alive": False, "identity_matches": False}
    handle = _k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        err = ctypes.get_last_error()
        return {"pid": pid, "exists": False, "alive": False, "identity_matches": False, "error_code": err}
    try:
        code = wt.DWORD(0)
        if not _k32.GetExitCodeProcess(handle, ctypes.byref(code)):
            raise ctypes.WinError(ctypes.get_last_error())
        alive = int(code.value) == STILL_ACTIVE
        try:
            actual = _create_time_from_handle(handle)
        except OSError:
            actual = None
        matches = bool(alive and (expected_create_time is None or actual == int(expected_create_time)))
        return {
            "pid": pid,
            "exists": True,
            "alive": bool(alive),
            "create_time": actual,
            "identity_matches": matches,
        }
    finally:
        _k32.CloseHandle(handle)


def process_alive(pid: int, expected_create_time: int | None = None) -> bool:
    info = inspect_process(pid, expected_create_time)
    if expected_create_time is None:
        return bool(info.get("alive"))
    return bool(info.get("alive") and info.get("identity_matches"))


def list_processes() -> list[dict]:
    if not IS_WINDOWS:
        return []
    snap = _k32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if not snap or snap == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    out = []
    try:
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        ok = _k32.Process32FirstW(snap, ctypes.byref(entry))
        while ok:
            out.append({"pid": int(entry.th32ProcessID), "ppid": int(entry.th32ParentProcessID), "name": entry.szExeFile})
            ok = _k32.Process32NextW(snap, ctypes.byref(entry))
    finally:
        _k32.CloseHandle(snap)
    return out


def get_descendants(root_pid: int, root_create_time: int | None = None) -> list[dict]:
    """Windows retains parent PID numbers after exit. Check time at every edge."""
    if not IS_WINDOWS:
        return []
    identity = inspect_process(root_pid, root_create_time)
    if identity.get("alive") and not identity.get("identity_matches"):
        return []
    root_create_time = root_create_time or identity.get("create_time")
    if root_create_time is None:
        return []
    procs = list_processes()
    children: dict[int, list[dict]] = {}
    for p in procs:
        children.setdefault(p["ppid"], []).append(p)
    out, stack, seen = [], [(int(root_pid), root_create_time)], {int(root_pid)}
    while stack:
        cur, parent_start = stack.pop()
        for child in children.get(cur, []):
            if child["pid"] in seen:
                continue
            seen.add(child["pid"])
            info = inspect_process(child["pid"])
            if not info.get("alive") or (info.get("create_time") or 0) < parent_start:
                continue
            out.append({"pid": child["pid"], "ppid": child["ppid"], "name": child["name"], "alive": bool(info.get("alive")), "create_time": info.get("create_time")})
            stack.append((child["pid"], info["create_time"]))
    return out


PLATFORM_ENV_PREFIXES = (
    "GIT_", "M1_", "HOST_TOKEN", "PASSWORD_HASH", "ALLOWED_ORIGINS", "RELAY_URL", "SESSION_", "CATHARNESS_",
)


def isolated_env(source=None):
    """Retain desktop login and proxy, never pass relay credentials or Git routing."""
    source = os.environ if source is None else source
    env = {k: v for k, v in source.items() if not k.upper().startswith(PLATFORM_ENV_PREFIXES)}
    env.update(AGY_CLI_DISABLE_AUTO_UPDATE="1",
               GIT_ALLOW_PROTOCOL="", GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
               GIT_TERMINAL_PROMPT="0", GIT_CONFIG_COUNT="2",
               GIT_CONFIG_KEY_0="protocol.allow", GIT_CONFIG_VALUE_0="never",
               GIT_CONFIG_KEY_1="core.hooksPath", GIT_CONFIG_VALUE_1=os.devnull)
    return env


def run_to_files(argv, *, cwd=None, timeout=120, env=None, text=False):
    """Short host checks also write to disk. Never wait for inherited output handles."""
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        result = subprocess.run(argv, cwd=cwd, env=isolated_env(env),
                                timeout=timeout, stdin=subprocess.DEVNULL, stdout=out, stderr=err,
                                creationflags=subprocess.CREATE_NO_WINDOW if IS_WINDOWS else 0)
        out.seek(0)
        err.seek(0)
        result.stdout, result.stderr = out.read(), err.read()
        if text:
            result.stdout = result.stdout.decode("utf-8", "replace")
            result.stderr = result.stderr.decode("utf-8", "replace")
        return result


def run_process(argv, cwd, stdout_path, stderr_path, stdin_path=None, timeout=None, on_started=None, env=None) -> dict:
    """Run argv with raw file redirection and wait only for the direct child."""
    stdout_path, stderr_path = Path(stdout_path), Path(stderr_path)
    stdout_path.parent.mkdir(parents=True, exist_ok=True)
    stderr_path.parent.mkdir(parents=True, exist_ok=True)
    argv = [str(a) for a in argv]
    executable = shutil.which(argv[0])
    if not executable or not Path(executable).is_absolute():
        raise FileNotFoundError("executable unavailable")
    started = time.perf_counter()
    fo = open(stdout_path, "wb")
    fe = open(stderr_path, "wb")
    fi = open(stdin_path, "rb") if stdin_path is not None else None
    timed_out = False
    try:
        proc = subprocess.Popen(
            argv,
            executable=executable,
            cwd=str(cwd),
            stdin=fi if fi is not None else subprocess.DEVNULL,
            stdout=fo,
            stderr=fe,
            env=isolated_env(env),
            start_new_session=not IS_WINDOWS,
            creationflags=subprocess.CREATE_NO_WINDOW if IS_WINDOWS else 0,
        )
        pid = proc.pid
        try:
            create_time = get_create_time(pid)
            if on_started is not None:
                on_started({"pid": pid, "create_time": create_time})
        except BaseException:
            if proc.poll() is None:
                if "create_time" in locals():
                    kill_process_tree(pid, create_time)
                else:
                    proc.kill()
            proc.wait(timeout=15)
            raise
        try:
            rc = proc.wait(timeout=timeout) if timeout is not None else proc.wait()
        except subprocess.TimeoutExpired:
            timed_out = True
            kill_result = kill_process_tree(pid, create_time)
            try:
                rc = proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                rc = None
        elapsed = time.perf_counter() - started
    finally:
        if fi is not None:
            fi.close()
        fo.close()
        fe.close()
    result = {
        "argv": argv,
        "cwd": str(cwd),
        "pid": pid,
        "create_time": create_time,
        "exit_code": rc,
        "elapsed_seconds": round(elapsed, 3),
        "timed_out": timed_out,
        "stdout_path": str(stdout_path),
        "stderr_path": str(stderr_path),
    }
    if timed_out:
        result["timeout_kill"] = kill_result
    return result


def kill_process_tree(pid: int, expected_create_time: int | None = None, wait_seconds: float = 8.0) -> dict:
    """Force-kill a PID and its whole process tree; optionally bind to create_time."""
    pid = int(pid)
    before = inspect_process(pid, expected_create_time)
    if expected_create_time is not None and not (before.get("alive") and before.get("identity_matches")):
        return {"attempted": False, "reason": "NOT_ALIVE_OR_IDENTITY_MISMATCH", "before": before, "killed": False}
    if expected_create_time is None and not before.get("alive"):
        return {"attempted": False, "reason": "NOT_ALIVE", "before": before, "killed": False}
    expected_create_time = expected_create_time or before.get("create_time")
    descendants_before = get_descendants(pid, expected_create_time)
    if expected_create_time is None or not process_alive(pid, expected_create_time):
        return {"attempted": False, "reason": "IDENTITY_CHANGED", "before": before, "killed": False}
    if IS_WINDOWS:
        completed = subprocess.run(
            [str(Path(os.environ["SystemRoot"]) / "System32" / "taskkill.exe"), "/F", "/T", "/PID", str(pid)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW,
            timeout=30,
        )
        taskkill_rc = completed.returncode
        out = err = ""
    else:
        try:
            os.killpg(os.getpgid(pid), signal.SIGKILL)
            taskkill_rc, out, err = 0, "killpg SIGKILL", ""
        except OSError as exc:
            taskkill_rc, out, err = 1, "", str(exc)
    descendants_after = descendants_before
    deadline = time.time() + wait_seconds
    while time.time() < deadline:
        after = inspect_process(pid, expected_create_time)
        still = after.get("alive") and (expected_create_time is None or after.get("identity_matches"))
        descendants_after = get_descendants(pid, expected_create_time)
        if not still and not descendants_after:
            break
        time.sleep(0.1)
    after = inspect_process(pid, expected_create_time)
    still = bool(after.get("alive") and (expected_create_time is None or after.get("identity_matches")))
    return {
        "attempted": True,
        "pid": pid,
        "expected_create_time": expected_create_time,
        "taskkill_exit_code": taskkill_rc,
        "taskkill_stdout": out.strip(),
        "taskkill_stderr": err.strip(),
        "descendants_before": descendants_before,
        "descendants_after": descendants_after,
        "after": after,
        "killed": not still and not descendants_after,
    }


def read_jsonl(path) -> tuple[list[dict], list[str]]:
    """Read a UTF-8 JSONL file; return (objects, parse_errors)."""
    events, errors = [], []
    p = Path(path)
    if not p.exists():
        return events, ["FILE_MISSING"]
    try:
        text = p.read_bytes().decode("utf-8")
    except UnicodeDecodeError as exc:
        return events, [f"UTF8_DECODE_ERROR: {exc}"]
    for idx, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
            if isinstance(obj, dict):
                events.append(obj)
            else:
                errors.append(f"line {idx}: not an object")
        except json.JSONDecodeError as exc:
            errors.append(f"line {idx}: {exc}")
    return events, errors
