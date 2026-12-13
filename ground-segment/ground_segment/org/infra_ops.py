"""Allow-listed Azure Container Apps operations for an autonomous VP Infra agent.

The model never gets a shell or credentials. It only requests typed operations; check() validates them and a
deterministic InfraExecutor runs at most one per step through the ARM REST API using the app's managed identity.
Everything is switchable (OFF by default, board key to turn on), budgeted (max_ops) and audited (org_infra_ops).
Three consecutive failures halt the executor until a person turns it back on.
"""

from __future__ import annotations

# API version: 2026-07-01 is the newest non-preview (GA) Microsoft.App version in the Microsoft Learn template
# reference (https://learn.microsoft.com/azure/templates/microsoft.app/2026-07-01/containerapps/revisions);
# preview versions (e.g. 2026-03-02-preview) are deliberately avoided.
API_VERSION = "2026-07-01"

import asyncio
import hashlib
import hmac
import json
import os
import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from fastapi import Header, HTTPException
from pydantic import BaseModel

from ..log import log_event

KEY = "org_infra_autonomy"
OPS = ("restart_app", "scale_app", "deploy_image", "create_worker", "delete_worker")
MAX_DETAIL = 300
MAX_FAILURES = 3
OK_CODES = (200, 201, 202, 204)

DDL = """CREATE TABLE IF NOT EXISTS org_infra_ops (op_id TEXT PRIMARY KEY, requested_by TEXT, op TEXT, target TEXT,
    args_json TEXT, reason TEXT, status TEXT, detail TEXT, tick INTEGER, created_at TEXT, updated_at TEXT)"""

_TARGET = re.compile(r"^[a-z][a-z0-9-]{1,30}$")
_REPO = re.compile(r"^[a-z0-9][a-z0-9._/-]{0,60}$")
_TAG = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,60}$")
_CMD = re.compile(r"^[A-Za-z0-9_./:=@-]{1,80}$")
_ENVKEY = re.compile(r"^[A-Z][A-Z0-9_]{0,40}$")
_CRED_WORDS = ("password", "secret", "token", "apikey", "api_key")
_CRED_PREFIXES = ("sk-", "sr-", "ghp_", "akia")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass(frozen=True)
class Config:
    subscription: str
    resource_group: str
    environment: str
    registry: str
    protected: tuple[str, ...] = ("ground-segment",)
    worker_prefix: str = "bm-auto-"
    max_workers: int = 3
    max_ops: int = 20

    @classmethod
    def from_env(cls) -> "Config":
        e = os.getenv

        def num(name: str, default: int) -> int:
            try:
                return int(e(name, "") or default)
            except ValueError:
                return default

        prot = tuple(p.strip() for p in (e("ORG_INFRA_PROTECTED") or "ground-segment").split(",") if p.strip())
        return cls(subscription=e("ORG_INFRA_SUBSCRIPTION", ""), resource_group=e("ORG_INFRA_RESOURCE_GROUP", ""),
                   environment=e("ORG_INFRA_ENVIRONMENT", ""), registry=e("ORG_INFRA_REGISTRY", ""),
                   protected=prot, worker_prefix=e("ORG_INFRA_WORKER_PREFIX") or "bm-auto-",
                   max_workers=num("ORG_INFRA_MAX_WORKERS", 3), max_ops=num("ORG_INFRA_MAX_OPS", 20))

    def configured(self) -> bool:
        return all(isinstance(v, str) and v for v in (self.subscription, self.resource_group, self.environment, self.registry))


# ---- switch state -------------------------------------------------------------------------------------------

def state(kv) -> dict:
    raw = kv.get_cache(KEY)
    d = (raw or {}).get("data") if isinstance(raw, dict) else None
    d = d if isinstance(d, dict) else {}

    def i(k: str, default: int) -> int:
        try:
            return int(d.get(k, default))
        except (TypeError, ValueError):
            return default

    return {"enabled": bool(d.get("enabled", False)), "by": str(d.get("by", "")), "at": str(d.get("at", "")),
            "max_ops": i("max_ops", 20), "used_ops": i("used_ops", 0), "halted": str(d.get("halted", "") or ""),
            "failures": i("failures", 0)}


def _save(kv, s: dict) -> dict:
    kv.set_cache(KEY, s)
    return s


def set_enabled(kv, enabled: bool, by: str) -> dict:
    s = state(kv)
    s.update(enabled=bool(enabled), by=str(by)[:40], at=_now())
    if enabled:
        s["halted"] = ""
        s["failures"] = 0
    return _save(kv, s)


def halt(kv, reason: str) -> dict:
    s = state(kv)
    s["halted"] = str(reason)[:200] or "halted"
    s["at"] = _now()
    return _save(kv, s)


# ---- validation ---------------------------------------------------------------------------------------------

def _looks_credential(text: str) -> bool:
    low = text.lower()
    if any(w in low for w in _CRED_WORDS) or low.startswith(_CRED_PREFIXES):
        return True
    return "://" in text and "@" in text


def _image_problem(image: Any, cfg: Config) -> str:
    if not isinstance(image, str) or not cfg.registry:
        return "image must be a string"
    head = cfg.registry + "/"
    if not image.startswith(head):
        return "image must be <registry>/<repo>:<tag>"
    repo, sep, tag = image[len(head):].rpartition(":")
    if not sep or not _REPO.match(repo) or not _TAG.match(tag):
        return "image repo or tag not allowed"
    return ""


def _isint(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def check(op: dict, cfg: Config) -> str:
    """Empty string when allowed, else a short reason. Pure; never echoes env values."""
    if not isinstance(op, dict):
        return "op must be an object"
    name, target, args = op.get("op"), op.get("target"), op.get("args", {})
    if name not in OPS:
        return "op not allowed"
    if not isinstance(target, str) or not _TARGET.match(target):
        return "bad target name"
    if not isinstance(args, dict):
        return "args must be an object"
    protected = target in cfg.protected
    if name == "restart_app":
        return ""
    if name == "scale_app":
        lo, hi = args.get("min_replicas"), args.get("max_replicas")
        if not _isint(lo) or not _isint(hi) or not 0 <= lo <= 2 or not 1 <= hi <= 3 or lo > hi:
            return "bad replicas (min 0..2, max 1..3, min<=max)"
        if protected and lo < 1:
            return "protected app needs min_replicas >= 1"
        return ""
    if name == "deploy_image":
        if protected:
            return "protected app"
        return _image_problem(args.get("image"), cfg)
    if name == "delete_worker":
        if not target.startswith(cfg.worker_prefix) or protected:
            return "target is not a worker"
        return ""
    # create_worker
    if not target.startswith(cfg.worker_prefix) or protected:
        return "target must start with the worker prefix"
    bad = _image_problem(args.get("image"), cfg)
    if bad:
        return bad
    cmd = args.get("command")
    if not isinstance(cmd, list) or not 1 <= len(cmd) <= 8 or not all(isinstance(c, str) and _CMD.match(c) for c in cmd):
        return "command must be 1..8 simple strings"
    env = args.get("env", {})
    if not isinstance(env, dict) or len(env) > 8:
        return "env must be an object of at most 8 entries"
    for k, v in env.items():
        if not isinstance(k, str) or not _ENVKEY.match(k):
            return "bad env key"
        if not isinstance(v, str) or len(v) > 200:
            return "bad env value"
        if _looks_credential(k) or _looks_credential(v):
            return "env looks like a credential"
    return ""


# ---- request / read -----------------------------------------------------------------------------------------

def init(org) -> None:
    org.db._execute(DDL)


def _op_id(op: dict, tick: int) -> str:
    blob = json.dumps([op.get("op"), op.get("target"), json.dumps(op.get("args"), sort_keys=True, default=str),
                       int(tick) // 120], default=str)
    return "io_" + hashlib.sha256(blob.encode()).hexdigest()[:12]


def _row(r: dict | None) -> dict | None:
    if r is None:
        return None
    r = dict(r)
    try:
        r["args"] = json.loads(r.pop("args_json") or "{}")
    except (TypeError, ValueError):
        r["args"] = {}
    return r


def request(org, requested_by: str, op: dict, tick: int, cfg: Config) -> dict:
    init(org)
    op = op if isinstance(op, dict) else {}
    oid = _op_id(op, tick)
    existing = org.db._fetchone("SELECT * FROM org_infra_ops WHERE op_id=?", (oid,))
    if existing:
        return _row(existing)
    why = check(op, cfg)
    args = op.get("args") if isinstance(op.get("args"), dict) else {}
    now = _now()
    status, detail = ("refused", why[:MAX_DETAIL]) if why else ("requested", "")
    # refused rows never store args (they may carry credential-looking values)
    stored = "{}" if why else json.dumps(args, sort_keys=True, default=str)
    org.db._execute(
        "INSERT INTO org_infra_ops (op_id, requested_by, op, target, args_json, reason, status, detail, tick, created_at, updated_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT (op_id) DO NOTHING",
        (oid, str(requested_by)[:40], str(op.get("op"))[:40], str(op.get("target"))[:40], stored,
         str(op.get("reason", ""))[:300], status, detail, int(tick), now, now))
    log_event("org", "infra_op_" + status, op_id=oid, op=str(op.get("op"))[:40], target=str(op.get("target"))[:40])
    return _row(org.db._fetchone("SELECT * FROM org_infra_ops WHERE op_id=?", (oid,)))


def recent(org, limit: int = 30) -> list[dict]:
    init(org)
    rows = org.db._fetchall("SELECT * FROM org_infra_ops ORDER BY created_at DESC, op_id LIMIT ?", (int(limit),))
    return [_row(r) for r in rows]


# ---- executor -----------------------------------------------------------------------------------------------

class _MsiToken:
    """Managed-identity token for ARM, cached until shortly before expiry."""

    def __init__(self, http=None, clock=time.time):
        self._http, self._clock, self._tok, self._exp = http, clock, "", 0.0

    async def __call__(self) -> str:
        if self._tok and self._clock() < self._exp - 120:
            return self._tok
        import httpx
        endpoint, header = os.getenv("IDENTITY_ENDPOINT", ""), os.getenv("IDENTITY_HEADER", "")
        if not endpoint or not header:
            raise RuntimeError("no managed identity")
        url = f"{endpoint}?resource=https://management.azure.com/&api-version=2019-08-01"
        async with httpx.AsyncClient(timeout=30) as c:
            r = await c.get(url, headers={"X-IDENTITY-HEADER": header})
        if r.status_code != 200:
            raise RuntimeError(f"identity http {r.status_code}")
        d = r.json()
        self._tok = str(d["access_token"])
        try:
            self._exp = float(d.get("expires_on"))
        except (TypeError, ValueError):
            self._exp = self._clock() + 300
        return self._tok


class _Fail(Exception):
    pass


class InfraExecutor:
    def __init__(self, org, kv, cfg: Config, http=None, token_provider=None, clock=time.monotonic):
        self.org, self.kv, self.cfg, self.http, self.clock = org, kv, cfg, http, clock
        self.token_provider = token_provider or _MsiToken()

    # -- helpers
    def _base(self) -> str:
        c = self.cfg
        return (f"https://management.azure.com/subscriptions/{c.subscription}/resourceGroups/{c.resource_group}"
                "/providers/Microsoft.App")

    def _app(self, name: str) -> str:
        return f"{self._base()}/containerApps/{name}"

    def _q(self) -> str:
        return f"?api-version={API_VERSION}"

    async def _call(self, client, method: str, url: str, body: dict | None = None):
        token = await self.token_provider()
        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
        fn = getattr(client, method)
        r = await (fn(url, headers=headers) if body is None else fn(url, headers=headers, json=body))
        code = r.status_code
        if code not in OK_CODES:
            try:
                ec = ((r.json() or {}).get("error") or {}).get("code", "")
            except Exception:
                ec = ""
            raise _Fail(f"http {code} {str(ec)[:80]}".strip())
        try:
            return r.json() if code != 204 else {}
        except Exception:
            return {}

    async def _run(self, client, row: dict) -> str:
        op, target, args = row["op"], row["target"], row["args"]
        q = self._q()
        if op == "restart_app":
            app = await self._call(client, "get", self._app(target) + q)
            p = (app or {}).get("properties") or {}
            rev = p.get("latestReadyRevisionName") or p.get("latestRevisionName")
            if not rev or not re.match(r"^[a-z0-9][a-z0-9.-]*$", str(rev)):
                raise _Fail("no revision")
            await self._call(client, "post", f"{self._app(target)}/revisions/{rev}/restart{q}")
            return f"restarted {rev}"[:MAX_DETAIL]
        if op == "scale_app":
            await self._call(client, "patch", self._app(target) + q, {"properties": {"template": {"scale": {
                "minReplicas": args["min_replicas"], "maxReplicas": args["max_replicas"]}}}})
            return "scaled"
        if op == "deploy_image":
            app = await self._call(client, "get", self._app(target) + q)
            cs = (((app or {}).get("properties") or {}).get("template") or {}).get("containers") or []
            if not cs:
                raise _Fail("no containers")
            cs = [dict(c) for c in cs]
            cs[0]["image"] = args["image"]
            await self._call(client, "patch", self._app(target) + q, {"properties": {"template": {"containers": cs}}})
            return "deployed"
        if op == "create_worker":
            lst = await self._call(client, "get", f"{self._base()}/containerApps{q}")
            names = [str(a.get("name", "")) for a in ((lst or {}).get("value") or []) if isinstance(a, dict)]
            if sum(1 for n in names if n.startswith(self.cfg.worker_prefix)) >= self.cfg.max_workers:
                raise _Fail("worker cap reached")
            envr = await self._call(client, "get", f"{self._base()}/managedEnvironments/{self.cfg.environment}{q}")
            container = {"name": "worker", "image": args["image"], "command": list(args["command"]),
                         "env": [{"name": k, "value": v} for k, v in (args.get("env") or {}).items()],
                         "resources": {"cpu": 0.25, "memory": "0.5Gi"}}
            await self._call(client, "put", self._app(target) + q, {
                "location": (envr or {}).get("location", ""),
                "properties": {"managedEnvironmentId": (envr or {}).get("id") or
                               f"{self._base()}/managedEnvironments/{self.cfg.environment}",
                               "configuration": {"activeRevisionsMode": "Single"},
                               "template": {"containers": [container], "scale": {"minReplicas": 0, "maxReplicas": 1}}}})
            return "worker created"
        if op == "delete_worker":
            await self._call(client, "delete", self._app(target) + q)
            return "worker deleted"
        raise _Fail("op not allowed")

    def _set(self, op_id: str, status: str, detail: str) -> None:
        self.org.db._execute("UPDATE org_infra_ops SET status=?, detail=?, updated_at=? WHERE op_id=?",
                             (status, str(detail)[:MAX_DETAIL], _now(), op_id))

    def _wait(self, why: str) -> None:
        rows = self.org.db._fetchall("SELECT op_id, detail FROM org_infra_ops WHERE status=?", ("requested",))
        for r in rows:
            if r["detail"] != why:
                self._set(r["op_id"], "requested", why)

    async def step(self, tick: int) -> list[dict]:
        try:
            return await self._step(tick)
        except Exception as exc:  # never raises
            log_event("org", "infra_step_error", error=type(exc).__name__)
            return []

    async def _step(self, tick: int) -> list[dict]:
        init(self.org)
        s = state(self.kv)
        limit = min(s["max_ops"], self.cfg.max_ops)
        why = ""
        if not s["enabled"]:
            why = "waiting: switch off"
        elif s["halted"]:
            why = "waiting: halted"
        elif not self.cfg.configured():
            why = "waiting: not configured"
        elif s["used_ops"] >= limit:
            why = "waiting: op budget used"
        if why:
            self._wait(why)
            return []
        row = _row(self.org.db._fetchone(
            "SELECT * FROM org_infra_ops WHERE status=? ORDER BY created_at ASC, op_id ASC LIMIT 1", ("requested",)))
        if not row:
            return []
        problem = check({"op": row["op"], "target": row["target"], "args": row["args"]}, self.cfg)
        status, detail = "done", ""
        if problem:
            status, detail = "failed", "refused at run: " + problem
        else:
            try:
                if self.http is not None:
                    detail = await self._run(self.http, row)
                else:
                    import httpx
                    async with httpx.AsyncClient(timeout=30) as client:
                        detail = await self._run(client, row)
            except _Fail as exc:
                status, detail = "failed", str(exc)
            except Exception as exc:
                status, detail = "failed", f"error {type(exc).__name__}"
        self._set(row["op_id"], status, detail)
        s = state(self.kv)
        if status == "done":
            s["used_ops"] += 1
            s["failures"] = 0
            _save(self.kv, s)
        else:
            s["failures"] += 1
            _save(self.kv, s)
            if s["failures"] >= MAX_FAILURES:
                halt(self.kv, f"{MAX_FAILURES} consecutive infra failures")
        log_event("org", "infra_op_" + status, op_id=row["op_id"], op=row["op"], target=row["target"], detail=detail[:100])
        return [_row(self.org.db._fetchone("SELECT * FROM org_infra_ops WHERE op_id=?", (row["op_id"],)))]


# ---- routes -------------------------------------------------------------------------------------------------

class _Switch(BaseModel):
    enabled: bool
    by: str = "board"


def routes(app, org, kv, key: str | None = None) -> None:
    key = key if key is not None else os.getenv("ORG_BOARD_KEY", "")

    @app.post("/infra/autonomy")
    def post_infra_autonomy(body: _Switch, x_board_key: str = Header("")) -> dict[str, Any]:
        if not key or not hmac.compare_digest(x_board_key, key):
            raise HTTPException(status_code=403, detail="board key required")
        return {"ok": True, **set_enabled(kv, body.enabled, body.by)}

    @app.get("/infra/ops")
    def get_infra_ops() -> dict[str, Any]:
        return {"state": state(kv), "ops": recent(org)}
