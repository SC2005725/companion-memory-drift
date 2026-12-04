"""共生 · Phase 2 独立轻量 Gateway 服务（跨节点通信层）。

部署定位（严格遵循《总体建设方案与实施计划书 V1.0》§2.1 / §3.2）：
  - 运行在可控云主机或容器内（不部署在 Muse 托管平台内）。
  - **独立通信层**：拥有自己的 `gateway.db`（中继缓冲、节点认证、只读快照、历史索引、通信日志）。
  - **绝不充当第二主体**：不负责事件最终裁决，不拥有本地 `companion_core.db` /
    `conversations.db` / `memory/versions/` 的直接写入权。
  - **双模式协同**：
    1) 当配置了 `CORE_BASE_URL` 且本地 Core 可达时，Gateway 主动直通并异步冲刷缓冲队列；
    2) 当本地 Core 位于 NAT 后方或处于关机状态时，Gateway 持久化接收边缘节点事件/任务，
       待 Core 恢复上线（或由 Core 主动轮询 `/api/gateway/relay/pending`）后再安全回流。

运行示例：
    python src/gateway.py --host 0.0.0.0 --port 8780 --db data/gateway.db
"""
from __future__ import annotations

import argparse
import io
import json
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from core_client import CoreClient, CoreError, CoreTransportError
import gateway_store as store


def _setup_stdout() -> None:
    if hasattr(sys.stdout, "buffer"):
        sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")


MAX_BODY = 1_000_000


class CoreBridge:
    """Gateway ↔ Local Core 双向同步桥（无 Core 时自动退化为离线缓冲模式）。"""

    def __init__(
        self,
        db_path: Path | str,
        *,
        core_base_url: str | None = None,
        core_token: str | None = None,
        core_timeout: float = 3.0,
        offline_cooldown_s: float = 3.0,
    ):
        self.db_path = Path(db_path)
        self.core_base_url = (core_base_url or "").strip().rstrip("/") or None
        self.core_token = (core_token or "").strip() or None
        self.core_timeout = float(core_timeout)
        self.offline_cooldown_s = max(0.0, float(offline_cooldown_s))
        self._lock = threading.Lock()
        self._core_online = False
        self._last_core_error: str | None = None
        self._offline_until: float = 0.0

    def mark_offline(self, error: str | None = None) -> None:
        self._core_online = False
        if error:
            self._last_core_error = error[:200]
        if self.offline_cooldown_s > 0:
            self._offline_until = time.monotonic() + self.offline_cooldown_s

    def mark_online(self) -> None:
        self._core_online = True
        self._last_core_error = None
        self._offline_until = 0.0

    def make_client(self, *, force: bool = False) -> CoreClient | None:
        if not self.core_base_url or not self.core_token:
            return None
        if not force and self._offline_until > time.monotonic():
            return None
        return CoreClient(
            self.core_base_url,
            self.core_token,
            timeout=self.core_timeout,
            max_retries=0,
            retry_backoff=0.0,
            sleep_fn=time.sleep,
        )

    @property
    def core_online(self) -> bool:
        return self._core_online

    def probe_core(self) -> bool:
        cli = self.make_client(force=True)
        if cli is None:
            self.mark_offline()
            return False
        try:
            h = cli.health()
            if h.get("ok"):
                self.mark_online()
            else:
                self.mark_offline()
            return self._core_online
        except Exception as exc:  # noqa: BLE001
            self.mark_offline(f"{type(exc).__name__}: {exc}")
            return False

    def flush_buffered(self, *, limit: int = 50, ignore_backoff: bool = False) -> dict:
        """将缓冲的事件、记忆提案、协作任务按序冲刷至 Local Core。"""
        cli = self.make_client(force=True)
        if cli is None:
            return {"core_online": False, "events_forwarded": 0, "tasks_forwarded": 0, "proposals_forwarded": 0}

        with self._lock:
            conn = store.connect(self.db_path)
            ev_ok = task_ok = prop_ok = 0
            try:
                # 1. 事件缓冲冲刷
                for row in store.list_buffered_relay_events(conn, limit=limit, ignore_backoff=ignore_backoff):
                    pl = row["payload"]
                    try:
                        resp = cli.post_event(
                            instance_id=str(pl.get("instance_id") or row["origin_node"]),
                            event_type=str(pl.get("event_type") or "experience"),
                            content=str(pl.get("content") or ""),
                            source_environment=str(pl.get("source_environment") or "muse"),
                            dedup_key=pl.get("dedup_key"),
                            occurred_at=pl.get("occurred_at"),
                            participants=pl.get("participants"),
                            task_id=pl.get("task_id"),
                            result=pl.get("result"),
                            provenance=pl.get("provenance") or "gateway-relay",
                            supersedes=pl.get("supersedes"),
                            origin_node=row["origin_node"],
                            origin_event_id=row["origin_event_id"],
                            origin_seq=row["origin_seq"],
                        )
                        store.mark_relay_event_forwarded(
                            conn,
                            row["relay_id"],
                            core_event_id=resp["event_id"],
                            core_cursor=resp.get("cursor"),
                            adjudication_status=resp.get("adjudication_status", "pending"),
                        )
                        ev_ok += 1
                    except (CoreTransportError, OSError) as exc:
                        store.mark_relay_event_retry(conn, row["relay_id"], str(exc))
                        self.mark_offline(str(exc))
                        return {
                            "core_online": False,
                            "events_forwarded": ev_ok,
                            "tasks_forwarded": task_ok,
                            "proposals_forwarded": prop_ok,
                            "error": self._last_core_error,
                        }
                    except CoreError as exc:
                        store.mark_relay_event_retry(conn, row["relay_id"], str(exc))
                        if exc.status >= 500 or exc.status == 429:
                            self.mark_offline()
                            break

                # 2. 记忆候选提案缓冲冲刷（只进 pending 候选池）
                props = conn.execute(
                    "SELECT * FROM gw_relay_proposals WHERE relay_status='buffered' ORDER BY seq ASC LIMIT ?",
                    (limit,),
                ).fetchall()
                for p in props:
                    pl = json.loads(p["payload_json"])
                    try:
                        resp = cli.propose_memory(
                            instance_id=pl["instance_id"],
                            items=pl["items"],
                            source_environment=pl.get("source_environment") or "muse",
                            note=pl.get("note"),
                            client_request_id=pl.get("client_request_id"),
                        )
                        conn.execute(
                            "UPDATE gw_relay_proposals SET relay_status='forwarded', "
                            "core_candidate_id=?, forwarded_at=?, updated_at=?, last_error=NULL "
                            "WHERE relay_prop_id=?",
                            (resp.get("candidate_id"), store.now_iso(), store.now_iso(), p["relay_prop_id"]),
                        )
                        conn.commit()
                        prop_ok += 1
                    except (CoreTransportError, OSError) as exc:
                        conn.execute(
                            "UPDATE gw_relay_proposals SET attempts=attempts+1, last_error=?, updated_at=? "
                            "WHERE relay_prop_id=?",
                            (str(exc)[:300], store.now_iso(), p["relay_prop_id"]),
                        )
                        conn.commit()
                        self.mark_offline()
                        break
                    except CoreError as exc:
                        conn.execute(
                            "UPDATE gw_relay_proposals SET attempts=attempts+1, last_error=?, updated_at=? "
                            "WHERE relay_prop_id=?",
                            (str(exc)[:300], store.now_iso(), p["relay_prop_id"]),
                        )
                        conn.commit()

                # 3. 协作任务缓冲冲刷
                tasks = conn.execute(
                    "SELECT * FROM gw_relay_tasks WHERE relay_status='buffered' ORDER BY seq ASC LIMIT ?",
                    (limit,),
                ).fetchall()
                for t in tasks:
                    pl = json.loads(t["payload_json"])
                    try:
                        resp = cli.post("/api/tasks", pl, idempotent=True)
                        conn.execute(
                            "UPDATE gw_relay_tasks SET relay_status='forwarded', "
                            "core_task_id=?, forwarded_at=?, updated_at=?, last_error=NULL "
                            "WHERE relay_task_id=?",
                            (resp.get("task_id"), store.now_iso(), store.now_iso(), t["relay_task_id"]),
                        )
                        conn.commit()
                        task_ok += 1
                    except (CoreTransportError, OSError) as exc:
                        conn.execute(
                            "UPDATE gw_relay_tasks SET attempts=attempts+1, last_error=?, updated_at=? "
                            "WHERE relay_task_id=?",
                            (str(exc)[:300], store.now_iso(), t["relay_task_id"]),
                        )
                        conn.commit()
                        self.mark_offline()
                        break
                    except CoreError as exc:
                        conn.execute(
                            "UPDATE gw_relay_tasks SET attempts=attempts+1, last_error=?, updated_at=? "
                            "WHERE relay_task_id=?",
                            (str(exc)[:300], store.now_iso(), t["relay_task_id"]),
                        )
                        conn.commit()

                self.mark_online()
                return {
                    "core_online": True,
                    "events_forwarded": ev_ok,
                    "tasks_forwarded": task_ok,
                    "proposals_forwarded": prop_ok,
                }
            finally:
                conn.close()

    def sync_from_core(self) -> dict:
        """从 Local Core 拉取只读事件镜像、裁决结果镜像与状态快照。"""
        cli = self.make_client(force=True)
        if cli is None:
            return {"core_online": False}
        conn = store.connect(self.db_path)
        try:
            since = int(store.get_meta(conn, "core_event_cursor", "0") or 0)
            ev_resp = cli.events(since=since, limit=200)
            events = ev_resp.get("events") or []
            if events:
                store.upsert_cached_events(conn, events)
                max_c = max(int(e["cursor"]) for e in events)
                store.set_meta(conn, "core_event_cursor", str(max_c))

            vsince = int(store.get_meta(conn, "core_verdict_seq", "0") or 0)
            v_resp = cli.event_verdicts(since_seq=vsince, limit=200)
            verdicts = v_resp.get("verdicts") or []
            if verdicts:
                store.upsert_cached_verdicts(conn, verdicts)
                max_s = max(int(v["seq"]) for v in verdicts)
                store.set_meta(conn, "core_verdict_seq", str(max_s))

            for key, fn in (
                ("subject", cli.whoami),
                ("state", cli.state),
                ("persona", cli.persona),
                ("relationship", cli.relationship),
                ("user_model", lambda: cli.get("/api/user_model")),
                ("tasks_pool", cli.pool_tasks),
            ):
                try:
                    data = fn()
                    store.save_snapshot(conn, key, data)
                except Exception:  # noqa: BLE001
                    pass

            self.mark_online()
            return {
                "core_online": True,
                "events_synced": len(events),
                "verdicts_synced": len(verdicts),
            }
        except (CoreTransportError, OSError, CoreError) as exc:
            self.mark_offline(str(exc))
            return {"core_online": False, "error": self._last_core_error}
        finally:
            conn.close()


class GatewayApp:
    """Gateway 状态与配置容器（绑定到 HTTPServer 实例上，隔离测试可直接实例化）。"""

    def __init__(
        self,
        db_path: Path | str,
        *,
        core_base_url: str | None = None,
        core_token: str | None = None,
        core_timeout: float = 3.0,
        offline_cooldown_s: float = 3.0,
    ):
        self.db_path = Path(db_path)
        conn = store.connect(self.db_path)
        store.init_schema(conn)
        conn.close()
        self.bridge = CoreBridge(
            self.db_path,
            core_base_url=core_base_url,
            core_token=core_token,
            core_timeout=core_timeout,
            offline_cooldown_s=offline_cooldown_s,
        )


def make_handler(app: GatewayApp):
    class GatewayHandler(BaseHTTPRequestHandler):
        server_version = "CompanionGateway/1.0"
        protocol_version = "HTTP/1.1"

        def _json(self, code: int, payload: dict) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            try:
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("Referrer-Policy", "no-referrer")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.end_headers()
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass

        def _err(self, code: int, msg: str) -> None:
            self._json(code, {"ok": False, "error": msg})

        def log_message(self, fmt, *args):
            if args and str(args[0]).startswith(("4", "5")):
                sys.stderr.write("[gateway] " + (fmt % args) + "\n")

        def _extract_token(self) -> tuple[str | None, str]:
            auth = (self.headers.get("Authorization") or "").strip()
            if auth.lower().startswith("bearer "):
                return auth[7:].strip(), "bearer"
            cookie = self.headers.get("Cookie") or ""
            for part in cookie.split(";"):
                k, _, v = part.strip().partition("=")
                if k == "xiaoman_token" and v:
                    return v.strip(), "cookie"
            return None, "none"

        def _auth(self, conn, scope: str) -> dict | None:
            tok, kind = self._extract_token()
            if not tok:
                self._err(401, "未授权：需要节点独立 Bearer 令牌")
                return None
            if self.command == "POST" and kind == "cookie":
                if self.headers.get("X-Xiaoman-Request") != "1":
                    self._err(403, "Cookie 调用 POST 必须带 X-Xiaoman-Request: 1")
                    return None
            node = store.authenticate_token(conn, tok)
            if node is None:
                self._err(401, "无效或已吊销的节点令牌")
                return None
            claimed = (self.headers.get("X-Node-Id") or "").strip()
            if claimed and node["role"] not in ("local_core", "admin") and claimed != node["node_id"]:
                self._err(403, f"节点身份不匹配：令牌属于 {node['node_id']}，不能冒充 {claimed}")
                return None
            if not store.has_scope(node, scope):
                self._err(403, f"权限不足：节点 {node['node_id']} ({node['role']}) 缺少 {scope}")
                return None
            return node

        def _assert_actor_matches_node(self, node: dict, actor_id: str | None) -> bool:
            if not actor_id or node["role"] in ("local_core", "admin"):
                return True
            if actor_id != node["node_id"]:
                self._err(403, f"越权操作：节点 {node['node_id']} 不能以 {actor_id} 身份提交")
                return False
            return True

        def _body(self) -> dict | None:
            try:
                n = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                n = 0
            if n <= 0:
                return {}
            if n > MAX_BODY:
                self._err(413, "请求体过大")
                return None
            try:
                data = json.loads(self.rfile.read(n).decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                self._err(400, f"请求体不是合法 JSON：{exc}")
                return None
            if not isinstance(data, dict):
                self._err(400, "请求体必须是 JSON 对象")
                return None
            return data

        def _finish_log(self, conn, t0: float, node: dict | None, route: str, status_code: int, detail: str | None = None):
            ms = int((time.monotonic() - t0) * 1000)
            try:
                store.log_comm(
                    conn,
                    direction="inbound",
                    node_id=(node["node_id"] if node else None),
                    method=self.command,
                    route=route,
                    status_code=status_code,
                    latency_ms=ms,
                    core_online=app.bridge.core_online,
                    detail=detail,
                )
            except Exception:  # noqa: BLE001
                pass

        def _proxy_core_get(self, conn, snapshot_key: str | None, fn, offline_extra: dict | None = None) -> tuple[int, dict]:
            cli = app.bridge.make_client()
            if cli is not None:
                try:
                    data = fn(cli)
                    app.bridge.mark_online()
                    if snapshot_key:
                        store.save_snapshot(conn, snapshot_key, data)
                    return 200, {**data, "via_gateway": True, "core_online": True}
                except (CoreTransportError, OSError) as exc:
                    app.bridge.mark_offline(str(exc))
                except CoreError as exc:
                    if exc.status < 500:
                        return exc.status, {"ok": False, "error": exc.body}
                    app.bridge.mark_offline(str(exc))

            if snapshot_key:
                snap, snap_at = store.load_snapshot(conn, snapshot_key)
                if snap is not None:
                    return 200, {
                        **snap,
                        "via_gateway": True,
                        "core_online": False,
                        "degraded": True,
                        "snapshot_at": snap_at,
                    }
            if offline_extra is not None:
                return 200, {**offline_extra, "via_gateway": True, "core_online": False, "degraded": True}
            return 503, {"ok": False, "error": "Local Core 当前离线且暂无可用缓存快照", "core_online": False}

        # ── GET ──────────────────────────────────────────────────────────
        def do_GET(self) -> None:  # noqa: N802
            t0 = time.monotonic()
            url = urlparse(self.path)
            route = url.path.rstrip("/") or "/"
            q = {k: v[0] for k, v in parse_qs(url.query).items()}

            if route == "/api/health":
                self._json(200, {
                    "ok": True,
                    "service": "companion-gateway",
                    "core_online": app.bridge.core_online,
                    "core_configured": bool(app.bridge.core_base_url),
                })
                return

            conn = store.connect(app.db_path)
            node = None
            status_code = 200
            try:
                scope_map = {
                    "/api/gateway/status": "health:read",
                    "/api/gateway/nodes": "health:read",
                    "/api/gateway/relay/pending": "events:write",
                    "/api/subject": "subject:read",
                    "/api/state": "state:read",
                    "/api/status": "state:read",
                    "/api/persona": "subject:read",
                    "/api/relationship": "subject:read",
                    "/api/user_model": "subject:read",
                    "/api/memory/search": "memory:read",
                    "/api/memory/retrieve": "memory:read",
                    "/api/memory/candidates": "memory:read",
                    "/api/events": "events:read",
                    "/api/events/verdicts": "verdicts:read",
                    "/api/sync-cursor": "cursor:read",
                    "/api/sync/status": "health:read",
                    "/api/tasks": "tasks:read",
                    "/api/tasks/pool": "tasks:read",
                    "/api/approvals/list": "approvals:read",
                    "/api/approvals": "approvals:read",
                    "/api/history": "history:read",
                    "/api/instances": "health:read",
                }
                req_scope = scope_map.get(route)
                if req_scope is None:
                    if route.startswith("/api/events/"):
                        req_scope = "events:read"
                    elif route.startswith("/api/tasks/"):
                        req_scope = "tasks:read"
                    else:
                        req_scope = "health:read"

                node = self._auth(conn, req_scope)
                if node is None:
                    status_code = 401
                    return

                sid = q.get("subject_id") or "heci_001"

                if route == "/api/gateway/status":
                    out = store.gateway_status(
                        conn, core_online=app.bridge.core_online, core_url=app.bridge.core_base_url
                    )
                    self._json(200, {"ok": True, "gateway": out})
                    return

                if route == "/api/gateway/nodes":
                    self._json(200, {"ok": True, "nodes": store.list_nodes(conn, subject_id=sid)})
                    return

                if route == "/api/instances":
                    code, body = self._proxy_core_get(
                        conn, "instances",
                        lambda c: c.get("/api/instances", subject_id=sid),
                        offline_extra={"ok": True, "instances": store.list_nodes(conn, subject_id=sid)},
                    )
                    status_code = code
                    self._json(code, body)
                    return

                if route == "/api/gateway/relay/pending":
                    if node["role"] not in ("local_core", "admin"):
                        status_code = 403
                        self._err(403, "仅 local_core 或 admin 可拉取待回流中继队列")
                        return
                    ev_rows = store.list_buffered_relay_events(conn, limit=int(q.get("limit") or 50), ignore_backoff=True)
                    t_rows = [
                        {**dict(r), "payload": json.loads(r["payload_json"])}
                        for r in conn.execute("SELECT * FROM gw_relay_tasks WHERE relay_status='buffered' ORDER BY seq ASC").fetchall()
                    ]
                    p_rows = [
                        {**dict(r), "payload": json.loads(r["payload_json"])}
                        for r in conn.execute("SELECT * FROM gw_relay_proposals WHERE relay_status='buffered' ORDER BY seq ASC").fetchall()
                    ]
                    self._json(200, {"ok": True, "events": ev_rows, "tasks": t_rows, "proposals": p_rows})
                    return

                if route == "/api/subject":
                    code, body = self._proxy_core_get(conn, "subject", lambda c: c.get("/api/subject", subject_id=sid))
                    status_code = code
                    self._json(code, body)
                    return

                if route in ("/api/state", "/api/status"):
                    gw_st = store.gateway_status(conn, core_online=app.bridge.core_online, core_url=app.bridge.core_base_url)
                    code, body = self._proxy_core_get(
                        conn, "state", lambda c: c.get("/api/state", subject_id=sid),
                        offline_extra={"ok": True, "state": {"subject_id": sid}, "gateway": gw_st},
                    )
                    if code == 200:
                        body["gateway"] = gw_st
                    status_code = code
                    self._json(code, body)
                    return

                if route == "/api/persona":
                    code, body = self._proxy_core_get(conn, "persona", lambda c: c.get("/api/persona", subject_id=sid))
                    status_code = code
                    self._json(code, body)
                    return

                if route == "/api/relationship":
                    code, body = self._proxy_core_get(conn, "relationship", lambda c: c.get("/api/relationship", subject_id=sid))
                    status_code = code
                    self._json(code, body)
                    return

                if route == "/api/user_model":
                    code, body = self._proxy_core_get(
                        conn, "user_model",
                        lambda c: c.get("/api/user_model", section=q.get("section") or None),
                    )
                    status_code = code
                    self._json(code, body)
                    return

                if route == "/api/memory/search":
                    code, body = self._proxy_core_get(
                        conn, None, lambda c: c.search_memory(q.get("q", ""), int(q.get("k") or 8))
                    )
                    status_code = code
                    self._json(code, body)
                    return

                if route == "/api/memory/retrieve":
                    code, body = self._proxy_core_get(
                        conn, None, lambda c: c.retrieve_memory(q.get("q", ""), int(q.get("k") or 5))
                    )
                    status_code = code
                    self._json(code, body)
                    return

                if route == "/api/memory/candidates":
                    code, body = self._proxy_core_get(
                        conn, None, lambda c: c.candidates(status=q.get("status", "pending"), limit=int(q.get("limit") or 50))
                    )
                    status_code = code
                    self._json(code, body)
                    return

                if route == "/api/events":
                    since = int(q.get("since") or 0)
                    limit = int(q.get("limit") or 100)
                    ex_i = q.get("exclude_instance") or None
                    ex_o = q.get("exclude_origin") or None
                    cli = app.bridge.make_client()
                    if cli is not None:
                        try:
                            resp = cli.events(since=since, limit=limit, exclude_instance=ex_i, exclude_origin=ex_o)
                            app.bridge.mark_online()
                            evs = resp.get("events") or []
                            if evs:
                                store.upsert_cached_events(conn, evs)
                            self._json(200, {**resp, "via_gateway": True, "core_online": True})
                            return
                        except (CoreTransportError, OSError):
                            app.bridge.mark_offline()
                        except CoreError as exc:
                            if exc.status < 500:
                                status_code = exc.status
                                self._err(exc.status, exc.body)
                                return
                            app.bridge.mark_offline()
                    latest, cached = store.query_cached_events(
                        conn, subject_id=sid, since_cursor=since, limit=limit,
                        exclude_instance=ex_i, exclude_origin=ex_o,
                    )
                    self._json(200, {
                        "ok": True, "since": since, "cursor": latest,
                        "events": cached, "via_gateway": True, "core_online": False, "degraded": True,
                    })
                    return

                if route == "/api/events/verdicts":
                    origin = q.get("origin_node") or q.get("instance_id") or None
                    since_seq = int(q.get("since_seq") or 0)
                    only_unacked = str(q.get("only_unacked") or "").lower() in ("1", "true", "yes")
                    limit = int(q.get("limit") or 100)
                    cli = app.bridge.make_client()
                    if cli is not None:
                        try:
                            resp = cli.event_verdicts(
                                origin_node=origin, since_seq=since_seq,
                                only_unacked=only_unacked, limit=limit,
                            )
                            app.bridge.mark_online()
                            vs = resp.get("verdicts") or []
                            if vs:
                                store.upsert_cached_verdicts(conn, vs)
                            self._json(200, {**resp, "via_gateway": True, "core_online": True})
                            return
                        except (CoreTransportError, OSError):
                            app.bridge.mark_offline()
                        except CoreError as exc:
                            if exc.status >= 500:
                                app.bridge.mark_offline()
                            else:
                                status_code = exc.status
                                self._err(exc.status, exc.body)
                                return
                    cached_v = store.query_cached_verdicts(
                        conn, origin_node=origin, since_seq=since_seq,
                        only_unacked=only_unacked, limit=limit,
                    )
                    latest_seq = max((int(v["seq"]) for v in cached_v), default=since_seq)
                    self._json(200, {
                        "ok": True, "subject_id": sid, "since_seq": since_seq,
                        "latest_seq": latest_seq, "verdicts": cached_v,
                        "via_gateway": True, "core_online": False, "degraded": True,
                    })
                    return

                if route.startswith("/api/events/"):
                    eid = route[len("/api/events/"):]
                    code, body = self._proxy_core_get(conn, None, lambda c: c.event_detail(eid))
                    status_code = code
                    self._json(code, body)
                    return

                if route == "/api/sync-cursor":
                    iid = (q.get("instance_id") or "").strip()
                    peer = (q.get("peer") or "*").strip() or "*"
                    cli = app.bridge.make_client()
                    if cli is not None:
                        try:
                            resp = cli.get_sync_cursor(iid or None, peer=peer, subject_id=sid)
                            app.bridge.mark_online()
                            self._json(200, {**resp, "via_gateway": True, "core_online": True})
                            return
                        except (CoreTransportError, OSError):
                            app.bridge.mark_offline()
                        except CoreError as exc:
                            if exc.status < 500:
                                status_code = exc.status
                                self._err(exc.status, exc.body)
                                return
                            app.bridge.mark_offline()
                    if iid:
                        cur = int(store.get_meta(conn, f"cursor:{sid}:{iid}:{peer}", "0") or 0)
                        self._json(200, {
                            "ok": True, "subject_id": sid, "instance_id": iid,
                            "peer": peer, "cursor": cur, "core_online": False, "degraded": True,
                        })
                    else:
                        self._json(200, {"ok": True, "subject_id": sid, "cursors": [], "core_online": False, "degraded": True})
                    return

                if route == "/api/sync/status":
                    gw_st = store.gateway_status(conn, core_online=app.bridge.core_online, core_url=app.bridge.core_base_url)
                    code, body = self._proxy_core_get(
                        conn, "sync_status", lambda c: c.sync_status(subject_id=sid),
                        offline_extra={"ok": True, "sync": None, "gateway": gw_st},
                    )
                    if code == 200:
                        body["gateway"] = gw_st
                    status_code = code
                    self._json(code, body)
                    return

                if route == "/api/tasks/pool":
                    code, body = self._proxy_core_get(
                        conn, "tasks_pool", lambda c: c.pool_tasks(limit=int(q.get("limit") or 50))
                    )
                    status_code = code
                    self._json(code, body)
                    return

                if route == "/api/tasks":
                    iid = q.get("instance_id") or node["node_id"]
                    code, body = self._proxy_core_get(
                        conn, None,
                        lambda c: c.tasks(iid, role=q.get("role") or "inbox", status=q.get("status") or None, limit=int(q.get("limit") or 50)),
                    )
                    status_code = code
                    self._json(code, body)
                    return

                if route.startswith("/api/tasks/"):
                    tid = route[len("/api/tasks/"):]
                    code, body = self._proxy_core_get(conn, None, lambda c: c.task(tid))
                    status_code = code
                    self._json(code, body)
                    return

                if route in ("/api/approvals/list", "/api/approvals"):
                    st = q.get("status") or "pending"
                    code, body = self._proxy_core_get(
                        conn, None,
                        lambda c: c.get("/api/approvals/list", status=st, limit=int(q.get("limit") or 50)),
                    )
                    status_code = code
                    self._json(code, body)
                    return

                if route == "/api/history":
                    items = store.list_history(
                        conn, subject_id=sid,
                        session_id=q.get("session_id") or None,
                        source_node=q.get("source_node") or None,
                        limit=int(q.get("limit") or 100),
                    )
                    self._json(200, {
                        "ok": True,
                        "subject_id": sid,
                        "turns": items,
                        "items": items,
                        "via_gateway": True,
                        "core_online": app.bridge.core_online,
                    })
                    return

                status_code = 404
                self._err(404, f"没有这个接口：GET {route}")
            except (ValueError, KeyError) as exc:
                status_code = 400
                self._err(400, str(exc))
            except Exception as exc:  # noqa: BLE001
                status_code = 500
                self._err(500, f"{type(exc).__name__}: {exc}")
            finally:
                self._finish_log(conn, t0, node, route, status_code)
                conn.close()

        # ── POST ─────────────────────────────────────────────────────────
        def do_POST(self) -> None:  # noqa: N802
            t0 = time.monotonic()
            route = urlparse(self.path).path.rstrip("/") or "/"
            payload = self._body()
            if payload is None:
                return

            conn = store.connect(app.db_path)
            node = None
            status_code = 200
            try:
                # 安全红线：禁止通过 Gateway 裁决事件或直写正式记忆
                if route.startswith("/api/events/") and route.endswith("/adjudicate"):
                    node = self._auth(conn, "events:write")
                    if node is not None:
                        status_code = 403
                        self._err(403, "Gateway 不具备主体最终裁决权，事件裁决只能在 Local Core 执行")
                    return
                if route.startswith("/api/fs/"):
                    status_code = 403
                    self._err(403, "Gateway 不开放本地文件系统写入接口")
                    return

                post_scope = {
                    "/api/gateway/nodes/register": "admin:nodes",
                    "/api/gateway/flush": "health:read",
                    "/api/gateway/relay/ack": "events:write",
                    "/api/gateway/snapshot": "events:write",
                    "/api/events": "events:write",
                    "/api/events/verdicts/ack": "verdicts:ack",
                    "/api/memory/propose": "memory:propose",
                    "/api/sync-cursor": "cursor:write",
                    "/api/instances/register": "node:heartbeat",
                    "/api/instances/heartbeat": "node:heartbeat",
                    "/api/tasks": "tasks:write",
                    "/api/approvals/decide": "approvals:decide",
                    "/api/history/index": "history:write",
                }.get(route)
                if post_scope is None:
                    if route.startswith("/api/tasks/"):
                        post_scope = "tasks:act"
                    else:
                        post_scope = "health:read"

                node = self._auth(conn, post_scope)
                if node is None:
                    status_code = 401
                    return

                if route == "/api/gateway/nodes/register":
                    res = store.register_node(
                        conn,
                        node_id=str(payload.get("node_id") or ""),
                        role=str(payload.get("role") or ""),
                        environment=str(payload.get("environment") or ""),
                        subject_id=str(payload.get("subject_id") or "heci_001"),
                        token=payload.get("token"),
                        scopes=payload.get("scopes"),
                        capabilities=payload.get("capabilities"),
                    )
                    self._json(200, {"ok": True, "node": res})
                    return

                if route == "/api/gateway/flush":
                    fl = app.bridge.flush_buffered(ignore_backoff=True)
                    sy = app.bridge.sync_from_core()
                    self._json(200, {"ok": True, "flush": fl, "sync": sy})
                    return

                if route == "/api/gateway/relay/ack":
                    if node["role"] not in ("local_core", "admin"):
                        status_code = 403
                        self._err(403, "仅 local_core 或 admin 可确认中继回流")
                        return
                    acked = 0
                    for item in payload.get("events") or []:
                        store.mark_relay_event_forwarded(
                            conn,
                            str(item["relay_id"]),
                            core_event_id=str(item["core_event_id"]),
                            core_cursor=item.get("core_cursor"),
                            adjudication_status=str(item.get("adjudication_status") or "pending"),
                        )
                        acked += 1
                    for item in payload.get("tasks") or []:
                        conn.execute(
                            "UPDATE gw_relay_tasks SET relay_status='forwarded', core_task_id=?, "
                            "forwarded_at=?, updated_at=? WHERE relay_task_id=?",
                            (item.get("core_task_id"), store.now_iso(), store.now_iso(), item["relay_task_id"]),
                        )
                        acked += 1
                    for item in payload.get("proposals") or []:
                        conn.execute(
                            "UPDATE gw_relay_proposals SET relay_status='forwarded', core_candidate_id=?, "
                            "forwarded_at=?, updated_at=? WHERE relay_prop_id=?",
                            (item.get("core_candidate_id"), store.now_iso(), store.now_iso(), item["relay_prop_id"]),
                        )
                        acked += 1
                    conn.commit()
                    self._json(200, {"ok": True, "acked": acked})
                    return

                if route == "/api/gateway/snapshot":
                    if node["role"] not in ("local_core", "admin"):
                        status_code = 403
                        self._err(403, "仅 local_core 或 admin 可推送主体快照")
                        return
                    evs = payload.get("events") or []
                    vs = payload.get("verdicts") or []
                    if evs:
                        store.upsert_cached_events(conn, evs)
                    if vs:
                        store.upsert_cached_verdicts(conn, vs)
                    for k, v in (payload.get("snapshots") or {}).items():
                        store.save_snapshot(conn, str(k), v)
                    self._json(200, {"ok": True, "events": len(evs), "verdicts": len(vs)})
                    return

                if route == "/api/instances/register":
                    env = str(payload.get("environment") or node["environment"]).strip()
                    sid = str(payload.get("subject_id") or node["subject_id"])
                    if not self._assert_actor_matches_node(node, f"{sid}_{env}"):
                        status_code = 403
                        return
                    store.record_node_heartbeat(conn, node["node_id"], active=False)
                    cli = app.bridge.make_client()
                    if cli is not None:
                        try:
                            resp = cli.register_instance(env, payload.get("capabilities"), subject_id=sid)
                            app.bridge.mark_online()
                            self._json(200, {**resp, "via_gateway": True, "core_online": True})
                            return
                        except (CoreTransportError, OSError):
                            app.bridge.mark_offline()
                    self._json(200, {
                        "ok": True, "instance_id": node["node_id"], "subject_id": sid,
                        "via_gateway": True, "core_online": False, "degraded": True,
                    })
                    return

                if route == "/api/instances/heartbeat":
                    iid = str(payload.get("instance_id") or node["node_id"]).strip()
                    if not self._assert_actor_matches_node(node, iid):
                        status_code = 403
                        return
                    rh = payload.get("runtime_health")
                    active = bool(payload.get("active"))
                    store.record_node_heartbeat(conn, iid, runtime_health=rh, active=active)
                    cli = app.bridge.make_client()
                    if cli is not None:
                        try:
                            resp = cli.heartbeat(iid)
                            app.bridge.mark_online()
                            self._json(200, {**resp, "via_gateway": True, "core_online": True})
                            return
                        except (CoreTransportError, OSError):
                            app.bridge.mark_offline()
                        except CoreError as exc:
                            if exc.status < 500:
                                status_code = exc.status
                                self._err(exc.status, exc.body)
                                return
                    self._json(200, {
                        "ok": True, "instance_id": iid, "next_heartbeat_in": 45,
                        "instances": store.list_nodes(conn),
                        "via_gateway": True, "core_online": False, "degraded": True,
                    })
                    return

                if route == "/api/events":
                    iid = str(payload.get("instance_id") or node["node_id"]).strip()
                    onode = str(payload.get("origin_node") or iid).strip()
                    if not self._assert_actor_matches_node(node, iid) or not self._assert_actor_matches_node(node, onode):
                        status_code = 403
                        return
                    pl = {**payload, "instance_id": iid, "origin_node": onode}
                    buffered = store.buffer_relay_event(conn, pl, subject_id=node["subject_id"])
                    store.record_node_heartbeat(conn, node["node_id"], active=True, synced=True)

                    # 若已转发过则幂等返回
                    if buffered["relay_status"] == "forwarded" and buffered.get("core_event_id"):
                        self._json(200, {
                            "ok": True,
                            "event_id": buffered["core_event_id"],
                            "created": False,
                            "cursor": buffered.get("core_cursor"),
                            "origin_node": buffered["origin_node"],
                            "origin_event_id": buffered["origin_event_id"],
                            "ingest_status": "forwarded",
                            "adjudication_status": buffered["adjudication_status"],
                            "via_gateway": True,
                            "buffered": False,
                        })
                        return

                    # 尝试直通转发至 Local Core；离线则安全留在中继缓冲库
                    cli = app.bridge.make_client()
                    if cli is not None:
                        try:
                            resp = cli.post_event(
                                instance_id=iid,
                                event_type=str(pl.get("event_type") or "experience"),
                                content=str(pl.get("content") or ""),
                                source_environment=str(pl.get("source_environment") or node["environment"]),
                                dedup_key=pl.get("dedup_key"),
                                occurred_at=pl.get("occurred_at"),
                                participants=pl.get("participants"),
                                task_id=pl.get("task_id"),
                                result=pl.get("result"),
                                provenance=pl.get("provenance") or "gateway",
                                supersedes=pl.get("supersedes"),
                                origin_node=buffered["origin_node"],
                                origin_event_id=buffered["origin_event_id"],
                                origin_seq=pl.get("origin_seq"),
                            )
                            app.bridge.mark_online()
                            store.mark_relay_event_forwarded(
                                conn,
                                buffered["relay_id"],
                                core_event_id=resp["event_id"],
                                core_cursor=resp.get("cursor"),
                                adjudication_status=resp.get("adjudication_status", "pending"),
                            )
                            self._json(200, {
                                **resp,
                                "relay_id": buffered["relay_id"],
                                "via_gateway": True,
                                "buffered": False,
                                "core_online": True,
                            })
                            return
                        except (CoreTransportError, OSError) as exc:
                            app.bridge.mark_offline()
                            store.mark_relay_event_retry(conn, buffered["relay_id"], str(exc))
                        except CoreError as exc:
                            if exc.status < 500 and exc.status != 429:
                                status_code = exc.status
                                self._err(exc.status, exc.body)
                                return
                            app.bridge.mark_offline()
                            store.mark_relay_event_retry(conn, buffered["relay_id"], str(exc))

                    self._json(200, {
                        "ok": True,
                        "event_id": buffered["relay_id"],
                        "relay_id": buffered["relay_id"],
                        "created": buffered["created"],
                        "cursor": None,
                        "origin_node": buffered["origin_node"],
                        "origin_event_id": buffered["origin_event_id"],
                        "ingest_status": "buffered",
                        "adjudication_status": "pending",
                        "feedback_status": "none",
                        "via_gateway": True,
                        "buffered": True,
                        "core_online": False,
                    })
                    return

                if route == "/api/memory/propose":
                    iid = str(payload.get("instance_id") or node["node_id"]).strip()
                    if not self._assert_actor_matches_node(node, iid):
                        status_code = 403
                        return
                    pl = {**payload, "instance_id": iid}
                    buf = store.buffer_relay_proposal(conn, pl)
                    store.record_node_heartbeat(conn, node["node_id"], active=True)
                    cli = app.bridge.make_client()
                    if cli is not None:
                        try:
                            resp = cli.propose_memory(
                                instance_id=iid,
                                items=pl.get("items") or [],
                                source_environment=str(pl.get("source_environment") or node["environment"]),
                                note=pl.get("note"),
                                client_request_id=buf["client_request_id"],
                            )
                            app.bridge.mark_online()
                            conn.execute(
                                "UPDATE gw_relay_proposals SET relay_status='forwarded', core_candidate_id=?, "
                                "forwarded_at=?, updated_at=? WHERE relay_prop_id=?",
                                (resp.get("candidate_id"), store.now_iso(), store.now_iso(), buf["relay_prop_id"]),
                            )
                            conn.commit()
                            self._json(200, {**resp, "via_gateway": True, "buffered": False, "core_online": True})
                            return
                        except (CoreTransportError, OSError):
                            app.bridge.mark_offline()
                        except CoreError as exc:
                            if exc.status < 500:
                                status_code = exc.status
                                self._err(exc.status, exc.body)
                                return
                    self._json(200, {
                        "ok": True, "candidate_id": buf["relay_prop_id"], "relay_prop_id": buf["relay_prop_id"],
                        "created": buf["created"], "status": "buffered_pending",
                        "via_gateway": True, "buffered": True, "core_online": False,
                    })
                    return

                if route == "/api/events/verdicts/ack":
                    iid = str(payload.get("instance_id") or node["node_id"]).strip()
                    if not self._assert_actor_matches_node(node, iid):
                        status_code = 403
                        return
                    adj_ids = payload.get("adjudication_ids") or []
                    if adj_ids:
                        conn.execute(
                            f"UPDATE gw_cached_verdicts SET feedback_status='acked_at_gw' "
                            f"WHERE adjudication_id IN ({','.join('?' * len(adj_ids))})",
                            adj_ids,
                        )
                        conn.commit()
                    cli = app.bridge.make_client()
                    if cli is not None:
                        try:
                            resp = cli.ack_verdicts(
                                instance_id=iid,
                                event_ids=payload.get("event_ids"),
                                adjudication_ids=adj_ids or None,
                                up_to_seq=payload.get("up_to_seq"),
                            )
                            app.bridge.mark_online()
                            if adj_ids:
                                conn.execute(
                                    f"UPDATE gw_cached_verdicts SET feedback_status='acked_at_core' "
                                    f"WHERE adjudication_id IN ({','.join('?' * len(adj_ids))})",
                                    adj_ids,
                                )
                                conn.commit()
                            self._json(200, {**resp, "via_gateway": True, "core_online": True})
                            return
                        except (CoreTransportError, OSError):
                            app.bridge.mark_offline()
                    self._json(200, {"ok": True, "acked_count": len(adj_ids), "via_gateway": True, "core_online": False})
                    return

                if route == "/api/sync-cursor":
                    iid = str(payload.get("instance_id") or node["node_id"]).strip()
                    if not self._assert_actor_matches_node(node, iid):
                        status_code = 403
                        return
                    cur_val = int(payload.get("cursor") or 0)
                    peer = str(payload.get("peer") or "*").strip() or "*"
                    sid = str(payload.get("subject_id") or node["subject_id"])
                    prev = int(store.get_meta(conn, f"cursor:{sid}:{iid}:{peer}", "0") or 0)
                    store.set_meta(conn, f"cursor:{sid}:{iid}:{peer}", str(max(prev, cur_val)))
                    cli = app.bridge.make_client()
                    if cli is not None:
                        try:
                            resp = cli.set_sync_cursor(iid, cur_val, peer=peer, subject_id=sid)
                            app.bridge.mark_online()
                            self._json(200, {**resp, "via_gateway": True, "core_online": True})
                            return
                        except (CoreTransportError, OSError):
                            app.bridge.mark_offline()
                    self._json(200, {
                        "ok": True, "subject_id": sid, "instance_id": iid, "peer": peer,
                        "cursor": max(prev, cur_val), "advanced": cur_val > prev,
                        "via_gateway": True, "core_online": False, "degraded": True,
                    })
                    return

                if route == "/api/tasks":
                    from_iid = str(payload.get("from_instance") or node["node_id"]).strip()
                    if not self._assert_actor_matches_node(node, from_iid):
                        status_code = 403
                        return
                    pl = {**payload, "from_instance": from_iid}
                    buf = store.buffer_relay_task(conn, pl)
                    cli = app.bridge.make_client()
                    if cli is not None:
                        try:
                            resp = cli.post("/api/tasks", {**pl, "client_request_id": buf["client_request_id"]}, idempotent=True)
                            app.bridge.mark_online()
                            conn.execute(
                                "UPDATE gw_relay_tasks SET relay_status='forwarded', core_task_id=?, "
                                "forwarded_at=?, updated_at=? WHERE relay_task_id=?",
                                (resp.get("task_id"), store.now_iso(), store.now_iso(), buf["relay_task_id"]),
                            )
                            conn.commit()
                            self._json(200, {**resp, "via_gateway": True, "buffered": False, "core_online": True})
                            return
                        except (CoreTransportError, OSError):
                            app.bridge.mark_offline()
                        except CoreError as exc:
                            if exc.status < 500:
                                status_code = exc.status
                                self._err(exc.status, exc.body)
                                return
                    self._json(200, {
                        "ok": True, "task_id": buf["relay_task_id"], "relay_task_id": buf["relay_task_id"],
                        "created": buf["created"], "status": "BUFFERED",
                        "via_gateway": True, "buffered": True, "core_online": False,
                    })
                    return

                if route.startswith("/api/tasks/"):
                    cli = app.bridge.make_client()
                    if cli is None:
                        status_code = 503
                        self._err(503, "Local Core 离线，任务状态动作不可直接执行")
                        return
                    actor = str(payload.get("instance_id") or node["node_id"]).strip()
                    if not self._assert_actor_matches_node(node, actor):
                        status_code = 403
                        return
                    try:
                        resp = cli.post(route, {**payload, "instance_id": actor})
                        app.bridge.mark_online()
                        self._json(200, {**resp, "via_gateway": True, "core_online": True})
                    except (CoreTransportError, OSError):
                        app.bridge.mark_offline()
                        status_code = 503
                        self._err(503, "Local Core 当前不可达")
                    except CoreError as exc:
                        status_code = exc.status
                        self._err(exc.status, exc.body)
                    return

                if route == "/api/approvals/decide":
                    cli = app.bridge.make_client()
                    if cli is None:
                        status_code = 503
                        self._err(503, "Local Core 未配置，无法执行高危审批")
                        return
                    try:
                        resp = cli.post("/api/approvals/decide", payload)
                        app.bridge.mark_online()
                        self._json(200, {**resp, "via_gateway": True, "core_online": True})
                    except (CoreTransportError, OSError):
                        app.bridge.mark_offline()
                        status_code = 503
                        self._err(503, "Local Core 当前不可达，审批需在本地核心在线时执行")
                    except CoreError as exc:
                        status_code = exc.status
                        self._err(exc.status, exc.body)
                    return

                if route == "/api/history/index":
                    src = str(payload.get("source_node") or node["node_id"]).strip()
                    if not self._assert_actor_matches_node(node, src):
                        status_code = 403
                        return
                    store.add_history_entry(
                        conn,
                        subject_id=str(payload.get("subject_id") or node["subject_id"]),
                        source_node=src,
                        session_id=str(payload.get("session_id") or f"node:{src}"),
                        event_id=payload.get("event_id"),
                        record_type=str(payload.get("record_type") or "summary"),
                        role=str(payload.get("role") or "assistant"),
                        content=str(payload.get("content") or ""),
                        occurred_at=payload.get("occurred_at"),
                        sync_status=str(payload.get("sync_status") or "synced"),
                        dedup_key=payload.get("dedup_key"),
                    )
                    self._json(200, {"ok": True})
                    return

                status_code = 404
                self._err(404, f"没有这个接口：POST {route}")
            except (ValueError, KeyError) as exc:
                status_code = 400
                self._err(400, str(exc))
            except Exception as exc:  # noqa: BLE001
                status_code = 500
                self._err(500, f"{type(exc).__name__}: {exc}")
            finally:
                self._finish_log(conn, t0, node, route, status_code)
                conn.close()

        def _405(self) -> None:
            self._err(405, "Gateway 只接受 GET 与 POST")

        do_PUT = _405  # noqa: N815
        do_DELETE = _405  # noqa: N815
        do_PATCH = _405  # noqa: N815

    return GatewayHandler


def _start_bridge_worker(app: GatewayApp, interval: int = 30) -> None:
    if interval <= 0 or not app.bridge.core_base_url:
        return

    def loop() -> None:
        while True:
            try:
                app.bridge.flush_buffered()
                app.bridge.sync_from_core()
            except Exception as exc:  # noqa: BLE001
                sys.stderr.write(f"[gateway-bridge] {type(exc).__name__}: {exc}\n")
            time.sleep(interval)

    th = threading.Thread(target=loop, name="gateway-bridge", daemon=True)
    th.start()


def main(argv=None) -> int:
    _setup_stdout()
    ap = argparse.ArgumentParser(description="共生 Phase 2 独立 Gateway 服务")
    ap.add_argument("--host", default=os.environ.get("GW_HOST", "127.0.0.1"))
    ap.add_argument("--port", type=int, default=int(os.environ.get("GW_PORT", "8780")))
    ap.add_argument("--db", default=os.environ.get("GW_DB", "data/gateway.db"))
    ap.add_argument("--core-url", default=os.environ.get("CORE_BASE_URL", ""))
    ap.add_argument("--core-token", default=os.environ.get("CORE_API_TOKEN", ""))
    ap.add_argument("--sync-interval", type=int, default=int(os.environ.get("GW_SYNC_INTERVAL", "30")))
    ap.add_argument("--bootstrap-admin-token", default=os.environ.get("GW_ADMIN_TOKEN", ""))
    args = ap.parse_args(argv)

    app = GatewayApp(
        args.db,
        core_base_url=args.core_url or None,
        core_token=args.core_token or None,
    )
    if args.bootstrap_admin_token:
        conn = store.connect(args.db)
        try:
            store.register_node(
                conn, node_id="heci_001_admin", role="admin",
                environment="gateway", token=args.bootstrap_admin_token,
            )
        finally:
            conn.close()

    app.bridge.probe_core()
    _start_bridge_worker(app, interval=args.sync_interval)

    srv = ThreadingHTTPServer((args.host, args.port), make_handler(app))
    print("=" * 68)
    print("共生 · Phase 2 Gateway 服务")
    print("=" * 68)
    print(f"监听   : http://{args.host}:{args.port}")
    print(f"网关库 : {args.db}")
    print(f"Core   : {args.core_base_url or '(未配置，离线中继模式)'}")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止。")
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
