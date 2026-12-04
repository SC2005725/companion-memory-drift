package ai.gongsheng.companion;

import android.app.NotificationManager;
import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;
import android.content.SharedPreferences;
import android.os.Handler;
import android.os.Looper;
import android.widget.Toast;

import org.json.JSONObject;

import java.io.BufferedReader;
import java.io.InputStream;
import java.io.InputStreamReader;
import java.io.OutputStream;
import java.net.HttpURLConnection;
import java.net.URL;
import java.nio.charset.StandardCharsets;

/**
 * 审批通知按钮执行者（Phase 3 修复：标准 JSON 字段解析 + 双节点自动回退）。
 *
 * 变更要点：
 *   1. 解析服务端返回 JSON 的 `ok` 布尔字段，不再硬匹配 `"\"ok\": true"`；
 *   2. 优先向当前活动节点发送裁决请求（本地 WebUI 或云端 Gateway），若不可达且配置了备用节点则自动回退；
 *   3. 同时携带 `Cookie + X-Xiaoman-Request: 1` 与 `Authorization: Bearer`，同时兼容 WebUI 与 Gateway。
 */
public class ApprovalReceiver extends BroadcastReceiver {

    @Override
    public void onReceive(Context context, Intent intent) {
        final String approvalId = intent.getStringExtra("approval_id");
        final String decision = intent.getStringExtra("decision");
        final int notifId = intent.getIntExtra("notif_id", -1);
        boolean decisionOk = "approve".equals(decision) || "deny".equals(decision);
        if (approvalId == null || approvalId.isEmpty() || !decisionOk) {
            return;
        }
        final PendingResult pr = goAsync();
        final Context app = context.getApplicationContext();
        new Thread(() -> {
            String result;
            try {
                SharedPreferences prefs = NodeConfigManager.prefs(app);
                JSONObject body = new JSONObject();
                body.put("approval_id", approvalId);
                body.put("decision", decision);
                body.put("decided_by", "boss-phone");
                result = decideWithFallback(app, prefs, body.toString(), decision, approvalId, notifId);
            } catch (Exception e) {
                result = "裁决失败：" + e.getClass().getSimpleName();
            }
            final String msg = result;
            new Handler(Looper.getMainLooper()).post(() ->
                    Toast.makeText(app, "审批 · " + msg, Toast.LENGTH_LONG).show());
            pr.finish();
        }, "heci-approve").start();
    }

    private static String decideWithFallback(
            Context app, SharedPreferences prefs, String bodyJson,
            String decision, String approvalId, int notifId) {
        String active = NodeConfigManager.getActiveNode(prefs);
        String primaryNode = NodeConfigManager.NODE_CLOUD.equals(active)
                ? NodeConfigManager.NODE_CLOUD : NodeConfigManager.NODE_LOCAL;
        String secondaryNode = NodeConfigManager.NODE_CLOUD.equals(primaryNode)
                ? NodeConfigManager.NODE_LOCAL : NodeConfigManager.NODE_CLOUD;

        String url1 = NodeConfigManager.getNodeUrl(prefs, primaryNode);
        String tok1 = NodeConfigManager.getNodeToken(prefs, primaryNode);
        String url2 = NodeConfigManager.getNodeUrl(prefs, secondaryNode);
        String tok2 = NodeConfigManager.getNodeToken(prefs, secondaryNode);

        if (url1.isEmpty() && url2.isEmpty()) {
            return "未配置服务地址，请先在 APP 设置页保存";
        }
        String firstErr = null;
        if (!url1.isEmpty()) {
            DecideOutcome out1 = postDecide(url1, tok1, bodyJson);
            if (out1.ok) {
                cancelNotification(app, notifId);
                return ("approve".equals(decision) ? "已批准 " : "已拒绝 ") + approvalId;
            }
            firstErr = out1.error;
            if (!out1.transportFailure || url2.isEmpty()) {
                return firstErr;
            }
        }
        if (!url2.isEmpty()) {
            DecideOutcome out2 = postDecide(url2, tok2, bodyJson);
            if (out2.ok) {
                cancelNotification(app, notifId);
                return ("approve".equals(decision) ? "已批准 " : "已拒绝 ") + approvalId;
            }
            return out2.error;
        }
        return firstErr != null ? firstErr : "裁决失败";
    }

    private static class DecideOutcome {
        boolean ok;
        boolean transportFailure;
        String error;
    }

    static DecideOutcome parseResponse(int code, String respBody) {
        DecideOutcome out = new DecideOutcome();
        if (code >= 200 && code < 300) {
            try {
                JSONObject obj = new JSONObject(respBody == null ? "" : respBody);
                if (obj.optBoolean("ok", false)) {
                    out.ok = true;
                    return out;
                }
                out.error = "裁决被拒：" + abbrev(obj.optString("error", respBody));
                return out;
            } catch (Exception e) {
                out.error = "响应非合法 JSON：" + abbrev(respBody);
                return out;
            }
        }
        String errDetail = respBody;
        try {
            JSONObject errObj = new JSONObject(respBody == null ? "" : respBody);
            if (errObj.has("error")) {
                errDetail = errObj.optString("error", respBody);
            }
        } catch (Exception ignore) {
        }
        out.error = "裁决失败(HTTP " + code + ")" + (errDetail.isEmpty() ? "" : "：" + abbrev(errDetail));
        return out;
    }

    private static DecideOutcome postDecide(String base, String token, String bodyJson) {
        HttpURLConnection c = null;
        try {
            c = (HttpURLConnection) new URL(base + "/api/approvals/decide").openConnection();
            c.setRequestMethod("POST");
            c.setConnectTimeout(6000);
            c.setReadTimeout(8000);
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
            InputStream is = code >= 400 ? c.getErrorStream() : c.getInputStream();
            String resp = readAll(is);
            return parseResponse(code, resp);
        } catch (Exception e) {
            DecideOutcome out = new DecideOutcome();
            out.transportFailure = true;
            out.error = "裁决失败：" + e.getClass().getSimpleName()
                    + (e.getMessage() == null ? "" : " " + abbrev(e.getMessage()));
            return out;
        } finally {
            if (c != null) {
                c.disconnect();
            }
        }
    }

    private static void cancelNotification(Context app, int notifId) {
        if (notifId > 0) {
            NotificationManager nm = app.getSystemService(NotificationManager.class);
            if (nm != null) {
                nm.cancel(notifId);
            }
        }
    }

    private static String readAll(InputStream is) {
        if (is == null) {
            return "";
        }
        StringBuilder sb = new StringBuilder();
        try (BufferedReader in = new BufferedReader(
                new InputStreamReader(is, StandardCharsets.UTF_8))) {
            String line;
            while ((line = in.readLine()) != null) {
                sb.append(line);
            }
        } catch (Exception ignore) {
        }
        return sb.toString();
    }

    private static String abbrev(String s) {
        if (s == null) {
            return "";
        }
        return s.length() > 80 ? s.substring(0, 80) + "…" : s;
    }
}
