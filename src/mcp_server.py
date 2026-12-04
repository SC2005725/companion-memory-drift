"""共生 Companion · 标准 MCP (Model Context Protocol) Stdio 服务端。

设计原则（零新增第三方依赖 · 纯 Python 标准库）：
1. 协议对齐 JSON-RPC 2.0 / MCP stdio 传输（兼容逐行 JSON 与 Content-Length 帧）。
2. 安全边界（写不越权）：外部 AI 客户端（Claude Desktop / Cursor / Windsurf / 其他 Agent）
   只能通过只读检索/状态读取，或提交进入 companion_core 待裁决账本的提案（mcp_proposal）
   与本系统交互；**绝不直接覆写** memory/versions、memory/raw/events 或 conversations.db。
3. 零破坏：任何读取模块（memory / persona / relationship / user_model / companion_core）
   缺库或未初始化时返回结构化空结果，不抛未捕获异常破坏 stdio 通道。

启动示例：
    python -X utf8 src/mcp_server.py
"""
from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path
from typing import Any

_SRC_DIR = Path(__file__).resolve().parent
if str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))

SERVER_INFO = {
    "name": "gongsheng-companion",
    "version": "1.1.0",
}
PROTOCOL_VERSION = "2024-11-05"


def _safe_persona() -> dict[str, Any]:
    import persona as persona_mod

    try:
        p = persona_mod.load_persona()
        data = dict(p.data or {})
        return {
            "name": p.name,
            "sha256": p.source_sha256[:16],
            "identity": data.get("identity") or data.get("role") or "",
            "style": data.get("speaking_style") or data.get("tone") or "",
            "boundaries": data.get("boundaries") or [],
        }
    except Exception as exc:
        return {"error": str(exc)}


def _safe_relationship() -> dict[str, Any]:
    import relationship
    import storage

    try:
        snap = relationship.load_latest_snapshot()
        if snap:
            return snap
        conn = storage.connect()
        try:
            return relationship.current_state(conn)
        finally:
            conn.close()
    except Exception:
        return {"stage": "初识", "trust": 0, "closeness": 0, "familiarity": 0, "conflict": 0}


def _safe_emotion() -> dict[str, Any]:
    import emotion

    try:
        st = emotion.load_state(decay=True)
        if st is None:
            return {"present": False}
        return st.to_dict() if hasattr(st, "to_dict") else vars(st)
    except Exception:
        return {"present": False}


def _safe_self_model() -> dict[str, Any]:
    import self_model

    try:
        snap = self_model.load_latest()
        return snap or {"items": []}
    except Exception:
        return {"items": []}


def _tool_memory_recall(args: dict[str, Any]) -> dict[str, Any]:
    import memory as memory_mod

    query = str(args.get("query") or "").strip()
    if not query:
        raise ValueError("query 不能为空")
    try:
        top_k = max(1, min(20, int(args.get("top_k", 5))))
    except (TypeError, ValueError):
        top_k = 5
    include_prov = bool(args.get("include_provenance", True))

    mv = memory_mod.load_latest()
    if mv is None:
        return {"version": None, "count": 0, "items": []}

    hits = memory_mod.retrieve(mv, query, top_k=top_k)
    items = []
    for it in hits:
        entry: dict[str, Any] = {
            "id": it.id,
            "type": it.type,
            "category": it.category,
            "tier": it.tier,
            "text": it.text,
            "confidence": it.confidence,
            "created_at": it.created_at,
        }
        if include_prov:
            entry["provenance"] = it.provenance
            entry["source_event_ids"] = list(it.source_event_ids or [])
        items.append(entry)
    return {
        "version": mv.version,
        "count": len(items),
        "items": items,
    }


def _tool_memory_propose(args: dict[str, Any]) -> dict[str, Any]:
    import companion_core

    content = str(args.get("content") or "").strip()
    if not content:
        raise ValueError("content 不能为空")
    category = str(args.get("category") or "未分类").strip() or "未分类"
    source_client = str(args.get("source_client") or "external_mcp").strip() or "external_mcp"
    evidence = str(args.get("evidence") or "").strip()
    confidence = args.get("confidence")

    payload = {
        "proposed_text": content,
        "category": category,
        "source_client": source_client,
        "evidence": evidence,
        "confidence": confidence,
    }
    dedup_raw = f"{source_client}|{category}|{content}"
    dedup_key = "mcp_" + hashlib.sha256(dedup_raw.encode("utf-8")).hexdigest()[:24]

    conn = companion_core.connect()
    try:
        companion_core.init_schema(conn)
        subj = companion_core.ensure_subject(conn)
        inst_id = companion_core.register_instance(
            conn, subj, "mcp", capabilities=["memory_propose", "memory_recall"]
        )
        evt_id, created = companion_core.append_event(
            conn,
            instance_id=inst_id,
            event_type="mcp_proposal",
            content=json.dumps(payload, ensure_ascii=False),
            source_environment=f"mcp:{source_client}",
            provenance=evidence or f"mcp_client:{source_client}",
            dedup_key=dedup_key,
        )
        return {
            "ok": True,
            "event_id": evt_id,
            "created": created,
            "adjudication_status": "pending",
            "note": "提案已进入 companion_core 待裁决账本，不会直接覆盖版本化记忆库。",
        }
    finally:
        conn.close()


def _tool_user_model(args: dict[str, Any]) -> dict[str, Any]:
    import persona_profiler
    import user_model

    include_q = bool(args.get("include_questionnaire", True))
    items = []
    try:
        items = user_model.load_items()
    except Exception:
        items = []

    active = [
        {
            "id": it.get("id"),
            "status": it.get("status"),
            "belief": it.get("belief"),
            "confidence": it.get("confidence"),
            "last_updated": it.get("last_updated"),
        }
        for it in items
        if not it.get("superseded_by")
    ]
    out: dict[str, Any] = {
        "active_count": len(active),
        "total_count": len(items),
        "active_beliefs": active,
    }
    if include_q:
        try:
            sess = persona_profiler.get_session()
            if sess:
                out["dynamic_cognitive_model"] = persona_profiler.synthesize_dynamic_model(sess)
        except Exception:
            pass
    return out


def _tool_companion_state(_args: dict[str, Any]) -> dict[str, Any]:
    import memory as memory_mod

    mv = None
    try:
        mv = memory_mod.load_latest()
    except Exception:
        mv = None
    return {
        "persona": _safe_persona(),
        "relationship": _safe_relationship(),
        "emotion": _safe_emotion(),
        "self_model": _safe_self_model(),
        "memory_version": mv.version if mv else None,
        "memory_item_count": len(mv.items) if mv else 0,
    }


TOOLS_SPEC = [
    {
        "name": "companion_memory_recall",
        "description": "按关键词从版本化长期记忆快照中确定性检索相关记忆（含来源标注与置信度，只读不篡改）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "要检索的关键词或问题"},
                "top_k": {"type": "integer", "minimum": 1, "maximum": 20, "default": 5},
                "include_provenance": {"type": "boolean", "default": True},
            },
            "required": ["query"],
        },
    },
    {
        "name": "companion_memory_propose",
        "description": "向 companion_core 事件账本提交一条待裁决的记忆/认知提案（不直接写入不可变版本记忆库）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "content": {"type": "string", "description": "提案记忆内容"},
                "category": {"type": "string", "description": "记忆分类（如 偏好/项目状态/个人事实/未分类）"},
                "source_client": {"type": "string", "description": "调用方标识（如 claude-desktop / cursor）"},
                "evidence": {"type": "string", "description": "支撑原话或上下文线索"},
                "confidence": {"type": "number", "minimum": 0, "maximum": 1},
            },
            "required": ["content"],
        },
    },
    {
        "name": "companion_user_model",
        "description": "读取小满视角下的长期用户理解（confirmed / inferred / uncertain）及动态认知测评汇总。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "include_questionnaire": {"type": "boolean", "default": True},
            },
        },
    },
    {
        "name": "companion_state",
        "description": "读取伴侣当前人格摘要、关系阶段与信任度、情绪状态、自我模型及最新记忆版本号。",
        "inputSchema": {
            "type": "object",
            "properties": {},
        },
    },
]

_TOOL_HANDLERS = {
    "companion_memory_recall": _tool_memory_recall,
    "companion_memory_propose": _tool_memory_propose,
    "companion_user_model": _tool_user_model,
    "companion_state": _tool_companion_state,
}

RESOURCES_SPEC = [
    {
        "uri": "companion://persona",
        "name": "Companion Persona",
        "description": "当前启用伴侣的人格设定与表达边界摘要",
        "mimeType": "application/json",
    },
    {
        "uri": "companion://memory/latest",
        "name": "Latest Memory Snapshot",
        "description": "最新不可变长期记忆版本的摘要与条目预览",
        "mimeType": "application/json",
    },
    {
        "uri": "companion://relationship/state",
        "name": "Relationship State",
        "description": "从关系事件流推导的当前信任度、亲密度与关系阶段",
        "mimeType": "application/json",
    },
    {
        "uri": "companion://user_model/summary",
        "name": "User Model Summary",
        "description": "伴侣对用户的认知条目与认知维度模型",
        "mimeType": "application/json",
    },
]


def _read_resource(uri: str) -> str:
    if uri == "companion://persona":
        return json.dumps(_safe_persona(), ensure_ascii=False, indent=2)
    if uri == "companion://relationship/state":
        return json.dumps(_safe_relationship(), ensure_ascii=False, indent=2)
    if uri == "companion://user_model/summary":
        return json.dumps(_tool_user_model({"include_questionnaire": True}), ensure_ascii=False, indent=2)
    if uri == "companion://memory/latest":
        import memory as memory_mod

        mv = memory_mod.load_latest()
        if mv is None:
            return json.dumps({"version": None, "items": []}, ensure_ascii=False, indent=2)
        preview = [
            {
                "id": it.id,
                "type": it.type,
                "category": it.category,
                "tier": it.tier,
                "text": it.text,
                "confidence": it.confidence,
            }
            for it in mv.items[:100]
            if it.tier != memory_mod.TIER_ARCHIVE
        ]
        return json.dumps(
            {"version": mv.version, "total_items": len(mv.items), "active_items": preview},
            ensure_ascii=False,
            indent=2,
        )
    raise ValueError(f"未知资源 URI：{uri}")


def handle_rpc_request(msg: dict[str, Any]) -> dict[str, Any] | None:
    """处理单条 JSON-RPC 2.0 请求；notification（无 id）返回 None。"""
    req_id = msg.get("id")
    method = str(msg.get("method") or "")
    params = msg.get("params") or {}
    is_notification = "id" not in msg or req_id is None

    def ok(result: Any) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": req_id, "result": result}

    def err(code: int, message: str) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}

    if method == "notifications/initialized" or method.startswith("notifications/"):
        return None
    if is_notification:
        return None

    try:
        if method == "initialize":
            client_proto = str(params.get("protocolVersion") or PROTOCOL_VERSION)
            return ok(
                {
                    "protocolVersion": client_proto or PROTOCOL_VERSION,
                    "capabilities": {
                        "tools": {"listChanged": False},
                        "resources": {"subscribe": False, "listChanged": False},
                    },
                    "serverInfo": SERVER_INFO,
                }
            )
        if method == "ping":
            return ok({})
        if method == "shutdown":
            return ok({})
        if method == "tools/list":
            return ok({"tools": TOOLS_SPEC})
        if method == "tools/call":
            tool_name = str(params.get("name") or "")
            tool_args = params.get("arguments") or {}
            handler = _TOOL_HANDLERS.get(tool_name)
            if handler is None:
                return err(-32601, f"未知工具：{tool_name}")
            try:
                data = handler(tool_args if isinstance(tool_args, dict) else {})
                return ok(
                    {
                        "content": [
                            {"type": "text", "text": json.dumps(data, ensure_ascii=False, indent=2)}
                        ],
                        "isError": False,
                    }
                )
            except Exception as exc:
                return ok(
                    {
                        "content": [{"type": "text", "text": f"工具执行失败：{exc}"}],
                        "isError": True,
                    }
                )
        if method == "resources/list":
            return ok({"resources": RESOURCES_SPEC})
        if method == "resources/read":
            uri = str(params.get("uri") or "")
            text = _read_resource(uri)
            return ok(
                {
                    "contents": [
                        {"uri": uri, "mimeType": "application/json", "text": text}
                    ]
                }
            )
        return err(-32601, f"未实现方法：{method}")
    except Exception as exc:
        return err(-32603, f"内部错误：{exc}")


def _read_stdio_message(buf_in) -> tuple[dict[str, Any] | None, str]:
    """从 stdin 读取一条消息，自动兼容 Content-Length LSP 帧与标准逐行 JSON。"""
    while True:
        line = buf_in.readline()
        if not line:
            return None, "line"
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.lower().startswith(b"content-length:"):
            length = int(stripped.split(b":", 1)[1].strip())
            while True:
                hdr = buf_in.readline()
                if not hdr or hdr in (b"\r\n", b"\n"):
                    break
            body = buf_in.read(length)
            if not body:
                return None, "lsp"
            return json.loads(body.decode("utf-8")), "lsp"
        return json.loads(stripped.decode("utf-8")), "line"


def _write_stdio_message(buf_out, payload: dict[str, Any], framing: str) -> None:
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    if framing == "lsp":
        header = f"Content-Length: {len(raw)}\r\n\r\n".encode("ascii")
        buf_out.write(header + raw)
    else:
        buf_out.write(raw + b"\n")
    buf_out.flush()


def serve_stdio() -> int:
    buf_in = sys.stdin.buffer
    buf_out = sys.stdout.buffer
    while True:
        try:
            msg, framing = _read_stdio_message(buf_in)
        except Exception as exc:
            _write_stdio_message(
                buf_out,
                {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": str(exc)}},
                "line",
            )
            continue
        if msg is None:
            return 0
        resp = handle_rpc_request(msg)
        if resp is not None:
            _write_stdio_message(buf_out, resp, framing)
        if msg.get("method") == "shutdown":
            return 0


if __name__ == "__main__":
    raise SystemExit(serve_stdio())
