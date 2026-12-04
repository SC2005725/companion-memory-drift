"""Phase 11 · 合并式记忆整理自测（合并式保护 + 来源校验 + 异常拦截）

## 覆盖

  M1  模型漏写旧条目 → 旧条目**原样保留**（不视为删除）
  M2  模型显式 deletes + 有 reason + 目标存在 → 才允许删除
  M3  deletes 目标不存在 → 拒绝该删除
  M4  deletes 没有 reason → 拒绝该删除
  M5  deletes 不是数组 → 整体忽略（旧条目全保留）
  M6  replaces 指向存在的旧 id → 该旧条目被取代（不重复保留）
  M7  replaces 指向不存在的 id → 忽略并警告
  M8  虚构 source_event_ids → 被剔除（既有 parse_items 校验）
  M9  来源字段缺失 → 有 warning（Phase 11-3 修复）
  M10 重复来源 → 保序去重（Phase 11-3 修复）
  M11 空 items + 无 deletes → 旧条目全部保留（**不是清空**）
  M12 第一版（无旧条目）→ 正常产出
  M13 build_user_message 真的把旧条目列进了输入
  M14 旧条目保留时 first_seen_version 不被改写
  M15 save_version 拒绝覆盖既有版本
  M16 异常 payload（items 不是数组）→ 抛 ConsolidateError

完全离线，不调模型、不花钱。隔离在临时目录。
"""

from __future__ import annotations

import io
import shutil
import sys
import tempfile
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))

TEMP_ROOT = Path(tempfile.mkdtemp(prefix="memdrift_merge_"))
REAL_ROOT = SRC.parent

import paths  # noqa: E402

paths.ROOT = TEMP_ROOT
paths.CONFIG_DIR = TEMP_ROOT / "config"
paths.PROMPTS_DIR = paths.CONFIG_DIR / "prompts"
paths.SETTINGS_FILE = paths.CONFIG_DIR / "settings.json"
paths.CONSOLIDATE_PROMPT_FILE = paths.PROMPTS_DIR / "consolidate.md"
paths.PERSONALITY_FILE = TEMP_ROOT / "personality" / "personality.json"
paths.CONVERSATION_DIR = TEMP_ROOT / "conversation"
paths.DB_FILE = paths.CONVERSATION_DIR / "conversations.db"
paths.MEMORY_DIR = TEMP_ROOT / "memory"
paths.RAW_DIR = paths.MEMORY_DIR / "raw"
paths.RAW_EVENTS_DIR = paths.RAW_DIR / "events"
paths.VERSIONS_DIR = paths.MEMORY_DIR / "versions"
paths.CHANGELOG_DIR = paths.MEMORY_DIR / "changelog"
paths.RECALL_DIR = TEMP_ROOT / "recall"
paths.RELATIONSHIP_DIR = TEMP_ROOT / "relationship"
paths.USER_MODEL_DIR = TEMP_ROOT / "user_model"
paths.NOTES_DIR = TEMP_ROOT / "notes"
paths.EXPERIMENTS_DIR = TEMP_ROOT / "experiments"
paths.LOGS_DIR = TEMP_ROOT / "logs"
paths.LEDGER_FILE = paths.LOGS_DIR / "ledger.jsonl"
paths.RUN_LOG_FILE = paths.LOGS_DIR / "run.log"
paths.ENV_FILE = TEMP_ROOT / ".env"
paths.ENV_EXAMPLE_FILE = TEMP_ROOT / ".env.example"
paths.ensure_dirs()
shutil.copytree(REAL_ROOT / "config", TEMP_ROOT / "config", dirs_exist_ok=True)
(TEMP_ROOT / ".env").write_text("LLM_API_KEY=fake\nLLM_MODEL=m\n", encoding="utf-8")
(TEMP_ROOT / "personality").mkdir(parents=True, exist_ok=True)
(TEMP_ROOT / "personality" / "personality.json").write_text(
    '{"name":"小满","description":"t","system_prompt":"你是小满。"}', encoding="utf-8")

for m in ("storage", "pricing", "memory", "changelog", "retrieve", "consolidate",
          "chat", "verify", "config", "persona", "probe", "relationship",
          "user_model", "events", "llm", "model_router", "archive_anchor", "heartbeat"):
    sys.modules.pop(m, None)

import memory as memory_mod  # noqa: E402
from consolidate import (  # noqa: E402
    ConsolidateError, build_user_message, build_user_message_ex, merge_items,
    parse_items, resolve_cursor,
)

CHECKS: list[tuple[str, bool, str]] = []
KNOWN = {"e1", "e2", "e3"}


def check(name, good, detail=""):
    CHECKS.append((name, bool(good), detail))


def mk_prev():
    """造 3 条旧条目（模拟上一版）。"""
    return [
        memory_mod.MemoryItem(id="mem_old1", type="FACT", text="用户养了一盆茉莉。",
                              source_event_ids=["e1"], confidence=0.9,
                              first_seen_version="v001", last_modified_version="v001"),
        memory_mod.MemoryItem(id="mem_old2", type="FACT", text="用户喜欢喝茶。",
                              source_event_ids=["e2"], confidence=0.8,
                              first_seen_version="v001", last_modified_version="v001"),
        memory_mod.MemoryItem(id="mem_old3", type="UNKNOWN", text="卖家说是去年的苗。",
                              source_event_ids=[], confidence=0.6,
                              first_seen_version="v001", last_modified_version="v001"),
    ]


def run(payload, prev=None):
    return merge_items(payload, KNOWN, "v999", prev if prev is not None else mk_prev())


def main() -> int:
    print("=" * 76)
    print("合并式记忆整理 · 自测")
    print("=" * 76)

    # ---------------- M1 漏写 → 保留 ----------------
    print("\n[M1] 模型完全漏写旧条目 → 必须原样保留")
    items, warns = run({"items": [
        {"type": "FACT", "text": "用户最近在军训。", "source_event_ids": []}]})
    ids = {i.id for i in items}
    check("新条目在", any("军训" in i.text for i in items))
    check("★三条旧条目全部保留",
          {"mem_old1", "mem_old2", "mem_old3"} <= ids, str(sorted(ids)))
    check("有『保留』warning", any("未提及" in w for w in warns), str(warns))

    # ---------------- M2 合法删除 ----------------
    print("\n[M2] 合法删除（目标存在 + 有 reason）")
    items, warns = run({
        "items": [],
        "deletes": [{"id": "mem_old3", "reason": "用户已更正，该说法作废"}]})
    ids = {i.id for i in items}
    check("mem_old3 已删除", "mem_old3" not in ids)
    check("其余两条保留", {"mem_old1", "mem_old2"} <= ids, str(sorted(ids)))

    # ---------------- M3 目标不存在 ----------------
    print("\n[M3] deletes 目标不存在 → 拒绝")
    items, warns = run({"items": [], "deletes": [{"id": "mem_NOPE", "reason": "x"}]})
    ids = {i.id for i in items}
    check("三条旧条目全在", {"mem_old1", "mem_old2", "mem_old3"} <= ids)
    check("有『不存在』warning", any("不存在" in w for w in warns), str(warns))

    # ---------------- M4 无 reason ----------------
    print("\n[M4] deletes 无 reason → 拒绝")
    items, warns = run({"items": [], "deletes": [{"id": "mem_old1", "reason": "  "}]})
    ids = {i.id for i in items}
    check("mem_old1 仍在", "mem_old1" in ids)
    check("有『reason』warning", any("reason" in w for w in warns), str(warns))

    # ---------------- M5 deletes 非数组 ----------------
    print("\n[M5] deletes 不是数组 → 整体忽略")
    items, warns = run({"items": [], "deletes": "mem_old1"})
    ids = {i.id for i in items}
    check("三条全保留", {"mem_old1", "mem_old2", "mem_old3"} <= ids)
    check("有 warning", any("不是数组" in w for w in warns), str(warns))

    # ---------------- M6 replaces 合法 ----------------
    print("\n[M6] replaces 指向存在旧 id → 被取代，不重复保留")
    items, warns = run({"items": [
        {"type": "FACT", "text": "用户养了一盆茉莉，很在意它。",
         "source_event_ids": ["e1"], "replaces": ["mem_old1"]}]})
    ids = {i.id for i in items}
    check("mem_old1 已被取代（不在）", "mem_old1" not in ids)
    check("新文本在", any("很在意" in i.text for i in items))
    check("另两条仍保留", {"mem_old2", "mem_old3"} <= ids, str(sorted(ids)))

    # ---------------- M7 replaces 非法 ----------------
    print("\n[M7] replaces 指向不存在 → 忽略 + warning")
    items, warns = run({"items": [
        {"type": "FACT", "text": "新内容。", "source_event_ids": [],
         "replaces": ["mem_NOPE"]}]})
    ids = {i.id for i in items}
    check("旧条目未被误删", {"mem_old1", "mem_old2", "mem_old3"} <= ids)
    check("有 warning", any("replaces" in w for w in warns), str(warns))

    # ---------------- M8 虚构来源 ----------------
    print("\n[M8] 虚构 source_event_ids → 剔除")
    items, warns = parse_items({"items": [
        {"type": "FACT", "text": "虚构来源。", "source_event_ids": ["e1", "raw_event_FAKE"]}]},
        KNOWN, "v999")
    check("保留真实来源", items[0].source_event_ids == ["e1"], str(items[0].source_event_ids))
    check("有『不存在』warning", any("不存在" in w for w in warns), str(warns))

    # ---------------- M9 来源字段缺失 ----------------
    print("\n[M9] 来源字段缺失 → warning（Phase 11-3 修复）")
    items, warns = parse_items({"items": [{"type": "FACT", "text": "没写来源。"}]}, KNOWN, "v999")
    check("来源为空", items[0].source_event_ids == [])
    check("有『没有输出』warning", any("没有输出" in w for w in warns), str(warns))

    # ---------------- M10 重复来源 ----------------
    print("\n[M10] 重复来源 → 保序去重")
    items, _ = parse_items({"items": [
        {"type": "FACT", "text": "重复。", "source_event_ids": ["e3", "e1", "e3"]}]},
        KNOWN, "v999")
    check("去重且保序", items[0].source_event_ids == ["e3", "e1"],
          str(items[0].source_event_ids))

    # ---------------- M11 空 items 无 deletes ----------------
    print("\n[M11] ★空 items + 无 deletes → 旧条目全保留（不是清空）")
    items, warns = run({"items": []})
    ids = {i.id for i in items}
    check("★三条旧条目全在（防止整库清空）",
          {"mem_old1", "mem_old2", "mem_old3"} <= ids, str(sorted(ids)))
    check("有『未提及』warning", any("未提及" in w for w in warns))

    # ---------------- M12 第一版 ----------------
    print("\n[M12] 第一版（无旧条目）→ 正常产出")
    items, warns = merge_items({"items": [
        {"type": "FACT", "text": "首版条目。", "source_event_ids": ["e1"]}]},
        KNOWN, "v001", None)
    check("产出 1 条", len(items) == 1, str(len(items)))
    check("无『未提及』warning", not any("未提及" in w for w in warns), str(warns))

    # ---------------- M13 build_user_message 含旧条目 ----------------
    print("\n[M13] build_user_message 真的把旧条目列进输入")
    msg = build_user_message([], [], mk_prev())
    check("含『现有记忆』段", "现有记忆" in msg)
    check("含旧 id", "mem_old1" in msg and "mem_old3" in msg)
    check("含 replaces 说明", "replaces" in msg)
    check("含 deletes 说明", "deletes" in msg)
    msg0 = build_user_message([], [], None)
    check("无旧条目时不列该段", "第一版" in msg0, "")

    # ---------------- P9 雷1 回归：截断保尾弃头 + 游标安全水位 ----------------
    # 旧版 text[:MAX] 保头弃尾，砍掉的正是本轮新对话，而游标照样推进 → 静默永久丢。
    # 2026-11-21 更正：裁剪优先级重排为「对话最先裁（游标回退重喂），事件保最新
    # 12 条，旧记忆最新优先吃子预算」—— 旧顺序实测把事件和记忆全部裁光
    # （events 0/24、memory 0/711），整理员每轮失忆、条目无界增长。断言不变。
    print("\n[P9] 雷1 回归：截断保尾弃头，游标只记真正进 prompt 的 seq")
    import consolidate as _cons
    _max_backup = _cons.MAX_CONVERSATION_CHARS
    try:
        _cons.MAX_CONVERSATION_CHARS = 3000

        big_turns = [
            {"seq": s, "at": f"2026-11-07 10:{s:02d}", "user": f"第{s}轮的问题" * 30,
             "assistant": f"第{s}轮的回答" * 30}
            for s in range(1, 201)
        ]
        text1, meta1 = build_user_message_ex([], big_turns, None)
        check("触发截断", meta1["truncated"] is True, str(meta1["truncated"]))
        check("最新轮在（保尾）", "#200 用户：" in text1, "")
        check("最老轮不在（弃头）", "第1轮的问题" not in text1, "")
        k = meta1["turns_kept_from_seq"]
        check("审计记下首条进 prompt 的 seq", k is not None and 1 < k <= 200, str(k))
        check("进 prompt 的轮数对账", meta1["turns_in_prompt"] == 200 - k + 1,
              f"{meta1['turns_in_prompt']} vs {200 - k + 1}")
        check("游标回退到首条进 prompt 的前一轮", resolve_cursor(meta1, 200) == k - 1,
              str(resolve_cursor(meta1, 200)))
        check("无超限放行", meta1["oversize_allowed"] is False, str(meta1["oversize_allowed"]))
        check("截断有显式告知（模型不知情会误判无信息）", "仅保留" in text1, "")

        # 事件全量膨胀是常态触发源：先牺牲事件（DB 有底），对话轮不动
        big_events = [
            {"event_id": f"e{s:03d}", "at": f"2026-11-07 {s % 24:02d}:00",
             "text": "事件正文" * 50}
            for s in range(1, 51)
        ]
        small_turns = [
            {"seq": 1, "at": "t", "user": "新对话一", "assistant": "回答一"},
            {"seq": 2, "at": "t", "user": "新对话二", "assistant": "回答二"},
        ]
        text2, meta2 = build_user_message_ex(big_events, small_turns, None)
        check("事件被截、对话没被截",
              meta2["events_kept"] < meta2["events_total"]
              and meta2["turns_kept_from_seq"] is None,
              f"ev {meta2['events_kept']}/{meta2['events_total']}")
        check("最新事件在（保尾）", "e050" in text2, "")
        check("两轮对话都在", "新对话一" in text2 and "新对话二" in text2, "")

        # 单轮就超限：放行超限，绝不截半轮（半轮会造成 seq 记账与实际不符）
        huge = [{"seq": 9, "at": "t", "user": "超长粘贴" * 800, "assistant": "答"}]
        text3, meta3 = build_user_message_ex([], huge, None)
        check("单轮超限整轮保留", "超长粘贴" in text3, "")
        check("标记 oversize_allowed", meta3["oversize_allowed"] is True,
              str(meta3["oversize_allowed"]))
        check("游标照常推进", resolve_cursor(meta3, 9) == 9, str(resolve_cursor(meta3, 9)))

        # resolve_cursor 纯函数边界
        check("游标：未截断 → 最后一轮", resolve_cursor({"turns_kept_from_seq": None}, 42) == 42, "")
        check("游标：空 meta → 透传", resolve_cursor({}, None) is None, "")
    finally:
        _cons.MAX_CONVERSATION_CHARS = _max_backup

    # ---------------- M14 保留条目版本标记 ----------------
    print("\n[M14] 保留的旧条目不改写 first_seen_version")
    items, _ = run({"items": []})
    kept1 = next(i for i in items if i.id == "mem_old1")
    check("first_seen_version 仍为 v001", kept1.first_seen_version == "v001",
          str(kept1.first_seen_version))

    # ---------------- M15 拒绝覆盖 ----------------
    print("\n[M15] save_version 拒绝覆盖")
    mv = memory_mod.MemoryVersion(version="v001", created_at="2026-01-01T00:00:00+08:00",
                                  model="m", items=[], source_range={}, note="t")
    memory_mod.save_version(mv)
    try:
        memory_mod.save_version(mv)
        check("第二次被拒", False, "竟然覆盖了")
    except Exception as e:
        check("第二次被拒", "拒绝覆盖" in str(e) or "已存在" in str(e), type(e).__name__)

    # ---------------- M16 异常 payload ----------------
    print("\n[M16] items 不是数组 → 抛 ConsolidateError")
    try:
        parse_items({"items": "nope"}, KNOWN, "v999")
        check("抛错", False, "没抛")
    except ConsolidateError:
        check("抛 ConsolidateError", True)

    # ---------------- 汇总 ----------------
    print("\n" + "=" * 76)
    # ---------------- SEG 按条蒸馏 v2（M-6）：payload 合并与游标合并 ----------------
    print("\n[SEG] 按条蒸馏 v2：段 payload 合并 + 游标合并")
    import consolidate as _cons2

    p1 = {"items": [{"type": "FACT", "text": "段一的事实", "source_event_ids": ["e1"]}],
          "emotion_revision": {"changes": {"care": "+1"}, "evidence_event_ids": ["e1"], "reason": "r1"}}
    p2 = {"items": [{"type": "FACT", "text": "段二的事实", "source_event_ids": []}],
          "deletes": [{"id": "mem_old3", "reason": "段二判废"}]}
    p3 = {"items": [{"type": "EPISODE", "text": "段三的经历", "source_event_ids": []}]}
    comb = _cons2._merge_segment_payloads([p1, p2, p3])
    check("SEG items 三段拼接", len(comb["items"]) == 3, str(len(comb["items"])))
    check("SEG deletes 拼接", comb.get("deletes") == p2["deletes"], str(comb.get("deletes")))
    check("SEG 情绪提案取第一条", comb.get("emotion_revision") == p1["emotion_revision"], "")
    m1 = {"truncated": False, "events_kept": 12, "events_total": 24, "memory_kept": 152,
          "memory_total": 740, "turns_total": 40, "turns_in_prompt": 40,
          "turns_kept_from_seq": None, "oversize_allowed": False}
    m2 = {"truncated": True, "events_kept": 12, "events_total": 24, "memory_kept": 152,
          "memory_total": 740, "turns_total": 40, "turns_in_prompt": 12,
          "turns_kept_from_seq": 5, "oversize_allowed": False}
    meta = _cons2._merge_segment_meta([m1, m2])
    check("SEG 审计：turns 求和", meta["turns_in_prompt"] == 52 and meta["turns_total"] == 80,
          str(meta["turns_in_prompt"]))
    # 2026-11-21 口径修正：events_kept 必须与 events_total 同口径（取峰值），
    # 旧断言 `events_kept == 24` 是两段各 12 求和来的，实测日志会打出「132/27」这种
    # 保留数大于总数的读数。跨段总投喂量另记 events_sent_total。
    check("SEG 审计：事件取峰值且不超过总数",
          meta["events_kept"] == 12 and meta["events_total"] == 24, str(meta["events_kept"]))
    check("SEG 审计：跨段总投喂量单独记录", meta["events_sent_total"] == 24,
          str(meta.get("events_sent_total")))
    check("SEG 审计：记忆取峰值", meta["memory_kept"] == 152, str(meta["memory_kept"]))
    check("SEG 游标：段内截断 → 回退到最早安全水位", meta["turns_kept_from_seq"] == 5,
          str(meta["turns_kept_from_seq"]))
    check("SEG 截断标记任一命中", meta["truncated"] is True, "")
    check("SEG 空段列表不崩", _cons2._merge_segment_payloads([]) == {"items": []}, "")

    # ---------------------------------------------------------------
    # [DUP] 跨段近重复折叠（2026-11-21 优化）
    # 事故形状：11 段各自改写同一事实 → 「DeepSeek Harness」17 条、
    # 「晚上工作过一年多」13 条；v045 近重复 171/1003，把真正不同的旧记忆
    # 挤出 12000 字符的记忆窗口。
    # ---------------------------------------------------------------
    print("\n[DUP] 跨段近重复折叠（同类型 + 相似度 ≥0.90）")
    _dup_in = [
        {"type": "FACT", "text": "用户最近在军训，很忙，没时间搓程序，回来就睡觉。",
         "source_event_ids": ["e1"]},
        {"type": "FACT", "text": "用户最近在军训，很忙，没时间搓程序，回来就睡觉了。",
         "source_event_ids": ["e2"]},
        {"type": "FACT", "text": "用户养了一盆茉莉，是从花市买的。",
         "source_event_ids": ["e3"]},
        {"type": "EPISODE", "text": "用户最近在军训，很忙，没时间搓程序，回来就睡觉。",
         "source_event_ids": ["e4"]},
        {"type": "FACT", "text": "用户提到 dsh；待确认安装路径。",
         "source_event_ids": ["e5"], "replaces": ["mem_old9"]},
    ]
    _dup_out, _dup_n = _cons2.collapse_near_duplicates(_dup_in)
    _merged = [x for x in _dup_out if "军训" in x["text"] and x["type"] == "FACT"]
    check("DUP 同义改写的两条折成一条（FACT 剩 1 条）", len(_merged) == 1, str(len(_merged)))
    check("DUP 来源取并集（证据不丢）",
          sorted(_merged[0]["source_event_ids"]) == ["e1", "e2"],
          str(_merged[0]["source_event_ids"]))
    check("DUP 保留更长的文本", _merged[0]["text"].endswith("睡觉了。"), _merged[0]["text"])
    check("DUP 不同类型不被折掉（EPISODE 仍在）",
          any(x["type"] == "EPISODE" for x in _dup_out), "")
    check("DUP 不同事实不被误折（茉莉仍在）",
          any("茉莉" in x["text"] for x in _dup_out), "")
    check("DUP 带 replaces 的条目不参与折叠",
          any(x.get("replaces") for x in _dup_out), "")
    check("DUP 折叠计数正确", _dup_n == 1, str(_dup_n))

    # 剪枝等价性（2026-11-21 性能优化）：长度分桶剪枝必须与「全量两两比对」逐条一致。
    # 踩过的坑：长度下界写成 阈值*L（0.90）时，v045 少折 10 对（194 vs 204）——
    # 正确下界是 阈值/(2-阈值)=0.818，因为 difflib 的 ratio = 2M/(len1+len2) ≤ 2min/(min+max)。
    import difflib as _difflib

    def _brute_dup_ref(items, threshold=0.90):
        kept, kn, folded = [], [], 0
        for it in items:
            norm = _cons2._dedupe_norm(it.get("text"))
            hit = None
            for idx, prev in enumerate(kept):
                if prev.get("replaces"):
                    continue
                if (prev.get("type") or "") != (it.get("type") or ""):
                    continue
                if _difflib.SequenceMatcher(None, norm, kn[idx]).ratio() >= threshold:
                    hit = idx
                    break
            if hit is None:
                kept.append(it)
                kn.append(norm)
                continue
            tgt = kept[hit]
            tgt["source_event_ids"] = list(dict.fromkeys(
                [str(x) for x in (tgt.get("source_event_ids") or [])]
                + [str(x) for x in (it.get("source_event_ids") or [])]))
            if len(it.get("text") or "") > len(tgt.get("text") or ""):
                tgt["text"] = it["text"]
                kn[hit] = norm
            folded += 1
        return kept, folded

    _len_probe = [
        {"type": "FACT", "text": "用户最近在军训，很忙，没时间搓程序，回来就睡觉。",
         "source_event_ids": ["p1"]},
        {"type": "FACT", "text": "用户最近在军训，很忙，没时间搓程序，回来就睡觉",   # 差一个字、少一个句号
         "source_event_ids": ["p2"]},
        {"type": "FACT", "text": "用户最近在军训，很忙，没时间搓程序，回来就睡。",   # 更短，仍应命中
         "source_event_ids": ["p3"]},
        {"type": "FACT", "text": "用户养了一盆茉莉，是从花市买的。",
         "source_event_ids": ["p4"]},
        {"type": "FACT", "text": "用户养了一盆茉莉。",                               # 明显更短，不该折
         "source_event_ids": ["p5"]},
        {"type": "EPISODE", "text": "用户最近在军训，很忙，没时间搓程序，回来就睡觉。",
         "source_event_ids": ["p6"]},
    ]
    import copy as _copy
    _ok, _of = _cons2.collapse_near_duplicates(_copy.deepcopy(_len_probe))
    _rk, _rf = _brute_dup_ref(_copy.deepcopy(_len_probe))
    check("DUP 剪枝与全量比对折叠数一致", _of == _rf, f"剪枝={_of} 全量={_rf}")
    check("DUP 剪枝与全量比对结果逐条一致",
          [x["text"] for x in _ok] == [x["text"] for x in _rk]
          and [x.get("source_event_ids") for x in _ok] == [x.get("source_event_ids") for x in _rk],
          "")
    check("DUP 长度差过大的不误折（「茉莉」短句保留）",
          any(x["text"] == "用户养了一盆茉莉。" for x in _ok), "")

    # ---------------------------------------------------------------
    # [CS] 链同步不许抹掉整理游标（2026-11-21 P0 回归）
    #
    # 事故形状：整理器只读最新一版的 source_range["conversation_to_seq"] 做增量；
    # 链同步新建版本时没传 source_range → 游标归零 → 下一轮把全部历史当「待整理」
    # 重跑一遍（实测 11 段/次、一晚 56 万 tokens、记忆条目 781→1003）。
    # 修复：同步版本**原样继承**上一版游标（同步不消费对话，不该推进也不该清零）。
    # ---------------------------------------------------------------
    print("\n[CS] 链同步不抹整理游标（P0 回归，2026-11-21）")
    import chain_sync as _cs_mod
    import memory as _mem2
    from datetime import datetime as _dt

    _now_iso = _dt.now().astimezone().isoformat()
    _prev = _mem2.MemoryVersion(
        version="v900", created_at=_now_iso, model="deepseek-flash",
        items=[_mem2.MemoryItem(id="mem_prev1", type="FACT", text="既有记忆 A",
                                source_event_ids=[])],
        previous_version="v899", prompt_sha256="0" * 64, note="回归用上一版",
        source_range={"conversation_from_seq": 1, "conversation_to_seq": 416},
    )
    _mem2.save_version(_prev)
    _orig_latest = _cs_mod.core_candidates._latest_version
    try:
        _cs_mod.core_candidates._latest_version = lambda: (16, [
            {"text": "core 链新增的一条事实", "type": "FACT",
             "source_event_ids": [], "category": "测试"}])
        _res = _cs_mod.sync_core_to_main()
        _saved = _mem2.load_version(_res["version"]) if _res.get("version") else None
        check("CS 同步产出了新版本", _res.get("version") is not None, str(_res))
        check("CS 游标原样继承（不被抹成空）",
              _saved is not None
              and _saved.source_range.get("conversation_to_seq") == 416,
              str(_saved.source_range if _saved else None))
        _res2 = _cs_mod.sync_core_to_main()
        check("CS 幂等：重跑零新增零新版本",
              _res2.get("added") == 0 and _res2.get("version") is None, str(_res2))
    finally:
        _cs_mod.core_candidates._latest_version = _orig_latest

    failed = [n for n, g, _ in CHECKS if not g]
    for n, g, d in CHECKS:
        if not g:
            print(f"  [失败] {n}" + (f"  ({d})" if d else ""))
    print("=" * 76)
    print(f"共 {len(CHECKS)} 项，通过 {len(CHECKS)-len(failed)} 项，失败 {len(failed)} 项。")
    print("说明：完全离线，未调模型、未产生费用；正式数据只读。")
    shutil.rmtree(TEMP_ROOT, ignore_errors=True)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
