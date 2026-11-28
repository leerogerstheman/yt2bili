/* Web 前端的单元测试（纯逻辑，不开浏览器）。
 *
 * 用 vm 把 app.js 加载到一个带 DOM 桩的沙箱里，然后测：
 *   1) diffForm 能算出改了什么
 *   2) diffSecRules 给出人看得懂的标签
 *   3) loadConfig -> collectForm 往返：只带表单覆盖到的键
 *      （这是「不覆盖用户手改的 config.yaml」的关键）
 *   4) 自动保存覆盖到所有配置类输入框（含以前漏掉的 flt 和 nt 两组）
 *
 * 用法：node scripts\test_webui.mjs
 */
import fs from 'node:fs';
import vm from 'node:vm';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const APP = path.join(ROOT, 'yt2bili', 'web', 'static', 'app.js');

let OK = 0, FAIL = 0;
function check(label, cond, detail = '') {
  if (cond) { OK++; console.log(`  ✅ ${label}` + (detail ? `  ${detail}` : '')); }
  else { FAIL++; console.log(`  ❌ ${label}  ${detail}`); }
}

// ── 被测的配置（模拟 /api/config 的返回）────────────────────
const API_CFG = {
  upload: {
    enabled: true, tid: 23, subtitle_lan: 'zh', subtitle_sign: false,
    copyright: 2, source: '转载自 YouTube', tags: ['科技', '科普'],
    title_template: '{title}', desc_template: '{title}\n\n{url}',
    dynamic: '', cover_ratio: '16:10', cover_from_second: 3,
    upload_retries: 3, up_close_danmaku: false, up_close_reply: false,
    smart_tag_keep_static: true, daily_limit: 0, rolling_24h_limit: 55,
    min_interval_minutes: 4, publish_hours: '', auto_qr_login: false,
    // ↓ 这两个面板上**没有**控件：保存时绝不能被面板的旧快照盖回去
    no_reprint: 0, open_elec: 0, credential_file: 'D:\\yt2bili\\credentials.json',
  },
  localize: {
    language: 'en',
    llm: { enabled: true, api_key: 'sk-test', base_url: 'https://api.x/v1',
           model: 'M3', mode: 'translate' },
    // ↓ 面板上没有的字幕参数
    engine: 'transformers', model: 'openai/whisper-large-v3-turbo',
  },
  filters: { blocked_channels: [], blocked_creators: [], blocked_topics: ['广告'],
             blocked_descriptions: [], blocked_patterns: [],
             languages: ['en', 'ja'], block_official_channels: true,
             official_channels: [] },
  metadata: { enabled: true, title: true, description: true, tags: true,
              tag_count: 8, max_desc_chars: 500, local_fallback: true },
  collections: { enabled: true, auto_create: true, match_desc: false,
                 rules: [{ name: '炉石', match: ['炉石'], source_contains: [] }] },
  notify: { enabled: false, webhook: 'https://example.com/hook', preset: 'raw',
            telegram_chat_id: '', events: ['publish_ok', 'skip'] },
  sections: {
    enabled: true, per_round: 4, discovery_interval_minutes: 30,
    queries_per_pass: 2, backlog_per_section: 8, candidate_max_age_days: 2,
    rules: [{ name: '热点', daily_limit: 15, window: 'month',
              min_views: 8000, max_age_days: 7, min_duration: 120,
              max_duration: 5400, queries: ['AI tools'],
              exclude_channels: [], skip_keywords: [] }],
  },
};

// ── DOM 桩 ────────────────────────────────────────────────
function makeEl(id) {
  return {
    id,
    value: '', checked: false, innerHTML: '', textContent: '',
    className: '', dataset: {}, options: [],
    closest() { return null; },
    querySelector() { return null; },
    querySelectorAll() { return []; },
  };
}
const EL = {};
function $(sel) {
  const id = String(sel).replace('#', '');
  if (!EL[id]) EL[id] = makeEl(id);
  return EL[id];
}
function $$(sel) {
  const s = String(sel);
  if (s.includes('sec-rule')) {
    return (API_CFG.sections?.rules || []).map((r) => {
      const fields = {
        's-name': r.name ?? '',
        's-limit': String(r.daily_limit ?? 0),
        's-window': r.window ?? '',
        's-minviews': String(r.min_views ?? 0),
        's-maxage': String(r.max_age_days ?? 0),
        's-mindur': String(r.min_duration ?? 0),
        's-maxdur': String(r.max_duration ?? 0),
        's-queries': (r.queries || []).join(','),
        's-exclude': (r.exclude_channels || []).join(','),
        's-skip': (r.skip_keywords || []).join(','),
      };
      return { querySelector: (q) => ({ value: fields[String(q).replace('.', '')] ?? '' }) };
    });
  }
  return [];
}

const listeners = {};
const doc = {
  addEventListener(type, fn) { (listeners[type] ||= []).push(fn); },
  querySelector: $,
  querySelectorAll: $$,
};
const ctx = {
  document: doc,
  window: {},
  console,
  fetch: () => Promise.resolve({ ok: true, json: () => Promise.resolve(API_CFG) }),
  setInterval: () => 0,
  clearInterval: () => {},
  setTimeout: () => 0,
  clearTimeout: () => {},
  Date, Math, JSON, Object, Array, String, Number, Boolean, parseInt, parseFloat,
};
ctx.globalThis = ctx;
vm.createContext(ctx);

const src = fs.readFileSync(APP, 'utf8');
vm.runInContext(src, ctx, { filename: 'app.js' });

console.log('=== Web 前端逻辑 ===\n');

console.log('[1] 差异计算');
const BASE = {
  upload: { tid: 21, cover_from_second: 3, tags: ['科技'] },
  metadata: { tag_count: 8 },
  sections: {
    enabled: true,
    rules: [{ name: '热点', daily_limit: 15, queries: ['AI tools'] }],
  },
};
let d = ctx.diffForm(BASE, {
  upload: { tid: 21, cover_from_second: 3, tags: ['科技'] },
  metadata: { tag_count: 8 },
  sections: { enabled: true, rules: [{ name: '热点', daily_limit: 15, queries: ['AI tools'] }] },
});
check('没变就不算改动', d.length === 0, JSON.stringify(d));

d = ctx.diffForm(BASE, {
  upload: { tid: 21, cover_from_second: 9, tags: ['科技'] },
  metadata: { tag_count: 8 },
  sections: { enabled: true, rules: [{ name: '热点', daily_limit: 15, queries: ['AI tools'] }] },
});
check('改了一个数就报出来', d.length === 1 && d[0].path === 'upload.cover_from_second',
  JSON.stringify(d));
check('带出旧值和新值', d[0] && String(d[0].from) === '3' && String(d[0].to) === '9',
  JSON.stringify(d[0]));

console.log('\n[2] 栏目规则的差异');
d = ctx.diffSecRules(
  [{ name: '热点', daily_limit: 15, queries: ['a'] }],
  [{ name: '热点', daily_limit: 18, queries: ['a', 'b'] }]);
check('配额变化有可读标签',
  d.some((x) => x.path.includes('热点') && x.path.includes('每日配额') && x.to === '18'),
  JSON.stringify(d));
check('查询词变化也算', d.some((x) => x.path.includes('查询词')), JSON.stringify(d));

d = ctx.diffSecRules([], [{ name: '新栏目', daily_limit: 15 }]);
check('新增栏目能看出来', d.some((x) => x.path.includes('新栏目')), JSON.stringify(d));

d = ctx.diffSecRules([{ name: '旧栏目' }], []);
check('删除栏目能看出来', d.some((x) => x.path.includes('旧栏目')), JSON.stringify(d));

console.log('\n[3] loadConfig -> collectForm 往返');
await ctx.loadConfig();
const form = ctx.collectForm();

check('upload 段带上了表单里的值', form.upload.tid === 23, String(form.upload.tid));
check('upload 没把面板上没有的键带回来',
  !('no_reprint' in form.upload) && !('open_elec' in form.upload)
  && !('credential_file' in form.upload),
  Object.keys(form.upload).join(','));
check('localize 没把面板上没有的键带回来',
  !('engine' in form.localize) && !('model' in form.localize),
  Object.keys(form.localize).join(','));
check('localize.llm 只带表单覆盖的键',
  Object.keys(form.localize.llm).sort().join(',') === 'api_key,base_url,enabled,mode,model',
  Object.keys(form.localize.llm).join(','));
check('filters 五个黑名单字段 + 语言白名单 + 官方排除都在',
  Object.keys(form.filters).length === 8
  && 'languages' in form.filters
  && 'block_official_channels' in form.filters
  && 'official_channels' in form.filters,
  Object.keys(form.filters).join(','));
check('daemon 只带运作时段', form.daemon
  && Object.keys(form.daemon).join(',') === 'active_hours',
  form.daemon ? Object.keys(form.daemon).join(',') : '无');
check('notify 带上了 webhook 和 events',
  form.notify.webhook === 'https://example.com/hook'
  && form.notify.events.length === 2, JSON.stringify(form.notify));
check('sections 段在', !!form.sections);
check('sections 全局参数在',
  form.sections.per_round === 4
  && form.sections.discovery_interval_minutes === 30
  && form.sections.queries_per_pass === 2
  && form.sections.backlog_per_section === 8
  && form.sections.candidate_max_age_days === 2,
  JSON.stringify(form.sections));
check('栏目规则读进来了', form.sections.rules.length === 1
  && form.sections.rules[0].name === '热点', JSON.stringify(form.sections.rules));
check('栏目配额读进来了', form.sections.rules[0].daily_limit === 15);
check('栏目查询词读进来了',
  form.sections.rules[0].queries.join(',') === 'AI tools');
check('栏目时间窗读进来了', form.sections.rules[0].window === 'month');
check('localize.llm.api_key 照旧回传（用户选了保持明文）',
  form.localize.llm.api_key === 'sk-test');

console.log('\n[4] 自动保存覆盖到所有配置类输入框');
const chg = listeners['change'] || [];
check('change 监听器已注册', chg.length >= 1, String(chg.length));
check('nt*（通知/限频）算配置项', ctx.isConfigField(makeEl('ntWebhook')) === true);
check('flt*（规避规则）算配置项', ctx.isConfigField(makeEl('fltTopics')) === true);
check('sec*（栏目）算配置项', ctx.isConfigField(makeEl('secPerRound')) === true);
check('up*（投稿）算配置项', ctx.isConfigField(makeEl('upTid')) === true);
check('智能采集的输入框不算配置项', ctx.isConfigField(makeEl('smartText')) === false);
check('手动处理链接的输入框不算配置项', ctx.isConfigField(makeEl('processUrl')) === false);

console.log('\n[5] 「+ 添加栏目」按钮真的能用');
// 注意：app.js 里 ACTIONS/$/CONFIG 都是 const/let，属于沙箱的词法绑定，
// 外面取不到（只有函数声明能通过 ctx 访问）——所以在沙箱内求值。
check('sec-add 已注册', vm.runInContext('typeof ACTIONS["sec-add"]', ctx) === 'function');
check('cfg-save 已注册', vm.runInContext('typeof ACTIONS["cfg-save"]', ctx) === 'function');
check('cfg-diff 已注册', vm.runInContext('typeof ACTIONS["cfg-diff"]', ctx) === 'function');
await vm.runInContext('ACTIONS["sec-add"]()', ctx);
const secHtml = vm.runInContext(
  "document.querySelector('#secRules').innerHTML", ctx) || '';
check('点完以后栏目规则渲染出来了', secHtml.includes('热点') && secHtml.includes('s-limit'),
  secHtml.slice(0, 80));
check('每个栏目都渲染了配额输入框', secHtml.includes('每日配额') && secHtml.includes('排除的官方频道'),
  secHtml.slice(0, 80));
check('新栏目的输入框也在', secHtml.includes('新栏目'), secHtml.slice(0, 80));

console.log(`\n结果：${OK} 通过 / ${FAIL} 失败`);
process.exit(FAIL ? 1 : 0);
