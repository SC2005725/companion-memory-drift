"""共生 · Phase 1 跨节点可靠事件同步器（持久化发件箱 + 自动重试 + 双端回环去重 + 裁决反馈）。

只依赖 Python 标准库与 `core_client.py`，可单独复制到 Muse 云端节点运行，
无需本地 `companion_core.db`。

## 解决了什么断点

1. **持久化发件箱（EventOutbox，SQLite WAL）**：事件先落本地盘再发往 Core API，
   断网 / 电脑关机期间产生的所有事件安全持久化，开机恢复后按序自动补传。
2. **失败退避与死信恢复**：区分「链路离线/电脑关机」与「载荷异常」，记录失败次数
   与错误信息；超限进入 `dead` 死信队列，支持人工查看与 `recover_dead` 重放。
3. **双端回环去重与乱序保护**：每条事件自带 `(origin_node, origin_event_id, origin_seq)`，
   拉取端除 `exclude_instance`/`exclude_origin` 外，还在本地记录已处理事件账本，
   游标单调递增（结合服务端 `/api/sync-cursor`），防止重复与乱序回灌。
4. **三阶段裁决反馈**：支持拉取本地主体裁决结果（accepted / partial / deferred / rejected），
   同步更新本地发件箱台账并向服务端发送 ack。

用法：
    from core_client import CoreClient
    from core_sync import SyncWorker

    cli = CoreClient("http://127.0.0.1:8770", token="…")
    w = SyncWorker(cli, instance_id="heci_001_muse")
    w.enqueue(event_type="experience", content="云端发现一个新线索")
    summary = w.sync_once()
"""
from __future__ import annotations

import argparse
import io
import json
import sqlite3
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from core_client import CoreError, CoreTransportError


def _now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat()


def _parse_ts(val: str | None) -> datetime | None:
    s = str(val or "").strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    return dt if dt.tzinfo is not None else dt.astimezone()


def _default_state_dir() -> Path:
    try:
        import companion_core as core
        return core.CORE_DIR / "sync"
    except ImportError:
        return Path(__file__).resolve().parent.parent / "core" / "sync"


_OUTBOX_SCHEMA = """
CREATE TABLE IF NOT EXISTS outbox_events (
    seq                INTEGER PRIMARY KEY AUTOINCREMENT,
    origin_node        TEXT NOT NULL,
    origin_event_id    TEXT NOT NULL,
    event_type         TEXT NOT NULL,
    content            TEXT NOT NULL,
    source_environment TEXT NOT NULL,
    occurred_at        TEXT NOT NULL,
    dedup_key          TEXT,
    extra_json         TEXT,
    status             TEXT NOT NULL DEFAULT 'pending',
    attempts           INTEGER NOT NULL DEFAULT 0,
    total_failures     INTEGER NOT NULL DEFAULT 0,
    last_error         TEXT,
    next_retry_at      TEXT NOT NULL,
    created_at         TEXT NOT NULL,
    updated_at         TEXT NOT NULL,
    sent_at            TEXT,
    dead_at            TEXT,
    dead_reason        TEXT,
    server_event_id    TEXT,
    server_cursor      INTEGER,
    verdict_status     TEXT,
    verdict_note       TEXT,
    verdict_by         TEXT,
    verdict_at         TEXT,
    UNIQUE(origin_node, origin_event_id)
);
CREATE INDEX IF NOT EXISTS ix_outbox_due ON outbox_events(status, next_retry_at, seq);

CREATE TABLE IF NOT EXISTS seen_inbound_events (
    origin_node     TEXT NOT NULL,
    origin_event_id TEXT NOT NULL,
    server_event_id TEXT,
    server_cursor   INTEGER,
    processed_at    TEXT NOT NULL,
    PRIMARY KEY (origin_node, origin_event_id)
);

CREATE TABLE IF NOT EXISTS sync_meta (
    key        TEXT PRIMARY KEY,
    value      TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""

_OFFLINE_HTTP_STATUS = frozenset({429, 502, 503, 504})
_PERMANENT_HTTP_STATUS = frozenset({400, 404, 405, 422})


class EventOutbox:
    """持久化事件发件箱（SQLite WAL）。"""

    def __init__(
        self,
        db_path: Path | str,
        *,
        instance_id: str,
        max_attempts: int = 5,
        backoff_base_s: float = 5.0,
        backoff_cap_s: float = 300.0,
        dead_on_offline: bool = False,
    ):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.instance_id = instance_id
        self.max_attempts = max(1, int(max_attempts))
        self.backoff_base_s = max(0.0, float(backoff_base_s))
        self.backoff_cap_s = max(0.0, float(backoff_cap_s))
        self.dead_on_offline = bool(dead_on_offline)
        self._init_db()

    def _conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        return conn

    def _init_db(self) -> None:
        conn = self._conn()
        try:
            conn.executescript(_OUTBOX_SCHEMA)
            conn.commit()
        finally:
            conn.close()

    def _get_meta(self, conn: sqlite3.Connection, key: str, default: str | None = None) -> str | None:
        row = conn.execute("SELECT value FROM sync_meta WHERE key=?", (key,)).fetchone()
        return row["value"] if row else default

    def _set_meta(self, conn: sqlite3.Connection, key: str, value: str) -> None:
        conn.execute(
            "INSERT INTO sync_meta (key, value, updated_at) VALUES (?,?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
            (key, str(value), _now()),
        )

    def _next_retry(self, attempts: int, now_dt: datetime) -> str:
        if self.backoff_base_s <= 0:
            return now_dt.isoformat()
        delay = min(self.backoff_base_s * (2 ** max(0, attempts - 1)), self.backoff_cap_s)
        return (now_dt + timedelta(seconds=delay)).isoformat()

    def enqueue(
        self,
        *,
        event_type: str,
        content: str,
        source_environment: str | None = None,
        dedup_key: str | None = None,
        origin_node: str | None = None,
        origin_event_id: str | None = None,
        occurred_at: str | None = None,
        **extra,
    ) -> dict:
        """持久化一条待发事件。即使离线/关机也会立即落盘，不会丢失。"""
        node = (origin_node or self.instance_id).strip()
        oeid = (origin_event_id or f"oevt_{uuid.uuid4().hex[:12]}").strip()
        env = (source_environment or node.split("_")[-1]).strip() or "unknown"
        dkey = dedup_key if dedup_key is not None else f"{node}:{oeid}"
        now = _now()
        extra_clean = {k: v for k, v in extra.items() if v is not None}

        conn = self._conn()
        try:
            existing = conn.execute(
                "SELECT * FROM outbox_events WHERE origin_node=? AND origin_event_id=?",
                (node, oeid),
            ).fetchone()
            if existing:
                return {**dict(existing), "queued": False, "created": False}
            conn.execute(
                "INSERT INTO outbox_events ("
                "origin_node, origin_event_id, event_type, content, source_environment, "
                "occurred_at, dedup_key, extra_json, status, attempts, total_failures, "
                "next_retry_at, created_at, updated_at"
                ") VALUES (?,?,?,?,?,?,?,?,'pending',0,0,?,?,?)",
                (
                    node, oeid, event_type, content, env,
                    occurred_at or now, dkey,
                    json.dumps(extra_clean, ensure_ascii=False) if extra_clean else None,
                    now, now, now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM outbox_events WHERE origin_node=? AND origin_event_id=?",
                (node, oeid),
            ).fetchone()
            conn.commit()
            return {**dict(row), "queued": True, "created": True}
        finally:
            conn.close()

    @staticmethod
    def _is_offline_error(exc: BaseException) -> bool:
        if isinstance(exc, (CoreTransportError, OSError)):
            return True
        if isinstance(exc, CoreError) and exc.status in _OFFLINE_HTTP_STATUS:
            return True
        return False

    def _deliver_row(
        self,
        conn: sqlite3.Connection,
        client,
        r: sqlite3.Row,
        now_dt: datetime,
        *,
        report_dead_to_server: bool = False,
    ) -> tuple[str, dict, BaseException | None]:
        """发送单条发件箱记录并落库更新状态。返回 (outcome, detail, exc)。"""
        now_iso = now_dt.isoformat()
        extra = json.loads(r["extra_json"]) if r["extra_json"] else {}
        try:
            resp = client.post_event(
                instance_id=self.instance_id,
                event_type=r["event_type"],
                content=r["content"],
                source_environment=r["source_environment"],
                dedup_key=r["dedup_key"],
                occurred_at=r["occurred_at"],
                origin_node=r["origin_node"],
                origin_event_id=r["origin_event_id"],
                origin_seq=int(r["seq"]),
                **extra,
            )
            conn.execute(
                "UPDATE outbox_events SET status='sent', sent_at=?, updated_at=?, "
                "last_error=NULL, server_event_id=?, server_cursor=?, "
                "verdict_status=COALESCE(verdict_status, ?) WHERE seq=?",
                (
                    now_iso, now_iso,
                    resp.get("event_id"),
                    resp.get("cursor"),
                    resp.get("adjudication_status", "pending"),
                    r["seq"],
                ),
            )
            self._set_meta(conn, "consecutive_offline", "0")
            self._set_meta(conn, "last_flush_at", now_iso)
            self._set_meta(conn, "last_error", "")
            conn.commit()
            return "sent", {
                "seq": r["seq"],
                "origin_event_id": r["origin_event_id"],
                "server_event_id": resp.get("event_id"),
                "created": resp.get("created"),
                "out_of_order": bool(resp.get("out_of_order")),
                "response": resp,
            }, None
        except Exception as exc:  # noqa: BLE001
            err = f"{type(exc).__name__}: {exc}"[:400]
            attempts = int(r["attempts"]) + 1
            total_failures = int(r["total_failures"]) + 1
            is_offline = self._is_offline_error(exc)
            is_permanent_4xx = (
                isinstance(exc, CoreError) and exc.status in _PERMANENT_HTTP_STATUS
            )
            move_dead = (
                is_permanent_4xx
                or (not is_offline and attempts >= self.max_attempts)
                or (is_offline and self.dead_on_offline and attempts >= self.max_attempts)
            )
            if move_dead:
                reason = (
                    f"HTTP {exc.status}" if isinstance(exc, CoreError)
                    else "max_attempts_exhausted"
                )
                conn.execute(
                    "UPDATE outbox_events SET status='dead', attempts=?, "
                    "total_failures=?, last_error=?, updated_at=?, "
                    "dead_at=?, dead_reason=? WHERE seq=?",
                    (attempts, total_failures, err, now_iso, now_iso, reason, r["seq"]),
                )
                conn.commit()
                if report_dead_to_server and not is_offline:
                    try:
                        client.report_dead_letter(
                            origin_node=r["origin_node"],
                            origin_event_id=r["origin_event_id"],
                            event_type=r["event_type"],
                            payload={
                                "instance_id": self.instance_id,
                                "event_type": r["event_type"],
                                "content": r["content"],
                                "source_environment": r["source_environment"],
                                "occurred_at": r["occurred_at"],
                                "dedup_key": r["dedup_key"],
                                "origin_node": r["origin_node"],
                                "origin_event_id": r["origin_event_id"],
                                "origin_seq": int(r["seq"]),
                                **extra,
                            },
                            error=err,
                            attempts=attempts,
                            note=reason,
                        )
                    except Exception:  # noqa: BLE001
                        pass
                return "dead", {
                    "seq": r["seq"],
                    "origin_event_id": r["origin_event_id"],
                    "attempts": attempts,
                    "reason": reason,
                    "error": err,
                }, exc

            next_at = self._next_retry(attempts, now_dt)
            conn.execute(
                "UPDATE outbox_events SET attempts=?, total_failures=?, "
                "last_error=?, next_retry_at=?, updated_at=? WHERE seq=?",
                (attempts, total_failures, err, next_at, now_iso, r["seq"]),
            )
            if is_offline:
                prev_off = int(self._get_meta(conn, "consecutive_offline", "0") or 0)
                self._set_meta(conn, "consecutive_offline", str(prev_off + 1))
            self._set_meta(conn, "last_error", err)
            conn.commit()
            return ("offline" if is_offline else "deferred"), {
                "seq": r["seq"],
                "origin_event_id": r["origin_event_id"],
                "attempts": attempts,
                "next_retry_at": next_at,
                "error": err,
            }, exc

    def flush(
        self,
        client,
        *,
        limit: int = 50,
        now: datetime | None = None,
        ignore_backoff: bool = False,
        report_dead_to_server: bool = False,
    ) -> dict:
        """按本地 seq 顺序重放待发事件。链路离线时保留顺序并停止本轮后续尝试。"""
        now_dt = now or datetime.now(timezone.utc).astimezone()
        sent: list[dict] = []
        deferred: list[dict] = []
        dead: list[dict] = []
        offline = False
        last_error: str | None = None

        conn = self._conn()
        try:
            if ignore_backoff:
                rows = conn.execute(
                    "SELECT * FROM outbox_events WHERE status='pending' "
                    "ORDER BY seq ASC LIMIT ?",
                    (max(1, int(limit)),),
                ).fetchall()
            else:
                all_pending = conn.execute(
                    "SELECT * FROM outbox_events WHERE status='pending' ORDER BY seq ASC"
                ).fetchall()
                rows = []
                for r in all_pending:
                    nr = _parse_ts(r["next_retry_at"])
                    if nr is None or nr <= now_dt:
                        rows.append(r)
                        if len(rows) >= max(1, int(limit)):
                            break

            for r in rows:
                outcome, detail, _ = self._deliver_row(
                    conn, client, r, now_dt,
                    report_dead_to_server=report_dead_to_server,
                )
                if outcome == "sent":
                    sent.append({k: v for k, v in detail.items() if k != "response"})
                elif outcome == "dead":
                    last_error = detail["error"]
                    dead.append(detail)
                elif outcome == "offline":
                    last_error = detail["error"]
                    deferred.append(detail)
                    offline = True
                    break
                else:
                    last_error = detail["error"]
                    deferred.append(detail)
        finally:
            conn.close()

        return {
            "sent": sent,
            "deferred": deferred,
            "dead": dead,
            "offline": offline,
            "last_error": last_error,
        }

    def list_pending(self, limit: int = 50) -> list[dict]:
        conn = self._conn()
        try:
            rows = conn.execute(
                "SELECT * FROM outbox_events WHERE status='pending' ORDER BY seq ASC LIMIT ?",
                (max(1, int(limit)),),
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def list_dead(self, limit: int = 50) -> list[dict]:
        conn = self._conn()
        try:
            rows = conn.execute(
                "SELECT * FROM outbox_events WHERE status='dead' ORDER BY seq ASC LIMIT ?",
                (max(1, int(limit)),),
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def get_event(self, origin_event_id: str) -> dict | None:
        conn = self._conn()
        try:
            row = conn.execute(
                "SELECT * FROM outbox_events WHERE origin_event_id=?",
                (origin_event_id,),
            ).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    def recover_dead(
        self,
        origin_event_id: str | None = None,
        *,
        all_dead: bool = False,
    ) -> dict:
        """人工恢复死信：将 dead 重置为 pending，清零当前重试计数（保留 total_failures）。"""
        if not origin_event_id and not all_dead:
            raise ValueError("必须指定 origin_event_id 或 all_dead=True")
        now = _now()
        conn = self._conn()
        try:
            if all_dead:
                cur = conn.execute(
                    "UPDATE outbox_events SET status='pending', attempts=0, "
                    "next_retry_at=?, updated_at=?, dead_at=NULL, dead_reason=NULL "
                    "WHERE status='dead'",
                    (now, now),
                )
            else:
                cur = conn.execute(
                    "UPDATE outbox_events SET status='pending', attempts=0, "
                    "next_retry_at=?, updated_at=?, dead_at=NULL, dead_reason=NULL "
                    "WHERE origin_event_id=? AND status='dead'",
                    (now, now, origin_event_id),
                )
            conn.commit()
            return {"recovered": cur.rowcount, "recovered_at": now}
        finally:
            conn.close()

    def abandon_dead(self, origin_event_id: str, reason: str = "manual abandon") -> bool:
        now = _now()
        conn = self._conn()
        try:
            cur = conn.execute(
                "UPDATE outbox_events SET status='abandoned', dead_reason=?, updated_at=? "
                "WHERE origin_event_id=? AND status='dead'",
                (reason[:400], now, origin_event_id),
            )
            conn.commit()
            return cur.rowcount > 0
        finally:
            conn.close()

    def apply_verdict(self, verdict: dict) -> bool:
        """把本地主体裁决结果回写发件箱本地台账。"""
        oeid = verdict.get("origin_event_id")
        seid = verdict.get("event_id")
        conn = self._conn()
        try:
            cur = conn.execute(
                "UPDATE outbox_events SET verdict_status=?, verdict_note=?, "
                "verdict_by=?, verdict_at=?, updated_at=? "
                "WHERE (origin_event_id=? OR server_event_id=?)",
                (
                    verdict.get("decision") or verdict.get("adjudication_status"),
                    verdict.get("note"),
                    verdict.get("adjudicated_by"),
                    verdict.get("adjudicated_at"),
                    _now(),
                    oeid or "",
                    seid or "",
                ),
            )
            conn.commit()
            return cur.rowcount > 0
        finally:
            conn.close()

    def stats(self) -> dict:
        conn = self._conn()
        try:
            by_status = {"pending": 0, "sent": 0, "dead": 0, "abandoned": 0}
            for r in conn.execute(
                "SELECT status, COUNT(*) AS n FROM outbox_events GROUP BY status"
            ).fetchall():
                by_status[str(r["status"])] = int(r["n"])

            verdicts = {}
            for r in conn.execute(
                "SELECT COALESCE(verdict_status, 'untracked') AS vs, COUNT(*) AS n "
                "FROM outbox_events WHERE status='sent' GROUP BY vs"
            ).fetchall():
                verdicts[str(r["vs"])] = int(r["n"])

            oldest_pending = conn.execute(
                "SELECT MIN(created_at) AS ts FROM outbox_events WHERE status='pending'"
            ).fetchone()["ts"]
            seen_inbound = conn.execute(
                "SELECT COUNT(*) FROM seen_inbound_events"
            ).fetchone()[0]
            return {
                "instance_id": self.instance_id,
                "db_path": str(self.db_path),
                "counts": by_status,
                "verdicts": verdicts,
                "oldest_pending_at": oldest_pending,
                "seen_inbound_count": int(seen_inbound),
                "consecutive_offline": int(self._get_meta(conn, "consecutive_offline", "0") or 0),
                "last_flush_at": self._get_meta(conn, "last_flush_at"),
                "last_pull_at": self._get_meta(conn, "last_pull_at"),
                "last_error": self._get_meta(conn, "last_error") or None,
            }
        finally:
            conn.close()


class SyncWorker:
    """双向可靠事件同步器：本地持久化发件箱 + 自动重试 + 双端回环去重 + 裁决反馈。"""

    def __init__(
        self,
        client,
        *,
        instance_id: str,
        state_dir: Path | None = None,
        max_attempts: int = 5,
        backoff_base_s: float = 5.0,
        backoff_cap_s: float = 300.0,
        dead_on_offline: bool = False,
    ):
        self.client = client
        self.instance_id = instance_id
        self.dir = Path(state_dir) if state_dir is not None else _default_state_dir()
        self.dir.mkdir(parents=True, exist_ok=True)
        self.state_file = self.dir / f"{instance_id}.json"
        self.outbox = EventOutbox(
            self.dir / f"{instance_id}_outbox.db",
            instance_id=instance_id,
            max_attempts=max_attempts,
            backoff_base_s=backoff_base_s,
            backoff_cap_s=backoff_cap_s,
            dead_on_offline=dead_on_offline,
        )
        self._state = self._load()

    # --- 游标 ---------------------------------------------------------------
    def _load(self) -> dict:
        if self.state_file.is_file():
            try:
                data = json.loads(self.state_file.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return data
            except (OSError, json.JSONDecodeError):
                pass
        return {"cursor": 0, "verdict_seq": 0, "updated_at": None}

    def _save(self) -> None:
        self.state_file.write_text(
            json.dumps(self._state, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    @property
    def cursor(self) -> int:
        return int(self._state.get("cursor") or 0)

    @property
    def verdict_seq(self) -> int:
        return int(self._state.get("verdict_seq") or 0)

    # --- 发送（持久化发件箱）------------------------------------------------
    def enqueue(
        self,
        *,
        event_type: str,
        content: str,
        dedup_key: str | None = None,
        origin_event_id: str | None = None,
        **kw,
    ) -> dict:
        """仅持久化进本地发件箱（不要求立刻联网）。"""
        return self.outbox.enqueue(
            event_type=event_type,
            content=content,
            source_environment=kw.pop("source_environment", self.instance_id.split("_")[-1]),
            dedup_key=dedup_key,
            origin_event_id=origin_event_id,
            **kw,
        )

    def flush(
        self,
        *,
        limit: int = 50,
        now: datetime | None = None,
        ignore_backoff: bool = False,
        report_dead_to_server: bool = False,
    ) -> dict:
        return self.outbox.flush(
            self.client,
            limit=limit,
            now=now,
            ignore_backoff=ignore_backoff,
            report_dead_to_server=report_dead_to_server,
        )

    def post(
        self,
        *,
        event_type: str,
        content: str,
        dedup_key: str | None = None,
        offline_fallback: bool = False,
        **kw,
    ) -> dict:
        """以本实例身份发送事件：先持久化进发件箱再立即冲刷。

        - 在线成功：返回服务端响应字典（兼容旧版 `post_event` 返回字段）。
        - 离线且 `offline_fallback=True`：事件安全留在发件箱，返回 `{"ok": False, "queued": True, ...}`。
        - 离线且 `offline_fallback=False`：事件仍安全留在发件箱，同时抛出原始网络/HTTP 异常。
        """
        origin_event_id = kw.pop("origin_event_id", None)
        queued = self.enqueue(
            event_type=event_type,
            content=content,
            dedup_key=dedup_key,
            origin_event_id=origin_event_id,
            **kw,
        )
        oeid = queued["origin_event_id"]

        # 若该 origin_event_id 之前已发送成功，直接返回幂等结果
        if queued["status"] == "sent":
            return {
                "ok": True,
                "event_id": queued["server_event_id"],
                "created": False,
                "cursor": queued["server_cursor"],
                "origin_node": queued["origin_node"],
                "origin_event_id": oeid,
            }

        conn = self.outbox._conn()
        try:
            row = conn.execute(
                "SELECT * FROM outbox_events WHERE seq=?", (queued["seq"],)
            ).fetchone()
            outcome, detail, exc = self.outbox._deliver_row(
                conn, self.client, row, datetime.now(timezone.utc).astimezone()
            )
        finally:
            conn.close()

        if outcome == "sent":
            return detail["response"]
        if offline_fallback:
            return {
                "ok": False,
                "queued": True,
                "status": "dead" if outcome == "dead" else "pending",
                "origin_node": queued["origin_node"],
                "origin_event_id": oeid,
                "seq": queued["seq"],
                "error": detail.get("error"),
            }
        raise exc  # type: ignore[misc]

    # --- 拉取（双端回环去重 + 客户端去重 + 游标同步）-----------------------
    def _is_seen_inbound(self, conn: sqlite3.Connection, origin_node: str, origin_event_id: str) -> bool:
        if not origin_node or not origin_event_id:
            return False
        row = conn.execute(
            "SELECT 1 FROM seen_inbound_events WHERE origin_node=? AND origin_event_id=?",
            (origin_node, origin_event_id),
        ).fetchone()
        return row is not None

    def _mark_seen_inbound(self, conn: sqlite3.Connection, ev: dict) -> None:
        onode = str(ev.get("origin_node") or ev.get("instance_id") or "").strip()
        oeid = str(ev.get("origin_event_id") or ev.get("event_id") or "").strip()
        if not onode or not oeid:
            return
        conn.execute(
            "INSERT OR IGNORE INTO seen_inbound_events "
            "(origin_node, origin_event_id, server_event_id, server_cursor, processed_at) "
            "VALUES (?,?,?,?,?)",
            (onode, oeid, ev.get("event_id"), ev.get("cursor"), _now()),
        )

    def pull(self, limit: int = 100, handler=None, exclude_self: bool = True) -> list[dict]:
        """拉取并处理新事件。

        1. 通过 `exclude_instance` 与 `exclude_origin` 在服务端过滤自身事件。
        2. 客户端二次校验 `origin_node` 与 `seen_inbound_events`（双端回环去重）。
        3. `handler(event)` 抛异常时游标不前进、不标记已读，下次原样续传。
        4. 成功后更新本地权威游标，并经 `/api/sync-cursor` 同步服务端观测游标。
        """
        resp = self.client.events(
            since=self.cursor,
            limit=limit,
            exclude_instance=self.instance_id if exclude_self else None,
            exclude_origin=self.instance_id if exclude_self else None,
        )
        raw_events = resp.get("events") or []
        if not raw_events:
            return []

        conn = self.outbox._conn()
        accepted: list[dict] = []
        try:
            for ev in raw_events:
                onode = str(ev.get("origin_node") or ev.get("instance_id") or "").strip()
                oeid = str(ev.get("origin_event_id") or ev.get("event_id") or "").strip()
                if exclude_self and (
                    onode == self.instance_id or ev.get("instance_id") == self.instance_id
                ):
                    continue
                if self._is_seen_inbound(conn, onode, oeid):
                    continue
                if handler is not None:
                    handler(ev)
                self._mark_seen_inbound(conn, ev)
                accepted.append(ev)

            highest = max(int(ev["cursor"]) for ev in raw_events)
            self.outbox._set_meta(conn, "last_pull_at", _now())
            conn.commit()
        finally:
            conn.close()

        if highest > self.cursor:
            self._state["cursor"] = highest
            self._state["updated_at"] = _now()
            self._save()

        # 经 HTTP 同步服务端游标（失败不影响本地权威游标正确性）
        try:
            self.client.set_sync_cursor(self.instance_id, self.cursor)
        except Exception:  # noqa: BLE001
            pass
        return accepted

    # --- 裁决结果反馈拉取与确认 ----------------------------------------------
    def pull_verdicts(self, *, limit: int = 100, on_verdict=None) -> list[dict]:
        """拉取本地主体对本节点事件的最新裁决，更新发件箱台账并发送 ack。"""
        resp = self.client.event_verdicts(
            origin_node=self.instance_id,
            since_seq=self.verdict_seq,
            only_unacked=True,
            limit=limit,
        )
        verdicts = resp.get("verdicts") or []
        if not verdicts:
            return []

        ack_ids: list[str] = []
        max_seq = self.verdict_seq
        for v in verdicts:
            self.outbox.apply_verdict(v)
            if on_verdict is not None:
                on_verdict(v)
            if v.get("adjudication_id"):
                ack_ids.append(str(v["adjudication_id"]))
            if v.get("seq") is not None:
                max_seq = max(max_seq, int(v["seq"]))

        if ack_ids:
            self.client.ack_verdicts(instance_id=self.instance_id, adjudication_ids=ack_ids)

        if max_seq > self.verdict_seq:
            self._state["verdict_seq"] = max_seq
            self._state["updated_at"] = _now()
            self._save()
        return verdicts

    def sync_once(self, *, handler=None, on_verdict=None, limit: int = 100) -> dict:
        """执行一轮完整双向同步：冲刷出站队列 → 拉取对端新事件 → 拉取并确认裁决反馈。"""
        flushed = self.flush(limit=limit)
        pulled = self.pull(limit=limit, handler=handler)
        verdicts = self.pull_verdicts(limit=limit, on_verdict=on_verdict)
        return {
            "flush": flushed,
            "pulled_count": len(pulled),
            "pulled": pulled,
            "verdicts_count": len(verdicts),
            "verdicts": verdicts,
            "cursor": self.cursor,
            "verdict_seq": self.verdict_seq,
        }

    def status(self) -> dict:
        st = self.outbox.stats()
        st["cursor"] = self.cursor
        st["verdict_seq"] = self.verdict_seq
        return st

    def list_dead(self, limit: int = 50) -> list[dict]:
        return self.outbox.list_dead(limit=limit)

    def recover_dead(self, origin_event_id: str | None = None, *, all_dead: bool = False) -> dict:
        return self.outbox.recover_dead(origin_event_id, all_dead=all_dead)


def _setup_stdout() -> None:
    if hasattr(sys.stdout, "buffer"):
        sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")


def main(argv=None) -> int:
    _setup_stdout()
    from core_client import CoreClient

    ap = argparse.ArgumentParser(description="共生 Phase 1 可靠事件同步工具")
    ap.add_argument("--base", default="http://127.0.0.1:8770")
    ap.add_argument("--token", default="")
    ap.add_argument("--instance", default="heci_001_muse")
    ap.add_argument("--state-dir", default=None)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status")
    sub.add_parser("flush")
    sub.add_parser("pull")
    sub.add_parser("verdicts")
    sub.add_parser("sync")
    sub.add_parser("dead-list")
    rec = sub.add_parser("dead-recover")
    rec.add_argument("--id", default=None)
    rec.add_argument("--all", action="store_true")

    args = ap.parse_args(argv)
    cli = CoreClient(args.base, args.token)
    w = SyncWorker(
        cli,
        instance_id=args.instance,
        state_dir=Path(args.state_dir) if args.state_dir else None,
    )
    if args.cmd == "status":
        out = w.status()
    elif args.cmd == "flush":
        out = w.flush(ignore_backoff=True)
    elif args.cmd == "pull":
        out = {"events": w.pull()}
    elif args.cmd == "verdicts":
        out = {"verdicts": w.pull_verdicts()}
    elif args.cmd == "sync":
        out = w.sync_once()
    elif args.cmd == "dead-list":
        out = {"dead": w.list_dead()}
    else:
        out = w.recover_dead(args.id, all_dead=args.all)
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
