/* yt2bili 控制台前端 —— 原生 JS，无外部依赖 */
'use strict';

const $ = (s) => document.querySelector(s);
const $$ = (s) => Array.from(document.querySelectorAll(s));

let CONFIG = null;
let POLL_TIMER = null;
let LOGIN_TIMER = null;

// ── 基础工具 ──────────────────────────────────────────────
async function api(path, opts = {}) {
  const res = await fetch(path, {
    method: opts.method || 'GET',
    headers: opts.body ? { 'Content-Type': 'application/json' } : {},
    body: opts.body ? JSON.stringify(opts.body) : undefined,
  });
  let data = {};
  try { data = await res.json(); } catch (e) { /* 空响应 */ }
  if (!res.ok) throw new Error(data.error || ('HTTP ' + res.status));
  return data;
}

function toast(msg, kind = '') {
  const el = $('#toast');
  el.textContent = msg;
  el.className = 'toast show ' + kind;
  clearTimeout(el._t);
  el._t = setTimeout(() => { el.className = 'toast ' + kind; }, 3600);
}

// 逗号 / 顿号 / 分号分隔的字符串 -> 干净的数组
function splitList(text) {
  return String(text || '')
    .split(/[,，;；\n]+/)
    .map((s) => s.trim())
    .filter(Boolean);
}

function esc(s) {
  return String(s ?? '').replace(/[&<>"']/g, (c) =>
    ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
}

function fmtTime(iso) {
  if (!iso) return '-';
  try {
    const d = new Date(iso);
    return d.toLocaleString('zh-CN', { hour12: false }).replace(/\//g, '-');
  } catch (e) { return iso; }
}

// ── 实时进度 ──────────────────────────────────────────
const STAGES = ['下载', '转码', '转写', '翻译', '标题简介', '封面', '投稿', '字幕', '合集', '清理'];

function renderProgress(list) {
  const card = $('#progressCard');
  const box = $('#progressList');
  if (!list || !list.length) {
    card.hidden = true;
    return;
  }
  card.hidden = false;
  const running = list.filter(p => p.state === 'running').length;
  $('#liveDot').style.background = running ? 'var(--ok)' : 'var(--dim)';

  box.innerHTML = list.map(p => {
    const pct = Math.max(0, Math.min(100, p.percent || 0));
    const cur = STAGES.indexOf(p.stage);
    const steps = STAGES.map((s, i) => {
      let cls = 'pg-step';
      if (p.state === 'done') cls += ' ok';
      else if (i < cur) cls += ' ok';
      else if (i === cur) cls += ' on';
      return `<span class="${cls}">${s}</span>`;
    }).join('');
    const el = Math.round(p.elapsed || 0);
    const time = el >= 60 ? `${Math.floor(el / 60)}分${el % 60}秒` : `${el}秒`;
    return `<div class="pg ${esc(p.state)}">
      <div class="pg-head">
        <span class="pg-title">${esc(p.title || p.key)}</span>
        <span class="pg-stage">${esc(p.stage_label || p.stage)}</span>
        <span class="pg-pct">${pct.toFixed(0)}%</span>
      </div>
      <div class="pg-bar"><div class="pg-fill" style="width:${pct}%"></div></div>
      <div class="pg-foot">
        <span>${esc(p.detail || '—')}</span>
        <span>耗时 ${time}</span>
        ${p.video_id ? `<span>${esc(p.video_id)}</span>` : ''}
      </div>
      <div class="pg-steps">${steps}</div>
    </div>`;
  }).join('');
}

// ── 守护进程 ──────────────────────────────────────────
function renderDaemon(d, full) {
  if (!d) return;
  const dot = $('#daemonDot');
  if (d.running) { dot.style.display = 'inline-block'; dot.style.background = d.paused ? 'var(--warn)' : 'var(--ok)'; }
  else { dot.style.display = 'inline-block'; dot.style.background = 'var(--err)'; }

  const st = { ok: '正常', running: '本轮处理中', degraded: '降级', error: '出错',
               starting: '启动中', stopped: '已停止', idle: '空闲', paused: '已暂停' };
  const label = st[d.state] || d.state;
  const age = d.age != null ? `${Math.round(d.age)}秒前` : '-';
  const rl = (full && full.rate_limit) || '';
  const nt = (full && full.notify) || {};
  const win = (full && full.daemon && full.daemon.window) || null;

  // 暂停按钮跟着状态翻转：一个按钮既是「暂停」也是「恢复」
  const pb = $('#btnPause');
  if (pb) {
    if (d.paused) { pb.textContent = '⏵ 恢复'; pb.dataset.act = 'daemon-resume'; }
    else { pb.textContent = '⏸ 暂停'; pb.dataset.act = 'daemon-pause'; }
  }

  $('#daemonInfo').innerHTML =
    `<b>${d.running ? (d.paused ? '🟡' : '🟢') : '🔴'} ${label}</b>` +
    `<span class="sep">|</span>已完成 ${d.cycles ?? 0} 轮` +
    `<span class="sep">|</span>错误 ${d.errors ?? 0}` +
    `<span class="sep">|</span>间隔 ${d.interval ?? 30} 分钟` +
    `<span class="sep">|</span>心跳 ${age}` +
    (d.detail ? `<span class="sep">|</span>${esc(d.detail)}` : '') +
    (rl ? `<span class="sep">|</span>${esc(rl)}` : '') +
    (win && win.spec
      ? `<span class="sep">|</span>${win.in_window ? '🕐 在运作时段' : '💤 待命中'}（${esc(win.text)}）`
      : '') +
    (d.paused ? '<div class="warn-line">⏸ 已暂停：队列原地不动，点「恢复」继续</div>' : '') +
    (nt && nt.ok === false ? `<div class="warn-line">🔔 通知没配好：${esc(nt.reason || '')}</div>` : '') +
    (d.stale ? '<div class="warn-line">⚠️ 心跳过期，看门狗会在 5 分钟内重启它</div>' : '');
}

// ── 状态卡 ────────────────────────────────────────────────
async function refreshStatus() {
  try {
    const s = await api('/api/status');
    const jobs = Object.entries(s.jobs || {}).filter(([, v]) => v.state === 'running');
    $('#statRow').innerHTML = [
      stat('B站登录', s.logged_in ? '已登录 ' + (s.account || '') : '未登录',
        s.logged_in ? 'ok' : 'err'),
      stat('代理节点', s.proxy.node || '未连接', s.proxy.running ? 'ok' : 'err'),
      stat('本地化依赖', s.ml_ready ? '就绪' : '缺失', s.ml_ready ? 'ok' : 'warn'),
      stat('待处理', String((s.counts && s.counts.discovered) || 0),
        (s.counts && s.counts.discovered) ? 'warn' : ''),
      stat('运行中任务', String(jobs.length), jobs.length ? 'warn' : ''),
      stat('版本', 'v' + s.version, ''),
    ].join('');

    const c = s.counts || {};
    $('#counts').innerHTML = Object.entries(c).length
      ? Object.entries(c).map(([k, v]) => `<span class="count"><b>${v}</b> ${esc(k)}</span>`).join('')
      : '<span class="count">暂无记录</span>';

    const tb = $('#videos tbody');
    tb.innerHTML = (s.videos || []).length
      ? s.videos.map((v) => `<tr>
          <td>${esc(v.title || v.video_id)}</td>
          <td><span class="tag ${esc(v.status)}">${esc(v.status)}</span></td>
          <td>${v.subtitle_count ?? '-'}</td>
          <td>${esc(v.translation_chain || '-')}</td>
          <td>${v.bvid ? `<a href="https://www.bilibili.com/video/${esc(v.bvid)}" target="_blank">${esc(v.bvid)}</a>` : '-'}</td>
          <td>${fmtTime(v.updated_at)}</td>
          <td>${v.bvid ? `<button class="link" data-act="resub" data-vid="${esc(v.video_id)}">重做字幕</button>` : '-'}</td>
        </tr>`).join('')
      : '<tr><td colspan="7" class="empty">还没有处理记录</td></tr>';

    renderProgress(s.progress);
    renderDaemon(s.daemon, s);
    renderToday(s);
    renderBackfill(s.backfill);
  } catch (e) {
    console.error(e);
  }
}

// ── 补档统计 ────────────────────────────────────────────
function renderBackfill(bf) {
  const box = $('#backfillStat');
  if (!box) return;
  if (!bf) { box.innerHTML = '<span class="count">统计中…</span>'; return; }
  box.innerHTML = [
    '<span class="count"><b>' + (bf.failed || 0) + '</b> 失败的</span>',
    '<span class="count"><b>' + (bf.pending || 0) + '</b> 排队中的</span>',
    '<span class="count"><b>' + (bf.stuck || 0) + '</b> 卡住的</span>',
    '<span class="count"><b>' + (bf.uploading || 0) + '</b> 投稿状态待确认</span>',
  ].join('');
}

// ── 今日投递 ────────────────────────────────────────────────
function renderToday(s) {
  const t = s.today;
  if (!t) return;
  const limit = t.limit || 0;
  const roll = t.rolling_limit || 0;
  const box = $('#todayBox');
  if (box) {
    let html = `<span class="count"><b>${t.count}</b> 今日已投${limit ? ` / 自然日上限 ${limit}` : ''}</span>`;
    if (roll) {
      const r24 = t.rolling_24h || 0;
      const p = Math.min(100, Math.round((r24 / roll) * 100));
      const c = r24 >= roll ? 'err' : (p > 80 ? 'warn' : 'ok');
      html += `<span class="count ${c}"><b>${r24} / ${roll}</b> 滚动 24 小时</span>`;
      html += `<span class="count">${r24 >= roll ? '已用满，等旧稿滑出窗口' : 'B 站第 60 条起会拒'}</span>`;
    }
    box.innerHTML = html;
  }
  const wrap = $('#todayTableWrap');
  const tb = $('#todayTable tbody');
  if (!wrap || !tb) return;

  // 各栏目今天的配额水位
  const sbox = $('#sectionBox');
  if (sbox) {
    const secs = t.sections || [];
    sbox.innerHTML = secs.length
      ? secs.map((x) => {
          const lim = x.limit || 0;
          const used = x.used || 0;
          const left = x.left === null || x.left === undefined ? 0 : x.left;
          const p = lim ? Math.min(100, Math.round((used / lim) * 100)) : 0;
          const c = lim && left <= 0 ? 'err' : (p > 80 ? 'warn' : 'ok');
          return `<span class="count ${c}"><b>${used}${lim ? ` / ${lim}` : ''}</b> ${esc(x.name)}（还剩 ${left}）</span>`;
        }).join('')
      : '';
  }

  if (!t.items || !t.items.length) { wrap.hidden = true; return; }
  wrap.hidden = false;
  tb.innerHTML = t.items.map((x) => `<tr>
      <td>${esc((x.at || '').slice(11, 19))}</td>
      <td>${esc(x.section || '-')}</td>
      <td>${esc(x.title || '')}</td>
      <td>${esc(x.channel || '-')}</td>
      <td>${x.bvid ? `<a href="https://www.bilibili.com/video/${esc(x.bvid)}" target="_blank">${esc(x.bvid)}</a>` : '-'}</td>
    </tr>`).join('');
}

function stat(label, value, kind) {
  return `<div class="stat ${kind || ''}">${esc(label)}<b>${esc(value)}</b></div>`;
}

// ── 配置 ──────────────────────────────────────────────────
async function loadConfig() {
  CONFIG = await api('/api/config');
  const u = CONFIG.upload || {};
  const l = CONFIG.localize || {};

  $('#upTid').innerHTML = (TIDS || []).map(
    (t) => `<option value="${esc(t.tid)}">${esc(t.tid)} ${esc(t.name)}</option>`).join('');
  $('#upTid').value = u.tid ?? 21;
  $('#upLan').value = u.subtitle_lan || 'zh';
  $('#upCopyright').value = String(u.copyright ?? 2);
  $('#upSource').value = u.source || '';
  $('#upTags').value = (u.tags || []).join(',');
  $('#upTitle').value = u.title_template || '{title}';
  $('#upDesc').value = u.desc_template || '';
  $('#upDynamic').value = u.dynamic || '';
  $('#upCoverRatio').value = u.cover_ratio || '16:10';
  $('#upCoverSecond').value = u.cover_from_second ?? 3;
  $('#upRetries').value = u.upload_retries ?? 3;
  $('#upEnabled').checked = u.enabled !== false;
  $('#upCloseDanmaku').checked = !!u.up_close_danmaku;
  $('#upCloseReply').checked = !!u.up_close_reply;
  $('#upSubSign').checked = !!u.subtitle_sign;

  $('#locLang').value = l.language || 'en';
  $('#locMode').value = (l.llm && l.llm.mode) || 'translate';
  $('#locKey').value = (l.llm && l.llm.api_key) || '';
  $('#locBase').value = (l.llm && l.llm.base_url) || '';
  $('#locModel').value = (l.llm && l.llm.model) || '';
  $('#locEnabled').checked = !!(l.llm && l.llm.enabled);

  const f = CONFIG.filters || {};
  $('#fltLangs').value = (f.languages || []).join(',');
  $('#fltBlockOfficial').checked = f.block_official_channels !== false;
  $('#fltOfficial').value = (f.official_channels || []).join(',');
  $('#fltChannels').value = (f.blocked_channels || []).join(',');
  $('#fltCreators').value = (f.blocked_creators || []).join(',');
  $('#fltTopics').value = (f.blocked_topics || []).join(',');
  $('#fltDescs').value = (f.blocked_descriptions || []).join(',');
  $('#fltPatterns').value = (f.blocked_patterns || []).join(',');

  const m = CONFIG.metadata || {};
  $('#mdEnabled').checked = m.enabled !== false;
  $('#mdTitle').checked = m.title !== false;
  $('#mdDesc').checked = m.description !== false;
  $('#mdTags').checked = m.tags !== false;
  $('#mdTagCount').value = m.tag_count ?? 8;
  $('#mdMaxDesc').value = m.max_desc_chars ?? 500;
  $('#mdLocalFallback').checked = m.local_fallback !== false;
  $('#upKeepStatic').checked = (CONFIG.upload || {}).smart_tag_keep_static !== false;

  const col = CONFIG.collections || {};
  $('#colEnabled').checked = col.enabled !== false;
  $('#colAutoCreate').checked = col.auto_create !== false;
  $('#colMatchDesc').checked = !!col.match_desc;

  const nt = CONFIG.notify || {};
  $('#ntEnabled').checked = !!nt.enabled;
  $('#ntPreset').value = nt.preset || 'raw';
  $('#ntWebhook').value = nt.webhook || '';
  $('#ntChatId').value = nt.telegram_chat_id || '';
  $('#ntEvents').value = (nt.events || []).join(',');
  $('#ntDailyLimit').value = u.daily_limit ?? 0;
  $('#ntRoll24').value = u.rolling_24h_limit ?? 0;
  $('#ntAutoDaily').value = u.auto_daily_limit ?? 0;
  $('#ntMinInterval').value = u.min_interval_minutes ?? 0;
  $('#ntHours').value = u.publish_hours || '';
  $('#ntAutoQr').checked = !!u.auto_qr_login;
  $('#dmActiveHours').value = (CONFIG.daemon || {}).active_hours || '';

  const sec = CONFIG.sections || {};
  $('#secEnabled').checked = sec.enabled !== false;
  $('#secPerRound').value = sec.per_round ?? 4;
  $('#secQueriesPerPass').value = sec.queries_per_pass ?? 2;
  $('#secDiscoveryInterval').value = sec.discovery_interval_minutes ?? 30;
  $('#secBacklog').value = sec.backlog_per_section ?? 8;
  $('#secCandidateAge').value = sec.candidate_max_age_days ?? 2;

  renderChannels();
  renderColRules();
  renderSecRules();

  // 基准线：上次保存后磁盘上的配置（算变更清单用）
  BASELINE = JSON.parse(JSON.stringify(CONFIG));
  renderSaveState();
}

function renderColRules() {
  const list = (CONFIG.collections || {}).rules || [];
  $('#colRules').innerHTML = list.length ? list.map((r, i) => `
    <div class="ch" data-i="${i}">
      <input type="text" class="r-name" placeholder="合集名" value="${esc(r.name || '')}">
      <input type="text" class="r-match" placeholder="匹配词(逗号分隔)" value="${esc((r.match || []).join(','))}">
      <input type="text" class="r-src" placeholder="来源词(逗号分隔)" value="${esc((r.source_contains || []).join(','))}">
      <button class="del" title="删除">✕</button>
    </div>`).join('')
    : '<div class="empty">还没有规则，点右上角「+ 添加规则」</div>';
}

function collectColRules() {
  return $$('#colRules .ch').map((el) => ({
    name: el.querySelector('.r-name').value.trim(),
    match: splitList(el.querySelector('.r-match').value),
    source_contains: splitList(el.querySelector('.r-src').value),
  })).filter((r) => r.name);
}

let TIDS = [];

async function loadTids() {
  try {
    const d = await api('/api/tids');
    TIDS = d.items || [];
  } catch (e) { TIDS = []; }
}

function renderChannels() {
  const list = (CONFIG.channels || []);
  $('#channels').innerHTML = list.length ? list.map((c, i) => `
    <div class="ch" data-i="${i}">
      <input type="checkbox" class="c-enabled" ${c.enabled !== false ? 'checked' : ''} title="启用">
      <input type="text" class="c-name" placeholder="频道名称" value="${esc(c.name || '')}">
      <input type="text" class="c-id" placeholder="@handle 或 UC..." value="${esc(c.id || '')}">
      <input type="number" class="c-max" placeholder="数量" value="${esc(c.max_items ?? 3)}" min="1">
      <input type="text" class="c-skip" placeholder="过滤词(逗号分隔)" value="${esc((c.skip_keywords || []).join(','))}">
      <button class="del" title="删除">✕</button>
    </div>`).join('')
    : '<div class="empty">还没有订阅频道，点右上角「+ 添加频道」</div>';
}

function collectChannels() {
  return $$('#channels .ch').map((el) => ({
    name: el.querySelector('.c-name').value.trim(),
    id: el.querySelector('.c-id').value.trim(),
    enabled: el.querySelector('.c-enabled').checked,
    max_items: parseInt(el.querySelector('.c-max').value, 10) || 3,
    skip_keywords: el.querySelector('.c-skip').value.split(',').map((s) => s.trim()).filter(Boolean),
  }));
}

// ── 栏目 ──────────────────────────────────────────────────────
const SEC_WINDOWS = [
  ['', '（不限制）'],
  ['today', '今天'],
  ['week', '最近一周'],
  ['month', '最近一月'],
  ['year', '今年'],
];

function renderSecRules() {
  const s = CONFIG.sections || {};
  const list = s.rules || [];
  const box = $('#secRules');
  if (!box) return;
  box.innerHTML = list.length ? list.map((r, i) => `
    <div class="sec-rule" data-i="${i}">
      <button class="sec-del" title="删除这个栏目">✕</button>
      <div class="grid">
        <label>名称<input class="s-name" value="${esc(r.name || '')}"></label>
        <label>每日配额<input class="s-limit" type="number" min="0" step="1" value="${esc(r.daily_limit ?? 15)}"></label>
        <label>时间窗<select class="s-window">${SEC_WINDOWS.map(([v, t]) =>
          `<option value="${v}"${(r.window || '') === v ? ' selected' : ''}>${t}</option>`).join('')}</select></label>
        <label>最低播放量<input class="s-minviews" type="number" min="0" step="1000" value="${esc(r.min_views ?? 0)}"></label>
        <label>最大天数<input class="s-maxage" type="number" min="0" step="1" value="${esc(r.max_age_days ?? 0)}"></label>
        <label>最短时长（秒）<input class="s-mindur" type="number" min="0" step="30" value="${esc(r.min_duration ?? 0)}"></label>
        <label>最长时长（秒）<input class="s-maxdur" type="number" min="0" step="300" value="${esc(r.max_duration ?? 0)}"></label>
      </div>
      <div class="grid">
        <label class="wide">查询词（逗号分隔）<input class="s-queries" value="${esc((r.queries || []).join(','))}"></label>
        <label class="wide">排除的官方频道（逗号分隔）<input class="s-exclude" value="${esc((r.exclude_channels || []).join(','))}"></label>
        <label class="wide">标题跳过词（逗号分隔）<input class="s-skip" value="${esc((r.skip_keywords || []).join(','))}"></label>
      </div>
    </div>`).join('')
    : '<div class="empty">还没有栏目，点右上角「+ 添加栏目」</div>';
}

function collectSections() {
  const s = CONFIG.sections || {};
  return {
    enabled: $('#secEnabled').checked,
    per_round: parseInt($('#secPerRound').value, 10) || 4,
    discovery_interval_minutes: parseInt($('#secDiscoveryInterval').value, 10) || 0,
    queries_per_pass: parseInt($('#secQueriesPerPass').value, 10) || 2,
    backlog_per_section: parseInt($('#secBacklog').value, 10) || 8,
    candidate_max_age_days: parseInt($('#secCandidateAge').value, 10) || 0,
    rules: $$('#secRules .sec-rule').map((el) => ({
      name: el.querySelector('.s-name').value.trim(),
      daily_limit: parseInt(el.querySelector('.s-limit').value, 10) || 0,
      window: el.querySelector('.s-window').value,
      min_views: parseInt(el.querySelector('.s-minviews').value, 10) || 0,
      max_age_days: parseInt(el.querySelector('.s-maxage').value, 10) || 0,
      min_duration: parseInt(el.querySelector('.s-mindur').value, 10) || 0,
      max_duration: parseInt(el.querySelector('.s-maxdur').value, 10) || 0,
      queries: splitList(el.querySelector('.s-queries').value),
      exclude_channels: splitList(el.querySelector('.s-exclude').value),
      skip_keywords: splitList(el.querySelector('.s-skip').value),
    })).filter((r) => r.name),
  };
}

// ── 配置保存 ──────────────────────────────────────────────────
// BASELINE = 上次保存后磁盘上的配置（算变更清单的基准）
// LAST_SAVE = 最近一次保存改了什么
let BASELINE = null;
let LAST_SAVE = null;

// 把表单状态收集成「**只含被覆盖的键**」的结构。
//
// ⚠️ 关键：不能把整段（比如整个 upload）原样写回 —— 那是页面加载时的旧快照。
//    你要是直接改了 config.yaml，再在面板上动一个别的框，
//    整段回写就会把你手改的部分用旧副本盖回去。
//    只写表单覆盖到的键，服务端做深合并，剩下的保留磁盘上的最新值。
function collectForm() {
  return {
    channels: collectChannels(),
    upload: {
      enabled: $('#upEnabled').checked,
      tid: parseInt($('#upTid').value, 10) || 21,
      subtitle_lan: $('#upLan').value,
      subtitle_sign: $('#upSubSign').checked,
      copyright: parseInt($('#upCopyright').value, 10),
      source: $('#upSource').value,
      tags: splitList($('#upTags').value),
      title_template: $('#upTitle').value,
      desc_template: $('#upDesc').value,
      dynamic: $('#upDynamic').value,
      cover_ratio: $('#upCoverRatio').value.trim() || '16:10',
      cover_from_second: parseInt($('#upCoverSecond').value, 10) || 0,
      upload_retries: parseInt($('#upRetries').value, 10) || 3,
      up_close_danmaku: $('#upCloseDanmaku').checked,
      up_close_reply: $('#upCloseReply').checked,
      smart_tag_keep_static: $('#upKeepStatic').checked,
      daily_limit: parseInt($('#ntDailyLimit').value, 10) || 0,
      rolling_24h_limit: parseInt($('#ntRoll24').value, 10) || 0,
      auto_daily_limit: parseInt($('#ntAutoDaily').value, 10) || 0,
      min_interval_minutes: parseInt($('#ntMinInterval').value, 10) || 0,
      publish_hours: $('#ntHours').value.trim(),
      auto_qr_login: $('#ntAutoQr').checked,
    },
    localize: {
      language: $('#locLang').value.trim() || null,
      llm: {
        enabled: $('#locEnabled').checked,
        api_key: $('#locKey').value.trim(),
        base_url: $('#locBase').value.trim(),
        model: $('#locModel').value.trim(),
        mode: $('#locMode').value,
      },
    },
    filters: {
      languages: splitList($('#fltLangs').value),
      block_official_channels: $('#fltBlockOfficial').checked,
      official_channels: splitList($('#fltOfficial').value),
      blocked_channels: splitList($('#fltChannels').value),
      blocked_creators: splitList($('#fltCreators').value),
      blocked_topics: splitList($('#fltTopics').value),
      blocked_descriptions: splitList($('#fltDescs').value),
      blocked_patterns: splitList($('#fltPatterns').value),
    },
    metadata: {
      enabled: $('#mdEnabled').checked,
      title: $('#mdTitle').checked,
      description: $('#mdDesc').checked,
      tags: $('#mdTags').checked,
      tag_count: parseInt($('#mdTagCount').value, 10) || 8,
      max_desc_chars: parseInt($('#mdMaxDesc').value, 10) || 500,
      local_fallback: $('#mdLocalFallback').checked,
    },
    collections: {
      enabled: $('#colEnabled').checked,
      auto_create: $('#colAutoCreate').checked,
      match_desc: $('#colMatchDesc').checked,
      rules: collectColRules(),
    },
    notify: {
      enabled: $('#ntEnabled').checked,
      webhook: $('#ntWebhook').value.trim(),
      preset: $('#ntPreset').value,
      telegram_chat_id: $('#ntChatId').value.trim(),
      events: splitList($('#ntEvents').value),
    },
    daemon: {
      active_hours: $('#dmActiveHours').value.trim(),
    },
    sections: collectSections(),
  };
}

// ── 变更清单 ──────────────────────────────────────────────────
function flatten(obj, prefix, out) {
  if (Array.isArray(obj)) { out[prefix] = obj; return out; }
  if (obj && typeof obj === 'object') {
    const keys = Object.keys(obj);
    if (!keys.length) { out[prefix] = {}; return out; }
    for (const k of keys) flatten(obj[k], prefix ? prefix + '.' + k : k, out);
    return out;
  }
  out[prefix] = obj;
  return out;
}

function fmtVal(v) {
  if (v === undefined) return '（无）';
  if (v === null) return '（空）';
  if (Array.isArray(v)) return '[' + v.length + ' 项]';
  if (v === '') return '（空）';
  const s = typeof v === 'object' ? JSON.stringify(v) : String(v);
  return s.length > 50 ? s.slice(0, 50) + '…' : s;
}

// 栏目规则单独按字段比，出来的清单才看得懂
const SEC_FIELDS = [
  ['name', '名称'], ['daily_limit', '每日配额'], ['window', '时间窗'],
  ['min_views', '最低播放量'], ['max_age_days', '最大天数'],
  ['min_duration', '最短时长'], ['max_duration', '最长时长'],
  ['queries', '查询词'], ['exclude_channels', '排除官方频道'],
  ['skip_keywords', '标题跳过词'],
];

function diffSecRules(oldRules, newRules) {
  const out = [];
  const n = Math.max((oldRules || []).length, (newRules || []).length);
  for (let i = 0; i < n; i++) {
    const o = (oldRules || [])[i] || {};
    const w = (newRules || [])[i] || {};
    const label = '栏目「' + (w.name || o.name || (i + 1)) + '」';
    if (!o.name && w.name) {
      out.push({ path: label, from: '（不存在）', to: '（已添加）' });
      continue;
    }
    if (o.name && !w.name) {
      out.push({ path: label, from: '（已存在）', to: '（已删除）' });
      continue;
    }
    for (const [k, lbl] of SEC_FIELDS) {
      const a = o[k], b = w[k];
      if (JSON.stringify(a === undefined ? null : a)
          !== JSON.stringify(b === undefined ? null : b)) {
        out.push({ path: label + ' ' + lbl, from: fmtVal(a), to: fmtVal(b) });
      }
    }
  }
  return out;
}

// 只比表单覆盖到的路径；baseline 里有、form 里没有的（被删掉的）也算变更
function diffForm(baseline, form) {
  if (!baseline) return [];
  const fb = flatten(form, '', {});
  const fa = flatten(baseline, '', {});
  const out = [];
  for (const k of Object.keys(fb)) {
    if (k === 'sections.rules') {
      out.push(...diffSecRules(
        (baseline.sections || {}).rules, (form.sections || {}).rules));
      continue;
    }
    const a = fa[k], b = fb[k];
    if (JSON.stringify(a === undefined ? null : a)
        !== JSON.stringify(b === undefined ? null : b)) {
      out.push({ path: k, from: fmtVal(a), to: fmtVal(b) });
    }
  }
  return out;
}

function renderSaveState() {
  const el = $('#cfgSaveState');
  if (!el) return;
  const btn = $('#cfgDiffBtn');
  if (LAST_SAVE) {
    const n = LAST_SAVE.changes.length;
    el.className = 'cfg-state saved';
    el.textContent = n
      ? '✅ 已自动保存 · 刚改了 ' + n + ' 项（' + LAST_SAVE.at + '）'
      : '✅ 配置已保存（' + LAST_SAVE.at + '）';
    if (btn) btn.hidden = !n;
  } else {
    el.className = 'cfg-state';
    el.textContent = '配置改动会自动保存';
    if (btn) btn.hidden = true;
  }
}

function renderDiff() {
  const box = $('#cfgDiff');
  if (!box) return;
  const ch = (LAST_SAVE && LAST_SAVE.changes) || [];
  if (!ch.length) { box.hidden = true; return; }
  box.hidden = false;
  box.innerHTML = '<h3>最近一次保存改了 ' + ch.length + ' 项</h3><ul>'
    + ch.map((c) => '<li><span class="k">' + esc(c.path) + '</span>：'
      + '<span class="old">' + esc(c.from) + '</span> → '
      + '<span class="new">' + esc(c.to) + '</span></li>').join('')
    + '</ul>';
}

async function saveConfig(opts) {
  const manual = !!(opts && opts.manual);
  const el = $('#cfgSaveState');
  const form = collectForm();
  const changes = diffForm(BASELINE, form);
  if (manual && !changes.length) {
    toast('没有改动', '');
    return;
  }
  if (el) { el.className = 'cfg-state saving'; el.textContent = '保存中…'; }
  try {
    // 保存前重新读一次磁盘上的最新配置。
    // 这样「你自己改过 config.yaml」的部分不会被面板的旧副本覆盖掉。
    await api('/api/config', { method: 'PUT', body: form });
    CONFIG = await api('/api/config');
    BASELINE = JSON.parse(JSON.stringify(CONFIG));
    LAST_SAVE = {
      at: new Date().toLocaleTimeString('zh-CN', { hour12: false }),
      changes: changes,
    };
    renderSaveState();
    renderDiff();
    toast(manual ? ('已保存 ' + changes.length + ' 项改动') : '配置已自动保存', 'ok');
  } catch (e) {
    if (el) { el.className = 'cfg-state err'; el.textContent = '保存失败：' + e; }
    toast('保存失败: ' + e, 'err');
    throw e;
  }
}

// ── 操作 ──────────────────────────────────────────────────
const ACTIONS = {
  async run() {
    const d = await api('/api/run', { method: 'POST', body: {} });
    toast(d.ok ? '已在后台开始运行' : '已有任务在跑', d.ok ? 'ok' : '');
    watchJob('run');
  },
  async discover() {
    const d = await api('/api/run', { method: 'POST', body: { discoverOnly: true } });
    toast(d.ok ? '已触发' : '已有任务在跑');
    watchJob('run');
  },
  async clean() {
    const d = await api('/api/clean', { method: 'POST', body: {} });
    toast(d.ok ? '清理已开始' : '已有任务在跑');
    watchJob('clean');
  },
  async sweep() {
    const d = await api('/api/proxy/sweep', { method: 'POST', body: {} });
    toast(d.ok ? '正在扫描节点…' : '已有任务在跑');
    watchJob('sweep');
  },
  async 'process-url'() {
    const url = $('#processUrl').value.trim();
    if (!url) { toast('先填个 YouTube 链接', 'err'); return; }
    const noUpload = $('#processNoUpload').checked;
    const d = await api('/api/process-url', {
      method: 'POST',
      body: { url, upload: !noUpload, force: true },
    });
    toast(noUpload ? '已在后台处理（不投稿）' : (d.ok ? '已加入处理队列' : '已有任务在跑'));
    watchJob('process:' + url);
  },
  async login() {
    const d = await api('/api/login/qr', { method: 'POST', body: {} });
    $('#loginCard').classList.remove('hidden');
    $('#qrBox').innerHTML = d.qr_png_base64
      ? `<img src="data:image/png;base64,${d.qr_png_base64}" alt="二维码">` : '二维码生成失败';
    $('#qrLink').href = d.url || '#';
    $('#qrState').textContent = '等待扫码…';
    pollLogin();
  },
  'login-close'() {
    $('#loginCard').classList.add('hidden');
    clearInterval(LOGIN_TIMER); LOGIN_TIMER = null;
  },
  async 'ch-add'() {
    CONFIG.channels = CONFIG.channels || [];
    CONFIG.channels.push({ name: '新频道', id: '', enabled: true, max_items: 3, skip_keywords: [] });
    renderChannels();
    await saveConfig();
  },
  async 'col-add'() {
    CONFIG.collections = CONFIG.collections || {};
    CONFIG.collections.rules = CONFIG.collections.rules || [];
    CONFIG.collections.rules.push({ name: '新合集', match: [], source_contains: [] });
    renderColRules();
    await saveConfig();
  },
  async 'sec-add'() {
    CONFIG.sections = CONFIG.sections || {};
    CONFIG.sections.rules = CONFIG.sections.rules || [];
    CONFIG.sections.rules.push({
      name: '新栏目', daily_limit: 15, window: 'month',
      min_views: 3000, max_age_days: 30,
      min_duration: 120, max_duration: 5400,
      queries: [], exclude_channels: [], skip_keywords: [],
    });
    renderSecRules();
    await saveConfig();
  },
  async 'cfg-save'() {
    await saveConfig({ manual: true });
  },
  async 'cfg-diff'() {
    const box = $('#cfgDiff');
    if (!box) return;
    box.hidden = !box.hidden;
  },
  async 'daemon-start'() {
    // 不传 interval：后端会用配置里的 daemon.interval
    const d = await api('/api/daemon/start', { method: 'POST', body: {} });
    toast(d.ok ? '守护进程已启动' : ('没启动：' + (d.reason || '未知')), d.ok ? 'ok' : 'err');
    setTimeout(refreshStatus, 1500);
  },
  async 'notify-test'() {
    const d = await api('/api/notify/test', { method: 'POST', body: {} });
    toast(d.ok ? (d.detail || '测试通知已发送')
               : ('没发出去：' + (d.reason || '未知')), d.ok ? 'ok' : 'err');
  },
  async 'resub'(el) {
    const vid = el && el.dataset && el.dataset.vid;
    if (!vid) return;
    const d = await api('/api/subtitle', { method: 'POST', body: { video_id: vid } });
    toast(d.ok ? ('已开始重做字幕：' + vid)
               : ('没启动：' + (d.reason || '未知')), d.ok ? 'ok' : 'err');
    setTimeout(refreshStatus, 1500);
  },
  async 'daemon-pause'() {
    const d = await api('/api/daemon/pause', { method: 'POST', body: {} });
    toast(d.ok ? (d.detail || '已请求暂停')
               : ('没暂停成功：' + (d.reason || '未知')), d.ok ? 'ok' : 'err');
    setTimeout(refreshStatus, 1500);
  },
  async 'daemon-resume'() {
    const d = await api('/api/daemon/resume', { method: 'POST', body: {} });
    toast(d.ok ? (d.detail || '已恢复')
               : ('没恢复成功：' + (d.reason || '未知')), d.ok ? 'ok' : 'err');
    setTimeout(refreshStatus, 1500);
  },
  async 'daemon-stop'() {
    const d = await api('/api/daemon/stop', { method: 'POST', body: {} });
    toast(d.ok ? (d.detail || '已请求守护进程退出')
               : ('没停掉：' + (d.reason || '未知')), d.ok ? 'ok' : 'err');
    setTimeout(refreshStatus, 1500);
  },
  async 'daemon-once'() {
    const d = await api('/api/daemon/start', { method: 'POST', body: {} });
    toast(d.ok ? '已触发一轮' : '已在运行中', d.ok ? 'ok' : '');
    setTimeout(refreshStatus, 1500);
  },
  async 'daemon-stop-all'() {
    const d = await api('/api/daemon/stop-all', { method: 'POST', body: {} });
    const lines = (d.steps || []).join('\n');
    toast(d.ok ? '全部停止已下达' : ('部分没停成功：\n' + lines), d.ok ? 'ok' : 'err');
    setTimeout(refreshStatus, 1500);
  },
  async 'daemon-start-all'() {
    const d = await api('/api/daemon/start-all', { method: 'POST', body: {} });
    const lines = (d.steps || []).join('\n');
    toast(d.ok ? '已全部启动' : ('部分没启动成功：\n' + lines), d.ok ? 'ok' : 'err');
    setTimeout(refreshStatus, 1500);
  },
  async backfill(el) {
    const scope = (el && el.dataset && el.dataset.scope) || 'all';
    const names = {
      failed: '失败的', pending: '排队中的', stuck: '卡住的', all: '全部',
    };
    if (!window.confirm('开始补档「' + (names[scope] || scope) + '」？\n'
      + '会重新走一遍下载→转码→字幕→投稿，投稿仍受 B 站限频约束。')) {
      return;
    }
    const d = await api('/api/backfill', { method: 'POST', body: { scope } });
    if (!d.ok) {
      toast(d.reason || '补档没启动', 'err');
      return;
    }
    toast('补档已开始', 'ok');
    watchJob('run');
  },
  async refresh() { await refreshStatus(); await loadManifest(); },
  async logs() { await loadLogs(); },

  async 'smart-preview'() {
    const text = ($('#smartText').value || '').trim();
    if (!text) { toast('先描述一下你想要什么视频', 'err'); return; }
    $('#smartOut').textContent = '正在解析并检索…（要拉每个候选的上传日期，可能要一两分钟）';
    const d = await api('/api/smart', { method: 'POST', body: { text, confirm: false } });
    if (!d.ok) { $('#smartOut').textContent = '已有任务在跑，等它结束'; return; }
    watchSmart(text, false);
  },
  async 'smart-confirm'() {
    const text = ($('#smartText').value || '').trim();
    if (!text) { toast('先描述一下你想要什么视频', 'err'); return; }
    if (!confirm('确认把这些视频加进采集队列？之后会下载 → 本地化 → 投稿。')) return;
    $('#smartOut').textContent = '正在解析并检索…';
    const d = await api('/api/smart', { method: 'POST', body: { text, confirm: true } });
    if (!d.ok) { $('#smartOut').textContent = '已有任务在跑，等它结束'; return; }
    watchSmart(text, true);
  },
};

function watchSmart(text, confirm) {
  const tick = async () => {
    try {
      const s = await api('/api/status');
      const job = (s.jobs || {}).smart;
      if (!job || job.state === 'running') {
        $('#smartOut').textContent = '正在解析并检索…（要拉每个候选的上传日期，可能要一两分钟）';
        setTimeout(tick, 2000);
        return;
      }
      if (job.state === 'failed') {
        $('#smartOut').textContent = '失败：' + (job.error || '');
        return;
      }
      const r = job.result || {};
      const it = r.intent || {};
      const items = r.items || [];
      let out = '';
      out += `理解：${it.topic || ''}${it.search_query && it.search_query !== it.topic ? '（检索词 ' + it.search_query + '）' : ''}\n`;
      out += `条件：${it.max_age_days ? '最近 ' + it.max_age_days + ' 天内' : '不限时间'}`;
      out += `${it.min_views ? ' · 播放量 ≥ ' + it.min_views.toLocaleString() : ''}`;
      out += ` · 上限 ${it.limit} 条\n`;
      if (it.reason) out += `说明：${it.reason}\n`;
      out += `找到 ${items.length} 条\n\n`;
      items.forEach((v, i) => {
        out += `${String(i + 1).padStart(2)}. ${(v.views || 0).toLocaleString()} 播放`;
        out += `  ${v.published || '?'}  ${v.title}\n`;
        out += `    ${v.channel || ''}  ${v.url}\n`;
      });
      if (r.added) out += `\n✅ 已把 ${r.added} 条加进队列，等 run / 守护进程处理`;
      $('#smartOut').textContent = out;
      await refreshStatus();
    } catch (e) {
      $('#smartOut').textContent = '出错了：' + e.message;
    }
  };
  tick();
}

function watchJob(key) {
  const tick = async () => {
    try {
      const s = await api('/api/status');
      const job = (s.jobs || {})[key];
      if (!job || job.state === 'running') {
        $('#actionOut').textContent = `任务 ${key} 运行中…`;
        setTimeout(tick, 1500);
        return;
      }
      $('#actionOut').textContent = job.state === 'failed'
        ? `任务失败: ${job.error}`
        : `任务完成: ${JSON.stringify(job.result ?? {})}`;
      toast(job.state === 'failed' ? '任务失败' : '任务完成',
        job.state === 'failed' ? 'err' : 'ok');
      await refreshStatus();
      await loadManifest();
    } catch (e) {
      toast(String(e), 'err');
    }
  };
  tick();
}

function pollLogin() {
  clearInterval(LOGIN_TIMER);
  LOGIN_TIMER = setInterval(async () => {
    try {
      const st = await api('/api/login/status');
      const el = $('#qrState');
      if (st.state === 'waiting') { el.textContent = '等待扫码…'; el.className = 'qr-state'; }
      else if (st.state === 'scanned') { el.textContent = '已扫码，请在 App 上点「确认登录」'; el.className = 'qr-state ok'; }
      else if (st.state === 'success') {
        el.textContent = '登录成功！'; el.className = 'qr-state ok';
        clearInterval(LOGIN_TIMER); LOGIN_TIMER = null;
        toast('B站登录成功', 'ok');
        refreshStatus();
      } else if (st.state === 'expired' || st.state === 'rotated') {
        const q = await api('/api/login/qr');
        if (q.qr_png_base64) $('#qrBox').innerHTML = `<img src="data:image/png;base64,${q.qr_png_base64}" alt="二维码">`;
        if (q.url) $('#qrLink').href = q.url;
        el.textContent = '二维码已刷新，等待扫码…'; el.className = 'qr-state';
      }
    } catch (e) { /* 忽略瞬时错误 */ }
  }, 2000);
}

// ── 记录与日志 ────────────────────────────────────────────
async function loadManifest() {
  try {
    const d = await api('/api/manifest');
    const tb = $('#manifest tbody');
    tb.innerHTML = (d.items || []).length ? d.items.map((m) => `<tr>
        <td>${esc(m.title)}</td>
        <td>${m.bvid ? `<a href="${esc(m.url)}" target="_blank">${esc(m.bvid)}</a>` : '-'}</td>
        <td><a href="${esc(m.source_url)}" target="_blank">源链接</a></td>
        <td>${m.subtitle_uploaded ? '✅ 已挂载' : '—'}</td>
        <td>${esc(m.published_at || '')}</td>
      </tr>`).join('')
      : '<tr><td colspan="5" class="empty">还没有投稿记录</td></tr>';
  } catch (e) { console.error(e); }
}

async function loadLogs() {
  try {
    const d = await api('/api/logs?tail=200');
    const el = $('#logs');
    el.textContent = (d.lines || []).join('\n') || '（暂无日志）';
    el.scrollTop = el.scrollHeight;
  } catch (e) { console.error(e); }
}

// ── 事件绑定 ──────────────────────────────────────────────
document.addEventListener('click', async (e) => {
  const act = e.target.dataset && e.target.dataset.act;
  if (act && ACTIONS[act]) {
    e.preventDefault();
    try { await ACTIONS[act](e.target); } catch (err) { toast(String(err), 'err'); }
  }
  if (e.target.classList && (e.target.classList.contains('del')
                             || e.target.classList.contains('sec-del'))) {
    const row = e.target.closest('.ch, .sec-rule');
    if (!row) return;
    const i = parseInt(row.dataset.i, 10);
    if (row.closest('#colRules')) {
      CONFIG.collections.rules.splice(i, 1);
      renderColRules();
    } else if (row.closest('#secRules')) {
      CONFIG.sections.rules.splice(i, 1);
      renderSecRules();
    } else {
      CONFIG.channels.splice(i, 1);
      renderChannels();
    }
    // 删完立刻存盘 —— 不然只是改了内存里的副本，关掉页面就没了
    saveConfig().catch((err) => toast(String(err), 'err'));
  }
});

// 哪些输入框属于「配置」，改了就该存盘。
// ⚠️ 以前只认 up/loc/md/col 四个前缀，
//    结果「规避规则」(flt*) 和「通知与限频」(nt*) 改完根本不落盘 ——
//    关掉页面就丢了。频道/合集/栏目规则里的输入框没有 id，用 class 认。
function isConfigField(el) {
  const id = el.id || '';
  if (id && (id.startsWith('up') || id.startsWith('loc') || id.startsWith('md')
             || id.startsWith('col') || id.startsWith('sec')
             || id.startsWith('nt') || id.startsWith('flt')
             || id.startsWith('dm'))) {
    return true;
  }
  const cls = String(el.className || '');
  return /(^|\s)(c-|r-|s-)/.test(cls) && !!el.closest('.ch, .sec-rule');
}

document.addEventListener('change', (e) => {
  if (!isConfigField(e.target)) return;
  saveConfig().catch((err) => toast(String(err), 'err'));
});

document.addEventListener('keydown', (e) => {
  if (e.key === 'Enter' && e.target.id === 'processUrl') ACTIONS['process-url']();
});

// ── 启动 ──────────────────────────────────────────────────
(async function init() {
  await loadTids();
  await loadConfig();
  await refreshStatus();
  await loadManifest();
  await loadLogs();
  POLL_TIMER = setInterval(refreshStatus, 5000);
  setInterval(loadLogs, 15000);
})();
