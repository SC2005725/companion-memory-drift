"""前后端与安卓端跨端契约自测（全隔离临时库 + 临时端口）。

校验 WebUI（webui.html / webui.css / webui.js）、桌面后端（webui.py + core_api.py）
与 Android 端（NodeSetupController / DirectChatController / MainActivity / NodeConfigManager）
之间约定的静态资源路由、JSON 字段契约与密钥红线，避免后端单测全绿但客户端静默脱节。
"""
from __future__ import annotations

import http.client
import io
import json
import sys
import tempfile
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path

if hasattr(sys.stdout, "buffer"):
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
ANDROID_JAVA = ROOT / "android" / "app" / "src" / "main" / "java" / "ai" / "gongsheng" / "companion"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

import companion_core as core  # noqa: E402
import core_api  # noqa: E402
import storage  # noqa: E402
import webui  # noqa: E402

CHECKS: list[tuple[str, bool, str]] = []
TOKEN = "C" * 44


def check(name: str, ok: bool, detail: str = "") -> None:
    CHECKS.append((name, bool(ok), detail))
    if not ok:
        print(f"  [失败] {name} :: {detail}")


def _req(port: int, method: str, path: str, *, headers: dict | None = None, body: bytes | None = None) -> tuple[int, dict, bytes]:
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        c.request(method, path, body=body, headers=headers or {})
        r = c.getresponse()
        return r.status, dict(r.getheaders()), r.read()
    finally:
        c.close()


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="contract_test_"))
    orig_core_dir = core.CORE_DIR
    orig_core_db = core.CORE_DB
    orig_core_token = core_api.TOKEN_FILE
    orig_web_token = webui._TOKEN

    core.CORE_DIR = tmp / "core"
    core.CORE_DB = core.CORE_DIR / "companion_core.db"
    core_api.TOKEN_FILE = core.CORE_DIR / "api-token"
    storage.redirect_db(tmp / "conversations.db")

    c = core.connect()
    core.init_schema(c)
    core.ensure_subject(c)
    core.register_instance(c, "heci_001", "dsh", ["local"])
    c.close()
    core_api.ensure_token()

    core_srv = ThreadingHTTPServer(("127.0.0.1", 0), core_api.Handler)
    core_port = core_srv.server_address[1]
    threading.Thread(target=core_srv.serve_forever, daemon=True).start()

    webui._TOKEN = TOKEN
    web_srv = ThreadingHTTPServer(("127.0.0.1", 0), webui.Handler)
    web_port = web_srv.server_address[1]
    threading.Thread(target=web_srv.serve_forever, daemon=True).start()

    try:
        hdr = {
            "Host": f"127.0.0.1:{web_port}",
            "Cookie": f"xiaoman_token={TOKEN}",
        }
        # 1. WebUI HTML / CSS / JS 拆分静态资产契约
        code, _, html_b = _req(web_port, "GET", "/", headers=hdr)
        html = html_b.decode("utf-8", "replace")
        check("GET / 返回 200 并引用拆分后的 webui.css / webui.js",
              code == 200 and 'href="/webui.css"' in html and 'src="/webui.js"' in html,
              f"status={code}")

        code_css, hdr_css, css_b = _req(web_port, "GET", "/webui.css", headers=hdr)
        css_txt = css_b.decode("utf-8", "replace")
        check("GET /webui.css 带令牌返回 200 且含动画定义与 nosniff",
              code_css == 200 and "@keyframes pageIn" in css_txt
              and hdr_css.get("X-Content-Type-Options") == "nosniff",
              f"status={code_css}")

        code_js, hdr_js, js_b = _req(web_port, "GET", "/webui.js", headers=hdr)
        js_txt = js_b.decode("utf-8", "replace")
        check("GET /webui.js 带令牌返回 200 且含 esc() 与 X-Xiaoman-Request",
              code_js == 200 and "function esc(" in js_txt and "'X-Xiaoman-Request':'1'" in js_txt
              and hdr_js.get("X-Content-Type-Options") == "nosniff",
              f"status={code_js}")

        code_ass_js, _, ass_js_b = _req(web_port, "GET", "/webui_assessment.js", headers=hdr)
        check("GET /webui_assessment.js 与毛玻璃顶栏改版契约通过",
              code_ass_js == 200 and "initAssessmentPage" in ass_js_b.decode("utf-8", "replace")
              and ".namepill{" not in css_txt and "backdrop-filter:blur(18px)" in css_txt,
              f"status={code_ass_js}")

        code_ass, _, ass_b = _req(web_port, "GET", "/api/assessment/session", headers=hdr)
        ass_d = json.loads(ass_b.decode("utf-8"))
        check("GET /api/assessment/session 返回三档测评结构",
              code_ass == 200 and ass_d.get("ok") is True and {"quick", "standard", "v2_deep"}.issubset((ass_d.get("tiers") or {}).keys()),
              ass_b.decode("utf-8", "replace")[:120])

        code_nc, _, nc_b = _req(web_port, "GET", "/api/notify/config", headers=hdr)
        nc_d = json.loads(nc_b.decode("utf-8"))
        check("GET /api/notify/config 返回微信通知策略",
              code_nc == 200 and nc_d.get("ok") is True and "delivery_mode" in (nc_d.get("config") or {}),
              nc_b.decode("utf-8", "replace")[:120])

        # 2. /api/mobile/pairing 与 NodeSetupController.java 字段契约
        code_pair, _, pair_b = _req(web_port, "GET", "/api/mobile/pairing", headers=hdr)
        pair_data = json.loads(pair_b.decode("utf-8"))
        pair_obj = pair_data.get("pairing") or {}
        req_pair_keys = {"local_url", "tailnet_url", "local_token", "push_topic", "llm_base_url", "llm_model"}
        check("/api/mobile/pairing 返回完整配对字段且绝不含 api_key",
              code_pair == 200 and pair_data.get("ok") is True
              and req_pair_keys.issubset(pair_obj.keys())
              and "api_key" not in pair_b.decode("utf-8").lower()
              and "198.18." not in str(pair_obj.get("local_url", "")),
              str(sorted(pair_obj.keys())))

        # 3. /api/mobile/snapshot 与 MainActivity.java 字段契约
        code_snap, _, snap_b = _req(web_port, "GET", "/api/mobile/snapshot", headers=hdr)
        snap_data = json.loads(snap_b.decode("utf-8"))
        req_snap_keys = {"ok", "persona_prompt", "persona_name", "model", "base_url", "memory_highlights"}
        check("/api/mobile/snapshot 返回完整快照字段且不含 sk- 密钥",
              code_snap == 200 and req_snap_keys.issubset(snap_data.keys())
              and "sk-" not in snap_b.decode("utf-8"),
              str(sorted(snap_data.keys())))

        # 4. /api/mobile/sync-turns 契约（路由至临时隔离 core_api，不碰正式 :8770）
        sync_hdr = {
            **hdr,
            "Content-Type": "application/json",
            "X-Xiaoman-Request": "1",
        }
        payload = json.dumps({
            "turns": [{
                "event_id": "contract-evt-1",
                "occurred_at": "2026-12-04T14:00:00+08:00",
                "user": "契约测试问题",
                "assistant": "契约测试回复",
                "session_id": "mobile-direct",
            }]
        }).encode("utf-8")
        core_tok = core_api.ensure_token()
        orig_urlopen = webui.urllib.request.urlopen
        orig_core_token_fn = webui.Handler._core_token

        def _routed_urlopen(request, *args, **kwargs):
            if hasattr(request, "full_url") and ":8770/" in request.full_url:
                new_req = webui.urllib.request.Request(
                    request.full_url.replace(":8770/", f":{core_port}/"),
                    data=request.data,
                    headers=dict(request.header_items()),
                    method=request.get_method(),
                )
                return orig_urlopen(new_req, *args, **kwargs)
            return orig_urlopen(request, *args, **kwargs)

        webui.urllib.request.urlopen = _routed_urlopen
        webui.Handler._core_token = lambda self: core_tok
        try:
            code_sync, _, sync_b = _req(web_port, "POST", "/api/mobile/sync-turns", headers=sync_hdr, body=payload)
        finally:
            webui.urllib.request.urlopen = orig_urlopen
            webui.Handler._core_token = orig_core_token_fn
        sync_data = json.loads(sync_b.decode("utf-8"))
        check("/api/mobile/sync-turns 返回 synced_ids 且回落核心库",
              code_sync == 200 and sync_data.get("ok") is True
              and "contract-evt-1" in (sync_data.get("synced_ids") or []),
              sync_b.decode("utf-8", "replace"))

        # 5. Android 源码结构与接口契约对齐检查
        java_files = {
            name: (ANDROID_JAVA / name).read_text(encoding="utf-8")
            for name in (
                "MainActivity.java", "DirectChatController.java",
                "NodeSetupController.java", "NodeConfigManager.java",
                "UnifiedNodeTransport.java",
            )
        }
        check("Android 统一外壳 / UnifiedNodeTransport / 设置页节点控制契约通过",
              all(k in java_files["NodeSetupController.java"] for k in ("local_url", "tailnet_url", "local_token", "push_topic"))
              and "HeciNativeBridge" in java_files["MainActivity.java"]
              and "openUnifiedWebShell" in java_files["MainActivity.java"]
              and "/api/mobile/snapshot" in java_files["MainActivity.java"]
              and "/api/mobile/sync-turns" in java_files["MainActivity.java"]
              and "sk-" not in "".join(java_files.values()),
              "android java contracts verified")

        # 6. 节点控制已并入设置页，抽屉保持简洁，Web 聊天支持 SSE 流式与回退
        check("节点控制合并至设置页且 WebUI 支持 /api/chat/stream 流式对话",
              "native-node-card" in js_txt
              and "native-drawer-box" not in html
              and "renderNativeNodeCard" in js_txt
              and "__syncNativeNodeUi" in js_txt
              and "/api/chat/stream" in js_txt,
              "webui setup node card & stream verified")
    finally:
        web_srv.shutdown()
        web_srv.server_close()
        core_srv.shutdown()
        core_srv.server_close()
        core.CORE_DIR = orig_core_dir
        core.CORE_DB = orig_core_db
        core_api.TOKEN_FILE = orig_core_token
        webui._TOKEN = orig_web_token
        storage.redirect_db(None)

    failed = [n for n, ok, _ in CHECKS if not ok]
    for n, ok, d in CHECKS:
        print(f"  [{'PASS' if ok else 'FAIL'}] {n}" + (f" | {d}" if not ok and d else ""))
    print(f"契约自测：{len(CHECKS) - len(failed)}/{len(CHECKS)} 通过")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
