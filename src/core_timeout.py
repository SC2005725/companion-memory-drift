"""Phase 4 统一任务超时扫描、失败恢复、日志与总览子模块（从 companion_core 拆出）。"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone

from core_auth import (
    _parse_iso_dt,
    append_audit_log,
    list_audit_logs,
    list_task_permissions,
)

DEFAULT_SUBJECT_ID = "heci_001"
POOL_TO = "pool"


def _now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat()


def _deadline_from(now_iso: str, seconds: int) -> str:
    dt = datetime.fromisoformat(now_iso)
    return (dt + timedelta(seconds=int(seconds))).isoformat()


# ---------------------------------------------------------------------------
# Phase 4（§3.7）：统一任务超时/失败恢复、日志与成本汇总
# ---------------------------------------------------------------------------

def sweep_task_timeouts(conn: sqlite3.Connection) -> dict:
    """扫描已过期但未终结的统一任务，执行超时失败或自动回池恢复。"""
    now_dt = datetime.now(timezone.utc).astimezone()
    now_iso = now_dt.isoformat()
    rows = conn.execute(
        "SELECT * FROM tasks WHERE deadline_at IS NOT NULL "
        "AND status NOT IN ('COMPLETED','REJECTED','FAILED','CANCELLED')"
    ).fetchall()
    timed_out: list[str] = []
    requeued: list[str] = []
    for r in rows:
        dl = _parse_iso_dt(r["deadline_at"])
        if dl is None or now_dt < dl:
            continue
        if int(r["fallback_to_pool"] or 0) == 1 and r["to_instance"] != POOL_TO:
            cur = conn.execute(
                "UPDATE tasks SET to_instance='pool', status='SENT', claimed_by=NULL, "
                "recovery_status='timed_out_requeued', last_error='execution_timeout', "
                "deadline_at=NULL, updated_at=? WHERE task_id=? AND status NOT IN ('COMPLETED','REJECTED','FAILED','CANCELLED')",
                (now_iso, r["task_id"]),
            )
            if cur.rowcount == 1:
                conn.execute(
                    "INSERT INTO task_events (task_id, at, actor_instance, action, note, status_after) "
                    "VALUES (?,?,?,?,?,'SENT')",
                    (r["task_id"], now_iso, "system", "timeout_requeue",
                     f"执行超时（deadline={r['deadline_at']}），自动回池待认领"),
                )
                requeued.append(r["task_id"])
        else:
            cur = conn.execute(
                "UPDATE tasks SET status='FAILED', recovery_status='timed_out', "
                "last_error='task_timeout', result=?, updated_at=? "
                "WHERE task_id=? AND status NOT IN ('COMPLETED','REJECTED','FAILED','CANCELLED')",
                (f"任务执行超时（deadline={r['deadline_at']}）", now_iso, r["task_id"]),
            )
            if cur.rowcount == 1:
                conn.execute(
                    "INSERT INTO task_events (task_id, at, actor_instance, action, note, status_after) "
                    "VALUES (?,?,?,?,?,'FAILED')",
                    (r["task_id"], now_iso, "system", "timeout_fail",
                     f"任务执行超时（deadline={r['deadline_at']}）"),
                )
                timed_out.append(r["task_id"])
        append_audit_log(
            conn, action="task.timeout", outcome="error", actor_instance="system",
            task_id=r["task_id"], detail=f"deadline={r['deadline_at']}", commit=False,
        )
    if timed_out or requeued:
        conn.commit()
    return {"timed_out": timed_out, "requeued": requeued}


def recover_task(
    conn: sqlite3.Connection,
    task_id: str,
    *,
    actor_instance: str,
    strategy: str = "retry",
    to_instance: str | None = None,
    timeout_seconds: int | None = None,
    reset_circuit: bool = True,
    note: str | None = None,
) -> dict:
    """失败或超时任务恢复：retry（原节点重试）/ reassign（改派新节点）/ reopen_pool（重回任务池）。"""
    t = conn.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
    if t is None:
        raise ValueError(f"任务不存在：{task_id}")
    if t["status"] in ("COMPLETED", "CANCELLED"):
        raise ValueError(f"任务已处于终态 {t['status']}，不可恢复")
    strat = str(strategy or "retry").strip()
    if strat not in ("retry", "reassign", "reopen_pool"):
        raise ValueError(f"未知恢复策略：{strat}")

    now = _now()
    new_to = t["to_instance"]
    new_status = "SENT"
    claimed_by = t["claimed_by"]
    if strat == "reassign":
        if not to_instance:
            raise ValueError("reassign 必须提供 to_instance")
        if conn.execute("SELECT 1 FROM instances WHERE instance_id=?", (to_instance,)).fetchone() is None:
            raise ValueError(f"目标实例不存在：{to_instance}")
        new_to = to_instance
        claimed_by = None
    elif strat == "reopen_pool":
        new_to = POOL_TO
        claimed_by = None
    elif t["to_instance"] == POOL_TO:
        new_to = POOL_TO

    tmo = int(timeout_seconds) if timeout_seconds is not None and int(timeout_seconds) > 0 else t["timeout_seconds"]
    new_deadline = _deadline_from(now, int(tmo)) if tmo else None
    new_rec = "recovered" if reset_circuit else t["recovery_status"]
    conn.execute(
        "UPDATE tasks SET status=?, to_instance=?, claimed_by=?, rounds=0, "
        "timeout_seconds=?, deadline_at=?, recovery_status=?, retry_count=retry_count+1, "
        "result=NULL, updated_at=? WHERE task_id=?",
        (new_status, new_to, claimed_by, tmo, new_deadline, new_rec, now, task_id),
    )
    conn.execute(
        "INSERT INTO task_events (task_id, at, actor_instance, action, note, status_after) "
        "VALUES (?,?,?,?,?,?)",
        (task_id, now, actor_instance, f"recover_{strat}",
         note or f"通过 {strat} 恢复任务", new_status),
    )
    append_audit_log(
        conn, action=f"task.recover.{strat}", outcome="allow",
        actor_instance=actor_instance, resource=new_to, task_id=task_id,
        detail=note or f"retry_count={int(t['retry_count'] or 0) + 1}", commit=False,
    )
    conn.commit()
    return {
        "task_id": task_id,
        "status": new_status,
        "to_instance": new_to,
        "retry_count": int(t["retry_count"] or 0) + 1,
        "deadline_at": new_deadline,
        "recovery_status": new_rec,
    }


def task_logs_and_costs(conn: sqlite3.Connection, task_id: str) -> dict:
    """统一任务详情视图：任务本体 + 状态流转日志 + 权限授权 + 模型花费明细 + 审计日志。"""
    from companion_core import get_task
    base = get_task(conn, task_id)
    perms = list_task_permissions(conn, task_id)
    usage = [dict(r) for r in conn.execute(
        "SELECT * FROM model_usage_ledger WHERE task_id=? ORDER BY seq", (task_id,)
    ).fetchall()]
    audits = list_audit_logs(conn, task_id=task_id, limit=50)
    return {
        **base,
        "permissions": perms,
        "model_usage": usage,
        "audit_logs": audits,
    }


def tasks_overview(conn: sqlite3.Connection, *, subject_id: str = DEFAULT_SUBJECT_ID) -> dict:
    rows = conn.execute(
        "SELECT status, from_instance, to_instance, cost_micro_yuan, model_call_count, recovery_status "
        "FROM tasks WHERE subject_id=?", (subject_id,)
    ).fetchall()
    by_status: dict[str, int] = {}
    by_origin: dict[str, int] = {}
    by_executor: dict[str, int] = {}
    total_cost = 0
    total_calls = 0
    circuit_open_count = 0
    for r in rows:
        st = str(r["status"])
        by_status[st] = by_status.get(st, 0) + 1
        fr = str(r["from_instance"])
        by_origin[fr] = by_origin.get(fr, 0) + 1
        to = str(r["to_instance"])
        by_executor[to] = by_executor.get(to, 0) + 1
        total_cost += int(r["cost_micro_yuan"] or 0)
        total_calls += int(r["model_call_count"] or 0)
        if r["recovery_status"] == "circuit_open":
            circuit_open_count += 1
    return {
        "subject_id": subject_id,
        "total_tasks": len(rows),
        "by_status": by_status,
        "by_origin": by_origin,
        "by_executor": by_executor,
        "total_cost_micro_yuan": total_cost,
        "total_model_calls": total_calls,
        "circuit_open_tasks": circuit_open_count,
    }