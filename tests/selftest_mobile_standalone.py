"""手机独立直连模式（方案一）自测：校验 /api/mobile/snapshot（无密钥泄漏）与 /api/mobile/sync-turns 幂等回流。

全隔离临时库 + 临时端口，绝不触碰正式库。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"
ROOT = SRC.parent
sys.path.insert(0, str(SRC))

import companion_core as core
import core_api
import storage
import webui


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="mob_standalone_"))
    tmp_conv = tmp / "conversations.db"
    tmp_core_dir = tmp / "core"
    tmp_core_db = tmp_core_dir / "companion_core.db"

    orig_core_dir = core.CORE_DIR
    orig_core_db = core.CORE_DB
    orig_core_api_tok = core_api.TOKEN_FILE
    orig_webui_tok = webui._TOKEN

    checks: list[tuple[str, bool, str]] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        checks.append((name, bool(ok), detail))

    try:
        storage.redirect_db(tmp_conv)
        core.CORE_DIR = tmp_core_dir
        core.CORE_DB = tmp_core_db
        core_api.TOKEN_FILE = tmp_core_dir / "api-token"
        core_tok = core_api.ensure_token()

        sconn = storage.connect()
        storage.close if hasattr(storage, "close") else None
        sconn.close()

        cconn = core.connect(tmp_core_db)
        core.init_schema(cconn)
        core.ensure_subject(cconn)
        cconn.close()

        # 启动隔离 core_api 与 webui（假定 core_api 代理目标仍为 8770? 不，测试时 patch 8770 端口或直接测本地临时端口）
        # 注意：webui._mobile_sync_turns 固定连 127.0.0.1:8770，所以这里只在测试核心路由前确认 8770 是否在跑，
        # 不撞线上端口，改为在隔离测试中把 urllib.request.urlopen 中 127.0.0.1:8770 重写向临时 core_srv 端口。
        core_srv = ThreadingHTTPServer(("127.0.0.1", 0), core_api.Handler)
        core_port = core_srv.server_address[1]
        threading.Thread(target=core_srv.serve_forever, daemon=True).start()

        tok = "standalone-test-token-32-chars-long-ok"
        webui._TOKEN = tok
        webui._ALLOWED_HOSTS.add("127.0.0.1")
        web_srv = ThreadingHTTPServer(("127.0.0.1", 0), webui.Handler)
        web_port = web_srv.server_address[1]
        threading.Thread(target=web_srv.serve_forever, daemon=True).start()

        # 1) 测试 /api/mobile/snapshot（带鉴权、绝不含 API Key）
        os.environ["LLM_API_KEY"] = "sk-secret-do-not-leak-12345"
        req = urllib.request.Request(
            f"http://127.0.0.1:{web_port}/api/mobile/snapshot",
            headers={"Cookie": f"xiaoman_token={tok}"},
        )
        with urllib.request.urlopen(req, timeout=5) as r:
            snap_raw = r.read().decode("utf-8")
            snap = json.loads(snap_raw)
        check("snapshot 返回 ok=True 且包含人设提示词",
              snap.get("ok") is True and len(snap.get("persona_prompt") or "") > 20)
        check("snapshot 绝不泄露任何 API Key",
              "sk-secret-do-not-leak" not in snap_raw and "api_key" not in snap)

        # 1b) 测试 /api/mobile/pairing（含 LAN + Tailscale + local_token，绝不泄露 LLM_API_KEY）
        preq = urllib.request.Request(
            f"http://127.0.0.1:{web_port}/api/mobile/pairing",
            headers={"Cookie": f"xiaoman_token={tok}"},
        )
        with urllib.request.urlopen(preq, timeout=5) as r:
            pair_raw = r.read().decode("utf-8")
            pair = json.loads(pair_raw)
        pinfo = pair.get("pairing") or {}
        check("pairing 返回 LAN + Tailscale + local_token 且绝不泄露 LLM_API_KEY",
              pair.get("ok") is True and bool(pinfo.get("local_url"))
              and bool(pinfo.get("tailnet_url")) and pinfo.get("local_token") == tok
              and "sk-secret-do-not-leak" not in pair_raw)

        # 2) 测试 /api/mobile/sync-turns（重路由 127.0.0.1:8770 至隔离临时 core_srv）
        real_urlopen = urllib.request.urlopen

        def _routed_urlopen(request, *args, **kwargs):
            if isinstance(request, urllib.request.Request) and ":8770/" in request.full_url:
                new_req = urllib.request.Request(
                    request.full_url.replace(":8770/", f":{core_port}/"),
                    data=request.data,
                    headers=dict(request.header_items()),
                    method=request.get_method(),
                )
                return real_urlopen(new_req, *args, **kwargs)
            return real_urlopen(request, *args, **kwargs)

        webui.urllib.request.urlopen = _routed_urlopen
        # 同时让 webui._core_token 返回临时 core_tok
        orig_core_token_fn = webui.Handler._core_token
        webui.Handler._core_token = lambda self: core_tok

        sync_payload = json.dumps({
            "turns": [{
                "event_id": "mob_1001",
                "occurred_at": "2026-12-04T13:35:00+08:00",
                "user": "电脑关着呢，在外面随便聊聊",
                "assistant": "我在呢，随时说。",
                "model": "deepseek-chat",
                "session_id": "mobile_direct",
            }]
        }).encode("utf-8")
        sreq = urllib.request.Request(
            f"http://127.0.0.1:{web_port}/api/mobile/sync-turns",
            data=sync_payload,
            headers={
                "Cookie": f"xiaoman_token={tok}",
                "Content-Type": "application/json",
                "X-Xiaoman-Request": "1",
            },
            method="POST",
        )
        with real_urlopen(sreq, timeout=5) as r:
            sres = json.loads(r.read().decode("utf-8"))
        check("sync-turns 成功补传 1 条离线直连对话",
              sres.get("ok") is True and sres.get("synced_ids") == ["mob_1001"])

        # 幂等重传验证
        with real_urlopen(sreq, timeout=5) as r:
            sres2 = json.loads(r.read().decode("utf-8"))
        cc = core.connect(tmp_core_db)
        rows = cc.execute("SELECT * FROM subject_events WHERE origin_node='heci_001_phone'").fetchall()
        cc.close()
        check("离线直连对话以 pending_adjudication 落入核心账本且幂等不重复",
              sres2.get("ok") is True and len(rows) == 1
              and rows[0]["adjudication_status"] == "pending"
              and rows[0]["provenance"] == "mobile_direct_llm/pending_adjudication")

        webui.Handler._core_token = orig_core_token_fn
        webui.urllib.request.urlopen = real_urlopen
        web_srv.shutdown()
        web_srv.server_close()
        core_srv.shutdown()
        core_srv.server_close()
    finally:
        core.CORE_DIR = orig_core_dir
        core.CORE_DB = orig_core_db
        core_api.TOKEN_FILE = orig_core_api_tok
        webui._TOKEN = orig_webui_tok

    ok_n = sum(1 for _, ok, _ in checks if ok)
    for name, ok, detail in checks:
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" | {detail}" if detail else ""))
    print(f"总计：{ok_n}/{len(checks)} 通过")
    return 0 if ok_n == len(checks) else 1


if __name__ == "__main__":
    raise SystemExit(main())
