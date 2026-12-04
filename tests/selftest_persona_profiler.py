"""个人动态认知模型 V2.0 测评、交叉验证、模型卡反推与保留记忆替换自测（全隔离临时目录）。"""
from __future__ import annotations

import io
import json
import shutil
import sys
import tempfile
from pathlib import Path

if hasattr(sys.stdout, "buffer"):
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

PROJECT = Path(__file__).resolve().parents[1]
SRC = PROJECT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

TEMP_ROOT = Path(tempfile.mkdtemp(prefix="selftest_profiler_"))

import paths  # noqa: E402

paths.ROOT = TEMP_ROOT
paths.CONFIG_DIR = TEMP_ROOT / "config"
paths.PROMPTS_DIR = paths.CONFIG_DIR / "prompts"
paths.SETTINGS_FILE = paths.CONFIG_DIR / "settings.json"
paths.PERSONALITY_FILE = TEMP_ROOT / "personality" / "personality.json"
paths.PROFILE_FILE = TEMP_ROOT / "personality" / "profile.json"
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
paths.EXPERIMENTS_DIR = TEMP_ROOT / "experiments"
paths.LOGS_DIR = TEMP_ROOT / "logs"
paths.ensure_dirs()

# 拷贝配置模板与原始小满人格作为起点
for src_rel, dst_p in (
    ("config/settings.json", paths.SETTINGS_FILE),
    ("personality/personality.json", paths.PERSONALITY_FILE),
    ("personality/profile.json", paths.PROFILE_FILE),
):
    if (PROJECT / src_rel).is_file():
        shutil.copy2(PROJECT / src_rel, dst_p)

for _m in ("storage", "persona", "persona_profiler", "verify"):
    sys.modules.pop(_m, None)

import persona_profiler as pp  # noqa: E402
import storage  # noqa: E402
import verify  # noqa: E402

CHECKS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    CHECKS.append((name, bool(ok), detail))
    if not ok:
        print(f"  [FAIL] {name} :: {detail}")


def main() -> int:
    # 1. 在临时对话库种入一轮真实对话，测试替换后记忆保留与 verify 校验
    conn = storage.connect()
    storage.save_turn(conn, session_id="s1", seq=1, model="deepseek-flash",
                      persona_name="小满", persona_sha256="seedsha",
                      user_text="我养了一盆茉莉", assistant_text="好，我记着它怕冷。")
    conn.commit()
    conn.close()

    # 2. 启动标准档并测试随时暂停与断点续答
    s1 = pp.start_or_resume_session("standard", force_new=True)
    sid = s1["session_id"]
    check("启动标准档返回 20 题", s1["total_count"] == 20 and s1["status"] == "in_progress", str(s1["total_count"]))

    pp.submit_answer(sid, "p1_identity", "我在做一个关系型 AI 共生项目，常加班")
    pp.submit_answer(sid, "p1_focus", "think_partner")
    # 刻意制造交叉矛盾：情绪自评选 pure_logic（不需要安慰），情境选 sit_quietly（需要被安静托住）
    pp.submit_answer(sid, "d_emo_self", "pure_logic")
    pp.submit_answer(sid, "d_auto_self", "high")
    paused = pp.pause_session(sid)
    check("随时暂停保存状态且答满4题即有阶段画像",
          paused["status"] == "paused" and paused["answered_count"] == 4 and paused["dynamic_model"] is not None,
          paused["status"])

    resumed = pp.start_or_resume_session("standard", force_new=False)
    check("重新进入自动断点恢复同一会话", resumed["session_id"] == sid and resumed["answered_count"] == 4, "")

    pp.submit_answer(sid, "x_emo_dilemma", "sit_quietly")
    pp.submit_answer(sid, "x_auto_dilemma", "short_space")
    pp.submit_answer(sid, "e_risk_base", "pick_A")
    pp.submit_answer(sid, "e_risk_flipped", "flip_to_B")
    pp.submit_answer(sid, "open_dislike", "别每句反问，不要班主任说教")

    inferred = pp.infer_companion_cards(sid, use_llm=False)
    dyn = inferred["dynamic_model"]
    contras = dyn["contradictions"]
    check("交叉校验检出‘自评纯理智 vs 情境要托住’且保留矛盾不抹平",
          any("情绪承接需求" in c["surface"] for c in contras)
          and any("条件反转" in c["surface"] for c in contras),
          str(contras))
    check("未知数据库记录未测维度而不瞎编", len(dyn["unknowns"]) >= 1, str(dyn["unknowns"]))

    cards = inferred["cards"]
    check("反推生成两张非镜像模型卡且吸纳反感边界",
          len(cards) == 2 and "别每句反问" in cards[0]["personality"]["communication_style"],
          cards[0]["personality"]["name"])

    # 3. 沙盒试聊不写正式对话库
    sb = pp.sandbox_preview_reply(cards[0], "好烦啊今天事情又黄了", use_llm=False)
    conn = storage.connect()
    tcnt = conn.execute("SELECT COUNT(*) FROM conversations").fetchone()[0]
    conn.close()
    check("沙盒试聊有回应且不污染对话库", sb["ok"] is True and tcnt == 1, f"turns={tcnt}")

    # 4. 启用新卡（保留记忆模式）
    act = pp.activate_persona_card(cards[0], preserve_memory=True)
    new_per = json.loads(paths.PERSONALITY_FILE.read_text(encoding="utf-8"))
    conn = storage.connect()
    v_rep = verify.verify_all(conn)
    conn.close()
    check("保留记忆替换小满成功且历史哈希链 verify 全通过",
          act["ok"] is True and new_per["name"] == cards[0]["personality"]["name"]
          and v_rep["chain_ok"] is True and v_rep["turns_checked"] == 1,
          str(v_rep))

    # 5. 一键回滚恢复小满
    rb = pp.rollback_persona_archive(act["archive_id"])
    restored = json.loads(paths.PERSONALITY_FILE.read_text(encoding="utf-8"))
    check("一键回滚无损恢复小满", rb["ok"] is True and restored["name"] == "小满", str(restored.get("name")))

    shutil.rmtree(TEMP_ROOT, ignore_errors=True)
    failed = [n for n, ok, _ in CHECKS if not ok]
    for n, ok, _ in CHECKS:
        print(f"  [{'PASS' if ok else 'FAIL'}] {n}")
    print(f"总计：{len(CHECKS) - len(failed)}/{len(CHECKS)} 通过")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
