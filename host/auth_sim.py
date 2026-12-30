"""Local-only simulated approval grants for M0-7. No network or git push code."""
from __future__ import annotations

import contextlib
import hashlib
import hmac
import json
import os
import secrets
import tempfile
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _atomic_write_json(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(obj, ensure_ascii=False, indent=2)
    fd, tmp = tempfile.mkstemp(prefix="." + path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(text.encode("utf-8"))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass


@contextlib.contextmanager
def _lock(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(path), os.O_RDWR | os.O_CREAT, 0o600)
    locked = False
    try:
        if os.name == "nt":
            import msvcrt
            if os.fstat(fd).st_size == 0:
                os.write(fd, b"\0")
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
            locked = True
        else:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_EX)
            locked = True
        yield
    finally:
        if locked:
            try:
                if os.name == "nt":
                    import msvcrt
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        os.close(fd)


class AuthSimulator:
    FIELDS = ("project", "operation", "branch", "candidate_sha", "expected_remote_sha")

    def __init__(self, state_dir=None):
        default = Path(__file__).resolve().parent / "runtime-state" / "auth"
        self.auth_dir = Path(state_dir) if state_dir else default
        self.ledger_path = self.auth_dir / "grants.json"
        self.lock_path = self.auth_dir / "grants.lock"
        self.auth_dir.mkdir(parents=True, exist_ok=True)
        if not self.ledger_path.exists():
            with _lock(self.lock_path):
                if not self.ledger_path.exists():
                    _atomic_write_json(self.ledger_path, {"schema_version": 1, "kind": "m0-local-simulated-approval", "grants": {}})

    def _load(self) -> dict:
        return json.loads(self.ledger_path.read_text(encoding="utf-8"))

    @staticmethod
    def _credential_hash(credential: str) -> str:
        return hashlib.sha256(credential.encode("utf-8")).hexdigest()

    def issue_grant(self, project: str, operation: str, branch: str, candidate_sha: str, expected_remote_sha: str, ttl_seconds: int = 900, metadata=None) -> dict:
        fields = {"project": project, "operation": operation, "branch": branch, "candidate_sha": candidate_sha, "expected_remote_sha": expected_remote_sha}
        for name, value in fields.items():
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{name} must be a non-empty string")
        grant_id = "grant-" + uuid.uuid4().hex[:16]
        credential = "m0sim_" + secrets.token_urlsafe(24)
        now = time.time()
        record = {
            "grant_id": grant_id,
            "kind": "local-simulated-push-approval",
            "fields": fields,
            "credential_sha256": self._credential_hash(credential),
            "credential_scheme": "one-time-grant-simulated",
            "issued_at": _now_iso(),
            "issued_epoch": now,
            "expires_at": _now_iso() if ttl_seconds is None else datetime.fromtimestamp(now + ttl_seconds, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            "expires_epoch": None if ttl_seconds is None else now + ttl_seconds,
            "used": False,
            "used_at": None,
            "use_count": 0,
            "attempts": [],
            "metadata": metadata or {},
        }
        with _lock(self.lock_path):
            ledger = self._load()
            ledger["grants"][grant_id] = record
            ledger["updated_at"] = _now_iso()
            _atomic_write_json(self.ledger_path, ledger)
        return {"grant_id": grant_id, "credential": credential, "fields": dict(fields), "expires_at": record["expires_at"], "ledger_path": str(self.ledger_path)}

    def verify_grant(self, grant_id: str, credential: str, project: str, operation: str, branch: str, candidate_sha: str, expected_remote_sha: str) -> dict:
        supplied = {"project": project, "operation": operation, "branch": branch, "candidate_sha": candidate_sha, "expected_remote_sha": expected_remote_sha}
        with _lock(self.lock_path):
            ledger = self._load()
            grant = ledger["grants"].get(grant_id)
            if not grant:
                return {"authorized": False, "code": "GRANT_NOT_FOUND", "grant_id": grant_id}
            if not isinstance(credential, str) or not hmac.compare_digest(self._credential_hash(credential), grant["credential_sha256"]):
                return {"authorized": False, "code": "INVALID_CREDENTIAL", "grant_id": grant_id}
            if grant.get("used") or int(grant.get("use_count", 0)) > 0:
                return {"authorized": False, "code": "CREDENTIAL_ALREADY_USED", "grant_id": grant_id, "used_at": grant.get("used_at"), "use_count": grant.get("use_count")}
            now = time.time()
            if grant.get("expires_epoch") is not None and now > grant["expires_epoch"]:
                return {"authorized": False, "code": "GRANT_EXPIRED", "grant_id": grant_id}
            mismatches = {}
            expected = grant["fields"]
            for field in self.FIELDS:
                if supplied.get(field) != expected.get(field):
                    mismatches[field] = {"expected": expected.get(field), "received": supplied.get(field)}
            attempt = {"at": _now_iso(), "ok": not mismatches, "mismatched_fields": sorted(mismatches.keys())}
            grant.setdefault("attempts", []).append(attempt)
            if mismatches:
                ledger["updated_at"] = _now_iso()
                _atomic_write_json(self.ledger_path, ledger)
                if "candidate_sha" in mismatches:
                    code = "CANDIDATE_SHA_MISMATCH"
                elif "expected_remote_sha" in mismatches:
                    code = "EXPECTED_REMOTE_SHA_MISMATCH"
                else:
                    code = sorted(mismatches.keys())[0].upper() + "_MISMATCH"
                return {"authorized": False, "code": code, "grant_id": grant_id, "mismatches": mismatches, "credential_consumed": False}
            grant["used"] = True
            grant["used_at"] = _now_iso()
            grant["use_count"] = 1
            grant["used_for"] = supplied
            ledger["updated_at"] = _now_iso()
            _atomic_write_json(self.ledger_path, ledger)
            return {"authorized": True, "code": "AUTHORIZED_ONCE", "grant_id": grant_id, "credential_consumed": True, "used_at": grant["used_at"], "fields": supplied}


def run_local_selftest(state_dir=None) -> dict:
    """M0-7 local unit checks; never calls git/network/agy."""
    sim = AuthSimulator(state_dir)
    base = {
        "project": "m0-sandbox/m0-repo",
        "operation": "push",
        "branch": "refs/heads/main",
        "candidate_sha": "1111111111111111111111111111111111111111",
        "expected_remote_sha": "0000000000000000000000000000000000000000",
    }
    results = {}

    g1 = sim.issue_grant(**base, metadata={"case": "all-fields-match"})
    r1 = sim.verify_grant(g1["grant_id"], g1["credential"], **base)
    results["all_fields_match"] = {"ok": bool(r1.get("authorized")), **r1}

    g2 = sim.issue_grant(**base, metadata={"case": "candidate-sha-changed"})
    changed_candidate = dict(base, candidate_sha="2222222222222222222222222222222222222222")
    r2 = sim.verify_grant(g2["grant_id"], g2["credential"], **changed_candidate)
    results["candidate_sha_changed_rejected"] = {"ok": (not r2.get("authorized") and r2.get("code") == "CANDIDATE_SHA_MISMATCH"), **r2}

    g3 = sim.issue_grant(**base, metadata={"case": "expected-remote-sha-changed"})
    changed_remote = dict(base, expected_remote_sha="3333333333333333333333333333333333333333")
    r3 = sim.verify_grant(g3["grant_id"], g3["credential"], **changed_remote)
    results["expected_remote_sha_changed_rejected"] = {"ok": (not r3.get("authorized") and r3.get("code") == "EXPECTED_REMOTE_SHA_MISMATCH"), **r3}

    g4 = sim.issue_grant(**base, metadata={"case": "one-time-credential-reuse"})
    first = sim.verify_grant(g4["grant_id"], g4["credential"], **base)
    second = sim.verify_grant(g4["grant_id"], g4["credential"], **base)
    results["credential_first_use_authorized"] = {"ok": bool(first.get("authorized")), **first}
    results["credential_second_reuse_rejected"] = {"ok": (not second.get("authorized") and second.get("code") == "CREDENTIAL_ALREADY_USED"), **second}

    report = {"kind": "m0-local-simulated-approval-selftest", "real_git_push_executed": False, "network_used": False, "all_passed": all(v.get("ok") for v in results.values()), "checks": results, "grants_ledger": str(sim.ledger_path), "completed_at": _now_iso()}
    report_path = sim.auth_dir / "auth_sim_report.json"
    _atomic_write_json(report_path, report)
    report["report_path"] = str(report_path)
    return report


if __name__ == "__main__":
    import sys
    sys.stdout.buffer.write((json.dumps(run_local_selftest(), ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
