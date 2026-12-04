"""MCP Client 适配器（纯 Python 标准库 · stdio JSON-RPC 2.0）。

将外部 MCP Server 暴露的工具统一包装为共生核心的 `Tool` 对象，
并完全受 `ToolRegistry` 的权限档（read / write / execute）与调用账本约束。
"""
from __future__ import annotations

import json
import os
import queue
import re
import subprocess
import threading
from typing import Any

from .base import PERMISSIONS, Tool, ToolResult

_SAFE_NAME_RE = re.compile(r"[^a-zA-Z0-9_-]+")


def _sanitize(text: str) -> str:
    cleaned = _SAFE_NAME_RE.sub("_", str(text or "").strip()).strip("_")
    return cleaned or "mcp"


def _build_command(cfg: dict[str, Any]) -> list[str]:
    cmd = cfg.get("command")
    extra_args = [str(a) for a in (cfg.get("args") or [])]
    if isinstance(cmd, (list, tuple)):
        return [str(x) for x in cmd] + extra_args
    if isinstance(cmd, str) and cmd.strip():
        return [cmd.strip()] + extra_args
    return []


class McpStdioSession:
    """带跨平台超时读取的轻量 stdio JSON-RPC 2.0 会话。"""

    def __init__(self, cfg: dict[str, Any], *, timeout: float = 15.0) -> None:
        self.cfg = dict(cfg)
        self.timeout = max(1.0, float(cfg.get("timeout", timeout) or timeout))
        self.proc: subprocess.Popen[bytes] | None = None
        self._q: queue.Queue[dict[str, Any]] = queue.Queue()
        self._reader: threading.Thread | None = None
        self._next_id = 1

    def __enter__(self) -> "McpStdioSession":
        self.start()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def start(self) -> None:
        argv = _build_command(self.cfg)
        if not argv:
            raise ValueError("MCP server 缺少有效 command")
        env = os.environ.copy()
        for k, v in (self.cfg.get("env") or {}).items():
            env[str(k)] = str(v)
        cwd = self.cfg.get("cwd") or None
        self.proc = subprocess.Popen(
            argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            cwd=cwd,
            env=env,
        )
        self._reader = threading.Thread(target=self._read_loop, daemon=True)
        self._reader.start()

        self.request(
            "initialize",
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "gongsheng-mcp-client", "version": "1.1.0"},
            },
        )
        self.notify("notifications/initialized", {})

    def _read_loop(self) -> None:
        assert self.proc is not None and self.proc.stdout is not None
        stdout = self.proc.stdout
        while True:
            line = stdout.readline()
            if not line:
                break
            stripped = line.strip()
            if not stripped:
                continue
            try:
                if stripped.lower().startswith(b"content-length:"):
                    length = int(stripped.split(b":", 1)[1].strip())
                    while True:
                        hdr = stdout.readline()
                        if not hdr or hdr in (b"\r\n", b"\n"):
                            break
                    raw = stdout.read(length)
                    if not raw:
                        break
                    msg = json.loads(raw.decode("utf-8"))
                else:
                    msg = json.loads(stripped.decode("utf-8"))
                if isinstance(msg, dict):
                    self._q.put(msg)
            except Exception:
                continue

    def _send(self, payload: dict[str, Any]) -> None:
        if self.proc is None or self.proc.stdin is None:
            raise RuntimeError("MCP 进程未启动")
        raw = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        self.proc.stdin.write(raw)
        self.proc.stdin.flush()

    def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        self._send({"jsonrpc": "2.0", "method": method, "params": params or {}})

    def request(self, method: str, params: dict[str, Any] | None = None) -> Any:
        req_id = self._next_id
        self._next_id += 1
        self._send({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params or {}})
        deadline_left = self.timeout
        while True:
            try:
                msg = self._q.get(timeout=deadline_left)
            except queue.Empty as exc:
                raise TimeoutError(f"MCP 请求 {method} 超时（{self.timeout:.1f}s）") from exc
            if msg.get("id") != req_id:
                continue
            if "error" in msg and msg["error"] is not None:
                err = msg["error"]
                raise RuntimeError(f"MCP 错误 {err.get('code')}: {err.get('message')}")
            return msg.get("result")

    def list_tools(self) -> list[dict[str, Any]]:
        res = self.request("tools/list", {})
        return list((res or {}).get("tools") or [])

    def call_tool(self, name: str, arguments: dict[str, Any]) -> ToolResult:
        res = self.request("tools/call", {"name": name, "arguments": arguments}) or {}
        is_err = bool(res.get("isError"))
        parts: list[str] = []
        for item in res.get("content") or []:
            if isinstance(item, dict):
                if item.get("type") == "text":
                    parts.append(str(item.get("text") or ""))
                else:
                    parts.append(json.dumps(item, ensure_ascii=False))
            else:
                parts.append(str(item))
        text = "\n".join(p for p in parts if p).strip()
        if is_err:
            return ToolResult(ok=False, error=text or "MCP 工具返回错误", error_kind="error")
        return ToolResult(ok=True, output=text or "(无输出)")

    def close(self) -> None:
        proc = self.proc
        self.proc = None
        if proc is None:
            return
        try:
            if proc.stdin:
                proc.stdin.close()
        except Exception:
            pass
        try:
            proc.terminate()
            proc.wait(timeout=1.5)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass


def _make_mcp_tool(server_alias: str, spec: dict[str, Any], cfg: dict[str, Any]) -> Tool:
    remote_name = str(spec.get("name") or "").strip()
    local_name = f"mcp_{_sanitize(server_alias)}_{_sanitize(remote_name)}"
    desc = str(spec.get("description") or f"外部 MCP 工具 {server_alias}:{remote_name}")
    schema = spec.get("inputSchema")
    if not isinstance(schema, dict):
        schema = {"type": "object", "properties": {}}
    perm = str(cfg.get("permission") or "read").strip()
    if perm not in PERMISSIONS:
        perm = "read"

    def _exec(args: dict[str, Any]) -> ToolResult:
        try:
            with McpStdioSession(cfg) as sess:
                return sess.call_tool(remote_name, dict(args or {}))
        except TimeoutError as exc:
            return ToolResult(ok=False, error=str(exc), error_kind="timeout")
        except Exception as exc:
            return ToolResult(ok=False, error=f"MCP 调用失败：{exc}", error_kind="error")

    return Tool(
        name=local_name,
        description=f"[MCP:{server_alias}] {desc}",
        input_schema=schema,
        execute=_exec,
        permission=perm,
        meta={"mcp_server": server_alias, "remote_tool": remote_name},
    )


def load_mcp_tools(mcp_servers: list[dict[str, Any]] | None) -> list[Tool]:
    """发现并装配 settings.mcp_servers 中已启用的外部 MCP 工具。"""
    tools: list[Tool] = []
    for idx, cfg in enumerate(mcp_servers or []):
        if not isinstance(cfg, dict) or not cfg.get("enabled", True):
            continue
        alias = str(cfg.get("name") or f"srv{idx}").strip()
        try:
            with McpStdioSession(cfg) as sess:
                specs = sess.list_tools()
            for spec in specs:
                if isinstance(spec, dict) and spec.get("name"):
                    tools.append(_make_mcp_tool(alias, spec, cfg))
        except Exception:
            # 外部 MCP 服务暂不可用时静默降级，不阻塞共生主对话启动
            continue
    return tools
