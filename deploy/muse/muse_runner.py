"""Muse (`heci_001_muse`) 单次同步与心跳入口脚本（适合 cron / 定时任务每 1~5 分钟执行一次）。

依赖：仅同目录（或 PYTHONPATH）下的 `core_client.py`、`core_sync.py`、`muse_node.py`（全纯标准库）。

环境变量：
    HEXI_BASE       Gateway 地址（或直连 Core 的 :8443 地址）
    HEXI_TOKEN      该节点的独立 Bearer 令牌
    HEXI_STATE_DIR  本地持久化发件箱与游标目录（默认 ./runtime/muse_sync）
"""
from __future__ import annotations

import argparse
import io
import json
import os
import sys
from pathlib import Path

if hasattr(sys.stdout, "buffer"):
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

_HERE = Path(__file__).resolve().parent
if not (_HERE / "muse_node.py").is_file() and (_HERE.parent.parent / "src" / "muse_node.py").is_file():
    sys.path.insert(0, str(_HERE.parent.parent / "src"))

from muse_node import MuseNode  # noqa: E402
from muse_heartbeat import run_cloud_heartbeat_step  # noqa: E402


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Muse 云端节点单轮同步与心跳")
    ap.add_argument("--base", default=os.environ.get("HEXI_BASE", ""))
    ap.add_argument("--token", default=os.environ.get("HEXI_TOKEN", ""))
    ap.add_argument("--instance", default=os.environ.get("HEXI_INSTANCE", "heci_001_muse"))
    ap.add_argument("--state-dir", default=os.environ.get("HEXI_STATE_DIR", "runtime/muse_sync"))
    ap.add_argument("--weixin-outbox", default=os.environ.get("MUSE_WEIXIN_OUTBOX", ""),
                    help="云端微信出站目录（非空则同时执行零成本云端心跳规则判定并直发微信）")
    ap.add_argument("--heartbeat-only", action="store_true", help="仅登记与上报五维心跳")
    args = ap.parse_args(argv)

    if not args.base or not args.token:
        ap.error("必须提供 --base / HEXI_BASE 与 --token / HEXI_TOKEN")

    state_path = Path(args.state_dir)
    node = MuseNode(
        args.base,
        args.token,
        instance_id=args.instance,
        state_dir=state_path,
    )
    hb = node.register_and_heartbeat(active=False)
    wx_hb = None
    if args.weixin_outbox:
        wx_hb = run_cloud_heartbeat_step(
            state_file=state_path / "cloud_heartbeat_state.json",
            outbox_dir=args.weixin_outbox,
            core_online=bool(hb.get("core_online")),
        )
    if args.heartbeat_only:
        print(json.dumps({"ok": True, "heartbeat": hb, "weixin_heartbeat": wx_hb,
                          "health": node.health.to_dict()},
                         ensure_ascii=False, indent=2))
        return 0

    sync_out = node.sync_cycle()
    print(json.dumps({
        "ok": True,
        "heartbeat_ok": bool(hb.get("ok")),
        "core_online": hb.get("core_online"),
        "flush": sync_out["flush"],
        "pulled_count": sync_out["pulled_count"],
        "verdicts_count": sync_out["verdicts_count"],
        "cursor": sync_out["cursor"],
        "verdict_seq": sync_out["verdict_seq"],
        "outbox_status": node.sync.status(),
        "weixin_heartbeat": wx_hb,
        "health": node.health.to_dict(),
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
