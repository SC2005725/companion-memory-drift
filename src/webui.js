/* ===== Android 统一节点传输适配器（保持同一套前端UI，切节点不换界面） ===== */
(function(){
  if(!window.HeciNative || !HeciNative.apiCallAsync || window.__nativeFetchInstalled) return;
  window.__nativeFetchInstalled = true;
  const _origFetch = window.fetch.bind(window);
  const _pending = Object.create(null);
  let _seq = 1;
  window.__onNativeApiResp = function(reqId, status, bodyText){
    const entry = _pending[reqId];
    if(!entry) return;
    delete _pending[reqId];
    try{
      entry.resolve(new Response(bodyText || '{}', {
        status: Number(status || 200),
        headers: { 'Content-Type': 'application/json; charset=utf-8' },
      }));
    }catch(e){
      entry.reject(e);
    }
  };
  window.fetch = function(input, init){
    const url = (typeof input === 'string') ? input : (input && input.url) || '';
    const isApi = url.startsWith('/api/') || (url.startsWith('https://heci.local/api/'));
    if(!isApi) return _origFetch(input, init);
    const path = url.replace(/^https:\/\/heci\.local/, '');
    const method = ((init && init.method) || 'GET').toUpperCase();
    const body = (init && typeof init.body === 'string') ? init.body : '';
    const reqId = 'nr_' + (_seq++);
    return new Promise((resolve, reject) => {
      _pending[reqId] = { resolve, reject };
      try{
        HeciNative.apiCallAsync(reqId, method, path, body);
      }catch(e){
        delete _pending[reqId];
        reject(e);
      }
    });
  };
})();

/* ===== 头像：本地可更换（存 localStorage，不上传） ===== */
function avatarSrc(){ return localStorage.getItem('xm.avatar') || (window.__DEFAULT_AVATAR__ || 'data:image/svg+xml;utf8,<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 192 192'><rect width='192' height='192' rx='24' fill='%23222'/><circle cx='96' cy='74' r='34' fill='%23777'/><path d='M38 164c0-32 26-58 58-58s58 26 58 58' fill='%23777'/></svg>'); }
function applyAvatar(){
  const img = document.getElementById('avatar');
  img.classList.remove('hide');
  document.getElementById('seal').classList.add('hide');
  img.src = avatarSrc();
}
applyAvatar();
const avInput = document.createElement('input');
avInput.type = 'file'; avInput.accept = 'image/png,image/jpeg,image/webp'; avInput.hidden = true;
document.body.appendChild(avInput);
const avEl = document.getElementById('avatar');
avEl.style.cursor = 'pointer';
avEl.title = '点击更换头像';
avEl.setAttribute('aria-label','更换头像');
avEl.addEventListener('click', () => avInput.click());
avInput.onchange = async () => {
  const file = avInput.files[0]; avInput.value = '';
  if(!file || !/^image\//.test(file.type||'')){ if(file && window.toast) toast('只能选图片'); return; }
  try{
    const bmp = await createImageBitmap(file);
    const scale = Math.min(1, 192 / Math.max(bmp.width, bmp.height));
    const w = Math.max(1, Math.round(bmp.width*scale)), h = Math.max(1, Math.round(bmp.height*scale));
    const cv = document.createElement('canvas'); cv.width = w; cv.height = h;
    cv.getContext('2d').drawImage(bmp, 0, 0, w, h);
    localStorage.setItem('xm.avatar', cv.toDataURL('image/jpeg', 0.85));
    applyAvatar();
    renderStatus(window.__st, true);
  }catch(e){ if(window.toast) toast('这张图读不出来，换一张试试'); }
};

const $ = s => document.querySelector(s);
const log = $('#log'), input = $('#input'), send = $('#send');
let busy = false;
let lastRenderSig = '';

function esc(t){ return String(t||'').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#x27;'}[c])); }
function addRow(who, text){
  const me = who === 'me';
  const row = document.createElement('div');
  row.className = 'row' + (me ? ' me' : '');
  row.innerHTML = `<div class="bubble">${esc(text)}</div><div class="meta"></div>`;
  log.appendChild(row);
  log.scrollTop = log.scrollHeight;
  return row.querySelector('.meta');
}
function chip(meta, text, cls){
  const c = document.createElement('span');
  c.className = 'chip' + (cls ? ' ' + cls : '');
  c.textContent = text;
  meta.appendChild(c);
}
let toastTimer;
function toast(msg){
  let t = document.getElementById('toast');
  if(!t){ t = document.createElement('div'); t.id = 'toast'; t.setAttribute('role','status'); document.body.appendChild(t); }
  t.textContent = msg;
  t.classList.add('on');
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => t.classList.remove('on'), 2600);
}

/* ---------- 抽屉与页面路由 ---------- */
const drawer = $('#drawer');
/* 页面栈：与 history 同步，供侧滑返回判断"上一页是谁" */
const NAV = { stack: [] };

function go(p, opts){
  opts = opts || {};
  const cur = window.__curPage;
  localStorage.setItem('xm.page', p);
  window.__curPage = p;
  document.querySelectorAll('.page').forEach(s => s.classList.toggle('on', s.id === 'page-' + p));
  document.querySelectorAll('.navitem').forEach(b => b.classList.toggle('on', b.dataset.page === p));
  /* 历史：用户点导航才入栈；popstate / 侧滑提交是"回退"，只对齐栈，不再压新记录 */
  if(opts.initial){
    NAV.stack = [p];
    try{ history.replaceState({page:p}, '', '#/' + p); }catch(_){}
  }else if(opts.fromHistory){
    const i = NAV.stack.lastIndexOf(p);
    if(i >= 0) NAV.stack.length = i + 1;
    else NAV.stack.push(p);
  }else if(p !== cur){
    NAV.stack.push(p);
    try{ history.pushState({page:p}, '', '#/' + p); }catch(_){}
  }
  closeDrawer();
  if(p === 'memory'){ requestAnimationFrame(() => initStarMap()); }
  if(p === 'heartbeat'){ requestAnimationFrame(() => initDualPulse()); }
  if(p === 'assessment'){ requestAnimationFrame(() => window.initAssessmentPage && initAssessmentPage()); }
  if(p === 'setup'){ requestAnimationFrame(() => { if(window.HeciNative && !document.getElementById('native-node-card')){ renderStatus(window.__st || {}, true); } window.__syncNativeNodeUi && window.__syncNativeNodeUi(); }); }
  /* 系统 · 脉络页：进入即拉聚合接口，并启动页面级 30s 轮询（不可见时只计时不动手） */
  if(p === 'system'){ requestAnimationFrame(() => { refreshSystem(); startSystemTimer(); }); }
}

/* 硬件返回键 / 浏览器后退：走同一条 go()，不重复压栈 */
window.addEventListener('popstate', e => {
  const fromHash = (location.hash || '').replace(/^#\/?/, '');
  const p = (e.state && e.state.page) || fromHash || 'chat';
  if(p === window.__curPage) return;      // 侧滑提交后我们自己压的 back()，忽略
  go(p, {fromHistory:true});
});
function openDrawer(){
  drawer.classList.add('open');
  document.body.classList.add('rail-open');
  document.getElementById('menu').setAttribute('aria-expanded', 'true');
}
function closeDrawer(){
  drawer.classList.remove('open');
  document.body.classList.remove('rail-open');
  document.getElementById('menu').setAttribute('aria-expanded', 'false');
}
document.getElementById('menu').onclick = openDrawer;
document.getElementById('scrim').onclick = closeDrawer;
document.addEventListener('keydown', e => {
  if(e.key === 'Escape' && document.body.classList.contains('rail-open')) closeDrawer();
});
document.addEventListener('click', e => {
  const b = e.target.closest('.navitem');
  if(!b) return;
  if(b.dataset.page){ go(b.dataset.page); }
});
window.__syncNativeNodeUi = function(){
  if(!window.HeciNative) return;
  try{
    const info = JSON.parse(HeciNative.getNodeInfoJson ? HeciNative.getNodeInfoJson() : '{}');
    const sub = document.getElementById('subtitle');
    const dot = document.getElementById('status-dot');
    if(sub && info.short_label) sub.textContent = info.short_label;
    if(dot){
      dot.classList.toggle('off', !info.online && info.node !== 'offline');
    }
    const card = document.getElementById('native-node-card');
    if(card && window.renderNativeNodeCard) window.renderNativeNodeCard(card, info);
  }catch(_){}
};
window.__syncNativeNodeUi();

/* ---------- 侧滑返回（2026-11-21） ----------
   左边缘起手 → 当前页跟手右移、上一页以 1/3 视差在下方露出 →
   松手按「位移 >34% 屏宽 或 甩速 >0.45px/ms」判定提交。
   提交后同步 history（让 Android 硬件返回键与手势走同一套栈）。
   规范：只动 transform；1:1 跟手；可中断；reduced-motion 下直接切页不做动画。 */
(function(){
  const EDGE = 28;          // 左边缘触发区
  const COMMIT_X = 0.34;    // 位移阈值（占屏宽比例）
  const COMMIT_V = 0.45;    // 甩动速度阈值 px/ms
  const PARALLAX = 0.3;     // 底层页面跟手比例
  let g = null;
  let d = null;             // 抽屉拖动状态（抽屉开着时，边缘手势优先关抽屉）

  const pageEl = n => document.getElementById('page-' + n);
  const reduced = () => window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  function prevName(){
    const i = NAV.stack.lastIndexOf(window.__curPage);
    return i > 0 ? NAV.stack[i - 1] : null;
  }
  function blocked(target){
    if(document.body.classList.contains('rail-open')) return true;      // 抽屉开着，边缘手势让给抽屉
    if(target.closest('input, textarea, select, canvas, [data-no-swipe]')) return true;
    for(let el = target, i = 0; el && i < 8; el = el.parentElement, i++){
      const st = getComputedStyle(el);
      if((st.overflowX === 'auto' || st.overflowX === 'scroll') && el.scrollWidth > el.clientWidth + 4) return true;
    }
    return false;
  }

  function reset(){
    const s = g; g = null;
    s.cur.classList.remove('is-drag');
    s.cur.style.transition = '';
    s.cur.style.transform = '';
    s.prv.style.cssText = s.orig;
    s.prv.classList.remove('is-under');
    return s;
  }

  document.addEventListener('touchstart', e => {
    if(g || e.touches.length !== 1) return;
    /* 抽屉开着：向左拖 = 关抽屉。不接管的话，浏览器会把它当成自己的"后退手势"，
       直接把整个页面导航走（实测会跳到 about:blank）。 */
    if(document.body.classList.contains('rail-open')){
      const t0 = e.touches[0];
      d = { x0: t0.clientX, y0: t0.clientY, dx: 0, on: false };
      return;
    }
    if(window.__curPage === 'chat') return;
    const t = e.touches[0];
    if(t.clientX > EDGE || blocked(e.target)) return;
    const pn = prevName(); if(!pn) return;
    const cur = pageEl(window.__curPage), prv = pageEl(pn);
    if(!cur || !prv) return;
    g = { cur, prv, pn, orig: prv.style.cssText, w: cur.getBoundingClientRect().width,
          x0: t.clientX, y0: t.clientY, dx: 0, t: performance.now(), v: 0, moved: false };
  }, {passive:true});

  document.addEventListener('touchmove', e => {
    /* ---- 抽屉跟手 ---- */
    if(d){
      const t = e.touches[0], dx = t.clientX - d.x0, dy = t.clientY - d.y0;
      if(!d.on){
        if(Math.abs(dx) < 8 || Math.abs(dx) <= Math.abs(dy)) return;
        /* 只要判定是横向，就自己接管：哪怕向右拖，也不能让浏览器把它当后退手势 */
        d.on = true;
        drawer.style.transition = 'none';
      }
      d.dx = Math.min(0, dx);                  // 向右拖不把抽屉拖出屏幕
      drawer.style.transform = 'translate3d(' + d.dx + 'px,0,0)';
      e.preventDefault();
      return;
    }
    if(!g) return;
    const t = e.touches[0];
    const dx = t.clientX - g.x0, dy = t.clientY - g.y0;
    if(!g.moved){
      if(Math.abs(dy) > 8 && Math.abs(dy) > Math.abs(dx)){ g = null; return; }   // 纵向滚动，不抢
      if(dx < -6){ g = null; return; }                                           // 只认向右
      if(dx < 6) return;
      const r = g.cur.getBoundingClientRect();
      g.w = r.width;
      g.prv.style.left = r.left + 'px'; g.prv.style.top = r.top + 'px';
      g.prv.style.width = r.width + 'px'; g.prv.style.height = r.height + 'px';
      g.prv.classList.add('on', 'is-under');
      g.prv.style.transform = 'translate3d(' + (-PARALLAX * g.w) + 'px,0,0)';
      g.cur.classList.add('is-drag');
      g.moved = true;
    }
    const now = performance.now();
    g.v = (dx - g.dx) / Math.max(1, now - g.t);
    g.dx = dx; g.t = now;
    g.cur.style.transform = 'translate3d(' + Math.max(0, dx) + 'px,0,0)';
    g.prv.style.transform = 'translate3d(' + (-PARALLAX * g.w + Math.max(0, dx) * PARALLAX) + 'px,0,0)';
    e.preventDefault();
  }, {passive:false});

  function settle(commit){
    if(!g) return;
    if(!g.moved){ g = null; return; }
    if(!commit){
      const s = g;
      const ease = 'transform .22s cubic-bezier(.23,1,.32,1)';
      s.cur.style.transition = ease; s.cur.style.transform = 'translate3d(0,0,0)';
      s.prv.style.transition = ease; s.prv.style.transform = 'translate3d(' + (-PARALLAX * s.w) + 'px,0,0)';
      setTimeout(() => { if(g === s){ const t = reset(); t.prv.classList.remove('on'); t.prv.style.transition = ''; } }, 230);
      return;
    }
    const s = g;
    if(reduced()){
      const pn = reset().pn;
      go(pn, {fromHistory:true});
      try{ history.back(); }catch(_){}
      return;
    }
    const ease = 'transform .26s cubic-bezier(.32,.72,0,1)';
    s.cur.style.transition = ease; s.cur.style.transform = 'translate3d(100%,0,0)';
    s.prv.style.transition = ease; s.prv.style.transform = 'translate3d(0,0,0)';
    setTimeout(() => {
      if(g !== s) return;
      const pn = s.pn;
      g = null;
      go(pn, {fromHistory:true});          // go 会把 .on 交给上一页
      s.cur.classList.remove('is-drag');
      s.cur.style.transition = ''; s.cur.style.transform = '';
      s.prv.classList.remove('is-under');   // 必须摘掉：否则上一页永远是 fixed + pointer-events:none
      s.prv.style.cssText = s.orig;        // 交回普通流式布局（.on 保留）
      try{ history.back(); }catch(_){}
    }, 265);
  }

  document.addEventListener('touchend', () => {
    /* ---- 抽屉：拖过 60px 判关 ---- */
    if(d){
      const s = d; d = null;
      drawer.style.transition = '';
      if(s.on && s.dx < -60){
        drawer.style.transform = 'translate3d(-330px,0,0)';
        setTimeout(() => { drawer.style.transform = ''; closeDrawer(); }, 300);
      }else{
        drawer.style.transform = '';          // 回弹到 0（.open 自带过渡）
      }
      return;
    }
    if(!g) return;
    const commit = g.moved && (g.dx > g.w * COMMIT_X || g.v > COMMIT_V);
    settle(commit);
  });
  document.addEventListener('touchcancel', () => {
    if(d){ d = null; drawer.style.transition = ''; drawer.style.transform = ''; return; }
    if(!g) return;
    const s = reset();
    s.prv.classList.remove('on');
    s.prv.style.transition = '';
  });
})();

/* ---------- 设置：API Key ---------- */
let ENV = { configured:false, tail:'', base_url:'', model:'' };

function renderKeyCard(){
  const on = ENV.configured;
  let h = `<div class="card"><h2>API Key<span class="n">${on ? '已配置' : '未配置'}</span></h2>`;
  if(on){
    h += `<div class="muted">当前：<b>····${esc(ENV.tail)}</b>${ENV.model ? ' · ' + esc(ENV.model) : ''}</div>`;
  } else {
    h += `<div class="muted" style="color:var(--err)">还没有填 Key，聊天会失败。</div>`;
  }
  h += `<div class="keybox">
      <input id="k-key" type="password" aria-label="API Key" placeholder="${on ? '要换 Key 就填新的' : '粘贴你的 API Key（sk- 开头）'}" autocomplete="off">
      <input id="k-url" aria-label="接口地址" placeholder="接口地址（留空 = ${esc(ENV.base_url || 'https://api.deepseek.com')}）" value="" autocomplete="off">
      <input id="k-model" aria-label="模型名称" placeholder="模型（留空 = ${esc(ENV.model || 'deepseek-chat')}）" value="" autocomplete="off">
      <div class="btnrow">
        <button id="k-save">保存</button>
        <button id="k-test" class="ghost">测试连接</button>
      </div>
      <div id="k-msg" class="keymsg info" aria-live="polite">保存在本机 <code>.env</code>（明文）。<b>不要把这个文件发给别人。</b></div>
    </div>
    <div class="muted" style="margin-top:8px">「测试连接」会发一次极小的请求，花一点钱。</div>
    </div>`;
  return h;
}
function keyMsg(text, cls){
  const el = document.getElementById('k-msg');
  if(!el) return;
  el.className = 'keymsg ' + (cls || 'info');
  el.innerHTML = text;
}
async function loadEnv(){
  try{
    const r = await fetch('/api/env');
    const d = await r.json();
    if(d.ok){ ENV = d.env || ENV; }
  }catch(e){}
}
async function saveKey(){
  const key = (document.getElementById('k-key').value || '').trim();
  const url = (document.getElementById('k-url').value || '').trim();
  const model = (document.getElementById('k-model').value || '').trim();
  const updates = {};
  if(key) updates.LLM_API_KEY = key;
  if(url) updates.LLM_BASE_URL = url;
  if(model) updates.LLM_MODEL = model;
  if(!Object.keys(updates).length){ keyMsg('什么都没填，要改哪一项就填哪一项。', 'bad'); return; }
  const btn = document.getElementById('k-save');
  btn.disabled = true; keyMsg('保存中…', 'info');
  try{
    const r = await fetch('/api/env', {
      method:'POST', headers:{'Content-Type':'application/json','X-Xiaoman-Request':'1'},
      body: JSON.stringify({updates})
    });
    const d = await r.json();
    if(!d.ok){ keyMsg('保存失败：' + esc(d.error || '未知错误'), 'bad'); return; }
    ENV = d.env || ENV;
    document.getElementById('k-key').value = '';
    document.getElementById('k-url').value = '';
    document.getElementById('k-model').value = '';
    let msg = '已保存：' + esc((d.saved||[]).join('、')) + '。';
    if(ENV.tail) msg += ` 当前 Key：····${esc(ENV.tail)}`;
    if((d.errors||[]).length) msg += '<br>部分未保存：' + esc(d.errors.join('；'));
    if(key && !/^sk-/.test(key)) msg += '<br><span style="color:var(--warn)">它不像 sk- 开头的 Key，聊天失败的话先检查它。</span>';
    keyMsg(msg, 'ok');
    await refreshStatus(true);
  }catch(e){
    keyMsg('连不上后端：' + esc(e.message), 'bad');
  }finally{ btn.disabled = false; }
}
async function testKey(){
  const key = (document.getElementById('k-key').value || '').trim();
  const btn = document.getElementById('k-test');
  btn.disabled = true;
  keyMsg('正在测……<b>这会花一点点钱</b>（一次极小的请求）。', 'info');
  try{
    const r = await fetch('/api/env/test', {
      method:'POST', headers:{'Content-Type':'application/json','X-Xiaoman-Request':'1'},
      body: JSON.stringify(key ? {key} : {})
    });
    const d = await r.json();
    if(d.ok){
      keyMsg(`连上了。模型 <b>${esc(d.model||'')}</b>，用了 ${d.latency_ms ?? '?'} ms，它回了「${esc(d.reply||'')}」。`, 'ok');
    } else { keyMsg('没连上：' + esc(d.error || '未知错误'), 'bad'); }
  }catch(e){
    keyMsg('连不上后端：' + esc(e.message), 'bad');
  }finally{ btn.disabled = false; }
}

/* =========================================================
   可视化引擎 1：Apple Fitness 风格【同心共生环】
   ========================================================= */
let activeRingIdx = -1;
function buildConcentricRings(rel){
  const dims = [
    { key:'trust',       name:'信任', desc:'深度托付', val: Number(rel.trust ?? 0),       r:88, c1:'#0ea5a0', c2:'#34d3bf' },
    { key:'closeness',   name:'亲近', desc:'情感距离', val: Number(rel.closeness ?? 0),   r:69, c1:'#f26d85', c2:'#f9a8b8' },
    { key:'familiarity', name:'熟悉', desc:'语境默契', val: Number(rel.familiarity ?? 0), r:50, c1:'#8b7cf6', c2:'#b3a7fb' },
    { key:'boundaries',  name:'稳固', desc:'边界共识', val: Number(rel.boundaries ?? 0),  r:31, c1:'#f6b73d', c2:'#fcd34d' }
  ];
  window.__ringDims = dims;
  window.__ringStage = rel.stage || '初识';
  const avgPct = Math.round(dims.reduce((s,d)=>s + Math.min(1, d.val/5), 0) / dims.length * 100);
  window.__ringAvg = avgPct;

  const defs = dims.map((d,i) => `
    <linearGradient id="rg${i}" x1="0%" y1="0%" x2="100%" y2="100%">
      <stop offset="0%" stop-color="${d.c1}"/><stop offset="100%" stop-color="${d.c2}"/>
    </linearGradient>`).join('');

  const tracks = dims.map((d,i) => `<circle class="ring-track" cx="110" cy="110" r="${d.r}" stroke="${d.c1}"/>`).join('');
  const fills = dims.map((d,i) => {
    const circ = 2 * Math.PI * d.r;
    const pct = Math.max(0.04, Math.min(1, d.val / 5));
    const offset = circ * (1 - pct);
    return `<circle class="ring-fill" data-ri="${i}" cx="110" cy="110" r="${d.r}" stroke="url(#rg${i})"
      stroke-dasharray="${circ.toFixed(1)}" stroke-dashoffset="${offset.toFixed(1)}"
      onclick="focusRing(${i})" />`;
  }).join('');

  const conflictVal = Number(rel.conflict ?? 0);
  const legend = dims.map((d,i) => `
    <button class="r-row" data-ri="${i}" onclick="focusRing(${i})">
      <span class="r-dot" style="background:linear-gradient(135deg,${d.c1},${d.c2})"></span>
      <span class="r-name">${d.name}</span>
      <span class="r-desc">${d.desc}</span>
      <span class="r-val">${d.val.toFixed(1)} <span style="font-weight:500;color:var(--dim-2);font-size:11px">/ 5</span></span>
    </button>`).join('') + `
    <div style="display:flex;align-items:center;justify-content:space-between;padding:6px 12px;font-size:12px;color:var(--dim)">
      <span>摩擦指数 · 越低越平稳</span>
      <b style="color:${conflictVal>=3?'var(--warn)':'var(--ink)'};font-variant-numeric:tabular-nums">${conflictVal.toFixed(1)} / 5</b>
    </div>`;

  return `
    <div class="rings-layout">
      <div class="rings-stage">
        <svg class="rings-svg" viewBox="0 0 220 220" role="img" aria-label="共生同心环">${defs ? '<defs>'+defs+'</defs>' : ''}${tracks}${fills}</svg>
        <div class="rings-center" id="ring-center">
          <b>${avgPct}%</b>
          <span>${esc(rel.stage||'初识')} · 共振度</span>
        </div>
      </div>
      <div class="rings-legend">${legend}</div>
    </div>`;
}

function focusRing(i){
  const dims = window.__ringDims || [];
  if(activeRingIdx === i){
    activeRingIdx = -1;
  } else {
    activeRingIdx = i;
  }
  document.querySelectorAll('.r-row').forEach(el => el.classList.toggle('active', Number(el.dataset.ri) === activeRingIdx));
  document.querySelectorAll('.ring-fill').forEach(el => {
    const ri = Number(el.dataset.ri);
    el.classList.toggle('hi', ri === activeRingIdx);
    el.style.opacity = (activeRingIdx === -1 || ri === activeRingIdx) ? '1' : '0.32';
  });
  const center = document.getElementById('ring-center');
  if(!center) return;
  if(activeRingIdx === -1){
    center.innerHTML = `<b>${window.__ringAvg ?? 0}%</b><span>${esc(window.__ringStage||'初识')} · 共振度</span>`;
  } else {
    const d = dims[activeRingIdx];
    center.innerHTML = `<b style="color:${d.c1}">${Math.round(Math.min(1,d.val/5)*100)}%</b><span>${d.name} · ${d.val.toFixed(1)}/5</span>`;
  }
}

/* =========================================================
   可视化引擎 2：【情感极光场】 + Apple Health 贝塞尔曲线
   ========================================================= */
function auroraPalette(valence){
  if(valence >= 0.2) return { cls:'', c1:'#0866ff', c2:'#38bdf8', c3:'#34d399' };
  if(valence <= -0.2) return { cls:'mood-low', c1:'#4f46e5', c2:'#8b5cf6', c3:'#ec4899' };
  return { cls:'mood-calm', c1:'#0866ff', c2:'#60a5fa', c3:'#818cf8' };
}

function shiftAurora(c1, c2, name, btn){
  const stage = document.getElementById('aurora-stage');
  if(!stage) return;
  stage.style.setProperty('--au-1', c1);
  stage.style.setProperty('--au-2', c2);
  document.querySelectorAll('.au-btn').forEach(b => b.classList.toggle('on', b === btn));
  const tag = document.getElementById('aurora-mode-tag');
  if(tag) tag.textContent = '共鸣切面 · ' + name;
}

function emoCurve(days){
  if(!days.length) return '';
  const W=320, H=114, top=14, bot=94;
  const x = i => days.length === 1 ? W/2 : 12 + i*(W-24)/(days.length-1);
  const y = v => top + (1-(Math.max(-1,Math.min(1,v))+1)/2)*(bot-top);
  const pts = days.map((p,i) => [x(i), y(p.v)]);

  let dPath = `M ${pts[0][0].toFixed(1)},${pts[0][1].toFixed(1)}`;
  for(let i=0; i<pts.length-1; i++){
    const [x0,y0] = pts[i], [x1,y1] = pts[i+1];
    const cx = ((x0 + x1) / 2).toFixed(1);
    dPath += ` C ${cx},${y0.toFixed(1)} ${cx},${y1.toFixed(1)} ${x1.toFixed(1)},${y1.toFixed(1)}`;
  }
  const areaPath = `${dPath} L ${pts[pts.length-1][0].toFixed(1)},${bot} L ${pts[0][0].toFixed(1)},${bot} Z`;
  const zeroY = ((top + bot) / 2).toFixed(1);
  const dots = pts.map(([px,py]) => `<circle cx="${px.toFixed(1)}" cy="${py.toFixed(1)}" r="3.2" fill="#ffffff" stroke="#0866ff" stroke-width="2"/>`).join('');
  const mid = Math.floor((days.length-1)/2);
  let labels = `<text x="12" y="${H-2}" font-size="10" fill="#8a8d91">${esc(days[0].d)}</text>`;
  if(days.length > 2) labels += `<text x="${x(mid).toFixed(1)}" y="${H-2}" text-anchor="middle" font-size="10" fill="#8a8d91">${esc(days[mid].d)}</text>`;
  if(days.length > 1) labels += `<text x="${W-12}" y="${H-2}" text-anchor="end" font-size="10" fill="#8a8d91">${esc(days[days.length-1].d)}</text>`;

  return `<svg class="emocurve" viewBox="0 0 ${W} ${H}" role="img" aria-label="近${days.length}天情绪走向">
    <defs>
      <linearGradient id="emoGrad" x1="0" y1="0" x2="0" y2="1">
        <stop offset="0%" stop-color="#0866ff" stop-opacity="0.18"/>
        <stop offset="100%" stop-color="#0866ff" stop-opacity="0.0"/>
      </linearGradient>
    </defs>
    <line x1="12" y1="${zeroY}" x2="${W-12}" y2="${zeroY}" stroke="#e2e6ef" stroke-width="1" stroke-dasharray="3 3"/>
    <path d="${areaPath}" fill="url(#emoGrad)"/>
    <path d="${dPath}" fill="none" stroke="#0866ff" stroke-width="2.2" stroke-linecap="round"/>
    ${dots}${labels}
  </svg>`;
}

/* =========================================================
   可视化引擎 3：原生 Canvas【记忆漂移星图】
   ========================================================= */
let starRAF = null;
let starNodes = [];
let starSelected = 0;
let starSeed = 1;

function buildStarData(st){
  const explicit = (st && st.memories) || [];
  const rawItems = ((st && st.memory) || {}).items || [];
  const out = [];
  explicit.forEach((m, idx) => {
    const wMatch = String(m.weight || '0.85').match(/[\d.]+/);
    const w = wMatch ? Math.min(1, Math.max(0.35, parseFloat(wMatch[0]))) : 0.85;
    out.push({
      kind: 'drift',
      id: m.id || ('MEM-' + String(idx+1).padStart(3,'0')),
      cat: m.cat || '漂移锚点',
      weight: w,
      weightLabel: m.weight || ('权重 ' + w.toFixed(2)),
      angle: m.angle || (11.5 + (idx * 7.3) % 24).toFixed(1) + '°',
      origin: m.origin || '',
      drifted: m.drifted || '',
      driftedSafeHtml: !!m.drifted_html
    });
  });
  rawItems.forEach((it, idx) => {
    if(out.length >= 16) return;
    const w = Math.max(0.42, 0.92 - idx * 0.045);
    out.push({
      kind: 'core',
      id: 'MEM-' + String(out.length + 1).padStart(3, '0'),
      cat: it.cat || '长期记忆',
      weight: w,
      weightLabel: '留存 ' + Math.round(w * 100) + '%',
      angle: (8.2 + (idx * 5.7) % 19).toFixed(1) + '°',
      origin: '对话沉淀 · ' + (it.cat || '日常语境'),
      drifted: it.text || '',
      driftedSafeHtml: false
    });
  });
  return out;
}

function updateStarInspector(){
  const box = document.getElementById('star-inspector');
  if(!box || !starNodes.length) return;
  const n = starNodes[starSelected] || starNodes[0];
  const driftedContent = n.driftedSafeHtml ? n.drifted : esc(n.drifted);
  box.innerHTML = `
    <div class="star-insp-head">
      <span class="star-insp-id">${esc(n.id)}</span>
      <span class="tag on">${esc(n.cat)}</span>
      <span class="drift-badge">偏转角 ${esc(n.angle)} · ${esc(n.weightLabel)}</span>
    </div>
    <div class="drift-compare">
      <div class="drift-box"><div class="drift-box-title">原始输入锚点 (Origin)</div>${esc(n.origin)}</div>
      <div class="drift-arrow">→</div>
      <div class="drift-box after"><div class="drift-box-title">演化漂移态 (Drifted)</div>${driftedContent}</div>
    </div>`;
}

function rearrangeStarMap(){
  starSeed += 1;
  starNodes.forEach((n, i) => {
    const a = (i / Math.max(1, starNodes.length)) * Math.PI * 2 + starSeed * 1.15;
    const r = 0.22 + ((i * 37 + starSeed * 19) % 100) / 100 * 0.22;
    n.tx = 0.5 + Math.cos(a) * r * 1.35;
    n.ty = 0.5 + Math.sin(a) * r * 0.85;
  });
  toast('已触发记忆突触演化重排');
}

function initStarMap(){
  if(starRAF){ cancelAnimationFrame(starRAF); starRAF = null; }
  const cv = document.getElementById('star-canvas');
  if(!cv) return;
  const rect = cv.parentElement.getBoundingClientRect();
  if(rect.width < 10 || rect.height < 10) return;

  const dpr = Math.min(window.devicePixelRatio || 1, 2);
  cv.width = Math.round(rect.width * dpr);
  cv.height = Math.round(rect.height * dpr);
  const ctx = cv.getContext('2d');
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);

  const W = rect.width, H = rect.height;
  const data = buildStarData(window.__st);
  if(starSelected >= data.length) starSelected = 0;

  starNodes = data.map((d, i) => {
    const baseAngle = (i / Math.max(1, data.length)) * Math.PI * 2 + 0.55;
    const radius = 0.2 + (i % 3) * 0.095;
    const ox = 0.5 + Math.cos(baseAngle - 0.24) * (radius * 0.72) * 1.3;
    const oy = 0.5 + Math.sin(baseAngle - 0.24) * (radius * 0.72) * 0.85;
    const x = 0.5 + Math.cos(baseAngle) * radius * 1.35;
    const y = 0.5 + Math.sin(baseAngle) * radius * 0.85;
    return { ...d, ox, oy, x, y, tx:x, ty:y, phase: i * 0.9 };
  });

  updateStarInspector();

  const reduced = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;

  function pickNode(clientX, clientY){
    const r = cv.getBoundingClientRect();
    const px = clientX - r.left, py = clientY - r.top;
    let best = -1, bestDist = 30;
    starNodes.forEach((n, i) => {
      const dx = n.x * W - px, dy = n.y * H - py;
      const dist = Math.hypot(dx, dy);
      if(dist < bestDist){ bestDist = dist; best = i; }
    });
    if(best !== -1){
      starSelected = best;
      updateStarInspector();
      if(reduced) draw(0);
    }
  }
  cv.onclick = e => pickNode(e.clientX, e.clientY);

  function draw(t){
    ctx.clearRect(0, 0, W, H);
    const cx = W * 0.5, cy = H * 0.5;

    // 空间轨道参考环
    [0.18, 0.31, 0.44].forEach(k => {
      ctx.beginPath();
      ctx.ellipse(cx, cy, W * k * 0.88, H * k * 0.92, 0, 0, Math.PI * 2);
      ctx.strokeStyle = 'rgba(29, 34, 48, 0.09)';
      ctx.lineWidth = 1;
      ctx.stroke();
    });

    // 平滑趋近目标位置 + 呼吸微漂移
    starNodes.forEach(n => {
      n.x += (n.tx - n.x) * 0.08;
      n.y += (n.ty - n.y) * 0.08;
    });

    // 突触连线
    for(let i=0; i<starNodes.length; i++){
      for(let j=i+1; j<starNodes.length; j++){
        const a = starNodes[i], b = starNodes[j];
        const dist = Math.hypot((a.x-b.x)*W, (a.y-b.y)*H);
        if(dist < Math.min(W, H) * 0.44){
          const alpha = (1 - dist / (Math.min(W, H) * 0.44)) * 0.24;
          ctx.beginPath();
          ctx.moveTo(a.x * W, a.y * H);
          ctx.lineTo(b.x * W, b.y * H);
          ctx.strokeStyle = (i===starSelected || j===starSelected)
            ? `rgba(20, 184, 166, ${Math.min(0.75, alpha * 2.4)})`
            : `rgba(139, 124, 246, ${alpha * 0.9})`;
          ctx.lineWidth = (i===starSelected || j===starSelected) ? 1.4 : 0.9;
          ctx.stroke();
        }
      }
    }

    // 选中节点的原始锚点 -> 当前漂移向量轨迹
    if(starNodes[starSelected]){
      const s = starNodes[starSelected];
      ctx.save();
      ctx.setLineDash([4, 4]);
      ctx.beginPath();
      ctx.moveTo(s.ox * W, s.oy * H);
      ctx.lineTo(s.x * W, s.y * H);
      ctx.strokeStyle = 'rgba(139, 124, 246, 0.72)';
      ctx.lineWidth = 1.4;
      ctx.stroke();
      ctx.restore();
      ctx.beginPath();
      ctx.arc(s.ox * W, s.oy * H, 3.2, 0, Math.PI * 2);
      ctx.fillStyle = 'rgba(29, 34, 48, 0.35)';
      ctx.fill();
    }

    // 绘制记忆星辰节点
    starNodes.forEach((n, i) => {
      const floatY = reduced ? 0 : Math.sin(t * 0.0014 + n.phase) * 2.6;
      const nx = n.x * W, ny = n.y * H + floatY;
      const isSel = i === starSelected;
      const baseR = 4.2 + n.weight * 3.8;

      // 发光光晕
      const col = n.kind === 'drift' ? '139, 124, 246' : '20, 184, 166';
      const g = ctx.createRadialGradient(nx, ny, 0, nx, ny, isSel ? baseR * 3.6 : baseR * 2.2);
      g.addColorStop(0, isSel ? 'rgba(20, 184, 166, 0.5)' : `rgba(${col}, 0.34)`);
      g.addColorStop(1, `rgba(${col}, 0)`);
      ctx.beginPath();
      ctx.arc(nx, ny, isSel ? baseR * 3.6 : baseR * 2.2, 0, Math.PI * 2);
      ctx.fillStyle = g;
      ctx.fill();

      // 节点核心
      ctx.beginPath();
      ctx.arc(nx, ny, isSel ? baseR + 1.2 : baseR, 0, Math.PI * 2);
      ctx.fillStyle = isSel ? '#ffffff' : (n.kind === 'drift' ? '#6d5bd8' : '#0c9b8a');
      ctx.fill();

      if(isSel){
        ctx.beginPath();
        ctx.arc(nx, ny, baseR + 5.5, 0, Math.PI * 2);
        ctx.strokeStyle = 'rgba(13, 148, 136, 0.6)';
        ctx.lineWidth = 1.2;
        ctx.stroke();
      }

      // 节点编号微标签
      ctx.font = '600 10px -apple-system, sans-serif';
      ctx.fillStyle = isSel ? 'rgba(29,34,48,0.92)' : 'rgba(29,34,48,0.45)';
      ctx.textAlign = 'center';
      ctx.fillText(n.id, nx, ny + baseR + 13);
    });

    if(!reduced) starRAF = requestAnimationFrame(draw);
  }
  draw(0);
}
window.addEventListener('resize', () => {
  if(document.getElementById('page-memory').classList.contains('on')) initStarMap();
  if(document.getElementById('page-heartbeat').classList.contains('on')) initDualPulse();
});

/* =========================================================
   可视化引擎 4：原生 Canvas【双通道实时双生心跳波形】
   ========================================================= */
let pulseRAF = null;
let pulseBoost = 0;       // 0 ~ 1 共振脉冲强度（触发时拉满并自然衰减）
let pulseSyncRate = 86;   // 实时双生同频度百分比

function triggerResonance(silent){
  pulseBoost = 1.0;
  const orb = document.getElementById('breath-orb');
  if(orb){
    orb.classList.add('ping');
    setTimeout(() => orb.classList.remove('ping'), 460);
  }
  if(!silent) toast('已发送共振脉冲 · 双生波形正在同频收敛');
}

function initDualPulse(){
  if(pulseRAF){ cancelAnimationFrame(pulseRAF); pulseRAF = null; }
  const cv = document.getElementById('pulse-canvas');
  if(!cv) return;
  const rect = cv.parentElement.getBoundingClientRect();
  if(rect.width < 10 || rect.height < 10) return;

  const dpr = Math.min(window.devicePixelRatio || 1, 2);
  cv.width = Math.round(rect.width * dpr);
  cv.height = Math.round(rect.height * dpr);
  const ctx = cv.getContext('2d');
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);

  const W = rect.width, H = rect.height;
  const midY = H * 0.5;
  const reduced = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;

  function ecgSpike(u){
    // 柔和心电 QRS 脉冲包络（u 为 0~1 相位）
    const p = ((u % 1) + 1) % 1;
    const g1 = Math.exp(-Math.pow((p - 0.36) / 0.022, 2)) * 1.0;
    const g2 = -Math.exp(-Math.pow((p - 0.395) / 0.016, 2)) * 0.45;
    const g3 = Math.exp(-Math.pow((p - 0.52) / 0.048, 2)) * 0.24;
    return g1 + g2 + g3;
  }

  function drawWave(t){
    ctx.clearRect(0, 0, W, H);

    // 缓慢衰减共振脉冲
    if(pulseBoost > 0.002) pulseBoost *= 0.984;
    else pulseBoost = 0;

    // 实时同步率 HUD 更新
    const targetSync = Math.round(86 + pulseBoost * 13);
    if(targetSync !== pulseSyncRate){
      pulseSyncRate = targetSync;
      const pill = document.getElementById('hb-sync-pill');
      if(pill) pill.textContent = `双生同频度 ${pulseSyncRate}%`;
    }

    // 极简水平参考基准线
    ctx.beginPath();
    ctx.moveTo(0, midY);
    ctx.lineTo(W, midY);
    ctx.strokeStyle = 'rgba(148, 185, 255, 0.14)';
    ctx.lineWidth = 1;
    ctx.setLineDash([3, 4]);
    ctx.stroke();
    ctx.setLineDash([]);

    const speed = t * 0.0011;
    // 相位差：平时偏移 0.18，触发共振脉冲时向 0 收敛实现同频重叠
    const phaseDiff = 0.18 * (1 - pulseBoost * 0.92);
    const ampA = (16 + pulseBoost * 11) * (H / 116);
    const ampB = (13 + pulseBoost * 13) * (H / 116);

    // 通道 B（你 · 交互节律：冰白/淡紫）
    ctx.save();
    ctx.beginPath();
    for(let x=0; x<=W; x+=2){
      const nx = x / W;
      const env = Math.sin(nx * Math.PI); // 两端柔和渐隐
      const wave = Math.sin(nx * Math.PI * 4 - speed * 2.1 + phaseDiff * Math.PI * 2) * 0.35
                 + ecgSpike(nx * 1.45 - speed * 0.34 + phaseDiff) * 0.95;
      const y = midY - wave * ampB * (0.28 + 0.72 * env);
      if(x === 0) ctx.moveTo(x, y); else ctx.lineTo(x, y);
    }
    ctx.strokeStyle = pulseBoost > 0.2 ? 'rgba(204, 251, 241, 0.92)' : 'rgba(45, 212, 191, 0.72)';
    ctx.lineWidth = 1.8 + pulseBoost * 0.7;
    ctx.lineCap = 'round';
    ctx.shadowColor = 'rgba(45, 212, 191, 0.45)';
    ctx.shadowBlur = 8 + pulseBoost * 8;
    ctx.stroke();
    ctx.restore();

    // 通道 A（鹤辞 · 自主节律：Meta 蓝 -> 天青发光波形）
    ctx.save();
    const grad = ctx.createLinearGradient(0, 0, W, 0);
    grad.addColorStop(0, '#f26d85');
    grad.addColorStop(0.5, '#f47f9a');
    grad.addColorStop(1, '#f9a8b8');
    ctx.beginPath();
    for(let x=0; x<=W; x+=2){
      const nx = x / W;
      const env = Math.sin(nx * Math.PI);
      const wave = Math.sin(nx * Math.PI * 4 - speed * 2.1) * 0.38
                 + ecgSpike(nx * 1.45 - speed * 0.34) * 1.05;
      const y = midY - wave * ampA * (0.28 + 0.72 * env);
      if(x === 0) ctx.moveTo(x, y); else ctx.lineTo(x, y);
    }
    ctx.strokeStyle = grad;
    ctx.lineWidth = 2.4 + pulseBoost * 0.8;
    ctx.lineCap = 'round';
    ctx.shadowColor = 'rgba(242, 109, 133, 0.6)';
    ctx.shadowBlur = 10 + pulseBoost * 10;
    ctx.stroke();
    ctx.restore();

    if(!reduced && document.getElementById('page-heartbeat').classList.contains('on')){
      pulseRAF = requestAnimationFrame(drawWave);
    }
  }
  drawWave(0);
}

function tile(v, label){ return `<div class="tile"><b>${v}</b><span>${label}</span></div>`; }

let selectedChipIdx = 0;
function selectChip(i, el){
  selectedChipIdx = i;
  document.querySelectorAll('.model-chip').forEach(c => c.classList.remove('selected'));
  if(el) el.classList.add('selected');
  const x = (((window.__st||{}).user_model||{}).items||[])[i];
  const d = document.getElementById('chip-detail');
  if(d && x){
    d.innerHTML = `<b style="color:var(--ink)">${esc(x.status==='confirmed'?'明确说过':'她的推断')}</b> · ${esc(x.note||'（这条还没有溯源记录）')}`;
  }
}

/* ---------- 状态全量渲染（带数据指纹防闪烁） ---------- */
function renderStatus(st, force){
  if(!st) return;
  window.__st = st;
  const sig = JSON.stringify(st) + '|' + ENV.configured + '|' + avatarSrc();
  if(!force && sig === lastRenderSig) return;
  lastRenderSig = sig;

  const P = { status:'', emotion:'', memory:'', heartbeat:'', setup:'' };

  /* ===== 1. 关系 · 同心环 ===== */
  const rel = st.relationship || {};
  if(!rel.error){
    const stages = ['初识','熟悉','信任','亲近','共生'];
    const cur = Math.max(0, stages.indexOf(rel.stage || '初识'));
    let c = `<div class="card"><h2>共生演化同心环<span class="n">${esc(rel.stage||'初识')}</span></h2>`;
    c += `<div class="stagepath">` + stages.map((s,i) =>
      `<div class="sp-node${i<=cur?' done':''}${i===cur?' now':''}"><i></i><span>${s}</span></div>`).join('') + `</div>`;
    c += buildConcentricRings(rel);
    c += `<div class="muted" style="margin-top:8px">互动事件 ${rel.total_events||0} 次`;
    if(rel.counter_mode) c += ` · <span style="color:var(--warn)">Counter Mode（连击保护）</span>`;
    c += `</div>`;
    const evs = rel.recent_events || [];
    if(evs.length){
      c += `<div class="evlist">` + evs.slice(0,3).map(e =>
        `<div class="ev"><span class="ev-d">${esc(e.date)}</span><span class="ev-t">${esc(e.type)}</span><span class="ev-m">${esc(e.note)}</span></div>`).join('') + `</div>`;
    }
    c += `</div>`;
    P.status += c;
  }

  const um = st.user_model || {};
  if(!um.error){
    const items = um.items || [];
    if(selectedChipIdx >= items.length) selectedChipIdx = 0;
    let c = `<div class="card"><h2>她眼中的你<span class="n">${um.active||0} 条</span></h2>`;
    if(!items.length) c += `<div class="muted">还没形成判断。说点关于你自己的事试试。</div>`;
    else {
      const first = items[selectedChipIdx] || items[0];
      c += `<div>` + items.map((x,i) =>
        `<button class="model-chip${i===selectedChipIdx?' selected':''}" onclick="selectChip(${i},this)">${esc(x.belief)}</button>`).join('') +
        `</div><div class="chip-detail" id="chip-detail"><b style="color:var(--ink)">${esc(first.status==='confirmed'?'明确说过':'她的推断')}</b> · ${esc(first.note||'（这条还没有溯源记录）')}</div>`;
    }
    if(um.superseded) c += `<div class="muted" style="margin-top:8px">另有 ${um.superseded} 条已被修正</div>`;
    c += `</div>`;
    P.status += c;
  }

  const pend = st.pending || [];
  if(pend.length){
    let c = `<div class="card"><h2>想说还没说<span class="n">${pend.length}</span></h2>`;
    pend.forEach(p => c += `<div class="note"><div class="note-msg">${esc(p.message)}</div><div class="muted">${esc(p.reason)}</div></div>`);
    c += `</div>`;
    P.status += c;
  }

  const s = st.stats || {};
  let sc = `<div class="card"><h2>累计数据</h2>`;
  if(s.error) sc += `<div class="muted">读取失败：${esc(s.error)}</div>`;
  else {
    sc += `<div class="tiles">`
        + tile(s.turns ?? 0, '对话轮数')
        + tile(s.versions ?? 0, '记忆版本')
        + tile((s.cost_yuan ?? 0).toFixed(2) + ' 元', '累计花费')
        + `</div>`;
  }
  sc += `</div>`;
  P.status += sc;

  /* ===== 2. 情感 · 极光场 ===== */
  const em = st.emotion || {};
  if(!em.error){
    const cur = em.current || {};
    const mix = em.mix || [];
    let c = `<div class="card"><h2>情感极光共鸣场<span class="n">${esc(cur.label||'待记录')}</span></h2>`;
    if(cur.label){
      const val = Number(cur.valence ?? 0);
      const pal = auroraPalette(val);
      c += `
        <div class="aurora-stage ${pal.cls}" id="aurora-stage" style="--au-1:${pal.c1};--au-2:${pal.c2};--au-3:${pal.c3}">
          <div class="aurora-blobs"><div class="a-blob b1"></div><div class="a-blob b2"></div><div class="a-blob b3"></div></div>
          <div class="aurora-top">
            <span class="aurora-pill">${val >= 0.2 ? '明快偏暖' : (val <= -0.2 ? '静谧沉思' : '平稳基线')}</span>
          </div>
          <div class="aurora-main">
            <div>
              <div class="aurora-val">${val>=0?'+':''}${val.toFixed(2)}</div>
              <div class="aurora-lbl">${esc(cur.label)}</div>
            </div>
            <div class="aurora-pills">
              ${mix.map((m,idx) => `<button class="au-btn${idx===0?' on':''}" onclick="shiftAurora('${esc(m.color||'#0866ff')}','${pal.c2}','${esc(m.name)}',this)">${esc(m.name)} ${m.pct}%</button>`).join('')}
            </div>
          </div>
        </div>
        <div class="gauge-track"><i style="left:${((val+1)/2*100).toFixed(1)}%"></i></div>
        <div class="gauge-lbls"><span>沉郁 -1.0</span><span>平稳 0.0</span><span>明快 +1.0</span></div>`;
    } else {
      c += `
        <div class="aurora-stage mood-empty">
          <div class="aurora-blobs"><div class="a-blob b1" style="--au-1:#3b82f6"></div><div class="a-blob b2" style="--au-2:#64748b"></div></div>
          <div class="aurora-top"><span class="aurora-pill">待机</span></div>
          <div class="aurora-main"><div><div class="aurora-lbl">还没有情绪记录</div><div class="aurora-sub">聊几句就会有</div></div></div>
        </div>`;
    }
    c += emoCurve(em.days||[]);
    if(mix.length){
      c += `<div class="mixbar">` + mix.map(m=>`<i style="width:${m.pct}%;background:${m.color}"></i>`).join('') + `</div>`;
      c += `<div class="mixlbl">` + mix.map(m=>`<span><i style="background:${m.color}"></i>${esc(m.name)} ${m.pct}%</span>`).join('') + `</div>`;
    }
    c += `</div>`;
    P.emotion += c;
  }

  /* ===== 3. 记忆 · 漂移星图 ===== */
  const starData = buildStarData(st);
  P.memory += `<div class="card">
    <h2>突触漂移星图<span class="n">${starData.length} 个星辰锚点</span></h2>
    <div class="starmap-wrap">
      <div class="star-hud-top">
        <span class="star-title-pill"><i class="lg-dot" style="background:#0c9b8a"></i>核心 <i class="lg-dot" style="background:#6d5bd8;margin-left:8px"></i>漂移 <i class="lg-dot" style="background:#c9cfdd;margin-left:8px"></i>向量</span>
        ${starData.length ? `<button class="star-action" onclick="rearrangeStarMap()">演化重排</button>` : ''}
      </div>
      <canvas id="star-canvas"></canvas>
      ${starData.length ? ''
        : `<div class="star-empty-overlay">还没有记忆节点<br><span style="font-size:11.5px;opacity:.7;margin-top:4px">聊够几轮后，星图会自动点亮</span></div>`}
    </div>
    ${starData.length ? `<div class="star-inspector" id="star-inspector"></div>` : ''}
  </div>`;

  const mem = st.memory || {};
  let mc = `<div class="card"><h2>她记着的事<span class="n">${mem.count ?? 0} 条</span></h2>`;
  if(mem.error){ mc += `<div class="muted">读取失败：${esc(mem.error)}</div>`; }
  else if(!mem.count){ mc += `<div class="muted">还没有记忆版本。聊够之后会自动整理生成。</div>`; }
  else {
    const vs = mem.versions || [];
    if(vs.length){
      const shown = vs.length > 6 ? [vs[0], '…', ...vs.slice(-4)] : vs;
      mc += `<div class="verchain">` + shown.map((v,i,arr) =>
        `<span class="vnode${i===arr.length-1 && vs.length>1 ? ' now':''}">${esc(v)}</span>`).join('') + `</div>`;
    }
    const cats = mem.categories || [];
    if(cats.length){
      const total = cats.reduce((a,b)=>a+(b.count||0),0) || 1;
      mc += `<div class="mixbar">` + cats.map(cat=>`<i style="width:${(cat.count/total*100).toFixed(1)}%;background:${cat.color}"></i>`).join('') + `</div>`;
      mc += `<div class="mixlbl">` + cats.map(cat=>`<span><i style="background:${cat.color}"></i>${esc(cat.name)} ${cat.count}</span>`).join('') + `</div>`;
    }
    mc += `<ul style="margin-top:12px">`;
    const items = (mem.items||[]);
    items.slice(0,5).forEach(it => mc += `<li>${it.cat ? `<span class="tag">${esc(it.cat)}</span> ` : ''}${esc(it.text)}</li>`);
    mc += `</ul>`;
    if(items.length > 5){
      mc += `<details class="more"><summary>还有 ${items.length-5} 条</summary><ul>`;
      items.slice(5,17).forEach(it => mc += `<li>${it.cat ? `<span class="tag">${esc(it.cat)}</span> ` : ''}${esc(it.text)}</li>`);
      mc += `</ul></details>`;
    }
  }
  mc += `</div>`;
  P.memory += mc;

  /* ===== 4. 心跳 · 双生节律 ===== */
  const hb = st.heartbeat || {};
  let hc = `<div class="card">
    <h2>双生心跳<span class="n">${esc(hb.interval||'30 分钟')}</span><button class="pulse-btn" onclick="triggerResonance()">发送共振脉冲</button></h2>
    <div class="hb-stage">
      <div class="hb-hud">
        <span class="hb-pill" id="hb-sync-pill">双生同频度 ${pulseSyncRate}%</span>
      </div>
      <div class="hb-hero">
        <div class="breath-orb" id="breath-orb" aria-hidden="true">
          <div class="orb-ring r1"></div>
          <div class="orb-ring r2"></div>
          <div class="orb-core"></div>
        </div>
        <div class="pulse-canvas-wrap">
          <canvas id="pulse-canvas" role="img" aria-label="鹤辞与你的双通道实时双生心跳波形"></canvas>
        </div>
      </div>
      <div class="hb-legend">
        <span class="hb-ch"><i style="background:linear-gradient(90deg,#f26d85,#f9a8b8)"></i>鹤辞 · 自主节律</span>
        <span class="hb-ch"><i style="background:#2dd4bf"></i>你 · 交互节律</span>
      </div>
    </div>
    <div class="tiles">`
    + tile(hb.runs ?? 0, '累计跑批')
    + tile(hb.last || '—', '最近心跳')
    + tile(hb.next || '—', '下次心跳')
    + `</div>`;
  const hlevels = hb.levels || [];
  if(hlevels.length){
    hc += `<div class="muted" style="margin-top:14px">近期 ${hlevels.length} 周期活跃度点阵</div>
      <div class="matrix-grid">` + hlevels.map(v =>
        `<div class="matrix-cell" style="opacity:${Math.max(0.14,v)}" title="活跃度 ${Math.round(v*100)}%"></div>`).join('') + `</div>`;
  }
  hc += `</div>`;
  const hruns = hb.recent || [];
  if(hruns.length){
    hc += `<div class="card"><h2>最近自主判断</h2>` + hruns.map(r =>
      `<div class="note"><div class="note-msg">${esc(r.t)} · ${esc(r.d)}</div><div class="muted">${esc(r.note)}</div></div>`).join('') + `</div>`;
  }
  P.heartbeat += hc;

  /* 她攒着没说的话（2026-11-21）：心跳攒下、等你开口才兑现的主动意图 ——
     行为系统里唯一有人格温度的数据，值得放到你面前。 */
  const unsaid = st.pending || [];
  P.heartbeat += `<div class="card"><h2>她攒着没说的话<span class="n">${unsaid.length ? unsaid.length + ' 条' : '现在没有'}</span></h2>`
    + (unsaid.length
        ? unsaid.map(p => `<div class="note"><div class="note-msg">${esc(p.message)}</div><div class="muted">${esc(p.reason || '')}</div></div>`).join('')
        : `<div class="muted" style="padding:6px 0 2px">最近的心跳都判断“还没到说话的时候”——她攒够了会开口的。</div>`)
    + `</div>`;

  /* ===== 5. 设置页 ===== */
  if(window.HeciNative){
    P.setup += `<div class="card" id="native-node-card"><h2>手机节点与连接策略<span class="n" id="native-card-badge">检测中</span></h2><div id="native-node-body" class="muted">正在同步节点状态…</div></div>`;
  }
  P.setup += `<div class="card"><h2>头像</h2><div class="avrow"><img id="av-prev" src="${avatarSrc()}" alt="当前头像"><div style="min-width:0"><div class="btnrow"><button id="av-set" class="mini">更换头像</button><button id="av-reset" class="mini ghost">恢复默认</button></div></div></div></div>`;
  P.setup += renderKeyCard();
  P.setup += `<div class="card"><h2>手机一键配对<span class="n">LAN + Tailscale</span></h2><div class="muted">电脑换 IP 时不用手敲地址和 43 位令牌：复制下方配对码发到手机（如微信文件传输助手），在手机 APP「连接」页点一键导入即可。</div><div class="btnrow" style="margin-top:10px"><button id="mob-pair-copy" class="mini">复制手机配对配置</button></div><div id="mob-pair-msg" class="muted" style="margin-top:8px"></div></div>`;
  P.setup += `<div class="card"><h2>微信心跳与省钱通知策略<span class="n">Muse 云端直发</span></h2><div class="muted">日常主动问候直接走云端 Muse 发到微信，不经 ntfy 梯子，也不用电脑一直开机；未命中规则时 0 次模型调用。</div><div id="notify-cfg-box" class="muted" style="margin-top:10px">加载通知配置…</div></div>`;

  const t = st.tools || {};
  let tc = `<div class="card"><h2>工具权限<span class="n">${(t.permissions||[]).length} / 3</span></h2>`;
  if(t.error) tc += `<div class="muted">读取失败：${esc(t.error)}</div>`;
  else {
    ['read','write','execute'].forEach(p => {
      const on = (t.permissions||[]).includes(p);
      tc += `<div class="toolrow"><span class="tool-name">${p}</span><span class="tag ${on?'on':'off'}">${on?'已开启':'未开启'}</span></div>`;
    });
    tc += `<div class="muted" style="margin-top:10px">改权限只改 <code>config/settings.json</code>，不动代码。</div>`;
  }
  tc += `</div>`;
  P.setup += tc;

  /* ===== 焦点保护与 DOM 写入 ===== */
  const keep = document.activeElement && document.activeElement.id;
  const selStart = (keep === 'k-key' || keep === 'k-url' || keep === 'k-model')
    ? { id: keep, s: document.activeElement.selectionStart, v: document.activeElement.value } : null;
  const ae = document.activeElement;
  const focusKey = (ae && ae.id && !['k-key','k-url','k-model'].includes(ae.id) && document.querySelector('main').contains(ae)) ? ae.id : null;

  document.getElementById('page-status-body').innerHTML = P.status;
  document.getElementById('page-emotion-body').innerHTML = P.emotion;
  document.getElementById('page-memory-body').innerHTML = P.memory;
  document.getElementById('page-heartbeat-body').innerHTML = P.heartbeat;
  document.getElementById('page-setup-body').innerHTML = P.setup;

  if(document.getElementById('page-memory').classList.contains('on')){
    requestAnimationFrame(() => initStarMap());
  }
  if(document.getElementById('page-heartbeat').classList.contains('on')){
    requestAnimationFrame(() => initDualPulse());
  }

  const save = document.getElementById('k-save');
  const test = document.getElementById('k-test');
  if(save) save.onclick = saveKey;
  if(test) test.onclick = testKey;
  const pairBtn = document.getElementById('mob-pair-copy');
  if(pairBtn) pairBtn.onclick = async () => {
    const pmsg = document.getElementById('mob-pair-msg');
    try{
      const r = await fetch('/api/mobile/pairing');
      const d = await r.json();
      if(!d.ok || !d.pairing) throw new Error(d.error || '读取失败');
      const txt = JSON.stringify(d.pairing);
      if(navigator.clipboard && navigator.clipboard.writeText){
        await navigator.clipboard.writeText(txt);
      }else{
        const ta = document.createElement('textarea');
        ta.value = txt; document.body.appendChild(ta); ta.select(); document.execCommand('copy'); ta.remove();
      }
      if(pmsg) pmsg.textContent = `已复制（在家 ${d.pairing.local_url} · 外网 ${d.pairing.tailnet_url}）`;
      toast('已复制手机配对配置（不含 API Key）');
    }catch(e){
      if(pmsg) pmsg.textContent = '复制失败：' + e.message;
    }
  };
  if(window.renderNotifyConfigBox) window.renderNotifyConfigBox();
  if(window.HeciNative && window.renderNativeNodeCard){
    const ncard = document.getElementById('native-node-card');
    if(ncard){
      try{ window.renderNativeNodeCard(ncard, JSON.parse(HeciNative.getNodeInfoJson())); }catch(_){}
    }
  }
  const avSet = document.getElementById('av-set');
  const avReset = document.getElementById('av-reset');
  if(avSet) avSet.onclick = () => avInput.click();
  if(avReset) avReset.onclick = () => {
    localStorage.removeItem('xm.avatar');
    applyAvatar();
    renderStatus(window.__st, true);
  };
  if(focusKey){ const fe = document.getElementById(focusKey); if(fe) fe.focus({preventScroll:true}); }
  if(selStart){
    const el = document.getElementById(selStart.id);
    if(el){ el.value = selStart.v; el.focus(); try{ el.setSelectionRange(selStart.s, selStart.s); }catch(e){} }
  }

  let wb = document.getElementById('warnbar');
  if(!ENV.configured){
    if(!wb){
      wb = document.createElement('div');
      wb.id = 'warnbar'; wb.className = 'warnbar';
      log.parentElement.insertBefore(wb, log);
    }
    wb.innerHTML = '<b>还没配 Key</b>，聊天会失败。左侧菜单「设置」里粘贴即可。';
  } else if(wb){ wb.remove(); }
}

window.renderNativeNodeCard = function(card, info){
  if(!card || !info) return;
  const badge = card.querySelector('#native-card-badge');
  const body = card.querySelector('#native-node-body');
  if(badge) badge.textContent = info.short_label || info.node || '';
  if(!body) return;
  const mode = info.mode || 'auto';
  const modes = [
    ['auto', '自动优选（Wi-Fi -> Tailscale -> 云端 -> 直连）'],
    ['local', '仅本地主机'],
    ['cloud', '仅云端 Gateway'],
    ['offline', '强制手机离线直连'],
  ];
  body.innerHTML =
    `<div style="margin-bottom:8px">${esc(info.status_label || '就绪')}` +
    (info.pending_sync > 0 ? ` · <b style="color:var(--accent-deep)">待补传 ${info.pending_sync} 条直连记录</b>` : '') +
    `</div>` +
    `<div class="notify-row">` +
    modes.map(([m, label]) =>
      `<button class="notify-pill ${mode === m ? 'on' : ''}" data-nnode-mode="${m}" type="button">${esc(label)}</button>`
    ).join('') +
    `</div>` +
    `<div class="btnrow" style="margin-top:10px">` +
    `<button class="mini" id="n-probe-now" type="button">重测连通性</button>` +
    `<button class="mini ghost" id="n-open-cfg" type="button">连接地址 / 配对导入 / API Key 设置</button>` +
    `</div>`;
  body.querySelectorAll('[data-nnode-mode]').forEach(btn => {
    btn.onclick = () => {
      if(window.HeciNative && HeciNative.switchNodeMode){
        HeciNative.switchNodeMode(btn.dataset.nnodeMode);
        toast('正在切换节点，聊天界面保持不变…');
      }
    };
  });
  const pBtn = body.querySelector('#n-probe-now');
  if(pBtn) pBtn.onclick = () => { if(window.HeciNative && HeciNative.reconnectNow) HeciNative.reconnectNow(); toast('正在重测节点连通性…'); };
  const cBtn = body.querySelector('#n-open-cfg');
  if(cBtn) cBtn.onclick = () => { if(window.HeciNative && HeciNative.openConfig) HeciNative.openConfig(); };
};

/* ---------- 后端通信 ---------- */
async function refreshStatus(force){
  const dot = document.getElementById('status-dot');
  try{
    const r = await fetch('/api/status');
    const d = await r.json();
    if(d.ok){
      renderStatus(d.status, !!force);
      $('#conn').textContent = '';
      const sub=document.getElementById('subtitle');
      if(sub && !window.HeciNative) sub.textContent='在线';
      if(dot && !window.HeciNative) dot.classList.remove('off');
      if(window.__syncNativeNodeUi) window.__syncNativeNodeUi();
      const bn = document.getElementById('brand-name');
      const pName = d.status && d.status.persona && d.status.persona.name;
      if(bn && pName) bn.textContent = pName;
    }else {
      $('#conn').innerHTML = '<b style="color:var(--err)">状态读取失败</b>';
      const sub=document.getElementById('subtitle'); if(sub && !window.HeciNative) sub.textContent='状态读取失败';
      if(dot) dot.classList.add('off');
    }
  }catch(e){
    $('#conn').innerHTML = '<b style="color:var(--err)">未连接</b>';
    const sub=document.getElementById('subtitle'); if(sub && !window.HeciNative) sub.textContent='未连接';
    if(dot) dot.classList.add('off');
  }
}
async function loadHistory(){
  try{
    const r = await fetch('/api/history');
    const d = await r.json();
    if(!d.ok) return;
    const rows = (d.timeline && d.timeline.length) ? d.timeline : (d.turns || []);
    if(rows.length){
      log.innerHTML = '';
      rows.forEach(t => {
        if(t.user) addRow('me', t.user);
        const body = t.assistant || t.content || '';
        if(body){
          const meta = addRow('her', body);
          if(t.source_node && t.source_node !== 'heci_001_dsh'){
            const tag = [t.source_node, t.record_type, t.sync_status].filter(Boolean).join(' · ');
            chip(meta, tag, t.sync_status === 'accepted' ? 'ok' : '');
          }
        }
      });
    }
  }catch(e){}
}

/* ---------- 图片压缩上传 ---------- */
let IMG = null;
function pvRender(){
  const box = $('#preview');
  if(!IMG){ box.classList.add('hide'); return; }
  box.classList.remove('hide');
  $('#pvimg').src = IMG.url;
  $('#pvsize').textContent = Math.round(IMG.bytes/1024) + ' KB';
  send.disabled = busy || (!input.value.trim() && !IMG);
}
function pvClear(){ if(IMG){ URL.revokeObjectURL(IMG.url); IMG = null; } pvRender(); }
const MAX_EDGE = 1600, MAX_UPLOAD = 680 * 1024;

async function shrink(file){
  if(file.size <= MAX_UPLOAD && /png|jpeg|webp|gif|bmp/.test(file.type)) return file;
  const bmp = await createImageBitmap(file);
  let { width:w, height:h } = bmp;
  const scale = Math.min(1, MAX_EDGE / Math.max(w, h));
  w = Math.max(1, Math.round(w*scale)); h = Math.max(1, Math.round(h*scale));
  const cv = document.createElement('canvas'); cv.width = w; cv.height = h;
  cv.getContext('2d').drawImage(bmp, 0, 0, w, h);
  bmp.close && bmp.close();
  const blob = await new Promise(r => cv.toBlob(r, 'image/jpeg', 0.85));
  if(!blob) throw new Error('缩放失败');
  return new File([blob], 'scaled.jpg', { type:'image/jpeg' });
}

async function acceptFile(file){
  if(!file) return;
  if(!/^image\//.test(file.type || '')){ alert('只能发图片（PNG / JPEG / GIF / WebP / BMP）'); return; }
  try{
    const small = await shrink(file);
    if(small.size > MAX_UPLOAD * 1.5){ alert(`图还是太大（${Math.round(small.size/1024)} KB），换张小一点的吧`); return; }
    const buf = await small.arrayBuffer();
    let bin = ''; const u8 = new Uint8Array(buf);
    for(let i=0;i<u8.length;i+=0x8000) bin += String.fromCharCode.apply(null, u8.subarray(i,i+0x8000));
    const b64 = btoa(bin);
    pvClear();
    IMG = { name:null, url: URL.createObjectURL(small), bytes: small.size };
    pvRender();
    $('#pvname').textContent = '上传中…';
    const r = await fetch('/api/upload', {
      method:'POST', headers:{'Content-Type':'application/json','X-Xiaoman-Request':'1'},
      body: JSON.stringify({data: b64})
    });
    const d = await r.json();
    if(!d.ok){ pvClear(); alert('上传失败：' + (d.error || '未知错误')); return; }
    IMG.name = d.image.name; IMG.bytes = d.image.bytes;
    $('#pvname').textContent = d.image.existed ? '这张之前存过' : '已就绪';
    $('#pvsize').textContent = Math.round(d.image.bytes/1024) + ' KB';
  }catch(e){ pvClear(); alert('处理图片出错：' + e.message); }
}

$('#pick').onclick = () => $('#file').click();
$('#file').onchange = e => { acceptFile(e.target.files[0]); e.target.value = ''; };
$('#pvdel').onclick = pvClear;
input.addEventListener('paste', e => {
  const it = [...(e.clipboardData?.items || [])].find(x => /^image\//.test(x.type));
  if(it){ e.preventDefault(); acceptFile(it.getAsFile()); }
});
['dragenter','dragover'].forEach(ev => document.addEventListener(ev, e => {
  if([...(e.dataTransfer?.types||[])].includes('Files')){ e.preventDefault(); document.body.classList.add('dropping'); }
}));
['dragleave','drop'].forEach(ev => document.addEventListener(ev, e => {
  if(ev === 'drop'){ if(e.dataTransfer?.files?.[0]){ e.preventDefault(); acceptFile(e.dataTransfer.files[0]); } }
  document.body.classList.remove('dropping');
}));

async function sendText(resend){
  let text, imgName, imgUrl, skipUserRow = false;
  if(resend){
    text = resend.text; imgName = resend.image; imgUrl = resend.url; skipUserRow = true;
  } else {
    text = input.value.trim();
    if((!text && !IMG) || busy) return;
    if(IMG && !IMG.name){ toast('图片还在上传，稍等一下'); return; }
    if(IMG){ imgName = IMG.name; imgUrl = IMG.url; }
  }
  if(busy) return;
  busy = true; send.disabled = true;
  const shown = text || '（发了张图）';
  if(!skipUserRow){
    input.value = ''; input.style.height = 'auto';
    localStorage.removeItem('xm.draft');
  }
  const meMeta = skipUserRow ? null : addRow('me', shown);
  if(!skipUserRow && imgUrl){
    const im = document.createElement('img');
    im.src = imgUrl; im.className = 'sentimg';
    meMeta.parentElement.querySelector('.bubble').prepend(im);
  }
  if(!skipUserRow){ IMG = null; pvRender(); }

  const meta = addRow('her', '');
  const herBubble = meta.parentElement.querySelector('.bubble');
  herBubble.innerHTML = '<span class="typing-dots" aria-label="正在想"><i></i><i></i><i></i></span>';
  meta.textContent = '正在想…';

function _applyChatDone(meta, herBubble, d){
  if(!d || !d.ok) throw new Error((d && d.error) || '未知错误');
  herBubble.textContent = d.reply || '（空回复）';
  meta.innerHTML = '';
  (d.tool_calls||[]).forEach(c => {
    const bad = !c.ok;
    chip(meta, `${c.name}${c.ok ? '' : ' · 被拒'}`, c.repeat ? 'warn' : (bad ? 'deny' : 'ok'));
  });
  if(d.tool_iterations > 1) chip(meta, `多步 ×${d.tool_iterations}`);
  if(d.tool_truncated) chip(meta, '工具循环被截断', 'warn');
  if(d.memory_hits) chip(meta, `记起了 ${d.memory_hits} 条`);
  (d.relationship_events||[]).forEach(t => chip(meta, `关系 · ${t}`));
  (d.user_model_changes||[]).forEach(c => chip(meta, c.type === 'revise' ? '修正了一条判断' : '记下一条判断'));
  if(d.cost_yuan) chip(meta, `${d.cost_yuan.toFixed(6)} 元`);
  triggerResonance(true);
  if(d.status) renderStatus(d.status);
}

async function _consumeChatSse(res, meta, herBubble){
  const reader = res.body.getReader();
  const dec = new TextDecoder('utf-8');
  let buf = '', acc = '', gotDone = null, gotErr = null;
  const nearBottom = () => (log.scrollHeight - log.scrollTop - log.clientHeight) < 120;
  const handleFrame = raw => {
    const lines = raw.split(/\r?\n/);
    let ev = 'message';
    const dataLines = [];
    for(const ln of lines){
      if(ln.startsWith('event:')) ev = ln.slice(6).trim();
      else if(ln.startsWith('data:')) dataLines.push(ln.slice(5).trimStart());
    }
    if(!dataLines.length) return;
    let payload = {};
    try{ payload = JSON.parse(dataLines.join('\n')); }catch{ return; }
    if(ev === 'delta' && payload.text){
      const sb = nearBottom();
      acc += payload.text;
      herBubble.textContent = acc;
      if(meta.textContent === '正在想…') meta.textContent = '生成中…';
      if(sb) log.scrollTop = log.scrollHeight;
    } else if(ev === 'tool' && payload.name){
      if(meta.textContent === '正在想…' || meta.textContent === '生成中…') meta.innerHTML = '';
      chip(meta, `${payload.name}${payload.ok ? '' : ' · 被拒'}`, payload.ok ? 'ok' : 'deny');
    } else if(ev === 'done'){
      gotDone = payload;
    } else if(ev === 'error'){
      gotErr = new Error(payload.error || '流式输出失败');
    }
  };
  while(true){
    const {value, done} = await reader.read();
    if(value) buf += dec.decode(value, {stream:true});
    let idx;
    while((idx = buf.indexOf('\n\n')) >= 0){
      const frame = buf.slice(0, idx);
      buf = buf.slice(idx + 2);
      if(frame.trim()) handleFrame(frame);
    }
    if(done) break;
  }
  if(buf.trim()) handleFrame(buf);
  if(gotErr) throw gotErr;
  if(!gotDone) throw new Error('流式响应提前中断');
  _applyChatDone(meta, herBubble, gotDone);
}

  try{
    const useStream = !window.HeciNative && typeof ReadableStream !== 'undefined';
    const endpoint = useStream ? '/api/chat/stream' : '/api/chat';
    const r = await fetch(endpoint, {
      method:'POST', headers:{'Content-Type':'application/json','X-Xiaoman-Request':'1'},
      body: JSON.stringify({text: text, image: imgName})
    });
    const ct = (r.headers && r.headers.get && r.headers.get('content-type')) || '';
    if(useStream && ct.includes('text/event-stream') && r.body && r.body.getReader){
      await _consumeChatSse(r, meta, herBubble);
    } else {
      const d = await r.json();
      _applyChatDone(meta, herBubble, d);
    }
  }catch(e){
    meta.closest('.row').remove();
    input.value = text; input.style.height = 'auto';
    localStorage.setItem('xm.draft', text);
    const human = /Failed to fetch|NetworkError|load failed/i.test(e.message)
      ? '连不上后端——核心服务可能没在运行。' : '出错了：' + e.message;
    const erow = document.createElement('div'); erow.className = 'err-row';
    const ebox = document.createElement('div'); ebox.className = 'err'; ebox.textContent = human;
    const rb = document.createElement('button'); rb.className = 'retry'; rb.textContent = '重试';
    rb.onclick = () => { erow.remove(); sendText({ text: text, image: imgName, url: imgUrl }); };
    erow.appendChild(ebox); erow.appendChild(rb);
    log.appendChild(erow);
  }finally{
    busy = false;
    send.disabled = busy || (!input.value.trim() && !IMG);
    input.focus();
    log.scrollTop = log.scrollHeight;
  }
}

send.onclick = () => sendText();
const scrollBtn = document.getElementById('scroll-bottom');
if(scrollBtn){
  const updateScrollBtn = () => {
    const gap = log.scrollHeight - log.scrollTop - log.clientHeight;
    scrollBtn.classList.toggle('on', gap > 160);
  };
  log.addEventListener('scroll', updateScrollBtn, {passive:true});
  scrollBtn.onclick = () => { log.scrollTo({top: log.scrollHeight, behavior: 'smooth'}); };
}
input.addEventListener('keydown', e => {
  if(e.isComposing || e.keyCode === 229) return;
  if(e.key === 'Enter' && !e.shiftKey){ e.preventDefault(); sendText(); }
});
input.addEventListener('input', () => {
  input.style.height = 'auto';
  input.style.height = Math.min(180, input.scrollHeight) + 'px';
  send.disabled = busy || (!input.value.trim() && !IMG);
  localStorage.setItem('xm.draft', input.value);
});

async function loadApprovals(){
  const card = document.getElementById('approvals-card');
  const list = document.getElementById('approvals-list');
  try {
    const r = await fetch('/api/approvals');
    const d = await r.json();
    const rows = (d.approvals || []);
    if (!rows.length){ card.classList.add('hide'); return; }
    card.classList.remove('hide');
    list.innerHTML = rows.map(a =>
      `<div class="apv-row">
         <div class="apv-action">${esc(a.action)} <code>${esc(String(a.target||'').slice(0,60))}</code></div>
         <div class="apv-meta">${esc(a.reason||'')} · ${esc(String(a.created_at||'').slice(5,16))} · ${esc(a.approval_id)}</div>
         <div class="apv-btns">
           <button data-aid="${esc(a.approval_id)}" data-dec="approve" class="apv-btn primary">批准</button>
           <button data-aid="${esc(a.approval_id)}" data-dec="deny" class="apv-btn danger">否决</button>
         </div>
       </div>`).join('');
  } catch(e){ card.classList.add('hide'); }
}
document.addEventListener('click', async (ev) => {
  const btn = ev.target.closest('.apv-btn');
  if (!btn) return;
  btn.disabled = true;
  try {
    const r = await fetch('/api/approvals/decide', {
      method: 'POST',
      headers: {'Content-Type': 'application/json', 'X-Xiaoman-Request': '1'},
      body: JSON.stringify({approval_id: btn.dataset.aid, decision: btn.dataset.dec})
    });
    const d = await r.json().catch(() => ({}));
    if(d && d.ok === false){ toast('操作没成功，稍后它会重新出现。'); }
    else { toast(btn.dataset.dec === 'approve' ? '已批准，她会开始执行。' : '已否决。这不会影响你们的关系。'); }
  } catch(e) { toast('操作没成功，稍后它会重新出现。'); }
  await loadApprovals();
});

/* ---------- 系统 · 脉络页（2026-11-21，v1.1 设计稿落地；席位/池单/徽章全部数据驱动可增） ---------- */
const SEAT_NAMES = { /* 显示名映射,可配置;未登记席位回退原始 id */
  'heci_001': '鹤辞本体',
  'heci_001_dsh': '本地执行席',
  'heci_001_muse': '云端 Muse 席',
  'heci_001_zcode': 'ZCode 开发席',
};
const FLAG_META = {
  segment_distilled: {name: '按条蒸馏', desc: '分段蒸馏首次真实触发'},
  provisional: {name: '发展闭环', desc: '人格出现 provisional 过渡态'},
  emotion_days: {name: '情绪历史', desc: '情绪快照积累到可画曲线'},
};
let SYS = null;
let SYS_TIMER = null;

function sysName(id){ return SEAT_NAMES[id] || id; }
function fmtN(n){
  n = Number(n) || 0;
  if(n >= 1e6) return (n/1e6).toFixed(2) + 'M';
  if(n >= 1e4) return (n/1e3).toFixed(1) + 'k';
  return String(n);
}
function fmtCost(y){ return '¥ ' + (Number(y) || 0).toFixed(2); }
function fmtIdle(s){
  if(s < 90) return Math.round(s) + 's';
  if(s < 3600) return Math.round(s/60) + ' 分钟';
  if(s < 86400) return Math.round(s/3600) + ' 小时';
  return Math.round(s/86400) + ' 天';
}
function when(iso){ return esc((iso || '').slice(5,16).replace('T',' ')); }
function minsLeft(iso){
  if(!iso) return null;
  const t = new Date(iso).getTime();
  return isNaN(t) ? null : Math.round((t - Date.now()) / 60000);
}

/* 席位拓扑：1~6 单环；7~12 双环；>12 取最近活跃 12 席 + "+K"。核心本体居中。 */
function topoSVG(insts){
  const core = insts.find(i => !i.environment) || null;
  let seats = insts.filter(i => i.environment);
  let extra = 0;
  if(seats.length > 12){
    const sorted = seats.slice().sort((a,b) =>
      (b.last_seen_at||'').localeCompare(a.last_seen_at||''));
    extra = seats.length - 12;
    seats = sorted.slice(0, 12);
  }
  const CX = 260, CY = 120;
  const n = seats.length;
  const ring1 = n <= 8 ? seats : seats.slice(0, Math.ceil(n/2));
  const ring2 = n <= 8 ? [] : seats.slice(Math.ceil(n/2));
  const pos = (ring, rx, ry, off) => ring.map((s, i) => {
    const ang = -Math.PI/2 + off + i * 2*Math.PI / ring.length;
    return {s, x: CX + rx*Math.cos(ang), y: CY + ry*Math.sin(ang)};
  });
  const pts = [...pos(ring1, 128, 66, 0), ...pos(ring2, 186, 96, 0.35)];
  let svg = `<svg viewBox="0 0 520 240" role="img" aria-label="席位脉络图">`;
  svg += `<ellipse cx="${CX}" cy="${CY}" rx="128" ry="66" fill="none" stroke="rgba(29,34,48,.07)" stroke-dasharray="3 4"/>`;
  if(ring2.length) svg += `<ellipse cx="${CX}" cy="${CY}" rx="186" ry="96" fill="none" stroke="rgba(29,34,48,.05)"/>`;
  for(const p of pts){
    const on = !!p.s.online;
    svg += `<line x1="${CX}" y1="${CY}" x2="${p.x.toFixed(1)}" y2="${p.y.toFixed(1)}" stroke="${on ? '#0866ff' : '#5f6266'}" stroke-opacity="${on ? .3 : .15}" ${on ? 'stroke-width="1.4"' : 'stroke-dasharray="3 4"'}/>`;
  }
  for(const p of pts){
    const on = !!p.s.online;
    const idle = Number(p.s.idle_seconds) || 0;
    const fill = on ? '#e7f6ec' : 'rgba(95,98,102,.08)';
    const ring = on ? 'rgba(49,162,76,.28)' : 'rgba(29,34,48,.12)';
    const dot = on ? '#31a24c' : '#9aa0a6';
    const state = on ? '活跃中' : '走了 ' + fmtIdle(idle);
    const col = on ? '#1c1e21' : '#5f6266';
    svg += `<g transform="translate(${p.x.toFixed(1)},${p.y.toFixed(1)})">` +
      `<circle r="${on ? 14 : 13}" fill="${fill}" stroke="${ring}" ${on ? '' : 'stroke-dasharray="3 2"'}/>` +
      `<circle r="${on ? 5 : 4.2}" fill="${dot}"/>` +
      `<text y="25" text-anchor="middle" font-size="11" font-weight="${on ? 600 : 500}" fill="${col}">${esc(sysName(p.s.instance_id))}</text>` +
      `<text y="38" text-anchor="middle" font-size="9.5" fill="${col}">${state}</text></g>`;
  }
  if(core){
    const on = !!core.online;
    svg += `<g transform="translate(${CX},${CY})">` +
      `<circle r="30" fill="#e7f0ff" opacity=".72"/>` +
      `<circle r="21" fill="#ffffff" stroke="#0866ff" stroke-width="1.8" opacity="${on ? 1 : .5}"/>` +
      `<circle cx="14" cy="-14" r="4.5" fill="${on ? '#31a24c' : '#9aa0a6'}" stroke="#fff" stroke-width="1.6"/>` +
      `<text y="4" text-anchor="middle" font-size="12.5" font-weight="700" font-family="&quot;Noto Serif SC&quot;,&quot;Songti SC&quot;,serif" fill="#0356c9">${esc(sysName(core.instance_id))}</text>` +
      `<text y="40" text-anchor="middle" font-size="9.5" font-weight="600" fill="#0356c9">核心本体 · ${on ? '在线' : '离线'}</text></g>`;
  } else {
    svg += `<text x="${CX}" y="${CY+4}" text-anchor="middle" font-size="11.5" fill="#5f6266">未检测到已登记的席位</text>`;
  }
  if(extra) svg += `<text x="508" y="16" text-anchor="end" font-size="10.5" fill="#5f6266">+${extra} 席</text>`;
  svg += `</svg>`;
  return svg;
}

function memCurveSVG(hist){
  if(!hist || hist.length < 2){
    return `<svg viewBox="0 0 640 150" role="img"><line x1="46" y1="75" x2="618" y2="75" stroke="rgba(29,34,48,.11)"/>` +
      `<text x="332" y="80" text-anchor="middle" font-size="12" fill="#5f6266">还没有形成记忆版本链——对话积累后会自动整理</text></svg>`;
  }
  const L = 46, R = 618, T = 30, B = 174;
  const vals = hist.map(h => Number(h.items) || 0);
  const vmax = Math.max(...vals), vmin = Math.min(...vals, 0);
  const span = (vmax - vmin) || 1;
  const y = v => B - (v - vmin) / span * (B - T);
  const x = i => L + i * (R - L) / (hist.length - 1);
  let g = '';
  for(let k = 1; k <= 3; k++){
    const v = Math.round(vmin + span * k / 4);
    g += `<line x1="${L}" y1="${y(v).toFixed(1)}" x2="${R}" y2="${y(v).toFixed(1)}" stroke="rgba(29,34,48,.07)" stroke-dasharray="3 3"/><text x="${L-8}" y="${(y(v)+3.5).toFixed(1)}" text-anchor="end" font-size="10" fill="#5f6266">${v}</text>`;
  }
  let pts = '', area = `${L},${B}`;
  hist.forEach((h, i) => {
    const px = x(i).toFixed(1), py = y(Number(h.items)||0).toFixed(1);
    pts += `${px},${py} `;
    area += ` ${px},${py}`;
  });
  area += ` ${R},${B}`;
  let dots = '';
  hist.forEach((h, i) => {
    if(i % 5 === 0 || i === hist.length - 1){
      dots += `<circle cx="${x(i).toFixed(1)}" cy="${y(Number(h.items)||0).toFixed(1)}" r="2.6" fill="#fff" stroke="#0866ff" stroke-width="1.6"/>`;
    }
  });
  const last = hist[hist.length-1], lx = x(hist.length-1), ly = y(Number(last.items)||0);
  const xlab = (i, anchor) => `<text x="${x(i).toFixed(1)}" y="198" text-anchor="${anchor}" font-size="10" fill="#5f6266">${esc(hist[i].version)}</text>`;
  return `<svg viewBox="0 0 640 210" role="img" aria-label="记忆增长曲线">` +
    `<defs><linearGradient id="sysMemGrad" x1="0" y1="0" x2="0" y2="1">` +
    `<stop offset="0%" stop-color="#0866ff" stop-opacity=".14"/><stop offset="100%" stop-color="#0866ff" stop-opacity="0"/></linearGradient></defs>` +
    g + `<line x1="${L}" y1="${B}" x2="${R}" y2="${B}" stroke="rgba(29,34,48,.12)"/>` +
    `<polygon points="${area}" fill="url(#sysMemGrad)"/>` +
    `<polyline points="${pts}" fill="none" stroke="#0866ff" stroke-width="2.2" stroke-linejoin="round" stroke-linecap="round"/>` +
    dots +
    `<circle cx="${lx.toFixed(1)}" cy="${ly.toFixed(1)}" r="10" fill="#0866ff" opacity=".12"/><circle cx="${lx.toFixed(1)}" cy="${ly.toFixed(1)}" r="4.2" fill="#fff" stroke="#0866ff" stroke-width="2.2"/>` +
    `<g transform="translate(${Math.min(lx-92, R-100).toFixed(1)},${Math.max(ly-38, 8).toFixed(1)})">` +
    `<rect width="96" height="22" rx="11" fill="#e7f0ff" stroke="rgba(8,102,255,.18)"/>` +
    `<text x="48" y="14.5" text-anchor="middle" font-size="10.5" font-weight="600" fill="#0356c9">${esc(last.version)} · ${last.items} 条</text></g>` +
    xlab(0, 'start') + xlab(Math.floor((hist.length-1)/2), 'middle') + xlab(hist.length-1, 'end') +
    `</svg>`;
}

function poolRiskPill(risk){
  const r = (risk || '').toLowerCase();
  if(r === 'low') return `<span class="sys-pill accent">低风险 low</span>`;
  if(r === 'high') return `<span class="sys-pill err">高风险 high</span>`;
  if(r === 'medium') return `<span class="sys-pill warn">中风险 medium</span>`;
  return `<span class="sys-pill">未标风险 · 不会自动接</span>`;
}
function poolDeadline(t){
  const m = minsLeft(t.pool_deadline_at);
  if(m === null) return '';
  if(m <= 0) return `<span class="sys-pill err">已超时 ${-m} 分钟</span>`;
  if(m <= 10) return `<span class="sys-pill warn">剩 ${m} 分钟超时</span>`;
  return `<span class="sys-pill">截止 ${when(t.pool_deadline_at)}</span>`;
}

function renderSystem(d){
  const body = document.getElementById('page-system-body');
  if(!body) return;
  const st = (d && d.status) || {};
  const insts = Array.isArray(d.instances) ? d.instances : [];
  const pool = Array.isArray(d.pool) ? d.pool : [];
  const apvs = Array.isArray(d.approvals) ? d.approvals : [];
  const flags = st.flags || {};
  const hist = (st.memory && st.memory.version_history) || [];
  const stats = st.stats || {};
  const coreSeats = insts.filter(i => i.environment);
  const onN = coreSeats.filter(i => i.online).length;
  const litN = Object.values(flags).filter(Boolean).length;
  let h = '';

  if(d.core_ok === false){
    h += `<div class="sys-degraded">核心服务不可达——席位/任务池/审批暂缺，其余照常。启动核心服务后自动恢复。</div>`;
  }

  /* 块 3 审批待办（有单 err-soft 强调，置顶） */
  if(apvs.length){
    h += `<a class="sys-card is-alert" data-goto="chat" style="display:block;margin-bottom:14px">` +
      `<div class="sys-hd"><div class="sys-ct"><span class="sys-dot err"></span>审批待办<span class="sys-eyebrow">APPROVALS</span></div>` +
      `<div class="sys-meta"><span class="sys-pill err">${apvs.length} 项待裁决</span><span class="sys-jump">去处理 ↗</span></div></div>` +
      apvs.slice(0, 3).map(a =>
        `<div class="sys-apv"><div class="sys-apv-top"><span class="sys-apv-action">${esc(a.action || '')}</span>` +
        `<span class="sys-pill ${a.risk === 'high' ? 'err' : 'warn'}">${esc(a.risk || '风险未标')}</span></div>` +
        `<div class="sys-apv-target">${esc(String(a.target || '').slice(0, 70))}</div>` +
        `<div class="sys-apv-reason">${esc(a.reason || '')}</div>` +
        `<div class="sys-apv-foot"><span>${esc(a.approval_id)}</span><span>${when(a.created_at)}</span></div></div>`).join('') +
      `</a>`;
  } else {
    h += `<a class="sys-card" data-goto="chat" style="display:block;margin-bottom:14px">` +
      `<div class="sys-hd" style="margin-bottom:0"><div class="sys-ct"><span class="sys-dot ok"></span>审批待办<span class="sys-eyebrow">APPROVALS</span></div>` +
      `<div class="sys-meta"><span class="sys-pill">无待批</span></div></div>` +
      `<div class="sys-empty-inline">无待批——当前没有需要你裁决的动作。</div></a>`;
  }

  /* 网格主体 */
  h += `<div class="sys-grid">`;

  /* 块 1 席位圈 */
  h += `<div class="sys-card span-7"><div class="sys-hd"><div class="sys-ct">席位圈<span class="sys-eyebrow">INSTANCES</span></div>` +
    `<div class="sys-meta"><span class="sys-pill ok">${onN} 在线</span><span class="sys-pill">${coreSeats.length - onN} 离线</span></div></div>` +
    `<div class="sys-topo">${topoSVG(insts)}</div>` +
    (coreSeats.length
      ? `<div class="sys-seats">` + coreSeats.map(s => {
          const idle = Number(s.idle_seconds) || 0;
          let caps = [];
          try { caps = JSON.parse(s.capabilities || '[]'); } catch(e) {}
          return `<div class="sys-seat ${s.online ? '' : 'is-offline'} ${s.environment ? '' : 'is-core'}">` +
            `<div class="sys-seat-top"><span class="sys-seat-id"><span class="sys-dot ${s.online ? 'ok' : 'off'}"></span>${esc(sysName(s.instance_id))}</span>` +
            `<span class="sys-idle ${s.online ? 'ok' : ''}">${s.online ? '在线 · ' + fmtIdle(idle) : '走了 ' + fmtIdle(idle)}</span></div>` +
            `<div class="sys-seat-env">${esc(s.environment ? s.environment + ' 环境' : '核心服务本体')}</div>` +
            (caps.length ? `<div class="sys-caps">${caps.slice(0, 4).map(c => `<span class="sys-cap">${esc(c)}</span>`).join('')}</div>` : '') +
            `</div>`;
        }).join('') + `</div>`
      : `<div class="sys-empty"><strong>暂时没有登记的 AI 席位</strong>核心服务或外部席位上线报到后，会自动出现在这张脉络图里。</div>`) +
    `</div>`;

  /* 块 2 任务池 */
  h += `<div class="sys-card span-5"><div class="sys-hd"><div class="sys-ct">任务池<span class="sys-eyebrow">TASK POOL</span></div>` +
    `<div class="sys-meta"><span class="sys-pill accent">${pool.length} 张待认领</span></div></div>` +
    (pool.length
      ? `<div class="sys-tasks">` + pool.map(t => {
          const m = minsLeft(t.pool_deadline_at);
          const urgent = m !== null && m <= 10;
          return `<div class="sys-task ${urgent ? 'is-urgent' : ''}">` +
            `<div class="sys-task-hd"><div class="sys-task-title">${esc(t.title || '')}</div>` +
            `<div class="sys-tags">${poolRiskPill(t.risk)}${poolDeadline(t)}</div></div>` +
            `<div class="sys-task-meta"><span>来源 ${esc(sysName(t.from_instance))}</span><span>${when(t.created_at)}</span></div>` +
            ((t.claim_count || t.release_count)
              ? `<div class="sys-task-note">认领 <strong>${t.claim_count || 0} 次</strong> · 释放 <strong>${t.release_count || 0} 次</strong>${t.release_reason ? '（上次：' + esc(String(t.release_reason).slice(0, 40)) + '）' : ''}</div>`
              : '') +
            `</div>`;
        }).join('') + `</div>`
      : `<div class="sys-empty" style="padding:40px 16px"><strong>公共栏空着——暂时没人挂单</strong>有跨席位协作任务发布时，会在这里展示风险等级与认领履历。</div>`) +
    `</div>`;

  /* 块 4 记忆增长曲线 */
  h += `<a class="sys-card span-8" data-goto="memory"><div class="sys-hd"><div class="sys-ct">记忆增长曲线<span class="sys-eyebrow">MEMORY GROWTH</span></div>` +
    `<div class="sys-meta"><span class="sys-pill accent">${st.memory && st.memory.version ? esc(st.memory.version) : '—'}</span><span class="sys-jump">记忆页 ↗</span></div></div>` +
    `<div class="sys-memsvg">${memCurveSVG(hist)}</div>` +
    `<div class="sys-mem-foot"><span>${hist.length ? `最近 ${hist.length} 版（${esc(hist[0].version)} → ${esc(hist[hist.length-1].version)}）` : '暂无版本链数据'}</span>` +
    `<span>${hist.length ? `最新快照 ${when(hist[hist.length-1].at)} · 共 <strong style="color:var(--ink)">${hist[hist.length-1].items}</strong> 条` : '最新快照 —'}</span></div></a>`;

  /* 块 7 观察判据 */
  const fkeys = Object.keys(flags);
  h += `<div class="sys-card span-4"><div class="sys-hd"><div class="sys-ct">观察判据<span class="sys-eyebrow">MILESTONES</span></div>` +
    `<div class="sys-meta"><span class="sys-pill ${litN ? 'ok' : ''}">已点亮 ${litN} / ${fkeys.length}</span></div></div>` +
    (fkeys.length
      ? `<div class="sys-flags">` + fkeys.map(k => {
          const meta = FLAG_META[k] || {name: k, desc: ''};
          const lit = flags[k] === true;
          return `<div class="sys-flag ${lit ? 'is-lit' : ''}">` +
            `<div class="sys-flag-top"><span class="sys-flag-name"><span class="sys-dot ${lit ? 'ok' : 'off'}"></span>${esc(meta.name)}</span>` +
            `<span class="sys-pill ${lit ? 'ok' : ''}">${lit ? '已发生' : '未点亮'}</span></div>` +
            `<div class="sys-flag-desc">${esc(meta.desc)}</div>` +
            `<div class="sys-flag-state">${lit ? '已在自然运行中达成' : '等自然发生，不人为制造'}</div></div>`;
        }).join('') + `</div>`
      : `<div class="sys-empty"><strong>等待自然发生，不人为制造</strong>状态同步后，已登记的演化里程碑会在这里逐一点亮。</div>`) +
    `</div>`;

  /* 块 5 运行计数 */
  h += `<div class="sys-card span-12"><div class="sys-hd"><div class="sys-ct">运行计数<span class="sys-eyebrow">TELEMETRY</span></div>` +
    `<div class="sys-meta">累计运行指标</div></div><div class="sys-strip">` +
    [[stats.turns, '对话轮 turns'], [stats.events, '关系事件 events'], [stats.api_calls, '模型调用 api_calls'],
     [stats.versions, '记忆版本 versions'], [stats.retrievals, '记忆检索 retrievals'], [stats.tokens, '消耗 tokens']]
      .map(([v, l]) => `<div class="sys-tile"><span class="sys-val">${esc(fmtN(v))}</span><span class="sys-lbl">${l}</span></div>`).join('') +
    `<div class="sys-tile is-cost"><span class="sys-val">${fmtCost(stats.cost_yuan)}</span><span class="sys-lbl">累计费用 cost_yuan</span></div>` +
    `</div></div>`;

  /* 块 6 心跳/情绪摘要 */
  const hb = st.heartbeat || {};
  const em = st.emotion || {};
  const emCur = em.current || {};
  h += `<div class="span-12 sys-pulse">` +
    `<a class="sys-card" data-goto="heartbeat"><div class="sys-mini"><div class="sys-mini-left">` +
    `<div class="sys-mini-icon"><svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="#0866ff" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M2 12h4l2.5-6 4 12 2.5-6H22"/></svg></div>` +
    `<div><div class="sys-mini-main">心跳 · 累计 ${esc(fmtN(hb.runs))} 次</div>` +
    `<div class="sys-mini-sub">上次 ${esc(hb.last || '—')} · 下次 ${esc(hb.next || '—')}</div></div></div>` +
    `<span class="sys-jump">节律页 ↗</span></div></a>` +
    `<a class="sys-card" data-goto="emotion"><div class="sys-mini"><div class="sys-mini-left">` +
    `<div class="sys-mini-icon"><svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="#0866ff" stroke-width="1.9"><circle cx="12" cy="12" r="6"/><circle cx="12" cy="12" r="2.2" fill="#0866ff"/></svg></div>` +
    `<div><div class="sys-mini-main">情绪 · ${esc(emCur.label || '暂无快照')}${emCur.valence !== undefined ? '（效价 ' + (emCur.valence > 0 ? '+' : '') + Number(emCur.valence).toFixed(2) + '）' : ''}</div>` +
    `<div class="sys-mini-sub">${(em.mix || []).map(m => esc(m.name) + ' ' + m.pct + '%').join(' · ') || '聊几句后会生成此刻情绪'}</div></div></div>` +
    ((em.mix || []).length ? `<div class="sys-emobar">${em.mix.map(m => `<i style="width:${m.pct}%;background:${esc(m.color || '#5f6266')}"></i>`).join('')}</div>` : '') +
    `<span class="sys-jump">极光场 ↗</span></div></a>` +
    `</div>`;

  h += `</div>`;
  body.innerHTML = h;
}

async function refreshSystem(){
  try{
    const r = await fetch('/api/system');
    const d = await r.json();
    if(d && d.ok){ SYS = d.system; renderSystem(SYS); }
  }catch(e){ /* 断线时保留上一次渲染，顶栏已有连接状态 */ }
}
function startSystemTimer(){
  if(SYS_TIMER) return;
  SYS_TIMER = setInterval(() => {
    if(window.__curPage === 'system') refreshSystem();
  }, 30000);
}

document.addEventListener('click', (ev) => {
  const c = ev.target.closest('[data-goto]');
  if(c){ go(c.dataset.goto); }
});

(async function init(){
  const fromHash = (location.hash || '').replace(/^#\/?/, '');
  const want = fromHash || localStorage.getItem('xm.page') || 'chat';
  go(document.getElementById('page-' + want) ? want : 'chat', {initial:true});
  const draft = localStorage.getItem('xm.draft');
  if(draft){ input.value = draft; input.style.height = Math.min(180, input.scrollHeight) + 'px'; }
  await loadEnv();
  await refreshStatus(true);
  await loadHistory();
  await loadApprovals();
  send.disabled = busy || (!input.value.trim() && !IMG);
  input.focus();
  setInterval(() => refreshStatus(false), 15000);
  setInterval(loadApprovals, 20000);
})();
