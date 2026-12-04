"""Phase 5 · 长期运行与主体连续性验收自测（12 场景全链路 + 故障演练 + 红线验证）。

全隔离临时目录与临时回环端口，零真 API 花费，绝不触碰正式库。
对应《总体建设方案与实施计划书 V1.0》Phase 5 全部 12 项测试场景与 7 项最终验收标准。
"""
from __future__ import annotations

import concurrent.futures
import io
import json
import socket
import sys
import tempfile
import threading
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import ThreadingHTTPServer
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"
ROOT = SRC.parent
sys.path.insert(0, str(SRC))

if hasattr(sys.stdout, "buffer"):
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

CHECKS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    CHECKS.append((name, bool(ok), str(detail)))


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _snap(p: Path) -> tuple[bool, int | None, int | None]:
    if not p.exists():
        return (False, None, None)
    st = p.stat()
    return (True, st.st_size, st.st_mtime_ns)


def main() -> int:
    print("=" * 72)
    print("Phase 5 · 系统全链路集成、12 场景故障演练与主体连续性验收")
    print("=" * 72)

    real_core_db = ROOT / "core" / "companion_core.db"
    real_conv_db = ROOT / "conversation" / "conversations.db"
    snap_core_before = _snap(real_core_db)
    snap_conv_before = _snap(real_conv_db)

    tmp = Path(tempfile.mkdtemp(prefix="heci_phase5_e2e_"))
    tmp_core_dir = tmp / "core"
    tmp_core_dir.mkdir(parents=True, exist_ok=True)
    tmp_core_db = tmp_core_dir / "companion_core.db"
    tmp_conv_db = tmp / "conversations.db"
    gw_db = tmp / "gateway" / "gateway.db"

    import companion_core as core
    import core_api
    import core_sync
    import gateway
    import gateway_store as gstore
    import model_registry as mr
    import storage
    import webui
    from core_client import CoreClient, CoreError
    from muse_node import MuseNode

    orig_core_dir, orig_core_db = core.CORE_DIR, core.CORE_DB
    orig_tok_file = core_api.TOKEN_FILE
    orig_webui_tok = webui._TOKEN

    core_srv = None
    gw_srv = None
    web_srv = None

    try:
        storage.redirect_db(tmp_conv_db)
        core.CORE_DIR = tmp_core_dir
        core.CORE_DB = tmp_core_db
        core_api.TOKEN_FILE = tmp_core_dir / "api-token"
        core_tok = core_api.ensure_token()

        c0 = core.connect()
        core.init_schema(c0)
        core.ensure_subject(c0)
        core.register_instance(c0, "heci_001", "dsh", ["local_core", "exec"])
        core.register_instance(c0, "heci_001", "muse", ["cloud_agent"])
        c0.close()

        core_port = _free_port()
        core_base = f"http://127.0.0.1:{core_port}"
        gw_port = _free_port()
        gw_base = f"http://127.0.0.1:{gw_port}"

        # 初始化 Gateway 与独立节点令牌
        gconn = gstore.connect(gw_db)
        gstore.init_schema(gconn)
        muse_reg = gstore.register_node(gconn, node_id="heci_001_muse", role="cloud_agent", environment="muse")
        gconn.close()

        gw_app = gateway.GatewayApp(gw_db, core_base_url=core_base, core_token=core_tok,
                                    core_timeout=1.5, offline_cooldown_s=0.1)
        gw_srv = ThreadingHTTPServer(("127.0.0.1", gw_port), gateway.make_handler(gw_app))
        threading.Thread(target=gw_srv.serve_forever, daemon=True).start()

        # ------------------------------------------------------------------
        # [S1 & S2] 本地主机关机 + 本地网络中断（Core 离线缓冲 → 恢复补传）
        # ------------------------------------------------------------------
        print("\n[S1-S2] 本地主机关机 & 网络中断：Muse 离线写事件 + 关机持久化...")
        muse_dir = tmp / "muse_state"
        muse_cli_gw = CoreClient(gw_base, muse_reg["token"], max_retries=1, retry_backoff=0.0, sleep_fn=lambda _: None)
        muse_1 = MuseNode(gw_base, muse_reg["token"], state_dir=muse_dir, client=muse_cli_gw)
        muse_1.submit_experience(
            event_type="experience", content="主机关机前在 Muse 记录的经历",
            origin_event_id="p5-s1-ev1", dedup_key="p5-s1-ev1",
        )
        # 模拟本地关机期间 Muse 进程重启（重建 MuseNode）并在 Gateway 也离线时写发件箱
        muse_2 = MuseNode(gw_base, muse_reg["token"], state_dir=muse_dir, client=muse_cli_gw)
        muse_2.sync.outbox.enqueue(
            event_type="experience", content="主机关机期间写在本机发件箱的事件",
            source_environment="muse", origin_event_id="p5-s1-ev2", dedup_key="p5-s1-ev2",
        )
        # 再启动 Local Core HTTP（主机开机、网络恢复）
        core_srv = ThreadingHTTPServer(("127.0.0.1", core_port), core_api.Handler)
        threading.Thread(target=core_srv.serve_forever, daemon=True).start()

        muse_2.sync.flush(limit=10)
        flushed_gw = gw_app.bridge.flush_buffered(limit=50, ignore_backoff=True)
        core_cli = CoreClient(core_base, core_tok, max_retries=1, retry_backoff=0.0, sleep_fn=lambda _: None)
        evs = core_cli.events(since=0, limit=50)["events"]
        o_ids = {e.get("origin_event_id") for e in evs}
        check("S1 本地关机重启后离线发件箱零丢失恢复", "p5-s1-ev2" in o_ids, str(o_ids))
        check("S2 本地网络中断期间 Gateway 中继缓冲恢复至 Core", "p5-s1-ev1" in o_ids and flushed_gw["events_forwarded"] >= 1, str(flushed_gw))

        # ------------------------------------------------------------------
        # [S3] Gateway 重启持久化恢复
        # ------------------------------------------------------------------
        print("\n[S3] Gateway 重启恢复测试...")
        gw_srv.shutdown()
        gw_srv.server_close()
        gw_app2 = gateway.GatewayApp(gw_db, core_base_url=core_base, core_token=core_tok,
                                     core_timeout=1.5, offline_cooldown_s=0.1)
        gw_srv = ThreadingHTTPServer(("127.0.0.1", gw_port), gateway.make_handler(gw_app2))
        threading.Thread(target=gw_srv.serve_forever, daemon=True).start()
        gw_st = muse_cli_gw.get("/api/gateway/status")
        gw_nodes = muse_cli_gw.get("/api/gateway/nodes")
        check("S3 Gateway 重启后节点注册与状态恢复正常",
              gw_st.get("ok") is True and len(gw_nodes.get("nodes") or []) >= 1, str(gw_st))

        # ------------------------------------------------------------------
        # [S4] Muse 无声停机检测（主系统无异常）
        # ------------------------------------------------------------------
        print("\n[S4] Muse 无声停机检测...")
        c_s4 = core.connect()
        try:
            old_ts = (datetime.now(timezone.utc).astimezone() - timedelta(seconds=600)).isoformat()
            c_s4.execute("UPDATE instances SET last_seen_at=? WHERE instance_id='heci_001_muse'", (old_ts,))
            c_s4.commit()
            insts = {i["instance_id"]: i for i in core.instances_status(c_s4)}
            check("S4 Muse 停机超时被标为 offline 且 Local Core 保持在线",
                  insts["heci_001_muse"]["online"] is False and insts["heci_001_dsh"]["online"] is True)
        finally:
            c_s4.close()

        # ------------------------------------------------------------------
        # [S5] 手机断线与重连（/api/mobile/snapshot + /api/mobile/sync-turns）
        # ------------------------------------------------------------------
        print("\n[S5] 手机断线直连与重连自动补传...")
        w_tok = "phase5-webui-token-32-chars-minimum"
        webui._TOKEN = w_tok
        webui._ALLOWED_HOSTS.add("127.0.0.1")
        web_port = _free_port()
        web_srv = ThreadingHTTPServer(("127.0.0.1", web_port), webui.Handler)
        threading.Thread(target=web_srv.serve_forever, daemon=True).start()

        real_urlopen = urllib.request.urlopen

        def _routed(request, *args, **kwargs):
            if isinstance(request, urllib.request.Request) and ":8770/" in request.full_url:
                nreq = urllib.request.Request(
                    request.full_url.replace(":8770/", f":{core_port}/"),
                    data=request.data, headers=dict(request.header_items()), method=request.get_method(),
                )
                return real_urlopen(nreq, *args, **kwargs)
            return real_urlopen(request, *args, **kwargs)

        webui.urllib.request.urlopen = _routed
        orig_ct_fn = webui.Handler._core_token
        webui.Handler._core_token = lambda self: core_tok

        snap = json.loads(real_urlopen(urllib.request.Request(
            f"http://127.0.0.1:{web_port}/api/mobile/snapshot",
            headers={"Cookie": f"xiaoman_token={w_tok}"},
        ), timeout=5).read())
        sync_out = json.loads(real_urlopen(urllib.request.Request(
            f"http://127.0.0.1:{web_port}/api/mobile/sync-turns",
            data=json.dumps({
                "turns": [{"event_id": "p5_mob_1", "occurred_at": "2026-12-04T13:50:00+08:00",
                           "user": "在外面用手机直连聊", "assistant": "收到，回来会补传。", "model": "deepseek-chat"}]
            }).encode("utf-8"),
            headers={"Cookie": f"xiaoman_token={w_tok}", "Content-Type": "application/json", "X-Xiaoman-Request": "1"},
            method="POST",
        ), timeout=5).read())
        webui.Handler._core_token = orig_ct_fn
        webui.urllib.request.urlopen = real_urlopen
        evs_after_mob = core_cli.events(since=0, limit=50)["events"]
        check("S5 手机快照读取与重连补传成功进入核心事件流",
              snap.get("ok") and sync_out.get("synced_ids") == ["p5_mob_1"]
              and any(e.get("origin_node") == "heci_001_phone" for e in evs_after_mob))

        # ------------------------------------------------------------------
        # [S6 & S7] 重复事件幂等 + 乱序事件检测
        # ------------------------------------------------------------------
        print("\n[S6-S7] 重复事件与乱序事件...")
        dup1 = core_cli.post_event(
            instance_id="heci_001_muse", event_type="experience", content="重复投递测试",
            source_environment="muse", origin_node="heci_001_muse",
            origin_event_id="p5-s6-dup", origin_seq=5, dedup_key="p5-s6-dup",
        )
        dup2 = core_cli.post_event(
            instance_id="heci_001_muse", event_type="experience", content="重复投递测试",
            source_environment="muse", origin_node="heci_001_muse",
            origin_event_id="p5-s6-dup", origin_seq=5, dedup_key="p5-s6-dup",
        )
        ooo = core_cli.post_event(
            instance_id="heci_001_muse", event_type="experience", content="乱序较早事件",
            source_environment="muse", origin_node="heci_001_muse",
            origin_event_id="p5-s7-ooo", origin_seq=3, dedup_key="p5-s7-ooo",
        )
        check("S6 重复同步事件不产生副本", dup1["event_id"] == dup2["event_id"] and dup2["created"] is False)
        check("S7 乱序到达事件正确标出 out_of_order=True", ooo.get("out_of_order") is True)

        # ------------------------------------------------------------------
        # [S8] 多节点并发抢单任务（严格只有一个成功，另一个 409）
        # ------------------------------------------------------------------
        print("\n[S8] 多节点并发池任务认领...")
        pool_t = core_cli.create_task(from_instance="heci_001_dsh", to_instance="pool", title="并发抢单测试")["task_id"]

        def _try_claim(iid: str) -> int:
            try:
                core_cli.post(f"/api/tasks/{pool_t}/claim", {"instance_id": iid})
                return 200
            except CoreError as ce:
                return ce.status

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as ex:
            f1 = ex.submit(_try_claim, "heci_001_dsh")
            f2 = ex.submit(_try_claim, "heci_001_muse")
            codes = sorted([f1.result(), f2.result()])
        check("S8 多节点并发认领严格互斥 (200 + 409)", codes == [200, 409], str(codes))

        # ------------------------------------------------------------------
        # [S9 & S10] 模型调用异常降级熔断 + 预算超限拦截
        # ------------------------------------------------------------------
        print("\n[S9-S10] 模型异常降级熔断 & 30元/单任务预算超限...")
        c9 = core.connect()
        try:
            mr.register_model(c9, model_id="p5-bad", provider="x", kind="cloud", model_name="bad",
                              purposes=["chat"], fallback_models=["p5-good"], priority=5)
            mr.register_model(c9, model_id="p5-good", provider="deepseek", kind="cloud", model_name="good",
                              purposes=["chat"], pricing_cfg={"cache_hit": 0.04, "input": 2.0, "output": 8.0}, priority=15)
            run1 = mr.execute_with_fallback(
                c9, purpose="chat", node_id="heci_001_dsh",
                call_fn=lambda sp: (_ for _ in ()).throw(RuntimeError("boom")) if sp.model_id == "p5-bad" else {"text": "ok", "prompt_tokens": 100, "completion_tokens": 20},
                failure_threshold=1, cooldown_seconds=120,
            )
            sel9 = mr.select_model(c9, purpose="chat")
            check("S9 模型异常自动降级并触发熔断跳过",
                  run1["fallback_used"] is True and run1["model_id"] == "p5-good"
                  and any(s["model_id"] == "p5-bad" and s["reason"] == "circuit_open" for s in sel9["skipped"]))

            v_block, _ = core.global_budget_verdict(c9, purpose="consolidate", local_chat_micro_yuan=31_000_000)
            v_chat, _ = core.global_budget_verdict(c9, purpose="chat", local_chat_micro_yuan=31_000_000)
            check("S10 预算超限阻断非必要调用并豁免主对话", v_block == "local_block" and v_chat == "ok")
        finally:
            c9.close()

        # ------------------------------------------------------------------
        # [S11 & S12] 事件裁决拒绝（防云端绕过）+ 同步死信恢复
        # ------------------------------------------------------------------
        print("\n[S11-S12] 事件裁决拒绝 & 同步死信恢复...")
        # 云端节点尝试直接裁决（应被独立令牌角色拦截 403）
        muse_tok_info = core_cli.issue_token("heci_001_muse", role="cloud_agent")["token_info"]
        muse_restricted = CoreClient(core_base, muse_tok_info["token"], max_retries=0)
        bypass_blocked = 0
        try:
            muse_restricted.adjudicate_event(dup1["event_id"], decision="accepted", adjudicated_by="heci_001_muse")
        except CoreError as ce:
            bypass_blocked = ce.status
        rej = core_cli.adjudicate_event(dup1["event_id"], decision="rejected", adjudicated_by="heci_001_dsh", note="不符合事实")
        verdicts = muse_restricted.event_verdicts(origin_node="heci_001_muse", only_unacked=True)["verdicts"]
        check("S11 云端绕过裁决被拒 (403) + 本地拒绝裁决准确反馈 Muse",
              bypass_blocked == 403 and rej["adjudication"]["decision"] == "rejected"
              and any(v["event_id"] == dup1["event_id"] and v["decision"] == "rejected" for v in verdicts))

        dl = core_cli.post("/api/sync/dead-letters/report", {
            "origin_node": "heci_001_muse",
            "origin_event_id": "p5-s12-dead",
            "event_type": "experience",
            "error": "simulated permanent timeout",
            "attempts": 5,
            "payload": {
                "instance_id": "heci_001_muse", "event_type": "experience",
                "content": "死信恢复测试事件", "source_environment": "muse",
                "origin_node": "heci_001_muse", "origin_event_id": "p5-s12-dead",
            },
        })["dead_letter"]
        rec = core_cli.recover_dead_letter(dl["dead_id"], actor_instance="heci_001_dsh", retry_ingest=True)
        sync_st = core_cli.sync_status()["sync"]
        check("S12 死信恢复成功重入库且同步监控无遗留死信",
              rec["status"] == "recovered" and rec["created"] is True and sync_st["dead_letters"]["dead"] == 0)

        # ------------------------------------------------------------------
        # 终验收标准：唯一主体不分裂
        # ------------------------------------------------------------------
        subs = core_cli.get("/api/subjects")["subjects"]
        check("最终验收：全程多节点切换/断网后仍唯一主体 heci_001",
              len(subs) == 1 and subs[0]["subject_id"] == "heci_001")

    finally:
        if web_srv:
            web_srv.shutdown()
            web_srv.server_close()
        if gw_srv:
            gw_srv.shutdown()
            gw_srv.server_close()
        if core_srv:
            core_srv.shutdown()
            core_srv.server_close()
        core.CORE_DIR, core.CORE_DB = orig_core_dir, orig_core_db
        core_api.TOKEN_FILE = orig_tok_file
        webui._TOKEN = orig_webui_tok

    snap_core_after = _snap(real_core_db)
    snap_conv_after = _snap(real_conv_db)
    check("红线校验：正式核心库零改动", snap_core_before == snap_core_after)
    check("红线校验：正式对话库零改动", snap_conv_before == snap_conv_after)

    passed = sum(1 for _, ok, _ in CHECKS if ok)
    print("\n" + "-" * 72)
    for name, ok, detail in CHECKS:
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" | {detail}" if detail else ""))
    print("-" * 72)
    print(f"总计：{passed}/{len(CHECKS)} 通过")
    return 0 if passed == len(CHECKS) else 1


if __name__ == "__main__":
    raise SystemExit(main())
