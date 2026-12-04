"""Phase 4 跨节点统一费用账本与单任务/全局预算闸门子模块（从 companion_core 拆出）。"""
from __future__ import annotations

import sqlite3
import uuid
from datetime import datetime, timezone

from core_auth import append_audit_log

DEFAULT_SUBJECT_ID = "heci_001"


def _now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat()


# ---------------------------------------------------------------------------
# Phase 4（§3.6）：跨节点统一费用账本与单任务/全局预算闸门
# ---------------------------------------------------------------------------

def record_model_usage(
    conn: sqlite3.Connection,
    *,
    node_id: str,
    model_id: str,
    provider: str,
    model_kind: str,
    purpose: str = "chat",
    task_id: str | None = None,
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
    cache_hit_tokens: int = 0,
    cost_micro_yuan: int | None = None,
    cost_status: str = "estimated",
    source: str = "reported",
    latency_ms: int = 0,
    success: bool = True,
    error: str | None = None,
    subject_id: str = DEFAULT_SUBJECT_ID,
) -> dict:
    """记录跨节点模型调用与费用。严格区分 local/cloud/muse 与 unavailable（不伪造 0 为精确花费）。"""
    kind_val = str(model_kind or "cloud").strip()
    if kind_val not in ("local", "cloud", "muse"):
        raise ValueError(f"model_kind 只能是 local/cloud/muse：{kind_val}")
    c_status = str(cost_status or "estimated").strip()
    if c_status not in ("exact", "estimated", "zero_local", "unavailable"):
        raise ValueError(f"cost_status 非法：{c_status}")
    if kind_val == "local":
        c_status = "zero_local"
        cost_val: int | None = 0
    elif c_status == "unavailable":
        # §3.6 硬纪律：Muse 等外部节点拿不到真实价格或用量时，存 NULL，严禁编造为 0 元精确费用
        cost_val = None
    else:
        cost_val = int(cost_micro_yuan) if cost_micro_yuan is not None else 0

    entry_id = f"mus_{uuid.uuid4().hex[:12]}"
    now_dt = datetime.now(timezone.utc)
    now_iso = now_dt.astimezone().isoformat()
    month_key = now_dt.strftime("%Y-%m")
    conn.execute(
        "INSERT INTO model_usage_ledger (entry_id, created_at, month_key, subject_id, node_id, "
        "model_id, provider, model_kind, purpose, task_id, prompt_tokens, completion_tokens, "
        "cache_hit_tokens, cost_micro_yuan, cost_status, source, latency_ms, success, error) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            entry_id, now_iso, month_key, str(subject_id or DEFAULT_SUBJECT_ID),
            str(node_id), str(model_id), str(provider), kind_val, str(purpose or "chat"),
            task_id, int(prompt_tokens or 0), int(completion_tokens or 0),
            int(cache_hit_tokens or 0), cost_val, c_status, str(source or "reported"),
            int(latency_ms or 0), 1 if success else 0,
            (str(error)[:500] if error else None),
        ),
    )
    if task_id:
        t = conn.execute("SELECT cost_status FROM tasks WHERE task_id=?", (task_id,)).fetchone()
        if t is not None:
            new_task_cs = c_status if (t["cost_status"] in ("none", c_status)) else "mixed"
            if c_status == "unavailable" and t["cost_status"] != "none":
                new_task_cs = "partial_unavailable"
            conn.execute(
                "UPDATE tasks SET model_call_count=model_call_count+1, "
                "cost_micro_yuan=cost_micro_yuan+?, cost_status=?, updated_at=? WHERE task_id=?",
                (int(cost_val or 0), new_task_cs, now_iso, task_id),
            )
    conn.commit()
    return {
        "entry_id": entry_id,
        "month_key": month_key,
        "node_id": node_id,
        "model_id": model_id,
        "model_kind": kind_val,
        "cost_micro_yuan": cost_val,
        "cost_status": c_status,
        "task_id": task_id,
    }


def check_task_call_quota(
    conn: sqlite3.Connection,
    task_id: str,
    *,
    next_estimated_micro: int = 0,
    default_max_calls: int = 20,
    default_max_cost_micro: int | None = None,
) -> tuple[bool, str, dict]:
    """检查单任务调用次数与单任务费用上限（用于 §3.6 异常调用熔断与单任务限制）。"""
    t = conn.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
    if t is None:
        return False, f"任务不存在：{task_id}", {}
    if t["recovery_status"] == "circuit_open":
        return False, f"任务 {task_id} 已触发异常调用熔断（circuit_open）", dict(t)
    calls = int(t["model_call_count"] or 0)
    max_calls = int(t["max_model_calls"]) if t["max_model_calls"] is not None else int(default_max_calls)
    spent = int(t["cost_micro_yuan"] or 0)
    max_cost = int(t["max_cost_micro_yuan"]) if t["max_cost_micro_yuan"] is not None else default_max_cost_micro
    info = {
        "task_id": task_id,
        "model_call_count": calls,
        "max_model_calls": max_calls,
        "cost_micro_yuan": spent,
        "max_cost_micro_yuan": max_cost,
    }
    if max_calls > 0 and calls >= max_calls:
        now = _now()
        conn.execute(
            "UPDATE tasks SET recovery_status='circuit_open', last_error=?, updated_at=? WHERE task_id=?",
            (f"超出单任务调用上限 ({calls}/{max_calls})", now, task_id),
        )
        append_audit_log(
            conn, action="task.circuit_open", outcome="deny",
            actor_instance=t["to_instance"], task_id=task_id,
            detail=f"model_call_count={calls} >= max_model_calls={max_calls}", commit=False,
        )
        conn.commit()
        return False, f"任务 {task_id} 超出单任务调用上限（{calls}/{max_calls}），已熔断", info
    if max_cost is not None and (spent + int(next_estimated_micro or 0)) > max_cost:
        now = _now()
        conn.execute(
            "UPDATE tasks SET recovery_status='circuit_open', last_error=?, updated_at=? WHERE task_id=?",
            (f"超出单任务费用上限 ({spent}+{next_estimated_micro} > {max_cost})", now, task_id),
        )
        append_audit_log(
            conn, action="task.budget_circuit_open", outcome="deny",
            actor_instance=t["to_instance"], task_id=task_id,
            detail=f"spent={spent} next={next_estimated_micro} limit={max_cost}", commit=False,
        )
        conn.commit()
        return False, f"任务 {task_id} 超出单任务费用上限，已熔断", info
    return True, "ok", info


def summarize_unified_costs(
    conn: sqlite3.Connection,
    *,
    month_key: str | None = None,
    local_chat_micro_yuan: int | None = None,
    local_monthly_limit_yuan: float = 30.0,
    global_monthly_limit_yuan: float = 100.0,
) -> dict:
    """统一费用视图（§3.6）：明确区分本地模型/云端模型/Muse/估算费用/无法统计费用。"""
    mk = month_key or datetime.now(timezone.utc).strftime("%Y-%m")
    rows = conn.execute(
        "SELECT * FROM model_usage_ledger WHERE month_key=? ORDER BY seq", (mk,)
    ).fetchall()

    by_kind = {
        "local": {"calls": 0, "tokens": 0, "cost_micro_yuan": 0, "unavailable_calls": 0},
        "cloud": {"calls": 0, "tokens": 0, "exact_micro_yuan": 0, "estimated_micro_yuan": 0, "unavailable_calls": 0},
        "muse": {"calls": 0, "tokens": 0, "exact_micro_yuan": 0, "estimated_micro_yuan": 0, "unavailable_calls": 0},
    }
    by_status = {"exact": 0, "estimated": 0, "zero_local": 0, "unavailable": 0}
    by_node: dict[str, dict] = {}
    by_model: dict[str, dict] = {}

    exact_micro = 0
    estimated_micro = 0
    unavailable_calls = 0

    for r in rows:
        kind = str(r["model_kind"])
        cs = str(r["cost_status"])
        toks = int(r["prompt_tokens"] or 0) + int(r["completion_tokens"] or 0)
        cost = r["cost_micro_yuan"]
        by_status[cs] = by_status.get(cs, 0) + 1
        k_bucket = by_kind.setdefault(kind, {"calls": 0, "tokens": 0, "unavailable_calls": 0})
        k_bucket["calls"] += 1
        k_bucket["tokens"] += toks
        if cs == "unavailable" or cost is None:
            k_bucket["unavailable_calls"] += 1
            unavailable_calls += 1
        elif cs == "exact":
            exact_micro += int(cost)
            if "exact_micro_yuan" in k_bucket:
                k_bucket["exact_micro_yuan"] += int(cost)
        elif cs == "estimated":
            estimated_micro += int(cost)
            if "estimated_micro_yuan" in k_bucket:
                k_bucket["estimated_micro_yuan"] += int(cost)
        elif cs == "zero_local" and "cost_micro_yuan" in k_bucket:
            k_bucket["cost_micro_yuan"] += int(cost or 0)

        nid = str(r["node_id"])
        nb = by_node.setdefault(nid, {"calls": 0, "known_micro_yuan": 0, "unavailable_calls": 0})
        nb["calls"] += 1
        if cs == "unavailable" or cost is None:
            nb["unavailable_calls"] += 1
        else:
            nb["known_micro_yuan"] += int(cost)

        mid = str(r["model_id"])
        mb = by_model.setdefault(mid, {"calls": 0, "provider": r["provider"], "kind": kind,
                                      "known_micro_yuan": 0, "unavailable_calls": 0})
        mb["calls"] += 1
        if cs == "unavailable" or cost is None:
            mb["unavailable_calls"] += 1
        else:
            mb["known_micro_yuan"] += int(cost)

    local_chat_micro = int(local_chat_micro_yuan or 0)
    known_ledger_micro = exact_micro + estimated_micro
    global_known_micro = known_ledger_micro + local_chat_micro
    return {
        "month_key": mk,
        "local_chat": {
            "spent_micro_yuan": local_chat_micro,
            "spent_yuan": round(local_chat_micro / 1_000_000, 6),
            "monthly_limit_yuan": float(local_monthly_limit_yuan),
            "cost_status": "estimated",
        },
        "global": {
            "known_micro_yuan": global_known_micro,
            "known_yuan": round(global_known_micro / 1_000_000, 6),
            "exact_micro_yuan": exact_micro,
            "estimated_micro_yuan": estimated_micro + local_chat_micro,
            "unavailable_calls": unavailable_calls,
            "monthly_limit_yuan": float(global_monthly_limit_yuan),
            "note": (f"另有 {unavailable_calls} 次外部/Muse调用无法获取准确费用（未按0元计入精确支出）"
                     if unavailable_calls else "全部可计费调用均有精确或估算口径"),
        },
        "by_kind": by_kind,
        "by_cost_status": by_status,
        "by_node": by_node,
        "by_model": by_model,
    }


def global_budget_verdict(
    conn: sqlite3.Connection,
    *,
    purpose: str = "chat",
    task_id: str | None = None,
    local_chat_micro_yuan: int = 0,
    local_monthly_limit_yuan: float = 30.0,
    global_monthly_limit_yuan: float = 100.0,
    soft_ratio: float = 0.8,
    exempt_purposes: tuple[str, ...] = ("chat",),
) -> tuple[str, dict]:
    """保留本地 30 元/月硬闸门，同时叠加全局月预算与单任务限额判断。"""
    summary = summarize_unified_costs(
        conn,
        local_chat_micro_yuan=local_chat_micro_yuan,
        local_monthly_limit_yuan=local_monthly_limit_yuan,
        global_monthly_limit_yuan=global_monthly_limit_yuan,
    )
    if task_id:
        ok, reason, t_info = check_task_call_quota(conn, task_id)
        if not ok:
            return "task_block", {"reason": reason, "task": t_info, "summary": summary}

    # ① 本地 30 元/月硬闸（与 chat.budget_verdict 完全同口径）
    if local_monthly_limit_yuan > 0:
        l_hard = int(local_monthly_limit_yuan * 1_000_000)
        if local_chat_micro_yuan >= l_hard and purpose not in set(exempt_purposes):
            return "local_block", {"reason": "本地对话/附属调用超过月度 30 元硬限", "summary": summary}

    # ② 全局月预算闸门
    if global_monthly_limit_yuan > 0:
        g_spent = summary["global"]["known_micro_yuan"]
        g_hard = int(global_monthly_limit_yuan * 1_000_000)
        g_soft = int(global_monthly_limit_yuan * min(max(float(soft_ratio), 0.0), 1.0) * 1_000_000)
        if g_spent >= g_hard:
            return ("hard_exempt" if purpose in set(exempt_purposes) else "global_block"), {
                "reason": "全局月预算已达硬线", "summary": summary
            }
        if g_spent >= g_soft:
            return "soft", {"reason": "全局月预算达到软线提醒", "summary": summary}
    return "ok", {"reason": "在预算范围内", "summary": summary}


