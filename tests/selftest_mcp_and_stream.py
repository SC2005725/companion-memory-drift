"""MCP 双向协议 + SSE 流式对话端到端自测（全隔离临时目录，零碰正式库与零真实 LLM 调用）。"""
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
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

import chat  # noqa: E402
import companion_core as core  # noqa: E402
import config as config_mod  # noqa: E402
import llm as llm_mod  # noqa: E402
import mcp_server  # noqa: E402
import memory as memory_mod  # noqa: E402
import paths  # noqa: E402
import persona as persona_mod  # noqa: E402
import storage  # noqa: E402
import tools as tools_mod  # noqa: E402
import webui  # noqa: E402

CHECKS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    CHECKS.append((name, bool(ok), detail))
    if not ok:
        print(f"  [失败] {name} :: {detail}")


_MOCK_MCP_SERVER_CODE = r"""
import json, sys

TOOLS = [
    {
        "name": "ping_note",
        "description": "Echo back a test note",
        "inputSchema": {
            "type": "object",
            "properties": {"text": {"type": "string"}},
            "required": ["text"],
        },
    }
]

while True:
    line = sys.stdin.readline()
    if not line:
        break
    line = line.strip()
    if not line:
        continue
    msg = json.loads(line)
    req_id = msg.get("id")
    method = msg.get("method")
    if req_id is None:
        continue
    if method == "initialize":
        resp = {"jsonrpc": "2.0", "id": req_id, "result": {
            "protocolVersion": "2024-11-05",
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "mock-mcp", "version": "0.1.0"},
        }}
    elif method == "tools/list":
        resp = {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}
    elif method == "tools/call":
        args = (msg.get("params") or {}).get("arguments") or {}
        resp = {"jsonrpc": "2.0", "id": req_id, "result": {
            "content": [{"type": "text", "text": f"mock-ok:{args.get('text', '')}"}],
            "isError": False,
        }}
    else:
        resp = {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": "unsupported"}}
    sys.stdout.write(json.dumps(resp) + "\n")
    sys.stdout.flush()
"""


class _FakeStreamClient:
    model = "fake-stream-model"

    def send_stream(self, messages, *, model=None, on_delta=None):
        chunks = [
            "你好",
            "，这是",
            "```tool\n{\"name\": \"now\", \"arguments\": {}}\n```\n",
            "流式测试回复。",
        ]
        for piece in chunks:
            if on_delta is not None:
                on_delta(piece)
        return llm_mod.Reply(
            text="你好，这是流式测试回复。",
            model=model or self.model,
            usage=llm_mod.Usage(prompt_tokens=12, completion_tokens=8),
            latency_ms=15,
            finish_reason="stop",
        )

    def send(self, messages, model=None):
        return llm_mod.Reply(
            text="非流式回退回复。",
            model=model or self.model,
            usage=llm_mod.Usage(prompt_tokens=10, completion_tokens=5),
            latency_ms=10,
            finish_reason="stop",
        )


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="mcp_stream_test_"))
    orig_core_dir = core.CORE_DIR
    orig_core_db = core.CORE_DB
    orig_versions_dir = memory_mod.VERSIONS_DIR
    orig_paths = (
        paths.VERSIONS_DIR, paths.USER_MODEL_DIR, paths.SELF_MODEL_DIR,
        paths.EMOTION_DIR, paths.RELATIONSHIP_DIR, paths.LOGS_DIR,
        paths.LEDGER_FILE, paths.RUN_LOG_FILE,
    )
    orig_web_token = webui._TOKEN
    orig_make_session = webui._make_session
    orig_state_sid = webui._state.get("session_id")
    orig_consolidate = chat.maybe_auto_consolidate

    try:
        core.CORE_DIR = tmp / "core"
        core.CORE_DB = core.CORE_DIR / "companion_core.db"
        versions_dir = tmp / "memory" / "versions"
        versions_dir.mkdir(parents=True, exist_ok=True)
        memory_mod.VERSIONS_DIR = versions_dir
        paths.VERSIONS_DIR = versions_dir
        paths.USER_MODEL_DIR = tmp / "user_model"
        paths.SELF_MODEL_DIR = tmp / "self_model"
        paths.EMOTION_DIR = tmp / "emotion"
        paths.RELATIONSHIP_DIR = tmp / "relationship"
        paths.LOGS_DIR = tmp / "logs"
        paths.LEDGER_FILE = paths.LOGS_DIR / "ledger.jsonl"
        paths.RUN_LOG_FILE = paths.LOGS_DIR / "run.log"
        for d in (paths.USER_MODEL_DIR, paths.SELF_MODEL_DIR, paths.EMOTION_DIR, paths.RELATIONSHIP_DIR, paths.LOGS_DIR):
            d.mkdir(parents=True, exist_ok=True)
        storage.redirect_db(tmp / "conversations.db")

        # 1. MCP Server: initialize / tools/list / tools/call / resources
        init_r = mcp_server.handle_rpc_request({
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2024-11-05"},
        })
        check("MCP server initialize 返回 serverInfo",
              (init_r or {}).get("result", {}).get("serverInfo", {}).get("name") == "gongsheng-companion",
              str(init_r))

        tlist_r = mcp_server.handle_rpc_request({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        tnames = {t["name"] for t in (tlist_r or {}).get("result", {}).get("tools", [])}
        check("MCP server 暴露 4 个核心只读/提案工具",
              {"companion_memory_recall", "companion_memory_propose", "companion_user_model", "companion_state"}.issubset(tnames),
              str(sorted(tnames)))

        # 构造隔离记忆版本做 recall 测试
        mv = memory_mod.MemoryVersion(
            version="v001",
            created_at="2026-12-04T12:00:00+08:00",
            model="test",
            previous_version=None,
            items=[
                memory_mod.MemoryItem(
                    id="mem_1", type="FACT", text="用户喜欢在阳台上养一盆白茉莉，喜欢清静。",
                    category="生活事项", confidence=0.9, created_at="2026-12-04T12:00:00+08:00",
                )
            ],
        )
        (versions_dir / "v001.json").write_text(json.dumps(mv.to_dict(), ensure_ascii=False), encoding="utf-8")

        rec_r = mcp_server.handle_rpc_request({
            "jsonrpc": "2.0", "id": 3, "method": "tools/call",
            "params": {"name": "companion_memory_recall", "arguments": {"query": "白茉莉", "top_k": 3}},
        })
        rec_text = ((rec_r or {}).get("result", {}).get("content") or [{}])[0].get("text", "")
        rec_json = json.loads(rec_text)
        check("MCP companion_memory_recall 命中隔离记忆条目",
              rec_json.get("count", 0) >= 1 and "白茉莉" in rec_text,
              rec_text[:120])

        prop1 = mcp_server.handle_rpc_request({
            "jsonrpc": "2.0", "id": 4, "method": "tools/call",
            "params": {"name": "companion_memory_propose", "arguments": {
                "content": "用户习惯晚上十一点后复盘工程", "category": "偏好", "source_client": "cursor-test",
            }},
        })
        prop2 = mcp_server.handle_rpc_request({
            "jsonrpc": "2.0", "id": 5, "method": "tools/call",
            "params": {"name": "companion_memory_propose", "arguments": {
                "content": "用户习惯晚上十一点后复盘工程", "category": "偏好", "source_client": "cursor-test",
            }},
        })
        p1_d = json.loads(((prop1 or {})["result"]["content"][0]["text"]))
        p2_d = json.loads(((prop2 or {})["result"]["content"][0]["text"]))
        check("MCP companion_memory_propose 写待裁决账本且满足幂等去重",
              p1_d.get("ok") is True and p1_d.get("created") is True
              and p2_d.get("created") is False and p1_d.get("event_id") == p2_d.get("event_id")
              and p1_d.get("adjudication_status") == "pending",
              f"{p1_d} vs {p2_d}")

        res_list = mcp_server.handle_rpc_request({"jsonrpc": "2.0", "id": 6, "method": "resources/list"})
        res_read = mcp_server.handle_rpc_request({
            "jsonrpc": "2.0", "id": 7, "method": "resources/read",
            "params": {"uri": "companion://memory/latest"},
        })
        check("MCP resources/list 与 resources/read 返回隔离记忆资源",
              len((res_list or {}).get("result", {}).get("resources", [])) >= 4
              and "白茉莉" in ((res_read or {}).get("result", {}).get("contents") or [{}])[0].get("text", ""),
              "resources checked")

        # 2. MCP Client Adapter: 从模拟子进程发现并调用工具 + 权限档校验
        mock_srv_file = tmp / "mock_mcp_srv.py"
        mock_srv_file.write_text(_MOCK_MCP_SERVER_CODE, encoding="utf-8")
        settings = config_mod.Settings(
            model="fake-stream-model",
            tools={"allowed_permissions": ["read"]},
            mcp_servers=[
                {"name": "demo", "command": [sys.executable, "-u", str(mock_srv_file)], "permission": "read"},
                {"name": "danger", "command": [sys.executable, "-u", str(mock_srv_file)], "permission": "execute"},
                {"name": "broken", "command": ["nonexistent_binary_for_test_999"], "enabled": True},
            ],
        )
        reg = tools_mod.build_registry(settings, root=tmp)
        conn_tools = storage.connect()
        try:
            r_ok = reg.call(conn_tools, "mcp_demo_ping_note", {"text": "hello-mcp"})
            r_denied = reg.call(conn_tools, "mcp_danger_ping_note", {"text": "blocked"})
        finally:
            conn_tools.close()
        check("MCP Client Adapter 自动发现外部工具、执行成功且遵循权限边界",
              r_ok.ok and r_ok.output == "mock-ok:hello-mcp"
              and (not r_denied.ok) and r_denied.error_kind == "denied",
              f"ok={r_ok}, denied={r_denied}")

        # 3. _ToolBlockStreamFilter 屏蔽 ```tool 块 + /api/chat/stream SSE 端点测试
        chunks_out: list[str] = []
        flt = chat._ToolBlockStreamFilter(chunks_out.append)
        for ch in "先看下时间：\n```tool\n{\"name\":\"now\"}\n```\n现在下午好。":
            flt.feed(ch)
        flt.flush()
        filtered_str = "".join(chunks_out)
        check("_ToolBlockStreamFilter 逐字符分片也能完整屏蔽 ```tool 协议块",
              "```tool" not in filtered_str and filtered_str == "先看下时间：\n现在下午好。",
              repr(filtered_str))

        tok = "S" * 44
        webui._TOKEN = tok
        webui._state["session_id"] = "sess_sse_test"
        chat.maybe_auto_consolidate = lambda *a, **kw: None
        p_obj = persona_mod.load_persona()

        def _fake_make_session(c_conn):
            sess = chat.new_session(
                persona=p_obj,
                settings=config_mod.Settings(model="fake-stream-model", triggers={}, relationship={}, user_model={}, tools={"enabled": []}),
                client=_FakeStreamClient(),
                peak_override=False,
                conn=c_conn,
                tools=None,
            )
            sess.session_id = "sess_sse_test"
            return sess, sess.settings

        webui._make_session = _fake_make_session
        srv = ThreadingHTTPServer(("127.0.0.1", 0), webui.Handler)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            c_http = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            c_http.request(
                "POST",
                "/api/chat/stream",
                body=json.dumps({"text": "流式你好"}).encode("utf-8"),
                headers={
                    "Host": f"127.0.0.1:{port}",
                    "Cookie": f"xiaoman_token={tok}",
                    "Content-Type": "application/json",
                    "X-Xiaoman-Request": "1",
                },
            )
            resp = c_http.getresponse()
            raw_sse = resp.read().decode("utf-8", "replace")
            c_http.close()
        finally:
            srv.shutdown()
            srv.server_close()

        check("POST /api/chat/stream 返回 SSE 事件流（delta + done）",
              resp.status == 200
              and "text/event-stream" in (resp.getheader("Content-Type") or "")
              and "event: delta" in raw_sse
              and "event: done" in raw_sse
              and "你好，这是流式测试回复。" in raw_sse,
              raw_sse[:240])
    finally:
        core.CORE_DIR = orig_core_dir
        core.CORE_DB = orig_core_db
        memory_mod.VERSIONS_DIR = orig_versions_dir
        (
            paths.VERSIONS_DIR, paths.USER_MODEL_DIR, paths.SELF_MODEL_DIR,
            paths.EMOTION_DIR, paths.RELATIONSHIP_DIR, paths.LOGS_DIR,
            paths.LEDGER_FILE, paths.RUN_LOG_FILE,
        ) = orig_paths
        webui._TOKEN = orig_web_token
        webui._make_session = orig_make_session
        webui._state["session_id"] = orig_state_sid
        chat.maybe_auto_consolidate = orig_consolidate
        storage.redirect_db(None)

    failed = [n for n, ok, _ in CHECKS if not ok]
    for n, ok, d in CHECKS:
        print(f"  [{'PASS' if ok else 'FAIL'}] {n}" + (f" | {d}" if not ok and d else ""))
    print(f"MCP 与流式自测：{len(CHECKS) - len(failed)}/{len(CHECKS)} 通过")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
