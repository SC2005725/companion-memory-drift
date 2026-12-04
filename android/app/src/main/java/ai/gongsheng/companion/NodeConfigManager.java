package ai.gongsheng.companion;

import android.content.Context;
import android.content.SharedPreferences;

import java.net.HttpURLConnection;
import java.net.URL;

/**
 * 手机端双节点配置与探测管理（本地主机 Local WebUI + 云端 Gateway）。
 *
 * 兼容旧版 v0.6 单服务器配置（server_url / server_token 自动迁移至 local_url / local_token）。
 */
public final class NodeConfigManager {

    public static final String PREFS = "heci_config";

    public static final String KEY_LOCAL_URL = "local_url";
    public static final String KEY_TAILNET_URL = "tailnet_url";
    public static final String KEY_LOCAL_TOKEN = "local_token";
    public static final String KEY_ACTIVE_LOCAL_URL = "active_local_url";
    public static final String KEY_CLOUD_URL = "cloud_url";
    public static final String KEY_CLOUD_TOKEN = "cloud_token";
    public static final String KEY_NODE_MODE = "node_mode";       // auto | local | cloud
    public static final String KEY_ACTIVE_NODE = "active_node";   // local | cloud | offline
    public static final String KEY_PUSH = "push_topic";

    // Phase 3+ 脱离电脑直连大模型兜底配置（仅存手机本地 SharedPreferences）
    public static final String KEY_LLM_BASE_URL = "llm_base_url";
    public static final String KEY_LLM_API_KEY = "llm_api_key";
    public static final String KEY_LLM_MODEL = "llm_model";
    public static final String DEFAULT_LLM_BASE_URL = "https://api.deepseek.com";
    public static final String DEFAULT_LLM_MODEL = "deepseek-chat";

    // 旧版兼容键（ApprovalReceiver / v0.6 兼容）
    public static final String LEGACY_KEY_URL = "server_url";
    public static final String LEGACY_KEY_TOKEN = "server_token";

    public static final String MODE_AUTO = "auto";
    public static final String MODE_LOCAL = "local";
    public static final String MODE_CLOUD = "cloud";
    public static final String MODE_OFFLINE = "offline";

    public static final String NODE_LOCAL = "local";
    public static final String NODE_CLOUD = "cloud";
    public static final String NODE_OFFLINE = "offline";

    public static class ProbeResult {
        public String node;     // local | cloud | offline
        public String url;
        public String token;
        public boolean online;
        public String detail;
    }

    private NodeConfigManager() {
    }

    public static SharedPreferences prefs(Context ctx) {
        SharedPreferences sp = ctx.getApplicationContext()
                .getSharedPreferences(PREFS, Context.MODE_PRIVATE);
        migrateIfNeeded(sp);
        return sp;
    }

    public static void migrateIfNeeded(SharedPreferences sp) {
        String localUrl = sp.getString(KEY_LOCAL_URL, "");
        String legacyUrl = sp.getString(LEGACY_KEY_URL, "");
        if (localUrl.isEmpty() && !legacyUrl.isEmpty()) {
            sp.edit()
                    .putString(KEY_LOCAL_URL, normalizeUrl(legacyUrl))
                    .putString(KEY_LOCAL_TOKEN, sp.getString(LEGACY_KEY_TOKEN, ""))
                    .putString(KEY_NODE_MODE, MODE_AUTO)
                    .apply();
        }
    }

    public static String normalizeUrl(String raw) {
        if (raw == null) {
            return "";
        }
        String url = raw.trim();
        if (url.isEmpty()) {
            return "";
        }
        if (!url.contains("://")) {
            url = "http://" + url;
        }
        while (url.endsWith("/")) {
            url = url.substring(0, url.length() - 1);
        }
        return url;
    }

    public static boolean hasAnyNode(SharedPreferences sp) {
        return !sp.getString(KEY_LOCAL_URL, "").isEmpty()
                || !sp.getString(KEY_TAILNET_URL, "").isEmpty()
                || !sp.getString(KEY_CLOUD_URL, "").isEmpty();
    }

    public static String getMode(SharedPreferences sp) {
        String m = sp.getString(KEY_NODE_MODE, MODE_AUTO);
        if (!MODE_LOCAL.equals(m) && !MODE_CLOUD.equals(m)) {
            return MODE_AUTO;
        }
        return m;
    }

    public static String getActiveNode(SharedPreferences sp) {
        return sp.getString(KEY_ACTIVE_NODE, NODE_LOCAL);
    }

    public static String getNodeUrl(SharedPreferences sp, String node) {
        if (NODE_CLOUD.equals(node)) {
            return sp.getString(KEY_CLOUD_URL, "");
        }
        String activeLocal = sp.getString(KEY_ACTIVE_LOCAL_URL, "");
        if (!activeLocal.isEmpty()) {
            return activeLocal;
        }
        String lan = sp.getString(KEY_LOCAL_URL, "");
        return !lan.isEmpty() ? lan : sp.getString(KEY_TAILNET_URL, "");
    }

    public static String getNodeToken(SharedPreferences sp, String node) {
        if (NODE_CLOUD.equals(node)) {
            return sp.getString(KEY_CLOUD_TOKEN, "");
        }
        return sp.getString(KEY_LOCAL_TOKEN, "");
    }

    public static void setActiveNode(SharedPreferences sp, String node) {
        String url = getNodeUrl(sp, node);
        String tok = getNodeToken(sp, node);
        sp.edit()
                .putString(KEY_ACTIVE_NODE, node)
                .putString(LEGACY_KEY_URL, url)
                .putString(LEGACY_KEY_TOKEN, tok)
                .apply();
    }

    /** 探测节点可达性：优先 /api/status（鉴权校验），Gateway / 简化端兼容 /api/health。 */
    public static boolean probeUrl(String baseUrl, String token, int timeoutMs) {
        if (baseUrl == null || baseUrl.isEmpty()) {
            return false;
        }
        if (tryGet(baseUrl + "/api/status", token, timeoutMs)) {
            return true;
        }
        return tryGet(baseUrl + "/api/health", token, timeoutMs);
    }

    private static boolean tryGet(String fullUrl, String token, int timeoutMs) {
        HttpURLConnection c = null;
        try {
            c = (HttpURLConnection) new URL(fullUrl).openConnection();
            c.setRequestMethod("GET");
            c.setConnectTimeout(timeoutMs);
            c.setReadTimeout(timeoutMs);
            if (token != null && !token.isEmpty()) {
                c.setRequestProperty("Cookie", "xiaoman_token=" + token);
                c.setRequestProperty("Authorization", "Bearer " + token);
            }
            int code = c.getResponseCode();
            return code >= 200 && code < 300;
        } catch (Exception e) {
            return false;
        } finally {
            if (c != null) {
                c.disconnect();
            }
        }
    }

    /** 按策略解析当前最佳连接节点：LOCAL 依次探测局域网 IP -> Tailscale 外网地址；失败切云端 Gateway。 */
    public static ProbeResult resolveBestNode(SharedPreferences sp) {
        String mode = getMode(sp);
        String localUrl = sp.getString(KEY_LOCAL_URL, "");
        String tailnetUrl = sp.getString(KEY_TAILNET_URL, "");
        String localTok = sp.getString(KEY_LOCAL_TOKEN, "");
        String cloudUrl = sp.getString(KEY_CLOUD_URL, "");
        String cloudTok = sp.getString(KEY_CLOUD_TOKEN, "");

        String matchedLocal = "";
        if (MODE_OFFLINE.equals(mode)) {
            ProbeResult off = new ProbeResult();
            off.node = NODE_OFFLINE;
            off.url = "";
            off.token = "";
            off.online = false;
            off.detail = "已手动切换为手机离线直连模式";
            return off;
        }
        if (!MODE_CLOUD.equals(mode)) {
            if (!localUrl.isEmpty() && probeUrl(localUrl, localTok, 1800)) {
                matchedLocal = localUrl;
            } else if (!tailnetUrl.isEmpty() && probeUrl(tailnetUrl, localTok, 2500)) {
                matchedLocal = tailnetUrl;
            }
        }

        ProbeResult res = new ProbeResult();
        if (MODE_LOCAL.equals(mode)) {
            res.node = NODE_LOCAL;
            res.url = !matchedLocal.isEmpty() ? matchedLocal : (!localUrl.isEmpty() ? localUrl : tailnetUrl);
            res.token = localTok;
            res.online = !matchedLocal.isEmpty();
            if (!matchedLocal.isEmpty()) {
                sp.edit().putString(KEY_ACTIVE_LOCAL_URL, matchedLocal).apply();
            }
            res.detail = res.online ? "本地主机在线" : "本地主机（局域网与 Tailscale）不可达";
            return res;
        }
        if (MODE_CLOUD.equals(mode)) {
            res.node = NODE_CLOUD;
            res.url = cloudUrl;
            res.token = cloudTok;
            res.online = probeUrl(cloudUrl, cloudTok, 3000);
            res.detail = res.online ? "云端 Gateway 在线" : "云端 Gateway 不可达";
            return res;
        }

        // AUTO：局域网 -> Tailscale 外网 -> 云端 Gateway
        if (!matchedLocal.isEmpty()) {
            sp.edit().putString(KEY_ACTIVE_LOCAL_URL, matchedLocal).apply();
            res.node = NODE_LOCAL;
            res.url = matchedLocal;
            res.token = localTok;
            res.online = true;
            res.detail = matchedLocal.equals(tailnetUrl) ? "自动优选：Tailscale 远程连接" : "自动优选：局域网直连";
            return res;
        }
        if (!cloudUrl.isEmpty() && probeUrl(cloudUrl, cloudTok, 3000)) {
            res.node = NODE_CLOUD;
            res.url = cloudUrl;
            res.token = cloudTok;
            res.online = true;
            res.detail = "本地离线，已自动切换云端 Gateway";
            return res;
        }

        res.node = NODE_OFFLINE;
        res.url = !localUrl.isEmpty() ? localUrl : (!tailnetUrl.isEmpty() ? tailnetUrl : cloudUrl);
        res.token = (!localUrl.isEmpty() || !tailnetUrl.isEmpty()) ? localTok : cloudTok;
        res.online = false;
        res.detail = "本地与云端均不可达（离线模式）";
        return res;
    }

    public static String getLlmBaseUrl(SharedPreferences sp) {
        String u = normalizeUrl(sp.getString(KEY_LLM_BASE_URL, ""));
        return u.isEmpty() ? DEFAULT_LLM_BASE_URL : u;
    }

    public static String getLlmApiKey(SharedPreferences sp) {
        return sp.getString(KEY_LLM_API_KEY, "").trim();
    }

    public static String getLlmModel(SharedPreferences sp, String snapshotModel) {
        String m = sp.getString(KEY_LLM_MODEL, "").trim();
        if (!m.isEmpty()) {
            return m;
        }
        if (snapshotModel != null && !snapshotModel.trim().isEmpty()) {
            return snapshotModel.trim();
        }
        return DEFAULT_LLM_MODEL;
    }

    public static boolean hasDirectLlm(SharedPreferences sp) {
        return !getLlmApiKey(sp).isEmpty();
    }

    /** 构造 OpenAI 兼容 /chat/completions 完整端点；禁止明文 http 发往非回环地址。 */
    public static String buildChatCompletionsUrl(String rawBaseUrl) {
        String base = normalizeUrl(rawBaseUrl);
        if (base.isEmpty()) {
            base = DEFAULT_LLM_BASE_URL;
        }
        String low = base.toLowerCase(java.util.Locale.US);
        boolean isLoopback = low.startsWith("http://127.0.0.1") || low.startsWith("http://localhost");
        if (!low.startsWith("https://") && !isLoopback) {
            return "";
        }
        if (low.endsWith("/chat/completions")) {
            return base;
        }
        if (low.endsWith("/v1") || low.endsWith("/v1beta")) {
            return base + "/chat/completions";
        }
        return base + "/v1/chat/completions";
    }
}
