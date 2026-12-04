package ai.gongsheng.companion;

import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.app.Service;
import android.content.Intent;
import android.content.SharedPreferences;
import android.graphics.drawable.Icon;
import android.os.Build;
import android.os.IBinder;

import org.json.JSONArray;
import org.json.JSONObject;

import java.io.BufferedReader;
import java.io.InputStreamReader;
import java.net.HttpURLConnection;
import java.net.URL;
import java.nio.charset.StandardCharsets;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

/**
 * 鹤辞内置推送（Phase 3 修复真机审批按钮渲染）。
 *
 * 修复要点：
 *   1. `approvalIdOf(actions, msg)`：先读 ntfy actions 数组，若 actions 被中继裁剪，
 *      兜底从正文匹配 `apv_[0-9a-fA-F]+`；
 *   2. `addApprovalButtons()`：每个动作设置唯一 `Intent.setAction(...)` 防 Android 合并
 *      PendingIntent；使用 `(Icon) null` 构造 `Notification.Action.Builder` 规避
 *      跨包系统图标资源在部分国产 ROM 上导致的按钮丢弃问题；
 *   3. 通知显式设置 `CATEGORY_MESSAGE`、`VISIBILITY_PUBLIC` 与高优先级展开。
 */
public class NtfyService extends Service {

    private static final String PREFS = NodeConfigManager.PREFS;
    private static final String CH_SVC = "heci_svc";
    private static final String CH_MSG = "heci_msg";
    private static final String KEY_SINCE = "ntfy_since";
    private static final Pattern APV_PATTERN = Pattern.compile("\\b(apv_[0-9a-fA-F]{6,})\\b");

    private volatile boolean running;
    private Thread worker;

    @Override
    public IBinder onBind(Intent intent) {
        return null;
    }

    @Override
    public void onCreate() {
        super.onCreate();
        if (Build.VERSION.SDK_INT >= 26) {
            NotificationManager nm = getSystemService(NotificationManager.class);
            if (nm != null) {
                nm.createNotificationChannel(new NotificationChannel(
                        CH_SVC, "常驻连接", NotificationManager.IMPORTANCE_LOW));
                NotificationChannel msgCh = new NotificationChannel(
                        CH_MSG, "鹤辞的消息与审批", NotificationManager.IMPORTANCE_HIGH);
                msgCh.setLockscreenVisibility(Notification.VISIBILITY_PUBLIC);
                nm.createNotificationChannel(msgCh);
            }
        }
    }

    @Override
    public int onStartCommand(Intent intent, int flags, int startId) {
        SharedPreferences prefs = getSharedPreferences(PREFS, MODE_PRIVATE);
        String topic = prefs.getString("push_topic", "");
        if (topic.isEmpty()) {
            stopSelf();
            return START_NOT_STICKY;
        }
        startForeground(1, buildSvcNotification("启动中…"));
        if (worker != null && worker.isAlive()) {
            return START_STICKY;
        }
        running = true;
        final String t = topic;
        worker = new Thread(() -> pollLoop(t), "heci-ntfy");
        worker.start();
        return START_STICKY;
    }

    private Notification buildSvcNotification(String state) {
        Intent open = new Intent(this, MainActivity.class);
        PendingIntent pi = PendingIntent.getActivity(this, 0, open,
                PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE);
        boolean permOk = Build.VERSION.SDK_INT < 33
                || checkSelfPermission(android.Manifest.permission.POST_NOTIFICATIONS)
                        == android.content.pm.PackageManager.PERMISSION_GRANTED;
        String text = state + (permOk ? "" : " ｜⚠ 通知权限未授予（系统设置→应用→鹤辞→通知）");
        Notification.Builder b = Build.VERSION.SDK_INT >= 26
                ? new Notification.Builder(this, CH_SVC)
                : new Notification.Builder(this);
        return b.setContentTitle("鹤辞 · 推送")
                .setContentText(text)
                .setStyle(new Notification.BigTextStyle().bigText(text))
                .setSmallIcon(android.R.drawable.stat_notify_sync)
                .setContentIntent(pi)
                .setOngoing(true)
                .build();
    }

    private void updateSvc(String state) {
        NotificationManager nm = getSystemService(NotificationManager.class);
        if (nm != null) {
            nm.notify(1, buildSvcNotification(state));
        }
    }

    private void pollLoop(String topic) {
        SharedPreferences prefs = getSharedPreferences(PREFS, MODE_PRIVATE);
        int retries = 0;
        while (running) {
            HttpURLConnection c = null;
            try {
                String since = prefs.getString(KEY_SINCE, "");
                String url = "https://ntfy.sh/" + topic + "/json?since="
                        + (since.isEmpty() ? "none" : since);
                c = (HttpURLConnection) new URL(url).openConnection();
                c.setConnectTimeout(15000);
                c.setReadTimeout(120000);
                updateSvc("连接 ntfy 中（topic " + topic + "）…");
                BufferedReader in = new BufferedReader(
                        new InputStreamReader(c.getInputStream(), StandardCharsets.UTF_8));
                updateSvc("已连接 · 监听她的消息（topic " + topic + "）");
                retries = 0;
                String line;
                while (running && (line = in.readLine()) != null) {
                    line = line.trim();
                    if (line.isEmpty()) {
                        continue;
                    }
                    JSONObject ev;
                    try {
                        ev = new JSONObject(line);
                    } catch (Exception ignore) {
                        continue;
                    }
                    if (!"message".equals(ev.optString("event"))) {
                        continue;
                    }
                    String id = ev.optString("id", "");
                    if (!id.isEmpty()) {
                        prefs.edit().putString(KEY_SINCE, id).apply();
                    }
                    notifyMsg(ev.optString("title", "鹤辞"), ev.optString("message", ""),
                            ev.optJSONArray("actions"));
                }
                if (running) {
                    throw new java.io.IOException("服务器关闭了连接");
                }
            } catch (Exception e) {
                retries += 1;
                if (running) {
                    updateSvc("第 " + retries + " 次重连（8 秒后）："
                            + e.getClass().getSimpleName() + " " + str(e.getMessage()));
                }
            }
            if (c != null) {
                c.disconnect();
            }
            if (running) {
                try {
                    Thread.sleep(8000);
                } catch (InterruptedException ie) {
                    return;
                }
            }
        }
    }

    private static String str(Object o) {
        return o == null ? "" : String.valueOf(o);
    }

    private void notifyMsg(String title, String msg, JSONArray actions) {
        Intent open = new Intent(this, MainActivity.class);
        PendingIntent pi = PendingIntent.getActivity(this, 1, open,
                PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE);
        String approvalId = approvalIdOf(actions, msg);
        int notifId = (approvalId != null)
                ? 2000 + (approvalId.hashCode() & 0x7fffffff) % 90000 : 2;
        Notification.Builder b = Build.VERSION.SDK_INT >= 26
                ? new Notification.Builder(this, CH_MSG)
                : new Notification.Builder(this);
        b.setContentTitle(title)
                .setContentText(msg)
                .setStyle(new Notification.BigTextStyle().bigText(msg))
                .setSmallIcon(android.R.drawable.ic_dialog_email)
                .setCategory(Notification.CATEGORY_MESSAGE)
                .setVisibility(Notification.VISIBILITY_PUBLIC)
                .setContentIntent(pi)
                .setAutoCancel(true);
        if (Build.VERSION.SDK_INT < 26) {
            b.setPriority(Notification.PRIORITY_HIGH);
        }
        if (approvalId != null) {
            addApprovalButtons(b, approvalId, notifId);
        }
        NotificationManager nm = getSystemService(NotificationManager.class);
        if (nm != null) {
            nm.notify(notifId, b.build());
        }
    }

    /** 优先从 ntfy actions 解析 approval_id；若缺失则兜底从消息正文识别 apv_xxx（仅含待审批标记时）。 */
    static String approvalIdOf(JSONArray actions, String msg) {
        if (actions != null) {
            for (int i = 0; i < actions.length(); i++) {
                JSONObject a = actions.optJSONObject(i);
                if (a == null || !"broadcast".equals(a.optString("action"))) {
                    continue;
                }
                JSONObject ex = a.optJSONObject("extras");
                if (ex != null && "approval_decide".equals(ex.optString("gongsheng_cmd"))
                        && !ex.optString("approval_id").isEmpty()) {
                    return ex.optString("approval_id");
                }
            }
        }
        if (msg != null && (msg.contains("待批准") || msg.contains("待审批") || msg.contains("approval_id"))) {
            Matcher m = APV_PATTERN.matcher(msg);
            if (m.find()) {
                return m.group(1);
            }
        }
        return null;
    }

    private void addApprovalButtons(Notification.Builder b, String approvalId, int notifId) {
        String[][] specs = {{"批准", "approve"}, {"拒绝", "deny"}};
        for (String[] spec : specs) {
            Intent bi = new Intent(this, ApprovalReceiver.class);
            bi.setAction("ai.gongsheng.companion.APPROVAL_" + spec[1] + "_" + approvalId);
            bi.putExtra("approval_id", approvalId);
            bi.putExtra("decision", spec[1]);
            bi.putExtra("notif_id", notifId);
            int reqCode = notifId * 2 + ("approve".equals(spec[1]) ? 0 : 1);
            PendingIntent bp = PendingIntent.getBroadcast(this, reqCode, bi,
                    PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE);
            Notification.Action act = new Notification.Action.Builder(
                    (Icon) null, spec[0], bp).build();
            b.addAction(act);
        }
    }

    @Override
    public void onDestroy() {
        running = false;
        if (worker != null) {
            worker.interrupt();
        }
        super.onDestroy();
    }
}
