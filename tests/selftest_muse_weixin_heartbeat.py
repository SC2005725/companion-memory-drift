"""Muse 云端零成本心跳与微信直发通道自测（全隔离，零费用，不碰正式目录）。"""
from __future__ import annotations

import io
import json
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

if hasattr(sys.stdout, "buffer"):
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

SRC = Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

import muse_heartbeat as mh  # noqa: E402

CHECKS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    CHECKS.append((name, bool(ok), detail))
    if not ok:
        print(f"  [FAIL] {name} :: {detail}")


def main() -> int:
    tz8 = timezone(timedelta(hours=8))
    quiet_dt = datetime(2026, 12, 4, 23, 30, tzinfo=tz8)
    day_dt = datetime(2026, 12, 4, 15, 0, tzinfo=tz8)

    r1 = mh.eval_cloud_proactive(
        {"last_user_chat_at": (quiet_dt - timedelta(hours=10)).isoformat()},
        now=quiet_dt,
    )
    check("免打扰时段返回 wait 且 0 LLM tokens", r1["action"] == "wait" and r1["llm_tokens"] == 0, str(r1))

    r2 = mh.eval_cloud_proactive(
        {"last_user_chat_at": (day_dt - timedelta(hours=10)).isoformat()},
        now=day_dt,
        delivery_mode="silent",
    )
    check("静默模式返回 no_action 且 0 LLM tokens", r2["action"] == "no_action" and r2["llm_tokens"] == 0, str(r2))

    r3 = mh.eval_cloud_proactive(
        {
            "last_user_chat_at": (day_dt - timedelta(hours=10)).isoformat(),
            "last_proactive_at": (day_dt - timedelta(hours=2)).isoformat(),
        },
        now=day_dt,
        cooldown_hours=6.0,
    )
    check("冷却期内不重复发消息", r3["action"] == "no_action", str(r3))

    tmp = Path(tempfile.mkdtemp(prefix="muse_wx_hb_"))
    outbox = tmp / "weixin-outbox"
    state_file = tmp / "hb_state.json"
    state_file.write_text(json.dumps({
        "last_user_chat_at": (day_dt - timedelta(hours=8)).isoformat(),
        "pending_topic": "周五前测试新版心跳",
    }), encoding="utf-8")

    step1 = mh.run_cloud_heartbeat_step(
        state_file=state_file, outbox_dir=outbox, core_online=False, now=day_dt,
    )
    out_files = list(outbox.glob("wx_*.json"))
    doc = json.loads(out_files[0].read_text(encoding="utf-8")) if out_files else {}
    check("PC 离线时命中规则并直写微信 outbox（0 tokens）",
          step1["queued"] is True and step1["action"] == "proactive_weixin"
          and step1["llm_tokens"] == 0 and doc.get("channel") == "weixin"
          and doc.get("status") == "pending-send",
          str(doc))

    step2 = mh.run_cloud_heartbeat_step(
        state_file=state_file, outbox_dir=outbox, core_online=False,
        now=day_dt + timedelta(minutes=30),
    )
    check("同一天刚发过主动微信后进入冷却不再刷屏", step2["queued"] is False and step2["action"] == "no_action", str(step2))

    failed = [n for n, ok, _ in CHECKS if not ok]
    for n, ok, _ in CHECKS:
        print(f"  [{'PASS' if ok else 'FAIL'}] {n}")
    print(f"总计：{len(CHECKS) - len(failed)}/{len(CHECKS)} 通过")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
