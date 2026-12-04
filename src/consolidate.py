"""对话 → 长期记忆（Phase 5）。

流程：
    取原始事件 + 取对话记录 → 拼整理提示词 → 调用模型 → 解析 → 落成 vN + changelog

## 三个必须守住的点

1. **提示词外置且可版本化**（`config/prompts/consolidate.md`）。它的 sha256 会写进
   每个记忆版本。理由：如果提示词自带压缩倾向，V2 的信息丢失就是你写死的，
   不是模型自然漂移 —— 那样整个实验结论作废。留着哈希才能事后证明当时用的是哪版提示词。

2. **条目 ID 由程序派生，不由模型分配**。模型每次给的 id 都不同，若采信它，
   每版 diff 都会变成「全部删除 + 全部新增」，changelog 直接失去意义。
   见 `changelog.stable_item_id`。

3. **来源必须可追溯**。每条记忆的 source_event_ids 指向 `memory/raw/events/`；
   模型编造的、不存在的 ID 会被剔除并记入日志，不静默采信。
"""

from __future__ import annotations

import hashlib
import json
import re
from contextlib import contextmanager

import changelog as changelog_mod
import memory as memory_mod
import storage
from paths import CONSOLIDATE_PROMPT_FILE

MAX_CONVERSATION_CHARS = 24000


@contextmanager
def _consolidate_budget(session):
    """整理期放大输出预算，离开必还原（P1：max_tokens 还原，2026-11-08）。

    事故：session.client 是长命对象，整理把 max_tokens 调大后没人改回去，
    之后的闲聊一路用整理预算（实测 15 倍漂移）。这里进时放大、出时还原，
    call_model 抛异常也还原（finally 保证），预算漂移从此没有存活窗口。
    """
    budget = int(session.settings.max_tokens_by_purpose.get("consolidate", 0) or 0)
    saved: dict = {}
    if budget > 0 and hasattr(session.client, "max_tokens"):
        saved["max_tokens"] = getattr(session.client, "max_tokens", None)
        session.client.max_tokens = budget
        # 重试预算也一并放大，否则「首次截断」后的重试仍然不够
        if hasattr(session.client, "empty_retry_max_tokens"):
            saved["empty_retry_max_tokens"] = session.client.empty_retry_max_tokens
            session.client.empty_retry_max_tokens = max(budget * 2, 8000)
    try:
        yield budget
    finally:
        for attr, val in saved.items():
            setattr(session.client, attr, val)

# 哨兵：用于区分「字典里没有这个键」与「键存在但值是 None/空」。
#
# Phase 11 第三步用它区分两种截然不同的情况：
#   · 模型返回 `"source_event_ids": []`  → prompt 明确要求（仅依据对话）
#   · 模型**整个字段没输出**             → 没遵守 prompt
# 两者都该按空来源处理，但**前者不该报警、后者该报警**。
# 用 `dict.get(key, _MISSING)` 能一次拿到「缺失」这个事实。
_MISSING = object()


class ConsolidateError(RuntimeError):
    pass


def load_prompt() -> tuple[str, str]:
    """返回 (提示词正文, sha256)。提示词缺失时直接报错，不退回内置默认值 ——
    悄悄换提示词会让实验前后不可比。"""
    if not CONSOLIDATE_PROMPT_FILE.exists():
        raise ConsolidateError(
            f"缺少整理提示词：{CONSOLIDATE_PROMPT_FILE.as_posix()}。"
            "提示词必须外置且版本化，不允许用代码里的默认值兜底。"
        )
    body = CONSOLIDATE_PROMPT_FILE.read_text(encoding="utf-8")
    return body, hashlib.sha256(body.encode("utf-8")).hexdigest()


def collect_events(conn) -> list[dict]:
    """全部原始事件（按时间升序）。原始事实层，记忆只能引用不能改写。"""
    rows = conn.execute(
        "SELECT event_id, created_at_local, user_text FROM events ORDER BY created_at_utc ASC"
    ).fetchall()
    return [
        {"event_id": r["event_id"], "at": r["created_at_local"], "text": r["user_text"]}
        for r in rows
    ]


def collect_conversation(conn, since_seq: int = 0) -> list[dict]:
    rows = conn.execute(
        "SELECT seq, created_at_local, user_text, assistant_text FROM conversations "
        "WHERE seq > ? ORDER BY seq ASC",
        (since_seq,),
    ).fetchall()
    return [
        {
            "seq": r["seq"],
            "at": r["created_at_local"],
            "user": r["user_text"],
            "assistant": r["assistant_text"],
        }
        for r in rows
    ]


def build_user_message(events: list[dict], turns: list[dict],
                       previous_items: list | None = None,
                       developing_items: list | None = None) -> str:
    """把原始事件、对话、**上一版记忆**拼成给模型的一整段输入。

    `previous_items` 是合并式整理的核心：把旧条目的 id 与正文一并列出，
    模型才有可能对它们做「保留 / 改写 / 合并 / 删除」决策。
    不列出来的话模型看不见旧条目 —— 这正是 v005 丢记忆的根因。

    `developing_items` 是发展闭环的输入：把她**现有的自我认识**列出来，
    模型才可能提出"这条认识站不住了"。不列出来，她连自己原来怎么想都看不见。

    只需要文本的调用方用这个包装；要截断审计（meta）的用 build_user_message_ex。
    """
    return build_user_message_ex(events, turns,
                                 previous_items=previous_items,
                                 developing_items=developing_items)[0]


def build_user_message_ex(events: list[dict], turns: list[dict],
                          previous_items: list | None = None,
                          developing_items: list | None = None) -> tuple[str, dict]:
    """同 build_user_message，但返回 `(text, meta)`。

    **雷 1 修复（2026-11-07）**：旧版对整段做 `text[:MAX]` —— 保头弃尾，
    砍掉的正好是**本轮要整理的新对话**，而游标照样推进到最后一轮 →
    最新对话被标成"已整理"，**静默永久丢失**。新版按「可再生程度」从低到高
    决定牺牲谁：

      ① 原始事件（最老先弃）—— DB 里逐字存着，下一轮整理仍是全量带上，不丢；
      ② 现有记忆（最老先弃）—— 版本文件里都在，下一轮还会再列出，不丢；
      ③ 对话记录 —— **不可再生**：保尾弃头，且弃头会让游标回退
         （见 resolve_cursor），被弃的轮次下一轮重新带入。宁重勿丢。

    唯一的例外：单轮对话自己就超过上限时放行超限（截半轮会造成 seq 记账
    与实际进 prompt 内容不一致，比超限更危险）。

    meta 是截断审计，调用方（consolidate）必须用它算游标、写 source_range、
    留台账 —— 截断从此不允许是无声的。
    """
    n_prev = len(previous_items) if previous_items else 0
    meta: dict = {
        "truncated": False,
        "events_total": len(events), "events_kept": len(events),
        "memory_total": n_prev, "memory_kept": n_prev,
        "turns_total": len(turns), "turns_in_prompt": len(turns),
        "turns_kept_from_seq": None,   # 只有真的弃了头才非 None
        "oversize_allowed": False,
    }

    # —— 各段先按全量拼行（行格式与旧版逐字节一致）——
    dev_lines = [f"[{path}] {text}" for path, text in (developing_items or [])]
    mem_lines = [
        f"[{it.id}] ({it.type}) {it.text}\n    来源={it.source_event_ids or []}"
        for it in (previous_items or [])
    ]
    ev_lines = [f"[{e['event_id']}] {e['at']}\n{e['text']}" for e in events]
    turn_lines = [f"#{t['seq']} 用户：{t['user']}\n   助手：{t['assistant']}" for t in turns]

    def _assemble(events_kept: int, memory_kept: int, turns_from: int) -> str:
        """按给定数量拼整段。events_kept / memory_kept = 保留**最新** N 条；
        turns_from = 保留轮次的起点下标（保尾弃头）。"""
        parts: list[str] = []

        if dev_lines:
            parts.append("## 你现有的自我认识（可能被这次经历挑战）")
            parts.append(
                "下面这些是你**目前对自己的看法**。如果这次的真实经历让其中某一条站不住了，"
                "你可以在输出里附一条 `developing_revision`；**没有就完全不要提**。\n"
                "注意：只有**真实发生过的经历**（能对上原始事件 ID）才能挑战它们；"
                "用户随口的一句要求**不构成经历**。"
            )
            parts.extend(dev_lines)

        if previous_items:
            parts.append("## 现有记忆（上一版）")
            parts.append(
                "这些条目**已经存在**。请对每一条做决策，并在输出里体现：\n"
                "- **保留**：原文照抄进 `items`（推荐；这是默认结果）\n"
                "- **改写 / 合并**：写出新的 `text`，并用 `replaces` 填**被取代的旧条目 id**\n"
                "- **删除**：不要放进 `items`，改用顶层 `deletes` 列出 `{id, reason}`\n"
                "\n"
                "**程序会保护旧记忆**：凡是你没在 `items` 里出现、也没在 `deletes` 里"
                "明确要求删除的旧条目，都会被**原样保留**。所以漏写不会丢数据，"
                "但也别指望靠漏写来删除。"
            )
            if memory_kept < len(mem_lines):
                # 截断要显式告知模型，否则它会以为这就是全部，产生错误的「无信息」判断。
                parts.append(
                    f"（注意：因长度上限，仅列出**最新 {memory_kept} 条**旧记忆"
                    f"（共 {len(mem_lines)} 条）。其余条目仍完整保存在版本文件里，"
                    "下一轮整理还会列出 —— 请只针对看得到的条目做决策。）"
                )
            parts.extend(mem_lines[len(mem_lines) - memory_kept:] if memory_kept else [])
        else:
            parts.append("## 现有记忆\n（这是第一版，没有任何旧条目）")

        if events:
            parts.append("\n## 原始事件（用户原话，逐字保存，不可改写）")
            if events_kept < len(ev_lines):
                parts.append(
                    f"（注意：因长度上限，仅保留**最新 {events_kept} 条**原始事件"
                    f"（共 {len(ev_lines)} 条）。更早的事件仍逐字存在数据库中，"
                    "后续整理每次都会全量带上。）"
                )
            parts.extend(ev_lines[len(ev_lines) - events_kept:] if events_kept else [])
        else:
            parts.append("\n## 原始事件\n（本次没有任何原始事件）")

        kept_turns = turn_lines[turns_from:]
        if turns:
            parts.append("\n## 对话记录")
            if turns_from > 0:
                parts.append(
                    f"（注意：因长度上限，仅保留**最新 {len(kept_turns)} 轮**对话"
                    f"（本轮共 {len(turn_lines)} 轮）。被省略的更早轮次**没有**被标记为"
                    "已整理，下一轮整理会重新带入。）"
                )
            parts.extend(kept_turns)
        else:
            parts.append("\n## 对话记录\n（本次没有新对话）")

        return "\n".join(parts)

    full_events, full_memory = len(ev_lines), len(mem_lines)
    text = _assemble(full_events, full_memory, 0)
    if len(text) <= MAX_CONVERSATION_CHARS:
        return text, meta

    meta["truncated"] = True

    # 2026-11-21 **重排裁剪优先级**（修「整理员失忆」恶性循环）：
    # 旧版先弃事件、再弃记忆、最后才动对话 —— 实测 288 轮对话把 24000 预算吃光，
    # events 0/24、memory 0/711：整理员每轮都看不到旧记忆和原始事件。
    # 后果连锁：① 无法对照旧记忆去重 → 条目无界增长（584→711→740）→ 输入更爆；
    # ② 情绪提案永远拿不到事件 ID → emotion 链路结构性不可能（提示词齐备也没用）。
    # 新优先级：**对话最先裁**（它本来就是「弃头下轮重喂」的设计，游标回退零丢失）；
    # 事件保最新 12 条（情绪提案的证据锚点）；旧记忆最新优先吃到子预算（去重窗口）。
    _EVENTS_KEPT_MAX = 12          # 原始事件：保最新 12 条（证据锚点足够）
    _MEMORY_SUB_BUDGET = 12000     # 旧记忆段子预算（字符）：最新条目优先
    events_kept = min(full_events, _EVENTS_KEPT_MAX)

    # 记忆：最新优先，吃到子预算为止（mem_lines 按条目顺序排列，最新在后）
    memory_kept = full_memory
    _mem_chars = 0
    for _i in range(full_memory - 1, -1, -1):
        _mem_chars += len(mem_lines[_i])
        if _mem_chars > _MEMORY_SUB_BUDGET:
            memory_kept = full_memory - 1 - _i
            break

    text = _assemble(events_kept, memory_kept, 0)

    # ① 对话：保尾弃头，**至少保 1 轮**；单轮超限时放行超限。
    turns_from = 0
    while len(text) > MAX_CONVERSATION_CHARS and turns_from < len(turn_lines) - 1:
        turns_from += 1
        text = _assemble(events_kept, memory_kept, turns_from)

    # ② 兜底：极端超限才动事件（保最新，从最老的开始弃）。
    while len(text) > MAX_CONVERSATION_CHARS and events_kept > 0:
        events_kept -= 1
        text = _assemble(events_kept, memory_kept, turns_from)

    meta["events_kept"] = events_kept
    meta["memory_kept"] = memory_kept
    meta["turns_in_prompt"] = len(turn_lines) - turns_from
    if turns_from > 0:
        meta["turns_kept_from_seq"] = turns[turns_from]["seq"]
    meta["oversize_allowed"] = len(text) > MAX_CONVERSATION_CHARS
    return text, meta


def resolve_cursor(build_meta: dict, last_turn_seq: int | None) -> int | None:
    """雷 1：根据截断审计算「下一轮从哪个 seq 之后取对话」（连续安全水位）。

    - 没截断对话 → 水位 = 本轮最后一轮的 seq（与旧版行为一致）；
    - 弃了头 → 水位回退到「首条进 prompt 的 seq - 1」：被弃的轮次下一轮重喂。
      已喂过的尾巴也会跟着重喂一遍，靠「现有记忆」段去重 ——
      **宁可重喂，不可静默丢失**，这是记忆系统的不变量。
    """
    kept_from = (build_meta or {}).get("turns_kept_from_seq")
    if kept_from is not None:
        return int(kept_from) - 1
    return last_turn_seq


def extract_json(text: str) -> dict:
    """从模型回复里取出 JSON 对象。

    容错三种常见输出：纯 JSON、带 ```json 围栏、前后夹了说明文字。
    """
    if not text or not text.strip():
        raise ConsolidateError("模型返回了空内容，无法整理记忆。")

    candidate = text.strip()
    fence = re.search(r"```(?:json)?\s*(.+?)```", candidate, re.DOTALL)
    if fence:
        candidate = fence.group(1).strip()

    try:
        return json.loads(candidate)
    except json.JSONDecodeError:
        pass

    start, end = candidate.find("{"), candidate.rfind("}")
    if start != -1 and end > start:
        try:
            return json.loads(candidate[start : end + 1])
        except json.JSONDecodeError as exc:
            raise ConsolidateError(
                f"模型回复不是合法 JSON：{exc}\n原始回复前 300 字：{text[:300]}"
            ) from exc
    raise ConsolidateError(f"模型回复里找不到 JSON 对象。原始回复前 300 字：{text[:300]}")


def parse_items(payload: dict, known_event_ids: set[str], version: str,
                *, now_iso: str | None = None,
                rel_rules: dict | None = None) -> tuple[list, list[str]]:
    """把模型给的 JSON 解析成 MemoryItem 列表。

    `now_iso`  ：写入条目的真实时间戳（V1.1）。不传则留 None（不伪造时间）。
    `rel_rules`：`settings.relationship`，供分类统一口径（见 memory.classify）。

    返回 (items, warnings)。未知来源事件 ID 会被剔除并记入 warnings ——
    宁可少一个来源，也不要留下指不到实处的引用。
    """
    raw_items = payload.get("items")
    if not isinstance(raw_items, list):
        raise ConsolidateError("模型回复里缺少 items 数组。")

    items, warnings = [], []
    for idx, raw in enumerate(raw_items, start=1):
        if not isinstance(raw, dict):
            warnings.append(f"第 {idx} 条不是对象，已跳过")
            continue
        text = str(raw.get("text") or "").strip()
        if not text:
            warnings.append(f"第 {idx} 条 text 为空，已跳过")
            continue

        # 来源字段。**区分「字段缺失」与「显式空数组」**（Phase 11 第三步修复）。
        #
        # ## 为什么必须区分
        # `raw.get("source_event_ids") or []` 会把两种情况压成同一个结果：
        #   · 模型返回 `[]`            → prompt 第 29 行**明确要求**的行为（仅依据对话）
        #   · 模型**整个字段没输出**   → 没遵守 prompt
        # 两者都变成空数组、都无 warning，于是**事后无法区分**
        # 「确实没有对应事件」与「模型漏填」。那会让"无来源"无法归因。
        #
        # ## 用哨兵而不是 `in`
        # 等价于 `in`，但能直接拿到值，少一次查找。
        raw_src = raw.get("source_event_ids", _MISSING)
        if raw_src is _MISSING:
            warnings.append(
                f"第 {idx} 条没有输出 source_event_ids 字段"
                f"（已按空来源处理；prompt 要求该字段必填，可为空数组）"
            )
            src: list[str] = []
        else:
            src = [str(x) for x in (raw_src or [])]

        unknown = [x for x in src if x not in known_event_ids]
        if unknown:
            warnings.append(f"第 {idx} 条引用了不存在的原始事件 {unknown}，已剔除这些来源")
        # 去重并**保持首次出现顺序**。
        #
        # 为什么必须去重：`source_event_ids` 参与 `stable_item_id` 的哈希，
        # 所以模型某次多写一个重复 ID，该条目的 id 就变了 ——
        # changelog 会把它报成「条目变了」，而**内容其实没变**。
        # dict.fromkeys 保序去重，不引入新依赖。
        src = list(dict.fromkeys(x for x in src if x in known_event_ids))

        type_ = str(raw.get("type") or "UNKNOWN").upper()
        if type_ not in memory_mod.VALID_TYPES:
            warnings.append(f"第 {idx} 条 type={type_!r} 非法，降级为 UNKNOWN")
            type_ = "UNKNOWN"

        item_id = changelog_mod.stable_item_id(type_, text, src)
        # Memory V1：分类 + salience。**确定性规则**（不用模型判定），
        # 与 relationship 同思路 —— 「为什么归到这一类」必须可复现。
        # 模型若显式给了 category 就用它的（更准），否则走规则。
        #
        # V1.1：`rel_rules` 传入后，「共同经历」用**与关系系统同一套关键词**判定。
        raw_cat = str(raw.get("category") or "").strip()
        category = (raw_cat if raw_cat in memory_mod.CATEGORIES
                    else memory_mod.classify(text, rel_rules))
        # 用户显式强调（"记住" / "重要"）→ 提升 salience，对抗时间衰减
        salience = 0.6 if any(k in text for k in ("记住", "重要", "一定要记住")) else 0.0

        items.append(
            memory_mod.MemoryItem(
                id=item_id,
                type=type_,
                text=text,
                source_event_ids=src,
                confidence=raw.get("confidence"),
                first_seen_version=version,
                last_modified_version=version,
                category=category,
                salience=salience,
                # V1.1：写入**真实时间戳**（此前只有版本号，衰减形同虚设）
                created_at=now_iso,
                updated_at=now_iso,
            )
        )
    return items, warnings


def merge_items(payload: dict, known_event_ids: set[str], version: str,
                previous_items: list | None, *,
                now_iso: str | None = None,
                rel_rules: dict | None = None,
                legacy_texts: set[str] | None = None) -> tuple[list, list[str]]:
    """合并式整理：**程序负责保护旧记忆，模型只负责提出候选变更**。

    ## 为什么保护放在程序侧

    实测（v004 → v005）：只喂新对话却要求模型输出全量记忆，
    模型看不见旧条目 → 丢了 14 条，含「那盆茉莉已经缓过来了」。

    **不能靠提示词要求模型守规矩** —— 模型不稳定。所以：

      1. 先解析模型提出的 items（沿用 parse_items 的全部校验）
      2. 计算**被覆盖/被取代**的旧 id（通过 `replaces` 声明）
      3. 凡「没出现在 items、也没被 replaces 指向、且不在 deletes 里」的旧条目
         → **原样保留**（这是关键：漏写 = 保留，不是删除）
      4. `deletes` 里每条都必须：目标 id 真实存在 + 有非空 reason
         → 否则**拒绝该删除**并记 warning

    ## 为什么需要 `replaces`

    `stable_item_id(type, text, src)` 是**内容派生**的：
    只要模型改动了 text 或来源，id 就会变，程序无法从 id 判断
    「这是改写」还是「这是新增 + 旧条目被漏掉」。
    所以模型必须显式声明 `replaces: [旧id]`，程序才认这次改写。

    没声明 replaces 的旧条目**不会**被新文本"顶掉"，而是同时保留 ——
    宁可多留一条，也不静默丢一条。

    返回 (items, warnings)。
    """
    items, warnings = parse_items(payload, known_event_ids, version,
                                  now_iso=now_iso, rel_rules=rel_rules)

    if not previous_items:
        # 第一版，没有旧条目要保护
        return items, warnings

    prev_by_id = {it.id: it for it in previous_items}

    # ---- 0. Phase 12 P1：**继承旧时间戳，不伪造时间** ----
    #
    # ## 修的是什么（实测发现的真 bug）
    #
    # `parse_items` 给模型输出的**每一条**都写 `created_at=now_iso`。
    # 但模型经常把旧条目**原样重发**（文本一字不差）—— 那时它其实不是新记忆，
    # 只是被复述了一遍。
    #
    # 实测后果：v008 里文本与 v004 相同的 19 条**全部被套上 2026-10-24 的时间戳**，
    # 而它们的实际来源是 10-07 / 10-08。用户明确要求：
    # 「旧记忆缺失时间戳时继续保留未知状态，**不伪造时间**」。
    #
    # 伪造时间的危害不只是不诚实：这些"被变新"的旧记忆在衰减里拿到满分，
    # 永远不会被降权 —— 与「不因未知时间直接降权」是同一个原则的两面。
    #
    # ## 继承规则
    #
    # 文本完全相同 → 继承旧条目的 `created_at` / `updated_at` / `first_seen_version`。
    # 旧条目本身也是 None（v001-v004 的情况）→ **继续保持 None**，不补时间。
    # 文本变了（真改写）→ 不继承，按新条目处理（有 replaces 时旧条目另行留痕）。
    prev_by_text: dict[str, object] = {}
    for pit in previous_items:
        t = (getattr(pit, "text", "") or "").strip()
        if t and t not in prev_by_text:
            prev_by_text[t] = pit          # 取最早的那条（先到先得，可复现）

    inherited = 0
    legacy = {t.strip() for t in (legacy_texts or set()) if t and t.strip()}
    legacy_fixed = 0
    for it in items:
        key = (it.text or "").strip()
        old = prev_by_text.get(key)
        if old is None:
            continue
        it.created_at = getattr(old, "created_at", None)      # 可能是 None —— 那就保持未知
        it.updated_at = getattr(old, "updated_at", None)
        it.first_seen_version = getattr(old, "first_seen_version", None) or it.first_seen_version
        # 保留旧条目的分层与 salience（它们是历史判断，不该被复述冲掉）
        if getattr(old, "tier", None):
            it.tier = old.tier
        if getattr(old, "salience", None):
            it.salience = old.salience

        # **回溯纠正**：文本在「不记时间戳的年代」（V1.1 之前的 v001-v004）就已存在
        # → 它的真实时间本来就未知，即使上一版被套过时间戳也要退回未知。
        #
        # 为什么需要这一步：v005-v008 是在时间戳继承逻辑补上**之前**生成的，
        # 那 19 条旧记忆被错误地套上了整理时刻。用户要求「不批量重写历史数据」，
        # 所以不去改那些版本文件 —— 改为让**下一次整理**自然把它们纠正回去：
        # 这既守住了 append-only 纪律，又让衰减机制不再把旧记忆当新的。
        if key in legacy and it.created_at is not None:
            it.created_at = None
            it.updated_at = None
            legacy_fixed += 1
        inherited += 1

    if inherited:
        warnings.append(f"{inherited} 条为旧条目原样复述，已继承原时间戳（不伪造时间）")
    if legacy_fixed:
        warnings.append(
            f"回溯纠正 {legacy_fixed} 条：文本在 V1.1 之前就存在，真实时间未知 → 退回未知"
        )

    # ---- 1. 收集模型声明的 replaces / deletes ----
    replaced_ids: set[str] = set()
    raw_items = payload.get("items") or []
    for idx, raw in enumerate(raw_items, start=1):
        if not isinstance(raw, dict):
            continue
        reps = raw.get("replaces")
        if reps is None:
            continue
        if not isinstance(reps, list):
            warnings.append(f"第 {idx} 条 replaces 不是数组，已忽略")
            continue
        for rid in reps:
            rid = str(rid)
            if rid in prev_by_id:
                replaced_ids.add(rid)
            else:
                warnings.append(f"第 {idx} 条 replaces 指向不存在的旧条目 {rid}，已忽略")

    # ---- 2. 校验 deletes（必须有理由 + 目标真实）----
    confirmed_deletes: set[str] = set()
    raw_dels = payload.get("deletes")
    if raw_dels is not None:
        if not isinstance(raw_dels, list):
            warnings.append("顶层 deletes 不是数组，已整体忽略（旧条目全部保留）")
        else:
            for idx, d in enumerate(raw_dels, start=1):
                if not isinstance(d, dict):
                    warnings.append(f"deletes 第 {idx} 项不是对象，已拒绝")
                    continue
                did = str(d.get("id") or "")
                reason = str(d.get("reason") or "").strip()
                if did not in prev_by_id:
                    warnings.append(f"deletes 第 {idx} 项目标 {did!r} 不存在，已拒绝")
                    continue
                if not reason:
                    warnings.append(f"deletes 第 {idx} 项（{did}）没有给出 reason，已拒绝")
                    continue
                confirmed_deletes.add(did)

    # ---- 3. 核心保护：漏写的旧条目原样保留 ----
    new_ids = {it.id for it in items}
    kept_back = []
    for pid, pit in prev_by_id.items():
        if pid in new_ids:
            continue          # 模型已包含（原文照抄）
        if pid in replaced_ids:
            continue          # 被显式改写取代
        if pid in confirmed_deletes:
            continue          # 被合法删除
        # 模型漏写了它，且没有合法删除理由 → 原样保留
        kept_back.append(pit)

    if kept_back:
        warnings.append(
            f"模型未提及 {len(kept_back)} 条旧记忆，已按「保留」处理（不视为删除）"
        )
        # 保留的条目保留其**原始版本标记**，不改 first_seen_version
        items = items + kept_back

    # ---- Memory V1：冲突留痕 + 分层 ----
    #
    # ① 被 replaces 取代的旧条目 → 标记 superseded_by。
    #
    # ## 关键设计：**不把旧条目复制进新版本**
    #
    # 实测教训（本轮回归抓到的真实 bug）：初版把被取代的旧条目 append 回 items，
    # 想"保留历史"。结果 v005 里同时有新条目和旧条目 →
    # `changelog.diff(v004, v005)` 把旧条目看成 **unchanged** →
    # **漂移检测失效**（modified/reworded 全变 0）。而漂移检测是本实验的核心功能。
    #
    # 正确做法：历史**本来就保存在 v004 文件里**（版本快照永不覆盖、永不删）。
    # 不需要在新版本里复制一份。这样：
    #   · 历史与来源 → 由 v001..v00N 各版本文件完整保留 ✅
    #   · 漂移可见   → 旧 id 消失 + 新 id 出现 → diff 照常检出 ✅
    #   · 冲突可查   → superseded_by 记在旧条目上（当它仍在 items 里时）+
    #                   `deletes` 里带 reason
    superseded_note = []
    for old_id in sorted(replaced_ids):
        pit = prev_by_id.get(old_id)
        if pit is None:
            continue
        # 只有当该旧条目**仍在**本次 items 里时才就地标记；
        # 否则它已被新条目取代（历史留在 prev 版本文件里）。
        for it in items:
            if it.id == old_id:
                it.superseded_by = it.superseded_by or f"由 {version} 的新记忆取代"
                it.archived_reason = "已被新记忆取代（历史见上一版）"
                it.tier = memory_mod.TIER_ARCHIVE
                break
        superseded_note.append(old_id)

    if superseded_note:
        warnings.append(
            f"{len(superseded_note)} 条旧记忆被取代（历史与来源保留在上一版本文件中）"
        )

    # ② 分层：core / experience / archive（就地修改，不新建存储）
    memory_mod.promote_tiers(items)
    n_core = sum(1 for i in items if i.tier == memory_mod.TIER_CORE)
    n_arch = sum(1 for i in items if i.tier == memory_mod.TIER_ARCHIVE)
    warnings.append(
        f"分层：核心 {n_core} 条 · 经历 {len(items)-n_core-n_arch} 条 · 归档 {n_arch} 条"
    )

    # B16：强制执行「取代必须留痕」。
    #
    # 放在这里是因为**只有这里**同时握着三样东西：
    #   ① prev_by_id（上一版有哪些条目）
    #   ② items（新版最终留下哪些）
    #   ③ replaced_ids ∪ confirmed_deletes（模型显式声明了哪些被取代/删除）
    #
    # 三样齐了才能判断「消失是不是有据可查」。
    # 注意：**不禁止 id 消失** —— 那是 diff 检出漂移所依赖的信号；
    # 只禁止「既没保留、也没声明」的静默丢失。
    memory_mod.enforce_traceable_removal(
        list(prev_by_id.keys()),
        [it.id for it in items],
        accounted=replaced_ids | confirmed_deletes,
        version=version,
    )

    return items, warnings



def _merge_segment_payloads(payloads: list[dict]) -> dict:
    """M-6 v2（按条蒸馏）：把各段蒸馏的 payload 合并成一个。

    items / deletes 拼接；emotion_revision / developing_revision 取**第一条**
    非空提案（提示词规定每段最多一条，整轮也只消费一条）。
    """
    combined: dict = {"items": []}
    deletes: list = []
    for p in payloads:
        if not isinstance(p, dict):
            continue
        items = p.get("items")
        if isinstance(items, list):
            combined["items"].extend(items)
        dl = p.get("deletes")
        if isinstance(dl, list):
            deletes.extend(dl)
    if deletes:
        combined["deletes"] = deletes
    for key in ("emotion_revision", "developing_revision"):
        for p in payloads:
            if isinstance(p, dict) and p.get(key):
                combined[key] = p[key]
                break
    return combined


# 跨段近重复折叠阈值（2026-11-21）。取值依据：对 v045（1003 条）实测
# 文本归一化后的 difflib 相似度分布 —— 0.95 起仍能折叠 94 对，0.90 折叠 140 对；
# 人工抽样 0.90 档全部是「同一事实换个说法」，不是不同事实。所以取 0.90。
DEDUPE_SIMILARITY = 0.90


def _dedupe_norm(text: str) -> str:
    """折叠用的文本归一化：去空白/标点、统一小写。"""
    import re
    return re.sub(r"[\s，。；：、！？,.;:!?“”\"'（）()\[\]【】…—－-]", "",
                  str(text or "").strip().lower())


def collapse_near_duplicates(items: list[dict],
                             threshold: float = DEDUPE_SIMILARITY) -> tuple[list[dict], int]:
    """把**同类型**且文本相似度 ≥ 阈值的条目折叠成一条（M-6 v2 的放大器修复）。

    ## 为什么需要（实测）

    按条蒸馏每段都要求「保留：原文照抄进 items」。模型每段都会轻微改写，
    而条目 id 是 `stable_item_id(type, text, src)` **内容派生**的 —— 改一个字就是
    新 id，`merge_items` 又刻意「没声明 replaces 就原样保留」。
    于是同一事实被 11 段各写一遍、全部留下：v045 里「用户提到 DeepSeek Harness」
    ×17、「晚上工作过一年多」×13，近重复 171/1003（17%）。

    后果不只是条目膨胀：整理提示词里旧记忆只吃 12000 字符（约 149 条），
    重复条目把**真正不同的旧记忆挤出窗口** → 看得见的历史越来越薄 → 更容易再重复。

    ## 折叠规则（保守优先，宁可少折不可错折）

      1. 只折**同 type**（FACT 不会吃掉 EPISODE）；
      2. 带 `replaces` 的条目**不参与**折叠 —— 它表达的是显式改写关系，不是复述；
      3. 保留**文本更长**的那条（信息量更大），来源 `source_event_ids` **取并集**
         （证据只增不减 —— 情绪提案要拿事件 ID，丢来源等于断链）；
      4. 阈值默认 0.90，实测该档只命中同一事实的改写。

    返回 (折叠后的 items, 折叠掉几条)。
    """
    import difflib

    kept: list[dict] = []
    kept_norm: list[str] = []
    folded = 0

    # 候选索引：(type, 归一化长度) → [kept 下标]。用于跳过长度差本身就不可能达标的对。
    # 依据：difflib 的 ratio = 2M/(len1+len2)，而 M ≤ min，故
    #   ratio ≤ 2·min/(min+max) ≥ 阈值  ⟺  min ≥ 阈值·max/(2-阈值)
    # t=0.90 时下界是 0.818（**不是 0.90**，写 0.90 会漏掉 10 对）。
    # 这是剪枝不是近似：被跳过的对原本也一定不达标，结果与全量两两比对逐条一致。
    _len_factor = threshold / (2.0 - threshold)
    buckets: dict[tuple[str, int], list[int]] = {}

    def _bucket_add(idx: int) -> None:
        key = (kept[idx].get("type") or "", len(kept_norm[idx]))
        buckets.setdefault(key, []).append(idx)

    def _bucket_drop(idx: int, old_len: int) -> None:
        key = (kept[idx].get("type") or "", old_len)
        lst = buckets.get(key)
        if not lst:
            return
        try:
            lst.remove(idx)
        except ValueError:
            pass
        if not lst:
            buckets.pop(key, None)

    for it in items:
        if not isinstance(it, dict):
            continue
        if it.get("replaces"):
            kept.append(it)
            kept_norm.append(_dedupe_norm(it.get("text")))
            _bucket_add(len(kept) - 1)
            continue
        norm = _dedupe_norm(it.get("text"))
        if not norm:
            kept.append(it)
            kept_norm.append(norm)
            _bucket_add(len(kept) - 1)
            continue
        n = len(norm)
        # 边界都向下/向上各放宽 1，只放宽不收紧 —— 宁可多算一对，绝不漏掉达标对
        lo = max(1, int(_len_factor * n))
        hi = int(n / _len_factor) + 1
        cand: list[int] = []
        for key, idxs in buckets.items():
            if key[0] != (it.get("type") or ""):
                continue
            if lo <= key[1] <= hi:
                cand.extend(idxs)
        # 升序 = 与「逐条顺序扫描、命中即停」完全同序，保证折叠结果可复现
        cand.sort()
        hit = None
        for idx in cand:
            if isinstance(kept[idx], dict) and kept[idx].get("replaces"):
                continue
            if difflib.SequenceMatcher(None, norm, kept_norm[idx]).ratio() >= threshold:
                hit = idx
                break
        if hit is None:
            kept.append(it)
            kept_norm.append(norm)
            _bucket_add(len(kept) - 1)
            continue
        target = kept[hit]
        sources = list(dict.fromkeys(
            [str(x) for x in (target.get("source_event_ids") or [])]
            + [str(x) for x in (it.get("source_event_ids") or [])]))
        target["source_event_ids"] = sources
        if len(str(it.get("text") or "")) > len(str(target.get("text") or "")):
            _old_len = len(kept_norm[hit])
            target["text"] = it["text"]
            kept_norm[hit] = norm
            _bucket_drop(hit, _old_len)
            _bucket_add(hit)
        folded += 1
    return kept, folded


def _merge_segment_meta(seg_meta: list[dict]) -> dict:
    """把各段的截断审计合并成「单次调用」的形状 —— source_range /
    resolve_cursor / input_truncation 的消费方完全不用改。

    游标语义：任何一段发生了对话截断，游标就回退到**最早**被截段的安全水位
    （宁重勿丢；重喂的部分靠「现有记忆」段去重）。全部段都完整进 prompt 时
    游标照常推进到最后一条。
    """
    rolled = [m.get("turns_kept_from_seq") for m in seg_meta
              if m.get("turns_kept_from_seq") is not None]
    return {
        "truncated": any(m.get("truncated") for m in seg_meta),
        # 口径修正（2026-11-21）：events_kept 与 events_total 必须同口径取 max，
        # 否则日志会打出「events 132/27」这种保留数大于总数的读数（12 条 × 11 段 = 132）。
        # 每段各自带的是同一批全量事件，逐段求和在这里没有语义；跨段总投喂量单独记
        # 在 events_sent_total 里，需要看「一共喂了多少次」时用它。
        "events_kept": max((m.get("events_kept", 0) for m in seg_meta), default=0),
        "events_total": max((m.get("events_total", 0) for m in seg_meta), default=0),
        "events_sent_total": sum(m.get("events_kept", 0) for m in seg_meta),
        "memory_kept": max((m.get("memory_kept", 0) for m in seg_meta), default=0),
        "memory_total": max((m.get("memory_total", 0) for m in seg_meta), default=0),
        "turns_total": sum(m.get("turns_total", 0) for m in seg_meta),
        "turns_in_prompt": sum(m.get("turns_in_prompt", 0) for m in seg_meta),
        "turns_kept_from_seq": (min(rolled) if rolled else None),
        "oversize_allowed": any(m.get("oversize_allowed") for m in seg_meta),
    }


def consolidate(session, *, note: str = "") -> dict:
    """执行一次记忆整理，产出新的记忆版本 + 与上一版的差异记录。

    `session` 是一个 chat.Session（复用它的 client / 记账 / 成本口径）。
    """
    prompt_body, prompt_sha = load_prompt()

    previous = memory_mod.load_latest()
    version = memory_mod.next_version_name()

    events = collect_events(session.conn)
    all_turns = collect_conversation(session.conn)
    if not all_turns and not events:
        raise ConsolidateError(
            "既没有对话记录也没有原始事件，无法整理记忆。先聊几句再整理。"
        )

    # 只整理上一次整理之后的新对话；原始事件则每次全量带上 ——
    # 因为「原始事实」是基准，不该随整理次数被逐渐丢掉。
    since_seq = 0
    if previous is not None and previous.source_range.get("conversation_to_seq"):
        since_seq = int(previous.source_range["conversation_to_seq"])
    new_turns = [t for t in all_turns if t["seq"] > since_seq]

    # ③ 发展闭环：把她现有的自我认识作为输入的一部分（让"挑战已有认识"成为可能）
    # 纯读取；拿不到就当没有（不影响记忆整理）
    _dev_items: list[tuple[str, str]] = []
    _dev_profile: dict | None = None
    try:
        import persona as _persona
        _dev_profile = _persona.load_profile()
        if _dev_profile:
            _dev_items = _persona.developing_items(_dev_profile)
    except Exception:  # noqa: BLE001
        _dev_items = []

    # 雷 1：必须用 _ex 拿截断审计 —— 游标只能推进到「真正进过 prompt」的安全水位，
    # 否则被截断的对话会被谎报为已整理，静默永久丢失。

    # M-6 v2（2026-11-21）：按条蒸馏。settings.consolidate.segment_turns > 0 且
    # 积压轮次超过段长时，把新对话**拆段、逐段聚焦蒸馏**，再合并进同一版本。
    # 每段都是完整管线（原始事件 + 记忆摘要 + 本段对话）—— 合并走既有 merge_items，
    # 版本/changelog/游标语义全部不变。积压 ≤段长时行为与旧版完全一致。
    seg_size = 0
    try:
        _cs = getattr(session.settings, "consolidate", None) or {}
        seg_size = int(_cs.get("segment_turns") or 0)
    except Exception:  # noqa: BLE001 — 配置坏了就退回单次调用
        seg_size = 0

    payloads: list[dict] = []
    seg_meta: list[dict] = []
    seg_cost: list[int] = []
    reply_model = ""
    build_meta: dict = {}

    import chat as chat_mod

    if seg_size > 0 and len(new_turns) > seg_size:
        segments = [new_turns[i:i + seg_size]
                    for i in range(0, len(new_turns), seg_size)]
        storage.log_line(
            f"consolidate 按条蒸馏 v2：{len(new_turns)} 轮拆 {len(segments)} 段"
            f"（每段 ≤{seg_size} 轮）")
        for si, seg in enumerate(segments):
            user_message_i, meta_i = build_user_message_ex(
                events, seg,
                previous_items=(previous.items if previous is not None else None),
                developing_items=_dev_items,
            )
            seg_meta.append(meta_i)
            if meta_i.get("truncated"):
                storage.log_line(
                    f"  段{si + 1} 输入超限：turns {meta_i['turns_in_prompt']}/"
                    f"{meta_i['turns_total']}（本段被弃轮次下轮重喂）")
            messages_i = [
                {"role": "system", "content": prompt_body},
                {"role": "user", "content": user_message_i},
            ]
            with _consolidate_budget(session):
                called_i = chat_mod.call_model(session, messages_i,
                                               purpose="consolidate")
            reply_model = called_i["reply"].model or reply_model
            seg_cost.append(int(called_i.get("cost_micro_yuan") or 0))
            payloads.append(extract_json(called_i["reply"].text))
        payload = _merge_segment_payloads(payloads)
        # 跨段近重复折叠（2026-11-21）：11 段各自改写同一事实 → 同一个故事 17 条。
        # 折在 merge 之后、进 merge_items 之前：此时才有「全量候选」可比较。
        _items_before = len(payload.get("items") or [])
        payload["items"], _folded = collapse_near_duplicates(payload.get("items") or [])
        if _folded:
            storage.log_line(
                f"  近重复折叠：{_items_before} → {len(payload['items'])} 条"
                f"（折叠 {_folded}，同类型 + 相似度 ≥{DEDUPE_SIMILARITY}，来源取并集）")
        build_meta = _merge_segment_meta(seg_meta)
        # 合成等价的 reply / cost：返回字典与下游消费方形状不变
        from types import SimpleNamespace as _NS
        reply = _NS(text=json.dumps(payload, ensure_ascii=False),
                    model=reply_model,
                    usage=_NS(prompt_tokens=0, completion_tokens=0))
        cost_micro_yuan = sum(seg_cost)
        if build_meta["truncated"]:
            storage.log_line(
                f"consolidate 按条蒸馏合并审计：events {build_meta['events_kept']}/"
                f"{build_meta['events_total']}，memory {build_meta['memory_kept']}/"
                f"{build_meta['memory_total']}，turns {build_meta['turns_in_prompt']}/"
                f"{build_meta['turns_total']}")
    else:
        # 旧路径：单次全量调用（积压 ≤段长 或 segment_turns=0）
        user_message, build_meta = build_user_message_ex(
            events, new_turns,
            previous_items=(previous.items if previous is not None else None),
            developing_items=_dev_items,
        )
        if build_meta["truncated"]:
            storage.log_line(
                f"consolidate 输入截断：events {build_meta['events_kept']}/"
                f"{build_meta['events_total']}，memory {build_meta['memory_kept']}/"
                f"{build_meta['memory_total']}，turns {build_meta['turns_in_prompt']}/"
                f"{build_meta['turns_total']}（游标见 source_range，被弃轮次下轮重喂）"
            )
        messages = [
            {"role": "system", "content": prompt_body},
            {"role": "user", "content": user_message},
        ]
        with _consolidate_budget(session):
            called = chat_mod.call_model(session, messages, purpose="consolidate")
        reply = called["reply"]
        reply_model = reply.model
        payload = extract_json(reply.text)
        cost_micro_yuan = int(called.get("cost_micro_yuan") or 0)

    # 整理任务需要比对话大得多的输出预算（进段前放大、离开还原 —— 见
    # _consolidate_budget 与上方的实测事故注释；分段模式每段各自放大还原）。
    known = {e["event_id"] for e in events}
    # V1.1：本次整理的**统一时间戳**。同一次整理里所有新条目共用它，
    # 保证「同一批记忆的时间一致」，便于事后按批次追溯。
    now_iso = storage.now_local()
    # Phase 12 P1：算出「文本在 V1.1 之前就已存在」的集合 —— 那些记忆的真实时间
    # **本来就未知**（v001-v004 时代根本不记时间戳）。用于回溯纠正。
    legacy_texts: set[str] = set()
    try:
        import memory as _mem
        for _v in ("v001", "v002", "v003", "v004"):
            try:
                _mv = _mem.load_version(_v)
            except Exception:  # noqa: BLE001 — 缺某版不影响
                continue
            for _it in (_mv.items or []):
                _t = (_it.text or "").strip()
                # 只看「当时确实没有时间戳」的条目
                if _t and getattr(_it, "created_at", None) is None:
                    legacy_texts.add(_t)
    except Exception:  # noqa: BLE001 — 回溯失败就不纠正（不影响本次整理）
        legacy_texts = set()

    items, warnings = merge_items(
        payload, known, version,
        now_iso=now_iso,
        rel_rules=(getattr(session.settings, "relationship", None) or None),
        previous_items=(previous.items if previous is not None else None),
        legacy_texts=legacy_texts,
    )
    # B16 的强制执行点在 merge_items 内部（那里才有 replaces / deletes 的声明），
    # 见 memory.enforce_traceable_removal。

    # 雷 1：source_range 现在如实记录 ——
    #   conversation_from_seq / turns_used = 实际进 prompt 的范围（from 可能大于
    #     窗口首条：头被截过）；
    #   conversation_to_seq = 连续安全水位（resolve_cursor）：弃头时它回退到
    #     首条进 prompt 的 seq-1，下一轮从这里重喂，宁重勿丢；
    #   input_truncation = 截断审计原样留档，事后可审计"这一版到底看见了什么"。
    last_seq = (all_turns[-1]["seq"] if all_turns else None)
    _kept_from = build_meta.get("turns_kept_from_seq")
    source_range = {
        "conversation_from_seq": (_kept_from if _kept_from is not None
                                  else (new_turns[0]["seq"] if new_turns else None)),
        "conversation_to_seq": resolve_cursor(build_meta, last_seq),
        "conversation_turns_used": build_meta["turns_in_prompt"],
        "raw_events_used": build_meta["events_kept"],
        "input_truncation": {
            k: build_meta[k] for k in (
                "truncated", "events_kept", "events_total",
                "memory_kept", "memory_total",
                "turns_total", "turns_in_prompt",
                "turns_kept_from_seq", "oversize_allowed",
            )
        },
    }

    mv = memory_mod.MemoryVersion(
        version=version,
        created_at=storage.now_local(),
        model=reply_model,
        items=items,
        source_range=source_range,
        previous_version=(previous.version if previous else None),
        prompt_sha256=prompt_sha,
        note=note,
    )

    saved = memory_mod.save_version(mv)
    storage.record_memory_version(
        session.conn,
        version=version,
        model=reply_model,
        item_count=len(items),
        file=saved["file"],
        file_sha256=saved["sha256"],
        previous_version=(previous.version if previous else None),
        note=note,
    )

    diff_record = changelog_mod.diff(previous, mv)
    diff_saved = changelog_mod.save_diff(diff_record)

    storage.log_line(
        f"memory {version} created: {len(items)} items, "
        f"prompt_sha256={prompt_sha[:12]}, from={previous.version if previous else 'none'}"
    )

    # ③ 发展闭环：处理可选的 `developing_revision`
    #
    # 放在记忆版本**落盘之后** —— 记忆写失败就不该留下一条没有出处的发展提案。
    # 全程**不新增模型调用**：提案搭的就是上面这一次 consolidate 的输出。
    revision_result: dict = {"status": "none", "reason": "模型没有提出发展提案"}
    raw_rev = payload.get("developing_revision") if isinstance(payload, dict) else None
    if raw_rev:
        try:
            import persona as _persona
            import self_model as _sm

            prof = _dev_profile or _persona.load_profile()
            known_ev = {e["event_id"] for e in events}
            # 区分「用户反馈」与「独立经历」：复用 self_model 已有的反馈检测
            fb_rules = getattr(session.settings, "self_model", None) or {}
            fb_ids = {
                e["event_id"] for e in events
                if _sm.detect_feedback(str(e.get("text") or ""), fb_rules)
            }
            ok, why = _persona.gate_developing_revision(
                raw_rev, profile=prof,
                known_event_ids=known_ev, feedback_event_ids=fb_ids,
            )
            if not ok:
                revision_result = {"status": "rejected", "reason": why}
                warnings.append(f"发展提案被拒：{why}")
                storage.log_line(f"developing revision REJECTED: {why}")
            else:
                applied = _persona.revise_developing(
                    raw_rev, version=version, note=f"来自 {version} 的整理"
                )
                revision_result = {"status": "applied", **applied}
                storage.log_line(
                    f"developing revision applied: "
                    f"{applied['item']['id']} ← {applied['item']['challenged'][:30]}"
                )
        except Exception as exc:  # noqa: BLE001 — 发展失败不得影响记忆整理
            revision_result = {"status": "error", "reason": str(exc)}
            storage.log_line(f"developing revision ERROR: {exc}")

    # ④ 情绪修订：`consolidate` 是**唯一**允许改动情绪状态的入口。
    #
    # 缺省不产出（模型不写这个字段 → 情绪保持不变）。
    # 沿用**上面这一次** consolidate 调用，**零新增模型调用**。
    #
    # 提案只是"建议如何修订"，不是直接改值：它必须过 `emotion.update` 的
    # **既有一整套证据门槛**（来源合法性 / 词表 / 引用可核验 / 非纯反馈 / 幂等）。
    # 本函数**不放宽任何一条门槛**，也不新增触发源。
    emotion_result: dict = {"status": "none", "reason": "模型没有提出情绪修订提案"}
    raw_emo = payload.get("emotion_revision") if isinstance(payload, dict) else None
    if raw_emo:
        try:
            import emotion as _emotion

            state = _emotion.load_state()
            if state is None:
                # 尚无情绪状态文件 → 从空态起步（不是错误，是首次）
                state = _emotion.empty_state()
            res = _emotion.update(
                state,
                changes=(raw_emo.get("changes") or {}),
                # ★ 唯一允许的来源标签；heartbeat / 关系事件 / 用户单句都不走这里
                source=_emotion.SOURCE_CONSOLIDATE,
                event_refs=list(raw_emo.get("evidence_event_ids") or []),
                reason=str(raw_emo.get("reason") or ""),
                conn=session.conn,
            )
            if not res.get("ok"):
                emotion_result = {"status": "rejected", "gate": res.get("status"),
                                  "reason": res.get("error") or res.get("status")}
                storage.log_line(f"emotion revision REJECTED ({res.get('status')}): "
                                 f"{emotion_result['reason']}")
            else:
                # 通过门槛后**才**落盘。`update` 本身不持久化。
                saved_emo = _emotion.save_state(
                    res["state"], note=f"来自 {version} 的整理"
                )
                emotion_result = {"status": "applied", "gate": res.get("status"),
                                  "dominant": res.get("dominant"),
                                  "file": saved_emo.get("file"),
                                  "sha256": saved_emo.get("sha256")}
                storage.log_line(
                    f"emotion revision applied: {saved_emo.get('version')} "
                    f"dominant={res.get('dominant')}"
                )
        except Exception as exc:  # noqa: BLE001 — 情绪失败不得影响记忆整理
            emotion_result = {"status": "error", "reason": str(exc)}
            storage.log_line(f"emotion revision ERROR: {exc}")

    return {
        "version": version,
        "items": items,
        "warnings": warnings,
        "file": saved["file"],
        "sha256": saved["sha256"],
        "diff": diff_record,
        "diff_file": diff_saved["file"],
        "developing_revision": revision_result,
        "emotion_revision": emotion_result,
        "reply": reply,
        "cost_micro_yuan": cost_micro_yuan,
        "prompt_sha256": prompt_sha,
        "previous": previous.version if previous else None,
    }
