"""共生 · Phase 4 统一模型注册、多供应商路由、健康检查与异常熔断（§3.6）。

设计目标：
1. 统一管理本地模型（如 Ollama/vLLM OpenAI 兼容端点）与云端多供应商模型；
2. 保留既有 `src/model_router.py` 的纯函数接口（零破坏），在其上提供持久化注册表、
   用途选型、失败自动降级（fallback）、端点健康检查与连续失败熔断器；
3. 每次调用无论成功或失败都入 `model_usage_ledger`，并按 `local / cloud / muse`
   与 `exact / estimated / zero_local / unavailable` 诚实记账，绝不伪造费用。
"""
from __future__ import annotations

import json
import os
import sqlite3
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Callable

import companion_core as core
import pricing

DEFAULT_FAILURE_THRESHOLD = 3
DEFAULT_COOLDOWN_SECONDS = 60


class ModelRoutingError(RuntimeError):
    """模型选型或全链路降级均失败时抛出。"""


class BudgetBlockedError(ModelRoutingError):
    """全局预算、本地 30 元闸门或单任务熔断拦截。"""


@dataclass
class ModelSpec:
    model_id: str
    provider: str
    kind: str               # local | cloud | muse
    model_name: str
    base_url: str = ""
    api_key_env: str = ""
    tier: str = "main"      # local | cheap | main | pro | external
    purposes: list[str] = field(default_factory=lambda: ["chat"])
    fallback_models: list[str] = field(default_factory=list)
    pricing: dict = field(default_factory=dict)
    cost_source: str = "estimated"  # exact | estimated | zero_local | unavailable
    priority: int = 100
    enabled: bool = True
    metadata: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "model_id": self.model_id,
            "provider": self.provider,
            "kind": self.kind,
            "model_name": self.model_name,
            "base_url": self.base_url,
            "api_key_env": self.api_key_env,
            "tier": self.tier,
            "purposes": list(self.purposes),
            "fallback_models": list(self.fallback_models),
            "pricing": dict(self.pricing),
            "cost_source": self.cost_source,
            "priority": int(self.priority),
            "enabled": bool(self.enabled),
            "metadata": dict(self.metadata),
        }


def _now_dt() -> datetime:
    return datetime.now(timezone.utc).astimezone()


def _parse_dt(val: str | None) -> datetime | None:
    if not val:
        return None
    try:
        dt = datetime.fromisoformat(str(val))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except (TypeError, ValueError):
        return None


def _row_to_spec(row: sqlite3.Row) -> ModelSpec:
    return ModelSpec(
        model_id=str(row["model_id"]),
        provider=str(row["provider"]),
        kind=str(row["kind"]),
        model_name=str(row["model_name"]),
        base_url=str(row["base_url"] or ""),
        api_key_env=str(row["api_key_env"] or ""),
        tier=str(row["tier"] or "main"),
        purposes=list(json.loads(row["purposes"] or '["chat"]')),
        fallback_models=list(json.loads(row["fallback_models"] or "[]")),
        pricing=dict(json.loads(row["pricing_json"] or "{}")),
        cost_source=str(row["cost_source"] or "estimated"),
        priority=int(row["priority"] or 100),
        enabled=bool(row["enabled"]),
        metadata=dict(json.loads(row["metadata_json"] or "{}")),
    )


def register_model(
    conn: sqlite3.Connection,
    *,
    model_id: str,
    provider: str,
    kind: str,
    model_name: str,
    base_url: str = "",
    api_key_env: str = "",
    tier: str = "main",
    purposes: list[str] | None = None,
    fallback_models: list[str] | None = None,
    pricing_cfg: dict | None = None,
    cost_source: str | None = None,
    priority: int = 100,
    enabled: bool = True,
    metadata: dict | None = None,
) -> dict:
    """注册或更新一个模型条目（支持本地模型、云端多供应商模型、Muse 外部模型）。"""
    mid = str(model_id or "").strip()
    if not mid:
        raise ValueError("缺少 model_id")
    kind_val = str(kind or "cloud").strip()
    if kind_val not in ("local", "cloud", "muse"):
        raise ValueError(f"kind 只能是 local / cloud / muse：{kind_val}")
    cs = cost_source or ("zero_local" if kind_val == "local" else ("unavailable" if kind_val == "muse" and not pricing_cfg else "estimated"))
    if cs not in ("exact", "estimated", "zero_local", "unavailable"):
        raise ValueError(f"cost_source 非法：{cs}")
    now = _now_dt().isoformat()
    purp_list = [str(p).strip() for p in (purposes or ["chat"]) if str(p).strip()]
    fb_list = [str(f).strip() for f in (fallback_models or []) if str(f).strip() and str(f).strip() != mid]
    conn.execute(
        "INSERT INTO model_registry (model_id, provider, kind, model_name, base_url, api_key_env, "
        "tier, purposes, fallback_models, pricing_json, cost_source, priority, enabled, metadata_json, updated_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
        "ON CONFLICT(model_id) DO UPDATE SET "
        "provider=excluded.provider, kind=excluded.kind, model_name=excluded.model_name, "
        "base_url=excluded.base_url, api_key_env=excluded.api_key_env, tier=excluded.tier, "
        "purposes=excluded.purposes, fallback_models=excluded.fallback_models, "
        "pricing_json=excluded.pricing_json, cost_source=excluded.cost_source, "
        "priority=excluded.priority, enabled=excluded.enabled, metadata_json=excluded.metadata_json, "
        "updated_at=excluded.updated_at",
        (
            mid, str(provider or "custom"), kind_val, str(model_name or mid),
            str(base_url or ""), str(api_key_env or ""), str(tier or "main"),
            json.dumps(purp_list, ensure_ascii=False),
            json.dumps(fb_list, ensure_ascii=False),
            json.dumps(pricing_cfg or {}, ensure_ascii=False),
            cs, int(priority), 1 if enabled else 0,
            json.dumps(metadata or {}, ensure_ascii=False), now,
        ),
    )
    conn.execute(
        "INSERT OR IGNORE INTO model_health (model_id, status, updated_at) VALUES (?,?,?)",
        (mid, "unknown", now),
    )
    conn.commit()
    return get_model(conn, mid) or {}


def bootstrap_from_settings(conn: sqlite3.Connection, settings) -> list[str]:
    """从现有 settings.json（cost.models + model_router）非破坏式初始化默认模型表。"""
    registered: list[str] = []
    cost_models = (getattr(settings, "cost", None) or {}).get("models") or {}
    router_cfg = getattr(settings, "model_router", None) or {}
    by_purpose = router_cfg.get("by_purpose") or {}

    for m_name, pr in cost_models.items():
        if not isinstance(pr, dict) or m_name.startswith("_"):
            continue
        existing = conn.execute("SELECT 1 FROM model_registry WHERE model_id=?", (m_name,)).fetchone()
        if existing is not None:
            continue
        purps = [p for p, target in by_purpose.items() if target == m_name] or ["chat"]
        tier = "pro" if "pro" in m_name else "cheap"
        fb = ["deepseek-flash"] if m_name != "deepseek-flash" and "deepseek-flash" in cost_models else []
        register_model(
            conn,
            model_id=m_name,
            provider="deepseek",
            kind="cloud",
            model_name=m_name,
            base_url=os.environ.get("LLM_BASE_URL") or "https://api.deepseek.com",
            api_key_env="LLM_API_KEY",
            tier=tier,
            purposes=purps,
            fallback_models=fb,
            pricing_cfg=pr,
            cost_source="estimated",
            priority=10 if m_name == (router_cfg.get("default") or "deepseek-flash") else 50,
            enabled=True,
        )
        registered.append(m_name)
    return registered


def get_model(conn: sqlite3.Connection, model_id: str) -> dict | None:
    row = conn.execute("SELECT * FROM model_registry WHERE model_id=?", (model_id,)).fetchone()
    if row is None:
        return None
    spec = _row_to_spec(row).to_dict()
    h = conn.execute("SELECT * FROM model_health WHERE model_id=?", (model_id,)).fetchone()
    spec["health"] = dict(h) if h else {"model_id": model_id, "status": "unknown", "circuit_state": "closed"}
    return spec


def list_models(conn: sqlite3.Connection, *, enabled_only: bool = False) -> list[dict]:
    sql = "SELECT * FROM model_registry"
    if enabled_only:
        sql += " WHERE enabled=1"
    sql += " ORDER BY priority ASC, model_id ASC"
    out = []
    for r in conn.execute(sql).fetchall():
        spec = _row_to_spec(r).to_dict()
        h = conn.execute("SELECT * FROM model_health WHERE model_id=?", (spec["model_id"],)).fetchone()
        spec["health"] = dict(h) if h else {"model_id": spec["model_id"], "status": "unknown", "circuit_state": "closed"}
        out.append(spec)
    return out


def set_model_enabled(conn: sqlite3.Connection, model_id: str, enabled: bool, *, actor_instance: str = "admin") -> dict:
    cur = conn.execute(
        "UPDATE model_registry SET enabled=?, updated_at=? WHERE model_id=?",
        (1 if enabled else 0, _now_dt().isoformat(), model_id),
    )
    if cur.rowcount == 0:
        raise ValueError(f"模型未注册：{model_id}")
    core.append_audit_log(
        conn, action="model.toggle", outcome="allow", actor_instance=actor_instance,
        resource=model_id, detail=f"enabled={bool(enabled)}", commit=False,
    )
    conn.commit()
    return get_model(conn, model_id) or {}


def reset_circuit(conn: sqlite3.Connection, model_id: str, *, actor_instance: str = "admin") -> dict:
    now = _now_dt().isoformat()
    conn.execute(
        "INSERT INTO model_health (model_id, status, consecutive_failures, circuit_state, "
        "circuit_opened_at, cooldown_until, updated_at) VALUES (?,'unknown',0,'closed',NULL,NULL,?) "
        "ON CONFLICT(model_id) DO UPDATE SET consecutive_failures=0, circuit_state='closed', "
        "circuit_opened_at=NULL, cooldown_until=NULL, status='healthy', updated_at=excluded.updated_at",
        (model_id, now),
    )
    core.append_audit_log(
        conn, action="model.circuit_reset", outcome="allow", actor_instance=actor_instance,
        resource=model_id, detail="manual circuit reset", commit=False,
    )
    conn.commit()
    row = conn.execute("SELECT * FROM model_health WHERE model_id=?", (model_id,)).fetchone()
    return dict(row) if row else {}


def record_model_outcome(
    conn: sqlite3.Connection,
    model_id: str,
    *,
    ok: bool,
    latency_ms: int = 0,
    error: str | None = None,
    failure_threshold: int = DEFAULT_FAILURE_THRESHOLD,
    cooldown_seconds: int = DEFAULT_COOLDOWN_SECONDS,
) -> dict:
    """更新模型健康与熔断器状态（连续失败达到阈值打开熔断，成功后关闭）。"""
    now_dt = _now_dt()
    now_iso = now_dt.isoformat()
    row = conn.execute("SELECT * FROM model_health WHERE model_id=?", (model_id,)).fetchone()
    total_calls = int(row["total_calls"] if row else 0) + 1
    total_failures = int(row["total_failures"] if row else 0) + (0 if ok else 1)
    prev_consec = int(row["consecutive_failures"] if row else 0)
    prev_avg = row["avg_latency_ms"] if row else None

    if ok:
        consec = 0
        circuit = "closed"
        opened_at = None
        cooldown_until = None
        status = "healthy"
        last_err = None
        avg_lat = int((int(prev_avg) * 0.7 + int(latency_ms) * 0.3) if prev_avg is not None else int(latency_ms))
    else:
        consec = prev_consec + 1
        avg_lat = prev_avg
        last_err = (str(error)[:400] if error else "call_failed")
        if consec >= max(1, int(failure_threshold)):
            circuit = "open"
            opened_at = now_iso
            cooldown_until = (now_dt + timedelta(seconds=max(1, int(cooldown_seconds)))).isoformat()
            status = "unhealthy"
        else:
            circuit = "closed"
            opened_at = None
            cooldown_until = None
            status = "degraded"

    conn.execute(
        "INSERT INTO model_health (model_id, status, consecutive_failures, circuit_state, "
        "circuit_opened_at, cooldown_until, total_calls, total_failures, avg_latency_ms, "
        "last_latency_ms, last_error, last_checked_at, updated_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?) "
        "ON CONFLICT(model_id) DO UPDATE SET status=excluded.status, "
        "consecutive_failures=excluded.consecutive_failures, circuit_state=excluded.circuit_state, "
        "circuit_opened_at=excluded.circuit_opened_at, cooldown_until=excluded.cooldown_until, "
        "total_calls=excluded.total_calls, total_failures=excluded.total_failures, "
        "avg_latency_ms=excluded.avg_latency_ms, last_latency_ms=excluded.last_latency_ms, "
        "last_error=excluded.last_error, last_checked_at=excluded.last_checked_at, "
        "updated_at=excluded.updated_at",
        (
            model_id, status, consec, circuit, opened_at, cooldown_until,
            total_calls, total_failures, avg_lat, int(latency_ms or 0),
            last_err, now_iso, now_iso,
        ),
    )
    if not ok and circuit == "open":
        core.append_audit_log(
            conn, action="model.circuit_open", outcome="error", actor_instance="system",
            resource=model_id, detail=f"consec_failures={consec}, cooldown={cooldown_seconds}s, err={last_err}",
            commit=False,
        )
    conn.commit()
    return dict(conn.execute("SELECT * FROM model_health WHERE model_id=?", (model_id,)).fetchone())


def is_model_available(conn: sqlite3.Connection, model_id: str) -> tuple[bool, str]:
    row = conn.execute("SELECT enabled FROM model_registry WHERE model_id=?", (model_id,)).fetchone()
    if row is None:
        return False, "not_registered"
    if not row["enabled"]:
        return False, "disabled"
    h = conn.execute("SELECT * FROM model_health WHERE model_id=?", (model_id,)).fetchone()
    if h is None:
        return True, "ok"
    if h["circuit_state"] == "open":
        cd = _parse_dt(h["cooldown_until"])
        if cd is not None and _now_dt() >= cd:
            conn.execute(
                "UPDATE model_health SET circuit_state='half_open', updated_at=? WHERE model_id=?",
                (_now_dt().isoformat(), model_id),
            )
            conn.commit()
            return True, "half_open"
        return False, "circuit_open"
    return True, "ok"


def check_model_health(
    conn: sqlite3.Connection,
    model_id: str,
    *,
    probe_fn: Callable[[ModelSpec], tuple[bool, str]] | None = None,
    timeout: float = 3.0,
) -> dict:
    """对模型端点做零费用/轻量探活，更新 model_health 并返回状态。"""
    row = conn.execute("SELECT * FROM model_registry WHERE model_id=?", (model_id,)).fetchone()
    if row is None:
        raise ValueError(f"模型未注册：{model_id}")
    spec = _row_to_spec(row)
    t0 = time.monotonic()
    ok = False
    detail = ""
    try:
        if probe_fn is not None:
            ok, detail = probe_fn(spec)
        elif spec.kind == "muse":
            ok, detail = True, "muse_external_managed"
        else:
            if not spec.base_url:
                raise RuntimeError("missing_base_url")
            if spec.kind == "cloud" and spec.api_key_env and not os.environ.get(spec.api_key_env):
                raise RuntimeError(f"missing_api_key_env:{spec.api_key_env}")
            probe_url = spec.base_url.rstrip("/") + "/models"
            req = urllib.request.Request(probe_url, method="GET")
            if spec.api_key_env and os.environ.get(spec.api_key_env):
                req.add_header("Authorization", f"Bearer {os.environ[spec.api_key_env]}")
            try:
                with urllib.request.urlopen(req, timeout=float(timeout)) as resp:
                    ok = (200 <= resp.status < 500)
                    detail = f"http_{resp.status}"
            except urllib.error.HTTPError as he:
                # 401/403/404/405 仍证明网络与端点可达（仅缺路径/凭据）
                ok = he.code in (401, 403, 404, 405)
                detail = f"http_{he.code}"
    except Exception as exc:  # noqa: BLE001
        ok = False
        detail = f"{type(exc).__name__}: {exc}"
    lat_ms = int((time.monotonic() - t0) * 1000)
    h = record_model_outcome(conn, model_id, ok=bool(ok), latency_ms=lat_ms,
                             error=(None if ok else detail))
    return {"model_id": model_id, "ok": bool(ok), "detail": detail, "health": h}


def select_model(
    conn: sqlite3.Connection,
    *,
    purpose: str = "chat",
    explicit: str | None = None,
    prefer_kind: str | None = None,
    exclude: set[str] | None = None,
) -> dict:
    """按用途、节点偏好、优先级与健康/熔断状态选出首选模型及有序降级候选链。"""
    excluded = set(exclude or ())
    specs_by_id: dict[str, ModelSpec] = {}
    for r in conn.execute("SELECT * FROM model_registry ORDER BY priority ASC, model_id ASC").fetchall():
        sp = _row_to_spec(r)
        specs_by_id[sp.model_id] = sp

    ordered_ids: list[str] = []
    reason = ""
    if explicit and explicit in specs_by_id:
        ordered_ids.append(explicit)
        ordered_ids.extend(specs_by_id[explicit].fallback_models)
        reason = f"显式指定 {explicit}"
    else:
        purpose_key = (purpose or "chat").strip() or "chat"
        matching = [sp for sp in specs_by_id.values() if purpose_key in sp.purposes]
        others = [sp for sp in specs_by_id.values() if purpose_key not in sp.purposes]

        def sort_key(sp: ModelSpec):
            kind_rank = 0 if (prefer_kind and sp.kind == prefer_kind) else 1
            return (kind_rank, sp.priority, sp.model_id)

        matching.sort(key=sort_key)
        others.sort(key=sort_key)
        for sp in matching + others:
            if sp.model_id not in ordered_ids:
                ordered_ids.append(sp.model_id)
            for fb in sp.fallback_models:
                if fb in specs_by_id and fb not in ordered_ids:
                    ordered_ids.append(fb)
        reason = f"按用途「{purpose_key}」排序（prefer_kind={prefer_kind or 'any'}）"

    candidates: list[ModelSpec] = []
    skipped: list[dict] = []
    for mid in ordered_ids:
        if mid in excluded or mid not in specs_by_id:
            continue
        ok, why = is_model_available(conn, mid)
        if ok:
            candidates.append(specs_by_id[mid])
        else:
            skipped.append({"model_id": mid, "reason": why})

    selected = candidates[0].to_dict() if candidates else None
    return {
        "purpose": purpose,
        "selected": selected,
        "candidates": [c.to_dict() for c in candidates],
        "skipped": skipped,
        "reason": reason,
    }


def _compute_cost_for_spec(
    spec: ModelSpec,
    *,
    prompt_tokens: int,
    completion_tokens: int,
    cache_hit_tokens: int,
    reported_cost_micro: int | None = None,
    peak: bool = False,
) -> tuple[int | None, str]:
    if spec.kind == "local":
        return 0, "zero_local"
    if reported_cost_micro is not None:
        return int(reported_cost_micro), "exact"
    if spec.pricing:
        cost = pricing.estimate_micro_yuan(
            cost_cfg={"models": {spec.model_name: spec.pricing, spec.model_id: spec.pricing}},
            model=spec.model_id,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            cache_hit_tokens=cache_hit_tokens,
            peak=peak,
        )
        if cost is not None:
            return int(cost), "estimated"
    if spec.kind == "muse" or spec.cost_source == "unavailable":
        return None, "unavailable"
    return None, "unavailable"


def execute_with_fallback(
    conn: sqlite3.Connection,
    *,
    purpose: str = "chat",
    call_fn: Callable[[ModelSpec], dict],
    node_id: str = "heci_001_dsh",
    task_id: str | None = None,
    explicit: str | None = None,
    prefer_kind: str | None = None,
    local_chat_micro_yuan: int = 0,
    local_monthly_limit_yuan: float = 30.0,
    global_monthly_limit_yuan: float = 100.0,
    failure_threshold: int = DEFAULT_FAILURE_THRESHOLD,
    cooldown_seconds: int = DEFAULT_COOLDOWN_SECONDS,
    peak: bool = False,
) -> dict:
    """统一执行入口：前置预算与任务熔断校验 → 选模型 → 失败自动降级 → 健康更新与诚实记账。"""
    verdict, b_info = core.global_budget_verdict(
        conn,
        purpose=purpose,
        task_id=task_id,
        local_chat_micro_yuan=local_chat_micro_yuan,
        local_monthly_limit_yuan=local_monthly_limit_yuan,
        global_monthly_limit_yuan=global_monthly_limit_yuan,
    )
    if verdict in ("task_block", "local_block", "global_block"):
        raise BudgetBlockedError(f"预算/熔断拦截 ({verdict}): {b_info.get('reason')}")

    sel = select_model(conn, purpose=purpose, explicit=explicit, prefer_kind=prefer_kind)
    candidates = [ModelSpec(
        model_id=c["model_id"], provider=c["provider"], kind=c["kind"],
        model_name=c["model_name"], base_url=c["base_url"], api_key_env=c["api_key_env"],
        tier=c["tier"], purposes=c["purposes"], fallback_models=c["fallback_models"],
        pricing=c["pricing"], cost_source=c["cost_source"], priority=c["priority"],
        enabled=c["enabled"], metadata=c["metadata"],
    ) for c in sel["candidates"]]
    if not candidates:
        raise ModelRoutingError(f"没有可用模型（purpose={purpose}, skipped={sel['skipped']}）")

    errors: list[dict] = []
    for idx, spec in enumerate(candidates):
        t0 = time.monotonic()
        try:
            res = call_fn(spec) or {}
            lat_ms = int(res.get("latency_ms") or ((time.monotonic() - t0) * 1000))
            p_tok = int(res.get("prompt_tokens") or 0)
            c_tok = int(res.get("completion_tokens") or 0)
            h_tok = int(res.get("cache_hit_tokens") or 0)
            cost_micro, cost_status = _compute_cost_for_spec(
                spec,
                prompt_tokens=p_tok,
                completion_tokens=c_tok,
                cache_hit_tokens=h_tok,
                reported_cost_micro=res.get("cost_micro_yuan"),
                peak=peak,
            )
            record_model_outcome(conn, spec.model_id, ok=True, latency_ms=lat_ms,
                                 failure_threshold=failure_threshold, cooldown_seconds=cooldown_seconds)
            usage_rec = core.record_model_usage(
                conn,
                node_id=node_id,
                model_id=spec.model_id,
                provider=spec.provider,
                model_kind=spec.kind,
                purpose=purpose,
                task_id=task_id,
                prompt_tokens=p_tok,
                completion_tokens=c_tok,
                cache_hit_tokens=h_tok,
                cost_micro_yuan=cost_micro,
                cost_status=cost_status,
                source="router",
                latency_ms=lat_ms,
                success=True,
            )
            return {
                "ok": True,
                "model_id": spec.model_id,
                "provider": spec.provider,
                "kind": spec.kind,
                "fallback_used": idx > 0,
                "attempts": idx + 1,
                "errors": errors,
                "reply": res,
                "usage": usage_rec,
            }
        except Exception as exc:  # noqa: BLE001
            lat_ms = int((time.monotonic() - t0) * 1000)
            err_msg = f"{type(exc).__name__}: {exc}"
            errors.append({"model_id": spec.model_id, "error": err_msg})
            record_model_outcome(conn, spec.model_id, ok=False, latency_ms=lat_ms,
                                 error=err_msg, failure_threshold=failure_threshold,
                                 cooldown_seconds=cooldown_seconds)
            core.record_model_usage(
                conn,
                node_id=node_id,
                model_id=spec.model_id,
                provider=spec.provider,
                model_kind=spec.kind,
                purpose=purpose,
                task_id=task_id,
                cost_micro_yuan=(0 if spec.kind == "local" else None),
                cost_status=("zero_local" if spec.kind == "local" else "unavailable"),
                source="router_error",
                latency_ms=lat_ms,
                success=False,
                error=err_msg,
            )
            continue
    raise ModelRoutingError(f"所有候选模型均失败：{errors}")
