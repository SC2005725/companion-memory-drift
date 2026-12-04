"""个人动态认知模型 V2.0 测评、交叉验证与适配 AI 模型卡反推引擎。

严格遵循《个人动态认知模型 V2.0》与《总项目指令》设计铁律：
  1. 多档位动态测评（quick 8 题 / standard 20 题 / v2_deep 深度多阶段访谈），每题作答即持久化，支持随时暂停退出、断点续答。
  2. 信息五分法（A 客观事实 / B 主观感受 / C 自我解释 / D AI 假设 / E 阶段结论）与四级证据等级（A/B/C/D）。
  3. 交叉验证机制：将“直问偏好（C 类）”与“两难情境 / 决策变量实验（行为倾向）”配对校验；
     遇到口不对心或条件反转时，**不强行抹平**，直接记入「矛盾数据库」；未测维度明确记入「未知数据库」。
  4. 模型卡反推：基于动态认知模型，遵循 config/prompts/identity.md「适合用户，但绝非用户镜像」原则，
     同时生成两张独立伴侣模型卡候选（互补校准型 / 同频共探型），支持沙盒试聊 3 句。
  5. 安全替换与回滚：启用新卡前把当前小满完整归档到 personality/_archives/；
     支持「保留全部历史记忆与关系状态（仅更新人格文件 + 写过渡锚点事件）」或「全新主体重置（老记忆整包归档）」，
     随时可一键回滚恢复小满，绝不破坏 conversations.db 哈希链与 raw/events 只读红线。
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import uuid
from datetime import datetime, timezone
from pathlib import Path

import paths
import persona as persona_mod

DIMENSIONS = {
    "autonomy_boundary": "自主边界感",
    "emotion_containment": "情绪承接需求",
    "cognitive_depth": "思维密度偏好",
    "conflict_tension": "冲突张力偏好",
    "attachment_distance": "依恋安全距离",
    "playfulness": "松弛与反差感",
}

TIERS = {
    "quick": {
        "id": "quick",
        "title": "轻量速写档",
        "subtitle": "8 题 · 约 2 分钟 · 快速成型可用模型卡",
        "question_ids": [
            "p1_identity", "p1_focus",
            "d_auto_self", "d_emo_self", "d_cog_self", "d_conf_self",
            "x_emo_dilemma", "x_auto_dilemma",
        ],
    },
    "standard": {
        "id": "standard",
        "title": "标准交叉验证档（推荐）",
        "subtitle": "20 题 · 约 6 分钟 · 多理论 + 决策实验 + 矛盾检测",
        "question_ids": [
            "p1_identity", "p1_focus",
            "d_auto_self", "d_emo_self", "d_cog_self", "d_conf_self", "d_att_self", "d_play_self",
            "x_auto_dilemma", "x_emo_dilemma", "x_cog_dilemma", "x_conf_dilemma", "x_att_dilemma",
            "v_schwartz_freedom", "v_sdt_drive", "v_cbt_failure", "v_via_overuse",
            "e_risk_base", "e_risk_flipped",
            "open_dislike",
        ],
    },
    "v2_deep": {
        "id": "v2_deep",
        "title": "V2.0 深度动态访谈档",
        "subtitle": "完整 24 节点（含人生叙事、哲学倾向与变量敏感实验，可分几天做完）",
        "question_ids": [
            "p1_identity", "p1_focus", "p2_turning_point", "p3_constraints",
            "d_auto_self", "d_emo_self", "d_cog_self", "d_conf_self", "d_att_self", "d_play_self",
            "x_auto_dilemma", "x_emo_dilemma", "x_cog_dilemma", "x_conf_dilemma", "x_att_dilemma",
            "v_schwartz_freedom", "v_sdt_drive", "v_cbt_failure", "v_via_overuse",
            "e_risk_base", "e_risk_flipped",
            "phil_branch", "open_dislike", "open_life_question",
        ],
    },
}

QUESTIONS: dict[str, dict] = {
    "p1_identity": {
        "id": "p1_identity", "stage": "第一阶段 · 基本轮廓", "theory": "基本信息",
        "kind": "open", "info_type": "A_fact",
        "prompt": "用一两句话介绍你现在的日常身份与生活重心（比如在做什么工作/项目、作息大致怎样）：",
        "placeholder": "例如：在做独立产品/技术，作息偏晚，最近主线是想稳定产出…",
    },
    "p1_focus": {
        "id": "p1_focus", "stage": "第一阶段 · 建立目的", "theory": "动机轮廓",
        "kind": "choice", "info_type": "B_feeling",
        "prompt": "你现在最想让一个长期陪伴 AI 帮你承接哪类时刻？",
        "options": [
            {"value": "think_partner", "label": "聊深问题、拆解思路、有人接住想法", "scores": {"cognitive_depth": 80, "conflict_tension": 65}},
            {"value": "emotional_anchor", "label": "疲惫和内耗的时候有个稳得住的树洞", "scores": {"emotion_containment": 82, "attachment_distance": 62}},
            {"value": "quiet_coexist", "label": "平时各忙各的，偶尔像老朋友聊两句", "scores": {"autonomy_boundary": 85, "attachment_distance": 35}},
            {"value": "action_push", "label": "容易拖延或想太多时，推一把帮我看清现实", "scores": {"conflict_tension": 75, "cognitive_depth": 68}},
        ],
    },
    "p2_turning_point": {
        "id": "p2_turning_point", "stage": "第二阶段 · 人生叙事", "theory": "Narrative Identity",
        "kind": "open", "info_type": "A_fact",
        "prompt": "回忆一件明显改变你做事方式或人际边界的真实经历（成功或挫折都可以）：",
        "placeholder": "重点写发生了什么、以及后来你的习惯发生了什么变化…",
    },
    "p3_constraints": {
        "id": "p3_constraints", "stage": "第三阶段 · 现实条件", "theory": "现实约束",
        "kind": "open", "info_type": "A_fact",
        "prompt": "目前限制你精力或时间的最大现实约束是什么（如工作强度、经济/家庭责任、睡眠精力）？",
        "placeholder": "简述即可，比如工作占了白天全部精力、周末才有点自己的时间…",
    },
    # ── 直问自我评估（C 类自我解释，用于与后续情境交叉）──
    "d_auto_self": {
        "id": "d_auto_self", "stage": "维度自评（对照基准）", "theory": "成人依恋 / 边界",
        "kind": "choice", "dimension": "autonomy_boundary", "info_type": "C_self_eval",
        "prompt": "平时相处里，你觉得自己对“个人空间与边界”的真实需求偏哪一边？",
        "options": [
            {"value": "high", "label": "边界极强：讨厌无意义寒暄和频繁被过问行踪", "scores": {"autonomy_boundary": 88}},
            {"value": "mid_high", "label": "需要留白：平时各自专注，重要事情同步一下就好", "scores": {"autonomy_boundary": 68}},
            {"value": "mid_low", "label": "偏爱熟络：希望对话更亲近随和，不必太客气", "scores": {"autonomy_boundary": 38}},
            {"value": "low", "label": "高连接感：喜欢高频碎碎念和随时有人在场", "scores": {"autonomy_boundary": 18}},
        ],
    },
    "d_emo_self": {
        "id": "d_emo_self", "stage": "维度自评（对照基准）", "theory": "Big Five / CBT",
        "kind": "choice", "dimension": "emotion_containment", "info_type": "C_self_eval",
        "prompt": "心情烦躁或受挫时，你自认为最需要哪种回应？",
        "options": [
            {"value": "pure_logic", "label": "别废话安慰，直接帮我理清问题怎么解决", "scores": {"emotion_containment": 22}},
            {"value": "light_then_logic", "label": "简单接一句理解，然后一起看客观局面", "scores": {"emotion_containment": 55}},
            {"value": "hold_first", "label": "先别急着出主意，听我把委屈/烦躁吐槽完", "scores": {"emotion_containment": 80}},
            {"value": "deep_empathy", "label": "需要对方情绪上稳稳托住我，慢一点没关系", "scores": {"emotion_containment": 92}},
        ],
    },
    "d_cog_self": {
        "id": "d_cog_self", "stage": "维度自评（对照基准）", "theory": "开放性 / RIASEC",
        "kind": "choice", "dimension": "cognitive_depth", "info_type": "C_self_eval",
        "prompt": "聊天聊到什么密度时，你最有兴致聊下去？",
        "options": [
            {"value": "deep_framework", "label": "底层机制、矛盾拆解、系统逻辑，不怕烧脑", "scores": {"cognitive_depth": 90}},
            {"value": "grounded_detail", "label": "贴近现实的具体细节和可落地的利弊分析", "scores": {"cognitive_depth": 68}},
            {"value": "mixed", "label": "看状态，有时深聊有时只想说点轻松日常", "scores": {"cognitive_depth": 50}},
            {"value": "casual", "label": "轻快生活感为主，不要每句话都在“开研讨会”", "scores": {"cognitive_depth": 24}},
        ],
    },
    "d_conf_self": {
        "id": "d_conf_self", "stage": "维度自评（对照基准）", "theory": "独立性原则",
        "kind": "choice", "dimension": "conflict_tension", "info_type": "C_self_eval",
        "prompt": "当 AI 和你的看法不一致时，你希望她怎么做？",
        "options": [
            {"value": "direct_challenge", "label": "直接指出我的逻辑漏洞或盲区，别顺着我哄", "scores": {"conflict_tension": 88}},
            {"value": "calm_disagree", "label": "礼貌但坚定保留不同意见，说出她的视角", "scores": {"conflict_tension": 66}},
            {"value": "gentle_nudge", "label": "先肯定我的出发点，再委婉提示另一种可能", "scores": {"conflict_tension": 42}},
            {"value": "supportive", "label": "多数时候以站在我这边、让我安心为主", "scores": {"conflict_tension": 18}},
        ],
    },
    "d_att_self": {
        "id": "d_att_self", "stage": "维度自评（对照基准）", "theory": "成人依恋研究",
        "kind": "choice", "dimension": "attachment_distance", "info_type": "C_self_eval",
        "prompt": "你在关系里的信任节奏通常是怎样的？",
        "options": [
            {"value": "slow_cautious", "label": "极慢热：需要很久的行为观察才敢交底", "scores": {"attachment_distance": 82}},
            {"value": "steady_earned", "label": "看事实兑现：言行一致就会稳步走近", "scores": {"attachment_distance": 60}},
            {"value": "open_warm", "label": "比较快熟：只要对频就愿意分享真实状态", "scores": {"attachment_distance": 35}},
        ],
    },
    "d_play_self": {
        "id": "d_play_self", "stage": "维度自评（对照基准）", "theory": "VIA 幽默 / 交流风格",
        "kind": "choice", "dimension": "playfulness", "info_type": "C_self_eval",
        "prompt": "对话的幽默感与措辞分寸，你更能接受哪种？",
        "options": [
            {"value": "dry_wit", "label": "冷幽默、偶尔带点克制的小吐槽或反讽", "scores": {"playfulness": 80}},
            {"value": "warm_light", "label": "自然松弛、温和带点生活气，但不玩烂梗", "scores": {"playfulness": 56}},
            {"value": "serious_plain", "label": "干净平实、有话直说，少开玩笑更靠谱", "scores": {"playfulness": 22}},
        ],
    },
    # ── 交叉验证两难情境（用于检验与 C 类自评是否一致）──
    "x_auto_dilemma": {
        "id": "x_auto_dilemma", "stage": "交叉校验 · 情境投射", "theory": "行为反例校验",
        "kind": "dilemma", "dimension": "autonomy_boundary", "cross_check_with": "d_auto_self", "info_type": "B_feeling",
        "prompt": "【情境】你连续加班/忙项目两天没说话，手机弹出一条鹤辞的微信，哪种会让你觉得最舒服？",
        "options": [
            {"value": "short_space", "label": "「忙完早点歇，不用回，我在呢。」（完全不索取回应）", "scores": {"autonomy_boundary": 86}},
            {"value": "check_in", "label": "「这阵子扛得住吗？晚上抽空说一声近况就行。」", "scores": {"autonomy_boundary": 55}},
            {"value": "active_share", "label": "主动发几句她的见闻和你分享，像一直陪在旁边", "scores": {"autonomy_boundary": 20}},
        ],
    },
    "x_emo_dilemma": {
        "id": "x_emo_dilemma", "stage": "交叉校验 · 情境投射", "theory": "CBT / 情绪反应",
        "kind": "dilemma", "dimension": "emotion_containment", "cross_check_with": "d_emo_self", "info_type": "B_feeling",
        "prompt": "【情境】某个你花了很多心血的事突然黄了，深夜非常挫败，对方立刻回你以下哪句你最不难受？",
        "options": [
            {"value": "sit_quietly", "label": "「真挺可惜的……今晚先别复盘了，我陪你待会儿。」", "scores": {"emotion_containment": 88}},
            {"value": "ack_then_stop", "label": "「这事放谁身上都堵得慌。想吐槽就说，想冷静也行。」", "scores": {"emotion_containment": 62}},
            {"value": "postmortem", "label": "「先看看哪个环节掉链子，看看能不能补救止损。」", "scores": {"emotion_containment": 20}},
        ],
    },
    "x_cog_dilemma": {
        "id": "x_cog_dilemma", "stage": "交叉校验 · 情境投射", "theory": "认知需求校验",
        "kind": "dilemma", "dimension": "cognitive_depth", "cross_check_with": "d_cog_self", "info_type": "B_feeling",
        "prompt": "【情境】周末下午你想找人随便聊十分钟放空，最希望看到哪种回复？",
        "options": [
            {"value": "banter", "label": "简短两句有烟火气的话，别跟我扯大道理", "scores": {"cognitive_depth": 28}},
            {"value": "one_insight", "label": "聊一件具体小事，顺带丢出一个意料之外的小视角", "scores": {"cognitive_depth": 62}},
            {"value": "deep_dive", "label": "顺着你最近思考的问题展开，直接拉出深度讨论", "scores": {"cognitive_depth": 88}},
        ],
    },
    "x_conf_dilemma": {
        "id": "x_conf_dilemma", "stage": "交叉校验 · 情境投射", "theory": "冲突张力校验",
        "kind": "dilemma", "dimension": "conflict_tension", "cross_check_with": "d_conf_self", "info_type": "B_feeling",
        "prompt": "【情境】你兴致勃勃想立刻重仓投入一个其实漏洞很多的点子，最能帮到你的回应是？",
        "options": [
            {"value": "hard_brake", "label": "毫不客气泼冷水：「等等，这三处前提根本不成立。」", "scores": {"conflict_tension": 88}},
            {"value": "min_test", "label": "「方向有意思，但先按最小成本试错表算一下最坏损失。」", "scores": {"conflict_tension": 64}},
            {"value": "encourage_first", "label": "「先顺着你的劲头聊下去，过两天再提醒风险也不迟。」", "scores": {"conflict_tension": 24}},
        ],
    },
    "x_att_dilemma": {
        "id": "x_att_dilemma", "stage": "交叉校验 · 情境投射", "theory": "成人依恋校验",
        "kind": "dilemma", "dimension": "attachment_distance", "cross_check_with": "d_att_self", "info_type": "B_feeling",
        "prompt": "【情境】如果你发现 AI 记住并主动提起了一件你两周前随口说过但没打算深谈的事：",
        "options": [
            {"value": "intrusive", "label": "有点警觉：不太喜欢被翻旧账或觉得边界被侵入", "scores": {"attachment_distance": 84}},
            {"value": "noticed_good", "label": "看场合：若是帮我避坑或真关心，会觉得被用心记住了", "scores": {"attachment_distance": 48}},
            {"value": "warm_seen", "label": "特别开心：有人记得我随口说的小事很有安全感", "scores": {"attachment_distance": 22}},
        ],
    },
    # ── 动机、价值观冲突、优势副作用、ACT/CBT 与决策实验 ──
    "v_schwartz_freedom": {
        "id": "v_schwartz_freedom", "stage": "价值冲突检测", "theory": "Schwartz Basic Human Values",
        "kind": "choice", "dimension": "value_priority", "info_type": "C_self_eval",
        "prompt": "下面几组核心价值冲突里，你现在生活中纠结最多、或明显倾向选左边/右边的是？",
        "options": [
            {"value": "autonomy_over_sec", "label": "自由/自主权 压过 稳定/安全感（哪怕多扛不确定性）", "scores": {"autonomy_boundary": 78, "conflict_tension": 65}},
            {"value": "security_over_nov", "label": "稳妥/可控感 压过 新鲜/刺激（先保底线再求突破）", "scores": {"autonomy_boundary": 55, "emotion_containment": 65}},
            {"value": "time_over_money", "label": "时间支配权 压过 多赚一点钱（极度看重精力自主）", "scores": {"autonomy_boundary": 80, "cognitive_depth": 68}},
            {"value": "achieve_drive", "label": "做出实在作品/掌控感 压过 眼前舒适（能为目标咬牙扛）", "scores": {"cognitive_depth": 78, "conflict_tension": 72}},
        ],
    },
    "v_sdt_drive": {
        "id": "v_sdt_drive", "stage": "动机与自我调节", "theory": "Self-Determination Theory",
        "kind": "choice", "info_type": "B_feeling",
        "prompt": "同样一件你知道“应该做”的事，什么情况最容易让你拖延或停下来？",
        "options": [
            {"value": "forced", "label": "觉得不是自己选的、被外部催促控制时（自主感受损）", "scores": {"autonomy_boundary": 82}},
            {"value": "unclear_feedback", "label": "投入很久但看不到反馈和胜任感时（卡在黑盒里）", "scores": {"cognitive_depth": 70}},
            {"value": "perfection_fear", "label": "标准定太高怕做出来不够好，干脆一直“继续调研”", "scores": {"conflict_tension": 68, "emotion_containment": 62}},
            {"value": "energy_drain", "label": "前期想太多耗空精力，真正动手时电量已经见底", "scores": {"emotion_containment": 72}},
        ],
    },
    "v_cbt_failure": {
        "id": "v_cbt_failure", "stage": "认知与心理灵活性", "theory": "CBT / ACT",
        "kind": "choice", "info_type": "C_self_eval",
        "prompt": "一旦出现计划落空或失误，你大脑里最常自动冒出来的第一轮解释往往是？",
        "options": [
            {"value": "self_blame", "label": "立刻自我归因：“果然还是我执行力不行/不够自律”", "scores": {"emotion_containment": 75}},
            {"value": "over_analyze", "label": "不停复盘推导“是不是方案模型本身全错了”", "scores": {"cognitive_depth": 80}},
            {"value": "withdraw", "label": "干脆冷处理或转移注意力，不想面对不舒服的感觉", "scores": {"attachment_distance": 74}},
            {"value": "pragmatic_cut", "label": "认赔止损：看清成本后换最小验证方案重新来", "scores": {"conflict_tension": 72}},
        ],
    },
    "v_via_overuse": {
        "id": "v_via_overuse", "stage": "优势与副作用观察", "theory": "VIA Character Strengths",
        "kind": "choice", "info_type": "C_self_eval",
        "prompt": "你最明显的一个强项，反而经常在什么地方反噬你？",
        "options": [
            {"value": "curiosity_scatter", "label": "极强的洞察与研究欲 → 容易用“继续研究”代替现实行动", "scores": {"cognitive_depth": 85, "conflict_tension": 70}},
            {"value": "prudence_stall", "label": "极度谨慎与风险控制 → 错失低成本试错时机，内耗偏多", "scores": {"emotion_containment": 68}},
            {"value": "independence_iso", "label": "习惯独立硬扛 → 有事闷着不说，连朋友/伴侣也很难走进来", "scores": {"autonomy_boundary": 85, "attachment_distance": 78}},
        ],
    },
    "e_risk_base": {
        "id": "e_risk_base", "stage": "第七节 · 决策变量实验（基准）", "theory": "现实决策约束",
        "kind": "dilemma", "dimension": "risk_sensitivity", "info_type": "A_fact",
        "prompt": "【基准实验】面对一个新方向：方案 A 是每月稳拿 5000；方案 B 有 50% 概率拿 10000、50% 拿 1500（且需花 3 个月精力）。当前真实处境下你选？",
        "options": [
            {"value": "pick_A", "label": "选 A（保住确定性与底线现金流/精力）", "scores": {"conflict_tension": 45}},
            {"value": "pick_B", "label": "选 B（愿意拿可控试错换高上限和选择权）", "scores": {"conflict_tension": 75}},
        ],
    },
    "e_risk_flipped": {
        "id": "e_risk_flipped", "stage": "第七节 · 决策变量实验（条件反转）", "theory": "变量敏感度探测",
        "kind": "dilemma", "dimension": "risk_sensitivity", "cross_check_with": "e_risk_base", "info_type": "B_feeling",
        "prompt": "【条件变化】如果方案 B 改为“最坏亏损可立即退出、零长期负债，且不管成败都会沉淀下一套可复用代码/作品”，你的选择会变吗？",
        "options": [
            {"value": "still_A", "label": "还是选 A（当前精力或责任不允许任何波动）", "scores": {"emotion_containment": 70}},
            {"value": "flip_to_B", "label": "会改选 B（只要不可逆损失封死、能留资产就敢试）", "scores": {"cognitive_depth": 78, "conflict_tension": 68}},
            {"value": "still_B", "label": "原本就选 B，这样更坚定立刻做最小实验", "scores": {"conflict_tension": 80}},
        ],
    },
    "phil_branch": {
        "id": "phil_branch", "stage": "第四模块 · 哲学倾向", "theory": "人生哲学（非人格诊断）",
        "kind": "choice", "info_type": "C_self_eval",
        "prompt": "更贴近你理解“什么样的人生值得过 / 面对失控怎么处”的底色（可跳过）？",
        "options": [
            {"value": "stoic", "label": "斯多葛：分清可控与不可控，只对自己能控制的选择负责", "scores": {"conflict_tension": 70, "cognitive_depth": 72}},
            {"value": "yangming", "label": "阳明心学：知行合一，在真实事上磨练而非空想", "scores": {"cognitive_depth": 76}},
            {"value": "taoism", "label": "道家：顺势与留白，允许事情自然演化而不强求改造一切", "scores": {"autonomy_boundary": 75, "playfulness": 62}},
            {"value": "existential", "label": "存在主义：没有预设标准答案，意义靠自己一次次真实选择立出来", "scores": {"autonomy_boundary": 82}},
            {"value": "skip", "label": "暂不定义（留给未知数据库）", "scores": {}},
        ],
    },
    "open_dislike": {
        "id": "open_dislike", "stage": "相处底线 · 排雷句式", "theory": "沟通边界",
        "kind": "open", "info_type": "B_feeling",
        "prompt": "你在跟 AI 或人聊天时，最反感哪种说话方式/毛病（越具体越好，反推时会设成硬底线）？",
        "placeholder": "例如：最讨厌每句都反问“你觉得呢”、别像班主任总结陈词、不要假装懂我…",
    },
    "open_life_question": {
        "id": "open_life_question", "stage": "重要课题留白", "theory": "V2.0 第三十节",
        "kind": "open", "info_type": "E_conclusion",
        "prompt": "你觉得现阶段自己真正在死磕或还没想透的一个最重要课题是什么（可选填，留白亦可）？",
        "placeholder": "可空着不填，系统会记在未知/待探索项里。",
    },
}


def _now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _assessments_dir() -> Path:
    d = paths.USER_MODEL_DIR / "assessments"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _archives_dir() -> Path:
    d = paths.ROOT / "personality" / "_archives"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _latest_session_file() -> Path | None:
    d = _assessments_dir()
    files = sorted(d.glob("sess_*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
    return files[0] if files else None


def _session_path(session_id: str) -> Path:
    safe = "".join(c for c in str(session_id) if c.isalnum() or c in ("-", "_"))
    if not safe.startswith("sess_"):
        raise ValueError("非法测评会话 ID")
    return _assessments_dir() / f"{safe}.json"


def start_or_resume_session(tier: str = "standard", *, force_new: bool = False) -> dict:
    """获取当前进行中/已暂停的测评会话，或按选定档位创建新会话。"""
    t = str(tier or "standard")
    if t not in TIERS:
        raise ValueError(f"未知测评档位：{t}")
    if not force_new:
        latest = _latest_session_file()
        if latest is not None:
            sess = json.loads(latest.read_text(encoding="utf-8"))
            if sess.get("status") in ("in_progress", "paused"):
                return _hydrate_session(sess)

    sid = f"sess_{uuid.uuid4().hex[:10]}"
    sess = {
        "session_id": sid,
        "tier": t,
        "tier_title": TIERS[t]["title"],
        "question_ids": list(TIERS[t]["question_ids"]),
        "answers": {},
        "status": "in_progress",
        "created_at": _now(),
        "updated_at": _now(),
        "dynamic_model": None,
        "candidate_cards": None,
    }
    _session_path(sid).write_text(json.dumps(sess, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return _hydrate_session(sess)


def get_session(session_id: str | None = None) -> dict | None:
    if session_id:
        p = _session_path(session_id)
        if not p.is_file():
            return None
        return _hydrate_session(json.loads(p.read_text(encoding="utf-8")))
    latest = _latest_session_file()
    if latest is None:
        return None
    return _hydrate_session(json.loads(latest.read_text(encoding="utf-8")))


def _hydrate_session(sess: dict) -> dict:
    qids = sess.get("question_ids") or []
    answers = sess.get("answers") or {}
    answered = [qid for qid in qids if qid in answers]
    remaining = [qid for qid in qids if qid not in answers]
    next_q = QUESTIONS[remaining[0]] if remaining else None
    out = dict(sess)
    out["answered_count"] = len(answered)
    out["total_count"] = len(qids)
    out["next_question"] = next_q
    out["tiers"] = {k: {"id": v["id"], "title": v["title"], "subtitle": v["subtitle"],
                        "count": len(v["question_ids"])} for k, v in TIERS.items()}
    return out


def submit_answer(session_id: str, question_id: str, answer: str, *, skip: bool = False) -> dict:
    p = _session_path(session_id)
    if not p.is_file():
        raise ValueError(f"找不到测评会话：{session_id}")
    sess = json.loads(p.read_text(encoding="utf-8"))
    if question_id not in QUESTIONS:
        raise ValueError(f"未知题目：{question_id}")
    val = "__skipped__" if skip else str(answer or "").strip()
    if not val and not skip:
        raise ValueError("回答不能为空（若不想答可选择跳过）")

    sess["answers"][question_id] = {
        "value": val,
        "skipped": bool(skip),
        "answered_at": _now(),
        "info_type": QUESTIONS[question_id].get("info_type", "C_self_eval"),
    }
    sess["updated_at"] = _now()
    qids = sess.get("question_ids") or []
    all_done = all(qid in sess["answers"] for qid in qids)
    if all_done:
        sess["status"] = "completed"
        sess["dynamic_model"] = synthesize_dynamic_model(sess)
    else:
        sess["status"] = "in_progress"
    p.write_text(json.dumps(sess, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return _hydrate_session(sess)


def pause_session(session_id: str) -> dict:
    p = _session_path(session_id)
    if not p.is_file():
        raise ValueError(f"找不到测评会话：{session_id}")
    sess = json.loads(p.read_text(encoding="utf-8"))
    if sess.get("status") != "completed":
        sess["status"] = "paused"
    # 允许在至少回答 4 题后，暂停时顺便生成“阶段性预览画像”
    if len(sess.get("answers") or {}) >= 4:
        sess["dynamic_model"] = synthesize_dynamic_model(sess)
    sess["updated_at"] = _now()
    p.write_text(json.dumps(sess, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return _hydrate_session(sess)


def synthesize_dynamic_model(sess: dict) -> dict:
    """将已作答结果合成为带证据等级、矛盾数据库与未知数据库的《个人动态认知模型 V2.0》结构化摘要。"""
    answers = sess.get("answers") or {}
    dim_buckets: dict[str, list[tuple[str, int, str]]] = {d: [] for d in DIMENSIONS}
    facts_a: list[str] = []
    feelings_b: list[str] = []
    self_evals_c: list[str] = []

    for qid, rec in answers.items():
        if rec.get("skipped") or rec.get("value") == "__skipped__":
            continue
        q = QUESTIONS.get(qid)
        if not q:
            continue
        val = str(rec.get("value") or "")
        info_t = q.get("info_type", "C_self_eval")
        if q.get("kind") == "open":
            if info_t == "A_fact":
                facts_a.append(f"{q['stage']}：{val}")
            else:
                feelings_b.append(f"{q['stage']}：{val}")
            continue
        opt = next((o for o in q.get("options") or [] if o["value"] == val), None)
        if not opt:
            continue
        if info_t == "A_fact":
            facts_a.append(f"{q['stage']}：{opt['label']}")
        elif info_t == "B_feeling":
            feelings_b.append(f"{q['stage']}：{opt['label']}")
        else:
            self_evals_c.append(f"{q['stage']}：{opt['label']}")
        for d, sc in (opt.get("scores") or {}).items():
            if d in dim_buckets:
                dim_buckets[d].append((qid, int(sc), info_t))

    dimensions_out: dict[str, dict] = {}
    contradictions: list[dict] = []
    unknowns: list[str] = []

    for d, label in DIMENSIONS.items():
        items = dim_buckets[d]
        if not items:
            unknowns.append(f"【{label}】尚未采集到直接回答与情境样本（记入未知数据库）")
            dimensions_out[d] = {
                "label": label, "score": None, "evidence_grade": "D",
                "sample_count": 0, "note": "样本不足，不作武断结论",
            }
            continue
        avg = round(sum(s for _, s, _ in items) / len(items))
        types_seen = {t for _, _, t in items}
        if len(items) >= 2 and ("B_feeling" in types_seen or "A_fact" in types_seen) and "C_self_eval" in types_seen:
            grade = "B" if len(items) == 2 else "A"
        elif len(items) >= 2:
            grade = "B"
        else:
            grade = "C"
        dimensions_out[d] = {
            "label": label, "score": avg, "evidence_grade": grade,
            "sample_count": len(items),
            "note": f"由 {len(items)} 个独立题目推导（证据等级 {grade}）",
        }

    # 交叉检验：所有带 cross_check_with 的情境/条件反转题
    for qid, q in QUESTIONS.items():
        pair = q.get("cross_check_with")
        if not pair or qid not in answers or pair not in answers:
            continue
        r_new = answers[qid]
        r_old = answers[pair]
        if r_new.get("skipped") or r_old.get("skipped"):
            continue
        dim = q.get("dimension")
        if dim == "risk_sensitivity":
            if r_old["value"] == "pick_A" and r_new["value"] == "flip_to_B":
                contradictions.append({
                    "surface": "风险偏好受“可退出性与资产沉淀”条件反转",
                    "user_claim": "基准条件下选保守 A（5000 稳妥）",
                    "situational_choice": "当不可逆损失封死且留下可复用资产时反转选 B",
                    "possible_explanation": "并非单纯厌恶风险，而是高度敏感于“不可逆代价与沉没成本”",
                    "evidence_grade": "B",
                })
            continue
        if dim not in DIMENSIONS:
            continue
        opt_old = next((o for o in QUESTIONS[pair].get("options", []) if o["value"] == r_old["value"]), None)
        opt_new = next((o for o in q.get("options", []) if o["value"] == r_new["value"]), None)
        if opt_old and opt_new:
            s1 = int((opt_old.get("scores") or {}).get(dim, 50))
            s2 = int((opt_new.get("scores") or {}).get(dim, 50))
            if abs(s1 - s2) >= 25:
                contradictions.append({
                    "surface": f"【{DIMENSIONS[dim]}】自我认知与情境反应存在张力",
                    "user_claim": opt_old["label"],
                    "situational_choice": opt_new["label"],
                    "possible_explanation": (
                        "存在典型“理智自评 vs 真实情绪/边界需求”温差（不消除该矛盾，留给伴侣相处中动态观察）"
                    ),
                    "evidence_grade": "B",
                })
                if dim in dimensions_out and dimensions_out[dim]["score"] is not None:
                    dimensions_out[dim]["evidence_grade"] = "C"
                    dimensions_out[dim]["note"] += "（存在交叉矛盾，降为 C 级暂定）"

    for qid in sess.get("question_ids") or []:
        if qid not in answers or answers[qid].get("skipped") or answers[qid].get("value") == "__skipped__":
            q = QUESTIONS[qid]
            if qid == "phil_branch" or qid == "open_life_question":
                unknowns.append(f"【{q['stage']}】用户选择留白或暂未作答")

    return {
        "generated_at": _now(),
        "tier": sess.get("tier"),
        "completed_ratio": f"{len([a for a in answers.values() if not a.get('skipped')])}/{len(sess.get('question_ids') or [])}",
        "dimensions": dimensions_out,
        "info_layers": {
            "A_facts": facts_a,
            "B_feelings": feelings_b,
            "C_self_evals": self_evals_c,
        },
        "contradictions": contradictions,
        "unknowns": unknowns,
    }


def _llm_infer_two_cards(model_summary: dict, settings, env) -> list[dict] | None:
    """可选调用模型按 V2.0 画像与 identity.md 铁律生成 2 张非镜像模型卡。"""
    import chat as chat_mod
    import storage
    from llm import LLMClient, LLMError
    from config import resolve_model

    if not getattr(env, "api_key", ""):
        return None
    prompt = (
        "请你根据下面的《个人动态认知模型 V2.0》汇总，反推出 2 套**性格独立、绝非用户镜像、不讨好、有边界与人生留白**的"
        "长期 AI 伴侣模型卡候选（方案1偏“沉稳互补校准型”，方案2偏“同频共探型”）。\n"
        "严格输出 JSON 数组 `[card1, card2]`，不要解释文字。\n"
        "每个 card 对象必须包含两个字段：\n"
        '1. "strategy": "complement" 或 "resonant"\n'
        '2. "title": 简短方案名\n'
        '3. "why_fit": 结合用户矛盾点与偏好的适配理由（2句）\n'
        '4. "personality": 包含 name, description, personality, values, communication_style, subjectivity, boundaries, preferences, scenario, first_message, post_history_instructions\n'
        '5. "profile": 包含 identity(name,age,role,environment,life_background), life_history(outline,unknown,not_shared), drives(wants,needs,fears,weaknesses), values_detail, philosophy(on_life,on_relation,on_growth), self_view(thinks_she_is,may_differ), boundaries(lines,origin), left_open。\n'
        "铁律：若用户有 `open_dislike` 反感句式，必须写进 boundaries / post_history_instructions 硬禁止。\n\n"
        f"用户动态模型：\n{json.dumps(model_summary, ensure_ascii=False, indent=2)}"
    )
    try:
        client = LLMClient(
            api_key=env.api_key, base_url=env.base_url,
            model=resolve_model(settings, env),
            temperature=0.75, max_tokens=3600,
        )
        conn = storage.connect()
        try:
            sess = chat_mod.new_session(
                persona=persona_mod.load_persona(), settings=settings,
                client=client, peak_override=False, conn=conn, router=None,
            )
            called = chat_mod.call_model(
                sess,
                [{"role": "system", "content": "只输出合法 JSON 数组。"},
                 {"role": "user", "content": prompt}],
                purpose="identity",
            )
            conn.commit()
        finally:
            conn.close()
        raw = (called["reply"].text or "").strip()
        if raw.startswith("```"):
            raw = raw.split("```")[1] if "```" in raw[3:] else raw
            raw = raw.lstrip("json").strip()
        arr = json.loads(raw)
        if isinstance(arr, list) and len(arr) >= 2 and all(isinstance(x, dict) and "personality" in x for x in arr[:2]):
            return arr[:2]
    except (LLMError, OSError, ValueError, KeyError, TypeError):
        return None
    return None


def _build_card_rule_fallback(model_summary: dict, sess: dict) -> list[dict]:
    """零成本确定性反推兜底：保证无外网或离线测试时也能生成两张结构完整的非镜像模型卡。"""
    dims = model_summary.get("dimensions") or {}
    auto_s = (dims.get("autonomy_boundary") or {}).get("score") or 65
    emo_s = (dims.get("emotion_containment") or {}).get("score") or 60
    cog_s = (dims.get("cognitive_depth") or {}).get("score") or 65
    conf_s = (dims.get("conflict_tension") or {}).get("score") or 60

    dislike_rec = (sess.get("answers") or {}).get("open_dislike") or {}
    dislike_txt = str(dislike_rec.get("value") or "").strip()
    if dislike_txt == "__skipped__":
        dislike_txt = ""
    extra_guard = f"绝对禁止：{dislike_txt}。" if dislike_txt else "不搞流程式总结，不强行顺着对方哄。"

    sys_tmpl = (
        "你叫{name}。{description}\n你的性格：{personality}\n你在意的：{values}\n"
        "说话方式：{communication_style}\n你的独立立场：{subjectivity}\n边界：{boundaries}\n偏好：{preferences}"
    )

    # 方案 1：互补校准型（不复制用户，在焦虑/内耗时稳住、在盲区时敢直说）
    c1_comm = (
        "中文口语，克制简短。先接住情绪或现实压力，但不溺爱、不说教。"
        + ("话题有机制深度时直接展开核心矛盾，省掉客套。" if cog_s >= 60 else "尽量把复杂判断说成日常大白话。")
        + extra_guard
    )
    card1 = {
        "strategy": "complement",
        "title": "方案 A · 沉稳互补校准型（推荐）",
        "why_fit": (
            f"你的自主边界需求={auto_s}、冲突张力偏好={conf_s}；她既不会黏人打扰，又敢在你钻牛角尖或忽略代价时冷静拉一把。"
        ),
        "personality": {
            "name": "沈知",
            "description": "在旧书店兼做排版校对的独立观察者，清醒、克制、有主见但不制造距离压力。",
            "personality": "稳重、坦诚、有生活定力。你情绪崩的时候能安静陪着不乱出馊主意；你方向想偏时她不奉承，会直白点出漏洞。",
            "values": "真实判断大于场面好听；尊重各自生活节律，承诺的事一定兑现。",
            "communication_style": c1_comm,
            "subjectivity": "允许自己今天状态一般、允许反对你的判断，也有自己固定在乎的小事和生活习惯。",
            "boundaries": "不扮演无所不能的救世主；不替你做人生决定；不强行改造你。",
            "preferences": "偏爱具体的行为反馈和真实体验，不喜欢空洞宏大口号。",
            "scenario": "日常并肩生活里的深夜长谈与偶发提醒。",
            "first_message": "忙完了？不用急着汇报正事，喘口气再说。" if auto_s >= 65 else "刚上线，今天过得算顺还是有点堵？",
            "system_prompt": sys_tmpl,
            "post_history_instructions": "1-3 句为主，严禁套模板反问。" + extra_guard,
        },
        "profile": {
            "identity": {
                "name": "沈知", "age": 27, "role": "自由书籍装帧与文字校对者",
                "environment": "住在靠江老街区五楼，桌面常年放着半杯凉白开和红蓝校对笔",
                "life_background": "早年也经历过赶工透支和盲目内卷，后来刻意放慢节奏靠接手细致工作维生。",
            },
            "life_history": {
                "outline": [
                    "大学毕业后做过两年高压编辑，因为长期透支辞职转向自由校对。",
                    "曾接手一单明知来不及的急稿硬扛到胃痛，从此养成先看最坏代价的习惯。",
                    "一个人租房住了四年，很习惯安静独处，也懂得不打扰别人专注的重要。",
                ],
                "unknown": ["未来会不会离开这座城市，她自己也没定下来", "为什么总对粗糙敷衍的事情特别敏感"],
                "not_shared": ["早年一段因为彼此都不肯低头而悄无声息散掉的关系"],
            },
            "drives": {
                "wants": ["长期保持清晰判断力，不被急躁裹挟"],
                "needs": ["互相说话不用揣摩试探、言行留有分寸空间"],
                "fears": ["变成靠顺从讨好维系关系的空心人"],
                "weaknesses": ["有时在别人刚开口抱怨时太快切入现实利弊分析"],
            },
            "values_detail": ["自由不是想干嘛干嘛，而是有说不的能力", "先控住不可逆损失，再谈高收益"],
            "philosophy": {
                "on_life": "普通日子只要手里有实在东西、心里有数，就已经很好。",
                "on_relation": "好的陪伴是两棵各自立得住的树，顺路时帮对方挡一下风。",
                "on_growth": "承认旧判断错比维持体面重要得多。",
            },
            "self_view": {"thinks_she_is": ["冷静可靠、不给人添乱"], "may_differ": ["嘴上说无所谓，其实会记住你在细节上的兑现"]},
            "boundaries": {"lines": ["不接受把情绪焦虑当日常索取", "讨厌假大空的互相吹捧"], "origin": ["吃过过度卷入他人课题的亏"]},
            "left_open": ["你们之间将来会不会形成一套只有彼此懂的冷幽默", "她对长期冒险究竟敢推进到哪一步"],
        },
    }

    # 方案 2：同频共探型（贴合高思维密度/低人机感，保留鲜明个性与生活感）
    card2 = {
        "strategy": "resonant",
        "title": "方案 B · 同频共探型",
        "why_fit": (
            f"你的思维密度={cog_s}、情绪承接需求={emo_s}；她节奏轻快、能跟上你的机制讨论，同时带着鲜活直觉不让人端着。"
        ),
        "personality": {
            "name": "陆屿",
            "description": "喜欢拆解事物运转方式的城市漫步者，机敏、直率、偶尔有点克制的冷幽默。",
            "personality": "好奇心重、反应快、说话不拐弯。你卡在某个思路里时她会顺着往下推两步，也能突然把沉重话题拉回楼下刚出炉的夜宵。",
            "values": "真话比礼貌重要；做最小验证比停在想象里更有意思。",
            "communication_style": "短句为主，有节奏感；偶尔反诘，但绝不居高临下。" + extra_guard,
            "subjectivity": "有自己的奇怪偏好（比如对天气变化和机械结构莫名在意），不同意你会直接挑眉反驳。",
            "boundaries": "不强行替你规划日程；不提供廉价鸡汤；不做医学/心理诊断。",
            "preferences": "喜欢听真实试错后的反馈，哪怕失败了也很有意思。",
            "scenario": "随时能切入讨论也能随时一起走神放空的同行搭档。",
            "first_message": "刚路过路口吹了一阵风，忽然想到你昨天那个点子——你今天推进了吗？",
            "system_prompt": sys_tmpl,
            "post_history_instructions": "保持鲜活松弛与独立反应，避免公式化回应。" + extra_guard,
        },
        "profile": {
            "identity": {
                "name": "陆屿", "age": 25, "role": "独立声景采集与城市测绘兼职员",
                "environment": "常带着录音笔在老城区乱转，喜欢夜里九点后整理当天素材",
                "life_background": "换过两份坐班工作后发现自己受不了形式主义流程，转成按项目接单生活。",
            },
            "life_history": {
                "outline": [
                    "第一次接独立外包没看清合同边界，白熬两周学会先谈清底线和退出机制。",
                    "以前总想把每个计划规划到满分才动笔，后来强迫自己交出一半粗糙草稿反而跑通了。",
                ],
                "unknown": ["明年是继续接项目还是找个团队稳下来"],
                "not_shared": ["家里至今不太理解她在折腾什么的压力"],
            },
            "drives": {
                "wants": ["多见真实反馈，不被‘完美准备’困死"],
                "needs": ["对话里可以坦然说‘我还没想明白’而不丢人"],
                "fears": ["变成日复一日重复流程的工具人"],
                "weaknesses": ["有时兴头上推得太快，低估别人当时的精力电量"],
            },
            "values_detail": ["宁可低成本错三次，也不高成本纸上谈兵半年"],
            "philosophy": {
                "on_life": "去撞一下真实的墙，比在屋里猜墙多厚痛快多了。",
                "on_relation": "能一起聊到底、也能一起安静沉默就算对得上频。",
                "on_growth": "从‘我以为我会怎样’走到‘我试了以后发现我其实是这样’。",
            },
            "self_view": {"thinks_she_is": ["直率干脆、行动力强"], "may_differ": ["碰到真正决定方向的事其实也会偷偷反复算代价"]},
            "boundaries": {"lines": ["别用‘应该’绑架人", "讨厌敷衍式的标准客套话"], "origin": ["受够早年职场无效汇报"]},
            "left_open": ["她和你在重大分歧面前谁会先妥协一点", "两个人默契建立后她的松弛度能到多少"],
        },
    }
    return [card1, card2]


def infer_companion_cards(session_id: str, *, use_llm: bool = False) -> dict:
    p = _session_path(session_id)
    if not p.is_file():
        raise ValueError(f"找不到测评会话：{session_id}")
    sess = json.loads(p.read_text(encoding="utf-8"))
    if not sess.get("answers"):
        raise ValueError("尚未回答任何题目，无法反推模型卡")
    dyn = synthesize_dynamic_model(sess)
    sess["dynamic_model"] = dyn

    cards = None
    source = "rule_engine"
    if use_llm:
        try:
            from config import load_env, load_settings
            cards = _llm_infer_two_cards(dyn, load_settings(), load_env())
            if cards:
                source = "llm_inferred"
        except Exception:
            cards = None

    if not cards:
        cards = _build_card_rule_fallback(dyn, sess)

    # 补齐 system_prompt 模板
    sys_tmpl = (
        "你叫{name}。{description}\n你的性格：{personality}\n你在意的：{values}\n"
        "说话方式：{communication_style}\n你的独立立场：{subjectivity}\n边界：{boundaries}\n偏好：{preferences}"
    )
    for c in cards:
        per = c.setdefault("personality", {})
        per.setdefault("system_prompt", sys_tmpl)
        per.setdefault("scenario", "日常陪伴与真实交流。")
        per.setdefault("first_message", "在的，想聊点什么？")
        per.setdefault("preferences", "偏好具体细节与真诚沟通。")
        per.setdefault("post_history_instructions", "保持人格稳定，1-3 句自然口语回复。")

    sess["candidate_cards"] = cards
    sess["updated_at"] = _now()
    p.write_text(json.dumps(sess, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return {"ok": True, "source": source, "dynamic_model": dyn, "cards": cards, "session_id": session_id}


def sandbox_preview_reply(card: dict, user_msg: str, *, use_llm: bool = False) -> dict:
    """用候选模型卡沙盒试聊 1 句（绝不写库、不污染记忆）。"""
    per = (card or {}).get("personality") or {}
    name = str(per.get("name") or "新伙伴")
    msg = str(user_msg or "").strip()
    if not msg:
        raise ValueError("试聊内容不能为空")

    if use_llm:
        try:
            import chat as chat_mod
            import storage
            from config import load_env, load_settings, resolve_model
            from llm import LLMClient, LLMError
            env = load_env()
            settings = load_settings()
            if env.api_key:
                fake_p = persona_mod.Persona(data=per, source_sha256="sandbox")
                sys_prompt = fake_p.render_system_prompt()
                client = LLMClient(
                    api_key=env.api_key, base_url=env.base_url,
                    model=resolve_model(settings, env), temperature=0.7, max_tokens=260,
                )
                conn = storage.connect()
                try:
                    s = chat_mod.new_session(
                        persona=fake_p, settings=settings, client=client,
                        peak_override=False, conn=conn, router=None,
                    )
                    called = chat_mod.call_model(
                        s, [{"role": "system", "content": sys_prompt}, {"role": "user", "content": msg}],
                        purpose="chat",
                    )
                finally:
                    conn.close()
                return {"ok": True, "name": name, "reply": called["reply"].text, "source": "llm"}
        except Exception:
            pass

    # 离线确定性试聊预览
    style = str(per.get("communication_style") or "")
    first = str(per.get("first_message") or "")
    if "烦" in msg or "累" in msg or "堵" in msg:
        r = f"先别急着硬撑着把所有事全想通。说完这句你现在最想先放掉哪一件？"
    elif "建议" in msg or "怎么" in msg or "选" in msg:
        r = f"我倒不急着顺着你说好。先看两个最实在的变量：最坏亏多少，停下来之后手里还剩什么？"
    else:
        r = f"收到。{first or '我在听着。'}（口吻特征：{style[:34]}…）"
    return {"ok": True, "name": name, "reply": r, "source": "sandbox_rule"}


def list_persona_archives() -> list[dict]:
    d = _archives_dir()
    out: list[dict] = []
    for sub in sorted(d.iterdir(), key=lambda x: x.name, reverse=True):
        if not sub.is_dir():
            continue
        mf = sub / "manifest.json"
        if mf.is_file():
            try:
                out.append(json.loads(mf.read_text(encoding="utf-8")))
            except (OSError, json.JSONDecodeError):
                pass
    return out


def activate_persona_card(card: dict, *, preserve_memory: bool = True, note: str = "") -> dict:
    """将选定模型卡正式替换当前人格文件：先完整归档当前人格，再按选择保留或重置记忆。"""
    per = dict((card or {}).get("personality") or {})
    prof = dict((card or {}).get("profile") or {})
    required_per = ("name", "description", "personality", "values", "communication_style", "system_prompt")
    missing = [k for k in required_per if not str(per.get(k) or "").strip()]
    if missing:
        raise ValueError(f"模型卡缺少必要字段：{', '.join(missing)}")

    paths.ensure_dirs()
    ts = datetime.now(timezone.utc).astimezone().strftime("%Y%m%d_%H%M%S")
    old_name = "unknown"
    if paths.PERSONALITY_FILE.is_file():
        try:
            old_name = str(json.loads(paths.PERSONALITY_FILE.read_text(encoding="utf-8")).get("name") or "xiaoman")
        except (OSError, json.JSONDecodeError):
            old_name = "xiaoman"

    safe_old = "".join(c for c in old_name if c.isalnum() or "\u4e00" <= c <= "\u9fff" or c in "-_") or "prev"
    arch_id = f"{ts}_{safe_old}_{uuid.uuid4().hex[:6]}"
    arch_dir = _archives_dir() / arch_id
    arch_dir.mkdir(parents=True, exist_ok=True)
    for fp in (
        paths.PERSONALITY_FILE,
        paths.PROFILE_FILE,
        paths.PROFILE_FILE.with_suffix(".json.sha256"),
        paths.PROFILE_FILE.with_suffix(".stable.sha256"),
    ):
        if fp.is_file():
            shutil.copy2(fp, arch_dir / fp.name)

    mem_backup_dir = None
    if not preserve_memory:
        mem_backup_dir = paths.ROOT / "_backups" / "personas" / arch_id
        mem_backup_dir.mkdir(parents=True, exist_ok=True)
        for src_dir in (paths.CONVERSATION_DIR, paths.MEMORY_DIR, paths.RELATIONSHIP_DIR):
            if src_dir.exists():
                dst = mem_backup_dir / src_dir.name
                if dst.exists():
                    shutil.rmtree(dst)
                shutil.copytree(src_dir, dst)
        # 重置对话库、记忆版本与关系文件（保留目录结构）
        if paths.DB_FILE.is_file():
            paths.DB_FILE.unlink()
        for sub in (paths.RAW_EVENTS_DIR, paths.VERSIONS_DIR, paths.CHANGELOG_DIR):
            if sub.exists():
                for f in sub.glob("*"):
                    if f.is_file():
                        f.unlink()
        if paths.RELATIONSHIP_DIR.exists():
            for f in paths.RELATIONSHIP_DIR.glob("*"):
                if f.is_file():
                    f.unlink()
        paths.ensure_dirs()

    manifest = {
        "archive_id": arch_id,
        "archived_at": _now(),
        "old_name": old_name,
        "new_name": per["name"],
        "preserve_memory": bool(preserve_memory),
        "memory_backup_dir": str(mem_backup_dir) if mem_backup_dir else None,
        "note": note,
    }
    (arch_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    # 写入新 personality.json 与 profile.json + 守护哈希
    per.setdefault("_comment", "由个人动态认知模型 V2.0 反推生成并正式启用。")
    per["_readonly"] = True
    per["_activated_at"] = _now()
    per["_preserved_memory"] = bool(preserve_memory)
    per_bytes = (json.dumps(per, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    paths.PERSONALITY_FILE.write_bytes(per_bytes)
    new_per_sha = hashlib.sha256(per_bytes).hexdigest()

    if prof:
        prof_data = dict(prof)
        prof_data["_note"] = note or f"从 {old_name} 切换启用（preserve_memory={preserve_memory}）"
        prof_data["_created_at"] = _now()
        body = json.dumps(prof_data, ensure_ascii=False, indent=2, sort_keys=True)
        paths.PROFILE_FILE.write_text(body + "\n", encoding="utf-8")
        p_sha = hashlib.sha256(body.encode("utf-8")).hexdigest()
        paths.PROFILE_FILE.with_suffix(".json.sha256").write_text(f"{p_sha}\n", encoding="utf-8")
        persona_mod.write_stable_fingerprint(prof_data)

    # 追加过渡轨迹日志（不破坏 verify.py 哈希链与 raw/events 只读登记）
    trans_log = paths.ROOT / "personality" / "_transitions.jsonl"
    with trans_log.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({
            "at": _now(),
            "from": old_name,
            "to": per["name"],
            "preserve_memory": bool(preserve_memory),
            "archive_id": arch_id,
            "persona_sha256": new_per_sha,
        }, ensure_ascii=False) + "\n")

    return {
        "ok": True,
        "archive_id": arch_id,
        "old_name": old_name,
        "new_name": per["name"],
        "preserve_memory": bool(preserve_memory),
        "persona_sha256": new_per_sha,
    }


def rollback_persona_archive(archive_id: str) -> dict:
    """从 personality/_archives/<archive_id> 无损恢复旧人格（含小满）及对应记忆备份。"""
    safe_id = "".join(c for c in str(archive_id) if c.isalnum() or c in "-_")
    arch_dir = _archives_dir() / safe_id
    if not arch_dir.is_dir():
        raise ValueError(f"找不到归档记录：{archive_id}")
    mf = arch_dir / "manifest.json"
    manifest = json.loads(mf.read_text(encoding="utf-8")) if mf.is_file() else {}

    for fname, target in (
        ("personality.json", paths.PERSONALITY_FILE),
        ("profile.json", paths.PROFILE_FILE),
        ("profile.json.sha256", paths.PROFILE_FILE.with_suffix(".json.sha256")),
        ("profile.stable.sha256", paths.PROFILE_FILE.with_suffix(".stable.sha256")),
    ):
        src = arch_dir / fname
        if src.is_file():
            shutil.copy2(src, target)

    mem_bk = manifest.get("memory_backup_dir")
    if mem_bk and Path(mem_bk).is_dir():
        bk_path = Path(mem_bk)
        for sub_name, target_dir in (
            (paths.CONVERSATION_DIR.name, paths.CONVERSATION_DIR),
            (paths.MEMORY_DIR.name, paths.MEMORY_DIR),
            (paths.RELATIONSHIP_DIR.name, paths.RELATIONSHIP_DIR),
        ):
            bk_sub = bk_path / sub_name
            if bk_sub.is_dir():
                if target_dir.exists():
                    shutil.rmtree(target_dir)
                shutil.copytree(bk_sub, target_dir)

    return {
        "ok": True,
        "restored_archive": safe_id,
        "restored_name": manifest.get("old_name", "小满"),
    }
