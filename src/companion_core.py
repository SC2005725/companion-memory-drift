"""共生 · Phase 1：主体身份与统一事件账本（跨环境主体连续性的第一层）。

## 这个文件解决什么问题

《共生 Companion 独立测试版本推进方案 V1.0》第二章第一层要求：

> 一个主体只有一个唯一身份。Muse 中的鹤辞和 DSH 中的鹤辞
> 不能被创建成两个互不相关的主体。

而现在代码里**没有主体 ID**：`conversations` 表是用 `persona_name` +
`persona_sha256` 认身份的。人格文件改一个标点，哈希就变，跨环境一比就
会被判成「不是同一个主体」。所以要先立一个**稳定、与内容无关**的 `subject_id`，
每个运行环境再领一个 `instance_id`。

## 为什么不改现有数据库

方案风险 7 写明：**独立测试分支、独立数据库、适配器接入、回滚机制，
禁止直接替换现有记忆核心。**

所以本模块自带一个完全独立的库 `core/companion_core.db`，
`conversation/conversations.db` 一个字节都不动。将来验证通过，再由适配器
把两边对上，而不是反过来改老库。

## 字段口径（严格按方案 3.4 / 6.4）

事件账本字段：`event_id / subject_id / instance_id / event_type /
event_content / occurred_at / recorded_at / source_environment /
participants / task_id / result / provenance / version`

原则：
- **追加式**：不删不静默改。纠错用 `supersedes` 指向前一版。
- **可追溯**：每条事件都记 `source_environment` 与 `provenance`。
- **幂等**：同一个 `dedup_key` 重复写入只算一次（方案 6.5 要求）。

用法：
    python src\\core_cli.py init
    python src\\core_cli.py register --env dsh
    python src\\core_cli.py append --env dsh --type experience --content "今天聊了夜班的事"
    python src\\core_cli.py list
    python src\\core_cli.py export
"""
from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import secrets
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

# 独立库：和 conversations.db 完全分开
CORE_DIR = Path(__file__).resolve().parent.parent / "core"
CORE_DB = CORE_DIR / "companion_core.db"

DEFAULT_SUBJECT_ID = "heci_001"      # 方案 2.1 第三层给的示例口径
DEFAULT_SUBJECT_NAME = "鹤辞"

SCHEMA = """
CREATE TABLE IF NOT EXISTS schema_meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS subjects (
    subject_id   TEXT PRIMARY KEY,
    name         TEXT NOT NULL,
    created_at   TEXT NOT NULL,
    version      INTEGER NOT NULL DEFAULT 1,
    note         TEXT
);

CREATE TABLE IF NOT EXISTS instances (
    instance_id      TEXT PRIMARY KEY,
    subject_id       TEXT NOT NULL REFERENCES subjects(subject_id),
    environment      TEXT NOT NULL,
    started_at       TEXT NOT NULL,
    last_seen_at     TEXT NOT NULL,
    capabilities     TEXT
);

CREATE TABLE IF NOT EXISTS subject_events (
    event_id            TEXT PRIMARY KEY,
    subject_id          TEXT NOT NULL REFERENCES subjects(subject_id),
    instance_id         TEXT,
    event_type          TEXT NOT NULL,
    event_content       TEXT NOT NULL,
    occurred_at         TEXT NOT NULL,
    recorded_at         TEXT NOT NULL,
    source_environment  TEXT NOT NULL,
    participants        TEXT,
    task_id             TEXT,
    result              TEXT,
    provenance          TEXT,
    version             INTEGER NOT NULL DEFAULT 1,
    supersedes          TEXT,
    dedup_key           TEXT,
    origin_node         TEXT,
    origin_event_id     TEXT,
    origin_seq          INTEGER,
    out_of_order        INTEGER NOT NULL DEFAULT 0,
    ingest_status       TEXT NOT NULL DEFAULT 'received',
    adjudication_status TEXT NOT NULL DEFAULT 'pending',
    adjudicated_at      TEXT,
    adjudicated_by      TEXT,
    adjudication_note   TEXT,
    feedback_status     TEXT NOT NULL DEFAULT 'none',
    feedback_at         TEXT,
    feedback_ack_at     TEXT
);

CREATE UNIQUE INDEX IF NOT EXISTS ux_events_dedup
    ON subject_events(subject_id, instance_id, dedup_key);

CREATE INDEX IF NOT EXISTS ix_events_subject_time
    ON subject_events(subject_id, recorded_at);

CREATE TABLE IF NOT EXISTS event_adjudications (
    seq             INTEGER PRIMARY KEY AUTOINCREMENT,
    adjudication_id TEXT UNIQUE NOT NULL,
    event_id        TEXT NOT NULL REFERENCES subject_events(event_id),
    subject_id      TEXT NOT NULL REFERENCES subjects(subject_id),
    origin_node     TEXT,
    origin_event_id TEXT,
    decision        TEXT NOT NULL,
    adjudicated_by  TEXT NOT NULL,
    adjudicated_at  TEXT NOT NULL,
    note            TEXT,
    accepted_parts  TEXT,
    rejected_parts  TEXT,
    candidate_id    TEXT,
    feedback_status TEXT NOT NULL DEFAULT 'pending',
    feedback_ack_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_adj_event ON event_adjudications(event_id, seq);
CREATE INDEX IF NOT EXISTS ix_adj_origin ON event_adjudications(origin_node, feedback_status, seq);

CREATE TABLE IF NOT EXISTS sync_dead_letters (
    dead_id            TEXT PRIMARY KEY,
    subject_id         TEXT NOT NULL REFERENCES subjects(subject_id),
    origin_node        TEXT NOT NULL,
    origin_event_id    TEXT,
    event_type         TEXT,
    payload            TEXT NOT NULL,
    error              TEXT NOT NULL,
    attempts           INTEGER NOT NULL DEFAULT 1,
    status             TEXT NOT NULL DEFAULT 'dead',
    created_at         TEXT NOT NULL,
    updated_at         TEXT NOT NULL,
    recovered_at       TEXT,
    recovered_event_id TEXT,
    note               TEXT
);
CREATE INDEX IF NOT EXISTS ix_dead_status ON sync_dead_letters(subject_id, status, created_at);

CREATE TABLE IF NOT EXISTS memory_candidates (
    candidate_id       TEXT PRIMARY KEY,
    subject_id         TEXT NOT NULL REFERENCES subjects(subject_id),
    instance_id        TEXT,
    source_environment TEXT NOT NULL,
    client_request_id  TEXT,
    created_at         TEXT NOT NULL,
    status             TEXT NOT NULL DEFAULT 'pending',
    note               TEXT,
    items              TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS ux_cand_idem
    ON memory_candidates(subject_id, instance_id, client_request_id);

CREATE TABLE IF NOT EXISTS sync_cursors (
    subject_id  TEXT NOT NULL REFERENCES subjects(subject_id),
    instance_id TEXT NOT NULL,
    peer        TEXT NOT NULL,
    cursor      INTEGER NOT NULL DEFAULT 0,
    updated_at  TEXT NOT NULL,
    PRIMARY KEY (subject_id, instance_id, peer)
);

CREATE TABLE IF NOT EXISTS tasks (
    task_id           TEXT PRIMARY KEY,
    subject_id        TEXT NOT NULL REFERENCES subjects(subject_id),
    from_instance     TEXT NOT NULL,
    to_instance       TEXT NOT NULL,
    status            TEXT NOT NULL,
    title             TEXT NOT NULL,
    detail            TEXT,
    context           TEXT,
    created_at        TEXT NOT NULL,
    updated_at        TEXT NOT NULL,
    rounds            INTEGER NOT NULL DEFAULT 0,
    max_rounds        INTEGER NOT NULL DEFAULT 3,
    risk              TEXT,
    result            TEXT,
    client_request_id TEXT
);

CREATE UNIQUE INDEX IF NOT EXISTS ux_task_idem
    ON tasks(subject_id, from_instance, client_request_id);

CREATE TABLE IF NOT EXISTS task_events (
    seq             INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id         TEXT NOT NULL REFERENCES tasks(task_id),
    at              TEXT NOT NULL,
    actor_instance  TEXT NOT NULL,
    action          TEXT NOT NULL,
    note            TEXT,
    status_after    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS file_leases (
    path         TEXT PRIMARY KEY,
    instance_id  TEXT NOT NULL,
    task_id      TEXT,
    acquired_at  TEXT NOT NULL,
    expires_at   TEXT NOT NULL,
    note         TEXT
);

CREATE TABLE IF NOT EXISTS file_lease_epochs (
    path  TEXT PRIMARY KEY,
    epoch INTEGER NOT NULL
);

-- CE-4 档一（2026-11-08，调研报告 §四）：高危动作审批单。
-- 生命周期：pending →（老板批）approved →（随请求消费，单次）consumed
--                    ↘（老板否）denied        ↘（24h 没批）expired
-- 批准的是「动作+目标」二元组，消费时必须完全对得上（目标走
-- normalize_lease_path 规范化，路径变体视为同一目标）。
CREATE TABLE IF NOT EXISTS approvals (
    approval_id TEXT PRIMARY KEY,
    subject_id  TEXT,
    instance_id TEXT,
    action      TEXT NOT NULL,
    target      TEXT NOT NULL,
    risk        TEXT NOT NULL DEFAULT 'high',
    reason      TEXT,
    status      TEXT NOT NULL DEFAULT 'pending',
    created_at  TEXT NOT NULL,
    decided_at  TEXT,
    decided_by  TEXT,
    note        TEXT
);

-- 中枢制 v2（2026-11-08，借鉴 dsh-superagent Effects）：持久化副作用队列。
-- 一切对外动作（ntfy 推送/微信出站/回云端通知）先进这里，再由 worker 执行：
--   · 同 kind+dedup_key 的 pending 自动合并（重复动作只留最新 payload）
--   · 失败指数退避重试（2^n 秒，封顶 300s），连续 MAX 次 → dead（可人工重派）
--   · 处理器抛 Later → 延迟重排且不计失败（"现在不方便"≠"坏了"）
--   · 每 kind 一条健康记录见 component_health（唯一写者=本队列执行器）
CREATE TABLE IF NOT EXISTS effects (
    effect_id   TEXT PRIMARY KEY,
    kind        TEXT NOT NULL,
    dedup_key   TEXT,
    payload     TEXT NOT NULL,
    status      TEXT NOT NULL DEFAULT 'pending',
    attempts    INTEGER NOT NULL DEFAULT 0,
    next_run_at TEXT,
    last_error  TEXT,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_effects_due ON effects(status, next_run_at);

-- HealthBoard（借鉴同源）：每部件一条健康记录，**唯一写者=部件自己**。
-- 看板读它就知道"哪个零件不健康"，不用看进程死活。
CREATE TABLE IF NOT EXISTS component_health (
    component    TEXT PRIMARY KEY,
    status       TEXT NOT NULL,
    detail       TEXT,
    updated_at   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS candidate_decisions (
    decision_id    TEXT PRIMARY KEY,
    candidate_id   TEXT NOT NULL REFERENCES memory_candidates(candidate_id),
    at             TEXT NOT NULL,
    decision       TEXT NOT NULL,
    note           TEXT,
    matched        TEXT,
    memory_version TEXT
);

-- 处方 A（2026-11-08）：经历提炼的扫描游标。单行表（id 恒为 1），
-- 记住"对话扫描到哪个 seq 了"，重启不清零、重扫不重复提案。
CREATE TABLE IF NOT EXISTS episode_scan_state (
    id         INTEGER PRIMARY KEY CHECK (id = 1),
    last_seq   INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT
);

-- Phase 4（§3.5）：节点独立令牌与最小权限
CREATE TABLE IF NOT EXISTS node_tokens (
    token_id      TEXT PRIMARY KEY,
    token_hash    TEXT UNIQUE NOT NULL,
    instance_id   TEXT NOT NULL,
    subject_id    TEXT NOT NULL DEFAULT 'heci_001',
    role          TEXT NOT NULL,
    scopes        TEXT NOT NULL DEFAULT '[]',
    status        TEXT NOT NULL DEFAULT 'active',
    expires_at    TEXT,
    grace_until   TEXT,
    rotated_from  TEXT,
    created_at    TEXT NOT NULL,
    created_by    TEXT NOT NULL DEFAULT 'admin',
    last_used_at  TEXT,
    revoked_at    TEXT,
    note          TEXT
);
CREATE INDEX IF NOT EXISTS ix_node_tokens_inst ON node_tokens(instance_id, status);

-- Phase 4（§3.5 / §3.7）：任务级授权清单
CREATE TABLE IF NOT EXISTS task_permissions (
    perm_id             TEXT PRIMARY KEY,
    task_id             TEXT NOT NULL REFERENCES tasks(task_id),
    instance_id         TEXT NOT NULL,
    allowed_actions     TEXT NOT NULL DEFAULT '["*"]',
    allowed_paths       TEXT NOT NULL DEFAULT '["*"]',
    allowed_scopes      TEXT NOT NULL DEFAULT '["*"]',
    max_cost_micro_yuan INTEGER,
    max_model_calls     INTEGER,
    expires_at          TEXT,
    granted_by          TEXT NOT NULL,
    created_at          TEXT NOT NULL,
    revoked_at          TEXT
);
CREATE INDEX IF NOT EXISTS ix_task_perm_lookup ON task_permissions(task_id, instance_id);

-- Phase 4（§3.5）：安全与操作审计日志（追加只读）
CREATE TABLE IF NOT EXISTS audit_logs (
    seq            INTEGER PRIMARY KEY AUTOINCREMENT,
    audit_id       TEXT UNIQUE NOT NULL,
    at             TEXT NOT NULL,
    subject_id     TEXT NOT NULL DEFAULT 'heci_001',
    actor_instance TEXT,
    actor_role     TEXT,
    token_id       TEXT,
    action         TEXT NOT NULL,
    resource       TEXT,
    task_id        TEXT,
    outcome        TEXT NOT NULL,
    status_code    INTEGER,
    detail         TEXT
);
CREATE INDEX IF NOT EXISTS ix_audit_at ON audit_logs(seq DESC);
CREATE INDEX IF NOT EXISTS ix_audit_actor ON audit_logs(actor_instance, action, seq DESC);

-- Phase 4（§3.6）：统一模型注册表、健康/熔断状态、跨节点费用账本
CREATE TABLE IF NOT EXISTS model_registry (
    model_id         TEXT PRIMARY KEY,
    provider         TEXT NOT NULL,
    kind             TEXT NOT NULL,
    model_name       TEXT NOT NULL,
    base_url         TEXT,
    api_key_env      TEXT,
    tier             TEXT NOT NULL DEFAULT 'main',
    purposes         TEXT NOT NULL DEFAULT '["chat"]',
    fallback_models  TEXT NOT NULL DEFAULT '[]',
    pricing_json     TEXT NOT NULL DEFAULT '{}',
    cost_source      TEXT NOT NULL DEFAULT 'estimated',
    priority         INTEGER NOT NULL DEFAULT 100,
    enabled          INTEGER NOT NULL DEFAULT 1,
    metadata_json    TEXT NOT NULL DEFAULT '{}',
    updated_at       TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS model_health (
    model_id             TEXT PRIMARY KEY,
    status               TEXT NOT NULL DEFAULT 'unknown',
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    circuit_state        TEXT NOT NULL DEFAULT 'closed',
    circuit_opened_at    TEXT,
    cooldown_until       TEXT,
    total_calls          INTEGER NOT NULL DEFAULT 0,
    total_failures       INTEGER NOT NULL DEFAULT 0,
    avg_latency_ms       INTEGER,
    last_latency_ms      INTEGER,
    last_error           TEXT,
    last_checked_at      TEXT,
    updated_at           TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS model_usage_ledger (
    seq               INTEGER PRIMARY KEY AUTOINCREMENT,
    entry_id          TEXT UNIQUE NOT NULL,
    created_at        TEXT NOT NULL,
    month_key         TEXT NOT NULL,
    subject_id        TEXT NOT NULL DEFAULT 'heci_001',
    node_id           TEXT NOT NULL,
    model_id          TEXT NOT NULL,
    provider          TEXT NOT NULL,
    model_kind        TEXT NOT NULL,
    purpose           TEXT NOT NULL DEFAULT 'chat',
    task_id           TEXT,
    prompt_tokens     INTEGER NOT NULL DEFAULT 0,
    completion_tokens INTEGER NOT NULL DEFAULT 0,
    cache_hit_tokens  INTEGER NOT NULL DEFAULT 0,
    cost_micro_yuan   INTEGER,
    cost_status       TEXT NOT NULL,
    source            TEXT NOT NULL DEFAULT 'reported',
    latency_ms        INTEGER NOT NULL DEFAULT 0,
    success           INTEGER NOT NULL DEFAULT 1,
    error             TEXT
);
CREATE INDEX IF NOT EXISTS ix_usage_month ON model_usage_ledger(month_key, node_id, model_kind);
CREATE INDEX IF NOT EXISTS ix_usage_task ON model_usage_ledger(task_id, seq);
"""


def _now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat()


def connect(db_path: Path | str | None = None) -> sqlite3.Connection:
    """打开核心库（默认 `core/companion_core.db`）。测试可传临时路径。"""
    path = Path(db_path) if db_path is not None else CORE_DB
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=15.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    _migrate(conn)
    conn.commit()


def _migrate(conn: sqlite3.Connection) -> None:
    """存量库的结构迁移（纯加列，不动数据）。

    CREATE TABLE IF NOT EXISTS 对已存在的表无能为力 —— 老 core.db 的
    tasks 没有 risk 列，必须 ALTER 补上（2026-11-08，CE-3 步2）。
    2026-11-21：任务池七列（Muse 设计/老板拍板）——全部可空/带默认，
    加列即可用，零数据回填，对既有指定单零影响。
    """
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(tasks)").fetchall()}
    if "risk" not in cols:
        conn.execute("ALTER TABLE tasks ADD COLUMN risk TEXT")
    pool_cols = {
        "claimed_by":            "TEXT",
        "claim_count":           "INTEGER NOT NULL DEFAULT 0",
        "release_count":         "INTEGER NOT NULL DEFAULT 0",
        "release_reason":        "TEXT",
        "pool_entered_at":       "TEXT",
        "pool_deadline_at":      "TEXT",
        "pool_timeout_notified": "INTEGER NOT NULL DEFAULT 0",
        "fallback_to_pool":      "INTEGER NOT NULL DEFAULT 0",
        "fallback_after_seconds": "INTEGER",
    }
    for name, decl in pool_cols.items():
        if name not in cols:
            conn.execute(f"ALTER TABLE tasks ADD COLUMN {name} {decl}")

    # Phase 1（2026-11-30）：事件来源/回环去重、乱序标记、接收/裁决/反馈三阶段状态（纯加列，不动旧数据）
    ev_cols = {r["name"] for r in conn.execute("PRAGMA table_info(subject_events)").fetchall()}
    event_phase1_cols = {
        "origin_node":         "TEXT",
        "origin_event_id":     "TEXT",
        "origin_seq":          "INTEGER",
        "out_of_order":        "INTEGER NOT NULL DEFAULT 0",
        "ingest_status":       "TEXT NOT NULL DEFAULT 'received'",
        "adjudication_status": "TEXT NOT NULL DEFAULT 'pending'",
        "adjudicated_at":      "TEXT",
        "adjudicated_by":      "TEXT",
        "adjudication_note":   "TEXT",
        "feedback_status":     "TEXT NOT NULL DEFAULT 'none'",
        "feedback_at":         "TEXT",
        "feedback_ack_at":     "TEXT",
    }
    for name, decl in event_phase1_cols.items():
        if name not in ev_cols:
            conn.execute(f"ALTER TABLE subject_events ADD COLUMN {name} {decl}")
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS ux_events_origin "
        "ON subject_events(subject_id, origin_node, origin_event_id)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS ix_events_adjudication "
        "ON subject_events(subject_id, adjudication_status, recorded_at)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS ix_events_feedback "
        "ON subject_events(subject_id, origin_node, feedback_status)"
    )

    # Phase 4（2026-12-04）：任务扩展字段与审批路由字段（纯加列，不动旧数据）
    phase4_task_cols = {
        "timeout_seconds":     "INTEGER",
        "deadline_at":         "TEXT",
        "cost_micro_yuan":     "INTEGER NOT NULL DEFAULT 0",
        "cost_status":         "TEXT NOT NULL DEFAULT 'none'",
        "model_call_count":    "INTEGER NOT NULL DEFAULT 0",
        "max_model_calls":     "INTEGER",
        "max_cost_micro_yuan": "INTEGER",
        "recovery_status":     "TEXT NOT NULL DEFAULT 'none'",
        "retry_count":         "INTEGER NOT NULL DEFAULT 0",
        "last_error":          "TEXT",
        "assigned_scopes":     "TEXT",
    }
    for name, decl in phase4_task_cols.items():
        if name not in cols:
            conn.execute(f"ALTER TABLE tasks ADD COLUMN {name} {decl}")

    ap_cols = {r["name"] for r in conn.execute("PRAGMA table_info(approvals)").fetchall()}
    phase4_ap_cols = {
        "route_to": "TEXT NOT NULL DEFAULT 'local_subject'",
        "task_id":  "TEXT",
        "scope":    "TEXT",
    }
    for name, decl in phase4_ap_cols.items():
        if name not in ap_cols:
            conn.execute(f"ALTER TABLE approvals ADD COLUMN {name} {decl}")


def ensure_subject(
    conn: sqlite3.Connection,
    subject_id: str = DEFAULT_SUBJECT_ID,
    name: str = DEFAULT_SUBJECT_NAME,
    note: str | None = None,
) -> str:
    """有就返回，没有就建。**不会覆盖已存在的主体**（身份不靠调用方反复声明）。"""
    row = conn.execute(
        "SELECT subject_id FROM subjects WHERE subject_id=?", (subject_id,)
    ).fetchone()
    if row:
        return subject_id
    conn.execute(
        "INSERT INTO subjects (subject_id, name, created_at, version, note) "
        "VALUES (?,?,?,1,?)",
        (subject_id, name, _now(), note),
    )
    conn.commit()
    return subject_id


def register_instance(
    conn: sqlite3.Connection,
    subject_id: str,
    environment: str,
    capabilities: list[str] | None = None,
) -> str:
    """给一个运行环境登记实例，返回 instance_id。

    约定：`<subject_id>_<environment>`，例如 `heci_001_dsh`。
    同一个环境重复登记 = 幂等，只刷新 last_seen_at。
    """
    instance_id = f"{subject_id}_{environment}"
    now = _now()
    caps = json.dumps(capabilities or [], ensure_ascii=False)
    row = conn.execute(
        "SELECT instance_id FROM instances WHERE instance_id=?", (instance_id,)
    ).fetchone()
    if row:
        conn.execute(
            "UPDATE instances SET last_seen_at=? WHERE instance_id=?",
            (now, instance_id),
        )
    else:
        conn.execute(
            "INSERT INTO instances (instance_id, subject_id, environment, "
            "started_at, last_seen_at, capabilities) VALUES (?,?,?,?,?,?)",
            (instance_id, subject_id, environment, now, now, caps),
        )
    conn.commit()
    return instance_id


def append_event(
    conn: sqlite3.Connection,
    *,
    instance_id: str,
    event_type: str,
    content: str,
    source_environment: str,
    occurred_at: str | None = None,
    participants: list[str] | None = None,
    task_id: str | None = None,
    result: str | None = None,
    provenance: str | None = None,
    dedup_key: str | None = None,
    supersedes: str | None = None,
    origin_node: str | None = None,
    origin_event_id: str | None = None,
    origin_seq: int | None = None,
) -> tuple[str, bool]:
    """追加一条主体事件，返回 (event_id, 是否新建)。

    幂等：
      1) 同 (subject, instance, dedup_key) 重复调用只落地一次；
      2) 同 (subject, origin_node, origin_event_id) 重复调用只落地一次（双端回环去重）；
    两次均返回原来的 event_id 且 `created=False`。
    新接收的事件初始处于 `ingest_status='received'`、`adjudication_status='pending'`、
    `feedback_status='none'`，必须经过本地主体裁决才能改变裁决状态。
    """
    inst = conn.execute(
        "SELECT subject_id, environment FROM instances WHERE instance_id=?",
        (instance_id,),
    ).fetchone()
    if inst is None:
        raise ValueError(f"未登记的实例：{instance_id}（先 register_instance）")
    subject_id = inst["subject_id"]

    eff_origin_node = (str(origin_node).strip() if origin_node is not None else "") or instance_id
    eff_origin_event_id = (str(origin_event_id).strip() if origin_event_id is not None else "") or None

    if dedup_key is not None:
        dup = conn.execute(
            "SELECT event_id FROM subject_events "
            "WHERE subject_id=? AND instance_id=? AND dedup_key=?",
            (subject_id, instance_id, dedup_key),
        ).fetchone()
        if dup:
            return dup["event_id"], False

    if eff_origin_event_id is not None:
        dup_origin = conn.execute(
            "SELECT event_id FROM subject_events "
            "WHERE subject_id=? AND origin_node=? AND origin_event_id=?",
            (subject_id, eff_origin_node, eff_origin_event_id),
        ).fetchone()
        if dup_origin:
            return dup_origin["event_id"], False

    seq_val: int | None = None
    out_of_order = 0
    if origin_seq is not None:
        seq_val = int(origin_seq)
        if seq_val < 0:
            raise ValueError("origin_seq 不能为负数")
        max_row = conn.execute(
            "SELECT MAX(origin_seq) AS m FROM subject_events "
            "WHERE subject_id=? AND origin_node=? AND origin_seq IS NOT NULL",
            (subject_id, eff_origin_node),
        ).fetchone()
        if max_row and max_row["m"] is not None and seq_val < int(max_row["m"]):
            out_of_order = 1

    event_id = f"evt_{uuid.uuid4().hex[:12]}"
    if eff_origin_event_id is None:
        eff_origin_event_id = event_id
    version = 1
    if supersedes:
        prev = conn.execute(
            "SELECT version FROM subject_events WHERE event_id=?", (supersedes,)
        ).fetchone()
        if prev is None:
            raise ValueError(f"要取代的事件不存在：{supersedes}")
        version = int(prev["version"]) + 1

    now = _now()
    conn.execute(
        """
        INSERT INTO subject_events (
            event_id, subject_id, instance_id, event_type, event_content,
            occurred_at, recorded_at, source_environment, participants,
            task_id, result, provenance, version, supersedes, dedup_key,
            origin_node, origin_event_id, origin_seq, out_of_order,
            ingest_status, adjudication_status, feedback_status
        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'received','pending','none')
        """,
        (
            event_id, subject_id, instance_id, event_type, content,
            occurred_at or now, now, source_environment,
            json.dumps(participants or [], ensure_ascii=False),
            task_id, result, provenance, version, supersedes, dedup_key,
            eff_origin_node, eff_origin_event_id, seq_val, out_of_order,
        ),
    )
    conn.commit()
    return event_id, True


def list_events(
    conn: sqlite3.Connection,
    subject_id: str = DEFAULT_SUBJECT_ID,
    limit: int | None = None,
) -> list[sqlite3.Row]:
    sql = ("SELECT * FROM subject_events WHERE subject_id=? "
           "ORDER BY recorded_at ASC, rowid ASC")
    args: list = [subject_id]
    if limit:
        sql += " LIMIT ?"
        args.append(limit)
    return conn.execute(sql, args).fetchall()


def subject_of(conn: sqlite3.Connection, instance_id: str) -> str | None:
    row = conn.execute(
        "SELECT subject_id FROM instances WHERE instance_id=?", (instance_id,)
    ).fetchone()
    return row["subject_id"] if row else None


def export_events(
    conn: sqlite3.Connection, subject_id: str = DEFAULT_SUBJECT_ID
) -> dict:
    """基础同步接口（Phase 1 验收里的「事件来源可追溯」就靠它）。

    导出成纯 JSON，跨机器传输时不带走任何数据库文件。
    """
    subj = conn.execute(
        "SELECT * FROM subjects WHERE subject_id=?", (subject_id,)
    ).fetchone()
    if subj is None:
        raise ValueError(f"主体不存在：{subject_id}")
    evs = [dict(r) for r in list_events(conn, subject_id)]
    return {
        "schema": 1,
        "exported_at": _now(),
        "subject": dict(subj),
        "instances": [
            dict(r) for r in conn.execute(
                "SELECT * FROM instances WHERE subject_id=?", (subject_id,)
            ).fetchall()
        ],
        "events": evs,
    }


def import_events(conn: sqlite3.Connection, payload: dict) -> dict:
    """把 export_events 的产物写回去。**按 event_id 去重**，重复导入不产生副本。"""
    subj = payload["subject"]
    ensure_subject(conn, subj["subject_id"], subj["name"], subj.get("note"))
    added = skipped = 0
    for inst in payload.get("instances", []):
        conn.execute(
            "INSERT OR IGNORE INTO instances (instance_id, subject_id, environment, "
            "started_at, last_seen_at, capabilities) VALUES (?,?,?,?,?,?)",
            (
                inst["instance_id"], subj["subject_id"], inst["environment"],
                inst["started_at"], inst["last_seen_at"], inst.get("capabilities"),
            ),
        )
    for ev in payload.get("events", []):
        cur = conn.execute(
            """
            INSERT OR IGNORE INTO subject_events (
                event_id, subject_id, instance_id, event_type, event_content,
                occurred_at, recorded_at, source_environment, participants,
                task_id, result, provenance, version, supersedes, dedup_key,
                origin_node, origin_event_id, origin_seq, out_of_order,
                ingest_status, adjudication_status, adjudicated_at, adjudicated_by,
                adjudication_note, feedback_status, feedback_at, feedback_ack_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                ev["event_id"], ev["subject_id"], ev["instance_id"], ev["event_type"],
                ev["event_content"], ev["occurred_at"], ev["recorded_at"],
                ev["source_environment"], ev.get("participants"), ev.get("task_id"),
                ev.get("result"), ev.get("provenance"), ev.get("version", 1),
                ev.get("supersedes"), ev.get("dedup_key"),
                ev.get("origin_node") or ev.get("instance_id"),
                ev.get("origin_event_id") or ev["event_id"],
                ev.get("origin_seq"),
                int(ev.get("out_of_order") or 0),
                ev.get("ingest_status") or "received",
                ev.get("adjudication_status") or "pending",
                ev.get("adjudicated_at"),
                ev.get("adjudicated_by"),
                ev.get("adjudication_note"),
                ev.get("feedback_status") or "none",
                ev.get("feedback_at"),
                ev.get("feedback_ack_at"),
            ),
        )
        added += cur.rowcount
        skipped += 0 if cur.rowcount else 1
    conn.commit()
    return {"added": added, "skipped": skipped}


# ---------------------------------------------------------------------------
# M1 追加：事件游标（增量拉取）+ 记忆候选
# ---------------------------------------------------------------------------
#
# 为什么游标用 rowid：`subject_events` 的主键是 TEXT 的 event_id，不单调。
# SQLite 的隐式 rowid 是插入顺序、且单调递增，天然适合做「我读到第几条了」的
# 书签。跨库导入时 rowid 会重新分配，但导入本身按 event_id 去重，不影响正确性。

def events_since(
    conn: sqlite3.Connection,
    subject_id: str = DEFAULT_SUBJECT_ID,
    since_cursor: int = 0,
    limit: int = 100,
    exclude_instance: str | None = None,
    exclude_origin: str | None = None,
) -> list[sqlite3.Row]:
    """取游标之后的新事件。

    `exclude_instance` / `exclude_origin` 用于「只要别人的事件」——Muse 拉 DSH
    的事件时，既不拉回自己直接写入的，也不拉回经中继转发的自身原始事件（双端回环去重）。
    """
    limit = max(1, min(int(limit), 500))
    sql = ("SELECT rowid AS cursor, * FROM subject_events "
           "WHERE subject_id=? AND rowid>?")
    args: list = [subject_id, int(since_cursor)]
    if exclude_instance:
        sql += (" AND (instance_id IS NULL OR instance_id<>?) "
                "AND (origin_node IS NULL OR origin_node<>?)")
        args.extend([exclude_instance, exclude_instance])
    if exclude_origin and exclude_origin != exclude_instance:
        sql += " AND (origin_node IS NULL OR origin_node<>?)"
        args.append(exclude_origin)
    sql += " ORDER BY rowid ASC LIMIT ?"
    args.append(limit)
    return conn.execute(sql, args).fetchall()


def latest_cursor(conn: sqlite3.Connection, subject_id: str = DEFAULT_SUBJECT_ID) -> int:
    row = conn.execute(
        "SELECT COALESCE(MAX(rowid), 0) AS c FROM subject_events WHERE subject_id=?",
        (subject_id,),
    ).fetchone()
    return int(row["c"])


def subject_info(conn: sqlite3.Connection, subject_id: str = DEFAULT_SUBJECT_ID) -> dict:
    """主体 + 它的全部实例 + 事件计数。给 /api/subject 用。"""
    subj = conn.execute("SELECT * FROM subjects WHERE subject_id=?", (subject_id,)).fetchone()
    if subj is None:
        raise ValueError(f"主体不存在：{subject_id}")
    insts = conn.execute(
        "SELECT * FROM instances WHERE subject_id=? ORDER BY started_at", (subject_id,)
    ).fetchall()
    ev_count = conn.execute(
        "SELECT COUNT(*) AS n FROM subject_events WHERE subject_id=?", (subject_id,)
    ).fetchone()["n"]
    return {
        "subject": dict(subj),
        "instances": [dict(r) for r in insts],
        "event_count": ev_count,
        "cursor": latest_cursor(conn, subject_id),
    }


def propose_memory_candidates(
    conn: sqlite3.Connection,
    *,
    instance_id: str,
    items: list[dict],
    source_environment: str,
    note: str | None = None,
    client_request_id: str | None = None,
) -> tuple[str, bool]:
    """提交记忆候选。**不写正式记忆**，只进候选池等整理流程处理。

    返回 (candidate_id, 是否新建)。幂等键 `client_request_id` 由调用方给，
    重试不会重复入库（M1 要求「幂等标识」）。
    """
    if not items:
        raise ValueError("items 不能为空")
    inst = conn.execute(
        "SELECT subject_id FROM instances WHERE instance_id=?", (instance_id,)
    ).fetchone()
    if inst is None:
        raise ValueError(f"未登记的实例：{instance_id}")
    subject_id = inst["subject_id"]

    if client_request_id:
        dup = conn.execute(
            "SELECT candidate_id FROM memory_candidates "
            "WHERE subject_id=? AND instance_id=? AND client_request_id=?",
            (subject_id, instance_id, client_request_id),
        ).fetchone()
        if dup:
            return dup["candidate_id"], False

    candidate_id = f"cand_{uuid.uuid4().hex[:12]}"
    conn.execute(
        "INSERT INTO memory_candidates (candidate_id, subject_id, instance_id, "
        "source_environment, client_request_id, created_at, status, note, items) "
        "VALUES (?,?,?,?,?,?,'pending',?,?)",
        (
            candidate_id, subject_id, instance_id, source_environment,
            client_request_id, _now(), note,
            json.dumps(items, ensure_ascii=False),
        ),
    )
    conn.commit()
    return candidate_id, True


def list_candidates(
    conn: sqlite3.Connection,
    subject_id: str = DEFAULT_SUBJECT_ID,
    status: str | None = "pending",
    limit: int = 50,
) -> list[sqlite3.Row]:
    sql = "SELECT * FROM memory_candidates WHERE subject_id=?"
    args: list = [subject_id]
    if status:
        sql += " AND status=?"
        args.append(status)
    sql += " ORDER BY created_at DESC LIMIT ?"
    args.append(max(1, min(int(limit), 200)))
    return conn.execute(sql, args).fetchall()


# ---------------------------------------------------------------------------
# M2：同步游标（每个实例记住「我读到哪儿了」）
# ---------------------------------------------------------------------------
#
# 存两份：一份在服务端（谁拉到哪儿），一份在客户端本地（没网时也能记住）。
# 服务端这份用于观测；客户端那份才是权威——因为「拉取失败」时游标不能前进。

def get_sync_cursor(
    conn: sqlite3.Connection,
    instance_id: str,
    peer: str = "*",
    subject_id: str = DEFAULT_SUBJECT_ID,
) -> int:
    row = conn.execute(
        "SELECT cursor FROM sync_cursors WHERE subject_id=? AND instance_id=? AND peer=?",
        (subject_id, instance_id, peer),
    ).fetchone()
    return int(row["cursor"]) if row else 0


def set_sync_cursor(
    conn: sqlite3.Connection,
    instance_id: str,
    cursor: int,
    peer: str = "*",
    subject_id: str = DEFAULT_SUBJECT_ID,
) -> None:
    """只许前进，不许后退 —— 防止乱序请求把游标打回去导致重复拉取。"""
    conn.execute(
        "INSERT INTO sync_cursors (subject_id, instance_id, peer, cursor, updated_at) "
        "VALUES (?,?,?,?,?) "
        "ON CONFLICT(subject_id, instance_id, peer) DO UPDATE SET "
        "cursor=MAX(sync_cursors.cursor, excluded.cursor), updated_at=excluded.updated_at",
        (subject_id, instance_id, peer, int(cursor), _now()),
    )
    conn.commit()


def get_sync_cursor_detail(
    conn: sqlite3.Connection,
    instance_id: str,
    peer: str = "*",
    subject_id: str = DEFAULT_SUBJECT_ID,
) -> dict:
    """读取单实例游标详情（含 updated_at 与服务端最新水位）。"""
    row = conn.execute(
        "SELECT subject_id, instance_id, peer, cursor, updated_at "
        "FROM sync_cursors WHERE subject_id=? AND instance_id=? AND peer=?",
        (subject_id, instance_id, peer),
    ).fetchone()
    latest = latest_cursor(conn, subject_id)
    cur = int(row["cursor"]) if row else 0
    return {
        "subject_id": subject_id,
        "instance_id": instance_id,
        "peer": peer,
        "cursor": cur,
        "latest_cursor": latest,
        "lag": max(0, latest - cur),
        "updated_at": row["updated_at"] if row else None,
    }


def update_sync_cursor(
    conn: sqlite3.Connection,
    instance_id: str,
    cursor: int,
    peer: str = "*",
    subject_id: str | None = None,
) -> dict:
    """服务端游标更新入口（校验实例存在 + 单调递增不回退）。"""
    inst = conn.execute(
        "SELECT subject_id FROM instances WHERE instance_id=?", (instance_id,)
    ).fetchone()
    if inst is None:
        raise ValueError(f"未登记的实例：{instance_id}")
    sid = subject_id or inst["subject_id"]
    if subject_id and inst["subject_id"] != subject_id:
        raise ValueError(f"实例 {instance_id} 不属于主体 {subject_id}")
    val = int(cursor)
    if val < 0:
        raise ValueError("cursor 不能为负数")
    prev = get_sync_cursor(conn, instance_id, peer=peer, subject_id=sid)
    now = _now()
    set_sync_cursor(conn, instance_id, val, peer=peer, subject_id=sid)
    new_val = get_sync_cursor(conn, instance_id, peer=peer, subject_id=sid)
    latest = latest_cursor(conn, sid)
    return {
        "subject_id": sid,
        "instance_id": instance_id,
        "peer": peer,
        "previous_cursor": prev,
        "cursor": new_val,
        "advanced": new_val > prev,
        "latest_cursor": latest,
        "lag": max(0, latest - new_val),
        "updated_at": now,
    }


def list_sync_cursors(
    conn: sqlite3.Connection,
    subject_id: str = DEFAULT_SUBJECT_ID,
) -> list[dict]:
    latest = latest_cursor(conn, subject_id)
    rows = conn.execute(
        "SELECT subject_id, instance_id, peer, cursor, updated_at "
        "FROM sync_cursors WHERE subject_id=? ORDER BY instance_id, peer",
        (subject_id,),
    ).fetchall()
    return [
        {**dict(r), "latest_cursor": latest, "lag": max(0, latest - int(r["cursor"]))}
        for r in rows
    ]


# ---------------------------------------------------------------------------
# M3：实例协作（任务与状态机）
# ---------------------------------------------------------------------------
#
# 设计要点（照任务的「不要固定上下级」）：
#   · 发起方只是「请求方」，**没有决策权**；
#   · 接收方可以接、拒、反驳、要更多信息；
#   · 反驳有轮数上限，超过就 FAILED，防止无限扯皮；
#   · 每个动作都留痕，结果可追溯。

TASK_STATES = (
    "SENT", "RECEIVED", "REVIEWING", "NEGOTIATING", "ACCEPTED",
    "RUNNING", "WAITING", "COMPLETED", "REJECTED", "FAILED", "CANCELLED",
)
TASK_FINAL = {"COMPLETED", "REJECTED", "FAILED", "CANCELLED"}

# ---------------------------------------------------------------------------
# 任务池（2026-11-21，Muse 设计 / 老板拍板）：to_instance="pool" = 挂公共栏待认领。
# 防重复执行的关键在 core 内部原子操作（单条 UPDATE 带状态守卫 + rowcount 判定），
# 各席位轮询商量做不到这点。指定派单完全保留，池只是多一种寻址方式。
# ---------------------------------------------------------------------------
POOL_TO = "pool"                                   # 池任务的 to_instance 值
POOL_CLAIM_DEADLINE_SECONDS = 30 * 60              # claim_deadline 默认 30 分钟
POOL_ONLINE_SECONDS = 180                          # 在线判定：3 个心跳周期（60s×3）
# 超时通知里的席位优先名单（§四②，可配置点）：第一位放智谱 ZCode。
POOL_SEAT_PRIORITY = ("heci_001_zcode", "heci_001_dsh", "heci_001_muse")
# 释放回池允许的状态（认领后、终结前）。SENT 本来就在池里，不在其列。
_POOL_RELEASEABLE = ("RECEIVED", "REVIEWING", "NEGOTIATING",
                     "ACCEPTED", "RUNNING", "WAITING")


class TaskClaimConflict(Exception):
    """池任务认领冲突：已被其他席位认领（HTTP 409）。属性 claimed_by 带认领者。"""

    def __init__(self, task_id: str, claimed_by: str | None):
        super().__init__(
            f"任务 {task_id} 已被 {claimed_by or '其他席位'} 认领（409）")
        self.task_id = task_id
        self.claimed_by = claimed_by

# 每个动作：谁能做、从哪些状态、到哪个状态
_ACTIONS = {
    "receive":  ("to",   {"SENT"},                                   "RECEIVED"),
    "review":   ("to",   {"RECEIVED"},                               "REVIEWING"),
    "counter":  ("both", {"SENT", "RECEIVED", "REVIEWING", "NEGOTIATING"}, "NEGOTIATING"),
    "accept":   ("to",   {"SENT", "RECEIVED", "REVIEWING", "NEGOTIATING"}, "ACCEPTED"),
    # agree（2026-11-08 补缺口）：发起方**接受对方的还价**——此前发起方只能
    # 靠"再 counter 一轮表达同意 + 等对方自己 accept"绕着走，语义不通。
    # agree = 条款谈定 → ACCEPTED，进入执行，轮数不再增加。
    "agree":    ("from", {"NEGOTIATING"},                            "ACCEPTED"),
    "reject":   ("to",   {"SENT", "RECEIVED", "REVIEWING", "NEGOTIATING"}, "REJECTED"),
    "progress": ("to",   {"ACCEPTED", "RUNNING", "WAITING"},          "RUNNING"),
    # wait/resume（2026-11-08 补缺口）：WAITING 此前是**死状态**（无入口）。
    # 用途：中枢制派子任务给云端搜索时，父任务挂 WAITING 等结果。
    "wait":     ("to",   {"ACCEPTED"},                               "WAITING"),
    "resume":   ("to",   {"WAITING"},                                "RUNNING"),
    "result":   ("to",   {"RECEIVED", "ACCEPTED", "RUNNING", "WAITING", "NEGOTIATING"}, "COMPLETED"),
    "cancel":   ("from", {"SENT", "RECEIVED", "REVIEWING", "NEGOTIATING",
                          "ACCEPTED", "RUNNING", "WAITING"},          "CANCELLED"),
}


def create_task(
    conn: sqlite3.Connection,
    *,
    from_instance: str,
    to_instance: str,
    title: str,
    detail: str | None = None,
    context: dict | None = None,
    max_rounds: int = 3,
    client_request_id: str | None = None,
    risk: str | None = None,
    claim_deadline_seconds: int | None = None,
    fallback_to_pool: bool = False,
    fallback_after_seconds: int | None = None,
    timeout_seconds: int | None = None,
    max_model_calls: int | None = None,
    max_cost_micro_yuan: int | None = None,
    assigned_scopes: list[str] | None = None,
) -> tuple[str, bool]:
    """发起一个协作请求。返回 (task_id, 是否新建)。

    risk（2026-11-08，CE-3 步2）：发送方给任务标风险档 low/medium/high。
    **不标 = fail closed** —— 巡检只签收不接单，接不接由实例自己判断。

    任务池（2026-11-21，Muse 设计/老板拍板）：
      to_instance="pool" → 挂公共栏待认领，任一席位 claim 后进现有状态机；
      claim_deadline_seconds 超时无人认领 → 发超时事件给老板选派（§五）。
    指定派单可带 fallback_to_pool=True + fallback_after_seconds：目标席位
    超时没 accept → 自动转入公共栏（验收标准 #2）。
    """
    if risk is not None and str(risk).lower() not in ("low", "medium", "high"):
        raise ValueError(f"risk 只能是 low/medium/high 或不标（fail closed），"
                         f"不是：{risk}")
    row = conn.execute(
        "SELECT subject_id FROM instances WHERE instance_id=?", (from_instance,)
    ).fetchone()
    if row is None:
        raise ValueError(f"未登记的实例：{from_instance}")
    subject_id = row["subject_id"]

    is_pool = (to_instance == POOL_TO)
    if not is_pool and conn.execute(
            "SELECT 1 FROM instances WHERE instance_id=?",
            (to_instance,)).fetchone() is None:
        raise ValueError(f"对方实例不存在：{to_instance}")
    if from_instance == to_instance:
        raise ValueError("不能给自己发协作请求")
    if is_pool and (fallback_to_pool or fallback_after_seconds is not None):
        raise ValueError("池任务本身就在池里，不需要 fallback_to_pool")
    if fallback_to_pool and fallback_after_seconds is not None \
            and int(fallback_after_seconds) <= 0:
        raise ValueError("fallback_after_seconds 必须为正数")

    if client_request_id:
        dup = conn.execute(
            "SELECT task_id FROM tasks WHERE subject_id=? AND from_instance=? "
            "AND client_request_id=?", (subject_id, from_instance, client_request_id)
        ).fetchone()
        if dup:
            return dup["task_id"], False

    task_id = f"task_{uuid.uuid4().hex[:12]}"
    now = _now()
    pool_deadline = (_deadline_from(
        now, int(claim_deadline_seconds or POOL_CLAIM_DEADLINE_SECONDS))
        if is_pool else None)
    tmo_s = int(timeout_seconds) if timeout_seconds is not None and int(timeout_seconds) > 0 else None
    deadline_at = _deadline_from(now, tmo_s) if tmo_s is not None else None
    max_calls_val = int(max_model_calls) if max_model_calls is not None and int(max_model_calls) > 0 else None
    max_cost_val = int(max_cost_micro_yuan) if max_cost_micro_yuan is not None and int(max_cost_micro_yuan) >= 0 else None
    scopes_json = (json.dumps([str(s) for s in assigned_scopes], ensure_ascii=False)
                   if assigned_scopes is not None else None)
    conn.execute(
        "INSERT INTO tasks (task_id, subject_id, from_instance, to_instance, status, "
        "title, detail, context, created_at, updated_at, rounds, max_rounds, "
        "risk, client_request_id, claimed_by, claim_count, release_count, "
        "pool_entered_at, pool_deadline_at, pool_timeout_notified, "
        "fallback_to_pool, fallback_after_seconds, "
        "timeout_seconds, deadline_at, max_model_calls, max_cost_micro_yuan, assigned_scopes) "
        "VALUES (?,?,?,?,'SENT',?,?,?,?,?,0,?,?,?,NULL,0,0,?,?,0,?,?,?,?,?,?,?)",
        (task_id, subject_id, from_instance, to_instance, title, detail,
         json.dumps(context or {}, ensure_ascii=False), now, now,
         max(1, int(max_rounds)),
         (str(risk).lower() if risk else None), client_request_id,
         now if is_pool else None, pool_deadline,
         1 if fallback_to_pool else 0,
         int(fallback_after_seconds) if fallback_after_seconds is not None else None,
         tmo_s, deadline_at, max_calls_val, max_cost_val, scopes_json),
    )
    conn.execute(
        "INSERT INTO task_events (task_id, at, actor_instance, action, note, status_after) "
        "VALUES (?,?,?,?,?,'SENT')",
        (task_id, now, from_instance,
         "create" + ("_pool" if is_pool else ""),
         (title[:200] + ("（挂池待认领）" if is_pool else ""))),
    )
    if is_pool:
        # 建池单事件进主体事件流（§六：各端靠事件同步感知状态）
        env = conn.execute("SELECT environment FROM instances WHERE instance_id=?",
                           (from_instance,)).fetchone()
        append_event(conn, instance_id=from_instance, event_type="pool_task_created",
                     content=f"池任务 {task_id}：{title}（{from_instance} 挂出，"
                             f"认领期限 {POOL_CLAIM_DEADLINE_SECONDS // 60} 分钟）",
                     source_environment=(env["environment"] if env else "unknown"),
                     task_id=task_id, dedup_key=f"{task_id}:pool_created")
    conn.commit()
    return task_id, True


def task_action(
    conn: sqlite3.Connection,
    task_id: str,
    *,
    actor_instance: str,
    action: str,
    note: str | None = None,
    result: str | None = None,
) -> dict:
    """执行一个协作动作。状态机 + 权限都在这里判。"""
    t = conn.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
    if t is None:
        raise ValueError(f"任务不存在：{task_id}")
    if action not in _ACTIONS:
        raise ValueError(f"不认识的动作：{action}（可选 {', '.join(_ACTIONS)}）")
    if t["status"] in TASK_FINAL:
        raise ValueError(f"任务已终结（{t['status']}），不能再操作")

    who, from_states, to_state = _ACTIONS[action]
    if who == "to" and actor_instance != t["to_instance"]:
        raise ValueError(f"只有接收方 {t['to_instance']} 能做 {action}")
    if who == "from" and actor_instance != t["from_instance"]:
        raise ValueError(f"只有发起方 {t['from_instance']} 能做 {action}")
    if who == "both" and actor_instance not in (t["from_instance"], t["to_instance"]):
        raise ValueError("只有参与方能做这个动作")
    if t["status"] not in from_states:
        raise ValueError(f"当前状态 {t['status']} 不能做 {action}")
    if action in ("reject", "counter", "agree") and not (note or "").strip():
        raise ValueError(f"{action} 必须写明理由（note）")

    rounds = int(t["rounds"])
    if action == "counter":
        rounds += 1
        if rounds > int(t["max_rounds"]):
            conn.execute(
                "UPDATE tasks SET status='FAILED', rounds=?, updated_at=?, "
                "result=? WHERE task_id=?",
                (rounds, _now(), f"协商超过 {t['max_rounds']} 轮，自动终止", task_id))
            conn.execute(
                "INSERT INTO task_events (task_id, at, actor_instance, action, note, "
                "status_after) VALUES (?,?,?,?,?,'FAILED')",
                (task_id, _now(), actor_instance, "auto_fail",
                 f"超过 {t['max_rounds']} 轮上限"))
            conn.commit()
            raise ValueError(f"协商超过 {t['max_rounds']} 轮，任务已终止（FAILED）")

    now = _now()
    sets = ["status=?", "updated_at=?", "rounds=?"]
    args: list = [to_state, now, rounds]
    if action == "result":
        sets.append("result=?")
        args.append(result or note or "")
    # P1（任务条件更新，2026-11-08）：SELECT 校验与 UPDATE 落库之间有并发窗口
    # ——实测 15 次并发 accept+reject 中 1 次双双成功（都读到 SENT、都通过校验、
    # 都无条件覆盖）。现在 WHERE 带上 status IN (from_states) 原子守卫：
    # 输了竞态的一方 rowcount=0 → 报并发冲突，不再双双生效。
    args.append(task_id)
    cur = conn.execute(
        f"UPDATE tasks SET {', '.join(sets)} WHERE task_id=? AND status IN "
        f"({', '.join('?' * len(from_states))})",
        [*args, *from_states])
    if cur.rowcount != 1:
        fresh = conn.execute("SELECT status FROM tasks WHERE task_id=?",
                             (task_id,)).fetchone()
        raise ValueError(
            f"并发冲突：任务状态刚被其他操作改为 "
            f"{fresh['status'] if fresh else '（已不存在）'}，{action} 未生效")
    conn.execute(
        "INSERT INTO task_events (task_id, at, actor_instance, action, note, status_after) "
        "VALUES (?,?,?,?,?,?)",
        (task_id, now, actor_instance, action, (note or "")[:1000] or None, to_state),
    )
    conn.commit()
    return {"task_id": task_id, "status": to_state, "rounds": rounds}


def task_patrol(conn: sqlite3.Connection, *,
                auto_accept_low: bool = True) -> dict:
    """收件巡检核心（CE-3 步1，2026-11-08 老板拍板「整」）。

    对所有 SENT 任务：
      ① **自动签收**（receive）—— 知悉登记，由本地 core 服务代行
         to_instance 执行；16 小时没人知道有任务的痛，死在这一句。
      ② **自动接单**（accept）—— 只对**显式标注 risk='low'** 的任务。
         未标注 = fail closed = 只签收+通知，接不接仍由实例自己判断
         （原设计原则原样保留；这些任务走人工/LLM 判断）。

    幂等：签收后状态不再是 SENT，天然不会重复处理；并发下 task_action
    的状态机校验会拦住二次动作。纯函数（给定 conn 无隐藏状态），
    core_api 的 inbox-worker 每 N 秒调一次；测试直接调它。
    """
    rows = conn.execute(
        "SELECT task_id, to_instance, risk, title FROM tasks "
        "WHERE status='SENT' AND to_instance != 'pool' ORDER BY created_at"
    ).fetchall()
    received: list[str] = []
    accepted: list[str] = []
    for t in rows:
        try:
            task_action(conn, t["task_id"], actor_instance=t["to_instance"],
                        action="receive",
                        note="自动签收（core 巡检，知悉登记，不构成承诺）")
            received.append(t["task_id"])
        except ValueError:
            continue   # 并发下已被签收/终结 → 跳过
        if auto_accept_low and (t["risk"] or "").lower() == "low":
            try:
                task_action(conn, t["task_id"], actor_instance=t["to_instance"],
                            action="accept",
                            note="risk=low 自动接单（巡检；发送方显式标了低风险）")
                accepted.append(t["task_id"])
            except ValueError:
                pass
    return {"scanned": len(rows), "received": received, "accepted": accepted}


def get_task(conn: sqlite3.Connection, task_id: str) -> dict:
    t = conn.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
    if t is None:
        raise ValueError(f"任务不存在：{task_id}")
    hist = conn.execute(
        "SELECT seq, at, actor_instance, action, note, status_after "
        "FROM task_events WHERE task_id=? ORDER BY seq", (task_id,)).fetchall()
    return {"task": dict(t), "history": [dict(r) for r in hist]}


def list_tasks(
    conn: sqlite3.Connection,
    *,
    instance_id: str,
    role: str = "inbox",
    status: str | None = None,
    limit: int = 50,
) -> list[sqlite3.Row]:
    col = "to_instance" if role == "inbox" else "from_instance"
    sql = f"SELECT * FROM tasks WHERE {col}=?"
    args: list = [instance_id]
    if status:
        sql += " AND status=?"
        args.append(status)
    sql += " ORDER BY created_at DESC LIMIT ?"
    args.append(max(1, min(int(limit), 200)))
    return conn.execute(sql, args).fetchall()


# ---------------------------------------------------------------------------
# 任务池（2026-11-21，Muse 设计 / 老板拍板）：
#   池=公共栏，认领=原子锁。防重复执行只靠 core 内部单条带守卫的 UPDATE
#   （WHERE status='SENT' AND to_instance='pool'）+ rowcount 判定——
#   两个席位同时抢，只有一个 rowcount=1，另一个拿到当前状态 → 409。
# ---------------------------------------------------------------------------

def _deadline_from(now_iso: str, seconds: int) -> str:
    from datetime import timedelta
    return (datetime.fromisoformat(now_iso)
            + timedelta(seconds=int(seconds))).isoformat()


def _pool_event(conn: sqlite3.Connection, task_id: str, actor_instance: str,
                event_type: str, content: str, dedup_suffix: str) -> None:
    """池生命周期事件进主体事件流（append-only，幂等）。同步给各端感知状态。"""
    env = conn.execute("SELECT environment FROM instances WHERE instance_id=?",
                       (actor_instance,)).fetchone()
    append_event(conn, instance_id=actor_instance, event_type=event_type,
                 content=content,
                 source_environment=(env["environment"] if env else "unknown"),
                 task_id=task_id, dedup_key=f"{task_id}:{dedup_suffix}")


def claim_task(conn: sqlite3.Connection, task_id: str, *,
               instance_id: str) -> dict:
    """原子认领池任务。第二个 claim 必须拿到冲突（TaskClaimConflict → 409）。

    单事务两步：UPDATE 带状态守卫（赢者 rowcount=1）→ 写事件。claim 同时
    把 to_instance 指向认领者——后半段（accept/result/租约/审批）全部
    沿用现有逻辑，一行业务代码都不用改。
    """
    row = conn.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
    if row is None:
        raise ValueError(f"任务不存在：{task_id}")
    if row["status"] in TASK_FINAL:
        raise ValueError(f"任务已终结（{row['status']}），不能认领")
    if row["to_instance"] != POOL_TO:
        if row["claimed_by"]:
            # 池单已被认领（认领后 to_instance 变认领者）→ 必须 409 而非 400。
            # 判据是 claimed_by，不是 to_instance——后者在认领瞬间就变了。
            raise TaskClaimConflict(task_id, row["claimed_by"])
        raise ValueError(f"非池任务（to_instance={row['to_instance']}），"
                         f"走指定派单流程，不走认领")
    if conn.execute("SELECT 1 FROM instances WHERE instance_id=?",
                    (instance_id,)).fetchone() is None:
        raise ValueError(f"未登记的实例：{instance_id}")

    now = _now()
    cur = conn.execute(
        "UPDATE tasks SET to_instance=?, claimed_by=?, status='RECEIVED', "
        "updated_at=?, claim_count=claim_count+1 "
        "WHERE task_id=? AND status='SENT' AND to_instance='pool'",
        (instance_id, instance_id, now, task_id))
    if cur.rowcount != 1:
        fresh = conn.execute("SELECT claimed_by, status FROM tasks WHERE task_id=?",
                             (task_id,)).fetchone()
        if fresh and fresh["status"] == "SENT" and fresh["claimed_by"] is None:
            raise ValueError(f"任务 {task_id} 刚被并发改动，认领未生效")
        raise TaskClaimConflict(task_id,
                                fresh["claimed_by"] if fresh else None)

    title = row["title"] or ""
    conn.execute(
        "INSERT INTO task_events (task_id, at, actor_instance, action, note, status_after) "
        "VALUES (?,?,?,?,?,'RECEIVED')",
        (task_id, now, instance_id, "claim", f"从池认领（第 "
         f"{(row['claim_count'] or 0) + 1} 次）"))
    _pool_event(conn, task_id, instance_id, "pool_task_claimed",
                f"池任务 {task_id} 被 {instance_id} 认领：{title[:80]}",
                f"claim_{(row['claim_count'] or 0) + 1}")
    conn.commit()
    return {"task_id": task_id, "claimed_by": instance_id, "status": "RECEIVED"}


def release_task(conn: sqlite3.Connection, task_id: str, *,
                 instance_id: str, reason: str) -> dict:
    """认领者释放回池：状态回 SENT 待认领，记原因与次数，换别人接。

    仅认领者可操作（claimed_by 校验 + WHERE 原子守卫）。释放重置认领期限。
    """
    if not (reason or "").strip():
        raise ValueError("释放必须写明原因（release）")
    row = conn.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
    if row is None:
        raise ValueError(f"任务不存在：{task_id}")
    if row["status"] in TASK_FINAL:
        raise ValueError(f"任务已终结（{row['status']}），无需释放")
    if row["to_instance"] != instance_id or (row["claimed_by"] or "") != instance_id:
        raise ValueError(f"只有认领者 {row['claimed_by']} 能释放")

    now = _now()
    cur = conn.execute(
        "UPDATE tasks SET to_instance=?, claimed_by=NULL, status='SENT', "
        "updated_at=?, release_count=release_count+1, release_reason=?, "
        "pool_entered_at=?, pool_deadline_at=?, pool_timeout_notified=0 "
        "WHERE task_id=? AND claimed_by=? AND status IN "
        f"({', '.join('?' * len(_POOL_RELEASEABLE))})",
        [POOL_TO, now, reason.strip()[:500],
         now, _deadline_from(now, POOL_CLAIM_DEADLINE_SECONDS),
         task_id, instance_id, *_POOL_RELEASEABLE])
    if cur.rowcount != 1:
        fresh = conn.execute("SELECT status FROM tasks WHERE task_id=?",
                             (task_id,)).fetchone()
        raise ValueError(f"并发冲突：任务状态刚被改为 "
                         f"{fresh['status'] if fresh else '（已不存在）'}，释放未生效")

    conn.execute(
        "INSERT INTO task_events (task_id, at, actor_instance, action, note, status_after) "
        "VALUES (?,?,?,?,?,'SENT')",
        (task_id, now, instance_id, "release",
         f"释放回池：{reason.strip()[:200]}"))
    _pool_event(conn, task_id, instance_id, "pool_task_released",
                f"池任务 {task_id} 被 {instance_id} 释放回池：{reason.strip()[:120]}"
                f"（已释放 {(row['release_count'] or 0) + 1} 次）",
                f"release_{(row['release_count'] or 0) + 1}")
    conn.commit()
    return {"task_id": task_id, "status": "SENT",
            "release_count": (row["release_count"] or 0) + 1}


def assign_task(conn: sqlite3.Connection, task_id: str, *,
                to_instance: str, actor_instance: str) -> dict:
    """老板点选指派（§五①）：把池任务直接派给指定席位（含离线的）。

    调用方（Muse/老板通道）经 Bearer 鉴权；只对在池里的 SENT 任务有效。
    """
    if conn.execute("SELECT 1 FROM instances WHERE instance_id=?",
                    (to_instance,)).fetchone() is None:
        raise ValueError(f"目标席位不存在：{to_instance}")
    if to_instance == POOL_TO:
        raise ValueError("指派目标不能是 pool 本身")
    row = conn.execute("SELECT title FROM tasks WHERE task_id=?", (task_id,)).fetchone()
    if row is None:
        raise ValueError(f"任务不存在：{task_id}")
    now = _now()
    cur = conn.execute(
        "UPDATE tasks SET to_instance=?, updated_at=?, pool_timeout_notified=1, "
        "pool_deadline_at=NULL "
        "WHERE task_id=? AND status='SENT' AND to_instance='pool'",
        (to_instance, now, task_id))
    if cur.rowcount != 1:
        fresh = conn.execute("SELECT status, to_instance FROM tasks WHERE task_id=?",
                             (task_id,)).fetchone()
        raise ValueError(f"任务不在池里（当前 {fresh['status']} → "
                         f"{fresh['to_instance']}），指派未生效")
    conn.execute(
        "INSERT INTO task_events (task_id, at, actor_instance, action, note, status_after) "
        "VALUES (?,?,?,?,?,'SENT')",
        (task_id, now, actor_instance, "assign", f"老板点选指派 → {to_instance}"))
    _pool_event(conn, task_id, actor_instance, "pool_task_assigned",
                f"池任务 {task_id} 被指派给 {to_instance}（点选人：{actor_instance}）："
                f"{(row['title'] or '')[:80]}", "assigned")
    conn.commit()
    return {"task_id": task_id, "to_instance": to_instance, "status": "SENT"}


def pool_rearm(conn: sqlite3.Connection, task_id: str, *,
               extra_seconds: int, actor_instance: str) -> dict:
    """老板选「再挂一段时间」（§五②）：认领期限顺延，重新武装超时通知。"""
    if int(extra_seconds) <= 0:
        raise ValueError("extra_seconds 必须为正数")
    row = conn.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
    if row is None:
        raise ValueError(f"任务不存在：{task_id}")
    if row["status"] != "SENT" or row["to_instance"] != POOL_TO:
        raise ValueError(f"任务不在池里待认领（{row['status']} → "
                         f"{row['to_instance']}），无法顺延")
    now = _now()
    conn.execute(
        "UPDATE tasks SET pool_deadline_at=?, pool_timeout_notified=0, updated_at=? "
        "WHERE task_id=? AND status='SENT' AND to_instance='pool'",
        (_deadline_from(now, int(extra_seconds)), now, task_id))
    conn.execute(
        "INSERT INTO task_events (task_id, at, actor_instance, action, note, status_after) "
        "VALUES (?,?,?,?,?,'SENT')",
        (task_id, now, actor_instance, "pool_rearm",
         f"顺延 {int(extra_seconds) // 60} 分钟"))
    conn.commit()
    return {"task_id": task_id,
            "pool_deadline_at": _deadline_from(now, int(extra_seconds))}


def pool_list(conn: sqlite3.Connection, *, limit: int = 50) -> list[dict]:
    """待认领池任务（所有席位可读）。"""
    rows = conn.execute(
        "SELECT task_id, subject_id, from_instance, status, title, detail, context, "
        "created_at, risk, claim_count, release_count, release_reason, "
        "pool_entered_at, pool_deadline_at "
        "FROM tasks WHERE to_instance='pool' AND status='SENT' "
        "ORDER BY created_at LIMIT ?", (max(1, min(int(limit), 200)),)).fetchall()
    return [dict(r) for r in rows]


def _pool_seat_options(conn: sqlite3.Connection) -> list[dict]:
    """超时通知里的席位选项（§四）：在线优先、同级按在跑任务最少，
    POOL_SEAT_PRIORITY 里的排最前。含离线席位（老板可指派给离线的）。"""
    seats = conn.execute(
        "SELECT instance_id, last_seen_at FROM instances ORDER BY instance_id"
    ).fetchall()
    out = []
    for s in seats:
        iid = s["instance_id"]
        running = conn.execute(
            "SELECT COUNT(*) FROM tasks WHERE to_instance=? AND status IN "
            "('ACCEPTED','RUNNING','WAITING')", (iid,)).fetchone()[0]
        online = _age_seconds(s["last_seen_at"]) <= POOL_ONLINE_SECONDS
        out.append({"instance_id": iid, "online": online, "running": running})
    prio = {iid: i for i, iid in enumerate(POOL_SEAT_PRIORITY)}
    out.sort(key=lambda x: (not x["online"],          # 在线在前
                            prio.get(x["instance_id"], 99),  # 名单优先
                            x["running"]))            # 同级按在跑任务最少
    return out


def pool_sweep(conn: sqlite3.Connection) -> dict:
    """池巡检（inbox-worker 每轮调用）：

    ① 指定单转池：fallback_to_pool=1 且目标席位 fallback_after_seconds 内
       没 accept（仍 SENT）→ 自动转入公共栏（验收 #2）。
    ② 池任务超时：pool_deadline_at 已过且未通知过 → 发一条超时事件
       （含席位选项清单），老板点选走 assign / rearm / cancel（验收 #4）。
    两步都幂等：转池后状态/字段变化使条件不再命中；通知位 once-only。
    """
    now = _now()
    fell_back: list[str] = []
    # ① 指定单转池。判定信号是「没 accept」：本地巡检会代收件席自动签收
    #   （receive=知悉登记），所以兜底状态要含 RECEIVED；一旦真被 accept
    #   （含 risk=low 的自动接单）就视为已有人接，不再转池。
    rows = conn.execute(
        "SELECT task_id, from_instance, to_instance, title, fallback_after_seconds, "
        "created_at FROM tasks WHERE fallback_to_pool=1 AND status IN "
        "('SENT','RECEIVED') AND to_instance != 'pool'").fetchall()
    for r in rows:
        wait = _age_seconds(r["created_at"])
        limit = int(r["fallback_after_seconds"]
                    or POOL_CLAIM_DEADLINE_SECONDS)
        if wait < limit:
            continue
        cur = conn.execute(
            "UPDATE tasks SET to_instance='pool', status='SENT', claimed_by=NULL, "
            "pool_entered_at=?, pool_deadline_at=?, updated_at=? "
            "WHERE task_id=? AND fallback_to_pool=1 AND status IN ('SENT','RECEIVED') "
            "AND to_instance != 'pool'",
            (now, _deadline_from(now, POOL_CLAIM_DEADLINE_SECONDS), now,
             r["task_id"]))
        if cur.rowcount != 1:
            continue
        conn.execute(
            "INSERT INTO task_events (task_id, at, actor_instance, action, note, "
            "status_after) VALUES (?,?,?,?,?,'SENT')",
            (r["task_id"], now, r["from_instance"], "fallback_to_pool",
             f"{r['to_instance']} 超时未接（{limit} 秒），自动转入公共栏"))
        _pool_event(conn, r["task_id"], r["from_instance"], "pool_task_fallback",
                    f"任务 {r['task_id']} 原派 {r['to_instance']} 超时未接，"
                    f"已转入公共栏：{(r['title'] or '')[:80]}", "fallback")
        fell_back.append(r["task_id"])

    # ② 池任务超时 → 老板选项事件（幂等：pool_timeout_notified once-only）
    timed_out: list[str] = []
    prows = conn.execute(
        "SELECT task_id, from_instance, title, pool_deadline_at FROM tasks "
        "WHERE to_instance='pool' AND status='SENT' AND pool_timeout_notified=0 "
        "AND pool_deadline_at IS NOT NULL").fetchall()
    for r in prows:
        dl = r["pool_deadline_at"]
        try:
            overdue = datetime.fromisoformat(dl) <= datetime.fromisoformat(now)
        except (TypeError, ValueError):
            continue
        if not overdue:
            continue
        cur = conn.execute(
            "UPDATE tasks SET pool_timeout_notified=1, updated_at=? "
            "WHERE task_id=? AND pool_timeout_notified=0",
            (now, r["task_id"]))
        if cur.rowcount != 1:
            continue
        opts = _pool_seat_options(conn)
        parts = []
        for o in opts:
            state = "在线" if o["online"] else "离线"
            extra = f"，在跑{o['running']}单" if o["running"] else ""
            parts.append(f"{o['instance_id']}({state}{extra})")
        opt_text = "；".join(parts)
        conn.execute(
            "INSERT INTO task_events (task_id, at, actor_instance, action, note, "
            "status_after) VALUES (?,?,?,?,?,'SENT')",
            (r["task_id"], now, r["from_instance"], "pool_timeout",
             "认领期限已过无人接：老板可选 指派/再挂/取消"))
        _pool_event(conn, r["task_id"], r["from_instance"], "pool_task_timeout",
                    f"池任务 {r['task_id']} 超时无人认领：{(r['title'] or '')[:80]}。"
                    f"请老板选：① 指派给某个席位（{opt_text}） ② 再挂一段时间 "
                    f"③ 取消。执行：assign/rearm/cancel。",
                    "timeout")
        timed_out.append(r["task_id"])
    conn.commit()
    return {"fallback_to_pool": fell_back, "timeout_notified": timed_out}


# ---------------------------------------------------------------------------
# M4：在线状态 / 心跳 / 待办触发
# ---------------------------------------------------------------------------
#
# 「主动」在这里指**实例对实例**：一个实例发现收件箱有新任务、或有没读过的
# 事件，就主动去处理。它不需要常驻推送通道——每次心跳回来问一句
# 「我有没有新活」就够了，这也正好避开长连接的复杂度。

ONLINE_WINDOW_SECONDS = 90


def touch_instance(conn: sqlite3.Connection, instance_id: str) -> int:
    """实例报到：刷新 last_seen_at。返回心跳窗口秒数。"""
    row = conn.execute(
        "SELECT instance_id FROM instances WHERE instance_id=?", (instance_id,)
    ).fetchone()
    if row is None:
        raise ValueError(f"未登记的实例：{instance_id}")
    conn.execute("UPDATE instances SET last_seen_at=? WHERE instance_id=?",
                 (_now(), instance_id))
    conn.commit()
    return ONLINE_WINDOW_SECONDS


def _age_seconds(iso: str) -> float:
    from datetime import datetime
    try:
        then = datetime.fromisoformat(iso)
        now = datetime.fromisoformat(_now())
        return max(0.0, (now - then).total_seconds())
    except (TypeError, ValueError):
        return 1e9


def instances_status(conn: sqlite3.Connection,
                     subject_id: str = DEFAULT_SUBJECT_ID) -> list[dict]:
    rows = conn.execute(
        "SELECT * FROM instances WHERE subject_id=? ORDER BY started_at", (subject_id,)
    ).fetchall()
    out = []
    for r in rows:
        age = _age_seconds(r["last_seen_at"])
        out.append({**dict(r),
                    "online": age <= ONLINE_WINDOW_SECONDS,
                    "idle_seconds": round(age, 1)})
    return out


def inbox_summary(conn: sqlite3.Connection, instance_id: str) -> dict:
    """这个实例现在该干什么：多少新事件没读、多少个任务等我处理。

    这是 M4「主动协作触发」的判据——客户端心跳回来拿这个，
    发现 should_act 就主动开工，不需要服务端主动推。
    """
    row = conn.execute(
        "SELECT subject_id FROM instances WHERE instance_id=?", (instance_id,)
    ).fetchone()
    if row is None:
        raise ValueError(f"未登记的实例：{instance_id}")
    subject_id = row["subject_id"]

    total_cursor = latest_cursor(conn, subject_id)
    seen = get_sync_cursor(conn, instance_id, peer="*", subject_id=subject_id)
    unread = conn.execute(
        "SELECT COUNT(*) AS n FROM subject_events "
        "WHERE subject_id=? AND rowid>? AND (instance_id IS NULL OR instance_id<>?)",
        (subject_id, seen, instance_id),
    ).fetchone()["n"]

    waiting = conn.execute(
        "SELECT COUNT(*) AS n FROM tasks WHERE to_instance=? "
        "AND status IN ('SENT','RECEIVED','REVIEWING','NEGOTIATING')",
        (instance_id,),
    ).fetchone()["n"]
    running = conn.execute(
        "SELECT COUNT(*) AS n FROM tasks WHERE to_instance=? "
        "AND status IN ('ACCEPTED','RUNNING','WAITING')",
        (instance_id,),
    ).fetchone()["n"]

    return {
        "instance_id": instance_id,
        "subject_id": subject_id,
        "cursor": total_cursor,
        "seen_cursor": seen,
        "unread_events": unread,
        "tasks_waiting": waiting,
        "tasks_running": running,
        "should_act": bool(unread or waiting or running),
    }


# ---------------------------------------------------------------------------
# 文件租约：避免两个实例同时改同一个文件
# ---------------------------------------------------------------------------
#
# 这不是文件锁（那需要操作系统层面），而是**协作约定**：
# 改文件前先领租约，改完释放；租约到期自动失效，防止实例崩溃后永久占着。
# 它不阻止任何人写文件——它让「谁在改什么」可见。

LEASE_DEFAULT_TTL = 3600
# P1（ttl 封顶，2026-11-08）：租约是防脑裂写闸，不该能锁到 2058 年
# （实测 ttl=1e9 通过）。默认 1h、现有调用最长 30min，封顶 6h 足够宽裕。
LEASE_TTL_MAX_S = 6 * 3600


def normalize_lease_path(path: str) -> str:
    """租约键的**唯一**规范入口（雷 4 修复，2026-11-07）。

    旧版只做 `lstrip("/")` —— agent ③ 实测 6 种路径变体全部绕过：
    `docs/../docs/plan.md`、`./plan.md`、`//plan.md`、大写、尾斜杠、
    反斜杠混用都能生成不同的键，双方各持"有效租约"同写一个文件，
    fencing 防脑裂形同虚设。

    规范化三步（acquire / release / holds / 写校验四处统一走这里）：
      1. 反斜杠统一成正斜杠、去首尾空白、剥掉**所有**前导斜杠 ——
         租约路径是相对 ROOT 的项目内路径，前导斜杠不属于键；
      2. `os.path.normpath` 词法折叠 `./`、`../`、重复斜杠、尾斜杠。
         **刻意不碰文件系统**：键不能因为文件是否存在/软链而漂移；
      3. `os.path.normcase` —— Windows 文件系统大小写不敏感，键必须与
         文件系统同判（Plan.md 与 plan.md 是同一个文件）；POSIX 上是
         no-op，语义仍与该平台文件系统一致。最后把反斜杠转回正斜杠，
         键统一成正斜杠风格，台账里也可读。

    返回空串表示调用方传了空路径（acquire 会拒绝）；`../` 逃逸键原样
    保留 —— 能不能写到 ROOT 之外是 core_fs 的 ROOT 守卫（雷 5）管的事，
    键只负责「同一路径变体必须同一把锁」。
    """
    p = str(path or "").strip().replace("\\", "/").lstrip("/")
    if not p:
        return ""
    return os.path.normcase(os.path.normpath(p)).replace("\\", "/")


def acquire_lease(
    conn: sqlite3.Connection,
    path: str,
    instance_id: str,
    *,
    ttl_seconds: int = LEASE_DEFAULT_TTL,
    task_id: str | None = None,
    note: str | None = None,
) -> dict:
    """领一个文件租约。别人持有且未过期 → 抛 ValueError（告诉你是谁在改）。

    2026-11-07（外部调研 #8）：每次 acquire 都让该 path 的 fencing epoch +1，
    返回值带 epoch —— 写请求必须携带当前 epoch，旧 epoch 一律 409，
    防止「租约被抢/过期重发后，旧持有者继续写」的脑裂（Kleppmann fencing token）。
    """
    from datetime import datetime, timedelta, timezone

    path = normalize_lease_path(path)
    if not path:
        raise ValueError("path 不能为空")
    now = datetime.now(timezone.utc).astimezone()
    row = conn.execute("SELECT * FROM file_leases WHERE path=?", (path,)).fetchone()
    if row is not None:
        try:
            exp = datetime.fromisoformat(row["expires_at"])
        except (TypeError, ValueError):
            exp = now - timedelta(seconds=1)
        if exp > now and row["instance_id"] != instance_id:
            raise ValueError(
                f"{path} 正被 {row['instance_id']} 占用，租约到 {row['expires_at']}"
            )
    # P1（ttl 封顶）：min(上限, max(下限, 请求值))——60s 下限不变，
    # 上限 LEASE_TTL_MAX_S 兜住 ttl=1e9 这类把文件锁到 2058 年的请求。
    expires = (now + timedelta(
        seconds=min(max(60, int(ttl_seconds)), LEASE_TTL_MAX_S))).isoformat()
    conn.execute(
        "INSERT INTO file_leases (path, instance_id, task_id, acquired_at, expires_at, note) "
        "VALUES (?,?,?,?,?,?) ON CONFLICT(path) DO UPDATE SET "
        "instance_id=excluded.instance_id, task_id=excluded.task_id, "
        "acquired_at=excluded.acquired_at, expires_at=excluded.expires_at, "
        "note=excluded.note",
        (path, instance_id, task_id, now.isoformat(), expires, note),
    )
    conn.execute(
        "INSERT INTO file_lease_epochs (path, epoch) VALUES (?,1) "
        "ON CONFLICT(path) DO UPDATE SET epoch=file_lease_epochs.epoch+1",
        (path,),
    )
    epoch = conn.execute(
        "SELECT epoch FROM file_lease_epochs WHERE path=?", (path,)).fetchone()[0]
    conn.commit()
    return {"path": path, "instance_id": instance_id, "expires_at": expires,
            "epoch": epoch}


def release_lease(conn: sqlite3.Connection, path: str, instance_id: str) -> bool:
    path = normalize_lease_path(path)
    cur = conn.execute(
        "DELETE FROM file_leases WHERE path=? AND instance_id=?", (path, instance_id))
    conn.commit()
    return cur.rowcount > 0


def list_leases(conn: sqlite3.Connection) -> list[dict]:
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc).astimezone()
    out = []
    for r in conn.execute("SELECT * FROM file_leases ORDER BY path").fetchall():
        try:
            active = datetime.fromisoformat(r["expires_at"]) > now
        except (TypeError, ValueError):
            active = False
        out.append({**dict(r), "active": active})
    return out


# P1（exec 租约上下文，2026-11-08）：fs.run 白名单里这些 git 子命令会**改写
# 工作区文件**。他人持租约时走 exec 执行它们 = 绕过防脑裂写闸的后门
# （11-07 审查实测：git checkout 可覆盖他人持租约的文件）。只读子命令不受限。
GIT_WRITE_SUBCOMMANDS = {
    "checkout", "switch", "restore", "merge", "rebase", "revert",
    "stash", "pull", "reset", "clean",
}


def assert_exec_respects_leases(conn: sqlite3.Connection,
                                cmd: list, instance_id: str) -> None:
    """exec 前的租约守卫：git 可写子命令 × 他人活动租约 → 拒绝。

    存在**任何**他人持有的未过期租约就拦（不逐一解析 git 会碰哪些文件——
    checkout/merge 的落点是动态的，静态解析必然漏）。宁可让 exec 等一等，
    不让租约形同虚设。cmd 非 git、或子命令只读 → 直接放行，零开销。
    """
    if not cmd or str(cmd[0]).lower() != "git":
        return
    sub = str(cmd[1]).lower() if len(cmd) > 1 else ""
    if sub not in GIT_WRITE_SUBCOMMANDS:
        return
    now = datetime.now(timezone.utc).astimezone()
    try:
        rows = conn.execute(
            "SELECT path, instance_id, expires_at FROM file_leases").fetchall()
    except sqlite3.Error:
        return  # 极早期库连表都还没有：放行，别把正常路堵死
    conflicts: list[str] = []
    for r in rows:
        if str(r["instance_id"] or "") == str(instance_id or ""):
            continue  # 自己的租约自己处置
        try:
            exp = datetime.fromisoformat(str(r["expires_at"] or ""))
            if exp.tzinfo is None:
                exp = exp.replace(tzinfo=timezone.utc)
            if exp <= now:
                continue  # 已过期
        except (TypeError, ValueError):
            pass  # 解析不了按仍持有处理（fail closed）
        conflicts.append(f"{r['path']}（{r['instance_id']}，至 {r['expires_at']}）")
    if conflicts:
        raise ValueError(
            f"拒绝 exec：git {sub} 会改写工作区文件，而他人持有活动租约——"
            + "；".join(conflicts[:5])
            + "。等租约过期/释放，或由持有者自己执行。")


def holds_lease(conn: sqlite3.Connection, path: str, instance_id: str,
                epoch: int | None = None) -> bool:
    """这个实例目前是否持有该文件的有效租约。

    epoch（2026-11-07，fencing）：给定时校验「租约仍是当前这一任」——
    每次 acquire 都让该 path 的 epoch +1，旧 epoch 一律 False。
    epoch=None 保持旧语义（仅校验持有与未过期），供内部兼容路径。
    """
    from datetime import datetime, timezone
    path = normalize_lease_path(path)
    row = conn.execute("SELECT * FROM file_leases WHERE path=?", (path,)).fetchone()
    if row is None or row["instance_id"] != instance_id:
        return False
    try:
        alive = datetime.fromisoformat(row["expires_at"]) > datetime.now(timezone.utc).astimezone()
    except (TypeError, ValueError):
        return False
    if not alive:
        return False
    if epoch is not None:
        ep = conn.execute("SELECT epoch FROM file_lease_epochs WHERE path=?",
                          (path,)).fetchone()
        if ep is None or int(ep["epoch"]) != int(epoch):
            return False
    return True


# ---------------------------------------------------------------------------
# CE-4 档一（2026-11-08）：高危动作审批（approvals 生命周期）
# ---------------------------------------------------------------------------
#
# 规则（照《自主性权限与协商机制调研》§四档一）：
#   · 高危动作先拿审批单 → 老板批 → 客户端带 approval_id 重试 → 消费掉
#   · 审批单是**单次使用**：批 A 用 B、重复消费、过期消费，一律拒
#   · target 统一走 normalize_lease_path —— 路径变体视为同一目标
#     （批了 docs/plan.md，写 docs/../docs/plan.md 也是同一张单的事）

APPROVAL_TTL_HOURS = 24


def create_approval(
    conn: sqlite3.Connection,
    *,
    action: str,
    target: str,
    risk: str = "high",
    instance_id: str | None = None,
    subject_id: str | None = None,
    reason: str | None = None,
    route_to: str = "local_subject",
    task_id: str | None = None,
    scope: str | None = None,
) -> dict:
    """开一张高危动作审批单（status=pending）。支持路由目标（local_subject / boss-phone）与任务关联。"""
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc).astimezone().isoformat()
    approval_id = f"apv_{uuid.uuid4().hex[:12]}"
    route_val = str(route_to or "local_subject").strip() or "local_subject"
    conn.execute(
        "INSERT INTO approvals (approval_id, subject_id, instance_id, action, "
        "target, risk, reason, status, created_at, route_to, task_id, scope) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (approval_id, subject_id, instance_id, str(action),
         normalize_lease_path(target), risk, reason, "pending", now,
         route_val, task_id, scope))
    conn.commit()
    return {"approval_id": approval_id, "action": action,
            "target": normalize_lease_path(target), "risk": risk,
            "status": "pending", "created_at": now,
            "route_to": route_val, "task_id": task_id, "scope": scope}


def get_approval(conn: sqlite3.Connection, approval_id: str) -> dict | None:
    row = conn.execute("SELECT * FROM approvals WHERE approval_id=?",
                       (str(approval_id or ""),)).fetchone()
    return dict(row) if row else None


def decide_approval(
    conn: sqlite3.Connection,
    approval_id: str,
    *,
    decision: str,
    decided_by: str,
    note: str | None = None,
) -> dict:
    """老板裁决：approve / deny。只有 pending 能被裁决（不许改口覆盖）。"""
    dec = str(decision or "").lower()
    if dec not in ("approve", "deny"):
        raise ValueError("decision 只能是 approve / deny")
    ap = get_approval(conn, approval_id)
    if ap is None:
        raise ValueError(f"审批单不存在：{approval_id}")
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc).astimezone().isoformat()
    # 原子裁决（2026-11-08 探针 J1 抓到的并发 bug）：两连接同时裁决同一单，
    # "读→判→写"三步会双双通过——改成 WHERE status='pending' 的条件更新，
    # 只有抢到的那个 rowcount=1，败方拿到"不许改口"。
    cur = conn.execute(
        "UPDATE approvals SET status=?, decided_at=?, decided_by=?, note=? "
        "WHERE approval_id=? AND status='pending'",
        ("approved" if dec == "approve" else "denied",
         now, str(decided_by or "boss"), (note or "")[:500], ap["approval_id"]))
    if cur.rowcount == 0:
        now_ap = get_approval(conn, approval_id) or ap
        raise ValueError(f"审批单已是 {now_ap['status']}，不许改口（重新开单）")
    conn.commit()
    return {**ap, "status": ("approved" if dec == "approve" else "denied"),
            "decided_at": now, "decided_by": str(decided_by or "boss")}


def consume_approval(
    conn: sqlite3.Connection,
    approval_id: str,
    *,
    action: str,
    target: str,
) -> dict:
    """消费一张已批准的单：单次使用 + 动作/目标必须对得上 + 未过期。

    原子消费（2026-11-08 探针 J1 同款并发 bug 的连带修复）：两个连接
    同时用同一张单时，"读→判→写"会双双通过 → **高危动作被执行两次**。
    现在先做纯读校验（动作/目标/过期），最后用
    `WHERE status='approved'` 的条件更新原子占坑——只有抢到的那个
    rowcount=1，败方拿到"不能消费（单次使用）"。
    """
    from datetime import datetime, timedelta, timezone
    ap = get_approval(conn, approval_id)
    if ap is None:
        raise ValueError(f"审批单不存在：{approval_id}")
    if ap["action"] != str(action):
        raise ValueError(f"审批单批的是 {ap['action']}，不能用于 {action}")
    tgt = normalize_lease_path(target)
    if ap["target"] != tgt:
        raise ValueError(f"审批单批的目标是 {ap['target']}，与 {tgt} 不符")
    if ap["status"] == "approved":
        try:
            created = datetime.fromisoformat(ap["created_at"])
            if datetime.now(timezone.utc).astimezone() - created > timedelta(
                    hours=APPROVAL_TTL_HOURS):
                conn.execute(
                    "UPDATE approvals SET status='expired' WHERE approval_id=? "
                    "AND status='approved'", (ap["approval_id"],))
                conn.commit()
                raise ValueError(f"审批单已过期（{APPROVAL_TTL_HOURS}h），重新开单")
        except (TypeError, ValueError) as e:
            if "过期" in str(e):
                raise
    cur = conn.execute(
        "UPDATE approvals SET status='consumed' WHERE approval_id=? "
        "AND status='approved'", (ap["approval_id"],))
    if cur.rowcount == 0:
        now_ap = get_approval(conn, approval_id) or ap
        raise ValueError(f"审批单状态 {now_ap['status']}，不能消费（单次使用）")
    conn.commit()
    return {**ap, "status": "consumed"}


def list_approvals(conn: sqlite3.Connection, *,
                   status: str | None = "pending",
                   limit: int = 50) -> list[dict]:
    sql = "SELECT * FROM approvals"
    args: list = []
    if status:
        sql += " WHERE status=?"
        args.append(status)
    sql += " ORDER BY created_at DESC LIMIT ?"
    args.append(int(limit))
    return [dict(r) for r in conn.execute(sql, args).fetchall()]


# ---------------------------------------------------------------------------
# 中枢制 v2（借鉴 dsh-superagent Effects）：持久化副作用队列 + HealthBoard
# ---------------------------------------------------------------------------

class Later(Exception):
    """处理器抛出 = 「现在不方便」——延迟重排且**不计失败**。"""


EFFECT_MAX_ATTEMPTS = 5
EFFECT_BACKOFF_BASE_S = 2.0
EFFECT_BACKOFF_CAP_S = 300.0


def enqueue_effect(conn: sqlite3.Connection, *, kind: str,
                   payload: dict, dedup_key: str | None = None) -> dict:
    """对外动作入队（事务内）。同 kind+dedup_key 的 pending 自动合并——
    重复动作只保留最新 payload，不重复发送。"""
    from datetime import datetime, timezone
    now_iso = datetime.now(timezone.utc).astimezone().isoformat()
    if dedup_key:
        row = conn.execute(
            "SELECT effect_id FROM effects WHERE kind=? AND dedup_key=? AND status='pending'",
            (kind, dedup_key)).fetchone()
        if row:
            conn.execute("UPDATE effects SET payload=?, updated_at=? WHERE effect_id=?",
                         (json.dumps(payload, ensure_ascii=False), now_iso,
                          row["effect_id"]))
            conn.commit()
            return {"effect_id": row["effect_id"], "merged": True}
    eid = f"eff_{uuid.uuid4().hex[:10]}"
    conn.execute(
        "INSERT INTO effects (effect_id, kind, dedup_key, payload, status, "
        "attempts, next_run_at, created_at, updated_at) "
        "VALUES (?,?,?,?, 'pending', 0, ?, ?, ?)",
        (eid, kind, dedup_key, json.dumps(payload, ensure_ascii=False),
         now_iso, now_iso, now_iso))
    conn.commit()
    return {"effect_id": eid, "merged": False}


def _effect_next_run(attempts: int) -> str:
    """指数退避：2^n 秒，封顶 300s。"""
    from datetime import datetime, timedelta, timezone
    delay = min(EFFECT_BACKOFF_BASE_S * (2 ** max(0, attempts - 1)),
                EFFECT_BACKOFF_CAP_S)
    return (datetime.now(timezone.utc).astimezone()
            + timedelta(seconds=delay)).isoformat()


def run_due_effects(conn: sqlite3.Connection, handlers: dict, *,
                    max_total: int = 20) -> dict:
    """执行到期 effects。handlers: {kind: callable(payload: dict) -> None}。

    处理器抛 Later → 延迟重排不计失败；普通异常 → 指数退避重试，
    连续 EFFECT_MAX_ATTEMPTS 次 → dead（人工可查）。每种 kind 的健康
    由本函数写 component_health（唯一写者=执行器，HealthBoard 约定）。
    """
    from datetime import datetime, timezone
    now_iso = datetime.now(timezone.utc).astimezone().isoformat()
    rows = conn.execute(
        "SELECT * FROM effects WHERE status='pending' "
        "AND (next_run_at IS NULL OR next_run_at<=?) ORDER BY next_run_at LIMIT ?",
        (now_iso, int(max_total))).fetchall()
    done: list[str] = []
    retried: list[str] = []
    dead: list[str] = []
    later: list[str] = []
    health: dict[str, str] = {}
    for r in rows:
        eff = dict(r)
        handler = handlers.get(eff["kind"])
        if handler is None:
            continue   # 未注册的 kind 留在队列（等 worker 带着注册表来）
        try:
            handler(json.loads(eff["payload"]))
            conn.execute(
                "UPDATE effects SET status='done', last_error=NULL, updated_at=? "
                "WHERE effect_id=?", (now_iso, eff["effect_id"]))
            done.append(eff["effect_id"])
            health.setdefault(eff["kind"], "ok")
        except Later:
            conn.execute(
                "UPDATE effects SET next_run_at=?, updated_at=? WHERE effect_id=?",
                (_effect_next_run(1), now_iso, eff["effect_id"]))
            later.append(eff["effect_id"])
        except Exception as exc:  # noqa: BLE001
            attempts = int(eff["attempts"]) + 1
            err = f"{type(exc).__name__}: {exc}"[:400]
            if attempts >= EFFECT_MAX_ATTEMPTS:
                conn.execute(
                    "UPDATE effects SET status='dead', attempts=?, last_error=?, "
                    "updated_at=? WHERE effect_id=?",
                    (attempts, err, now_iso, eff["effect_id"]))
                dead.append(eff["effect_id"])
                health[eff["kind"]] = "degraded"
            else:
                conn.execute(
                    "UPDATE effects SET attempts=?, next_run_at=?, last_error=?, "
                    "updated_at=? WHERE effect_id=?",
                    (attempts, _effect_next_run(attempts), err, now_iso,
                     eff["effect_id"]))
                retried.append(eff["effect_id"])
                health[eff["kind"]] = "degraded"
    conn.commit()
    for kind, st in health.items():
        set_component_health(conn, f"effect:{kind}", st, f"effects {now_iso[:16]}")
    return {"scanned": len(rows), "done": done, "retried": retried,
            "dead": dead, "later": later}


def set_component_health(conn: sqlite3.Connection, component: str,
                         status: str, detail: str | None = None) -> dict:
    """HealthBoard 写入口（唯一写者=部件自己；重复写=刷新，不追加）。"""
    from datetime import datetime, timezone
    conn.execute(
        "INSERT INTO component_health (component, status, detail, updated_at) "
        "VALUES (?,?,?,?) ON CONFLICT(component) DO UPDATE SET "
        "status=excluded.status, detail=excluded.detail, "
        "updated_at=excluded.updated_at",
        (component, status, (detail or "")[:400],
         datetime.now(timezone.utc).astimezone().isoformat()))
    conn.commit()
    return {"component": component, "status": status}


def list_component_health(conn: sqlite3.Connection) -> list[dict]:
    return [dict(r) for r in conn.execute(
        "SELECT * FROM component_health ORDER BY component").fetchall()]


# ---------------------------------------------------------------------------
# Phase 1（2026-11-30）：事件裁决、结果反馈、死信恢复与同步监控
# ---------------------------------------------------------------------------

ADJUDICATION_DECISIONS = ("accepted", "partial", "deferred", "rejected")


def get_event(conn: sqlite3.Connection, event_id: str) -> dict | None:
    """读取单条事件及其全部裁决流水。"""
    row = conn.execute(
        "SELECT rowid AS cursor, * FROM subject_events WHERE event_id=?",
        (str(event_id or ""),),
    ).fetchone()
    if row is None:
        return None
    adjs = conn.execute(
        "SELECT * FROM event_adjudications WHERE event_id=? ORDER BY seq ASC",
        (row["event_id"],),
    ).fetchall()
    return {"event": dict(row), "adjudications": [dict(a) for a in adjs]}


def adjudicate_event(
    conn: sqlite3.Connection,
    event_id: str,
    *,
    decision: str,
    adjudicated_by: str,
    note: str | None = None,
    accepted_parts: list[str] | None = None,
    rejected_parts: list[str] | None = None,
    memory_items: list[dict] | None = None,
    force: bool = False,
) -> dict:
    """本地主体对跨节点事件进行最终裁决（采纳 / 部分采纳 / 暂缓 / 拒绝）。

    核心约束：
      - 事件接收（received）不等于主体已采纳。
      - 任何事件都**不能绕过本地裁决直接写正式记忆**；若传入 memory_items，
        仅在 accepted/partial 时以 pending 状态送入 memory_candidates 候选池。
      - 拒绝事件保留在只追加账本中，不删历史，不改主体核心记忆。
    """
    dec = str(decision or "").strip().lower()
    if dec not in ADJUDICATION_DECISIONS:
        raise ValueError(
            f"无效裁决 {decision!r}，只能是 {', '.join(ADJUDICATION_DECISIONS)}"
        )
    who = str(adjudicated_by or "").strip()
    if not who:
        raise ValueError("adjudicated_by 不能为空")

    ev = conn.execute(
        "SELECT * FROM subject_events WHERE event_id=?", (str(event_id or ""),)
    ).fetchone()
    if ev is None:
        raise ValueError(f"事件不存在：{event_id}")

    cur_status = str(ev["adjudication_status"] or "pending")
    if not force and cur_status in ("accepted", "partial", "rejected"):
        raise ValueError(
            f"事件 {event_id} 已完成裁决（{cur_status}），不能静默覆盖"
        )
    if dec == "partial" and not ((note or "").strip() or accepted_parts or rejected_parts):
        raise ValueError("partial 裁决必须说明采纳/拒绝范围（note 或 accepted_parts/rejected_parts）")
    if memory_items and dec not in ("accepted", "partial"):
        raise ValueError("只有 accepted / partial 裁决才能附带 memory_items 进入候选池")

    now = _now()
    adj_id = f"adj_{uuid.uuid4().hex[:12]}"
    candidate_id: str | None = None
    if memory_items:
        clean = []
        for it in memory_items[:20]:
            if not isinstance(it, dict) or not str(it.get("text") or "").strip():
                raise ValueError("memory_items 每条必须是非空 text 对象")
            clean.append({
                "type": str(it.get("type") or "FACT"),
                "text": str(it["text"]).strip()[:2000],
                "evidence": str(it.get("evidence") or f"event:{event_id}")[:500],
            })
        prop_instance = ev["instance_id"] or who
        candidate_id, _ = propose_memory_candidates(
            conn,
            instance_id=prop_instance,
            items=clean,
            source_environment=ev["source_environment"] or "unknown",
            note=f"事件裁决提案 {event_id} ({dec})",
            client_request_id=f"adj:{adj_id}",
        )

    origin_node = ev["origin_node"] or ev["instance_id"]
    origin_event_id = ev["origin_event_id"] or ev["event_id"]
    conn.execute(
        "INSERT INTO event_adjudications ("
        "adjudication_id, event_id, subject_id, origin_node, origin_event_id, "
        "decision, adjudicated_by, adjudicated_at, note, accepted_parts, "
        "rejected_parts, candidate_id, feedback_status"
        ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,'pending')",
        (
            adj_id, ev["event_id"], ev["subject_id"], origin_node, origin_event_id,
            dec, who, now, (note or "")[:1000] or None,
            json.dumps(accepted_parts, ensure_ascii=False) if accepted_parts is not None else None,
            json.dumps(rejected_parts, ensure_ascii=False) if rejected_parts is not None else None,
            candidate_id,
        ),
    )
    seq_row = conn.execute(
        "SELECT seq FROM event_adjudications WHERE adjudication_id=?", (adj_id,)
    ).fetchone()
    conn.execute(
        "UPDATE subject_events SET "
        "adjudication_status=?, adjudicated_at=?, adjudicated_by=?, "
        "adjudication_note=?, feedback_status='pending', feedback_at=? "
        "WHERE event_id=?",
        (dec, now, who, (note or "")[:1000] or None, now, ev["event_id"]),
    )
    conn.commit()
    return {
        "adjudication_id": adj_id,
        "seq": int(seq_row["seq"]) if seq_row else 0,
        "event_id": ev["event_id"],
        "subject_id": ev["subject_id"],
        "origin_node": origin_node,
        "origin_event_id": origin_event_id,
        "decision": dec,
        "adjudicated_by": who,
        "adjudicated_at": now,
        "note": (note or "")[:1000] or None,
        "accepted_parts": accepted_parts,
        "rejected_parts": rejected_parts,
        "candidate_id": candidate_id,
        "feedback_status": "pending",
    }


def list_event_verdicts(
    conn: sqlite3.Connection,
    *,
    subject_id: str = DEFAULT_SUBJECT_ID,
    origin_node: str | None = None,
    since_seq: int = 0,
    only_unacked: bool = False,
    limit: int = 100,
) -> list[dict]:
    """查询裁决结果队列，供源节点（Muse）拉取反馈。"""
    sql = (
        "SELECT a.*, e.event_type, e.dedup_key, e.instance_id, "
        "e.adjudication_status, e.out_of_order "
        "FROM event_adjudications a "
        "JOIN subject_events e ON a.event_id = e.event_id "
        "WHERE a.subject_id=? AND a.seq>?"
    )
    args: list = [subject_id, int(since_seq)]
    if origin_node:
        sql += " AND (a.origin_node=? OR e.instance_id=?)"
        args.extend([origin_node, origin_node])
    if only_unacked:
        sql += " AND a.feedback_status='pending'"
    sql += " ORDER BY a.seq ASC LIMIT ?"
    args.append(max(1, min(int(limit), 500)))
    rows = conn.execute(sql, args).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        for col in ("accepted_parts", "rejected_parts"):
            if d.get(col):
                try:
                    d[col] = json.loads(d[col])
                except (TypeError, json.JSONDecodeError):
                    pass
        out.append(d)
    return out


def ack_event_verdicts(
    conn: sqlite3.Connection,
    *,
    instance_id: str,
    event_ids: list[str] | None = None,
    adjudication_ids: list[str] | None = None,
    up_to_seq: int | None = None,
) -> dict:
    """源节点确认已收到裁决结果（feedback_status: pending -> acked）。"""
    iid = str(instance_id or "").strip()
    if not iid:
        raise ValueError("instance_id 不能为空")
    if conn.execute("SELECT 1 FROM instances WHERE instance_id=?", (iid,)).fetchone() is None:
        raise ValueError(f"未登记的实例：{iid}")
    if not event_ids and not adjudication_ids and up_to_seq is None:
        raise ValueError("必须提供 event_ids、adjudication_ids 或 up_to_seq")

    now = _now()
    conds = ["(origin_node=? OR event_id IN (SELECT event_id FROM subject_events WHERE instance_id=?))"]
    args: list = [iid, iid]
    sub_conds = []
    if adjudication_ids:
        sub_conds.append(f"adjudication_id IN ({','.join('?' * len(adjudication_ids))})")
        args.extend(adjudication_ids)
    if event_ids:
        sub_conds.append(f"event_id IN ({','.join('?' * len(event_ids))})")
        args.extend(event_ids)
    if up_to_seq is not None:
        sub_conds.append("seq <= ?")
        args.append(int(up_to_seq))
    conds.append("(" + " OR ".join(sub_conds) + ")")
    where = " AND ".join(conds)

    matched_rows = conn.execute(
        f"SELECT adjudication_id, event_id FROM event_adjudications WHERE {where}",
        args,
    ).fetchall()
    if not matched_rows:
        return {"acked_count": 0, "event_ids": [], "adjudication_ids": [], "acked_at": now}

    adj_list = [r["adjudication_id"] for r in matched_rows]
    ev_list = list(dict.fromkeys(r["event_id"] for r in matched_rows))
    cur = conn.execute(
        f"UPDATE event_adjudications SET feedback_status='acked', feedback_ack_at=? "
        f"WHERE feedback_status='pending' AND adjudication_id IN ({','.join('?' * len(adj_list))})",
        [now, *adj_list],
    )
    conn.execute(
        f"UPDATE subject_events SET feedback_status='acked', feedback_ack_at=? "
        f"WHERE feedback_status='pending' AND event_id IN ({','.join('?' * len(ev_list))})",
        [now, *ev_list],
    )
    conn.commit()
    return {
        "acked_count": cur.rowcount,
        "event_ids": ev_list,
        "adjudication_ids": adj_list,
        "acked_at": now,
    }


def record_sync_dead_letter(
    conn: sqlite3.Connection,
    *,
    origin_node: str,
    payload: dict,
    error: str,
    origin_event_id: str | None = None,
    event_type: str | None = None,
    attempts: int = 1,
    subject_id: str = DEFAULT_SUBJECT_ID,
    note: str | None = None,
) -> dict:
    """登记跨节点同步死信（持久化留痕，支持人工检查与恢复）。"""
    node = str(origin_node or "").strip()
    if not node:
        raise ValueError("origin_node 不能为空")
    now = _now()
    oeid = (str(origin_event_id).strip() if origin_event_id else "") or None
    if oeid:
        existing = conn.execute(
            "SELECT * FROM sync_dead_letters "
            "WHERE subject_id=? AND origin_node=? AND origin_event_id=? AND status='dead'",
            (subject_id, node, oeid),
        ).fetchone()
        if existing:
            conn.execute(
                "UPDATE sync_dead_letters SET error=?, attempts=?, updated_at=?, "
                "payload=?, note=COALESCE(?, note) WHERE dead_id=?",
                (
                    str(error)[:1000], max(int(attempts), int(existing["attempts"])),
                    now, json.dumps(payload, ensure_ascii=False), note,
                    existing["dead_id"],
                ),
            )
            conn.commit()
            row = conn.execute(
                "SELECT * FROM sync_dead_letters WHERE dead_id=?",
                (existing["dead_id"],),
            ).fetchone()
            return dict(row)

    dead_id = f"dead_{uuid.uuid4().hex[:12]}"
    conn.execute(
        "INSERT INTO sync_dead_letters ("
        "dead_id, subject_id, origin_node, origin_event_id, event_type, "
        "payload, error, attempts, status, created_at, updated_at, note"
        ") VALUES (?,?,?,?,?,?,?,?,'dead',?,?,?)",
        (
            dead_id, subject_id, node, oeid, event_type,
            json.dumps(payload, ensure_ascii=False),
            str(error)[:1000], max(1, int(attempts)), now, now, note,
        ),
    )
    conn.commit()
    return {
        "dead_id": dead_id,
        "subject_id": subject_id,
        "origin_node": node,
        "origin_event_id": oeid,
        "event_type": event_type,
        "status": "dead",
        "attempts": max(1, int(attempts)),
        "created_at": now,
    }


def list_sync_dead_letters(
    conn: sqlite3.Connection,
    *,
    subject_id: str = DEFAULT_SUBJECT_ID,
    status: str | None = "dead",
    limit: int = 50,
) -> list[dict]:
    sql = "SELECT * FROM sync_dead_letters WHERE subject_id=?"
    args: list = [subject_id]
    if status:
        sql += " AND status=?"
        args.append(status)
    sql += " ORDER BY created_at DESC LIMIT ?"
    args.append(max(1, min(int(limit), 200)))
    out = []
    for r in conn.execute(sql, args).fetchall():
        d = dict(r)
        try:
            d["payload"] = json.loads(d["payload"])
        except (TypeError, json.JSONDecodeError):
            pass
        out.append(d)
    return out


def recover_sync_dead_letter(
    conn: sqlite3.Connection,
    dead_id: str,
    *,
    actor_instance: str,
    retry_ingest: bool = True,
    note: str | None = None,
) -> dict:
    """人工恢复死信：可选重新投递进事件账本并标记 recovered。"""
    row = conn.execute(
        "SELECT * FROM sync_dead_letters WHERE dead_id=?", (str(dead_id or ""),)
    ).fetchone()
    if row is None:
        raise ValueError(f"死信不存在：{dead_id}")
    if row["status"] != "dead":
        raise ValueError(f"死信 {dead_id} 当前状态为 {row['status']}，不可重复恢复")

    now = _now()
    recovered_eid: str | None = None
    created = False
    if retry_ingest:
        try:
            pl = json.loads(row["payload"])
        except (TypeError, json.JSONDecodeError) as exc:
            raise ValueError(f"死信载荷损坏，无法重投：{exc}") from None
        if not isinstance(pl, dict):
            raise ValueError("死信载荷必须是 JSON 对象")
        try:
            recovered_eid, created = append_event(
                conn,
                instance_id=str(pl.get("instance_id") or row["origin_node"]),
                event_type=str(pl.get("event_type") or row["event_type"] or "experience"),
                content=str(pl.get("content") or pl.get("event_content") or ""),
                source_environment=str(pl.get("source_environment") or "unknown"),
                occurred_at=pl.get("occurred_at"),
                participants=pl.get("participants"),
                task_id=pl.get("task_id"),
                result=pl.get("result"),
                provenance=pl.get("provenance") or f"dead_letter:{dead_id}",
                dedup_key=pl.get("dedup_key"),
                supersedes=pl.get("supersedes"),
                origin_node=pl.get("origin_node") or row["origin_node"],
                origin_event_id=pl.get("origin_event_id") or row["origin_event_id"],
                origin_seq=pl.get("origin_seq"),
            )
        except Exception as exc:
            conn.execute(
                "UPDATE sync_dead_letters SET attempts=attempts+1, error=?, updated_at=? "
                "WHERE dead_id=?",
                (f"{type(exc).__name__}: {exc}"[:1000], now, row["dead_id"]),
            )
            conn.commit()
            raise

    new_status = "recovered" if retry_ingest else "dismissed"
    conn.execute(
        "UPDATE sync_dead_letters SET status=?, updated_at=?, recovered_at=?, "
        "recovered_event_id=?, note=? WHERE dead_id=?",
        (
            new_status, now, now, recovered_eid,
            note or f"recovered by {actor_instance}", row["dead_id"],
        ),
    )
    conn.commit()
    return {
        "dead_id": row["dead_id"],
        "status": new_status,
        "recovered_event_id": recovered_eid,
        "created": created,
        "recovered_at": now,
    }


def sync_status_summary(
    conn: sqlite3.Connection,
    subject_id: str = DEFAULT_SUBJECT_ID,
) -> dict:
    """跨节点事件同步健康与状态汇总（供 /api/sync/status 监控用）。"""
    latest = latest_cursor(conn, subject_id)
    cursors = list_sync_cursors(conn, subject_id)
    ev_total = conn.execute(
        "SELECT COUNT(*) FROM subject_events WHERE subject_id=?", (subject_id,)
    ).fetchone()[0]
    ooo_count = conn.execute(
        "SELECT COUNT(*) FROM subject_events WHERE subject_id=? AND out_of_order=1",
        (subject_id,),
    ).fetchone()[0]

    adj_counts = {k: 0 for k in ("pending", "accepted", "partial", "deferred", "rejected")}
    for r in conn.execute(
        "SELECT adjudication_status, COUNT(*) AS n FROM subject_events "
        "WHERE subject_id=? GROUP BY adjudication_status",
        (subject_id,),
    ).fetchall():
        adj_counts[str(r["adjudication_status"] or "pending")] = int(r["n"])

    fb_counts = {"none": 0, "pending": 0, "acked": 0}
    for r in conn.execute(
        "SELECT feedback_status, COUNT(*) AS n FROM subject_events "
        "WHERE subject_id=? GROUP BY feedback_status",
        (subject_id,),
    ).fetchall():
        fb_counts[str(r["feedback_status"] or "none")] = int(r["n"])

    dead_counts = {"dead": 0, "recovered": 0, "dismissed": 0}
    for r in conn.execute(
        "SELECT status, COUNT(*) AS n FROM sync_dead_letters "
        "WHERE subject_id=? GROUP BY status",
        (subject_id,),
    ).fetchall():
        dead_counts[str(r["status"] or "dead")] = int(r["n"])

    return {
        "subject_id": subject_id,
        "latest_cursor": latest,
        "events_total": int(ev_total),
        "out_of_order_count": int(ooo_count),
        "adjudication_counts": adj_counts,
        "feedback_counts": fb_counts,
        "dead_letters": dead_counts,
        "cursors": cursors,
        "instances": instances_status(conn, subject_id),
        "component_health": [
            c for c in list_component_health(conn)
            if c["component"].startswith(("sync", "event", "consolidator", "patrol"))
        ],
    }



# ---------------------------------------------------------------------------
# Phase 4 子模块重导出（保持 companion_core 对外统一门面兼容）
# ---------------------------------------------------------------------------
from core_auth import (  # noqa: E402,F401
    NODE_ROLES,
    ROLE_SCOPES,
    _LOCAL_ONLY_SCOPES,
    _parse_iso_dt,
    append_audit_log,
    check_task_permission,
    grant_task_permission,
    has_scope,
    hash_token,
    issue_node_token,
    list_audit_logs,
    list_node_tokens,
    list_task_permissions,
    revoke_node_token,
    rotate_node_token,
    verify_node_token,
)
from core_ledger import (  # noqa: E402,F401
    check_task_call_quota,
    global_budget_verdict,
    record_model_usage,
    summarize_unified_costs,
)
from core_timeout import (  # noqa: E402,F401
    recover_task,
    sweep_task_timeouts,
    task_logs_and_costs,
    tasks_overview,
)
