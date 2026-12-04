"""Phase 1 验收自测：跨节点事件同步可靠性（全隔离临时库 + 临时端口，绝不碰正式库）。

覆盖《总体建设方案与实施计划书 V1.0》Phase 1 全部验收标准：
  1. 存量库无损迁移 & 正式库只读保护
  2. CoreClient 自动重试与指数退避（含 429/5xx/断网/不可重试 4xx）
  3. 断网缓存 & 电脑关机恢复自动补传（持久化发件箱 FIFO）
  4. 服务端 /api/sync-cursor 读写与单调防回退
  5. origin_node + origin_event_id 双端回环去重 & 客户端重复拦截
  6. origin_seq 乱序检测与保护
  7. 接收 → 本地主体裁决（采纳/部分采纳/暂缓/拒绝）→ 反馈 Muse 三阶段闭环
  8. 死信记录、人工恢复与 /api/sync/status 同步监控

运行：python src\\selftest_phase1_sync.py
"""
from __future__ import annotations

import io
import json
import sqlite3
import sys
import tempfile
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
_SRC_DIR = Path(__file__).resolve().parents[1] / "src"
if str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))

if hasattr(sys.stdout, "buffer"):
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

import companion_core as core
import core_api
from core_client import CoreClient, CoreError, CoreTransportError
from core_sync import EventOutbox, SyncWorker

CHECKS: list[tuple[str, bool, str]] = []


def check(name: str, good: bool, detail: str = "") -> None:
    CHECKS.append((name, bool(good), detail))
    if not good:
        print(f"  [失败] {name} :: {detail}")


def _free_port() -> int:
    import socket
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _start_core_server(port: int = 0) -> tuple[ThreadingHTTPServer, int]:
    srv = ThreadingHTTPServer(("127.0.0.1", port), core_api.Handler)
    actual_port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    return srv, actual_port


def main() -> int:
    root = Path(__file__).resolve().parent.parent
    real_core_db = root / "core" / "companion_core.db"
    real_conv_db = root / "conversation" / "conversations.db"
    real_core_mtime = real_core_db.stat().st_mtime if real_core_db.exists() else None
    real_conv_mtime = real_conv_db.stat().st_mtime if real_conv_db.exists() else None

    tmp = Path(tempfile.mkdtemp(prefix="phase1_sync_"))
    core.CORE_DIR = tmp / "core"
    core.CORE_DB = core.CORE_DIR / "companion_core.db"
    core_api.TOKEN_FILE = core.CORE_DIR / "api-token"

    print("=" * 72)
    print("Phase 1 · 跨节点事件同步可靠性 专项自测（全隔离临时库）")
    print("=" * 72)

    # ── T1：存量老库结构无损迁移 ──────────────────────────────────────
    print("\n[T1] 存量库结构无损迁移")
    legacy_db = tmp / "legacy_core.db"
    lconn = sqlite3.connect(legacy_db)
    lconn.row_factory = sqlite3.Row
    lconn.executescript("""
        CREATE TABLE subjects (subject_id TEXT PRIMARY KEY, name TEXT NOT NULL, created_at TEXT NOT NULL, version INTEGER NOT NULL DEFAULT 1, note TEXT);
        CREATE TABLE instances (instance_id TEXT PRIMARY KEY, subject_id TEXT NOT NULL, environment TEXT NOT NULL, started_at TEXT NOT NULL, last_seen_at TEXT NOT NULL, capabilities TEXT);
        CREATE TABLE subject_events (
            event_id TEXT PRIMARY KEY, subject_id TEXT NOT NULL, instance_id TEXT,
            event_type TEXT NOT NULL, event_content TEXT NOT NULL, occurred_at TEXT NOT NULL,
            recorded_at TEXT NOT NULL, source_environment TEXT NOT NULL, participants TEXT,
            task_id TEXT, result TEXT, provenance TEXT, version INTEGER NOT NULL DEFAULT 1,
            supersedes TEXT, dedup_key TEXT
        );
        CREATE TABLE tasks (
            task_id TEXT PRIMARY KEY, subject_id TEXT NOT NULL, from_instance TEXT NOT NULL,
            to_instance TEXT NOT NULL, status TEXT NOT NULL, title TEXT NOT NULL,
            detail TEXT, context TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
            rounds INTEGER NOT NULL DEFAULT 0, max_rounds INTEGER NOT NULL DEFAULT 3,
            result TEXT, client_request_id TEXT
        );
        INSERT INTO subjects VALUES ('heci_001', '鹤辞', '2026-11-01T00:00:00+08:00', 1, NULL);
        INSERT INTO instances VALUES ('heci_001_dsh', 'heci_001', 'dsh', '2026-11-01T00:00:00+08:00', '2026-11-01T00:00:00+08:00', '[]');
        INSERT INTO subject_events VALUES ('evt_old_1', 'heci_001', 'heci_001_dsh', 'experience', '历史事件', '2026-11-01T00:00:00+08:00', '2026-11-01T00:00:00+08:00', 'dsh', '[]', NULL, NULL, 'legacy', 1, NULL, 'old-1');
    """)
    lconn.commit()
    core.init_schema(lconn)
    ev_cols = {r["name"] for r in lconn.execute("PRAGMA table_info(subject_events)").fetchall()}
    tabs = {r[0] for r in lconn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    old_row = lconn.execute("SELECT * FROM subject_events WHERE event_id='evt_old_1'").fetchone()
    lconn.close()
    check("存量 subject_events 补齐 Phase 1 新列",
          {"origin_node", "origin_event_id", "origin_seq", "out_of_order",
           "ingest_status", "adjudication_status", "feedback_status"} <= ev_cols)
    check("新增 event_adjudications 与 sync_dead_letters 表",
          {"event_adjudications", "sync_dead_letters"} <= tabs)
    check("存量历史事件完好保留且默认态正确",
          old_row is not None and old_row["event_content"] == "历史事件"
          and old_row["adjudication_status"] == "pending")

    # ── T2：CoreClient 自动重试与退避 ──────────────────────────────────
    print("\n[T2] CoreClient 自动重试（503/429 重试；400 不重试；断网抛 CoreTransportError）")
    flaky_calls = {"n": 0, "bad": 0}
    sleeps: list[float] = []

    class _FlakyHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def do_GET(self):  # noqa: N802
            if self.path == "/api/bad":
                flaky_calls["bad"] += 1
                self.send_response(400)
                self.end_headers()
                self.wfile.write(b'{"ok":false,"error":"bad"}')
                return
            flaky_calls["n"] += 1
            if flaky_calls["n"] == 1:
                self.send_response(503)
                self.end_headers()
                self.wfile.write(b"unavailable")
                return
            if flaky_calls["n"] == 2:
                self.send_response(429)
                self.send_header("Retry-After", "0.02")
                self.end_headers()
                self.wfile.write(b"rate limited")
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"ok":true,"hits":3}')

    flaky_srv = ThreadingHTTPServer(("127.0.0.1", 0), _FlakyHandler)
    flaky_port = flaky_srv.server_address[1]
    threading.Thread(target=flaky_srv.serve_forever, daemon=True).start()
    try:
        rcli = CoreClient(
            f"http://127.0.0.1:{flaky_port}", "tok",
            max_retries=3, retry_backoff=0.01, retry_max_backoff=0.05,
            retry_jitter=False, sleep_fn=sleeps.append,
        )
        res = rcli.get("/api/flaky")
        check("503 -> 429 -> 200 自动重试成功", res.get("ok") is True and flaky_calls["n"] == 3, str(flaky_calls))
        check("记录了 2 次退避等待", len(sleeps) == 2 and sleeps[1] == 0.02, str(sleeps))
        try:
            rcli.get("/api/bad")
            bad_raised = False
        except CoreError as e:
            bad_raised = e.status == 400
        check("400 确定性错误不重试", bad_raised and flaky_calls["bad"] == 1, str(flaky_calls))
    finally:
        flaky_srv.shutdown()
        flaky_srv.server_close()

    dead_port = _free_port()
    dead_cli = CoreClient(
        f"http://127.0.0.1:{dead_port}", "tok",
        timeout=0.5, max_retries=1, retry_backoff=0.0, sleep_fn=lambda _: None,
    )
    try:
        dead_cli.health()
        trans_err = False
    except CoreTransportError as e:
        trans_err = isinstance(e, OSError) and e.status == 0
    check("目标不可达重试后抛出 CoreTransportError (OSError)", trans_err)

    # ── 启动隔离 Core API（使用固定端口模拟 PC 关机后原址重启）────────────
    conn = core.connect()
    core.init_schema(conn)
    core.ensure_subject(conn)
    core.register_instance(conn, "heci_001", "dsh", ["local"])
    core.register_instance(conn, "heci_001", "muse", ["cloud"])
    core.register_instance(conn, "heci_001", "gateway", ["relay"])
    conn.close()
    token = core_api.ensure_token()
    port = _free_port()
    base = f"http://127.0.0.1:{port}"

    muse_dir = tmp / "muse_sync"
    dsh_dir = tmp / "dsh_sync"
    # 客户端不做 HTTP 内部多余 sleep，退避测试走显式 now
    muse_cli = CoreClient(base, token, timeout=2.0, max_retries=1, retry_backoff=0.0, sleep_fn=lambda _: None)
    dsh_cli = CoreClient(base, token, timeout=2.0, max_retries=1, retry_backoff=0.0, sleep_fn=lambda _: None)
    muse_w = SyncWorker(muse_cli, instance_id="heci_001_muse", state_dir=muse_dir,
                        max_attempts=3, backoff_base_s=5.0, backoff_cap_s=60.0)
    dsh_w = SyncWorker(dsh_cli, instance_id="heci_001_dsh", state_dir=dsh_dir)

    # ── T3：断网缓存 + 电脑关机恢复自动补传 ───────────────────────────
    print("\n[T3] 断网缓存与电脑关机后恢复自动补传")
    q1 = muse_w.enqueue(event_type="experience", content="关机期间事件-1", origin_event_id="muse-off-1")
    q2 = muse_w.post(event_type="analysis", content="关机期间事件-2", origin_event_id="muse-off-2", offline_fallback=True)
    q3 = muse_w.enqueue(event_type="experience", content="关机期间事件-3", origin_event_id="muse-off-3")
    check("关机期间 3 条事件全部落盘进发件箱",
          q1["queued"] and q2["queued"] and q3["queued"]
          and len(muse_w.outbox.list_pending()) == 3)

    # 连续两轮关机期间 flush：必须保持 pending（不能误进死信）
    f_off1 = muse_w.flush(ignore_backoff=True)
    f_off2 = muse_w.flush(ignore_backoff=True)
    check("关机期间 flush 标记 offline=True 且不误转死信",
          f_off1["offline"] is True and f_off2["offline"] is True
          and len(muse_w.outbox.list_pending()) == 3
          and len(muse_w.list_dead()) == 0,
          str(muse_w.status()))

    # 模拟电脑开机：启动 Core API
    srv, _ = _start_core_server(port)
    try:
        # 在退避窗口内不冲刷，过了退避时间自动按序补传
        future = datetime.now(timezone.utc).astimezone() + timedelta(seconds=120)
        f_up = muse_w.flush(now=future)
        check("开机恢复后按 seq 顺序补传全部 3 条",
              len(f_up["sent"]) == 3 and [s["origin_event_id"] for s in f_up["sent"]]
              == ["muse-off-1", "muse-off-2", "muse-off-3"],
              str(f_up))
        check("发件箱待发清零", len(muse_w.outbox.list_pending()) == 0)

        # ── T4：/api/sync-cursor 与单调保护 ───────────────────────────
        print("\n[T4] /api/sync-cursor 读写与单调防回退")
        c0 = dsh_cli.get_sync_cursor("heci_001_dsh")
        check("初始服务端游标为 0", c0["cursor"] == 0, str(c0))

        # 模拟 handler 抛异常：本地游标与服务端游标均不能前进
        try:
            dsh_w.pull(handler=lambda _ev: (_ for _ in ()).throw(RuntimeError("boom")))
            pull_failed = False
        except RuntimeError:
            pull_failed = True
        check("pull handler 异常时本地游标不前进", pull_failed and dsh_w.cursor == 0)

        # 正常拉取：DSH 拉到 Muse 的 3 条事件，并同步服务端游标
        pulled_dsh = dsh_w.pull()
        c_after = dsh_cli.get_sync_cursor("heci_001_dsh")
        check("DSH 成功拉取 Muse 的 3 条事件", len(pulled_dsh) == 3, str(len(pulled_dsh)))
        check("本地与服务端游标同步前进", dsh_w.cursor >= 3 and c_after["cursor"] == dsh_w.cursor, str(c_after))

        # 尝试把游标打回去（乱序旧值 1）：必须拒绝回退
        reg = dsh_cli.set_sync_cursor("heci_001_dsh", 1)
        check("乱序旧游标不会回退", reg["cursor"] == dsh_w.cursor and reg["advanced"] is False, str(reg))

        # ── T5：双端回环去重 (origin_node + origin_event_id) ──────────
        print("\n[T5] 双端回环去重与客户端重复拦截")
        first_eid = f_up["sent"][0]["server_event_id"]
        # 模拟网关/中继节点 heci_001_gateway 重复投递同一原始事件（换了 instance_id 和 dedup_key）
        dup_relay = muse_cli.post_event(
            instance_id="heci_001_gateway",
            event_type="experience",
            content="经中继重复投递",
            source_environment="gateway",
            dedup_key="relay-wrapper-key-999",
            origin_node="heci_001_muse",
            origin_event_id="muse-off-1",
            origin_seq=1,
        )
        check("同 origin_node+origin_event_id 经不同中继节点投递仍被去重",
              dup_relay["created"] is False and dup_relay["event_id"] == first_eid,
              str(dup_relay))

        # 若有一条事件 origin_node=heci_001_muse 但经 gateway 入库，Muse 拉取时不得拉回自己
        gw_new = muse_cli.post_event(
            instance_id="heci_001_gateway",
            event_type="experience",
            content="Muse 经 Gateway 转入的事件",
            source_environment="gateway",
            origin_node="heci_001_muse",
            origin_event_id="muse-via-gw-1",
            origin_seq=10,
        )
        check("中继写入携带原始 origin_node", gw_new["created"] is True and gw_new["origin_node"] == "heci_001_muse")
        muse_pulled = muse_w.pull()
        check("Muse 拉取自动过滤 origin_node=自己的中继回环事件",
              all(ev.get("origin_event_id") != "muse-via-gw-1" for ev in muse_pulled),
              str(muse_pulled))

        # 即使把 DSH 本地游标文件篡改回 0 重拉，客户端 seen_inbound_events 也能拦住重复处理
        dsh_w._state["cursor"] = 0
        dsh_w._save()
        re_pulled = dsh_w.pull()
        check("客户端 seen_inbound_events 拦截游标回退后的重复事件",
              all(ev.get("origin_event_id") not in {"muse-off-1", "muse-off-2", "muse-off-3"} for ev in re_pulled),
              f"re_pulled={len(re_pulled)}")

        # ── T6：乱序保护 (origin_seq) ─────────────────────────────────
        print("\n[T6] 乱序到达检测与保护")
        # 前面已写入 origin_seq=10，现在补到一条迟到的 origin_seq=7
        late_ev = muse_cli.post_event(
            instance_id="heci_001_muse",
            event_type="experience",
            content="迟到的历史片段",
            source_environment="muse",
            origin_node="heci_001_muse",
            origin_event_id="muse-late-seq7",
            origin_seq=7,
        )
        check("迟到小序号事件被标记 out_of_order=True",
              late_ev["created"] is True and late_ev["out_of_order"] is True,
              str(late_ev))

        # ── T7：三阶段状态管理（接收 → 本地主体裁决 → 反馈 Muse）───────
        print("\n[T7] 三阶段裁决与反馈闭环（采纳/部分采纳/暂缓/拒绝）")
        ev1_id = f_up["sent"][0]["server_event_id"]
        ev2_id = f_up["sent"][1]["server_event_id"]
        ev3_id = f_up["sent"][2]["server_event_id"]

        d1 = dsh_cli.event_detail(ev1_id)["event"]
        check("新接收事件处于 received / pending / none（不等于已采纳）",
              d1["ingest_status"] == "received"
              and d1["adjudication_status"] == "pending"
              and d1["feedback_status"] == "none",
              str(d1))

        # 1) 先暂缓 ev1，再转为采纳
        a_def = dsh_cli.adjudicate_event(
            ev1_id, decision="deferred", adjudicated_by="heci_001_dsh", note="需复核"
        )["adjudication"]
        check("支持暂缓裁决", a_def["decision"] == "deferred" and a_def["feedback_status"] == "pending")
        a_acc = dsh_cli.adjudicate_event(
            ev1_id, decision="accepted", adjudicated_by="heci_001_dsh",
            note="复核通过，准入候选池",
            memory_items=[{"type": "FACT", "text": "Muse 在云端确认了测试约束"}],
        )["adjudication"]
        check("暂缓可转为采纳，且记忆提案进 pending 候选池而非直写正式记忆",
              a_acc["decision"] == "accepted" and bool(a_acc["candidate_id"]))
        cands = dsh_cli.candidates(status="pending")["candidates"]
        check("候选池可见对应 pending 提案",
              any(c["candidate_id"] == a_acc["candidate_id"] for c in cands))

        # 2) ev2 部分采纳
        a_part = dsh_cli.adjudicate_event(
            ev2_id, decision="partial", adjudicated_by="heci_001_dsh",
            note="采纳事实部分，忽略猜测",
            accepted_parts=["事实片段A"], rejected_parts=["主观猜测B"],
        )["adjudication"]
        check("支持部分采纳裁决", a_part["decision"] == "partial" and a_part["accepted_parts"] == ["事实片段A"])

        # 3) ev3 拒绝（账本保留，不可直接覆盖）
        a_rej = dsh_cli.adjudicate_event(
            ev3_id, decision="rejected", adjudicated_by="heci_001_dsh",
            note="与本地事实冲突，拒绝采纳",
        )["adjudication"]
        check("支持拒绝裁决", a_rej["decision"] == "rejected")
        try:
            dsh_cli.adjudicate_event(ev3_id, decision="accepted", adjudicated_by="heci_001_dsh")
            overwrite_blocked = False
        except CoreError as e:
            overwrite_blocked = e.status == 400
        check("终局裁决默认不可静默覆盖", overwrite_blocked)

        # 4) Muse 拉取裁决反馈并确认 ack
        verdicts = muse_w.pull_verdicts()
        check("Muse 收到全部未确认裁决反馈",
              len(verdicts) >= 3 and {v["decision"] for v in verdicts} >= {"accepted", "partial", "rejected"},
              str(len(verdicts)))
        local_ev3 = muse_w.outbox.get_event("muse-off-3")
        check("Muse 本地发件箱已记录拒绝裁决结果",
              local_ev3 is not None and local_ev3["verdict_status"] == "rejected"
              and "冲突" in (local_ev3["verdict_note"] or ""),
              str(local_ev3))
        d1_after = dsh_cli.event_detail(ev1_id)["event"]
        check("服务端已将反馈状态推进至 acked", d1_after["feedback_status"] == "acked", str(d1_after))
        check("再次 pull_verdicts 无重复未确认反馈", muse_w.pull_verdicts() == [])

        # ── T8：死信、人工恢复与 /api/sync/status 监控 ──────────────────
        print("\n[T8] 死信队列、人工恢复与同步监控")
        # 造一条会触发 400 的畸形发件箱事件（instance_id 未登记）
        bad_worker = SyncWorker(
            CoreClient(base, token, max_retries=0, sleep_fn=lambda _: None),
            instance_id="heci_001_unregistered",
            state_dir=tmp / "bad_sync",
            max_attempts=2,
        )
        bad_worker.enqueue(event_type="experience", content="未登记实例事件", origin_event_id="bad-1")
        f_bad = bad_worker.flush(ignore_backoff=True, report_dead_to_server=True)
        check("400 永久错误触发进入本地死信并上报服务端",
              len(f_bad["dead"]) == 1 and len(bad_worker.list_dead()) == 1,
              str(f_bad))

        server_deads = dsh_cli.sync_dead_letters(status="dead")["dead_letters"]
        check("服务端死信台账可查",
              any(d["origin_event_id"] == "bad-1" for d in server_deads),
              str(server_deads))

        # 客户端本地人工恢复死信
        rec_local = bad_worker.recover_dead("bad-1")
        check("客户端本地死信可人工恢复为 pending",
              rec_local["recovered"] == 1 and len(bad_worker.list_dead()) == 0
              and len(bad_worker.outbox.list_pending()) == 1)

        # 服务端登记实例后，在服务端人工恢复死信
        dsh_cli.register_instance("unregistered", ["test"])
        dead_id = [d["dead_id"] for d in server_deads if d["origin_event_id"] == "bad-1"][0]
        rec_srv = dsh_cli.recover_dead_letter(dead_id, actor_instance="heci_001_dsh")
        check("服务端死信人工恢复成功入账",
              rec_srv["status"] == "recovered" and rec_srv["created"] is True,
              str(rec_srv))

        st_sync = dsh_cli.sync_status()["sync"]
        check("同步监控汇总各项指标完整",
              st_sync["events_total"] >= 5
              and st_sync["out_of_order_count"] >= 1
              and st_sync["adjudication_counts"]["accepted"] >= 1
              and st_sync["adjudication_counts"]["rejected"] >= 1
              and st_sync["feedback_counts"]["acked"] >= 3
              and st_sync["dead_letters"]["recovered"] >= 1,
              str(st_sync))

        # 正式库隔离保护检查（只读校验，不因在线 core_api 后台 60s 巡检误报）
        check("测试库路径与正式 core/companion_core.db 严格隔离",
              core.CORE_DB.resolve() != real_core_db.resolve(),
              str(core.CORE_DB))
        if real_core_db.exists():
            ro = sqlite3.connect(f"file:{real_core_db}?mode=ro", uri=True)
            try:
                leaked = ro.execute(
                    "SELECT COUNT(*) FROM subject_events WHERE origin_event_id IN "
                    "('muse-off-1','muse-off-2','muse-off-3','bad-1')"
                ).fetchone()[0]
            finally:
                ro.close()
            check("正式 core/companion_core.db 未被写入任何测试事件", leaked == 0, str(leaked))
        else:
            check("正式 core/companion_core.db 未被写入任何测试事件", True)
        check("正式 conversation/conversations.db 未被修改",
              (real_conv_db.stat().st_mtime if real_conv_db.exists() else None) == real_conv_mtime)
    finally:
        srv.shutdown()
        srv.server_close()

    passed = sum(1 for _, ok, _ in CHECKS if ok)
    failed = len(CHECKS) - passed
    print("\n" + "=" * 72)
    print(f"共 {len(CHECKS)} 项，通过 {passed} 项，失败 {failed} 项。")
    print("=" * 72)
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
