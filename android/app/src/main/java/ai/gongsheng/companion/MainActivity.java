package ai.gongsheng.companion;

import android.annotation.SuppressLint;
import android.app.Activity;
import android.app.AlertDialog;
import android.content.Intent;
import android.content.SharedPreferences;
import android.graphics.Color;
import android.graphics.Typeface;
import android.graphics.drawable.GradientDrawable;
import android.os.Build;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.view.Gravity;
import android.view.MotionEvent;
import android.view.View;
import android.view.ViewGroup;
import android.view.animation.DecelerateInterpolator;
import android.webkit.CookieManager;
import android.webkit.JavascriptInterface;
import android.webkit.WebResourceError;
import android.webkit.WebResourceRequest;
import android.webkit.WebResourceResponse;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.Button;
import android.widget.FrameLayout;
import android.widget.LinearLayout;
import android.widget.ScrollView;
import android.widget.TextView;
import android.widget.Toast;

import org.json.JSONArray;
import org.json.JSONObject;

import java.io.BufferedReader;
import java.io.InputStream;
import java.io.InputStreamReader;
import java.io.OutputStream;
import java.net.HttpURLConnection;
import java.net.URL;
import java.nio.charset.StandardCharsets;
import java.util.List;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;

/**
 * 鹤辞安卓壳（Phase 3 多节点版 v0.7）。
 *
 * 核心能力：
 *   1. 支持本地主机（WebUI）与云端 Gateway 双节点配置；
 *   2. 自动优选可用节点（auto 模式优先本地，不可达自动切云端）+ 顶栏一键手动切换；
 *   3. 明确显示当前连接节点与实时连通状态检测；
 *   4. 内置 SQLite 本地消息缓存与统一历史时间线（保留 source_node/session_id/event_id/
 *      occurred_at/record_type/sync_status 六大字段），后端重启或全离线均可回看；
 *   5. 云端模式原生展示统一时间线、Gateway 状态与待批审批操作。
 */
public class MainActivity extends Activity {

    private static final int ACCENT = 0xFF0866FF;
    private static final int OK_GREEN = 0xFF16A34A;
    private static final int WARN_AMBER = 0xFFD97706;
    private static final int PAPER = 0xFFF6F7FB;
    private static final int CARD_BG = 0xFFFFFFFF;
    private static final int INK = 0xFF1C1E21;
    private static final int DIM = 0xFF5F6266;

    private final Handler ui = new Handler(Looper.getMainLooper());
    private final ExecutorService netPool = Executors.newCachedThreadPool();
    private SharedPreferences prefs;
    private MobileHistoryStore historyStore;
    private DirectChatController directChatController;
    private NodeSetupController nodeSetupController;

    // 主界面容器
    private LinearLayout rootShell;
    private LinearLayout topBar;
    private TextView nodeStatusBadge;
    private Button btnSwitchNode;
    private Button btnDirectChat;
    private Button btnTimelineToggle;
    private FrameLayout contentSlot;
    private WebView web;
    private ScrollView timelineScroll;
    private LinearLayout timelineList;

    private String currentUrl;
    private String currentActiveNode = NodeConfigManager.NODE_OFFLINE;
    private boolean currentOnline = false;
    private boolean showingTimeline = false;
    private boolean showingDirectChat = false;
    private String timelineFilter = "";
    private boolean dialogShowing = false;
    private volatile boolean polling = false;

    private final Runnable healthTicker = new Runnable() {
        @Override
        public void run() {
            if (!polling) {
                return;
            }
            checkCurrentAndSyncAsync();
            ui.postDelayed(this, 20000);
        }
    };

    // ------------------------------------------------------------------ 生命周期

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        if (Build.VERSION.SDK_INT >= 23) {
            getWindow().setStatusBarColor(PAPER);
            getWindow().getDecorView().setSystemUiVisibility(View.SYSTEM_UI_FLAG_LIGHT_STATUS_BAR);
        }
        prefs = NodeConfigManager.prefs(this);
        historyStore = new MobileHistoryStore(this);
        initControllers();
        if (!NodeConfigManager.hasAnyNode(prefs) && !NodeConfigManager.hasDirectLlm(prefs)) {
            showConfig();
        } else {
            connectBestNode();
            ensurePush();
        }
    }

    @Override
    protected void onResume() {
        super.onResume();
        if (rootShell != null && (NodeConfigManager.hasAnyNode(prefs) || NodeConfigManager.hasDirectLlm(prefs))) {
            polling = true;
            ui.removeCallbacks(healthTicker);
            ui.postDelayed(healthTicker, 1500);
        }
    }

    @Override
    protected void onPause() {
        super.onPause();
        polling = false;
        ui.removeCallbacks(healthTicker);
    }

    private void initControllers() {
        nodeSetupController = new NodeSetupController(this, prefs, historyStore, new NodeSetupController.Host() {
            @Override
            public void onConfigSaved() {
                ensurePush();
                connectBestNode();
            }

            @Override
            public void onViewOfflineTimeline() {
                ensureShell();
                currentActiveNode = NodeConfigManager.NODE_OFFLINE;
                currentOnline = false;
                updateTopBar();
                showTimelinePanel();
            }

            @Override
            public int dp(int v) {
                return MainActivity.this.dp(v);
            }
        });
        directChatController = new DirectChatController(this, ui, prefs, historyStore, new DirectChatController.Host() {
            @Override
            public void openConfig() {
                showConfig();
            }

            @Override
            public void switchContentAnimated(View target) {
                MainActivity.this.switchContentAnimated(target);
            }

            @Override
            public void onDirectTurnSaved() {
                updateTopBar();
            }

            @Override
            public int dp(int v) {
                return MainActivity.this.dp(v);
            }
        });
    }

    // ------------------------------------------------------------------ 配置页

    private void showConfig() {
        polling = false;
        ui.removeCallbacks(healthTicker);
        setContentView(nodeSetupController.buildConfigView());
        if (getActionBar() != null) {
            getActionBar().show();
        }
    }

    /** 开启/关闭内置推送：topic 非空 → 前台服务常驻订阅 ntfy 流；空 → 停止。 */
    private void ensurePush() {
        String topic = prefs.getString(NodeConfigManager.KEY_PUSH, "");
        Intent i = new Intent(this, NtfyService.class);
        if (topic.isEmpty()) {
            stopService(i);
            return;
        }
        if (Build.VERSION.SDK_INT >= 33 && checkSelfPermission(
                android.Manifest.permission.POST_NOTIFICATIONS)
                != android.content.pm.PackageManager.PERMISSION_GRANTED) {
            requestPermissions(new String[]{android.Manifest.permission.POST_NOTIFICATIONS}, 7);
        }
        if (Build.VERSION.SDK_INT >= 26) {
            startForegroundService(i);
        } else {
            startService(i);
        }
    }

    // ------------------------------------------------------------------ 主壳与节点切换

    private void ensureShell() {
        if (rootShell != null) {
            setContentView(rootShell);
            if (getActionBar() != null) {
                getActionBar().hide();
            }
            return;
        }
        rootShell = new LinearLayout(this);
        rootShell.setOrientation(LinearLayout.VERTICAL);
        rootShell.setBackgroundColor(PAPER);

        // 顶部悬浮胶囊栏（离线/直连/时间线兜底时显示；本地 WebUI 加载后自动隐去，由抽屉接管）
        topBar = new LinearLayout(this);
        topBar.setOrientation(LinearLayout.HORIZONTAL);
        topBar.setGravity(Gravity.CENTER_VERTICAL);
        GradientDrawable pillBg = new GradientDrawable();
        pillBg.setColor(0xEBFFFFFF);
        pillBg.setCornerRadius(dp(22));
        pillBg.setStroke(1, 0x141D2230);
        topBar.setBackground(pillBg);
        if (Build.VERSION.SDK_INT >= 21) {
            topBar.setElevation(dp(2));
        }
        topBar.setPadding(dp(12), dp(6), dp(8), dp(6));

        nodeStatusBadge = new TextView(this);
        nodeStatusBadge.setTextSize(11);
        nodeStatusBadge.setTypeface(null, Typeface.BOLD);
        nodeStatusBadge.setTextColor(INK);
        nodeStatusBadge.setSingleLine(true);
        nodeStatusBadge.setEllipsize(android.text.TextUtils.TruncateAt.END);
        LinearLayout.LayoutParams badgeLp = new LinearLayout.LayoutParams(
                0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f);
        topBar.addView(nodeStatusBadge, badgeLp);

        btnSwitchNode = makeTopBarBtn("切换");
        btnSwitchNode.setOnClickListener(v -> showNodeSwitchDialog());
        topBar.addView(btnSwitchNode);

        btnDirectChat = makeTopBarBtn("直连");
        btnDirectChat.setOnClickListener(v -> showDirectChatPanel());
        topBar.addView(btnDirectChat);

        btnTimelineToggle = makeTopBarBtn("时间线");
        btnTimelineToggle.setOnClickListener(v -> {
            if ((showingTimeline || showingDirectChat) && NodeConfigManager.NODE_LOCAL.equals(currentActiveNode) && currentOnline) {
                showWebPanel();
            } else {
                showTimelinePanel();
            }
        });
        topBar.addView(btnTimelineToggle);

        Button btnSetup = makeTopBarBtn("连接");
        btnSetup.setOnClickListener(v -> showConfig());
        topBar.addView(btnSetup);

        LinearLayout.LayoutParams barLp = new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT);
        barLp.setMargins(dp(12), dp(8), dp(12), dp(6));
        rootShell.addView(topBar, barLp);

        contentSlot = new FrameLayout(this);
        rootShell.addView(contentSlot, new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, 0, 1f));

        setContentView(rootShell);
        if (getActionBar() != null) {
            getActionBar().hide();
        }
    }

    private Button makeTopBarBtn(String text) {
        Button b = new Button(this);
        b.setText(text);
        b.setTextSize(11);
        b.setTypeface(null, Typeface.BOLD);
        b.setTextColor(0xFF0356C9);
        GradientDrawable chipBg = new GradientDrawable();
        chipBg.setColor(0xFFEEF3FB);
        chipBg.setCornerRadius(dp(14));
        b.setBackground(chipBg);
        b.setMinWidth(0);
        b.setMinimumWidth(0);
        b.setMinHeight(0);
        b.setMinimumHeight(0);
        b.setPadding(dp(9), dp(5), dp(9), dp(5));
        LinearLayout.LayoutParams lp = new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT);
        lp.leftMargin = dp(4);
        b.setLayoutParams(lp);
        b.setOnTouchListener((v, ev) -> {
            if (ev.getAction() == MotionEvent.ACTION_DOWN) {
                v.animate().scaleX(0.93f).scaleY(0.93f).setDuration(90).start();
            } else if (ev.getAction() == MotionEvent.ACTION_UP || ev.getAction() == MotionEvent.ACTION_CANCEL) {
                v.animate().scaleX(1f).scaleY(1f).setDuration(140).start();
            }
            return false;
        });
        return b;
    }

    private void switchContentAnimated(View target) {
        contentSlot.removeAllViews();
        if (target == null) {
            return;
        }
        target.setAlpha(0f);
        target.setTranslationY(dp(10));
        contentSlot.addView(target, new FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT));
        target.animate()
                .alpha(1f)
                .translationY(0f)
                .setDuration(220)
                .setInterpolator(new DecelerateInterpolator())
                .start();
    }

    private void updateTopBar() {
        if (nodeStatusBadge == null) {
            return;
        }
        String mode = NodeConfigManager.getMode(prefs);
        String nodeLabel;
        int color;
        if (NodeConfigManager.NODE_LOCAL.equals(currentActiveNode)) {
            nodeLabel = currentOnline ? "● 本地主机 · 在线" : "○ 本地主机 · 探测中";
            color = currentOnline ? OK_GREEN : WARN_AMBER;
        } else if (NodeConfigManager.NODE_CLOUD.equals(currentActiveNode)) {
            nodeLabel = currentOnline ? "● 云端 Gateway · 在线" : "○ 云端 Gateway · 探测中";
            color = currentOnline ? ACCENT : WARN_AMBER;
        } else {
            int pend = historyStore.pendingSyncCount();
            if (NodeConfigManager.hasDirectLlm(prefs)) {
                nodeLabel = "⚡ 独立直连" + (pend > 0 ? "（待同步" + pend + "）" : "");
                color = ACCENT;
            } else {
                nodeLabel = "○ 离线缓存（" + historyStore.count() + " 条）";
                color = WARN_AMBER;
            }
        }
        if (NodeConfigManager.MODE_AUTO.equals(mode)) {
            nodeLabel += " [自动]";
        }
        nodeStatusBadge.setText(nodeLabel);
        nodeStatusBadge.setTextColor(color);
        if (btnTimelineToggle != null) {
            btnTimelineToggle.setText(
                    ((showingTimeline || showingDirectChat) && NodeConfigManager.NODE_LOCAL.equals(currentActiveNode) && currentOnline)
                            ? "回对话" : "时间线");
        }
        if (web != null && !showingTimeline && !showingDirectChat) {
            ui.post(() -> {
                if (web != null) {
                    web.evaluateJavascript("window.__syncNativeNodeUi && window.__syncNativeNodeUi()", null);
                }
            });
        }
    }

    private void connectBestNode() {
        ensureShell();
        currentActiveNode = NodeConfigManager.getActiveNode(prefs);
        currentOnline = false;
        updateTopBar();
        polling = true;
        ui.removeCallbacks(healthTicker);

        new Thread(() -> {
            NodeConfigManager.ProbeResult res = NodeConfigManager.resolveBestNode(prefs);
            ui.post(() -> applyResolvedNode(res));
        }, "heci-node-probe").start();
    }

    private void applyResolvedNode(NodeConfigManager.ProbeResult res) {
        currentActiveNode = res.node;
        currentOnline = res.online;
        currentUrl = res.url;
        NodeConfigManager.setActiveNode(prefs, res.node);
        updateTopBar();

        // 统一前端外壳：无论切到本地、Tailscale、云端还是离线直连，始终保持同一套苹果毛玻璃 WebUI 界面
        boolean firstLoad = (web == null);
        openUnifiedWebShell();

        if (NodeConfigManager.NODE_LOCAL.equals(res.node) && res.online) {
            syncHistoryFromNodeAsync(res.url, res.token, "heci_001_dsh");
        } else if (NodeConfigManager.NODE_CLOUD.equals(res.node) && res.online) {
            syncHistoryFromNodeAsync(res.url, res.token, "heci_001_muse");
        }
        if (!firstLoad && web != null) {
            web.evaluateJavascript(
                    "window.__syncNativeNodeUi && window.__syncNativeNodeUi(); if(window.refreshStatus) refreshStatus(true); if(window.loadHistory) loadHistory();",
                    null);
        }
        ui.postDelayed(healthTicker, 20000);
    }

    private void showNodeSwitchDialog() {
        String[] labels = {
                "自动优选（局域网 -> Tailscale -> 云端 -> 直连）",
                "手动指定：本地主机",
                "手动指定：云端 Gateway",
                "强制手机离线直连大模型",
                "立即重测连通性"
        };
        new AlertDialog.Builder(this)
                .setTitle("节点连接切换（不改变界面）")
                .setItems(labels, (d, idx) -> {
                    if (idx == 0) {
                        prefs.edit().putString(NodeConfigManager.KEY_NODE_MODE, NodeConfigManager.MODE_AUTO).apply();
                    } else if (idx == 1) {
                        prefs.edit().putString(NodeConfigManager.KEY_NODE_MODE, NodeConfigManager.MODE_LOCAL).apply();
                    } else if (idx == 2) {
                        prefs.edit().putString(NodeConfigManager.KEY_NODE_MODE, NodeConfigManager.MODE_CLOUD).apply();
                    } else if (idx == 3) {
                        prefs.edit().putString(NodeConfigManager.KEY_NODE_MODE, NodeConfigManager.MODE_OFFLINE).apply();
                    }
                    connectBestNode();
                })
                .setNegativeButton("取消", null)
                .show();
    }

    // ------------------------------------------------------------------ 统一 WebView 前端外壳（节点无感切换）

    @SuppressLint("SetJavaScriptEnabled")
    private void openUnifiedWebShell() {
        if (web == null) {
            web = new WebView(this);
            web.getSettings().setJavaScriptEnabled(true);
            web.getSettings().setDomStorageEnabled(true);
            web.setBackgroundColor(PAPER);
            web.addJavascriptInterface(new HeciNativeBridge(), "HeciNative");
            web.setWebViewClient(new WebViewClient() {
                @Override
                public WebResourceResponse shouldInterceptRequest(WebView view, WebResourceRequest req) {
                    String u = req.getUrl() != null ? req.getUrl().toString() : "";
                    if (u.startsWith("https://heci.local/")) {
                        String path = req.getUrl().getPath();
                        if (path == null || path.isEmpty() || "/".equals(path)) {
                            path = "/webui.html";
                        }
                        if (path.startsWith("/uploads/")) {
                            return proxyRemoteAsset(path);
                        }
                        if ("/webui.html".equals(path) || "/webui.css".equals(path)
                                || "/webui.js".equals(path) || "/webui_assessment.js".equals(path)
                                || "/icon-192.png".equals(path)) {
                            return serveLocalAsset(path.substring(1));
                        }
                    }
                    return super.shouldInterceptRequest(view, req);
                }

                @Override
                public void onPageFinished(WebView view, String loadedUrl) {
                    super.onPageFinished(view, loadedUrl);
                    view.evaluateJavascript("window.__syncNativeNodeUi && window.__syncNativeNodeUi()", null);
                }
            });
            showWebPanel();
            web.loadUrl("https://heci.local/");
        } else {
            showWebPanel();
        }
    }

    private WebResourceResponse serveLocalAsset(String fileName) {
        try {
            InputStream is = getAssets().open("webui/" + fileName);
            String mime = "application/octet-stream";
            if (fileName.endsWith(".html")) {
                mime = "text/html";
            } else if (fileName.endsWith(".css")) {
                mime = "text/css";
            } else if (fileName.endsWith(".js")) {
                mime = "application/javascript";
            } else if (fileName.endsWith(".png")) {
                mime = "image/png";
            }
            return new WebResourceResponse(mime, "UTF-8", is);
        } catch (Exception e) {
            return null;
        }
    }

    private WebResourceResponse proxyRemoteAsset(String path) {
        try {
            String base = NodeConfigManager.getNodeUrl(prefs, NodeConfigManager.NODE_LOCAL);
            if (base.isEmpty()) {
                return null;
            }
            String tok = NodeConfigManager.getNodeToken(prefs, NodeConfigManager.NODE_LOCAL);
            HttpURLConnection c = (HttpURLConnection) new URL(base + path).openConnection();
            c.setConnectTimeout(3000);
            c.setReadTimeout(8000);
            if (!tok.isEmpty()) {
                c.setRequestProperty("Cookie", "xiaoman_token=" + tok);
            }
            int code = c.getResponseCode();
            if (code >= 200 && code < 300) {
                String ct = c.getContentType();
                if (ct == null || ct.isEmpty()) {
                    ct = "image/jpeg";
                }
                return new WebResourceResponse(ct, null, c.getInputStream());
            }
            c.disconnect();
        } catch (Exception ignored) {
        }
        return null;
    }

    private final class HeciNativeBridge {
        @JavascriptInterface
        public String getStatusLabel() {
            return nodeStatusBadge != null ? String.valueOf(nodeStatusBadge.getText()) : "本地主机";
        }

        @JavascriptInterface
        public String getNodeInfoJson() {
            try {
                String mode = NodeConfigManager.getMode(prefs);
                int pend = historyStore.pendingSyncCount();
                String shortLbl;
                if (NodeConfigManager.NODE_LOCAL.equals(currentActiveNode)) {
                    shortLbl = currentOnline ? "本地在线" : "本地探测中";
                } else if (NodeConfigManager.NODE_CLOUD.equals(currentActiveNode)) {
                    shortLbl = currentOnline ? "云端在线" : "云端探测中";
                } else {
                    shortLbl = NodeConfigManager.hasDirectLlm(prefs)
                            ? ("直连" + (pend > 0 ? "·待同步" + pend : ""))
                            : "离线只读";
                }
                return new org.json.JSONObject()
                        .put("node", currentActiveNode)
                        .put("online", currentOnline)
                        .put("mode", mode)
                        .put("short_label", shortLbl)
                        .put("status_label", getStatusLabel())
                        .put("pending_sync", pend)
                        .toString();
            } catch (Exception e) {
                return "{}";
            }
        }

        @JavascriptInterface
        public void apiCallAsync(String reqId, String method, String pathWithQuery, String bodyJson) {
            final String activeNodeSnapshot = currentActiveNode;
            final boolean onlineSnapshot = currentOnline;
            final String urlSnapshot = currentUrl;
            netPool.execute(() -> {
                UnifiedNodeTransport.ApiResponse resp = UnifiedNodeTransport.dispatch(
                        prefs, historyStore, activeNodeSnapshot, onlineSnapshot, urlSnapshot,
                        method, pathWithQuery, bodyJson);
                String quoted = org.json.JSONObject.quote(resp.body == null ? "{}" : resp.body);
                String js = "window.__onNativeApiResp && window.__onNativeApiResp("
                        + org.json.JSONObject.quote(reqId) + "," + resp.status + "," + quoted + ")";
                ui.post(() -> {
                    if (web != null) {
                        web.evaluateJavascript(js, null);
                    }
                    updateTopBar();
                });
            });
        }

        @JavascriptInterface
        public void switchNodeMode(String mode) {
            prefs.edit().putString(NodeConfigManager.KEY_NODE_MODE,
                    mode == null || mode.isEmpty() ? NodeConfigManager.MODE_AUTO : mode).apply();
            ui.post(MainActivity.this::connectBestNode);
        }

        @JavascriptInterface
        public void reconnectNow() {
            ui.post(MainActivity.this::connectBestNode);
        }

        @JavascriptInterface
        public void openSwitchNode() {
            ui.post(MainActivity.this::showNodeSwitchDialog);
        }

        @JavascriptInterface
        public void openDirectChat() {
            switchNodeMode(NodeConfigManager.MODE_OFFLINE);
        }

        @JavascriptInterface
        public void openTimeline() {
            ui.post(MainActivity.this::showTimelinePanel);
        }

        @JavascriptInterface
        public void openConfig() {
            ui.post(MainActivity.this::showConfig);
        }
    }

    private void onLocalWebLoadError(String desc) {
        if (NodeConfigManager.MODE_AUTO.equals(NodeConfigManager.getMode(prefs))
                && !prefs.getString(NodeConfigManager.KEY_CLOUD_URL, "").isEmpty()) {
            connectBestNode();
            return;
        }
        currentOnline = false;
        if (topBar != null) {
            topBar.setVisibility(View.VISIBLE);
        }
        updateTopBar();
        showFailDialog(desc);
    }

    private void showWebPanel() {
        showingTimeline = false;
        showingDirectChat = false;
        if (topBar != null) {
            topBar.setVisibility(View.GONE);
        }
        switchContentAnimated(web);
        updateTopBar();
    }

    // ------------------------------------------------------------------ 脱离电脑：手机直连大模型对话

    private void showDirectChatPanel() {
        showingTimeline = false;
        showingDirectChat = true;
        if (topBar != null) {
            topBar.setVisibility(View.VISIBLE);
        }
        directChatController.show();
        updateTopBar();
    }

    // ------------------------------------------------------------------ 统一历史时间线 + 云端面板

    private void showTimelinePanel() {
        showingTimeline = true;
        showingDirectChat = false;
        if (topBar != null) {
            topBar.setVisibility(View.VISIBLE);
        }
        contentSlot.removeAllViews();

        LinearLayout wrap = new LinearLayout(this);
        wrap.setOrientation(LinearLayout.VERTICAL);
        wrap.setBackgroundColor(PAPER);

        // 来源过滤栏（全部 / 本地 / Muse）
        LinearLayout filterBar = new LinearLayout(this);
        filterBar.setOrientation(LinearLayout.HORIZONTAL);
        filterBar.setPadding(dp(10), dp(8), dp(10), dp(6));
        filterBar.addView(makeFilterBtn("全部节点", ""));
        filterBar.addView(makeFilterBtn("本地 (dsh)", "heci_001_dsh"));
        filterBar.addView(makeFilterBtn("云端 (muse)", "heci_001_muse"));

        Button refreshBtn = makeTopBarBtn("刷新同步");
        refreshBtn.setOnClickListener(v -> {
            String url = NodeConfigManager.getNodeUrl(prefs, currentActiveNode);
            String tok = NodeConfigManager.getNodeToken(prefs, currentActiveNode);
            syncHistoryFromNodeAsync(url, tok,
                    NodeConfigManager.NODE_CLOUD.equals(currentActiveNode) ? "heci_001_muse" : "heci_001_dsh");
        });
        filterBar.addView(refreshBtn);
        wrap.addView(filterBar);

        timelineScroll = new ScrollView(this);
        timelineList = new LinearLayout(this);
        timelineList.setOrientation(LinearLayout.VERTICAL);
        timelineList.setPadding(dp(10), dp(4), dp(10), dp(16));
        timelineScroll.addView(timelineList);
        wrap.addView(timelineScroll, new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, 0, 1f));

        switchContentAnimated(wrap);
        renderTimelineEntries();
        updateTopBar();

        if (NodeConfigManager.NODE_CLOUD.equals(currentActiveNode) && currentOnline) {
            fetchCloudApprovalsAsync();
        }
    }

    private Button makeFilterBtn(String label, final String filterValue) {
        Button b = new Button(this);
        b.setText(label);
        b.setTextSize(11);
        b.setMinWidth(0);
        b.setMinimumWidth(0);
        boolean active = filterValue.equals(timelineFilter);
        b.setTextColor(active ? Color.WHITE : ACCENT);
        b.setBackgroundColor(active ? ACCENT : CARD_BG);
        b.setPadding(dp(8), dp(4), dp(8), dp(4));
        LinearLayout.LayoutParams lp = new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT);
        lp.rightMargin = dp(6);
        b.setLayoutParams(lp);
        b.setOnClickListener(v -> {
            timelineFilter = filterValue;
            showTimelinePanel();
        });
        return b;
    }

    private void renderTimelineEntries() {
        if (timelineList == null) {
            return;
        }
        timelineList.removeAllViews();
        List<MobileHistoryStore.TimelineEntry> entries =
                historyStore.listTimeline(120, timelineFilter);
        if (entries.isEmpty()) {
            TextView empty = new TextView(this);
            empty.setText("暂无缓存的历史记录。连接本地或云端节点后会自动同步到此。");
            empty.setTextColor(DIM);
            empty.setTextSize(13);
            empty.setPadding(dp(8), dp(20), dp(8), dp(8));
            timelineList.addView(empty);
            return;
        }
        for (MobileHistoryStore.TimelineEntry e : entries) {
            LinearLayout card = new LinearLayout(this);
            card.setOrientation(LinearLayout.VERTICAL);
            card.setBackgroundColor(CARD_BG);
            card.setPadding(dp(12), dp(10), dp(12), dp(10));
            LinearLayout.LayoutParams lp = new LinearLayout.LayoutParams(
                    ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT);
            lp.bottomMargin = dp(8);
            card.setLayoutParams(lp);

            TextView meta = new TextView(this);
            meta.setText("[" + e.sourceNode + "] · " + e.recordType
                    + " · " + e.syncStatus + "\n"
                    + "会话:" + e.sessionId + " · 事件:" + e.eventId + " · " + e.occurredAt);
            meta.setTextSize(10);
            meta.setTextColor(ACCENT);
            card.addView(meta);

            if (e.userText != null && !e.userText.isEmpty()) {
                TextView u = new TextView(this);
                u.setText("我：" + e.userText);
                u.setTextSize(13);
                u.setTextColor(INK);
                u.setPadding(0, dp(4), 0, 0);
                card.addView(u);
            }
            if (e.assistantText != null && !e.assistantText.isEmpty()) {
                TextView a = new TextView(this);
                a.setText((e.userText != null && !e.userText.isEmpty() ? "鹤辞：" : "") + e.assistantText);
                a.setTextSize(13);
                a.setTextColor(DIM);
                a.setPadding(0, dp(4), 0, 0);
                card.addView(a);
            }
            timelineList.addView(card);
        }
    }

    private void fetchCloudApprovalsAsync() {
        final String url = NodeConfigManager.getNodeUrl(prefs, NodeConfigManager.NODE_CLOUD);
        final String tok = NodeConfigManager.getNodeToken(prefs, NodeConfigManager.NODE_CLOUD);
        if (url.isEmpty()) {
            return;
        }
        new Thread(() -> {
            JSONObject resp = httpGetJson(url + "/api/approvals/list?status=pending&limit=20", tok);
            if (resp == null || !resp.optBoolean("ok", false)) {
                return;
            }
            JSONArray apvs = resp.optJSONArray("approvals");
            if (apvs == null || apvs.length() == 0) {
                return;
            }
            ui.post(() -> addCloudApprovalsBanner(apvs, url, tok));
        }, "heci-cloud-apv").start();
    }

    private void addCloudApprovalsBanner(JSONArray apvs, String url, String tok) {
        if (timelineList == null) {
            return;
        }
        for (int i = apvs.length() - 1; i >= 0; i--) {
            JSONObject a = apvs.optJSONObject(i);
            if (a == null) {
                continue;
            }
            final String aid = a.optString("approval_id", "");
            LinearLayout box = new LinearLayout(this);
            box.setOrientation(LinearLayout.VERTICAL);
            box.setBackgroundColor(0xFFFFFBEB);
            box.setPadding(dp(12), dp(10), dp(12), dp(10));
            LinearLayout.LayoutParams lp = new LinearLayout.LayoutParams(
                    ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT);
            lp.bottomMargin = dp(8);
            box.setLayoutParams(lp);

            TextView tv = new TextView(this);
            tv.setText("⏸ 待审批 [" + aid + "] " + a.optString("action") + " " + a.optString("target")
                    + "\n理由：" + a.optString("reason", "-"));
            tv.setTextSize(12);
            tv.setTextColor(INK);
            box.addView(tv);

            LinearLayout btns = new LinearLayout(this);
            btns.setOrientation(LinearLayout.HORIZONTAL);
            Button okBtn = makeTopBarBtn("批准");
            okBtn.setOnClickListener(v -> sendCloudApproval(url, tok, aid, "approve"));
            Button noBtn = makeTopBarBtn("拒绝");
            noBtn.setTextColor(0xFFDC2626);
            noBtn.setOnClickListener(v -> sendCloudApproval(url, tok, aid, "deny"));
            btns.addView(okBtn);
            btns.addView(noBtn);
            box.addView(btns);
            timelineList.addView(box, 0);
        }
    }

    private void sendCloudApproval(String url, String tok, String aid, String decision) {
        new Thread(() -> {
            try {
                JSONObject body = new JSONObject();
                body.put("approval_id", aid);
                body.put("decision", decision);
                body.put("decided_by", "boss-phone");
                JSONObject r = httpPostJson(url + "/api/approvals/decide", tok, body.toString());
                boolean ok = r != null && r.optBoolean("ok", false);
                ui.post(() -> {
                    Toast.makeText(this, ok ? "审批已提交" : "审批失败", Toast.LENGTH_SHORT).show();
                    showTimelinePanel();
                });
            } catch (Exception e) {
                ui.post(() -> Toast.makeText(this, "审批失败：" + e.getMessage(), Toast.LENGTH_SHORT).show());
            }
        }).start();
    }

    // ------------------------------------------------------------------ 后台探测与历史同步

    private void checkCurrentAndSyncAsync() {
        new Thread(() -> {
            String mode = NodeConfigManager.getMode(prefs);
            if (NodeConfigManager.MODE_AUTO.equals(mode)) {
                NodeConfigManager.ProbeResult res = NodeConfigManager.resolveBestNode(prefs);
                boolean nodeChanged = !res.node.equals(currentActiveNode);
                boolean statusChanged = res.online != currentOnline;
                if (nodeChanged || statusChanged) {
                    ui.post(() -> applyResolvedNode(res));
                } else if (res.online) {
                    String defSrc = NodeConfigManager.NODE_CLOUD.equals(res.node) ? "heci_001_muse" : "heci_001_dsh";
                    syncHistoryInternal(res.url, res.token, defSrc);
                }
            } else {
                String url = NodeConfigManager.getNodeUrl(prefs, currentActiveNode);
                String tok = NodeConfigManager.getNodeToken(prefs, currentActiveNode);
                boolean ok = NodeConfigManager.probeUrl(url, tok, 2500);
                if (ok != currentOnline) {
                    ui.post(() -> {
                        currentOnline = ok;
                        updateTopBar();
                    });
                }
                if (ok) {
                    String defSrc = NodeConfigManager.NODE_CLOUD.equals(currentActiveNode) ? "heci_001_muse" : "heci_001_dsh";
                    syncHistoryInternal(url, tok, defSrc);
                }
            }
        }, "heci-bg-sync").start();
    }

    private void syncHistoryFromNodeAsync(final String url, final String tok, final String defaultSource) {
        if (url == null || url.isEmpty()) {
            return;
        }
        new Thread(() -> syncHistoryInternal(url, tok, defaultSource), "heci-hist-sync").start();
    }

    private void syncHistoryInternal(String url, String tok, String defaultSource) {
        JSONObject hist = httpGetJson(url + "/api/history", tok);
        if (hist != null && hist.optBoolean("ok", false)) {
            int n = historyStore.upsertFromHistoryJson(defaultSource, hist);
            if (n > 0 && showingTimeline) {
                ui.post(this::renderTimelineEntries);
            }
        }
        if ("heci_001_dsh".equals(defaultSource)) {
            // 拉取只读人设与核心记忆快照（绝不含密钥），供脱离电脑离线直连使用
            JSONObject snap = httpGetJson(url + "/api/mobile/snapshot", tok);
            if (snap != null && snap.optBoolean("ok", false)) {
                historyStore.putKv("persona_prompt", snap.optString("persona_prompt", ""));
                historyStore.putKv("persona_name", snap.optString("persona_name", ""));
                historyStore.putKv("snapshot_model", snap.optString("model", ""));
                historyStore.putKv("snapshot_base_url", snap.optString("base_url", ""));
                historyStore.putKv("snapshot_at", String.valueOf(System.currentTimeMillis()));
                JSONArray hl = snap.optJSONArray("memory_highlights");
                if (hl != null && hl.length() > 0) {
                    StringBuilder sb = new StringBuilder();
                    for (int i = 0; i < hl.length(); i++) {
                        String line = hl.optString(i, "").trim();
                        if (!line.isEmpty()) {
                            sb.append("· ").append(line).append("\n");
                        }
                    }
                    historyStore.putKv("memory_highlights", sb.toString().trim());
                }
                historyStore.putKv("snapshot_at", new java.text.SimpleDateFormat("yyyy-MM-dd'T'HH:mm", java.util.Locale.US).format(new java.util.Date()));
            }

            // 若有手机直连期间产生但尚未补传的对话，自动上传回本地核心账本
            List<MobileHistoryStore.TimelineEntry> pend = historyStore.listPendingSync(20);
            if (!pend.isEmpty()) {
                try {
                    JSONArray arr = new JSONArray();
                    for (MobileHistoryStore.TimelineEntry e : pend) {
                        arr.put(new JSONObject()
                                .put("event_id", e.eventId)
                                .put("occurred_at", e.occurredAt)
                                .put("user", e.userText == null ? "" : e.userText)
                                .put("assistant", e.assistantText == null ? "" : e.assistantText)
                                .put("session_id", e.sessionId));
                    }
                    JSONObject req = new JSONObject().put("turns", arr);
                    JSONObject resp = httpPostJson(url + "/api/mobile/sync-turns", tok, req.toString());
                    if (resp != null && resp.optBoolean("ok", false)) {
                        JSONArray ids = resp.optJSONArray("synced_ids");
                        if (ids != null && ids.length() > 0) {
                            List<String> okIds = new java.util.ArrayList<>();
                            for (int i = 0; i < ids.length(); i++) {
                                okIds.add(ids.optString(i));
                            }
                            historyStore.markSynced(okIds);
                            final int cnt = okIds.size();
                            ui.post(() -> {
                                updateTopBar();
                                directChatController.updateBannerText();
                                Toast.makeText(this, "已自动补传 " + cnt + " 条手机直连对话至电脑", Toast.LENGTH_SHORT).show();
                            });
                        }
                    }
                } catch (Exception ignored) {
                }
            }
        }
    }

    private static JSONObject httpGetJson(String fullUrl, String token) {
        HttpURLConnection c = null;
        try {
            c = (HttpURLConnection) new URL(fullUrl).openConnection();
            c.setRequestMethod("GET");
            c.setConnectTimeout(4000);
            c.setReadTimeout(6000);
            if (token != null && !token.isEmpty()) {
                c.setRequestProperty("Cookie", "xiaoman_token=" + token);
                c.setRequestProperty("Authorization", "Bearer " + token);
            }
            int code = c.getResponseCode();
            if (code < 200 || code >= 300) {
                return null;
            }
            StringBuilder sb = new StringBuilder();
            try (BufferedReader in = new BufferedReader(
                    new InputStreamReader(c.getInputStream(), StandardCharsets.UTF_8))) {
                String line;
                while ((line = in.readLine()) != null) {
                    sb.append(line);
                }
            }
            return new JSONObject(sb.toString());
        } catch (Exception e) {
            return null;
        } finally {
            if (c != null) {
                c.disconnect();
            }
        }
    }

    private static JSONObject httpPostJson(String fullUrl, String token, String bodyJson) {
        HttpURLConnection c = null;
        try {
            c = (HttpURLConnection) new URL(fullUrl).openConnection();
            c.setRequestMethod("POST");
            c.setConnectTimeout(5000);
            c.setReadTimeout(6000);
            c.setDoOutput(true);
            c.setRequestProperty("Content-Type", "application/json; charset=utf-8");
            c.setRequestProperty("X-Xiaoman-Request", "1");
            if (token != null && !token.isEmpty()) {
                c.setRequestProperty("Cookie", "xiaoman_token=" + token);
                c.setRequestProperty("Authorization", "Bearer " + token);
            }
            try (OutputStream os = c.getOutputStream()) {
                os.write(bodyJson.getBytes(StandardCharsets.UTF_8));
            }
            int code = c.getResponseCode();
            if (code < 200 || code >= 300) {
                return null;
            }
            StringBuilder sb = new StringBuilder();
            try (BufferedReader in = new BufferedReader(
                    new InputStreamReader(c.getInputStream(), StandardCharsets.UTF_8))) {
                String line;
                while ((line = in.readLine()) != null) {
                    sb.append(line);
                }
            }
            return new JSONObject(sb.toString());
        } catch (Exception e) {
            return null;
        } finally {
            if (c != null) {
                c.disconnect();
            }
        }
    }

    /** 连接失败弹窗：给出「重试 / 查看离线时间线 / 重新配置」。 */
    private void showFailDialog(String detail) {
        if (dialogShowing) {
            return;
        }
        dialogShowing = true;
        new AlertDialog.Builder(this)
                .setTitle(R.string.dialog_title)
                .setMessage((detail == null ? "" : detail) + getString(R.string.dialog_msg_suffix))
                .setPositiveButton(R.string.dialog_retry, (d, w) -> {
                    dialogShowing = false;
                    connectBestNode();
                })
                .setNeutralButton("直连聊/缓存", (d, w) -> {
                    dialogShowing = false;
                    showDirectChatPanel();
                })
                .setNegativeButton(R.string.dialog_reconfig, (d, w) -> {
                    dialogShowing = false;
                    showConfig();
                })
                .setOnCancelListener(d -> dialogShowing = false)
                .show();
    }

    // ------------------------------------------------------------------ 导航

    @Override
    public boolean onCreateOptionsMenu(android.view.Menu menu) {
        menu.add(0, 1, 0, "切换节点");
        menu.add(0, 2, 1, R.string.menu_reconfig);
        return true;
    }

    @Override
    public boolean onOptionsItemSelected(android.view.MenuItem item) {
        if (item.getItemId() == 1) {
            showNodeSwitchDialog();
        } else {
            showConfig();
        }
        return true;
    }

    @Override
    public boolean onKeyDown(int keyCode, android.view.KeyEvent event) {
        if (keyCode == android.view.KeyEvent.KEYCODE_BACK && web != null
                && !showingTimeline && web.canGoBack()) {
            web.goBack();
            return true;
        }
        return super.onKeyDown(keyCode, event);
    }

    private int dp(int v) {
        return Math.round(v * getResources().getDisplayMetrics().density);
    }
}
