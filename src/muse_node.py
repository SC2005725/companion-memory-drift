"""共生 · Phase 2 Muse 云端节点接入适配器（`heci_001_muse`）。

只依赖 Python 标准库 + `core_client.py` + `core_sync.py`，通过 Gateway（或直连 Core）
以纯出站方式接入 Companion 主体体系。

设计原则（《总体建设方案与实施计划书 V1.0》§2.1 / §3.3）：
  1. Muse 是独立 Agent 执行节点，不是第二主体，无权直接修改本地正式记忆与核心状态。
  2. 诚实保留 Muse 平台聊天记录无法通过 API 导出的限制：周同步/会话纪要一律标明
     `muse_summary` 来源，绝不伪装为原始聊天记录。
  3. 五维运行监控：不仅报进程存活，还显式汇报席位存活、定时任务、模型调用、
     事件同步与最近有效活动时间（`last_active_at`）。
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from core_client import CoreClient, CoreError, CoreTransportError
from core_sync import SyncWorker


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat()


@dataclass
class MuseHealthMonitor:
    """Muse 五维运行健康状态（不以进程存活代替运行健康）。"""

    seat_alive: bool = True
    cron_ok: bool = True
    llm_ok: bool = True
    sync_ok: bool = True
    last_active_at: str | None = None
    last_cron_at: str | None = None
    last_llm_at: str | None = None
    last_sync_at: str | None = None
    last_error: str | None = None
    details: dict = field(default_factory=dict)

    def mark_active(self, kind: str = "activity") -> None:
        now = _now_iso()
        self.last_active_at = now
        if kind == "cron":
            self.cron_ok = True
            self.last_cron_at = now
        elif kind == "llm":
            self.llm_ok = True
            self.last_llm_at = now
        elif kind == "sync":
            self.sync_ok = True
            self.last_sync_at = now

    def mark_error(self, kind: str, error: str) -> None:
        self.last_error = f"{kind}: {error}"[:300]
        if kind == "cron":
            self.cron_ok = False
        elif kind == "llm":
            self.llm_ok = False
        elif kind == "sync":
            self.sync_ok = False

    def overall_ok(self) -> bool:
        return bool(self.seat_alive and self.cron_ok and self.llm_ok and self.sync_ok)

    def to_dict(self) -> dict:
        return {
            "seat_alive": self.seat_alive,
            "cron_ok": self.cron_ok,
            "llm_ok": self.llm_ok,
            "sync_ok": self.sync_ok,
            "overall_ok": self.overall_ok(),
            "last_active_at": self.last_active_at,
            "last_cron_at": self.last_cron_at,
            "last_llm_at": self.last_llm_at,
            "last_sync_at": self.last_sync_at,
            "last_error": self.last_error,
            "details": self.details,
        }


class MuseNode:
    """Muse (`heci_001_muse`) 云端节点运行时接入封装。"""

    def __init__(
        self,
        gateway_url: str,
        token: str,
        *,
        instance_id: str = "heci_001_muse",
        state_dir: Path | str | None = None,
        capabilities: list[str] | None = None,
        client: CoreClient | None = None,
    ):
        self.instance_id = instance_id
        self.capabilities = capabilities or ["云端检索", "独立对话响应", "授权任务执行", "状态建议"]
        self.client = client or CoreClient(gateway_url, token, timeout=15.0)
        self.sync = SyncWorker(
            self.client,
            instance_id=instance_id,
            state_dir=Path(state_dir) if state_dir is not None else None,
        )
        self.health = MuseHealthMonitor()

    def register_and_heartbeat(self, *, active: bool = False) -> dict:
        """向 Gateway/Core 登记节点身份并上报五维运行健康状态。"""
        try:
            self.client.register_instance("muse", self.capabilities)
        except (CoreTransportError, OSError, CoreError):
            pass
        if active:
            self.health.mark_active("activity")
        hb = self.client.post(
            "/api/instances/heartbeat",
            {
                "instance_id": self.instance_id,
                "active": active,
                "runtime_health": self.health.to_dict(),
            },
            idempotent=True,
        )
        return hb

    def submit_experience(
        self,
        *,
        content: str,
        event_type: str = "experience",
        origin_event_id: str | None = None,
        dedup_key: str | None = None,
        task_id: str | None = None,
        provenance: str = "muse_node",
        offline_fallback: bool = True,
    ) -> dict:
        """记录 Muse 自身经历并提交事件（断线自动落入持久化发件箱，不丢事件）。"""
        self.health.mark_active("activity")
        res = self.sync.post(
            event_type=event_type,
            content=content,
            origin_event_id=origin_event_id,
            dedup_key=dedup_key,
            task_id=task_id,
            provenance=provenance,
            source_environment="muse",
            offline_fallback=offline_fallback,
        )
        if res.get("ok"):
            self.health.mark_active("sync")
        return res

    def submit_summary(
        self,
        *,
        summary_text: str,
        period_label: str,
        origin_event_id: str | None = None,
        dedup_key: str | None = None,
    ) -> dict:
        """提交周期纪要/对话摘要。

        诚实边界：Muse 平台无法 API 导出原始聊天记录，因此显式标记为
        `muse_summary`（绝不伪装成完整原始聊天记录）。
        """
        tagged = (
            f"【Muse 纪要（非原始聊天记录）｜{period_label}】\n"
            f"{summary_text.strip()}"
        )
        return self.submit_experience(
            content=tagged,
            event_type="muse_summary",
            origin_event_id=origin_event_id,
            dedup_key=dedup_key or f"muse-summary:{period_label}",
            provenance="muse_summary/not_raw_transcript",
            offline_fallback=True,
        )

    def propose_state_change(
        self,
        *,
        items: list[dict],
        note: str,
        client_request_id: str,
    ) -> dict:
        """向本地主体提交记忆/状态变更建议（仅入候选池或中继缓冲，绝不直写正式状态）。"""
        if not items:
            raise ValueError("items 不能为空")
        self.health.mark_active("activity")
        return self.client.propose_memory(
            instance_id=self.instance_id,
            items=items,
            source_environment="muse",
            note=f"[Muse 状态建议] {note}",
            client_request_id=client_request_id,
        )

    def sync_cycle(
        self,
        *,
        on_event: Callable[[dict], None] | None = None,
        on_verdict: Callable[[dict], None] | None = None,
    ) -> dict:
        """执行一轮断线恢复与双向同步：补传积压事件 → 拉取对端事件 → 拉取主体裁决。"""
        try:
            out = self.sync.sync_once(handler=on_event, on_verdict=on_verdict)
            self.health.mark_active("sync")
            if out["pulled_count"] or out["verdicts_count"] or out["flush"].get("sent"):
                self.health.mark_active("activity")
            return out
        except Exception as exc:  # noqa: BLE001
            self.health.mark_error("sync", str(exc))
            raise

    def process_authorized_tasks(
        self,
        executor: Callable[[dict], str | None],
        *,
        include_pool: bool = True,
        limit: int = 10,
    ) -> dict:
        """拉取并执行已授权的任务（支持收件箱指定单 + 公共池认领 + 断线恢复）。"""
        handled: list[dict] = []
        skipped: list[str] = []

        if include_pool:
            try:
                pool = self.client.pool_tasks(limit=limit).get("tasks") or []
                for pt in pool:
                    if (pt.get("risk") or "").lower() != "low":
                        continue
                    try:
                        self.client.claim(pt["task_id"], self.instance_id)
                    except CoreError:
                        continue
            except (CoreTransportError, OSError, CoreError):
                pass

        tasks = self.client.tasks(self.instance_id, role="inbox", limit=limit).get("tasks") or []
        for t in tasks:
            tid = t["task_id"]
            st = t.get("status")
            if st in ("COMPLETED", "REJECTED", "FAILED", "CANCELLED"):
                continue
            if st == "SENT":
                self.client.task_act(tid, instance_id=self.instance_id, action="receive")
                self.client.task_act(tid, instance_id=self.instance_id, action="accept")
            elif st == "RECEIVED":
                self.client.task_act(tid, instance_id=self.instance_id, action="accept")

            result_text = executor(t)
            if result_text is None:
                skipped.append(tid)
                continue
            self.client.task_act(
                tid,
                instance_id=self.instance_id,
                action="result",
                result=result_text,
            )
            self.health.mark_active("cron")
            handled.append({"task_id": tid, "status": "COMPLETED"})

        return {"handled": handled, "skipped": skipped}
