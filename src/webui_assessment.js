/* ===== 个人动态认知模型 V2.0 测评、模型卡反推 & 微信通知设置 ===== */
(function () {
  const HDR = { 'Content-Type': 'application/json', 'X-Xiaoman-Request': '1' };
  let ASS_SESS = null;
  let ASS_TIERS = {};
  let ASS_CARDS = null;
  let ASS_ARCHIVES = [];
  let ASS_CUR_PERSONA = null;

  async function apiGet(url) {
    const r = await fetch(url);
    return await r.json();
  }
  async function apiPost(url, body) {
    const r = await fetch(url, { method: 'POST', headers: HDR, body: JSON.stringify(body || {}) });
    return await r.json();
  }

  /* ---------- 1. 设置页：微信心跳与省钱通知策略 ---------- */
  window.renderNotifyConfigBox = async function () {
    const box = document.getElementById('notify-cfg-box');
    if (!box) return;
    try {
      const d = await apiGet('/api/notify/config');
      if (!d.ok) throw new Error(d.error || '读取失败');
      const cfg = d.config || {};
      const modes = [
        ['wechat_only', '仅走微信 (Muse 云端直发 · 最省钱免梯子)'],
        ['wechat_and_app', '微信 + App 双路'],
        ['silent', '静默（仅聊天时注入）'],
      ];
      box.innerHTML =
        `<div class="notify-row">` +
        modes.map(([v, label]) =>
          `<button class="notify-pill ${cfg.delivery_mode === v ? 'on' : ''}" data-nmode="${v}" type="button">${esc(label)}</button>`
        ).join('') +
        `</div>` +
        `<div class="muted" style="margin-top:6px">免打扰时段：<code>${esc(cfg.quiet_start)}</code> - <code>${esc(cfg.quiet_end)}</code> · 冷却 <code>${esc(cfg.cooldown_hours)}h</code>（云端规则 0 token 门控）</div>`;
      box.querySelectorAll('[data-nmode]').forEach(btn => {
        btn.onclick = async () => {
          const res = await apiPost('/api/notify/config', { delivery_mode: btn.dataset.nmode });
          if (res.ok) {
            toast('已切换通知通道策略');
            window.renderNotifyConfigBox();
          } else {
            toast(res.error || '保存失败');
          }
        };
      });
    } catch (e) {
      box.textContent = '配置加载失败：' + e.message;
    }
  };

  /* ---------- 2. 选项卡：「动态画像 · 模型卡」 ---------- */
  window.initAssessmentPage = async function () {
    const root = document.getElementById('page-assessment-body');
    if (!root) return;
    root.innerHTML = `<div class="card"><div class="muted">正在加载动态认知模型 V2.0 状态…</div></div>`;
    try {
      const [sRes, aRes] = await Promise.all([
        apiGet('/api/assessment/session'),
        apiGet('/api/persona/archives'),
      ]);
      ASS_TIERS = sRes.tiers || {};
      ASS_SESS = sRes.session || null;
      if (ASS_SESS && ASS_SESS.candidate_cards) ASS_CARDS = ASS_SESS.candidate_cards;
      ASS_ARCHIVES = (aRes && aRes.archives) || [];
      ASS_CUR_PERSONA = (aRes && aRes.current) || null;
      renderAssessment();
    } catch (e) {
      root.innerHTML = `<div class="card"><div class="err">加载失败：${esc(e.message)}</div></div>`;
    }
  };

  function renderAssessment() {
    const root = document.getElementById('page-assessment-body');
    if (!root) return;
    let h = '';

    // 顶部当前激活人格说明
    const curName = (ASS_CUR_PERSONA && ASS_CUR_PERSONA.name) || '小满';
    h += `<div class="card"><h2>当前激活主体人格<span class="n">${esc(curName)}</span></h2>` +
      `<div class="muted">${esc((ASS_CUR_PERSONA && ASS_CUR_PERSONA.description) || '')}</div>` +
      `<div class="muted" style="margin-top:6px">遵循《个人动态认知模型 V2.0》：事实优先 · 交叉校验不抹平矛盾 · 反推非镜像伴侣卡 · 支持保留记忆安全替换与一键回滚。</div></div>`;

    // 测评主卡片：进行中 / 已暂停 / 选档开测
    if (ASS_SESS && (ASS_SESS.status === 'in_progress' || ASS_SESS.status === 'paused')) {
      const done = ASS_SESS.answered_count || 0;
      const tot = ASS_SESS.total_count || 1;
      const pct = Math.round((done / Math.max(1, tot)) * 100);
      const q = ASS_SESS.next_question;
      h += `<div class="card"><h2>${esc(ASS_SESS.tier_title || '测评进行中')}<span class="n">${done} / ${tot} 题（${pct}%）</span></h2>`;
      h += `<div class="ass-prog-wrap"><div class="ass-prog-fill" style="width:${pct}%"></div></div>`;

      if (ASS_SESS.status === 'paused') {
        h += `<div class="muted" style="margin-bottom:10px">已暂停并保存进度。你可以随时继续作答，或重选档位新开一轮。</div>` +
          `<div class="btnrow"><button id="ass-resume" class="mini">继续作答（第 ${done + 1} 题）</button>` +
          (done >= 4 ? `<button id="ass-infer-partial" class="mini ghost">基于已答 ${done} 题先看初版画像</button>` : '') +
          `<button id="ass-reset-tiers" class="mini ghost">重选档位</button></div>`;
      } else if (q) {
        h += `<div style="font-size:12px;color:var(--accent-deep);font-weight:650;margin-bottom:4px">${esc(q.stage)} · ${esc(q.theory || '')}</div>` +
          `<div style="font-size:15px;font-weight:600;color:var(--ink);line-height:1.55;margin-bottom:10px">${esc(q.prompt)}</div>`;
        if (q.kind === 'open') {
          h += `<textarea id="ass-open-txt" rows="3" style="width:100%;border:1px solid var(--hairline);border-radius:14px;padding:10px 12px;background:#fff" placeholder="${esc(q.placeholder || '写下一两句真实经历或偏好…')}"></textarea>` +
            `<div class="btnrow" style="margin-top:10px"><button id="ass-open-sub" class="mini">下一题</button><button id="ass-skip" class="mini ghost">跳过留白</button><button id="ass-pause" class="mini ghost">暂停保存并退出</button></div>`;
        } else {
          h += (q.options || []).map(o =>
            `<button class="ass-opt" data-qid="${esc(q.id)}" data-val="${esc(o.value)}">${esc(o.label)}</button>`
          ).join('');
          h += `<div class="btnrow" style="margin-top:10px"><button id="ass-skip" class="mini ghost">暂不作答（留空）</button><button id="ass-pause" class="mini ghost">暂停保存并退出</button></div>`;
        }
      }
      h += `</div>`;
    } else {
      const doneNote = (ASS_SESS && ASS_SESS.status === 'completed') ? `上一轮已完成（${ASS_SESS.answered_count}/${ASS_SESS.total_count} 题），可随时新开测评覆盖动态画像` : '按你的时间选一个测评档位，答到一半随时可暂停退出';
      h += `<div class="card"><h2>选择 V2.0 动态认知测评档位</h2><div class="muted">${esc(doneNote)}</div><div class="ass-tiers">` +
        Object.values(ASS_TIERS).map(t =>
          `<button class="ass-tier" data-start-tier="${esc(t.id)}"><b>${esc(t.title)}</b><span>${esc(t.subtitle)}</span></button>`
        ).join('') + `</div></div>`;
    }

    // 动态认知模型展示（6 维度 + 矛盾数据库 + 未知数据库）
    const dyn = ASS_SESS && ASS_SESS.dynamic_model;
    if (dyn) {
      h += `<div class="card"><h2>个人动态认知模型 V2.0 摘要<span class="n">完成率 ${esc(dyn.completed_ratio)}</span></h2>`;
      const dims = dyn.dimensions || {};
      Object.keys(dims).forEach(k => {
        const d = dims[k];
        const sc = d.score;
        h += `<div class="ass-dim-row"><div class="ass-dim-head"><span>${esc(d.label)} <span class="tag">${esc(d.evidence_grade)}级证据</span></span>` +
          `<span class="muted">${sc === null ? '未知' : sc + ' / 100'}</span></div>` +
          `<div class="ass-dim-bar"><i style="width:${sc === null ? 0 : sc}%"></i></div>` +
          `<div class="muted" style="font-size:11.5px;margin-top:2px">${esc(d.note || '')}</div></div>`;
      });

      const contras = dyn.contradictions || [];
      h += `<div style="margin-top:12px;font-weight:700;font-size:13px">矛盾数据库（${contras.length} 条 · 不强行抹平）</div>`;
      h += contras.length
        ? contras.map(c => `<div class="ass-contra"><b>${esc(c.surface)}</b><br>自评：${esc(c.user_claim)}<br>情境：${esc(c.situational_choice)}<br>说明：${esc(c.possible_explanation)}</div>`).join('')
        : `<div class="muted" style="font-size:12.5px">已测维度里暂未检测到明显自评与情境冲突。</div>`;

      const unks = dyn.unknowns || [];
      if (unks.length) {
        h += `<div style="margin-top:10px;font-weight:700;font-size:13px">未知数据库（${unks.length} 项）</div><ul>` +
          unks.map(u => `<li>${esc(u)}</li>`).join('') + `</ul>`;
      }

      h += `<div class="btnrow" style="margin-top:12px"><button id="ass-infer-rules" class="mini">反推适配 AI 模型卡（零成本）</button><button id="ass-infer-llm" class="mini ghost">用当前大模型深度反推</button></div></div>`;
    }

    // 候选模型卡 + 3句沙盒试聊 + 安全替换启用
    if (ASS_CARDS && ASS_CARDS.length) {
      h += `<div class="card"><h2>反推候选 AI 模型卡（适合你 · 非镜像）</h2>` +
        `<div class="muted" style="margin-bottom:10px">先用下方试聊框测几句口吻，确认顺手后再勾选“保留记忆”安全替换小满。</div>` +
        `<div class="ass-card-grid">` +
        ASS_CARDS.map((c, idx) => {
          const p = c.personality || {};
          return `<div class="ass-persona" data-cidx="${idx}">` +
            `<h3>${esc(c.title || p.name)}</h3>` +
            `<div class="muted" style="font-size:12.5px;margin-bottom:8px">${esc(c.why_fit || '')}</div>` +
            `<div style="font-size:12.5px;margin-bottom:6px">名字微调：<input class="ass-cname" data-cidx="${idx}" value="${esc(p.name || '')}" style="width:110px;border:1px solid var(--hairline);border-radius:8px;padding:3px 7px"></div>` +
            `<div style="font-size:12.5px;color:var(--ink-2);line-height:1.5"><b>性格：</b>${esc(p.personality)}<br><b>沟通风格：</b>${esc(p.communication_style)}<br><b>开场白：</b>“${esc(p.first_message)}”</div>` +
            `<div style="margin-top:10px;display:flex;gap:6px"><input class="ass-sinput" data-cidx="${idx}" placeholder="试聊一句听口吻…" style="flex:1;min-width:0;border:1px solid var(--hairline);border-radius:10px;padding:6px 9px;font-size:12.5px"><button class="mini ghost ass-stry" data-cidx="${idx}">试聊</button></div>` +
            `<div class="ass-sandbox-reply hide" id="ass-sreply-${idx}"></div>` +
            `<div class="btnrow" style="margin-top:10px"><button class="mini ass-activate" data-cidx="${idx}" data-keep="1">替换启用（保留全部记忆）</button><button class="mini ghost ass-activate" data-cidx="${idx}" data-keep="0">全新开始（归档老记忆）</button></div>` +
            `</div>`;
        }).join('') + `</div></div>`;
    }

    // 历史模型卡归档回滚
    if (ASS_ARCHIVES.length) {
      h += `<div class="card"><h2>历史模型卡存档与一键回滚<span class="n">${ASS_ARCHIVES.length} 份</span></h2>` +
        ASS_ARCHIVES.map(a =>
          `<div class="toolrow"><div><b>${esc(a.old_name)} → ${esc(a.new_name)}</b><div class="muted" style="font-size:11.5px">${esc(a.archived_at)} · ${a.preserve_memory ? '保留记忆迁移' : '重置并已备份旧记忆'}</div></div>` +
          `<button class="mini ghost ass-rollback" data-aid="${esc(a.archive_id)}">回滚恢复 ${esc(a.old_name)}</button></div>`
        ).join('') + `</div>`;
    }

    root.innerHTML = h;
    bindAssessmentEvents(root);
  }

  function bindAssessmentEvents(root) {
    root.querySelectorAll('[data-start-tier]').forEach(btn => {
      btn.onclick = async () => {
        const res = await apiPost('/api/assessment/start', { tier: btn.dataset.startTier, force_new: true });
        if (res.ok) { ASS_SESS = res.session; ASS_CARDS = null; renderAssessment(); }
        else toast(res.error || '启动失败');
      };
    });
    const resumeBtn = document.getElementById('ass-resume');
    if (resumeBtn) resumeBtn.onclick = async () => {
      const res = await apiPost('/api/assessment/start', { tier: ASS_SESS.tier, force_new: false });
      if (res.ok) { ASS_SESS = res.session; ASS_SESS.status = 'in_progress'; renderAssessment(); }
    };
    const resetTiersBtn = document.getElementById('ass-reset-tiers');
    if (resetTiersBtn) resetTiersBtn.onclick = () => { ASS_SESS = null; ASS_CARDS = null; renderAssessment(); };
    const inferPartial = document.getElementById('ass-infer-partial');
    if (inferPartial) inferPartial.onclick = async () => {
      const res = await apiPost('/api/assessment/infer-cards', { session_id: ASS_SESS.session_id, use_llm: false });
      if (res.ok) { ASS_CARDS = res.cards; ASS_SESS.dynamic_model = res.dynamic_model; renderAssessment(); }
    };

    root.querySelectorAll('.ass-opt').forEach(btn => {
      btn.onclick = async () => {
        const res = await apiPost('/api/assessment/answer', {
          session_id: ASS_SESS.session_id,
          question_id: btn.dataset.qid,
          answer: btn.dataset.val,
        });
        if (res.ok) { ASS_SESS = res.session; renderAssessment(); }
        else toast(res.error || '提交失败');
      };
    });
    const openSub = document.getElementById('ass-open-sub');
    if (openSub) openSub.onclick = async () => {
      const txt = (document.getElementById('ass-open-txt') || {}).value || '';
      const q = ASS_SESS && ASS_SESS.next_question;
      if (!q) return;
      const res = await apiPost('/api/assessment/answer', {
        session_id: ASS_SESS.session_id, question_id: q.id, answer: txt,
      });
      if (res.ok) { ASS_SESS = res.session; renderAssessment(); }
      else toast(res.error || '请填写内容或点击跳过');
    };
    const skipBtn = document.getElementById('ass-skip');
    if (skipBtn) skipBtn.onclick = async () => {
      const q = ASS_SESS && ASS_SESS.next_question;
      if (!q) return;
      const res = await apiPost('/api/assessment/answer', {
        session_id: ASS_SESS.session_id, question_id: q.id, answer: '', skip: true,
      });
      if (res.ok) { ASS_SESS = res.session; renderAssessment(); }
    };
    const pauseBtn = document.getElementById('ass-pause');
    if (pauseBtn) pauseBtn.onclick = async () => {
      const res = await apiPost('/api/assessment/pause', { session_id: ASS_SESS.session_id });
      if (res.ok) { ASS_SESS = res.session; toast('已保存测评断点，随时回来继续'); go('chat'); }
    };

    const runInfer = async (useLlm) => {
      toast(useLlm ? '正在用大模型综合画像反推模型卡…' : '正在计算适配模型卡…');
      const res = await apiPost('/api/assessment/infer-cards', { session_id: ASS_SESS.session_id, use_llm: useLlm });
      if (res.ok) { ASS_CARDS = res.cards; ASS_SESS.dynamic_model = res.dynamic_model; renderAssessment(); }
      else toast(res.error || '反推失败');
    };
    const irBtn = document.getElementById('ass-infer-rules');
    const ilBtn = document.getElementById('ass-infer-llm');
    if (irBtn) irBtn.onclick = () => runInfer(false);
    if (ilBtn) ilBtn.onclick = () => runInfer(true);

    root.querySelectorAll('.ass-cname').forEach(inp => {
      inp.oninput = () => {
        const idx = Number(inp.dataset.cidx);
        if (ASS_CARDS && ASS_CARDS[idx] && ASS_CARDS[idx].personality) {
          ASS_CARDS[idx].personality.name = inp.value.trim() || ASS_CARDS[idx].personality.name;
          if (ASS_CARDS[idx].profile && ASS_CARDS[idx].profile.identity) {
            ASS_CARDS[idx].profile.identity.name = ASS_CARDS[idx].personality.name;
          }
        }
      };
    });

    root.querySelectorAll('.ass-stry').forEach(btn => {
      btn.onclick = async () => {
        const idx = Number(btn.dataset.cidx);
        const inp = root.querySelector(`.ass-sinput[data-cidx="${idx}"]`);
        const outEl = document.getElementById(`ass-sreply-${idx}`);
        const msg = inp ? inp.value.trim() : '';
        if (!msg) { toast('输入一句试聊内容'); return; }
        const res = await apiPost('/api/assessment/sandbox-chat', { card: ASS_CARDS[idx], message: msg, use_llm: true });
        if (res.ok && outEl) {
          outEl.classList.remove('hide');
          outEl.textContent = `${res.name}：${res.reply}`;
        } else toast((res && res.error) || '试聊失败');
      };
    });

    root.querySelectorAll('.ass-activate').forEach(btn => {
      btn.onclick = async () => {
        const idx = Number(btn.dataset.cidx);
        const keep = btn.dataset.keep === '1';
        const card = ASS_CARDS[idx];
        const cname = card && card.personality && card.personality.name;
        const msg = keep
          ? `确认将当前人格切换为「${cname}」并保留全部历史记忆与关系？（旧版本会自动归档可随时回滚）`
          : `确认切换为「${cname}」并归档重置旧记忆重新开始？`;
        if (!confirm(msg)) return;
        const res = await apiPost('/api/persona/activate', { card, preserve_memory: keep });
        if (res.ok) {
          toast(`已启用新模型卡：${res.new_name}`);
          await refreshStatus(true);
          window.initAssessmentPage();
        } else {
          toast(res.error || '切换失败');
        }
      };
    });

    root.querySelectorAll('.ass-rollback').forEach(btn => {
      btn.onclick = async () => {
        if (!confirm('确认从归档恢复旧模型卡？')) return;
        const res = await apiPost('/api/persona/rollback', { archive_id: btn.dataset.aid });
        if (res.ok) {
          toast(`已恢复：${res.restored_name}`);
          await refreshStatus(true);
          window.initAssessmentPage();
        } else toast(res.error || '回滚失败');
      };
    });
  }
})();
