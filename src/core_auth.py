"""Phase 4 节点认证、最小权限、任务级授权与审计日志子模块（从 companion_core 拆出）。"""
from __future__ import annotations

import fnmatch
import hashlib
import json
import secrets
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone

DEFAULT_SUBJECT_ID = "heci_001"
TASK_FINAL = {"COMPLETED", "REJECTED", "FAILED", "CANCELLED"}


def _now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat()


# ---------------------------------------------------------------------------
# Phase 4（§3.5）：节点独立令牌、最小权限、任务级授权、操作审计
# ---------------------------------------------------------------------------

NODE_ROLES = ("local_core", "cloud_agent", "executor", "mobile", "readonly", "admin")

ROLE_SCOPES: dict[str, tuple[str, ...]] = {
    "local_core": ("*",),
    "admin": ("*",),
    "cloud_agent": (
        "health:read", "subject:read", "state:read", "memory:read",
        "memory:propose", "events:read", "events:write", "verdicts:read",
        "verdicts:ack", "cursor:read", "cursor:write", "tasks:read",
        "tasks:write", "tasks:act", "leases:read", "leases:write",
        "fs:read", "models:read", "costs:read", "costs:report",
        "approvals:read", "proactive:note", "heartbeat:tick",
        "node:heartbeat",
    ),
    "executor": (
        "health:read", "subject:read", "state:read", "memory:read",
        "events:read", "events:write", "verdicts:read", "verdicts:ack",
        "cursor:read", "cursor:write", "tasks:read", "tasks:write",
        "tasks:act", "leases:read", "leases:write", "fs:read",
        "fs:write", "fs:exec", "models:read", "costs:read", "costs:report",
        "approvals:read", "node:heartbeat",
    ),
    "mobile": (
        "health:read", "subject:read", "state:read", "memory:read",
        "events:read", "tasks:read", "tasks:write", "tasks:admin",
        "approvals:read", "approvals:decide", "models:read", "costs:read",
        "node:heartbeat",
    ),
    "readonly": (
        "health:read", "subject:read", "state:read", "memory:read",
        "events:read", "verdicts:read", "cursor:read", "tasks:read",
        "leases:read", "fs:read", "models:read", "costs:read",
        "approvals:read",
    ),
}

# 非 local_core/admin 节点绝对禁止授予的红线权限
_LOCAL_ONLY_SCOPES = {"*", "events:adjudicate", "auth:manage", "costs:budget"}


def hash_token(token: str) -> str:
    return hashlib.sha256(str(token).encode("utf-8")).hexdigest()


def _parse_iso_dt(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except (TypeError, ValueError):
        return None


def append_audit_log(
    conn: sqlite3.Connection,
    *,
    action: str,
    outcome: str = "allow",
    actor_instance: str | None = None,
    actor_role: str | None = None,
    token_id: str | None = None,
    resource: str | None = None,
    task_id: str | None = None,
    status_code: int | None = None,
    detail: str | None = None,
    subject_id: str = DEFAULT_SUBJECT_ID,
    commit: bool = True,
) -> dict:
    """追加一条安全或操作审计日志（append-only，不覆盖）。"""
    audit_id = f"aud_{uuid.uuid4().hex[:14]}"
    now = _now()
    conn.execute(
        "INSERT INTO audit_logs (audit_id, at, subject_id, actor_instance, actor_role, "
        "token_id, action, resource, task_id, outcome, status_code, detail) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            audit_id, now, str(subject_id or DEFAULT_SUBJECT_ID),
            actor_instance, actor_role, token_id, str(action),
            resource, task_id, str(outcome), status_code,
            (str(detail)[:1000] if detail is not None else None),
        ),
    )
    if commit:
        conn.commit()
    return {
        "audit_id": audit_id,
        "at": now,
        "actor_instance": actor_instance,
        "actor_role": actor_role,
        "action": action,
        "resource": resource,
        "task_id": task_id,
        "outcome": outcome,
        "status_code": status_code,
    }


def list_audit_logs(
    conn: sqlite3.Connection,
    *,
    limit: int = 50,
    actor_instance: str | None = None,
    action: str | None = None,
    outcome: str | None = None,
    task_id: str | None = None,
) -> list[dict]:
    sql = "SELECT * FROM audit_logs WHERE 1=1"
    args: list = []
    if actor_instance:
        sql += " AND actor_instance=?"
        args.append(actor_instance)
    if action:
        sql += " AND action=?"
        args.append(action)
    if outcome:
        sql += " AND outcome=?"
        args.append(outcome)
    if task_id:
        sql += " AND task_id=?"
        args.append(task_id)
    sql += " ORDER BY seq DESC LIMIT ?"
    args.append(max(1, min(int(limit), 500)))
    return [dict(r) for r in conn.execute(sql, args).fetchall()]


def issue_node_token(
    conn: sqlite3.Connection,
    *,
    instance_id: str,
    role: str = "cloud_agent",
    scopes: list[str] | None = None,
    ttl_seconds: int | None = 30 * 86400,
    created_by: str = "admin",
    subject_id: str = DEFAULT_SUBJECT_ID,
    rotated_from: str | None = None,
    note: str | None = None,
) -> dict:
    """签发与 instance_id 强绑定的独立节点令牌（数据库仅存 SHA-256 哈希）。"""
    iid = str(instance_id or "").strip()
    if not iid:
        raise ValueError("缺少 instance_id")
    role_val = str(role or "cloud_agent").strip()
    if role_val not in NODE_ROLES:
        raise ValueError(f"不支持的节点角色：{role_val}（可选 {', '.join(NODE_ROLES)}）")
    scope_list = [str(s).strip() for s in (scopes if scopes is not None else ROLE_SCOPES[role_val]) if str(s).strip()]
    if role_val not in ("local_core", "admin"):
        forbidden = [s for s in scope_list if s in _LOCAL_ONLY_SCOPES]
        if forbidden:
            raise ValueError(f"角色 {role_val} 不可授予本地核心专有权限：{forbidden}")
    from companion_core import ensure_subject, register_instance

    ensure_subject(conn, subject_id)
    if conn.execute("SELECT 1 FROM instances WHERE instance_id=?", (iid,)).fetchone() is None:
        env = iid.split("_")[-1] if "_" in iid else iid
        register_instance(conn, subject_id, env)
        if conn.execute("SELECT 1 FROM instances WHERE instance_id=?", (iid,)).fetchone() is None:
            now = _now()
            conn.execute(
                "INSERT INTO instances (instance_id, subject_id, environment, started_at, last_seen_at, capabilities) "
                "VALUES (?,?,?,?,?,?)",
                (iid, subject_id, env, now, now, "[]"),
            )

    token_id = f"ntk_{uuid.uuid4().hex[:12]}"
    raw_token = f"xm_{iid}_{secrets.token_urlsafe(24)}"
    now_dt = datetime.now(timezone.utc).astimezone()
    now_iso = now_dt.isoformat()
    expires_at = ((now_dt + timedelta(seconds=int(ttl_seconds))).isoformat()
                  if ttl_seconds is not None and int(ttl_seconds) > 0 else None)
    conn.execute(
        "INSERT INTO node_tokens (token_id, token_hash, instance_id, subject_id, role, scopes, "
        "status, expires_at, rotated_from, created_at, created_by, note) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            token_id, hash_token(raw_token), iid, subject_id, role_val,
            json.dumps(scope_list, ensure_ascii=False), "active", expires_at,
            rotated_from, now_iso, str(created_by or "admin"), note,
        ),
    )
    append_audit_log(
        conn, action="token.issue", outcome="allow", actor_instance=created_by,
        token_id=token_id, resource=iid,
        detail=f"role={role_val}, expires_at={expires_at or 'never'}, rotated_from={rotated_from}",
        subject_id=subject_id, commit=False,
    )
    conn.commit()
    return {
        "token_id": token_id,
        "token": raw_token,
        "instance_id": iid,
        "subject_id": subject_id,
        "role": role_val,
        "scopes": scope_list,
        "status": "active",
        "expires_at": expires_at,
        "rotated_from": rotated_from,
        "created_at": now_iso,
    }


def verify_node_token(conn: sqlite3.Connection, raw_token: str) -> tuple[dict | None, str | None]:
    """校验节点独立令牌。返回 (principal, failure_reason)。"""
    if not raw_token:
        return None, "missing_token"
    th = hash_token(raw_token)
    row = conn.execute("SELECT * FROM node_tokens WHERE token_hash=?", (th,)).fetchone()
    if row is None:
        return None, "unknown_token"
    now_dt = datetime.now(timezone.utc).astimezone()
    status = str(row["status"] or "")
    if status == "revoked":
        return None, "token_revoked"
    if status == "rotated":
        grace = _parse_iso_dt(row["grace_until"])
        if grace is None or now_dt > grace:
            return None, "token_rotated"
    elif status != "active":
        return None, f"token_status_{status}"
    exp = _parse_iso_dt(row["expires_at"])
    if exp is not None and now_dt >= exp:
        return None, "token_expired"
    try:
        scopes = json.loads(row["scopes"] or "[]")
    except json.JSONDecodeError:
        scopes = []
    conn.execute("UPDATE node_tokens SET last_used_at=? WHERE token_id=?",
                 (now_dt.isoformat(), row["token_id"]))
    conn.commit()
    return {
        "auth_mode": "node_token",
        "token_id": row["token_id"],
        "instance_id": row["instance_id"],
        "subject_id": row["subject_id"],
        "role": row["role"],
        "scopes": [str(s) for s in scopes],
        "expires_at": row["expires_at"],
    }, None


def rotate_node_token(
    conn: sqlite3.Connection,
    token_id: str,
    *,
    ttl_seconds: int | None = 30 * 86400,
    grace_seconds: int = 0,
    actor_instance: str = "admin",
    note: str | None = None,
) -> dict:
    """轮换指定节点令牌：旧令牌标记为 rotated（可选宽限期，默认立即失效），签发新令牌。"""
    old = conn.execute("SELECT * FROM node_tokens WHERE token_id=?", (str(token_id),)).fetchone()
    if old is None:
        raise ValueError(f"令牌不存在：{token_id}")
    if old["status"] == "revoked":
        raise ValueError("已吊销的令牌不能轮换")
    now_dt = datetime.now(timezone.utc).astimezone()
    grace_until = ((now_dt + timedelta(seconds=max(0, int(grace_seconds)))).isoformat()
                   if int(grace_seconds or 0) > 0 else now_dt.isoformat())
    conn.execute(
        "UPDATE node_tokens SET status='rotated', grace_until=?, revoked_at=? WHERE token_id=?",
        (grace_until, now_dt.isoformat(), old["token_id"]),
    )
    try:
        old_scopes = json.loads(old["scopes"] or "[]")
    except json.JSONDecodeError:
        old_scopes = None
    new_tok = issue_node_token(
        conn,
        instance_id=old["instance_id"],
        role=old["role"],
        scopes=old_scopes,
        ttl_seconds=ttl_seconds,
        created_by=actor_instance,
        subject_id=old["subject_id"],
        rotated_from=old["token_id"],
        note=note or f"rotated from {old['token_id']}",
    )
    append_audit_log(
        conn, action="token.rotate", outcome="allow", actor_instance=actor_instance,
        token_id=new_tok["token_id"], resource=old["instance_id"],
        detail=f"old={old['token_id']} -> new={new_tok['token_id']}, grace_seconds={grace_seconds}",
        subject_id=old["subject_id"],
    )
    return {"rotated_from": old["token_id"], "grace_until": grace_until, **new_tok}


def revoke_node_token(conn: sqlite3.Connection, token_id: str, *, actor_instance: str = "admin") -> dict:
    old = conn.execute("SELECT * FROM node_tokens WHERE token_id=?", (str(token_id),)).fetchone()
    if old is None:
        raise ValueError(f"令牌不存在：{token_id}")
    now = _now()
    conn.execute(
        "UPDATE node_tokens SET status='revoked', revoked_at=? WHERE token_id=?",
        (now, old["token_id"]),
    )
    append_audit_log(
        conn, action="token.revoke", outcome="allow", actor_instance=actor_instance,
        token_id=old["token_id"], resource=old["instance_id"],
        detail=f"revoked token {old['token_id']}", subject_id=old["subject_id"], commit=False,
    )
    conn.commit()
    return {"token_id": old["token_id"], "instance_id": old["instance_id"], "status": "revoked", "revoked_at": now}


def list_node_tokens(conn: sqlite3.Connection, *, instance_id: str | None = None, include_revoked: bool = False) -> list[dict]:
    sql = ("SELECT token_id, instance_id, subject_id, role, scopes, status, "
           "expires_at, grace_until, rotated_from, created_at, created_by, "
           "last_used_at, revoked_at, note FROM node_tokens WHERE 1=1")
    args: list = []
    if instance_id:
        sql += " AND instance_id=?"
        args.append(instance_id)
    if not include_revoked:
        sql += " AND status='active'"
    sql += " ORDER BY created_at DESC"
    out = []
    for r in conn.execute(sql, args).fetchall():
        d = dict(r)
        try:
            d["scopes"] = json.loads(d.get("scopes") or "[]")
        except json.JSONDecodeError:
            d["scopes"] = []
        out.append(d)
    return out


def has_scope(principal: dict | None, required_scope: str) -> bool:
    if not principal:
        return False
    scopes = set(principal.get("scopes") or [])
    if "*" in scopes or required_scope in scopes:
        return True
    prefix = required_scope.partition(":")[0]
    if f"{prefix}:*" in scopes:
        return True
    return False


def grant_task_permission(
    conn: sqlite3.Connection,
    task_id: str,
    *,
    instance_id: str,
    granted_by: str,
    allowed_actions: list[str] | None = None,
    allowed_paths: list[str] | None = None,
    allowed_scopes: list[str] | None = None,
    max_cost_micro_yuan: int | None = None,
    max_model_calls: int | None = None,
    ttl_seconds: int | None = None,
) -> dict:
    """为指定任务和执行节点颁发最小权限任务级授权单。"""
    t = conn.execute("SELECT task_id, subject_id FROM tasks WHERE task_id=?", (task_id,)).fetchone()
    if t is None:
        raise ValueError(f"任务不存在：{task_id}")
    perm_id = f"tperm_{uuid.uuid4().hex[:12]}"
    now_dt = datetime.now(timezone.utc).astimezone()
    expires_at = ((now_dt + timedelta(seconds=int(ttl_seconds))).isoformat()
                  if ttl_seconds is not None and int(ttl_seconds) > 0 else None)
    actions = [str(a) for a in (allowed_actions or ["*"])]
    from companion_core import normalize_lease_path

    paths_norm = [normalize_lease_path(str(p)) if str(p) != "*" else "*"
                  for p in (allowed_paths or ["*"])]
    scopes = [str(s) for s in (allowed_scopes or ["*"])]
    conn.execute(
        "INSERT INTO task_permissions (perm_id, task_id, instance_id, allowed_actions, "
        "allowed_paths, allowed_scopes, max_cost_micro_yuan, max_model_calls, "
        "expires_at, granted_by, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (
            perm_id, task_id, str(instance_id),
            json.dumps(actions, ensure_ascii=False),
            json.dumps(paths_norm, ensure_ascii=False),
            json.dumps(scopes, ensure_ascii=False),
            int(max_cost_micro_yuan) if max_cost_micro_yuan is not None else None,
            int(max_model_calls) if max_model_calls is not None else None,
            expires_at, str(granted_by), now_dt.isoformat(),
        ),
    )
    append_audit_log(
        conn, action="task_perm.grant", outcome="allow", actor_instance=granted_by,
        resource=instance_id, task_id=task_id,
        detail=f"actions={actions}, paths={paths_norm}, scopes={scopes}",
        subject_id=t["subject_id"], commit=False,
    )
    conn.commit()
    return {
        "perm_id": perm_id,
        "task_id": task_id,
        "instance_id": instance_id,
        "allowed_actions": actions,
        "allowed_paths": paths_norm,
        "allowed_scopes": scopes,
        "expires_at": expires_at,
    }


def list_task_permissions(conn: sqlite3.Connection, task_id: str) -> list[dict]:
    rows = conn.execute(
        "SELECT * FROM task_permissions WHERE task_id=? ORDER BY created_at DESC",
        (task_id,),
    ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        for k in ("allowed_actions", "allowed_paths", "allowed_scopes"):
            try:
                d[k] = json.loads(d.get(k) or "[]")
            except json.JSONDecodeError:
                d[k] = []
        out.append(d)
    return out


def check_task_permission(
    conn: sqlite3.Connection,
    *,
    task_id: str,
    instance_id: str,
    action: str,
    target: str | None = None,
    required_scope: str | None = None,
) -> tuple[bool, str]:
    """校验实例在指定任务下是否具备该动作/路径/scope 的有效授权。"""
    t = conn.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
    if t is None:
        return False, f"任务不存在：{task_id}"
    if t["status"] in TASK_FINAL and action in ("write", "mkdir", "delete", "exec"):
        return False, f"任务 {task_id} 已终结（{t['status']}），拒绝变更"
    if t["assigned_scopes"] and required_scope:
        try:
            task_scopes = set(json.loads(t["assigned_scopes"] or "[]"))
        except json.JSONDecodeError:
            task_scopes = set()
        if task_scopes and "*" not in task_scopes and required_scope not in task_scopes:
            return False, f"任务 {task_id} 授权范围 {sorted(task_scopes)} 不含 {required_scope}"

    perms = conn.execute(
        "SELECT * FROM task_permissions WHERE task_id=? AND instance_id=? AND revoked_at IS NULL",
        (task_id, instance_id),
    ).fetchall()
    if not perms:
        # 若任务对其他节点显式颁发了授权单但没给当前节点，则拒绝；若完全没有 task_permissions，
        # 也要求请求方至少是任务的参与方（from_instance / to_instance / claimed_by）。
        any_perms = conn.execute(
            "SELECT 1 FROM task_permissions WHERE task_id=? AND revoked_at IS NULL",
            (task_id,),
        ).fetchone()
        if any_perms is not None:
            return False, f"实例 {instance_id} 未获得任务 {task_id} 的任务级授权"
        if instance_id not in (t["from_instance"], t["to_instance"], t["claimed_by"]):
            return False, f"实例 {instance_id} 不是任务 {task_id} 的参与方"
        return True, "participant_default"

    from companion_core import normalize_lease_path

    now_dt = datetime.now(timezone.utc).astimezone()
    norm_tgt = normalize_lease_path(target) if target else ""
    last_reason = "权限不匹配"
    for p in perms:
        exp = _parse_iso_dt(p["expires_at"])
        if exp is not None and now_dt >= exp:
            last_reason = f"任务授权 {p['perm_id']} 已过期"
            continue
        actions = set(json.loads(p["allowed_actions"] or '["*"]'))
        if "*" not in actions and action not in actions:
            last_reason = f"任务授权 {p['perm_id']} 不允许动作 {action}"
            continue
        scopes = set(json.loads(p["allowed_scopes"] or '["*"]'))
        if required_scope and "*" not in scopes and required_scope not in scopes:
            last_reason = f"任务授权 {p['perm_id']} 不允许 scope {required_scope}"
            continue
        if norm_tgt:
            patterns = json.loads(p["allowed_paths"] or '["*"]')
            matched = any(
                pat == "*" or norm_tgt == pat or norm_tgt.startswith(pat.rstrip("/") + "/")
                or fnmatch.fnmatch(norm_tgt, pat)
                for pat in patterns
            )
            if not matched:
                last_reason = f"任务授权 {p['perm_id']} 不允许目标 {norm_tgt}"
                continue
        return True, str(p["perm_id"])
    return False, last_reason


