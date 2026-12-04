package ai.gongsheng.companion;

import android.app.Activity;
import android.content.SharedPreferences;
import android.graphics.Color;
import android.graphics.drawable.GradientDrawable;
import android.os.Handler;
import android.view.View;
import android.view.ViewGroup;
import android.widget.Button;
import android.widget.EditText;
import android.widget.LinearLayout;
import android.widget.ScrollView;
import android.widget.TextView;
import android.widget.Toast;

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
 * 手机离线直连对话控制器（从 MainActivity 拆出）。
 * 电脑关机/断网时直接使用本地存储的记忆快照与 HTTPS LLM 直连对话，联网后自动补传主脑。
 */
final class DirectChatController {

    interface Host {
        void openConfig();
        void switchContentAnimated(View target);
        void onDirectTurnSaved();
        int dp(int v);
    }

    private static final int ACCENT = 0xFF0866FF;
    private static final int PAPER = 0xFFF6F7FB;
    private static final int CARD_BG = 0xFFFFFFFF;
    private static final int INK = 0xFF1C1E21;
    private static final int DIM = 0xFF5F6266;

    private final Activity ctx;
    private final Handler ui;
    private final SharedPreferences prefs;
    private final MobileHistoryStore historyStore;
    private final Host host;

    private ScrollView directChatScroll;
    private LinearLayout directChatList;
    private TextView directBanner;
    private EditText directInput;
    private Button directSendBtn;

    DirectChatController(Activity ctx, Handler ui, SharedPreferences prefs,
                         MobileHistoryStore historyStore, Host host) {
        this.ctx = ctx;
        this.ui = ui;
        this.prefs = prefs;
        this.historyStore = historyStore;
        this.host = host;
    }

    void show() {
        LinearLayout wrap = new LinearLayout(ctx);
        wrap.setOrientation(LinearLayout.VERTICAL);
        wrap.setBackgroundColor(PAPER);

        directBanner = new TextView(ctx);
        directBanner.setTextSize(11);
        directBanner.setTextColor(ACCENT);
        directBanner.setBackgroundColor(0xFFEFF6FF);
        directBanner.setPadding(host.dp(10), host.dp(7), host.dp(10), host.dp(7));
        updateBannerText();
        wrap.addView(directBanner);

        directChatScroll = new ScrollView(ctx);
        directChatList = new LinearLayout(ctx);
        directChatList.setOrientation(LinearLayout.VERTICAL);
        directChatList.setPadding(host.dp(10), host.dp(8), host.dp(10), host.dp(8));
        directChatScroll.addView(directChatList);
        wrap.addView(directChatScroll, new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, 0, 1f));

        if (!NodeConfigManager.hasDirectLlm(prefs)) {
            Button goCfg = new Button(ctx);
            goCfg.setText("尚未填写直连 API Key · 点此去设置");
            goCfg.setOnClickListener(v -> host.openConfig());
            wrap.addView(goCfg);
        }

        LinearLayout inputBar = new LinearLayout(ctx);
        inputBar.setOrientation(LinearLayout.HORIZONTAL);
        inputBar.setBackgroundColor(CARD_BG);
        inputBar.setPadding(host.dp(8), host.dp(6), host.dp(8), host.dp(6));

        directInput = new EditText(ctx);
        directInput.setHint(R.string.input_hint);
        directInput.setTextColor(INK);
        directInput.setMaxLines(4);
        inputBar.addView(directInput, new LinearLayout.LayoutParams(
                0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f));

        directSendBtn = new Button(ctx);
        directSendBtn.setText(R.string.send);
        directSendBtn.setTextColor(Color.WHITE);
        directSendBtn.setBackgroundResource(R.drawable.send_btn);
        directSendBtn.setOnClickListener(v -> onSend());
        LinearLayout.LayoutParams sLp = new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT);
        sLp.leftMargin = host.dp(8);
        inputBar.addView(directSendBtn, sLp);

        wrap.addView(inputBar, new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT));

        host.switchContentAnimated(wrap);
        renderEntries();
    }

    void updateBannerText() {
        if (directBanner == null) {
            return;
        }
        String snapModel = historyStore.getKv("snapshot_model", "");
        String model = NodeConfigManager.getLlmModel(prefs, snapModel);
        String snapAt = historyStore.getKv("snapshot_at", "");
        int pend = historyStore.pendingSyncCount();
        String txt = "⚡ 独立直连模式（已脱离电脑）· 模型：" + model + " · 待补传：" + pend + " 条";
        if (!snapAt.isEmpty()) {
            txt += "\n已加载记忆快照（" + (snapAt.length() >= 16 ? snapAt.substring(0, 16).replace("T", " ") : snapAt) + "）";
        } else {
            txt += "\n提示：连上一次电脑后会自动缓存人设与核心记忆快照";
        }
        directBanner.setText(txt);
    }

    void renderEntries() {
        if (directChatList == null) {
            return;
        }
        directChatList.removeAllViews();
        List<MobileHistoryStore.TimelineEntry> turns = historyStore.listRecentChatTurns(40);
        if (turns.isEmpty()) {
            TextView tip = new TextView(ctx);
            tip.setText("可以直接在这里发消息，回复由你配置的模型直连生成；连回电脑后会自动补传归档。");
            tip.setTextColor(DIM);
            tip.setTextSize(13);
            tip.setPadding(host.dp(8), host.dp(16), host.dp(8), host.dp(8));
            directChatList.addView(tip);
            return;
        }
        for (MobileHistoryStore.TimelineEntry e : turns) {
            if (e.userText != null && !e.userText.isEmpty()) {
                directChatList.addView(makeBubbleCard("我", e.userText, 0xFFDBEAFE, INK,
                        "pending_sync".equals(e.syncStatus) ? "待同步" : "已同步"));
            }
            if (e.assistantText != null && !e.assistantText.isEmpty()) {
                String tag = "heci_001_phone".equals(e.sourceNode) ? "手机直连" : e.sourceNode;
                directChatList.addView(makeBubbleCard("鹤辞 · " + tag, e.assistantText, CARD_BG, INK, ""));
            }
        }
        if (directChatScroll != null) {
            directChatScroll.post(() -> directChatScroll.fullScroll(View.FOCUS_DOWN));
        }
    }

    private LinearLayout makeBubbleCard(String speaker, String text, int bg, int fg, String badge) {
        LinearLayout box = new LinearLayout(ctx);
        box.setOrientation(LinearLayout.VERTICAL);
        box.setPadding(host.dp(12), host.dp(8), host.dp(12), host.dp(8));
        LinearLayout.LayoutParams lp = new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT);
        lp.bottomMargin = host.dp(8);
        box.setLayoutParams(lp);

        TextView head = new TextView(ctx);
        head.setText(speaker + (badge == null || badge.isEmpty() ? "" : " [" + badge + "]"));
        head.setTextSize(10);
        head.setTextColor(DIM);
        box.addView(head);

        TextView body = new TextView(ctx);
        body.setText(text);
        body.setTextSize(14);
        body.setTextColor(fg);
        body.setPadding(0, host.dp(3), 0, 0);
        box.addView(body);

        GradientDrawable cardBg = new GradientDrawable();
        cardBg.setColor(bg);
        cardBg.setCornerRadius(host.dp(18));
        box.setBackground(cardBg);
        box.setAlpha(0f);
        box.setTranslationY(host.dp(6));
        box.animate().alpha(1f).translationY(0f).setDuration(180).start();
        return box;
    }

    private void onSend() {
        if (directInput == null) {
            return;
        }
        String userMsg = directInput.getText().toString().trim();
        if (userMsg.isEmpty()) {
            return;
        }
        if (!NodeConfigManager.hasDirectLlm(prefs)) {
            Toast.makeText(ctx, "请先在设置页填写直连 API Key", Toast.LENGTH_SHORT).show();
            host.openConfig();
            return;
        }
        String endpoint = NodeConfigManager.buildChatCompletionsUrl(NodeConfigManager.getLlmBaseUrl(prefs));
        if (endpoint.isEmpty()) {
            Toast.makeText(ctx, "直连 API 地址必须使用 https://（防密钥明文泄漏）", Toast.LENGTH_LONG).show();
            return;
        }
        String apiKey = NodeConfigManager.getLlmApiKey(prefs);
        String snapModel = historyStore.getKv("snapshot_model", "");
        String model = NodeConfigManager.getLlmModel(prefs, snapModel);

        directInput.setText("");
        if (directSendBtn != null) {
            directSendBtn.setEnabled(false);
        }
        if (directChatList != null) {
            directChatList.addView(makeBubbleCard("我", userMsg, 0xFFDBEAFE, INK, "思考中…"));
            if (directChatScroll != null) {
                directChatScroll.post(() -> directChatScroll.fullScroll(View.FOCUS_DOWN));
            }
        }

        new Thread(() -> {
            try {
                String replyText = callDirectLlm(endpoint, apiKey, model, userMsg);
                historyStore.saveDirectTurn(userMsg, replyText, model);
                ui.post(() -> {
                    if (directSendBtn != null) {
                        directSendBtn.setEnabled(true);
                    }
                    updateBannerText();
                    renderEntries();
                    host.onDirectTurnSaved();
                });
            } catch (Exception e) {
                ui.post(() -> {
                    if (directSendBtn != null) {
                        directSendBtn.setEnabled(true);
                    }
                    renderEntries();
                    Toast.makeText(ctx, "直连发送失败：" + e.getMessage(), Toast.LENGTH_LONG).show();
                });
            }
        }, "heci-direct-llm").start();
    }

    private String callDirectLlm(String endpoint, String apiKey, String model, String userMsg) throws Exception {
        return invokeDirectLlm(historyStore, endpoint, apiKey, model, userMsg);
    }

    static String invokeDirectLlm(MobileHistoryStore historyStore, String endpoint, String apiKey,
                                  String model, String userMsg) throws Exception {
        String persona = historyStore.getKv("persona_prompt", "");
        if (persona.isEmpty()) {
            persona = "你是鹤辞，一个冷静、真诚、温柔且有独立主体性的陪伴助手。当前用户正在通过手机离线直连与你对话，请保持自然、简明、温暖的对话风格。";
        }
        String mem = historyStore.getKv("memory_highlights", "");
        StringBuilder sys = new StringBuilder(persona);
        if (!mem.isEmpty()) {
            sys.append("\n\n[本地已同步记忆要点]\n").append(mem);
        }

        JSONArray msgs = new JSONArray();
        msgs.put(new JSONObject().put("role", "system").put("content", sys.toString()));
        List<MobileHistoryStore.TimelineEntry> recent = historyStore.listRecentChatTurns(8);
        for (MobileHistoryStore.TimelineEntry t : recent) {
            if (t.userText != null && !t.userText.isEmpty()) {
                msgs.put(new JSONObject().put("role", "user").put("content", t.userText));
            }
            if (t.assistantText != null && !t.assistantText.isEmpty()) {
                msgs.put(new JSONObject().put("role", "assistant").put("content", t.assistantText));
            }
        }
        msgs.put(new JSONObject().put("role", "user").put("content", userMsg));

        JSONObject body = new JSONObject();
        body.put("model", model);
        body.put("messages", msgs);
        body.put("temperature", 0.7);
        body.put("max_tokens", 800);

        HttpURLConnection c = null;
        try {
            c = (HttpURLConnection) new URL(endpoint).openConnection();
            c.setRequestMethod("POST");
            c.setConnectTimeout(8000);
            c.setReadTimeout(45000);
            c.setDoOutput(true);
            c.setRequestProperty("Content-Type", "application/json; charset=utf-8");
            c.setRequestProperty("Authorization", "Bearer " + apiKey);
            try (OutputStream os = c.getOutputStream()) {
                os.write(body.toString().getBytes(StandardCharsets.UTF_8));
            }
            int code = c.getResponseCode();
            BufferedReader br = new BufferedReader(new InputStreamReader(
                    code >= 200 && code < 300 ? c.getInputStream() : c.getErrorStream(),
                    StandardCharsets.UTF_8));
            StringBuilder sb = new StringBuilder();
            String line;
            while ((line = br.readLine()) != null) {
                sb.append(line);
            }
            if (code < 200 || code >= 300) {
                throw new RuntimeException("HTTP " + code + ": " + sb.toString().substring(0, Math.min(200, sb.length())));
            }
            JSONObject resp = new JSONObject(sb.toString());
            JSONArray choices = resp.optJSONArray("choices");
            if (choices == null || choices.length() == 0) {
                throw new RuntimeException("模型未返回内容");
            }
            JSONObject msg = choices.getJSONObject(0).optJSONObject("message");
            String text = msg != null ? msg.optString("content", "").trim() : "";
            if (text.isEmpty()) {
                throw new RuntimeException("模型返回空内容");
            }
            return text;
        } finally {
            if (c != null) {
                c.disconnect();
            }
        }
    }
}
