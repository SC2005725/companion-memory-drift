"""Muse 云端轻量心跳与微信直发通道（纯标准库，0 额外 LLM 费用）。

解决痛点：
  - 以前心跳只在本机运行且依赖 ntfy.sh，电脑关机或手机没梯子就收不到主动消息。
  - 本模块设计为直接跟随 `deploy/muse/muse_runner.py` 在云端运行：
      1) 先用确定性规则门控（免打扰时段 / 冷却时间 / 距上次聊天空闲时长 / 待办提醒）；
      2) 没命中直接返回 no_action（0 token、0 费用）；
      3) 命中后把主动消息写入云端微信桥出站目录 `weixin-outbox/*.json`（格式与
         `tools/weixin-relay` / `src/dispatcher.py` 完全一致），不经 ntfy、不依赖本机开机；
      4) 若提供了 `MuseNode`，可顺带上报一条 `proactive_weixin` 事件（本机上线后同步归档）。
"""
from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from pathlib import Path


def _now_dt() -> datetime:
    return datetime.now(timezone.utc).astimezone()


def _parse_hhmm(hhmm: str) -> tuple[int, int]:
    parts = str(hhmm).strip().split(":")
    h = max(0, min(23, int(parts[0])))
    m = max(0, min(59, int(parts[1]) if len(parts) > 1 else 0))
    return h, m


def in_quiet_hours(now_dt: datetime, quiet_hours: list[tuple[str, str]] | list[list[str]] | None) -> bool:
    """判断当前本地分钟是否落在免打扰时段（支持跨午夜，如 23:00-07:00）。"""
    if not quiet_hours:
        return False
    cur_min = now_dt.hour * 60 + now_dt.minute
    for window in quiet_hours:
        if not window or len(window) < 2:
            continue
        sh, sm = _parse_hhmm(window[0])
        eh, em = _parse_hhmm(window[1])
        start_m = sh * 60 + sm
        end_m = eh * 60 + em
        if start_m <= end_m:
            if start_m <= cur_min < end_m:
                return True
        else:
            if cur_min >= start_m or cur_min < end_m:
                return True
    return False


def _parse_iso(val: str | None) -> datetime | None:
    if not val:
        return None
    try:
        dt = datetime.fromisoformat(str(val).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except (TypeError, ValueError):
        return None


def eval_cloud_proactive(
    state: dict,
    *,
    now: datetime | None = None,
    quiet_hours: list[list[str]] | None = None,
    idle_hours: float = 6.0,
    cooldown_hours: float = 6.0,
    delivery_mode: str = "wechat_only",
) -> dict:
    """云端确定性心跳规则引擎（0 token）。

    `state` 可含：
      - last_user_chat_at: ISO 时间戳（上次用户在微信/本地聊天时间）
      - last_proactive_at: ISO 时间戳（上次云端主动发微信时间）
      - pending_topic: 可选的未完话题或待提醒事项文本
      - core_online: bool（本地电脑是否在线）
    """
    now_dt = now or _now_dt()
    if delivery_mode == "silent":
        return {"action": "no_action", "reason": "通知模式已设为静默", "llm_tokens": 0}

    q_wins = quiet_hours if quiet_hours is not None else [["23:00", "07:00"]]
    if in_quiet_hours(now_dt, q_wins):
        return {"action": "wait", "reason": "处于免打扰时段，暂不打扰", "llm_tokens": 0}

    last_pro_dt = _parse_iso(state.get("last_proactive_at"))
    if last_pro_dt is not None:
        cd_h = (now_dt - last_pro_dt).total_seconds() / 3600.0
        if cd_h < float(cooldown_hours):
            return {
                "action": "no_action",
                "reason": f"冷却中（距上次主动 {cd_h:.1f}h < {cooldown_hours}h）",
                "llm_tokens": 0,
            }

    last_chat_dt = _parse_iso(state.get("last_user_chat_at"))
    if last_chat_dt is None:
        return {"action": "no_action", "reason": "暂无最近会话基线", "llm_tokens": 0}

    idle_h = (now_dt - last_chat_dt).total_seconds() / 3600.0
    if idle_h < float(idle_hours):
        return {
            "action": "no_action",
            "reason": f"距上次沟通仅 {idle_h:.1f}h（未到 {idle_hours}h 阈值）",
            "llm_tokens": 0,
        }

    topic = str(state.get("pending_topic") or "").strip()
    if topic:
        msg = f"顺便惦记着前面提过的「{topic[:36]}」，忙完方便时跟我说一声。"
        reason = "pending_topic_followup"
    else:
        hour = now_dt.hour
        if 7 <= hour < 11:
            msg = "早，刚醒还是已经在忙了？有事随时微信叫我。"
        elif 11 <= hour < 18:
            msg = "下午了，手头的事还顺吗？忙完歇会儿。"
        else:
            msg = "忙了一天了吧，晚上早点收尾休息；有什么想聊的直接发微信就行。"
        reason = f"idle_{idle_h:.1f}h_checkin"

    return {
        "action": "proactive_weixin",
        "reason": reason,
        "message": msg,
        "llm_tokens": 0,
    }


def enqueue_weixin_proactive(
    outbox_dir: Path | str,
    message: str,
    *,
    reason: str = "",
    from_instance: str = "heci_001_muse",
    task_id: str | None = None,
) -> dict:
    """将主动微信消息按 `tools/weixin-relay` 约定落入出站目录，待云端微信桥发出。"""
    target_dir = Path(outbox_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    msg_id = f"wx_{uuid.uuid4().hex[:10]}"
    doc = {
        "msg_id": msg_id,
        "task_id": task_id,
        "from": from_instance,
        "channel": "weixin",
        "content": str(message).strip(),
        "reason": reason,
        "created_at": _now_dt().isoformat(),
        "status": "pending-send",
    }
    out_file = target_dir / f"{msg_id}.json"
    out_file.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return {"queued": True, "msg_id": msg_id, "file": str(out_file), "doc": doc}


def run_cloud_heartbeat_step(
    *,
    state_file: Path | str,
    outbox_dir: Path | str | None,
    core_online: bool = False,
    now: datetime | None = None,
    quiet_hours: list[list[str]] | None = None,
    idle_hours: float = 6.0,
    cooldown_hours: float = 6.0,
    delivery_mode: str = "wechat_only",
) -> dict:
    """供 muse_runner 调用的一体化心跳周期：读本地状态 -> 判门控 -> 写微信出站 -> 更新时间戳。"""
    sf = Path(state_file)
    sf.parent.mkdir(parents=True, exist_ok=True)
    state: dict = {}
    if sf.is_file():
        try:
            state = json.loads(sf.read_text(encoding="utf-8")) or {}
        except (OSError, json.JSONDecodeError):
            state = {}
    state["core_online"] = bool(core_online)

    verdict = eval_cloud_proactive(
        state,
        now=now,
        quiet_hours=quiet_hours,
        idle_hours=idle_hours,
        cooldown_hours=cooldown_hours,
        delivery_mode=delivery_mode,
    )
    if verdict["action"] == "proactive_weixin" and outbox_dir:
        queued = enqueue_weixin_proactive(
            outbox_dir,
            verdict["message"],
            reason=verdict["reason"],
        )
        state["last_proactive_at"] = (now or _now_dt()).isoformat()
        sf.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return {**verdict, **queued}

    return {**verdict, "queued": False}
