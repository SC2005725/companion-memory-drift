"""共生 · Phase 2 Gateway 持久化存储与节点认证层（纯标准库 + SQLite WAL）。

定位与边界（严格遵守《总体建设方案与实施计划书 V1.0》§2.1 / §3.2）：
  - 本库是通信网关层的轻量中继与只读快照缓存（`gateway.db`）。
  - **不是第二主体核心库**：不持有本地正式记忆，不具备事件最终裁决权。
  - **独立部署**：不依赖 `companion_core.py` 或 `conversations.db`，可随 `gateway.py`
    单独部署在可控云主机或容器内。
"""
from __future__ import annotations

import hashlib
import json
import secrets
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

GATEWAY_SCHEMA = """
CREATE TABLE IF NOT EXISTS gw_nodes (
    node_id             TEXT PRIMARY KEY,
    subject_id          TEXT NOT NULL DEFAULT 'heci_001',
    role                TEXT NOT NULL,
    environment         TEXT NOT NULL,
    token_hash          TEXT NOT NULL,
    scopes              TEXT NOT NULL DEFAULT '[]',
    capabilities        TEXT NOT NULL DEFAULT '[]',
    status              TEXT NOT NULL DEFAULT 'active',
    started_at          TEXT NOT NULL,
    last_seen_at        TEXT NOT NULL,
    last_active_at      TEXT,
    last_sync_at        TEXT,
    runtime_health_json TEXT,
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_gw_nodes_token ON gw_nodes(token_hash);

CREATE TABLE IF NOT EXISTS gw_relay_events (
    seq                 INTEGER PRIMARY KEY AUTOINCREMENT,
    relay_id            TEXT UNIQUE NOT NULL,
    subject_id          TEXT NOT NULL DEFAULT 'heci_001',
    origin_node         TEXT NOT NULL,
    origin_event_id     TEXT NOT NULL,
    origin_seq          INTEGER,
    payload_json        TEXT NOT NULL,
    relay_status        TEXT NOT NULL DEFAULT 'buffered',
    attempts            INTEGER NOT NULL DEFAULT 0,
    last_error          TEXT,
    next_retry_at       TEXT NOT NULL,
    core_event_id       TEXT,
    core_cursor         INTEGER,
    adjudication_status TEXT NOT NULL DEFAULT 'pending',
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL,
    forwarded_at        TEXT,
    UNIQUE(subject_id, origin_node, origin_event_id)
);
CREATE INDEX IF NOT EXISTS ix_gw_relay_ev_due ON gw_relay_events(relay_status, next_retry_at, seq);

CREATE TABLE IF NOT EXISTS gw_cached_events (
    cursor              INTEGER PRIMARY KEY,
    event_id            TEXT UNIQUE NOT NULL,
    subject_id          TEXT NOT NULL,
    instance_id         TEXT,
    origin_node         TEXT,
    origin_event_id     TEXT,
    event_type          TEXT NOT NULL,
    event_content       TEXT NOT NULL,
    source_environment  TEXT NOT NULL,
    occurred_at         TEXT NOT NULL,
    recorded_at         TEXT NOT NULL,
    adjudication_status TEXT,
    feedback_status     TEXT,
    raw_json            TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_gw_cached_ev_sub ON gw_cached_events(subject_id, cursor);

CREATE TABLE IF NOT EXISTS gw_cached_verdicts (
    seq             INTEGER PRIMARY KEY,
    adjudication_id TEXT UNIQUE NOT NULL,
    event_id        TEXT NOT NULL,
    subject_id      TEXT NOT NULL DEFAULT 'heci_001',
    origin_node     TEXT,
    origin_event_id TEXT,
    decision        TEXT NOT NULL,
    adjudicated_by  TEXT NOT NULL,
    adjudicated_at  TEXT NOT NULL,
    note            TEXT,
    feedback_status TEXT NOT NULL DEFAULT 'pending',
    raw_json        TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_gw_verdicts_node ON gw_cached_verdicts(origin_node, feedback_status, seq);

CREATE TABLE IF NOT EXISTS gw_relay_tasks (
    seq               INTEGER PRIMARY KEY AUTOINCREMENT,
    relay_task_id     TEXT UNIQUE NOT NULL,
    subject_id        TEXT NOT NULL DEFAULT 'heci_001',
    from_instance     TEXT NOT NULL,
    to_instance       TEXT NOT NULL,
    client_request_id TEXT,
    payload_json      TEXT NOT NULL,
    relay_status      TEXT NOT NULL DEFAULT 'buffered',
    core_task_id      TEXT,
    attempts          INTEGER NOT NULL DEFAULT 0,
    last_error        TEXT,
    created_at        TEXT NOT NULL,
    updated_at        TEXT NOT NULL,
    forwarded_at      TEXT,
    UNIQUE(from_instance, client_request_id)
);
CREATE INDEX IF NOT EXISTS ix_gw_relay_task_status ON gw_relay_tasks(relay_status, seq);

CREATE TABLE IF NOT EXISTS gw_relay_proposals (
    seq               INTEGER PRIMARY KEY AUTOINCREMENT,
    relay_prop_id     TEXT UNIQUE NOT NULL,
    subject_id        TEXT NOT NULL DEFAULT 'heci_001',
    instance_id       TEXT NOT NULL,
    client_request_id TEXT,
    payload_json      TEXT NOT NULL,
    relay_status      TEXT NOT NULL DEFAULT 'buffered',
    core_candidate_id TEXT,
    attempts          INTEGER NOT NULL DEFAULT 0,
    last_error        TEXT,
    created_at        TEXT NOT NULL,
    updated_at        TEXT NOT NULL,
    forwarded_at      TEXT,
    UNIQUE(instance_id, client_request_id)
);

CREATE TABLE IF NOT EXISTS gw_snapshots (
    key          TEXT PRIMARY KEY,
    payload_json TEXT NOT NULL,
    updated_at   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS gw_sessions (
    session_id  TEXT PRIMARY KEY,
    subject_id  TEXT NOT NULL DEFAULT 'heci_001',
    source_node TEXT NOT NULL,
    title       TEXT,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL,
    last_seq    INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS gw_history_index (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    subject_id  TEXT NOT NULL DEFAULT 'heci_001',
    source_node TEXT NOT NULL,
    session_id  TEXT NOT NULL,
    event_id    TEXT,
    record_type TEXT NOT NULL,
    role        TEXT,
    content     TEXT NOT NULL,
    occurred_at TEXT NOT NULL,
    sync_status TEXT NOT NULL DEFAULT 'synced',
    dedup_key   TEXT,
    UNIQUE(source_node, dedup_key)
);
CREATE INDEX IF NOT EXISTS ix_gw_hist_time ON gw_history_index(subject_id, occurred_at, id);

CREATE TABLE IF NOT EXISTS gw_comm_logs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ts          TEXT NOT NULL,
    direction   TEXT NOT NULL,
    node_id     TEXT,
    method      TEXT NOT NULL,
    route       TEXT NOT NULL,
    status_code INTEGER NOT NULL,
    latency_ms  INTEGER,
    core_online INTEGER NOT NULL DEFAULT 0,
    detail      TEXT
);
CREATE INDEX IF NOT EXISTS ix_gw_comm_ts ON gw_comm_logs(id);

CREATE TABLE IF NOT EXISTS gw_meta (
    key        TEXT PRIMARY KEY,
    value      TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""

NODE_ROLES = ("local_core", "cloud_agent", "mobile", "admin")

DEFAULT_ROLE_SCOPES: dict[str, tuple[str, ...]] = {
    "local_core": ("*",),
    "cloud_agent": (
        "health:read", "subject:read", "state:read", "memory:read",
        "memory:propose", "events:read", "events:write", "verdicts:read",
        "verdicts:ack", "tasks:read", "tasks:write", "tasks:act",
        "cursor:read", "cursor:write", "history:read", "history:write",
        "node:heartbeat",
    ),
    "mobile": (
        "health:read", "subject:read", "state:read", "memory:read",
        "events:read", "tasks:read", "approvals:read", "approvals:decide",
        "history:read", "node:heartbeat", "chat:read",
    ),
    "admin": ("*",),
}


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat()


def hash_token(token: str) -> str:
    return hashlib.sha256(str(token).encode("utf-8")).hexdigest()


def connect(db_path: Path | str) -> sqlite3.Connection:
    p = Path(db_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(p)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def init_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(GATEWAY_SCHEMA)
    conn.commit()


def get_meta(conn: sqlite3.Connection, key: str, default: str | None = None) -> str | None:
    row = conn.execute("SELECT value FROM gw_meta WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


def set_meta(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO gw_meta (key, value, updated_at) VALUES (?,?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
        (key, str(value), now_iso()),
    )
    conn.commit()


# ---------------------------------------------------------------------------
# 节点身份与独立令牌认证
# ---------------------------------------------------------------------------

def register_node(
    conn: sqlite3.Connection,
    *,
    node_id: str,
    role: str,
    environment: str,
    subject_id: str = "heci_001",
    token: str | None = None,
    scopes: list[str] | None = None,
    capabilities: list[str] | None = None,
) -> dict:
    """注册或更新节点独立凭据（令牌以 SHA-256 摘要入库，不明文保存）。"""
    nid = str(node_id or "").strip()
    if not nid:
        raise ValueError("node_id 不能为空")
    r = str(role or "").strip().lower()
    if r not in NODE_ROLES:
        raise ValueError(f"无效节点角色 {role!r}，可选：{', '.join(NODE_ROLES)}")
    raw_token = (token or "").strip() or f"gw_{secrets.token_urlsafe(28)}"
    thash = hash_token(raw_token)
    eff_scopes = list(scopes) if scopes is not None else list(DEFAULT_ROLE_SCOPES[r])
    now = now_iso()

    existing = conn.execute("SELECT node_id FROM gw_nodes WHERE node_id=?", (nid,)).fetchone()
    if existing:
        conn.execute(
            "UPDATE gw_nodes SET subject_id=?, role=?, environment=?, token_hash=?, "
            "scopes=?, capabilities=?, status='active', updated_at=? WHERE node_id=?",
            (
                subject_id, r, environment, thash,
                json.dumps(eff_scopes, ensure_ascii=False),
                json.dumps(capabilities or [], ensure_ascii=False),
                now, nid,
            ),
        )
    else:
        conn.execute(
            "INSERT INTO gw_nodes ("
            "node_id, subject_id, role, environment, token_hash, scopes, capabilities, "
            "status, started_at, last_seen_at, created_at, updated_at"
            ") VALUES (?,?,?,?,?,?,?,'active',?,?,?,?)",
            (
                nid, subject_id, r, environment, thash,
                json.dumps(eff_scopes, ensure_ascii=False),
                json.dumps(capabilities or [], ensure_ascii=False),
                now, now, now, now,
            ),
        )
    conn.commit()
    return {
        "node_id": nid,
        "subject_id": subject_id,
        "role": r,
        "environment": environment,
        "scopes": eff_scopes,
        "token": raw_token,
    }


def authenticate_token(conn: sqlite3.Connection, token: str) -> dict | None:
    """校验节点令牌，返回节点上下文（含 scopes）或 None。"""
    tok = str(token or "").strip()
    if not tok:
        return None
    thash = hash_token(tok)
    row = conn.execute(
        "SELECT * FROM gw_nodes WHERE token_hash=? AND status='active'", (thash,)
    ).fetchone()
    if row is None:
        return None
    if not secrets.compare_digest(row["token_hash"], thash):
        return None
    d = dict(row)
    d["scopes"] = json.loads(d.get("scopes") or "[]")
    d["capabilities"] = json.loads(d.get("capabilities") or "[]")
    return d


def has_scope(node: dict, scope: str) -> bool:
    scopes = node.get("scopes") or []
    return "*" in scopes or scope in scopes


def record_node_heartbeat(
    conn: sqlite3.Connection,
    node_id: str,
    *,
    runtime_health: dict | None = None,
    active: bool = False,
    synced: bool = False,
) -> dict:
    row = conn.execute("SELECT * FROM gw_nodes WHERE node_id=?", (node_id,)).fetchone()
    if row is None:
        raise ValueError(f"未登记节点：{node_id}")
    now = now_iso()
    rh = json.dumps(runtime_health, ensure_ascii=False) if runtime_health is not None else row["runtime_health_json"]
    last_active = now if active else (
        (runtime_health or {}).get("last_active_at") if isinstance(runtime_health, dict) and runtime_health.get("last_active_at")
        else row["last_active_at"]
    )
    last_sync = now if synced else row["last_sync_at"]
    conn.execute(
        "UPDATE gw_nodes SET last_seen_at=?, last_active_at=?, last_sync_at=?, "
        "runtime_health_json=?, updated_at=? WHERE node_id=?",
        (now, last_active, last_sync, rh, now, node_id),
    )
    conn.commit()
    return {"node_id": node_id, "last_seen_at": now, "last_active_at": last_active}


def list_nodes(
    conn: sqlite3.Connection,
    *,
    subject_id: str = "heci_001",
    online_window_s: int = 180,
) -> list[dict]:
    now_dt = datetime.now(timezone.utc).astimezone()
    rows = conn.execute(
        "SELECT node_id, subject_id, role, environment, scopes, capabilities, "
        "status, started_at, last_seen_at, last_active_at, last_sync_at, runtime_health_json "
        "FROM gw_nodes WHERE subject_id=? ORDER BY started_at",
        (subject_id,),
    ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        try:
            seen_dt = datetime.fromisoformat(d["last_seen_at"])
            age = max(0.0, (now_dt - seen_dt).total_seconds())
        except (TypeError, ValueError):
            age = 1e9
        d["online"] = age <= online_window_s and d["status"] == "active"
        d["idle_seconds"] = round(age, 1)
        d["scopes"] = json.loads(d.get("scopes") or "[]")
        d["capabilities"] = json.loads(d.get("capabilities") or "[]")
        rh_raw = d.pop("runtime_health_json", None)
        d["runtime_health"] = json.loads(rh_raw) if rh_raw else None
        out.append(d)
    return out


# ---------------------------------------------------------------------------
# 离线事件中继队列 & 只读事件/裁决镜像
# ---------------------------------------------------------------------------

def buffer_relay_event(conn: sqlite3.Connection, payload: dict, *, subject_id: str = "heci_001") -> dict:
    """持久化一条待转发给 Local Core 的事件（幂等：subject+origin_node+origin_event_id）。"""
    iid = str(payload.get("instance_id") or "").strip()
    onode = str(payload.get("origin_node") or iid).strip()
    oeid = str(payload.get("origin_event_id") or "").strip() or f"oevt_{uuid.uuid4().hex[:12]}"
    if not onode:
        raise ValueError("缺少 origin_node / instance_id")

    dup = conn.execute(
        "SELECT * FROM gw_relay_events WHERE subject_id=? AND origin_node=? AND origin_event_id=?",
        (subject_id, onode, oeid),
    ).fetchone()
    if dup:
        return {**dict(dup), "created": False}

    now = now_iso()
    relay_id = f"rly_{uuid.uuid4().hex[:12]}"
    pl = {**payload, "origin_node": onode, "origin_event_id": oeid}
    oseq = payload.get("origin_seq")
    conn.execute(
        "INSERT INTO gw_relay_events ("
        "relay_id, subject_id, origin_node, origin_event_id, origin_seq, "
        "payload_json, relay_status, attempts, next_retry_at, created_at, updated_at"
        ") VALUES (?,?,?,?,?,?,'buffered',0,?,?,?)",
        (
            relay_id, subject_id, onode, oeid,
            int(oseq) if oseq is not None else None,
            json.dumps(pl, ensure_ascii=False), now, now, now,
        ),
    )
    row = conn.execute(
        "SELECT * FROM gw_relay_events WHERE relay_id=?", (relay_id,)
    ).fetchone()
    # 同步索引入统一历史时间线（标注 sync_status='buffered'）
    add_history_entry(
        conn,
        subject_id=subject_id,
        source_node=onode,
        session_id=str(payload.get("session_id") or f"node:{onode}"),
        event_id=oeid,
        record_type=str(payload.get("event_type") or "experience"),
        role="assistant" if onode.endswith("muse") else "node",
        content=str(payload.get("content") or ""),
        occurred_at=str(payload.get("occurred_at") or now),
        sync_status="buffered",
        dedup_key=f"relay:{oeid}",
        commit=False,
    )
    conn.commit()
    return {**dict(row), "created": True}


def mark_relay_event_forwarded(
    conn: sqlite3.Connection,
    relay_id: str,
    *,
    core_event_id: str,
    core_cursor: int | None = None,
    adjudication_status: str = "pending",
) -> None:
    now = now_iso()
    row = conn.execute(
        "SELECT origin_node, origin_event_id FROM gw_relay_events WHERE relay_id=?",
        (relay_id,),
    ).fetchone()
    conn.execute(
        "UPDATE gw_relay_events SET relay_status='forwarded', core_event_id=?, "
        "core_cursor=?, adjudication_status=?, forwarded_at=?, updated_at=?, "
        "last_error=NULL WHERE relay_id=?",
        (core_event_id, core_cursor, adjudication_status, now, now, relay_id),
    )
    if row:
        conn.execute(
            "UPDATE gw_history_index SET event_id=?, sync_status='synced' "
            "WHERE source_node=? AND dedup_key=?",
            (core_event_id, row["origin_node"], f"relay:{row['origin_event_id']}"),
        )
    conn.commit()


def mark_relay_event_retry(conn: sqlite3.Connection, relay_id: str, error: str, *, backoff_s: float = 15.0) -> None:
    now_dt = datetime.now(timezone.utc).astimezone()
    row = conn.execute("SELECT attempts FROM gw_relay_events WHERE relay_id=?", (relay_id,)).fetchone()
    att = (int(row["attempts"]) if row else 0) + 1
    next_at = (now_dt + timedelta(seconds=min(backoff_s * (2 ** min(att - 1, 5)), 300.0))).isoformat()
    conn.execute(
        "UPDATE gw_relay_events SET attempts=?, last_error=?, next_retry_at=?, updated_at=? WHERE relay_id=?",
        (att, error[:400], next_at, now_dt.isoformat(), relay_id),
    )
    conn.commit()


def list_buffered_relay_events(conn: sqlite3.Connection, *, limit: int = 50, ignore_backoff: bool = False) -> list[dict]:
    now_dt = datetime.now(timezone.utc).astimezone()
    rows = conn.execute(
        "SELECT * FROM gw_relay_events WHERE relay_status='buffered' ORDER BY seq ASC"
    ).fetchall()
    out = []
    for r in rows:
        if not ignore_backoff:
            try:
                nr = datetime.fromisoformat(r["next_retry_at"])
                if nr > now_dt:
                    continue
            except ValueError:
                pass
        d = dict(r)
        d["payload"] = json.loads(d["payload_json"])
        out.append(d)
        if len(out) >= limit:
            break
    return out


def upsert_cached_events(conn: sqlite3.Connection, events: list[dict]) -> int:
    if not events:
        return 0
    for ev in events:
        cursor = int(ev["cursor"])
        conn.execute(
            "INSERT INTO gw_cached_events ("
            "cursor, event_id, subject_id, instance_id, origin_node, origin_event_id, "
            "event_type, event_content, source_environment, occurred_at, recorded_at, "
            "adjudication_status, feedback_status, raw_json"
            ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(cursor) DO UPDATE SET "
            "adjudication_status=excluded.adjudication_status, "
            "feedback_status=excluded.feedback_status, raw_json=excluded.raw_json",
            (
                cursor,
                ev["event_id"],
                ev.get("subject_id") or "heci_001",
                ev.get("instance_id"),
                ev.get("origin_node") or ev.get("instance_id"),
                ev.get("origin_event_id") or ev["event_id"],
                ev["event_type"],
                ev["event_content"],
                ev["source_environment"],
                ev["occurred_at"],
                ev["recorded_at"],
                ev.get("adjudication_status") or "pending",
                ev.get("feedback_status") or "none",
                json.dumps(ev, ensure_ascii=False),
            ),
        )
        add_history_entry(
            conn,
            subject_id=ev.get("subject_id") or "heci_001",
            source_node=str(ev.get("origin_node") or ev.get("instance_id") or "unknown"),
            session_id=f"node:{ev.get('origin_node') or ev.get('instance_id') or 'unknown'}",
            event_id=ev["event_id"],
            record_type=ev["event_type"],
            role="event",
            content=ev["event_content"],
            occurred_at=ev["occurred_at"],
            sync_status="synced",
            dedup_key=f"core:{ev['event_id']}",
            commit=False,
        )
    conn.commit()
    return len(events)


def query_cached_events(
    conn: sqlite3.Connection,
    *,
    subject_id: str = "heci_001",
    since_cursor: int = 0,
    limit: int = 100,
    exclude_instance: str | None = None,
    exclude_origin: str | None = None,
) -> tuple[int, list[dict]]:
    max_row = conn.execute(
        "SELECT COALESCE(MAX(cursor), 0) AS c FROM gw_cached_events WHERE subject_id=?",
        (subject_id,),
    ).fetchone()
    latest = int(max_row["c"]) if max_row else 0
    sql = "SELECT raw_json FROM gw_cached_events WHERE subject_id=? AND cursor>?"
    args: list = [subject_id, int(since_cursor)]
    if exclude_instance:
        sql += " AND (instance_id IS NULL OR instance_id<>?) AND (origin_node IS NULL OR origin_node<>?)"
        args.extend([exclude_instance, exclude_instance])
    if exclude_origin and exclude_origin != exclude_instance:
        sql += " AND (origin_node IS NULL OR origin_node<>?)"
        args.append(exclude_origin)
    sql += " ORDER BY cursor ASC LIMIT ?"
    args.append(max(1, min(int(limit), 500)))
    rows = conn.execute(sql, args).fetchall()
    return latest, [json.loads(r["raw_json"]) for r in rows]


def upsert_cached_verdicts(conn: sqlite3.Connection, verdicts: list[dict]) -> int:
    if not verdicts:
        return 0
    for v in verdicts:
        conn.execute(
            "INSERT INTO gw_cached_verdicts ("
            "seq, adjudication_id, event_id, subject_id, origin_node, origin_event_id, "
            "decision, adjudicated_by, adjudicated_at, note, feedback_status, raw_json"
            ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(adjudication_id) DO UPDATE SET "
            "decision=excluded.decision, note=excluded.note, "
            "feedback_status=CASE WHEN gw_cached_verdicts.feedback_status='acked_at_core' "
            "THEN 'acked_at_core' ELSE excluded.feedback_status END, "
            "raw_json=excluded.raw_json",
            (
                int(v["seq"]),
                v["adjudication_id"],
                v["event_id"],
                v.get("subject_id") or "heci_001",
                v.get("origin_node"),
                v.get("origin_event_id"),
                v["decision"],
                v["adjudicated_by"],
                v["adjudicated_at"],
                v.get("note"),
                v.get("feedback_status") or "pending",
                json.dumps(v, ensure_ascii=False),
            ),
        )
        conn.execute(
            "UPDATE gw_relay_events SET adjudication_status=? "
            "WHERE core_event_id=? OR (origin_node=? AND origin_event_id=?)",
            (v["decision"], v["event_id"], v.get("origin_node") or "", v.get("origin_event_id") or ""),
        )
    conn.commit()
    return len(verdicts)


def query_cached_verdicts(
    conn: sqlite3.Connection,
    *,
    origin_node: str | None = None,
    since_seq: int = 0,
    only_unacked: bool = False,
    limit: int = 100,
) -> list[dict]:
    sql = "SELECT raw_json, feedback_status FROM gw_cached_verdicts WHERE seq>?"
    args: list = [int(since_seq)]
    if origin_node:
        sql += " AND origin_node=?"
        args.append(origin_node)
    if only_unacked:
        sql += " AND feedback_status='pending'"
    sql += " ORDER BY seq ASC LIMIT ?"
    args.append(max(1, min(int(limit), 500)))
    out = []
    for r in conn.execute(sql, args).fetchall():
        d = json.loads(r["raw_json"])
        d["feedback_status"] = r["feedback_status"]
        out.append(d)
    return out


# ---------------------------------------------------------------------------
# 任务缓冲、只读状态快照、会话历史索引与通信日志
# ---------------------------------------------------------------------------

def buffer_relay_task(conn: sqlite3.Connection, payload: dict) -> dict:
    from_iid = str(payload.get("from_instance") or "").strip()
    to_iid = str(payload.get("to_instance") or "").strip()
    if not from_iid or not to_iid:
        raise ValueError("缺少 from_instance / to_instance")
    crid = payload.get("client_request_id") or f"gwtask_{uuid.uuid4().hex[:12]}"
    dup = conn.execute(
        "SELECT * FROM gw_relay_tasks WHERE from_instance=? AND client_request_id=?",
        (from_iid, crid),
    ).fetchone()
    if dup:
        return {**dict(dup), "created": False}
    now = now_iso()
    rtid = f"rtsk_{uuid.uuid4().hex[:12]}"
    pl = {**payload, "client_request_id": crid}
    conn.execute(
        "INSERT INTO gw_relay_tasks ("
        "relay_task_id, subject_id, from_instance, to_instance, client_request_id, "
        "payload_json, relay_status, attempts, created_at, updated_at"
        ") VALUES (?,'heci_001',?,?,?,?,'buffered',0,?,?)",
        (rtid, from_iid, to_iid, crid, json.dumps(pl, ensure_ascii=False), now, now),
    )
    conn.commit()
    row = conn.execute("SELECT * FROM gw_relay_tasks WHERE relay_task_id=?", (rtid,)).fetchone()
    return {**dict(row), "created": True}


def buffer_relay_proposal(conn: sqlite3.Connection, payload: dict) -> dict:
    iid = str(payload.get("instance_id") or "").strip()
    if not iid:
        raise ValueError("缺少 instance_id")
    crid = payload.get("client_request_id") or f"gwprop_{uuid.uuid4().hex[:12]}"
    dup = conn.execute(
        "SELECT * FROM gw_relay_proposals WHERE instance_id=? AND client_request_id=?",
        (iid, crid),
    ).fetchone()
    if dup:
        return {**dict(dup), "created": False}
    now = now_iso()
    rpid = f"rprp_{uuid.uuid4().hex[:12]}"
    pl = {**payload, "client_request_id": crid}
    conn.execute(
        "INSERT INTO gw_relay_proposals ("
        "relay_prop_id, subject_id, instance_id, client_request_id, payload_json, "
        "relay_status, attempts, created_at, updated_at"
        ") VALUES (?,'heci_001',?,?,?,'buffered',0,?,?)",
        (rpid, iid, crid, json.dumps(pl, ensure_ascii=False), now, now),
    )
    conn.commit()
    row = conn.execute("SELECT * FROM gw_relay_proposals WHERE relay_prop_id=?", (rpid,)).fetchone()
    return {**dict(row), "created": True}


def save_snapshot(conn: sqlite3.Connection, key: str, payload: dict) -> None:
    conn.execute(
        "INSERT INTO gw_snapshots (key, payload_json, updated_at) VALUES (?,?,?) "
        "ON CONFLICT(key) DO UPDATE SET payload_json=excluded.payload_json, updated_at=excluded.updated_at",
        (key, json.dumps(payload, ensure_ascii=False), now_iso()),
    )
    conn.commit()


def load_snapshot(conn: sqlite3.Connection, key: str) -> tuple[dict | None, str | None]:
    row = conn.execute("SELECT payload_json, updated_at FROM gw_snapshots WHERE key=?", (key,)).fetchone()
    if row is None:
        return None, None
    return json.loads(row["payload_json"]), row["updated_at"]


def add_history_entry(
    conn: sqlite3.Connection,
    *,
    subject_id: str = "heci_001",
    source_node: str,
    session_id: str,
    event_id: str | None = None,
    record_type: str = "message",
    role: str = "assistant",
    content: str,
    occurred_at: str | None = None,
    sync_status: str = "synced",
    dedup_key: str | None = None,
    commit: bool = True,
) -> None:
    now = now_iso()
    occ = occurred_at or now
    conn.execute(
        "INSERT INTO gw_sessions (session_id, subject_id, source_node, created_at, updated_at, last_seq) "
        "VALUES (?,?,?,?,?,1) ON CONFLICT(session_id) DO UPDATE SET "
        "updated_at=excluded.updated_at, last_seq=gw_sessions.last_seq+1",
        (session_id, subject_id, source_node, occ, now),
    )
    conn.execute(
        "INSERT OR IGNORE INTO gw_history_index ("
        "subject_id, source_node, session_id, event_id, record_type, role, "
        "content, occurred_at, sync_status, dedup_key"
        ") VALUES (?,?,?,?,?,?,?,?,?,?)",
        (subject_id, source_node, session_id, event_id, record_type, role,
         content[:4000], occ, sync_status, dedup_key),
    )
    if commit:
        conn.commit()


def list_history(
    conn: sqlite3.Connection,
    *,
    subject_id: str = "heci_001",
    session_id: str | None = None,
    source_node: str | None = None,
    limit: int = 100,
) -> list[dict]:
    sql = "SELECT * FROM gw_history_index WHERE subject_id=?"
    args: list = [subject_id]
    if session_id:
        sql += " AND session_id=?"
        args.append(session_id)
    if source_node:
        sql += " AND source_node=?"
        args.append(source_node)
    sql += " ORDER BY occurred_at DESC, id DESC LIMIT ?"
    args.append(max(1, min(int(limit), 500)))
    rows = conn.execute(sql, args).fetchall()
    return [dict(r) for r in reversed(rows)]


def log_comm(
    conn: sqlite3.Connection,
    *,
    direction: str,
    node_id: str | None,
    method: str,
    route: str,
    status_code: int,
    latency_ms: int | None = None,
    core_online: bool = False,
    detail: str | None = None,
) -> None:
    conn.execute(
        "INSERT INTO gw_comm_logs (ts, direction, node_id, method, route, "
        "status_code, latency_ms, core_online, detail) VALUES (?,?,?,?,?,?,?,?,?)",
        (now_iso(), direction, node_id, method, route, int(status_code),
         latency_ms, 1 if core_online else 0, (detail or "")[:400] or None),
    )
    conn.commit()


def gateway_status(conn: sqlite3.Connection, *, core_online: bool, core_url: str | None) -> dict:
    ev_counts = {"buffered": 0, "forwarded": 0, "dead": 0}
    for r in conn.execute("SELECT relay_status, COUNT(*) AS n FROM gw_relay_events GROUP BY relay_status"):
        ev_counts[str(r["relay_status"])] = int(r["n"])
    task_counts = {"buffered": 0, "forwarded": 0, "dead": 0}
    for r in conn.execute("SELECT relay_status, COUNT(*) AS n FROM gw_relay_tasks GROUP BY relay_status"):
        task_counts[str(r["relay_status"])] = int(r["n"])
    prop_counts = {"buffered": 0, "forwarded": 0, "dead": 0}
    for r in conn.execute("SELECT relay_status, COUNT(*) AS n FROM gw_relay_proposals GROUP BY relay_status"):
        prop_counts[str(r["relay_status"])] = int(r["n"])
    cached_ev_n = conn.execute("SELECT COUNT(*) FROM gw_cached_events").fetchone()[0]
    cached_v_n = conn.execute("SELECT COUNT(*) FROM gw_cached_verdicts").fetchone()[0]
    hist_n = conn.execute("SELECT COUNT(*) FROM gw_history_index").fetchone()[0]
    recent_logs = [
        dict(r) for r in conn.execute(
            "SELECT * FROM gw_comm_logs ORDER BY id DESC LIMIT 20"
        ).fetchall()
    ]
    return {
        "service": "companion-gateway",
        "core_online": bool(core_online),
        "core_configured": bool(core_url),
        "relay_events": ev_counts,
        "relay_tasks": task_counts,
        "relay_proposals": prop_counts,
        "cached_events_count": int(cached_ev_n),
        "cached_verdicts_count": int(cached_v_n),
        "history_count": int(hist_n),
        "nodes": list_nodes(conn),
        "recent_comm_logs": recent_logs,
    }
