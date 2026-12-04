package ai.gongsheng.companion;

import android.app.Activity;
import android.content.ClipboardManager;
import android.content.Context;
import android.content.SharedPreferences;
import android.graphics.Color;
import android.graphics.Typeface;
import android.graphics.drawable.GradientDrawable;
import android.text.InputType;
import android.view.Gravity;
import android.view.View;
import android.view.ViewGroup;
import android.widget.Button;
import android.widget.EditText;
import android.widget.LinearLayout;
import android.widget.RadioButton;
import android.widget.RadioGroup;
import android.widget.ScrollView;
import android.widget.TextView;
import android.widget.Toast;

import org.json.JSONObject;

/**
 * 手机多节点连接配置与剪贴板一键配对视图控制器（从 MainActivity 拆出）。
 */
final class NodeSetupController {

    interface Host {
        void onConfigSaved();
        void onViewOfflineTimeline();
        int dp(int v);
    }

    private static final int ACCENT = 0xFF0866FF;
    private static final int PAPER = 0xFFF6F7FB;
    private static final int INK = 0xFF1C1E21;
    private static final int DIM = 0xFF5F6266;

    private final Activity ctx;
    private final SharedPreferences prefs;
    private final MobileHistoryStore historyStore;
    private final Host host;

    private EditText localUrlInput;
    private EditText tailnetUrlInput;
    private EditText localTokenInput;
    private EditText cloudUrlInput;
    private EditText cloudTokenInput;
    private EditText pushInput;
    private EditText llmBaseUrlInput;
    private EditText llmModelInput;
    private EditText llmApiKeyInput;
    private RadioGroup modeGroup;

    NodeSetupController(Activity ctx, SharedPreferences prefs,
                        MobileHistoryStore historyStore, Host host) {
        this.ctx = ctx;
        this.prefs = prefs;
        this.historyStore = historyStore;
        this.host = host;
    }

    View buildConfigView() {
        ScrollView sv = new ScrollView(ctx);
        sv.setBackgroundColor(PAPER);
        LinearLayout root = new LinearLayout(ctx);
        root.setOrientation(LinearLayout.VERTICAL);
        int pad = host.dp(20);
        root.setPadding(pad, host.dp(32), pad, pad);

        TextView title = new TextView(ctx);
        title.setText(R.string.config_title);
        title.setTextSize(20);
        title.setTextColor(INK);
        title.setTypeface(null, Typeface.BOLD);
        title.setGravity(Gravity.CENTER);
        root.addView(title);

        TextView ver = new TextView(ctx);
        ver.setText(R.string.config_version);
        ver.setTextSize(12);
        ver.setTextColor(ACCENT);
        ver.setGravity(Gravity.CENTER);
        ver.setPadding(0, host.dp(4), 0, host.dp(12));
        root.addView(ver);

        TextView hint = new TextView(ctx);
        hint.setText(R.string.config_hint);
        hint.setTextSize(12);
        hint.setTextColor(DIM);
        hint.setPadding(0, 0, 0, host.dp(12));
        root.addView(hint);

        Button importPairBtn = new Button(ctx);
        importPairBtn.setText("一键从剪贴板导入电脑配对配置");
        importPairBtn.setTextSize(12);
        importPairBtn.setTextColor(ACCENT);
        GradientDrawable pairBtnBg = new GradientDrawable();
        pairBtnBg.setColor(0xFFE7F0FF);
        pairBtnBg.setCornerRadius(host.dp(14));
        importPairBtn.setBackground(pairBtnBg);
        importPairBtn.setOnClickListener(v -> importPairingFromClipboard());
        LinearLayout.LayoutParams pairLp = new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT);
        pairLp.bottomMargin = host.dp(8);
        root.addView(importPairBtn, pairLp);

        root.addView(sectionLabel("1. 本地主机（自动先试在家局域网，断连自动切 Tailscale）"));
        localUrlInput = makeInput(R.string.config_local_url_hint,
                prefs.getString(NodeConfigManager.KEY_LOCAL_URL, ""));
        tailnetUrlInput = makeRawInput("外网 Tailscale 地址（可选，如 https://...ts.net:8445）",
                prefs.getString(NodeConfigManager.KEY_TAILNET_URL, ""));
        localTokenInput = makeInput(R.string.config_local_token_hint,
                prefs.getString(NodeConfigManager.KEY_LOCAL_TOKEN, ""));
        root.addView(localUrlInput);
        root.addView(tailnetUrlInput);
        root.addView(localTokenInput);

        root.addView(sectionLabel("2. 云端 Gateway（本地离线时自动切换）"));
        cloudUrlInput = makeInput(R.string.config_cloud_url_hint,
                prefs.getString(NodeConfigManager.KEY_CLOUD_URL, ""));
        cloudTokenInput = makeInput(R.string.config_cloud_token_hint,
                prefs.getString(NodeConfigManager.KEY_CLOUD_TOKEN, ""));
        root.addView(cloudUrlInput);
        root.addView(cloudTokenInput);

        root.addView(sectionLabel("3. 连接策略"));
        modeGroup = new RadioGroup(ctx);
        modeGroup.setOrientation(RadioGroup.HORIZONTAL);
        String curMode = NodeConfigManager.getMode(prefs);
        addModeRadio(modeGroup, "自动优选", NodeConfigManager.MODE_AUTO,
                NodeConfigManager.MODE_AUTO.equals(curMode));
        addModeRadio(modeGroup, "仅本地", NodeConfigManager.MODE_LOCAL,
                NodeConfigManager.MODE_LOCAL.equals(curMode));
        addModeRadio(modeGroup, "仅云端", NodeConfigManager.MODE_CLOUD,
                NodeConfigManager.MODE_CLOUD.equals(curMode));
        root.addView(modeGroup);

        root.addView(sectionLabel("4. 推送订阅（可选）"));
        pushInput = makeInput(R.string.config_push_hint,
                prefs.getString(NodeConfigManager.KEY_PUSH, ""));
        root.addView(pushInput);

        root.addView(sectionLabel("5. 脱离电脑 · 手机直连大模型兜底（电脑关机时也能聊）"));
        String defBase = NodeConfigManager.getLlmBaseUrl(prefs);
        llmBaseUrlInput = makeRawInput("API 地址（默认 https://api.deepseek.com）", defBase);
        String snapModel = historyStore.getKv("snapshot_model", "");
        llmModelInput = makeRawInput("模型名（如 deepseek-chat 或 deepseek-flash）",
                NodeConfigManager.getLlmModel(prefs, snapModel));
        llmApiKeyInput = makeRawInput("DeepSeek / OpenAI API Key（仅存手机本地）",
                prefs.getString(NodeConfigManager.KEY_LLM_API_KEY, ""));
        llmApiKeyInput.setInputType(InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_VARIATION_PASSWORD);
        root.addView(llmBaseUrlInput);
        root.addView(llmModelInput);
        root.addView(llmApiKeyInput);

        Button save = new Button(ctx);
        save.setText(R.string.config_save);
        save.setTextColor(Color.WHITE);
        save.setBackgroundResource(R.drawable.send_btn);
        save.setOnClickListener(v -> onSave());
        LinearLayout.LayoutParams saveLp = new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT);
        saveLp.topMargin = host.dp(14);
        root.addView(save, saveLp);

        if (historyStore.count() > 0) {
            Button viewCache = new Button(ctx);
            viewCache.setText("查看离线缓存时间线（" + historyStore.count() + " 条）");
            viewCache.setOnClickListener(v -> host.onViewOfflineTimeline());
            LinearLayout.LayoutParams cacheLp = new LinearLayout.LayoutParams(
                    ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT);
            cacheLp.topMargin = host.dp(8);
            root.addView(viewCache, cacheLp);
        }

        sv.addView(root);
        return sv;
    }

    private TextView sectionLabel(String text) {
        TextView tv = new TextView(ctx);
        tv.setText(text);
        tv.setTextSize(13);
        tv.setTypeface(null, Typeface.BOLD);
        tv.setTextColor(INK);
        tv.setPadding(0, host.dp(10), 0, host.dp(4));
        return tv;
    }

    private EditText makeInput(int hintRes, String val) {
        EditText et = new EditText(ctx);
        et.setHint(hintRes);
        et.setSingleLine(true);
        et.setTextColor(INK);
        et.setText(val);
        return et;
    }

    private EditText makeRawInput(String hintText, String val) {
        EditText et = new EditText(ctx);
        et.setHint(hintText);
        et.setSingleLine(true);
        et.setTextColor(INK);
        et.setText(val);
        return et;
    }

    private void addModeRadio(RadioGroup group, String label, String tag, boolean checked) {
        RadioButton rb = new RadioButton(ctx);
        rb.setText(label);
        rb.setTag(tag);
        rb.setTextColor(INK);
        rb.setChecked(checked);
        group.addView(rb);
    }

    private void importPairingFromClipboard() {
        try {
            ClipboardManager cm =
                    (ClipboardManager) ctx.getSystemService(Context.CLIPBOARD_SERVICE);
            if (cm == null || !cm.hasPrimaryClip() || cm.getPrimaryClip() == null
                    || cm.getPrimaryClip().getItemCount() == 0) {
                Toast.makeText(ctx, "剪贴板为空，请先在电脑设置页复制配对配置", Toast.LENGTH_SHORT).show();
                return;
            }
            CharSequence cs = cm.getPrimaryClip().getItemAt(0).coerceToText(ctx);
            String raw = cs == null ? "" : cs.toString().trim();
            JSONObject obj = new JSONObject(raw);
            if (!obj.has("local_url") && !obj.has("local_token")) {
                Toast.makeText(ctx, "剪贴板内容不是有效的配对 JSON", Toast.LENGTH_SHORT).show();
                return;
            }
            if (localUrlInput != null && !obj.optString("local_url", "").isEmpty()) {
                localUrlInput.setText(obj.optString("local_url"));
            }
            if (tailnetUrlInput != null && !obj.optString("tailnet_url", "").isEmpty()) {
                tailnetUrlInput.setText(obj.optString("tailnet_url"));
            }
            if (localTokenInput != null && !obj.optString("local_token", "").isEmpty()) {
                localTokenInput.setText(obj.optString("local_token"));
            }
            if (pushInput != null && !obj.optString("push_topic", "").isEmpty()) {
                pushInput.setText(obj.optString("push_topic"));
            }
            if (llmBaseUrlInput != null && !obj.optString("llm_base_url", "").isEmpty()) {
                llmBaseUrlInput.setText(obj.optString("llm_base_url"));
            }
            if (llmModelInput != null && !obj.optString("llm_model", "").isEmpty()) {
                llmModelInput.setText(obj.optString("llm_model"));
            }
            Toast.makeText(ctx, "配对配置已填入，点击保存并连接即可", Toast.LENGTH_SHORT).show();
        } catch (Exception e) {
            Toast.makeText(ctx, "解析配对配置失败：" + e.getMessage(), Toast.LENGTH_SHORT).show();
        }
    }

    private void onSave() {
        String lUrl = NodeConfigManager.normalizeUrl(localUrlInput.getText().toString());
        String tUrl = NodeConfigManager.normalizeUrl(tailnetUrlInput.getText().toString());
        String lTok = localTokenInput.getText().toString().trim();
        String cUrl = NodeConfigManager.normalizeUrl(cloudUrlInput.getText().toString());
        String cTok = cloudTokenInput.getText().toString().trim();
        String push = pushInput.getText().toString().trim();
        String llmUrl = NodeConfigManager.normalizeUrl(llmBaseUrlInput.getText().toString());
        String llmModel = llmModelInput.getText().toString().trim();
        String llmKey = llmApiKeyInput.getText().toString().trim();

        String mode = NodeConfigManager.MODE_AUTO;
        int checkedId = modeGroup.getCheckedRadioButtonId();
        if (checkedId != -1) {
            View rb = modeGroup.findViewById(checkedId);
            if (rb != null && rb.getTag() != null) {
                mode = String.valueOf(rb.getTag());
            }
        }
        prefs.edit()
                .putString(NodeConfigManager.KEY_LOCAL_URL, lUrl)
                .putString(NodeConfigManager.KEY_TAILNET_URL, tUrl)
                .putString(NodeConfigManager.KEY_LOCAL_TOKEN, lTok)
                .putString(NodeConfigManager.KEY_CLOUD_URL, cUrl)
                .putString(NodeConfigManager.KEY_CLOUD_TOKEN, cTok)
                .putString(NodeConfigManager.KEY_NODE_MODE, mode)
                .putString(NodeConfigManager.KEY_PUSH, push)
                .putString(NodeConfigManager.KEY_LLM_BASE_URL, llmUrl)
                .putString(NodeConfigManager.KEY_LLM_MODEL, llmModel)
                .putString(NodeConfigManager.KEY_LLM_API_KEY, llmKey)
                .apply();
        if (!lUrl.isEmpty() || !tUrl.isEmpty()) {
            NodeConfigManager.setActiveNode(prefs, NodeConfigManager.NODE_LOCAL);
        } else if (!cUrl.isEmpty()) {
            NodeConfigManager.setActiveNode(prefs, NodeConfigManager.NODE_CLOUD);
        }
        host.onConfigSaved();
    }
}
