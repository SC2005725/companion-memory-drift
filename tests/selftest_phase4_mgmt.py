"""Phase 4 自测：统一权限安全、多供应商模型路由与熔断、跨节点费用账本与统一任务恢复。

零真 API 花费，零正式库写入（完全在临时目录 + 临时回环端口运行）。
"""
from __future__ import annotations

import json
import os
import socket
import sqlite3
import sys
import tempfile
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import ThreadingHTTPServer
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"
ROOT = SRC.parent
sys.path.insert(0, str(SRC))

CHECKS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    CHECKS.append((name, bool(ok), str(detail)))


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _snapshot_stat(path: Path) -> tuple[bool, int | None, int | None]:
    if not path.exists():
        return (False, None, None)
    st = path.stat()
    return (True, st.st_size, st.st_mtime_ns)


def main() -> int:
    print("=" * 68)
    print("Phase 4 自测 · 权限安全 / 模型路由与熔断 / 统一费用 / 任务恢复")
    print("=" * 68)

    real_core_db = ROOT / "core" / "companion_core.db"
    real_conv_db = ROOT / "conversation" / "conversations.db"
    snap_core_before = _snapshot_stat(real_core_db)
    snap_conv_before = _snapshot_stat(real_conv_db)

    tmp = Path(tempfile.mkdtemp(prefix="heci_phase4_test_"))
    tmp_core_dir = tmp / "core"
    tmp_core_dir.mkdir(parents=True, exist_ok=True)
    tmp_db = tmp_core_dir / "companion_core.db"
    tmp_conv_db = tmp / "conversations.db"
    tmp_ws = tmp / "workspace"
    (tmp_ws / "docs" / "allowed").mkdir(parents=True, exist_ok=True)
    (tmp_ws / "config").mkdir(parents=True, exist_ok=True)
    (tmp_ws / "config" / "settings.json").write_text("{}", encoding="utf-8")

    # 隔离路径，绝不碰正式库与正式工作区
    import paths
    paths.DB_FILE = tmp_conv_db
    paths.LOGS_DIR = tmp / "logs"
    paths.LEDGER_FILE = paths.LOGS_DIR / "ledger.jsonl"
    paths.LOGS_DIR.mkdir(parents=True, exist_ok=True)

    import companion_core as core
    core.CORE_DIR = tmp_core_dir
    core.CORE_DB = tmp_db

    import core_fs
    core_fs.ROOT = tmp_ws

    import core_api
    core_api.ROOT = tmp_ws
    core_api.TOKEN_FILE = tmp_core_dir / "api-token"
    core_api.WEBUI_TOKEN_FILE = tmp / "webui-token"
    admin_token = core_api.ensure_token()

    import model_registry as mr
    from core_client import CoreClient, CoreError
    from llm import MultiProviderLLMClient

    # ------------------------------------------------------------------
    # [P4.1] 存量老库升级兼容性（无数据损坏）
    # ------------------------------------------------------------------
    print("\n[P4.1] 存量老库无损迁移测试...")
    legacy_db = tmp / "legacy.db"
    lconn = sqlite3.connect(legacy_db)
    lconn.row_factory = sqlite3.Row
    lconn.executescript("""
        CREATE TABLE subjects (subject_id TEXT PRIMARY KEY, name TEXT NOT NULL, created_at TEXT NOT NULL, version INTEGER NOT NULL DEFAULT 1, note TEXT);
        CREATE TABLE instances (instance_id TEXT PRIMARY KEY, subject_id TEXT NOT NULL, environment TEXT NOT NULL, started_at TEXT NOT NULL, last_seen_at TEXT NOT NULL, capabilities TEXT);
        CREATE TABLE subject_events (event_id TEXT PRIMARY KEY, subject_id TEXT NOT NULL, instance_id TEXT, event_type TEXT NOT NULL, event_content TEXT NOT NULL, source_environment TEXT NOT NULL, occurred_at TEXT NOT NULL, recorded_at TEXT NOT NULL, participants TEXT, task_id TEXT, result TEXT, provenance TEXT, version INTEGER NOT NULL DEFAULT 1, supersedes TEXT, dedup_key TEXT);
        CREATE TABLE tasks (task_id TEXT PRIMARY KEY, subject_id TEXT NOT NULL, from_instance TEXT NOT NULL, to_instance TEXT NOT NULL, status TEXT NOT NULL, title TEXT NOT NULL, detail TEXT, context TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, rounds INTEGER NOT NULL DEFAULT 0, max_rounds INTEGER NOT NULL DEFAULT 3, result TEXT, client_request_id TEXT);
        CREATE TABLE approvals (approval_id TEXT PRIMARY KEY, subject_id TEXT, instance_id TEXT, action TEXT NOT NULL, target TEXT NOT NULL, risk TEXT NOT NULL DEFAULT 'high', reason TEXT, status TEXT NOT NULL DEFAULT 'pending', created_at TEXT NOT NULL, decided_at TEXT, decided_by TEXT, note TEXT);
        INSERT INTO subjects VALUES ('heci_001', '鹤辞', '2026-01-01T00:00:00+08:00', 1, NULL);
        INSERT INTO tasks VALUES ('task_old1', 'heci_001', 'heci_001_dsh', 'heci_001_muse', 'ACCEPTED', '旧任务', NULL, NULL, '2026-01-01T00:00:00+08:00', '2026-01-01T00:00:00+08:00', 0, 3, NULL, NULL);
    """)
    lconn.commit()
    core.init_schema(lconn)
    old_row = lconn.execute("SELECT * FROM tasks WHERE task_id='task_old1'").fetchone()
    check("存量老任务数据完整保留", old_row is not None and old_row["title"] == "旧任务")
    t_cols = {r["name"] for r in lconn.execute("PRAGMA table_info(tasks)").fetchall()}
    check("tasks 补齐 Phase 4 字段", {"timeout_seconds", "cost_micro_yuan", "model_call_count", "recovery_status"} <= t_cols)
    tbls = {r["name"] for r in lconn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    check("Phase 4 新表就位", {"node_tokens", "task_permissions", "audit_logs", "model_registry", "model_health", "model_usage_ledger"} <= tbls)
    lconn.close()

    # 初始化正式测试主库并启动临时 HTTP API Server
    conn = core.connect()
    core.init_schema(conn)
    core.ensure_subject(conn)
    core.register_instance(conn, "heci_001", "dsh")
    core.register_instance(conn, "heci_001", "muse")
    core.register_instance(conn, "heci_001", "ro")
    core.register_instance(conn, "heci_001", "mobile")
    conn.close()

    port = _free_port()
    httpd = ThreadingHTTPServer(("127.0.0.1", port), core_api.Handler)
    th = threading.Thread(target=httpd.serve_forever, daemon=True)
    th.start()
    base_url = f"http://127.0.0.1:{port}"
    admin_cli = CoreClient(base_url, admin_token, max_retries=0)

    try:
        # ------------------------------------------------------------------
        # [P4.2] 独立节点令牌、身份绑定、最小权限、过期与轮换
        # ------------------------------------------------------------------
        print("\n[P4.2] 独立节点令牌与最小权限 HTTP 联调...")
        # 红线：禁止给 cloud_agent 颁发本地核心权限
        redline_blocked = False
        try:
            admin_cli.issue_token("heci_001_muse", role="cloud_agent", scopes=["events:adjudicate"])
        except CoreError as ce:
            redline_blocked = (ce.status == 400)
        check("红线：禁止给 cloud_agent 授予 events:adjudicate", redline_blocked)

        tok_muse = admin_cli.issue_token("heci_001_muse", role="cloud_agent")["token_info"]
        tok_dsh = admin_cli.issue_token("heci_001_dsh", role="executor")["token_info"]
        tok_ro = admin_cli.issue_token("heci_001_ro", role="readonly")["token_info"]
        tok_mob = admin_cli.issue_token("heci_001_mobile", role="mobile")["token_info"]
        tok_short = admin_cli.issue_token("heci_001_ro", role="readonly", ttl_seconds=1)["token_info"]

        muse_cli = CoreClient(base_url, tok_muse["token"], max_retries=0)
        dsh_cli = CoreClient(base_url, tok_dsh["token"], max_retries=0)
        ro_cli = CoreClient(base_url, tok_ro["token"], max_retries=0)
        mob_cli = CoreClient(base_url, tok_mob["token"], max_retries=0)
        short_cli = CoreClient(base_url, tok_short["token"], max_retries=0)

        who = muse_cli.auth_whoami()["principal"]
        check("whoami 返回绑定的节点身份与角色",
              who["instance_id"] == "heci_001_muse" and who["role"] == "cloud_agent")

        # 伪造身份（Muse 令牌冒充 dsh 发事件）
        spoof_status = 0
        try:
            muse_cli.post_event(
                instance_id="heci_001_dsh", event_type="experience",
                content="冒充事件", source_environment="muse",
            )
        except CoreError as ce:
            spoof_status = ce.status
        check("防身份伪造：Muse 令牌冒充 dsh 写事件被拒 (403)", spoof_status == 403, f"status={spoof_status}")

        # 最小权限：Muse 可以发自己的事件，但绝不能裁决事件
        ev_res = muse_cli.post_event(
            instance_id="heci_001_muse", event_type="experience",
            content="Muse 观测一条事件", source_environment="muse", dedup_key="p4-m1",
        )
        check("Muse 使用自身令牌正常写事件", bool(ev_res.get("ok") and ev_res.get("event_id")))

        adj_denied = 0
        try:
            muse_cli.adjudicate_event(ev_res["event_id"], decision="accepted", adjudicated_by="heci_001_muse")
        except CoreError as ce:
            adj_denied = ce.status
        check("最小权限+红线：Muse 试图裁决事件被拒 (403)", adj_denied == 403, f"status={adj_denied}")

        ro_write_denied = 0
        try:
            ro_cli.post_event(
                instance_id="heci_001_ro", event_type="experience",
                content="只读令牌企图写入", source_environment="ro",
            )
        except CoreError as ce:
            ro_write_denied = ce.status
        check("最小权限：readonly 令牌写事件被拒 (403)", ro_write_denied == 403, f"status={ro_write_denied}")
        check("readonly 令牌可读状态 (200)", bool(ro_cli.state().get("ok")))

        # 本地主体裁决成功
        adj_ok = admin_cli.adjudicate_event(ev_res["event_id"], decision="accepted", adjudicated_by="heci_001_dsh")
        check("本地主体裁决事件成功", adj_ok["adjudication"]["decision"] == "accepted")

        # 令牌过期与轮换
        time.sleep(1.2)
        exp_status = 0
        try:
            short_cli.auth_whoami()
        except CoreError as ce:
            exp_status = ce.status
        check("令牌过期自动失效 (401)", exp_status == 401, f"status={exp_status}")

        rot = admin_cli.rotate_token(tok_muse["token_id"], grace_seconds=0)["token_info"]
        old_after_rot = 0
        try:
            muse_cli.auth_whoami()
        except CoreError as ce:
            old_after_rot = ce.status
        muse_cli_new = CoreClient(base_url, rot["token"], max_retries=0)
        check("令牌轮换后旧令牌立即失效 (401) 且新令牌可用 (200)",
              old_after_rot == 401 and muse_cli_new.auth_whoami()["ok"] is True)

        # ------------------------------------------------------------------
        # [P4.3] 任务级授权 + 审批路由 + 审计日志
        # ------------------------------------------------------------------
        print("\n[P4.3] 任务级授权、高危审批路由与审计日志...")
        tk = admin_cli.create_task(
            from_instance="heci_001_dsh", to_instance="heci_001_muse",
            title="修改允许目录文件", risk="medium", timeout_seconds=120,
            max_model_calls=4, assigned_scopes=["fs:write"],
        )
        tid = tk["task_id"]
        # 授权给 dsh 执行器写 docs/allowed/*
        admin_cli.grant_task_permission(
            tid, target_instance="heci_001_dsh",
            allowed_actions=["write"], allowed_paths=["docs/allowed/*"],
            allowed_scopes=["fs:write"], ttl_seconds=3600,
        )
        l_ok = dsh_cli.lease("docs/allowed/note.md", "heci_001_dsh")
        w_ok = dsh_cli.post("/api/fs/write", {
            "path": "docs/allowed/note.md", "content": "phase4 ok",
            "instance_id": "heci_001_dsh", "lease_epoch": l_ok["epoch"], "task_id": tid,
        })
        check("任务级授权范围内的写操作成功", bool(w_ok.get("ok")))

        l_bad = dsh_cli.lease("docs/forbidden.md", "heci_001_dsh")
        tp_denied = 0
        try:
            dsh_cli.post("/api/fs/write", {
                "path": "docs/forbidden.md", "content": "should block",
                "instance_id": "heci_001_dsh", "lease_epoch": l_bad["epoch"], "task_id": tid,
            })
        except CoreError as ce:
            tp_denied = ce.status
        check("越权路径写操作被任务级授权拦截 (403)", tp_denied == 403, f"status={tp_denied}")

        # 高危操作自动开审批单并路由至 boss-phone，由 mobile 令牌批准后执行
        l_cfg = dsh_cli.lease("config/settings.json", "heci_001_dsh")
        apv_status = 0
        try:
            dsh_cli.post("/api/fs/write", {
                "path": "config/settings.json", "content": "{\"ok\":true}",
                "instance_id": "heci_001_dsh", "lease_epoch": l_cfg["epoch"],
            })
        except CoreError as ce:
            apv_status = ce.status
        apvs = mob_cli.get("/api/approvals/list?status=pending")["approvals"]
        check("高危写配置触发待审批单 (403) 并路由到 boss-phone",
              apv_status == 403 and any(a["route_to"] == "boss-phone" for a in apvs))
        apv_id = apvs[0]["approval_id"]
        # Muse 不能批准高危审批单
        muse_apv_denied = 0
        try:
            muse_cli_new.post("/api/approvals/decide", {"approval_id": apv_id, "decision": "approve"})
        except CoreError as ce:
            muse_apv_denied = ce.status
        check("Muse 无权裁决高危审批单 (403)", muse_apv_denied == 403)
        dec = mob_cli.post("/api/approvals/decide", {"approval_id": apv_id, "decision": "approve"})
        check("mobile 令牌批准高危审批单成功且记录 decided_by",
              dec["approval"]["status"] == "approved" and dec["approval"]["decided_by"] == "heci_001_mobile")

        audits = admin_cli.audit_logs(limit=100)["logs"]
        actions_seen = {a["action"] for a in audits}
        check("审计日志完整记录认证拒绝/越权/轮换/写/审批",
              {"auth.spoof_rejected", "auth.scope_denied", "task_perm.denied", "token.rotate", "approval.decide"} <= actions_seen,
              str(sorted(actions_seen)))

        # ------------------------------------------------------------------
        # [P4.4] 多供应商模型注册、降级、健康检查与熔断器
        # ------------------------------------------------------------------
        print("\n[P4.4] 多供应商模型路由、降级、健康检查与异常熔断...")
        admin_cli.register_model(
            "local-qwen", provider="ollama", kind="local", model_name="qwen2.5:7b",
            base_url="http://127.0.0.1:11434/v1", purposes=["doctor", "classify"],
            priority=5,
        )
        admin_cli.register_model(
            "bad-cloud", provider="provider-a", kind="cloud", model_name="unstable-a",
            base_url="http://127.0.0.1:1/v1", api_key_env="DUMMY_A", purposes=["chat"],
            fallback_models=["good-cloud"], priority=10,
            pricing={"cache_hit": 0.1, "input": 5.0, "output": 15.0},
        )
        admin_cli.register_model(
            "good-cloud", provider="deepseek", kind="cloud", model_name="deepseek-flash",
            base_url="https://api.deepseek.com", api_key_env="LLM_API_KEY", purposes=["chat"],
            priority=20, pricing={"cache_hit": 0.04, "input": 2.0, "output": 8.0},
        )
        admin_cli.register_model(
            "muse-managed", provider="muse-runtime", kind="muse", model_name="muse-agent-model",
            purposes=["external"], priority=30,
        )

        rt_doc = admin_cli.route_model(purpose="doctor", prefer_kind="local")
        check("按用途与本地偏好选中零成本本地模型", rt_doc["selected"]["model_id"] == "local-qwen")

        mp_client = MultiProviderLLMClient()
        spec_obj = type("S", (), {"base_url": "http://127.0.0.1:11434/v1", "api_key_env": "", "kind": "local", "model_name": "qwen2.5:7b", "model_id": "local-qwen"})()
        cli_local = mp_client.client_for(spec_obj)
        check("MultiProviderLLMClient 支持本地端点免云端密钥装配", cli_local.model == "qwen2.5:7b")

        c = core.connect()
        try:
            # 1) 本地模型零花费执行
            loc_run = mr.execute_with_fallback(
                c, purpose="doctor", prefer_kind="local", node_id="heci_001_dsh",
                call_fn=lambda sp: {"text": "ok", "prompt_tokens": 500, "completion_tokens": 100},
            )
            check("本地模型记账 cost=0 且 status=zero_local",
                  loc_run["usage"]["cost_micro_yuan"] == 0 and loc_run["usage"]["cost_status"] == "zero_local")

            # 2) 主模型失败自动降级到备用模型
            def flaky_call(sp):
                if sp.model_id == "bad-cloud":
                    raise RuntimeError("upstream 503")
                return {"text": "fallback ok", "prompt_tokens": 1000, "completion_tokens": 200}

            fb_run = mr.execute_with_fallback(
                c, purpose="chat", node_id="heci_001_dsh", task_id=tid,
                call_fn=flaky_call, failure_threshold=2, cooldown_seconds=120,
            )
            check("主模型失败自动降级至备用模型并成功",
                  fb_run["fallback_used"] is True and fb_run["model_id"] == "good-cloud" and fb_run["attempts"] == 2)

            # 第 2 次触发 bad-cloud 失败 -> 达到 failure_threshold=2，打开熔断器
            mr.execute_with_fallback(
                c, purpose="chat", node_id="heci_001_dsh", task_id=tid,
                call_fn=flaky_call, failure_threshold=2, cooldown_seconds=120,
            )
            sel_after = mr.select_model(c, purpose="chat")
            check("连续失败达到阈值后打开熔断并自动跳过异常模型",
                  sel_after["selected"]["model_id"] == "good-cloud"
                  and any(s["model_id"] == "bad-cloud" and s["reason"] == "circuit_open" for s in sel_after["skipped"]))

            # 3) 单任务调用限制触发任务熔断（max_model_calls=2，前面 task_id=tid 已累计 2 次有效/记录调用，注意 bad-cloud 也记了错误调用 -> total calls>=2）
            task_blocked = False
            try:
                mr.execute_with_fallback(
                    c, purpose="chat", node_id="heci_001_dsh", task_id=tid,
                    call_fn=lambda sp: {"text": "3rd", "prompt_tokens": 10, "completion_tokens": 10},
                )
            except mr.BudgetBlockedError:
                task_blocked = True
            check("单任务调用超出 max_model_calls 触发任务熔断拦截", task_blocked)

            # 4) 健康检查更新 model_health
            hc = mr.check_model_health(c, "local-qwen", probe_fn=lambda sp: (True, "local_ok"))
            check("模型健康检查更新状态为 healthy", hc["ok"] and hc["health"]["status"] == "healthy")
        finally:
            c.close()

        # ------------------------------------------------------------------
        # [P4.5] 跨节点统一费用账本（含诚实统计 unavailable）与 30 元闸门
        # ------------------------------------------------------------------
        print("\n[P4.5] 跨节点统一费用、Muse unavailable 诚实口径与 30 元本地闸门...")
        # Muse 上报一条无法获取真实费用的调用
        rep = muse_cli_new.report_cost(
            instance_id="heci_001_muse", model_id="muse-managed",
            provider="muse-runtime", model_kind="muse",
            prompt_tokens=800, completion_tokens=300, cost_status="unavailable",
        )
        check("Muse 无法统计费用时严禁伪造为 0 元精确费用",
              rep["record"]["cost_micro_yuan"] is None and rep["record"]["cost_status"] == "unavailable")

        cost_sum = admin_cli.costs_summary()["costs"]
        check("统一费用视图明确区分 local/cloud/muse 与 unavailable_calls",
              cost_sum["global"]["unavailable_calls"] == 3
              and cost_sum["global"]["exact_micro_yuan"] == 0
              and cost_sum["by_kind"]["local"]["calls"] >= 1
              and cost_sum["by_kind"]["cloud"]["calls"] >= 2
              and cost_sum["by_kind"]["muse"]["unavailable_calls"] == 1,
              str(cost_sum["global"]))

        # 验证保留 30 元/月本地硬闸门
        c = core.connect()
        try:
            v_block, _ = core.global_budget_verdict(
                c, purpose="consolidate", local_chat_micro_yuan=30_500_000, local_monthly_limit_yuan=30.0
            )
            v_chat, _ = core.global_budget_verdict(
                c, purpose="chat", local_chat_micro_yuan=30_500_000, local_monthly_limit_yuan=30.0
            )
            check("保留本地 30 元/月硬闸门（非必要用途拦截、chat 豁免）",
                  v_block == "local_block" and v_chat == "ok")
        finally:
            c.close()

        # ------------------------------------------------------------------
        # [P4.6] 统一任务超时扫描、失败恢复与完整日志成本视图
        # ------------------------------------------------------------------
        print("\n[P4.6] 任务超时扫描、恢复策略与任务详情视图...")
        t_exp = admin_cli.create_task(
            from_instance="heci_001_dsh", to_instance="heci_001_muse",
            title="超时测试任务", timeout_seconds=1,
        )["task_id"]
        c = core.connect()
        try:
            past = (datetime.now(timezone.utc).astimezone() - timedelta(seconds=30)).isoformat()
            c.execute("UPDATE tasks SET deadline_at=? WHERE task_id=?", (past, t_exp))
            c.commit()
        finally:
            c.close()
        sw = admin_cli.post("/api/tasks/sweep-timeouts", {})
        check("超时巡检自动将过期任务标为 FAILED (timed_out)", t_exp in sw["timed_out"])

        rec = admin_cli.recover_task(t_exp, strategy="reassign", to_instance="heci_001_dsh", timeout_seconds=300)
        check("任务失败后通过 reassign 恢复为 SENT 并累计 retry_count",
              rec["status"] == "SENT" and rec["to_instance"] == "heci_001_dsh" and rec["retry_count"] == 1)

        t_logs = admin_cli.task_logs(tid)
        ov = admin_cli.tasks_overview()["overview"]
        check("统一任务详情视图聚合历史、权限、模型费用与审计记录",
              len(t_logs["model_usage"]) >= 1 and len(t_logs["permissions"]) >= 1 and ov["total_tasks"] >= 2)

    finally:
        httpd.shutdown()
        httpd.server_close()

    snap_core_after = _snapshot_stat(real_core_db)
    snap_conv_after = _snapshot_stat(real_conv_db)
    check("正式核心库零写入零污染", snap_core_before == snap_core_after)
    check("正式对话库零写入零污染", snap_conv_before == snap_conv_after)

    passed = sum(1 for _, ok, _ in CHECKS if ok)
    total = len(CHECKS)
    print("\n" + "-" * 68)
    for name, ok, detail in CHECKS:
        mark = "PASS" if ok else "FAIL"
        extra = f" | {detail}" if detail else ""
        print(f"  [{mark}] {name}{extra}")
    print("-" * 68)
    print(f"总计：{passed}/{total} 通过")
    return 0 if passed == total else 1


if __name__ == "__main__":
    raise SystemExit(main())
