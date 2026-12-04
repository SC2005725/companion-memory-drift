"""Phase 3 验收自测：手机端多节点改造与后端会话持久化/统一时间线/审批链路（全隔离，绝不碰正式库与线上端口）。

运行：python src\\selftest_phase3_mobile.py
"""
from __future__ import annotations

import io
import json
import sqlite3
import sys
import tempfile
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path
_SRC_DIR = Path(__file__).resolve().parents[1] / "src"
if str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))
from unittest import mock

if hasattr(sys.stdout, "buffer"):
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

import companion_core as core
import dispatcher
import storage
import webui

CHECKS: list[tuple[str, bool, str]] = []


def check(name: str, good: bool, detail: str = "") -> None:
    CHECKS.append((name, bool(good), detail))
    if not good:
        print(f"  [失败] {name} :: {detail}")


def main() -> int:
    root = Path(__file__).resolve().parent.parent
    real_core_db = root / "core" / "companion_core.db"
    real_conv_db = root / "conversation" / "conversations.db"
    real_conv_mtime = real_conv_db.stat().st_mtime if real_conv_db.exists() else None

    tmp = Path(tempfile.mkdtemp(prefix="phase3_mob_"))
    tmp_conv_db = tmp / "conversations.db"
    tmp_core_dir = tmp / "core"
    tmp_core_db = tmp_core_dir / "companion_core.db"

    orig_core_dir = core.CORE_DIR
    orig_core_db = core.CORE_DB
    orig_token = webui._TOKEN
    orig_session = webui._state["session_id"]

    print("=" * 72)
    print("Phase 3 · 手机端多节点改造与统一时间线 专项自测（全隔离）")
    print("=" * 72)

    try:
        storage.redirect_db(tmp_conv_db)
        core.CORE_DIR = tmp_core_dir
        core.CORE_DB = tmp_core_db

        # 初始化隔离对话库与核心库
        sconn = storage.connect()
        storage.save_turn(
            sconn,
            session_id="sess_phase3_demo",
            seq=1,
            user_text="本地电脑上聊的第一句",
            assistant_text="本地鹤辞回复第一句",
            model="test-model",
            persona_name="鹤辞",
            persona_sha256="test-sha",
        )
        storage.set_kv(sconn, "webui_last_session_id", "sess_phase3_demo")
        sconn.close()

        cconn = core.connect(tmp_core_db)
        core.init_schema(cconn)
        core.ensure_subject(cconn)
        core.register_instance(cconn, "heci_001", "dsh", ["local"])
        core.register_instance(cconn, "heci_001", "muse", ["cloud"])
        eid, _ = core.append_event(
            cconn,
            instance_id="heci_001_muse",
            event_type="muse_summary",
            content="【Muse 纪要（非原始聊天记录）】云端同步了一段讨论",
            source_environment="muse",
            origin_node="heci_001_muse",
            origin_event_id="p3-muse-1",
        )
        core.adjudicate_event(
            cconn, eid, decision="accepted",
            adjudicated_by="heci_001_dsh", note="本地已采纳",
        )
        cconn.close()

        # 启动隔离 webui HTTP 服务
        tok = "phase3-test-token-at-least-32-chars-long"
        webui._TOKEN = tok
        webui._ALLOWED_HOSTS.add("127.0.0.1")
        webui._state["session_id"] = None  # 模拟 webui 刚重启，内存 session_id 为空

        srv = ThreadingHTTPServer(("127.0.0.1", 0), webui.Handler)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{port}"

        import urllib.request

        # ── T1：后端重启后历史不丢失 + 统一时间线带六大字段 ─────────────
        print("\n[T1] 后端重启后 /api/history 会话恢复与统一时间线")
        req = urllib.request.Request(
            base + "/api/history",
            headers={"Cookie": f"xiaoman_token={tok}"},
        )
        with urllib.request.urlopen(req, timeout=5) as r:
            hist = json.loads(r.read().decode("utf-8"))
        check("重启后从 kv_state 恢复原 session_id",
              hist.get("ok") is True and hist.get("session_id") == "sess_phase3_demo",
              str(hist.get("session_id")))
        check("turns 返回本地历史轮次",
              len(hist.get("turns") or []) == 1 and hist["turns"][0]["user"] == "本地电脑上聊的第一句")
        tl = hist.get("timeline") or []
        req_fields = {"source_node", "session_id", "event_id", "occurred_at", "record_type", "sync_status"}
        check("统一时间线含本地与 Muse 两条记录且保留完整 6 字段",
              len(tl) == 2
              and {x["source_node"] for x in tl} == {"heci_001_dsh", "heci_001_muse"}
              and all(req_fields <= set(x.keys()) for x in tl),
              str(tl))
        muse_item = [x for x in tl if x["source_node"] == "heci_001_muse"][0]
        check("Muse 记录保留裁决状态与类型（不混淆来源）",
              muse_item["record_type"] == "muse_summary" and muse_item["sync_status"] == "accepted")

        # ── T2：/api/approvals/decide 保留 boss-phone 来源 ────────────
        print("\n[T2] /api/approvals/decide 保留手机审批来源 decided_by=boss-phone")
        captured_payloads: list[dict] = []

        class _FakeResp:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return b'{"ok":true,"approval":{"approval_id":"apv_123","status":"approved"}}'

        def _fake_urlopen(r_obj, timeout=8):
            captured_payloads.append(json.loads(r_obj.data.decode("utf-8")))
            return _FakeResp()

        with mock.patch("urllib.request.urlopen", side_effect=_fake_urlopen):
            apv_req = urllib.request.Request(
                base + "/api/approvals/decide",
                data=json.dumps({
                    "approval_id": "apv_123",
                    "decision": "approve",
                    "decided_by": "boss-phone",
                }).encode("utf-8"),
                headers={
                    "Cookie": f"xiaoman_token={tok}",
                    "X-Xiaoman-Request": "1",
                    "Content-Type": "application/json",
                },
                method="POST",
            )
            with urllib.request.urlopen(apv_req, timeout=5) as resp:
                apv_out = json.loads(resp.read().decode("utf-8"))
        check("webui 代理审批保留 decided_by=boss-phone",
              apv_out.get("ok") is True and len(captured_payloads) == 1
              and captured_payloads[0].get("decided_by") == "boss-phone",
              str(captured_payloads))

        srv.shutdown()
        srv.server_close()

        # ── T3：dispatcher 审批 effect 带 actions 按钮载荷 ────────────
        print("\n[T3] dispatcher 审批推送携带 actions 按钮")
        sent_ntfy: list[dict] = []
        with mock.patch("heartbeat.ntfy_topic_from_env", return_value="dummy-topic"), \
             mock.patch("heartbeat.deliver_to_ntfy",
                        side_effect=lambda topic, msg, actions=None: sent_ntfy.append(
                            {"topic": topic, "msg": msg, "actions": actions}) or True):
            dispatcher._handle_ntfy_push({"text": "⏸ 待批准 apv_abc123", "approval_id": "apv_abc123"})
        check("审批 effect 自动附加批准/拒绝 actions 数组",
              len(sent_ntfy) == 1 and isinstance(sent_ntfy[0]["actions"], list)
              and len(sent_ntfy[0]["actions"]) == 2
              and sent_ntfy[0]["actions"][0]["extras"]["approval_id"] == "apv_abc123",
              str(sent_ntfy))

        # ── T4：Android 源码静态契约与安全修复校验 ────────────────────
        print("\n[T4] Android 源码契约与真机修复校验")
        java_dir = root / "android" / "app" / "src" / "main" / "java" / "ai" / "gongsheng" / "companion"
        apv_java = (java_dir / "ApprovalReceiver.java").read_text(encoding="utf-8")
        ntfy_java = (java_dir / "NtfyService.java").read_text(encoding="utf-8")
        hist_java = (java_dir / "MobileHistoryStore.java").read_text(encoding="utf-8")
        main_java = (java_dir / "MainActivity.java").read_text(encoding="utf-8")
        node_java = (java_dir / "NodeConfigManager.java").read_text(encoding="utf-8")

        check("ApprovalReceiver 使用标准 JSONObject.optBoolean 解析 ok（不再字符串硬匹配）",
              'resp.contains' not in apv_java and 'optBoolean("ok"' in apv_java)
        check("NtfyService 修复动作按钮 PendingIntent 唯一 action、null Icon 与正则兜底",
              'setAction(' in ntfy_java and '(Icon) null' in ntfy_java and 'APV_PATTERN' in ntfy_java)
        check("MobileHistoryStore 保留全部 6 个来源时间线字段",
              all(col in hist_java for col in (
                  "source_node", "session_id", "event_id", "occurred_at", "record_type", "sync_status")))
        check("MainActivity 与 NodeConfigManager 实现双节点优选、手动切换与状态显示",
              "resolveBestNode" in node_java and "showNodeSwitchDialog" in main_java
              and "showTimelinePanel" in main_java)

        # 正式库隔离保护
        check("正式 conversation/conversations.db 未被修改",
              (real_conv_db.stat().st_mtime if real_conv_db.exists() else None) == real_conv_mtime)
        check("测试库路径独立于正式 core/companion_core.db",
              tmp_core_db.resolve() != real_core_db.resolve())
    finally:
        core.CORE_DIR = orig_core_dir
        core.CORE_DB = orig_core_db
        webui._TOKEN = orig_token
        webui._state["session_id"] = orig_session

    passed = sum(1 for _, ok, _ in CHECKS if ok)
    failed = len(CHECKS) - passed
    print("\n" + "=" * 72)
    print(f"共 {len(CHECKS)} 项，通过 {passed} 项，失败 {failed} 项。")
    print("=" * 72)
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
