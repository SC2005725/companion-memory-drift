"""Phase 2 验收自测：独立 Gateway 建设与 Muse 接入（全隔离临时库 + 临时端口，绝不碰正式库）。

覆盖《总体建设方案与实施计划书 V1.0》Phase 2 全部验收标准：
  1. Gateway 独立运行（不依赖 Local Core 与 Muse 托管平台）
  2. 节点独立身份认证、最小权限控制与防冒充（401 / 403）
  3. Gateway 禁止直接裁决事件或直写本地文件系统（架构安全红线）
  4. Core 离线期间 Muse 提交事件/状态建议/任务缓冲持久化，Core 恢复后自动转发并由本地裁决
  5. NAT 模式：Core 主动拉取 `/api/gateway/relay/pending` + ack + 推送快照
  6. Gateway 重启与 Muse 重启后断线恢复（不丢事件、不重复处理）
  7. 任务转发与 Muse 授权任务闭环执行
  8. Muse 五维运行健康监控、通信日志、诚实纪要来源标记与降级只读快照

运行：python src\\selftest_phase2_gateway.py
"""
from __future__ import annotations

import io
import socket
import sqlite3
import sys
import tempfile
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path
_SRC_DIR = Path(__file__).resolve().parents[1] / "src"
if str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))

if hasattr(sys.stdout, "buffer"):
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

import companion_core as core
import core_api
import gateway
import gateway_store as gstore
from core_client import CoreClient, CoreError
from muse_node import MuseNode

CHECKS: list[tuple[str, bool, str]] = []


def check(name: str, good: bool, detail: str = "") -> None:
    CHECKS.append((name, bool(good), detail))
    if not good:
        print(f"  [失败] {name} :: {detail}")


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _start_srv(port: int, handler_cls) -> ThreadingHTTPServer:
    srv = ThreadingHTTPServer(("127.0.0.1", port), handler_cls)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def main() -> int:
    root = Path(__file__).resolve().parent.parent
    real_core_db = root / "core" / "companion_core.db"
    real_conv_db = root / "conversation" / "conversations.db"
    real_conv_mtime = real_conv_db.stat().st_mtime if real_conv_db.exists() else None

    tmp = Path(tempfile.mkdtemp(prefix="phase2_gw_"))
    core.CORE_DIR = tmp / "core"
    core.CORE_DB = core.CORE_DIR / "companion_core.db"
    core_api.TOKEN_FILE = core.CORE_DIR / "api-token"

    # 初始化隔离 Core 库（此时先不启动 Core HTTP，验证 Gateway 离线独立运行）
    cconn = core.connect()
    core.init_schema(cconn)
    core.ensure_subject(cconn)
    core.register_instance(cconn, "heci_001", "dsh", ["local"])
    core.register_instance(cconn, "heci_001", "muse", ["cloud"])
    cconn.close()
    core_token = core_api.ensure_token()
    core_port = _free_port()
    core_base = f"http://127.0.0.1:{core_port}"

    gw_db = tmp / "gateway" / "gateway.db"
    gw_port = _free_port()
    gw_base = f"http://127.0.0.1:{gw_port}"

    print("=" * 72)
    print("Phase 2 · Gateway 建设与 Muse 接入 专项自测（全隔离临时库）")
    print("=" * 72)

    # 注册独立节点令牌
    gconn = gstore.connect(gw_db)
    gstore.init_schema(gconn)
    muse_reg = gstore.register_node(
        gconn, node_id="heci_001_muse", role="cloud_agent", environment="muse",
        capabilities=["云端检索", "独立判断"],
    )
    phone_reg = gstore.register_node(
        gconn, node_id="heci_001_phone", role="mobile", environment="android",
        capabilities=["移动交互", "审批"],
    )
    dsh_reg = gstore.register_node(
        gconn, node_id="heci_001_dsh", role="local_core", environment="dsh",
        capabilities=["主体核心"],
    )
    gconn.close()

    gw_app = gateway.GatewayApp(
        gw_db, core_base_url=core_base, core_token=core_token,
        core_timeout=1.5, offline_cooldown_s=5.0,
    )
    gw_srv = _start_srv(gw_port, gateway.make_handler(gw_app))

    muse_state_dir = tmp / "muse_state"
    muse_cli = CoreClient(gw_base, muse_reg["token"], timeout=6.0, max_retries=1, retry_backoff=0.0, sleep_fn=lambda _: None)
    phone_cli = CoreClient(gw_base, phone_reg["token"], timeout=6.0, max_retries=0, sleep_fn=lambda _: None)
    dsh_gw_cli = CoreClient(gw_base, dsh_reg["token"], timeout=6.0, max_retries=0, sleep_fn=lambda _: None)
    core_direct = CoreClient(core_base, core_token, timeout=6.0, max_retries=1, retry_backoff=0.0, sleep_fn=lambda _: None)

    core_srv = None
    try:
        # ── T1：Gateway 独立运行 ──────────────────────────────────────
        print("\n[T1] Gateway 独立运行（Core 离线状态）")
        h = muse_cli.health()
        check("Gateway 健康探活可用", h.get("ok") is True and h.get("service") == "companion-gateway", str(h))

        # ── T2：节点身份认证、最小权限与架构红线 ──────────────────────
        print("\n[T2] 节点独立认证、最小权限与安全红线")
        try:
            CoreClient(gw_base, "wrong-gw-token", max_retries=0).get("/api/gateway/status")
            bad_tok = False
        except CoreError as e:
            bad_tok = e.status == 401
        check("无效节点令牌被拒绝（401）", bad_tok)

        try:
            muse_cli.post("/api/events", {
                "instance_id": "heci_001_dsh",
                "event_type": "experience",
                "content": "冒充本地节点",
                "source_environment": "dsh",
            })
            spoof_blocked = False
        except CoreError as e:
            spoof_blocked = e.status == 403
        check("Muse 冒充本地节点写事件被拦截（403）", spoof_blocked)

        try:
            phone_cli.post("/api/events", {
                "instance_id": "heci_001_phone",
                "event_type": "experience",
                "content": "手机越权写主体事件",
                "source_environment": "android",
            })
            phone_write_blocked = False
        except CoreError as e:
            phone_write_blocked = e.status == 403
        check("手机节点越权写事件被拦截（403 最小权限）", phone_write_blocked)

        for forbidden_route in ("/api/events/evt_fake/adjudicate", "/api/fs/write"):
            try:
                muse_cli.post(forbidden_route, {"decision": "accepted", "adjudicated_by": "muse"})
                redline_ok = False
            except CoreError as e:
                redline_ok = e.status == 403
            check(f"架构红线：{forbidden_route} 在 Gateway 禁止（403）", redline_ok)

        # ── T3：Core 离线期间缓冲持久化 + Core 恢复后冲刷与本地裁决 ────
        print("\n[T3] Core 离线缓冲 → Core 上线回流 → 本地主体裁决 → 反馈 Muse")
        muse = MuseNode(gw_base, muse_reg["token"], state_dir=muse_state_dir, client=muse_cli)
        hb_off = muse.register_and_heartbeat(active=True)
        check("Core 离线时 Muse 心跳与五维健康成功登记到 Gateway",
              hb_off.get("ok") is True and hb_off.get("core_online") is False, str(hb_off))

        ev_buf = muse.submit_experience(
            content="Core 离线期间，Muse 独立完成了一项调研分析",
            origin_event_id="p2-muse-ev-1",
        )
        sum_buf = muse.submit_summary(
            summary_text="本周同步纪要：讨论了 Gateway 部署策略",
            period_label="2026-W48",
            origin_event_id="p2-muse-sum-1",
        )
        prop_buf = muse.propose_state_change(
            items=[{"type": "FACT", "text": "Muse 独立节点建议采用容器部署 Gateway"}],
            note="阶段二部署建议",
            client_request_id="p2-prop-1",
        )
        task_buf = muse_cli.post("/api/tasks", {
            "from_instance": "heci_001_muse",
            "to_instance": "heci_001_dsh",
            "title": "请本地确认 Gateway 容器镜像配置",
            "risk": "low",
            "client_request_id": "p2-task-1",
        })
        check("Core 离线时事件/纪要/提案/任务全部持久化缓冲",
              ev_buf.get("buffered") is True and sum_buf.get("buffered") is True
              and prop_buf.get("buffered") is True and task_buf.get("buffered") is True)
        check("Muse 纪要显式标明非原始聊天记录",
              "非原始聊天记录" in muse.sync.outbox.get_event("p2-muse-sum-1")["content"])

        hist_off = phone_cli.get("/api/history")["items"]
        check("手机端可从 Gateway 读取带 sync_status=buffered 的统一历史索引",
              len(hist_off) >= 2 and any(h["sync_status"] == "buffered" for h in hist_off),
              str(len(hist_off)))

        # 启动 Local Core 并触发 Gateway 冲刷与反向同步
        core_srv = _start_srv(core_port, core_api.Handler)
        fl = dsh_gw_cli.post("/api/gateway/flush", {})
        check("Core 恢复后 Gateway 自动回流缓冲事件/提案/任务",
              fl["flush"]["core_online"] is True
              and fl["flush"]["events_forwarded"] == 2
              and fl["flush"]["proposals_forwarded"] == 1
              and fl["flush"]["tasks_forwarded"] == 1,
              str(fl))

        # 验证 Muse 无法直接修改正式记忆，提案仅在 Core pending 候选池
        cands = core_direct.candidates(status="pending")["candidates"]
        check("Muse 状态建议进入 Core pending 候选池，未直写正式记忆",
              any("容器部署 Gateway" in str(c["items"]) for c in cands))

        # 本地主体在 Core 裁决 Muse 事件
        core_evs = core_direct.events(since=0)["events"]
        target_ev = [e for e in core_evs if e.get("origin_event_id") == "p2-muse-ev-1"][0]
        check("Gateway 转发后 Core 事件仍保持 pending 等待本地裁决",
              target_ev["adjudication_status"] == "pending")
        core_direct.adjudicate_event(
            target_ev["event_id"], decision="accepted",
            adjudicated_by="heci_001_dsh", note="本地主体采纳 Muse 调研经历",
        )
        # Gateway 同步最新裁决镜像，Muse 通过 Gateway 拉取并确认 ack
        dsh_gw_cli.post("/api/gateway/flush", {})
        syn = muse.sync_cycle()
        check("Muse 经 Gateway 拉取到本地主体裁决反馈",
              syn["verdicts_count"] >= 1 and any(v["decision"] == "accepted" for v in syn["verdicts"]),
              str(syn))
        ev_detail_core = core_direct.event_detail(target_ev["event_id"])["event"]
        check("Core 端裁决反馈推进至 acked", ev_detail_core["feedback_status"] == "acked")

        # ── T4：NAT 穿透模式（Core 主动出站拉取 Gateway 中继队列）────
        print("\n[T4] NAT 模式：Core 主动拉取 /api/gateway/relay/pending 与快照回传")
        nat_gw_db = tmp / "gateway_nat" / "gateway.db"
        nat_port = _free_port()
        nat_conn = gstore.connect(nat_gw_db)
        gstore.init_schema(nat_conn)
        nat_muse = gstore.register_node(nat_conn, node_id="heci_001_muse", role="cloud_agent", environment="muse")
        nat_core = gstore.register_node(nat_conn, node_id="heci_001_dsh", role="local_core", environment="dsh")
        nat_conn.close()
        nat_app = gateway.GatewayApp(nat_gw_db, core_base_url=None, core_token=None)
        nat_srv = _start_srv(nat_port, gateway.make_handler(nat_app))
        try:
            nat_muse_cli = CoreClient(f"http://127.0.0.1:{nat_port}", nat_muse["token"], max_retries=0)
            nat_core_cli = CoreClient(f"http://127.0.0.1:{nat_port}", nat_core["token"], max_retries=0)
            nat_muse_cli.post_event(
                instance_id="heci_001_muse", event_type="experience",
                content="NAT 模式下 Muse 事件", source_environment="muse",
                origin_node="heci_001_muse", origin_event_id="nat-ev-1",
            )
            pending = nat_core_cli.get("/api/gateway/relay/pending")["events"]
            check("Core 出站拉取到 NAT Gateway 中继缓冲事件", len(pending) == 1 and pending[0]["origin_event_id"] == "nat-ev-1")
            pl = pending[0]["payload"]
            ing = core_direct.post_event(
                instance_id="heci_001_muse", event_type=pl["event_type"],
                content=pl["content"], source_environment=pl["source_environment"],
                origin_node=pending[0]["origin_node"], origin_event_id=pending[0]["origin_event_id"],
            )
            ack = nat_core_cli.post("/api/gateway/relay/ack", {
                "events": [{"relay_id": pending[0]["relay_id"], "core_event_id": ing["event_id"], "core_cursor": ing["cursor"]}]
            })
            nat_core_cli.post("/api/gateway/snapshot", {
                "events": core_direct.events(since=0)["events"],
                "snapshots": {"state": core_direct.state()},
            })
            rem = nat_core_cli.get("/api/gateway/relay/pending")["events"]
            check("Core ack 与快照回传后中继队列清空且快照可读",
                  ack["acked"] == 1 and len(rem) == 0 and nat_muse_cli.state()["state"]["subject_id"] == "heci_001")
        finally:
            nat_srv.shutdown()
            nat_srv.server_close()

        # ── T5：Gateway 重启与 Muse 重启恢复 ─────────────────────────
        print("\n[T5] Gateway 重启与 Muse 重启恢复")
        gw_srv.shutdown()
        gw_srv.server_close()
        gw_app2 = gateway.GatewayApp(gw_db, core_base_url=core_base, core_token=core_token, core_timeout=1.5)
        gw_srv = _start_srv(gw_port, gateway.make_handler(gw_app2))
        muse_restarted = MuseNode(gw_base, muse_reg["token"], state_dir=muse_state_dir)
        syn2 = muse_restarted.sync_cycle()
        check("Gateway 与 Muse 双重重启后可正常续传且无重复裁决",
              syn2["verdicts_count"] == 0 and muse_restarted.sync.verdict_seq >= 1, str(syn2))

        # ── T6：任务转发与 Muse 授权任务闭环执行 ──────────────────────
        print("\n[T6] 任务转发与 Muse 授权任务闭环")
        t_for_muse = core_direct.post("/api/tasks", {
            "from_instance": "heci_001_dsh",
            "to_instance": "heci_001_muse",
            "title": "云端检索最新方案摘要",
            "risk": "low",
            "client_request_id": "p2-dsh-to-muse-1",
        })
        task_run = muse_restarted.process_authorized_tasks(
            lambda t: f"Muse 已完成授权任务：{t['title']}",
        )
        t_detail = core_direct.task(t_for_muse["task_id"])["task"]
        check("Muse 经 Gateway 完成授权任务闭环（COMPLETED）",
              len(task_run["handled"]) == 1 and t_detail["status"] == "COMPLETED", str(t_detail))

        # ── T7：五维运行监控、通信日志与 Core 离线降级快照 ────────────
        print("\n[T7] 五维运行监控、通信日志与 Core 离线降级只读快照")
        muse_restarted.health.mark_active("llm")
        muse_restarted.register_and_heartbeat(active=True)
        # 先在线拉一次状态快照，再关闭 Core 模拟本地关机
        st_online = phone_cli.state()
        check("Core 在线时手机端可经 Gateway 读实时主体状态",
              st_online.get("core_online") is True and st_online["state"]["subject_id"] == "heci_001")

        core_srv.shutdown()
        core_srv.server_close()
        core_srv = None

        st_degraded = phone_cli.state()
        ev_degraded = phone_cli.events(since=0)
        gw_st = dsh_gw_cli.get("/api/gateway/status")["gateway"]
        muse_node_info = [n for n in gw_st["nodes"] if n["node_id"] == "heci_001_muse"][0]
        check("Core 离线后 Gateway 返回带 degraded=True 的只读状态与事件镜像",
              st_degraded.get("degraded") is True and st_degraded.get("core_online") is False
              and len(ev_degraded.get("events") or []) >= 2)
        check("Gateway 监控包含 Muse 五维运行健康与通信日志",
              (muse_node_info.get("runtime_health") or {}).get("overall_ok") is True
              and bool((muse_node_info.get("runtime_health") or {}).get("last_llm_at"))
              and len(gw_st["recent_comm_logs"]) >= 5,
              str(muse_node_info))

        # 正式库隔离保护校验
        check("测试库路径与正式 core/companion_core.db 严格隔离",
              core.CORE_DB.resolve() != real_core_db.resolve())
        if real_core_db.exists():
            ro = sqlite3.connect(f"file:{real_core_db}?mode=ro", uri=True)
            try:
                leaked = ro.execute(
                    "SELECT COUNT(*) FROM subject_events WHERE origin_event_id IN "
                    "('p2-muse-ev-1','p2-muse-sum-1','nat-ev-1')"
                ).fetchone()[0]
            finally:
                ro.close()
            check("正式 core/companion_core.db 未被写入任何测试事件", leaked == 0, str(leaked))
        else:
            check("正式 core/companion_core.db 未被写入任何测试事件", True)
        check("正式 conversation/conversations.db 未被修改",
              (real_conv_db.stat().st_mtime if real_conv_db.exists() else None) == real_conv_mtime)
    finally:
        gw_srv.shutdown()
        gw_srv.server_close()
        if core_srv is not None:
            core_srv.shutdown()
            core_srv.server_close()

    passed = sum(1 for _, ok, _ in CHECKS if ok)
    failed = len(CHECKS) - passed
    print("\n" + "=" * 72)
    print(f"共 {len(CHECKS)} 项，通过 {passed} 项，失败 {failed} 项。")
    print("=" * 72)
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
