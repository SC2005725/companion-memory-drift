package ai.gongsheng.companion;

import android.content.ContentValues;
import android.content.Context;
import android.database.Cursor;
import android.database.sqlite.SQLiteDatabase;
import android.database.sqlite.SQLiteOpenHelper;

import org.json.JSONArray;
import org.json.JSONObject;

import java.text.SimpleDateFormat;
import java.util.ArrayList;
import java.util.Date;
import java.util.List;
import java.util.Locale;
import java.util.TimeZone;

/**
 * 手机端本地消息缓存与统一历史时间线（SQLite）。
 *
 * 严格保留《总体建设方案与实施计划书 V1.0》§3.4 要求的 6 个核心字段：
 *   source_node / session_id / event_id / occurred_at / record_type / sync_status
 * 保证离线、切换节点或后端重启时，手机端仍可查看清晰区分来源的统一历史时间线。
 */
public class MobileHistoryStore extends SQLiteOpenHelper {

    private static final String DB_NAME = "companion_mobile_cache.db";
    private static final int DB_VER = 2;

    public static class TimelineEntry {
        public String sourceNode;
        public String sessionId;
        public String eventId;
        public String occurredAt;
        public String recordType;
        public String syncStatus;
        public String userText;
        public String assistantText;
    }

    public MobileHistoryStore(Context context) {
        super(context.getApplicationContext(), DB_NAME, null, DB_VER);
    }

    @Override
    public void onCreate(SQLiteDatabase db) {
        db.execSQL(
                "CREATE TABLE IF NOT EXISTS mobile_timeline ("
                        + "id INTEGER PRIMARY KEY AUTOINCREMENT,"
                        + "source_node TEXT NOT NULL,"
                        + "session_id TEXT NOT NULL,"
                        + "event_id TEXT NOT NULL,"
                        + "occurred_at TEXT NOT NULL,"
                        + "record_type TEXT NOT NULL,"
                        + "sync_status TEXT NOT NULL,"
                        + "user_text TEXT,"
                        + "assistant_text TEXT,"
                        + "cached_at TEXT NOT NULL,"
                        + "UNIQUE(source_node, event_id)"
                        + ")"
        );
        db.execSQL("CREATE INDEX IF NOT EXISTS ix_mobile_tl_time ON mobile_timeline(occurred_at, id)");
        db.execSQL(
                "CREATE TABLE IF NOT EXISTS mobile_kv ("
                        + "k TEXT PRIMARY KEY,"
                        + "v TEXT NOT NULL,"
                        + "updated_at TEXT NOT NULL"
                        + ")"
        );
    }

    @Override
    public void onUpgrade(SQLiteDatabase db, int oldVersion, int newVersion) {
        // 仅做增量迁移，不重建历史表
        db.execSQL(
                "CREATE TABLE IF NOT EXISTS mobile_kv ("
                        + "k TEXT PRIMARY KEY,"
                        + "v TEXT NOT NULL,"
                        + "updated_at TEXT NOT NULL"
                        + ")"
        );
    }

    private static String nowIso() {
        SimpleDateFormat sdf = new SimpleDateFormat("yyyy-MM-dd'T'HH:mm:ssXXX", Locale.US);
        sdf.setTimeZone(TimeZone.getDefault());
        return sdf.format(new Date());
    }

    public int upsertFromHistoryJson(String defaultSourceNode, JSONObject historyResp) {
        if (historyResp == null || !historyResp.optBoolean("ok", false)) {
            return 0;
        }
        JSONArray arr = historyResp.optJSONArray("timeline");
        if (arr == null || arr.length() == 0) {
            arr = historyResp.optJSONArray("turns");
        }
        if (arr == null || arr.length() == 0) {
            arr = historyResp.optJSONArray("items");
        }
        if (arr == null || arr.length() == 0) {
            return 0;
        }
        String fallbackSid = historyResp.optString("session_id", "default");
        if (fallbackSid.isEmpty()) {
            fallbackSid = "default";
        }
        String now = nowIso();
        int count = 0;
        SQLiteDatabase db = getWritableDatabase();
        db.beginTransaction();
        try {
            for (int i = 0; i < arr.length(); i++) {
                JSONObject it = arr.optJSONObject(i);
                if (it == null) {
                    continue;
                }
                String srcNode = it.optString("source_node", defaultSourceNode);
                if (srcNode.isEmpty()) {
                    srcNode = defaultSourceNode;
                }
                String sid = it.optString("session_id", fallbackSid);
                if (sid.isEmpty()) {
                    sid = fallbackSid;
                }
                String userText = it.optString("user", "");
                String assistantText = it.optString("assistant", "");
                if (assistantText.isEmpty() && it.has("content")) {
                    String role = it.optString("role", "assistant");
                    if ("user".equals(role)) {
                        userText = it.optString("content", "");
                    } else {
                        assistantText = it.optString("content", "");
                    }
                }
                String occurredAt = it.optString("occurred_at", now);
                if (occurredAt.isEmpty()) {
                    occurredAt = now;
                }
                String eventId = it.optString("event_id", "");
                if (eventId.isEmpty()) {
                    eventId = "local_" + sid + "_" + i + "_" + Math.abs((userText + assistantText).hashCode());
                }
                String recType = it.optString("record_type", "chat_turn");
                if (recType.isEmpty()) {
                    recType = "chat_turn";
                }
                String syncStatus = it.optString("sync_status", "synced");
                if (syncStatus.isEmpty()) {
                    syncStatus = "synced";
                }

                ContentValues cv = new ContentValues();
                cv.put("source_node", srcNode);
                cv.put("session_id", sid);
                cv.put("event_id", eventId);
                cv.put("occurred_at", occurredAt);
                cv.put("record_type", recType);
                cv.put("sync_status", syncStatus);
                cv.put("user_text", userText);
                cv.put("assistant_text", assistantText);
                cv.put("cached_at", now);
                db.insertWithOnConflict("mobile_timeline", null, cv, SQLiteDatabase.CONFLICT_REPLACE);
                count += 1;
            }
            db.setTransactionSuccessful();
        } finally {
            db.endTransaction();
        }
        return count;
    }

    public List<TimelineEntry> listTimeline(int limit, String sourceNodeFilter) {
        List<TimelineEntry> out = new ArrayList<>();
        SQLiteDatabase db = getReadableDatabase();
        String sql;
        String[] args;
        if (sourceNodeFilter != null && !sourceNodeFilter.isEmpty()) {
            sql = "SELECT source_node, session_id, event_id, occurred_at, record_type, "
                    + "sync_status, user_text, assistant_text "
                    + "FROM (SELECT * FROM mobile_timeline WHERE source_node=? "
                    + "ORDER BY occurred_at DESC, id DESC LIMIT ?) "
                    + "ORDER BY occurred_at ASC, id ASC";
            args = new String[]{sourceNodeFilter, String.valueOf(limit)};
        } else {
            sql = "SELECT source_node, session_id, event_id, occurred_at, record_type, "
                    + "sync_status, user_text, assistant_text "
                    + "FROM (SELECT * FROM mobile_timeline "
                    + "ORDER BY occurred_at DESC, id DESC LIMIT ?) "
                    + "ORDER BY occurred_at ASC, id ASC";
            args = new String[]{String.valueOf(limit)};
        }
        try (Cursor c = db.rawQuery(sql, args)) {
            while (c.moveToNext()) {
                TimelineEntry e = new TimelineEntry();
                e.sourceNode = c.getString(0);
                e.sessionId = c.getString(1);
                e.eventId = c.getString(2);
                e.occurredAt = c.getString(3);
                e.recordType = c.getString(4);
                e.syncStatus = c.getString(5);
                e.userText = c.getString(6);
                e.assistantText = c.getString(7);
                out.add(e);
            }
        }
        return out;
    }

    public int count() {
        SQLiteDatabase db = getReadableDatabase();
        try (Cursor c = db.rawQuery("SELECT COUNT(*) FROM mobile_timeline", null)) {
            return c.moveToFirst() ? c.getInt(0) : 0;
        }
    }

    public void putKv(String key, String value) {
        if (key == null || key.isEmpty()) {
            return;
        }
        ContentValues cv = new ContentValues();
        cv.put("k", key);
        cv.put("v", value == null ? "" : value);
        cv.put("updated_at", nowIso());
        getWritableDatabase().insertWithOnConflict("mobile_kv", null, cv, SQLiteDatabase.CONFLICT_REPLACE);
    }

    public String getKv(String key, String fallback) {
        try (Cursor c = getReadableDatabase().rawQuery("SELECT v FROM mobile_kv WHERE k=?", new String[]{key})) {
            if (c.moveToFirst()) {
                return c.getString(0);
            }
        }
        return fallback;
    }

    public TimelineEntry saveDirectTurn(String userText, String assistantText, String modelUsed) {
        String now = nowIso();
        String eid = "mob_" + System.currentTimeMillis() + "_" + (int) (Math.random() * 9000 + 1000);
        ContentValues cv = new ContentValues();
        cv.put("source_node", "heci_001_phone");
        cv.put("session_id", "mobile_direct");
        cv.put("event_id", eid);
        cv.put("occurred_at", now);
        cv.put("record_type", "mobile_offline_chat");
        cv.put("sync_status", "pending_sync");
        cv.put("user_text", userText == null ? "" : userText);
        cv.put("assistant_text", assistantText == null ? "" : assistantText);
        cv.put("cached_at", now);
        getWritableDatabase().insertWithOnConflict("mobile_timeline", null, cv, SQLiteDatabase.CONFLICT_REPLACE);

        TimelineEntry e = new TimelineEntry();
        e.sourceNode = "heci_001_phone";
        e.sessionId = "mobile_direct";
        e.eventId = eid;
        e.occurredAt = now;
        e.recordType = "mobile_offline_chat";
        e.syncStatus = "pending_sync";
        e.userText = userText;
        e.assistantText = assistantText;
        return e;
    }

    public List<TimelineEntry> listPendingSync(int limit) {
        List<TimelineEntry> out = new ArrayList<>();
        String sql = "SELECT source_node, session_id, event_id, occurred_at, record_type, "
                + "sync_status, user_text, assistant_text "
                + "FROM mobile_timeline WHERE source_node='heci_001_phone' AND sync_status='pending_sync' "
                + "ORDER BY id ASC LIMIT ?";
        try (Cursor c = getReadableDatabase().rawQuery(sql, new String[]{String.valueOf(limit)})) {
            while (c.moveToNext()) {
                TimelineEntry e = new TimelineEntry();
                e.sourceNode = c.getString(0);
                e.sessionId = c.getString(1);
                e.eventId = c.getString(2);
                e.occurredAt = c.getString(3);
                e.recordType = c.getString(4);
                e.syncStatus = c.getString(5);
                e.userText = c.getString(6);
                e.assistantText = c.getString(7);
                out.add(e);
            }
        }
        return out;
    }

    public int pendingSyncCount() {
        try (Cursor c = getReadableDatabase().rawQuery(
                "SELECT COUNT(*) FROM mobile_timeline WHERE source_node='heci_001_phone' AND sync_status='pending_sync'",
                null)) {
            return c.moveToFirst() ? c.getInt(0) : 0;
        }
    }

    public void markSynced(List<String> eventIds) {
        if (eventIds == null || eventIds.isEmpty()) {
            return;
        }
        SQLiteDatabase db = getWritableDatabase();
        db.beginTransaction();
        try {
            ContentValues cv = new ContentValues();
            cv.put("sync_status", "synced");
            for (String eid : eventIds) {
                db.update("mobile_timeline", cv, "event_id=? AND source_node='heci_001_phone'", new String[]{eid});
            }
            db.setTransactionSuccessful();
        } finally {
            db.endTransaction();
        }
    }

    public List<TimelineEntry> listRecentChatTurns(int limit) {
        List<TimelineEntry> out = new ArrayList<>();
        String sql = "SELECT source_node, session_id, event_id, occurred_at, record_type, "
                + "sync_status, user_text, assistant_text "
                + "FROM (SELECT * FROM mobile_timeline WHERE record_type IN ('chat_turn','mobile_offline_chat') "
                + "ORDER BY occurred_at DESC, id DESC LIMIT ?) "
                + "ORDER BY occurred_at ASC, id ASC";
        try (Cursor c = getReadableDatabase().rawQuery(sql, new String[]{String.valueOf(limit)})) {
            while (c.moveToNext()) {
                TimelineEntry e = new TimelineEntry();
                e.sourceNode = c.getString(0);
                e.sessionId = c.getString(1);
                e.eventId = c.getString(2);
                e.occurredAt = c.getString(3);
                e.recordType = c.getString(4);
                e.syncStatus = c.getString(5);
                e.userText = c.getString(6);
                e.assistantText = c.getString(7);
                out.add(e);
            }
        }
        return out;
    }
}
