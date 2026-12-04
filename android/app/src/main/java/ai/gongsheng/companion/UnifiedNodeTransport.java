package ai.gongsheng.companion;

import android.content.SharedPreferences;

import org.json.JSONArray;
import org.json.JSONObject;

import java.io.BufferedReader;
import java.io.InputStreamReader;
import java.io.OutputStream;
import java.net.HttpURLConnection;
import java.net.URL;
import java.nio.charset.StandardCharsets;
import java.util.List;

/**
 * 统一传输路由器：让 WebUI（webui.html / webui.js）无论在 Local、Tailscale、
 * Cloud Gateway 还是手机离线直连模式下，都能使用完全同一套苹果毛玻璃界面与聊天气泡。
 */
final class UnifiedNodeTransport {

    static final class ApiResponse {
        final int status;
        final String body;

        ApiResponse(int status, String body) {
            this.status = status;
            this.body = body;
        }
    }

    private UnifiedNodeTransport() {
    }

    static ApiResponse dispatch(
            SharedPreferences prefs,
            MobileHistoryStore historyStore,
            String activeNode,
            boolean online,
            String activeLocalUrl,
            String method,
            String pathWithQuery,
            String bodyJson
    ) {
        // 1. 本地主机 / Tailscale 在线：直接透传给桌面 webui.py（100% 全功能）
        if (NodeConfigManager.NODE_LOCAL.equals(activeNode) && online
                && activeLocalUrl != null && !activeLocalUrl.isEmpty()) {
            String tok = NodeConfigManager.getNodeToken(prefs, NodeConfigManager.NODE_LOCAL);
            return forwardHttp(activeLocalUrl + pathWithQuery, tok, method, bodyJson);
        }

        String path = pathWithQuery;
        int qIdx = path.indexOf('?');
        if (qIdx >= 0) {
            path = path.substring(0, qIdx);
        }

        // 2. 云端 Gateway 在线：透传状态/历史/审批，对话优先直连 LLM 或提示同步
        if (NodeConfigManager.NODE_CLOUD.equals(activeNode) && online) {
            String cloudUrl = NodeConfigManager.getNodeUrl(prefs, NodeConfigManager.NODE_CLOUD);
            String cloudTok = NodeConfigManager.getNodeToken(prefs, NodeConfigManager.NODE_CLOUD);
            if ("/api/history".equals(path)) {
                ApiResponse gr = forwardHttp(cloudUrl + "/api/history", cloudTok, "GET", "");
                if (gr.status >= 200 && gr.status < 300) {
                    return gr;
                }
            } else if ("/api/approvals".equals(path) || "/api/approvals/decide".equals(path)) {
                String gwPath = "/api/approvals".equals(path) ? "/api/approvals/list" : path;
                return forwardHttp(cloudUrl + gwPath, cloudTok, method, bodyJson);
            } else if ("/api/status".equals(path)) {
                return buildFallbackStatus(prefs, historyStore, "云端 Gateway · 在线");
            }
        }

        // 3. 离线 / 手机直连兜底模式：同样喂给 WebUI 同一套 JSON 结构
        if ("/api/history".equals(path)) {
            return buildLocalHistoryJson(historyStore);
        }
        if ("/api/status".equals(path)) {
            return buildFallbackStatus(prefs, historyStore,
                    NodeConfigManager.hasDirectLlm(prefs) ? "手机独立直连" : "离线缓存只读");
        }
        if ("/api/env".equals(path)) {
            return buildOfflineEnvJson(prefs);
        }
        if ("/api/approvals".equals(path)) {
            return new ApiResponse(200, "{\"ok\":true,\"approvals\":[]}");
        }
        if ("/api/chat".equals(path) && "POST".equals(method)) {
            return handleDirectChat(prefs, historyStore, bodyJson);
        }
        if ("/api/assessment/session".equals(path)) {
            return new ApiResponse(200, "{\"ok\":false,\"error\":\"动态画像测评请在连接本地主机后使用\"}");
        }
        return new ApiResponse(503, "{\"ok\":false,\"error\":\"当前处于手机独立模式，请先在「设置 -> 手机节点」连回电脑\"}");
    }

    private static ApiResponse buildFallbackStatus(SharedPreferences prefs, MobileHistoryStore store, String label) {
        try {
            String pName = store.getKv("persona_name", "");
            if (pName.isEmpty()) {
                pName = "鹤辞";
            }
            JSONObject st = new JSONObject();
            st.put("persona", new JSONObject().put("name", pName));
            st.put("relationship", new JSONObject().put("stage", label));
            st.put("memory", new JSONObject().put("count", store.count()));
            st.put("turns_count", store.count());
            st.put("mode_badge", label);
            st.put("direct_llm", NodeConfigManager.hasDirectLlm(prefs));
            return new ApiResponse(200, new JSONObject().put("ok", true).put("status", st).toString());
        } catch (Exception e) {
            return new ApiResponse(200, "{\"ok\":true,\"status\":{\"persona\":{\"name\":\"鹤辞\"}}}");
        }
    }

    private static ApiResponse buildOfflineEnvJson(SharedPreferences prefs) {
        try {
            boolean hasKey = NodeConfigManager.hasDirectLlm(prefs);
            String key = NodeConfigManager.getLlmApiKey(prefs);
            String tail = key.length() >= 4 ? key.substring(key.length() - 4) : "";
            JSONObject env = new JSONObject()
                    .put("configured", hasKey)
                    .put("tail", tail)
                    .put("base_url", NodeConfigManager.getLlmBaseUrl(prefs))
                    .put("model", NodeConfigManager.getLlmModel(prefs, ""));
            return new ApiResponse(200, new JSONObject().put("ok", true).put("env", env).toString());
        } catch (Exception e) {
            return new ApiResponse(200, "{\"ok\":true,\"env\":{\"configured\":false}}");
        }
    }

    private static ApiResponse buildLocalHistoryJson(MobileHistoryStore store) {
        try {
            List<MobileHistoryStore.TimelineEntry> entries = store.listRecentChatTurns(80);
            JSONArray arr = new JSONArray();
            for (MobileHistoryStore.TimelineEntry e : entries) {
                arr.put(new JSONObject()
                        .put("user", e.userText == null ? "" : e.userText)
                        .put("assistant", e.assistantText == null ? "" : e.assistantText)
                        .put("content", e.assistantText == null ? "" : e.assistantText)
                        .put("source_node", e.sourceNode == null ? "" : e.sourceNode)
                        .put("record_type", e.recordType == null ? "" : e.recordType)
                        .put("sync_status", e.syncStatus == null ? "" : e.syncStatus));
            }
            return new ApiResponse(200, new JSONObject().put("ok", true).put("timeline", arr).toString());
        } catch (Exception e) {
            return new ApiResponse(200, "{\"ok\":true,\"timeline\":[]}");
        }
    }

    private static ApiResponse handleDirectChat(SharedPreferences prefs, MobileHistoryStore store, String bodyJson) {
        try {
            JSONObject req = new JSONObject(bodyJson == null || bodyJson.isEmpty() ? "{}" : bodyJson);
            String text = req.optString("text", "").trim();
            if (text.isEmpty()) {
                return new ApiResponse(400, "{\"ok\":false,\"error\":\"空消息\"}");
            }
            if (!NodeConfigManager.hasDirectLlm(prefs)) {
                return new ApiResponse(400, "{\"ok\":false,\"error\":\"当前电脑离线，请先在「设置 -> 手机节点 -> 连接设置」里填写直连 API Key\"}");
            }
            String endpoint = NodeConfigManager.buildChatCompletionsUrl(NodeConfigManager.getLlmBaseUrl(prefs));
            if (endpoint.isEmpty()) {
                return new ApiResponse(400, "{\"ok\":false,\"error\":\"直连 API 地址必须使用 https://\"}");
            }
            String apiKey = NodeConfigManager.getLlmApiKey(prefs);
            String snapModel = store.getKv("snapshot_model", "");
            String model = NodeConfigManager.getLlmModel(prefs, snapModel);
            String reply = DirectChatController.invokeDirectLlm(store, endpoint, apiKey, model, text);
            store.saveDirectTurn(text, reply, model);
            JSONObject out = new JSONObject()
                    .put("ok", true)
                    .put("reply", reply)
                    .put("direct_mode", true)
                    .put("pending_sync", store.pendingSyncCount());
            return new ApiResponse(200, out.toString());
        } catch (Exception e) {
            try {
                return new ApiResponse(500, new JSONObject().put("ok", false).put("error", e.getMessage()).toString());
            } catch (Exception ex) {
                return new ApiResponse(500, "{\"ok\":false,\"error\":\"直连调用失败\"}");
            }
        }
    }

    static ApiResponse forwardHttp(String fullUrl, String token, String method, String bodyJson) {
        HttpURLConnection c = null;
        try {
            c = (HttpURLConnection) new URL(fullUrl).openConnection();
            c.setRequestMethod(method);
            c.setConnectTimeout(4500);
            c.setReadTimeout(45000);
            if (token != null && !token.isEmpty()) {
                c.setRequestProperty("Cookie", "xiaoman_token=" + token);
                c.setRequestProperty("Authorization", "Bearer " + token);
            }
            c.setRequestProperty("X-Xiaoman-Request", "1");
            if ("POST".equals(method)) {
                c.setDoOutput(true);
                c.setRequestProperty("Content-Type", "application/json; charset=utf-8");
                try (OutputStream os = c.getOutputStream()) {
                    os.write((bodyJson == null ? "{}" : bodyJson).getBytes(StandardCharsets.UTF_8));
                }
            }
            int code = c.getResponseCode();
            BufferedReader br = new BufferedReader(new InputStreamReader(
                    code >= 200 && code < 400 ? c.getInputStream() : c.getErrorStream(),
                    StandardCharsets.UTF_8));
            StringBuilder sb = new StringBuilder();
            String line;
            while (br != null && (line = br.readLine()) != null) {
                sb.append(line).append('\n');
            }
            return new ApiResponse(code, sb.toString().trim());
        } catch (Exception e) {
            try {
                return new ApiResponse(502, new JSONObject().put("ok", false).put("error", "连接中断：" + e.getMessage()).toString());
            } catch (Exception ex) {
                return new ApiResponse(502, "{\"ok\":false,\"error\":\"网络不可达\"}");
            }
        } finally {
            if (c != null) {
                c.disconnect();
            }
        }
    }
}
