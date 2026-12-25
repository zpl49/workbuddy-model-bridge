const $ = (id) => document.getElementById(id);
const BUILD = window.BRIDGE_BUILD || 'dev';
let UPSTREAM = [];

function apiFetch(url, opt) {
  const sep = url.includes('?') ? '&' : '?';
  return fetch(url + sep + '_v=' + BUILD + '_' + Date.now(), opt);
}

function esc(s) {
  return String(s).replace(/&/g, '&amp;').replace(/"/g, '&quot;').replace(/</g, '&lt;');
}

function flash(text) {
  const el = $('msg');
  el.textContent = text;
  clearTimeout(flash._t);
  flash._t = setTimeout(() => { el.textContent = ''; }, 3000);
}

function copyRaw(text) {
  navigator.clipboard.writeText(text).then(() => flash('已复制'), () => flash('复制失败'));
}
function copyField(id) { copyRaw($(id).textContent); }

// Models state: SAVED_MODELS/MODELS_REV/INSTANCE_ID mirror the backend. Dirty is
// derived from DOM vs SAVED_MODELS so it can never get stuck suppressing updates.
let SAVED_MODELS = [];
let MODELS_REV = null;
let INSTANCE_ID = null;
let MODELS_PROVISIONAL = false;
let CONFIG_SEQ = 0;
let UPSTREAM_SEQ = 0;

function sameModelTable(cur, next) {
  return cur.length === next.length && cur.every((m, i) => {
    const n = next[i] || {};
    return m.id === (n.id || '') && m.name === (n.name || n.id || '')
      && m.real_model === (n.real_model || null)
      && m.context_window === (n.context_window || 200000);
  });
}

function isModelsDirty() {
  return !sameModelTable(readTable(), SAVED_MODELS);
}

function renderModelState() {
  const el = $('modelstate');
  if (!el) return;
  const dirty = isModelsDirty();
  if (dirty) {
    el.textContent = '有未保存修改（保存后才影响 /v1/models）';
    el.className = 'tip warn';
  } else if (MODELS_PROVISIONAL) {
    el.textContent = '临时列表（保存 Key 后自动换成账号目录，或手动保存固定）';
    el.className = 'tip warn';
  } else {
    el.textContent = '与后端一致 · ' + SAVED_MODELS.length + ' 个';
    el.className = 'tip';
  }
}

function showModelSyncBar(text) {
  const bar = $('modelsyncbar');
  const t = $('modelsynctext');
  if (t) t.textContent = text;
  if (bar) bar.hidden = false;
}

function hideModelSyncBar() {
  const bar = $('modelsyncbar');
  if (bar) bar.hidden = true;
}

async function loadConfig(forceModels) {
  const seq = ++CONFIG_SEQ;
  try {
    const r = await apiFetch('/api/config');
    const d = await r.json();
    if (seq !== CONFIG_SEQ || !r.ok) throw new Error('HTTP ' + r.status);
    const prevInst = INSTANCE_ID;
    INSTANCE_ID = d.instance_id || INSTANCE_ID;
    $('status').textContent = '运行中';
    $('status').className = 'badge ok';
    $('port').textContent = ':' + d.port;
    $('base_url').textContent = d.base_url;
    $('ep_chat').textContent = d.endpoints.chat;
    $('ep_resp').textContent = d.endpoints.responses;
    $('upstream_url').textContent = d.upstream || '—';

    const next = d.models || [];
    const backendChanged = !sameModelTable(next, SAVED_MODELS);
    SAVED_MODELS = next;
    MODELS_REV = d.models_rev != null ? d.models_rev : MODELS_REV;
    MODELS_PROVISIONAL = d.models_provisional === true;

    if (prevInst && prevInst !== d.instance_id) {
      // Bridge restarted: local draft belonged to a dead process. Sync to backend truth.
      renderModels(SAVED_MODELS);
      hideModelSyncBar();
      flash('桥接服务已重启，已同步后端最新模型列表');
      loadUpstream(false);
      loadKeyStatus();
    } else if (forceModels || !isModelsDirty()) {
      if (!sameModelTable(readTable(), SAVED_MODELS)) renderModels(SAVED_MODELS);
      hideModelSyncBar();
    } else if (backendChanged) {
      showModelSyncBar('后端模型列表已变化（当前 ' + SAVED_MODELS.length + ' 个），下方有未保存的本地编辑。');
    }
    renderModelState();
  } catch (e) {
    $('status').textContent = '离线';
    $('status').className = 'badge';
  }
}

function acceptBackendModels() {
  renderModels(SAVED_MODELS);
  hideModelSyncBar();
  renderModelState();
  flash('已同步为后端版本（' + SAVED_MODELS.length + ' 个）');
}

const UPSTREAM_SRC = {
  'account': 'WorkBuddy 账号实时同步',
  'account-cache': '账号内存快照',
  'product.json': 'product.json 回退',
};

async function loadUpstream(refresh) {
  const seq = ++UPSTREAM_SEQ;
  const s = $('upstream');
  const prev = s.value;
  const prevSig = [...s.options].map((o) => o.value).join('|');
  try {
    const r = await apiFetch('/api/upstream-models' + (refresh ? '?refresh=1' : ''));
    const d = await r.json();
    if (seq !== UPSTREAM_SEQ) return;
    UPSTREAM = d.data || [];
    if (!UPSTREAM.length) {
      s.innerHTML = '<option value="">无模型</option>';
      $('srcnote').textContent = d.error ? ('模型列表不可用：' + d.error) : '模型列表不可用';
      $('srcnote').className = 'tip err';
      return;
    }
    const src = UPSTREAM_SRC[d.source] || d.source || '';
    let note = src + ' · ' + UPSTREAM.length + ' 个模型';
    if (d.fetched_at) note += ' · 同步于 ' + new Date(d.fetched_at * 1000).toLocaleTimeString();
    if (d.source === 'account-cache' && d.error) note += ' · 刷新失败，使用内存快照';
    $('srcnote').textContent = note;
    $('srcnote').className = d.source === 'product.json' ? 'tip err' : 'tip';
    const sig = '|' + UPSTREAM.map((m) => m.id).join('|');
    if (prevSig !== sig) {
      s.innerHTML = '<option value="">选择模型…</option>' + UPSTREAM.map((m) => {
        const name = (m.name && m.name !== m.id) ? m.name + ' (' + m.id + ')' : m.id;
        const ctx = m.context_window ? Math.round(m.context_window / 1000) + 'k' : '';
        return '<option value="' + esc(m.id) + '">' + esc(name) + (ctx ? ' · ' + ctx : '') + '</option>';
      }).join('');
    }
    if (prev && [...s.options].some((o) => o.value === prev)) s.value = prev;
  } catch (e) {
    if (seq !== UPSTREAM_SEQ) return;
    s.innerHTML = '<option value="">加载失败</option>';
    $('srcnote').textContent = '加载失败';
    $('srcnote').className = 'tip err';
  }
}

function renderModels(models) {
  $('modelsbody').innerHTML = models.map((m, i) => '<tr>'
    + '<td><input value="' + esc(m.name || m.id || '') + '" placeholder="显示名"></td>'
    + '<td><input value="' + esc(m.id || '') + '" placeholder="模型 ID"></td>'
    + '<td><input value="' + esc(m.real_model ?? '') + '" placeholder="同 ID"></td>'
    + '<td><input value="' + (m.context_window || 200000) + '" type="number"></td>'
    + '<td><button class="danger" onclick="delRow(' + i + ')">删除</button></td>'
    + '</tr>').join('');
  renderModelState();
}

function addRow() {
  const cur = readTable();
  cur.push({ name: '', id: '', real_model: null, context_window: 200000,
             capabilities: ['chat', 'tools', 'reasoning'] });
  renderModels(cur);
  flash('已新增一行（未保存，点「保存」后生效）');
}

function readTable() {
  return [...$('modelsbody').querySelectorAll('tr')].map((r) => {
    const inp = [...r.querySelectorAll('input')];
    return {
      name: inp[0].value.trim(),
      id: inp[1].value.trim(),
      real_model: inp[2].value.trim() || null,
      context_window: parseInt(inp[3].value) || 200000,
      capabilities: ['chat', 'tools', 'reasoning'],
    };
  }).filter((m) => m.id);
}

function delRow(i) {
  $('modelsbody').deleteRow(i);
  renderModelState();
}

function addFromUpstream() {
  const id = $('upstream').value;
  if (!id) return flash('先选模型');
  const cur = readTable();
  if (cur.some((m) => m.id === id)) return flash('当前编辑列表中已存在 ' + id);
  const src = UPSTREAM.find((m) => m.id === id) || {};
  cur.push({
    name: src.name || id, id, real_model: id,
    context_window: src.context_window || 200000,
    capabilities: src.capabilities || ['chat', 'tools', 'reasoning'],
  });
  renderModels(cur);
  flash('已加入编辑列表（未保存，点「保存」后生效）');
}

function addAllUpstream() {
  const cur = readTable();
  const existing = new Set(cur.map((m) => m.id));
  let added = 0;
  UPSTREAM.forEach((src) => {
    if (!src.id || existing.has(src.id)) return;
    cur.push({
      name: src.name || src.id, id: src.id, real_model: src.id,
      context_window: src.context_window || 200000,
      capabilities: src.capabilities || ['chat', 'tools', 'reasoning'],
    });
    existing.add(src.id);
    added++;
  });
  renderModels(cur);
  flash(added ? ('已加入 ' + added + ' 个（未保存，点「保存」后生效）') : '上游模型都已在编辑列表中');
}

async function saveModels() {
  const models = readTable();
  if (!models.length) return flash('至少保留一个模型');
  try {
    const r = await apiFetch('/api/models', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ models, base_rev: MODELS_REV, instance_id: INSTANCE_ID }),
    });
    const d = await r.json();
    if (r.status === 409 && d.conflict) {
      SAVED_MODELS = d.models || [];
      MODELS_REV = d.models_rev != null ? d.models_rev : MODELS_REV;
      INSTANCE_ID = d.instance_id || INSTANCE_ID;
      showModelSyncBar('保存冲突：后端模型已被其它操作修改（当前 ' + SAVED_MODELS.length + ' 个）。选择「同步后端版本」或「以当前编辑覆盖」。');
      renderModelState();
      return flash('保存冲突：后端版本已变化');
    }
    if (!r.ok) throw new Error((d.error && d.error.message) || '保存失败');
    SAVED_MODELS = d.models || models;
    MODELS_REV = d.models_rev != null ? d.models_rev : MODELS_REV;
    INSTANCE_ID = d.instance_id || INSTANCE_ID;
    MODELS_PROVISIONAL = false;
    renderModels(SAVED_MODELS);
    hideModelSyncBar();
    renderModelState();
    flash('已保存 ' + SAVED_MODELS.length + ' 个 · /v1/models 已同步');
  } catch (e) { flash('保存失败：' + (e.message || '网络错误')); }
}

let LAST_STATS = null;
const EXPANDED = new Set();

function fmtInt(n) { return (Number(n) || 0).toLocaleString('en-US'); }
function fmtTok(n) {
  n = Number(n) || 0;
  if (Math.abs(n) >= 1e9) return (n / 1e9).toFixed(2) + 'B';
  if (Math.abs(n) >= 1e6) return (n / 1e6).toFixed(2) + 'M';
  if (Math.abs(n) >= 1e3) return (n / 1e3).toFixed(1) + 'k';
  return String(n);
}
function fmtMs(ms) {
  ms = Number(ms) || 0;
  return ms >= 1000 ? (ms / 1000).toFixed(2) + 's' : Math.round(ms) + 'ms';
}
function fmtCred(n) {
  n = Number(n) || 0;
  if (!n) return '0';
  return n < 0.01 ? n.toFixed(4) : n.toFixed(3);
}
function fmtClock(iso) {
  if (!iso) return '—';
  const d = new Date(iso);
  if (isNaN(d.getTime())) return String(iso).slice(11, 19) || '—';
  const p = (x) => String(x).padStart(2, '0');
  return p(d.getHours()) + ':' + p(d.getMinutes()) + ':' + p(d.getSeconds());
}
function fmtFull(iso) {
  if (!iso) return '—';
  const d = new Date(iso);
  if (isNaN(d.getTime())) return String(iso);
  const p = (x) => String(x).padStart(2, '0');
  return d.getFullYear() + '-' + p(d.getMonth() + 1) + '-' + p(d.getDate()) + ' '
    + p(d.getHours()) + ':' + p(d.getMinutes()) + ':' + p(d.getSeconds());
}

function tile(label, value, sub) {
  return '<div class="tile"><span>' + esc(label) + '</span><b>' + esc(value) + '</b>'
    + (sub ? '<small>' + esc(sub) + '</small>' : '') + '</div>';
}

function kv(k, v) {
  return '<div><span class="k">' + esc(k) + '</span><span class="v">'
    + esc(v == null || v === '' ? '—' : String(v)) + '</span></div>';
}

// Account data tab: tiles + per-model table built from the synced account
// ledger (workbuddy.cn usage API), independent of local bridge traffic.
function renderAccountStats(d) {
  const syncVal = d.synced_at ? fmtClock(d.synced_at) : '—';
  const syncSub = d.sync_error
    ? '同步失败：' + String(d.sync_error).slice(0, 40)
    : ('最新一笔 ' + (d.last_ts ? fmtClock(d.last_ts) : '—'));
  const mainClient = (d.by_client && d.by_client[0]) ? d.by_client[0].client : '—';
  $('astatsbox').innerHTML =
      tile('请求总数', fmtInt(d.total_requests))
    + tile('Credits', fmtQ(d.total_credits))
    + tile('单次峰值', d.max_credit ? fmtQ(d.max_credit) : '—', d.max_credit_model || '—')
    + tile('单次均值', fmtQ(d.avg_credit), 'Credits / 次')
    + tile('活跃模型', fmtInt(d.model_count), '主要客户端 ' + mainClient)
    + tile('同步', syncVal, syncSub);
  const rows = d.by_model || [];
  $('amodelstats').innerHTML = rows.length ? rows.map((m) =>
      '<tr>'
      + '<td class="mono">' + esc(m.model) + '</td>'
      + '<td class="num">' + fmtInt(m.requests) + '</td>'
      + '<td class="num">' + fmtQ(m.credits) + '</td>'
      + '<td class="num">' + (m.share_pct || 0).toFixed(1) + '%</td>'
      + '<td class="num">' + fmtQ(m.avg_credit) + '</td>'
      + '<td class="num">' + esc(fmtFull(m.last_ts)) + '</td>'
      + '</tr>').join('')
    : '<tr><td colspan="6" class="empty">该时间范围内没有账户记录</td></tr>';
  $('astatsmeta').textContent = d.truncated
    ? '明细仅展示最近 ' + fmtInt((d.recent || []).length) + ' 条' : '';
  renderAccountLogs();
}

function renderAccountPlaceholder(msg) {
  $('astatsbox').innerHTML = tile('账户数据', '未连接', msg || '点击「后台登录态 · 自动」检测本地登录态');
  $('amodelstats').innerHTML = '<tr><td colspan="6" class="empty">'
    + esc(msg || '未连接账户历史') + '</td></tr>';
  $('astatsmeta').textContent = '';
  renderAccountLogs();
}

// Local records tab: tiles + per-model table + request log from the bridge's
// own request archive.
function renderStats(d) {
  const acc = d && d.account;
  if (acc) renderAccountStats(acc); else renderAccountPlaceholder();
  const agg = d.aggregate_usage || {};
  const totalTok = (agg.input_tokens || 0) + (agg.output_tokens || 0);
  $('statsbox').innerHTML =
      tile('请求总数', fmtInt(d.total_requests), '失败 ' + fmtInt(d.failed_requests))
    + tile('成功率', (d.success_rate_pct || 0).toFixed(1) + '%')
    + tile('Token 总量', fmtTok(totalTok), '入 ' + fmtTok(agg.input_tokens) + ' · 出 ' + fmtTok(agg.output_tokens))
    + tile('缓存命中率', (d.cache_hit_rate_pct || 0).toFixed(1) + '%', '缓存读 ' + fmtTok(agg.cache_read_input_tokens))
    + tile('Credits', fmtCred(d.total_credits), '原价 ' + fmtCred(d.total_original_credit)
      + ' · 推理 ' + fmtTok(agg.reasoning_tokens))
    + tile('平均延迟', fmtMs(d.avg_latency_ms), '首字 ' + fmtMs(d.avg_ttft_ms));
  const rows = d.by_model || [];
  $('modelstats').innerHTML = rows.length ? rows.map((m) =>
      '<tr>'
      + '<td class="mono">' + esc(m.model) + '</td>'
      + '<td class="num">' + fmtInt(m.requests) + '</td>'
      + '<td class="num">' + fmtInt(m.failed) + '</td>'
      + '<td class="num">' + fmtTok(m.input_tokens) + '</td>'
      + '<td class="num">' + fmtTok(m.output_tokens) + '</td>'
      + '<td class="num">' + fmtTok(m.cache_read) + '</td>'
      + '<td class="num">' + (m.cache_hit_rate_pct || 0).toFixed(1) + '%</td>'
      + '<td class="num">' + fmtCred(m.credits) + '</td>'
      + '<td class="num">' + fmtMs(m.avg_ttft_ms) + '</td>'
      + '<td class="num">' + fmtMs(m.avg_latency_ms) + '</td>'
      + '</tr>').join('')
    : '<tr><td colspan="10" class="empty">暂无数据</td></tr>';
  $('statsmeta').textContent = '';
  if (QUOTA) renderQuotaTiles(QUOTA);
}

function detailHtml(r) {
  const u = r.usage || {};
  const inp = Number(u.input_tokens) || 0;
  const out = Number(u.output_tokens) || 0;
  const cached = Number(u.cache_read_input_tokens) || 0;
  const hit = inp ? (cached / inp * 100).toFixed(1) + '%' : '—';
  let html = '<div class="detail-grid">'
    + kv('请求 ID', r.request_id)
    + kv('时间', fmtFull(r.ts))
    + kv('请求模型', r.model)
    + kv('上游模型', r.real_model)
    + kv('推理强度', r.effort)
    + kv('接口', (r.endpoint || '—') + (r.streaming ? ' · 流式' : ' · 非流式'))
    + kv('状态', r.status === 'ok' ? '成功' : '失败')
    + kv('结束原因', r.finish_reason)
    + kv('总延迟', fmtMs(r.latency_ms))
    + kv('首字延迟', r.ttft_ms ? fmtMs(r.ttft_ms) : null)
    + kv('上游请求 ID', r.upstream_id)
    + kv('Credits', fmtCred(r.credits) + (r.credit_status ? ' · ' + r.credit_status : ''))
    + kv('输入 token', fmtInt(inp))
    + kv('输出 token', fmtInt(out))
    + kv('总 token', fmtInt(inp + out))
    + kv('缓存命中率', hit)
    + kv('缓存读取', fmtTok(cached))
    + kv('缓存创建', fmtTok(u.cache_creation_input_tokens))
    + kv('推理 token', fmtTok(u.reasoning_tokens))
    + '</div>';
  if (r.error) {
    html += '<div class="detail-block"><h4>错误</h4><pre class="errbox">' + esc(r.error) + '</pre></div>';
  }
  return html;
}

function realHitRate(r) {
  if (r.cache_hit_rate_pct != null) return Number(r.cache_hit_rate_pct) || 0;
  const u = r.usage || {};
  const inp = Number(u.input_tokens) || 0;
  return inp ? (Number(u.cache_read_input_tokens) || 0) / inp * 100 : 0;
}

const LOG_COLS = [
  { key: 'ts', label: '时间', cls: 'mono', cell: (r) => esc(fmtClock(r.ts)) },
  { key: 'model', label: '模型', cls: 'mono', cell: (r) => esc(r.real_model || r.model || '—') },
  { key: 'endpoint', label: '接口', cls: '', cell: (r) => esc(String(r.endpoint || '').replace('/v1/', '') || '—')
      + (r.streaming ? ' <span class="tag">stream</span>' : '') },
  { key: 'status', label: '状态', cls: '', cell: (r) => '<span class="pill ' + (r.status === 'ok' ? 'ok' : 'err') + '">'
      + (r.status === 'ok' ? '成功' : '失败') + '</span>' },
  { key: 'hit', label: '命中率', cls: 'num', cell: (r) => {
    const u = r.usage || {};
    if (!u.input_tokens) return '—';
    const v = realHitRate(r);
    return '<span class="' + (v >= 80 ? 'hit-good' : (v > 0 ? 'hit-mid' : 'hit-low')) + '">'
      + v.toFixed(1) + '%</span>';
  } },
  { key: 'latency', label: '延迟', cls: 'num', cell: (r) => esc(fmtMs(r.latency_ms)) },
  { key: 'ttft', label: '首字', cls: 'num', cell: (r) => esc(r.ttft_ms ? fmtMs(r.ttft_ms) : '—') },
  { key: 'input', label: '输入', cls: 'num', cell: (r) => esc(fmtTok((r.usage || {}).input_tokens)) },
  { key: 'output', label: '输出', cls: 'num', cell: (r) => esc(fmtTok((r.usage || {}).output_tokens)) },
  { key: 'cache', label: '缓存', cls: 'num', cell: (r) => esc(fmtTok((r.usage || {}).cache_read_input_tokens)) },
  { key: 'miss', label: '未命中', cls: 'num', cell: (r) => esc(r.cache_miss_tokens ? fmtTok(r.cache_miss_tokens) : '—') },
  { key: 'credits', label: 'Credits', cls: 'num', cell: (r) => esc(fmtCred(r.credits)) },
  { key: 'orig', label: '原价 Credit', cls: 'num', cell: (r) => esc(r.original_credit ? fmtCred(r.original_credit) : '—') },
  { key: 'request_id', label: '请求 ID', cls: 'mono', cell: (r) => esc(r.request_id || '—') },
  { key: 'upstream_id', label: '上游 ID', cls: 'mono', cell: (r) => esc(r.upstream_id || '—') },
];
const LOG_PAGE_SIZE = 20;
const LOG_COL_KEY = 'wb_log_cols';
let LOG_PAGE = 1;
let LOG_COLS_ON = [];

function initLogCols() {
  const saved = (() => {
    try { return JSON.parse(localStorage.getItem(LOG_COL_KEY) || 'null'); } catch (e) { return null; }
  })();
  const valid = new Set(LOG_COLS.map((c) => c.key));
  const def = ['ts', 'model', 'endpoint', 'status', 'hit', 'latency', 'ttft',
               'input', 'output', 'cache', 'credits'];
  LOG_COLS_ON = Array.isArray(saved) && saved.length && saved.every((k) => valid.has(k)) ? saved : def;
  const menu = $('logcolmenu');
  if (menu) {
    menu.innerHTML = LOG_COLS.map((c) =>
      '<label><input type="checkbox" value="' + c.key + '" ' +
      (LOG_COLS_ON.includes(c.key) ? 'checked' : '') + ' onchange="onLogColsChange()"> ' +
      esc(c.label) + '</label>').join('');
  }
  document.addEventListener('click', (e) => {
    const box = $('logcolfilter');
    if (box && !box.contains(e.target)) closeLogColMenu();
  });
  renderLogCols();
}

function toggleLogColMenu() {
  const menu = $('logcolmenu');
  if (menu) menu.hidden = !menu.hidden;
}

function closeLogColMenu() {
  const menu = $('logcolmenu');
  if (menu) menu.hidden = true;
}

function onLogColsChange() {
  const menu = $('logcolmenu');
  const keys = menu ? [...menu.querySelectorAll('input[type=checkbox]:checked')].map((i) => i.value) : [];
  if (!keys.length) {
    if (menu) {
      const box = menu.querySelector('input[value="ts"]');
      if (box) box.checked = true;
    }
    return flash('至少保留一列');
  }
  LOG_COLS_ON = LOG_COLS.filter((c) => keys.includes(c.key)).map((c) => c.key);
  try { localStorage.setItem(LOG_COL_KEY, JSON.stringify(LOG_COLS_ON)); } catch (e) {}
  LOG_PAGE = 1;
  renderLogCols();
  renderLogs();
}

function renderLogCols() {
  const btn = $('logcolbtn');
  if (btn) btn.textContent = '显示列 ' + LOG_COLS_ON.length + '/' + LOG_COLS.length + ' ▾';
  const tags = $('logcoltags');
  if (tags) {
    tags.innerHTML = LOG_COLS_ON.map((k) => {
      const c = LOG_COLS.find((x) => x.key === k);
      return c ? '<span class="log-col-tag">' + esc(c.label) + '</span>' : '';
    }).join('');
  }
}

function setLogPage(p) { LOG_PAGE = Math.max(1, Number(p) || 1); renderLogs(); }
function logPage(delta) { setLogPage(LOG_PAGE + delta); }

const ALOG_PAGE_SIZE = 20;
let ALOG_PAGE = 1;
const AEXPANDED = new Set();

const ACC_LOG_COLS = [
  { key: 'ts', label: '时间', cls: 'mono', cell: (r) => esc(fmtFull(r.ts)) },
  { key: 'model', label: '模型', cls: 'mono', cell: (r) => esc(r.model || '—') },
  { key: 'client', label: '客户端', cls: '', cell: (r) => esc(r.client || r.app || '—') },
  { key: 'credits', label: 'Credits', cls: 'num', cell: (r) => esc(fmtQ(r.credit)) },
  { key: 'input', label: '输入摘要', cls: 'acc-input', cell: (r) => esc(r.input || '—') },
  { key: 'request_id', label: '请求 ID', cls: 'mono', cell: (r) => esc(r.request_id || '—') },
];

function accDetailHtml(r) {
  let html = '<div class="detail-grid">'
    + kv('时间', fmtFull(r.ts))
    + kv('模型', r.model)
    + kv('客户端', r.client || r.app)
    + kv('应用类型', r.app)
    + kv('用途', r.purpose)
    + kv('Credits', fmtQ(r.credit))
    + kv('请求 ID', r.request_id)
    + '</div>';
  if (r.input) {
    html += '<div class="detail-block"><h4>输入摘要（账户接口返回）</h4>'
      + '<pre class="accbox">' + esc(r.input) + '</pre></div>';
  }
  return html;
}

function setALogPage(p) { ALOG_PAGE = Math.max(1, Number(p) || 0); renderAccountLogs(); }
function aLogPage(delta) { setALogPage(ALOG_PAGE + delta); }
function toggleALog(id) {
  if (!id) return;
  if (AEXPANDED.has(id)) AEXPANDED.delete(id); else AEXPANDED.add(id);
  renderAccountLogs();
}

function renderAccountLogs() {
  const acc = (LAST_STATS && LAST_STATS.account) || null;
  const head = $('aloghead');
  if (!acc) {
    if (head) head.innerHTML = ACC_LOG_COLS.map((c) => '<th class="' + c.cls + '">' + esc(c.label) + '</th>').join('') + '<th class="arrow"></th>';
    $('alogbody').innerHTML = '<tr><td colspan="7" class="empty">未连接账户历史</td></tr>';
    $('alognote').textContent = '';
    $('alogpage').textContent = '1 / 1';
    $('alogprev').disabled = true;
    $('alognext').disabled = true;
    return;
  }
  if (head) {
    head.innerHTML = ACC_LOG_COLS.map((c) => '<th class="' + c.cls + '">' + esc(c.label) + '</th>').join('')
      + '<th class="arrow"></th>';
  }
  const list = (acc.recent || []).slice().reverse();
  const q = (($('alogsearch') || {}).value || '').trim().toLowerCase();
  const filtered = list.filter((r) => {
    if (!q) return true;
    return [r.request_id, r.model, r.client, r.input, r.app, r.purpose]
      .some((v) => String(v || '').toLowerCase().includes(q));
  });
  const pages = Math.max(1, Math.ceil(filtered.length / ALOG_PAGE_SIZE));
  if (ALOG_PAGE > pages) ALOG_PAGE = pages;
  const start = (ALOG_PAGE - 1) * ALOG_PAGE_SIZE;
  const rows = filtered.slice(start, start + ALOG_PAGE_SIZE);
  const span = ACC_LOG_COLS.length + 1;
  $('alogbody').innerHTML = rows.length ? rows.map((r) => {
    const id = 'acc:' + String(r.request_id || '') + ':' + String(r.ts || '');
    const open = AEXPANDED.has(id);
    let html = '<tr class="log-row" data-id="' + esc(id) + '" onclick="toggleALog(this.dataset.id)">'
      + ACC_LOG_COLS.map((c) => '<td class="' + c.cls + '">' + c.cell(r) + '</td>').join('')
      + '<td class="arrow">' + (open ? '▾' : '▸') + '</td></tr>';
    if (open) html += '<tr class="log-detail"><td colspan="' + span + '">' + accDetailHtml(r) + '</td></tr>';
    return html;
  }).join('') : '<tr><td colspan="' + span + '" class="empty">无匹配记录</td></tr>';
  $('alognote').textContent = '点击记录查看详情';
  $('alogpage').textContent = ALOG_PAGE + ' / ' + pages;
  $('alogprev').disabled = ALOG_PAGE <= 1;
  $('alognext').disabled = ALOG_PAGE >= pages;
}

let USAGE_TAB = 'account';
function setUsageTab(tab) {
  USAGE_TAB = tab === 'local' ? 'local' : 'account';
  try { localStorage.setItem('wb_usage_tab', USAGE_TAB); } catch (e) {}
  const tabsEl = $('usagetabs');
  if (tabsEl) {
    [...tabsEl.querySelectorAll('button')].forEach((b) => {
      b.classList.toggle('on', b.dataset.tab === USAGE_TAB);
    });
  }
  const pa = $('usagepanel-account'), pl = $('usagepanel-local');
  if (pa) pa.hidden = USAGE_TAB !== 'account';
  if (pl) pl.hidden = USAGE_TAB !== 'local';
  const am = $('astatsmeta'), sm = $('statsmeta');
  if (am) am.hidden = USAGE_TAB !== 'account';
  if (sm) sm.hidden = USAGE_TAB !== 'local';
  if (USAGE_TAB === 'account') renderAccountLogs(); else renderLogs();
}

function toggleLog(id) {
  if (!id) return;
  if (EXPANDED.has(id)) EXPANDED.delete(id); else EXPANDED.add(id);
  renderLogs();
}

function renderLogs() {
  if (!LAST_STATS) return;
  const cols = LOG_COLS.filter((c) => LOG_COLS_ON.includes(c.key));
  const head = $('loghead');
  if (head) {
    head.innerHTML = cols.map((c) => '<th class="' + c.cls + '">' + esc(c.label) + '</th>').join('')
      + '<th class="arrow"></th>';
  }
  const list = (LAST_STATS.recent || []).slice().reverse();
  const status = ($('logstatus') || {}).value || 'all';
  const q = (($('logsearch') || {}).value || '').trim().toLowerCase();
  const filtered = list.filter((r) => {
    if (status !== 'all' && r.status !== status) return false;
    if (!q) return true;
    return [r.request_id, r.model, r.real_model, r.endpoint, r.upstream_id]
      .some((v) => String(v || '').toLowerCase().includes(q));
  });
  const pages = Math.max(1, Math.ceil(filtered.length / LOG_PAGE_SIZE));
  if (LOG_PAGE > pages) LOG_PAGE = pages;
  const start = (LOG_PAGE - 1) * LOG_PAGE_SIZE;
  const rows = filtered.slice(start, start + LOG_PAGE_SIZE);
  const span = cols.length + 1;
  $('logbody').innerHTML = rows.length ? rows.map((r) => {
    const id = String(r.request_id || '');
    const open = EXPANDED.has(id);
    let html = '<tr class="log-row" data-id="' + esc(id) + '" onclick="toggleLog(this.dataset.id)">'
      + cols.map((c) => '<td class="' + c.cls + '">' + c.cell(r) + '</td>').join('')
      + '<td class="arrow">' + (open ? '▾' : '▸') + '</td></tr>';
    if (open) html += '<tr class="log-detail"><td colspan="' + span + '">' + detailHtml(r) + '</td></tr>';
    return html;
  }).join('') : '<tr><td colspan="' + span + '" class="empty">无匹配记录</td></tr>';
  $('lognote').textContent = '点击记录查看详情';
  $('logpage').textContent = LOG_PAGE + ' / ' + pages;
  $('logprev').disabled = LOG_PAGE <= 1;
  $('lognext').disabled = LOG_PAGE >= pages;
}

let STATS_SEQ = 0;
let MERGED_RUNNING = false;

async function loadStats() {
  const seq = ++STATS_SEQ;
  const rkey = quotaRange();
  const q = (QUOTA && QUOTA.range === rkey) ? QUOTA : {};
  let url = '/stats';
  if (q.window_start != null && q.window_end != null) {
    url += '?from=' + encodeURIComponent(q.window_start)
      + '&to=' + encodeURIComponent(q.window_end);
  }
  try {
    const r = await apiFetch(url);
    const d = await r.json();
    if (!r.ok || seq !== STATS_SEQ || rkey !== quotaRange()) return;
    LAST_STATS = d;
    renderStats(d);
    renderLogs();
  } catch (e) {
    if (seq !== STATS_SEQ) return;
    const sm = USAGE_TAB === 'local' ? $('statsmeta') : $('astatsmeta');
    if (sm) { sm.hidden = false; sm.textContent = '统计数据加载失败（当前显示上次成功结果）'; }
  }
}

async function refreshMerged(force) {
  if (MERGED_RUNNING) return;
  MERGED_RUNNING = true;
  try {
    const ok = await loadQuota(force);
    if (ok) await loadStats();
  } finally {
    MERGED_RUNNING = false;
  }
}

async function onRangeChange() {
  LOG_PAGE = 1;
  ALOG_PAGE = 1;
  EXPANDED.clear();
  AEXPANDED.clear();
  const sm = USAGE_TAB === 'local' ? $('statsmeta') : $('astatsmeta');
  if (sm) { sm.hidden = false; sm.textContent = '正在切换时间段…'; }
  await refreshMerged();
}

function setKeyStatus(text, cls) {
  const el = $('keystatus');
  el.textContent = text;
  el.className = 'tip' + (cls ? ' ' + cls : '');
}

async function loadKeyStatus() {
  try {
    const d = await (await apiFetch('/api/key-status')).json();
    if (d.configured) {
      const label = d.source === 'env' ? '环境变量生效（覆盖文件 Key）' : '文件已配置';
      setKeyStatus(d.masked + ' · ' + label, d.source === 'env' ? 'warn' : '');
    } else setKeyStatus('未配置', 'warn');
  } catch (e) { setKeyStatus('检测失败', 'err'); }
}

function toggleKey() {
  const i = $('apikey');
  const b = $('keytoggle');
  i.type = i.type === 'password' ? 'text' : 'password';
  b.textContent = i.type === 'text' ? '隐藏' : '显示';
}

async function saveKey() {
  const k = $('apikey').value.trim();
  if (!k) return setKeyStatus('请输入 Key', 'err');
  setKeyStatus('正在向上游校验 Key…', '');
  try {
    const r = await apiFetch('/api/key', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ key: k }),
    });
    const d = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(d.error?.message || ('HTTP ' + r.status));
    $('apikey').value = '';
    // Key save can change backend upstream catalogue and exposed models.
    // Set the verified status last so loadKeyStatus() does not overwrite it.
    await Promise.all([loadUpstream(true), loadConfig(true), loadKeyStatus()]);
    setKeyStatus(d.masked + ' · 已校验', 'ok');
    runDiag();
  } catch (e) {
    setKeyStatus('Key 保存失败：' + (e.message || '网络错误'), 'err');
  }
}

async function deleteKey() {
  if (!confirm('删除 API Key？')) return;
  try {
    const r = await apiFetch('/api/key', { method: 'DELETE' });
    const d = await r.json();
    if (!r.ok) throw new Error(d.error?.message || '删除失败');
    $('apikey').value = '';
    if (d.env_source_remains) setKeyStatus('已删除，但环境变量仍然生效', 'warn');
    else setKeyStatus('已删除', 'ok');
    await Promise.all([loadUpstream(true), loadConfig(true), loadKeyStatus()]);
  } catch (e) { setKeyStatus('删除失败', 'err'); }
}

async function runDiag() {
  $('diagmsg').textContent = '测试中…';
  $('diagbox').innerHTML = '<p class="tip">调用上游模型，约 5–20 秒…</p>';
  try {
    const d = await (await apiFetch('/api/diagnose', { method: 'POST' })).json();
    const color = (s) => s === 'ok' ? 'var(--acc)' : (s === 'warn' ? 'var(--warn)' : 'var(--err)');
    const icon = (s) => s === 'ok' ? '✓' : (s === 'warn' ? '!' : '✗');
    $('diagbox').innerHTML = (d.checks || []).map((c) => ''
      + '<div class="diag-row">'
      + '<span class="diag-icon" style="color:' + color(c.status) + '">' + icon(c.status) + '</span>'
      + '<span style="flex:1">' + esc(c.name) + '<br><span class="diag-detail">' + esc(c.detail || '') + '</span></span>'
      + '</div>').join('')
      + '<div class="diag-summary" style="background:' + color(d.overall) + '">' + esc(d.summary) + '</div>';
    $('diagmsg').textContent = d.overall === 'ok' ? '通过' : (d.overall === 'warn' ? '有警告' : '未通过');
  } catch (e) {
    $('diagmsg').textContent = '测试失败';
  }
}

/* ===================== 账户额度卡片 ===================== */
let QUOTA = null;
let QUOTA_VIEW = 'balance';
let QUOTA_CHART = null;

const Q_TZOFF = -new Date().getTimezoneOffset() * 60; // seconds east of UTC
const Q_STEPS = [1, 2, 5, 10, 15, 30, 60, 120, 300, 600, 900, 1800, 3600,
  7200, 10800, 21600, 43200, 86400, 172800, 604800, 1209600, 2592000];
const Q_WIN_LABEL = { 300: '5 分钟', 900: '15 分钟', 3600: '1 小时', 21600: '6 小时', 43200: '12 小时' };
const Q_BURN_LABEL = { '15m': '15 分钟', '1h': '1 小时', '6h': '6 小时', '24h': '24 小时' };
const Q_BURN_SEC = { '15m': 900, '1h': 3600, '6h': 21600, '24h': 86400 };

function fmtQ(n, d) {
  n = Number(n);
  if (!isFinite(n)) return '—';
  if (d == null) d = 2;
  return n.toLocaleString('en-US', { minimumFractionDigits: 0, maximumFractionDigits: d });
}
function qPad(n, w) { n = String(n); while (n.length < w) n = '0' + n; return n; }
function qFmtFull(t) {
  const d = new Date(t * 1000);
  return d.getFullYear() + '-' + qPad(d.getMonth() + 1, 2) + '-' + qPad(d.getDate(), 2)
    + ' ' + qPad(d.getHours(), 2) + ':' + qPad(d.getMinutes(), 2) + ':' + qPad(d.getSeconds(), 2);
}
function qFmtMDHM(t) {
  const d = new Date(t * 1000);
  return qPad(d.getMonth() + 1, 2) + '-' + qPad(d.getDate(), 2) + ' '
    + qPad(d.getHours(), 2) + ':' + qPad(d.getMinutes(), 2);
}
function qFmtTime(t, span) {
  const d = new Date(t * 1000);
  const hm = qPad(d.getHours(), 2) + ':' + qPad(d.getMinutes(), 2);
  if (span <= 900) return hm + ':' + qPad(d.getSeconds(), 2);
  if (span <= 3 * 86400) return qPad(d.getMonth() + 1, 2) + '-' + qPad(d.getDate(), 2) + ' ' + hm;
  if (span <= 300 * 86400) return qPad(d.getMonth() + 1, 2) + '-' + qPad(d.getDate(), 2);
  return d.getFullYear() + '-' + qPad(d.getMonth() + 1, 2) + '-' + qPad(d.getDate(), 2);
}
function qNiceTicks(min, max, count) {
  if (!(isFinite(min) && isFinite(max))) return { min: 0, max: 1, ticks: [0, 1], step: 1 };
  if (max - min < 1e-9) {
    const pad = Math.abs(max) > 0 ? Math.abs(max) * 0.05 : 1;
    min -= pad; max += pad;
  }
  const raw = (max - min) / Math.max(1, count);
  const p = Math.pow(10, Math.floor(Math.log10(raw)));
  const f = raw / p;
  const nf = f <= 1 ? 1 : f <= 2 ? 2 : f <= 2.5 ? 2.5 : f <= 5 ? 5 : 10;
  const step = nf * p;
  const lo = Math.floor(min / step + 1e-9) * step;
  const hi = Math.ceil(max / step - 1e-9) * step;
  const ticks = [];
  for (let k = 0; k < 40; k++) {
    const v = lo + k * step;
    if (v > hi + step * 1e-6) break;
    ticks.push(Math.round(v / step) * step);
  }
  return { min: lo, max: hi, ticks, step };
}
// Balance axis: origin is always 0, top tick is the range maximum rounded up
// to a readable step (the caller passes the max of the selected time range).
function qBalanceTicks(max) {
  if (!(max > 0)) max = 1;
  const raw = max / 4;
  const p = Math.pow(10, Math.floor(Math.log10(raw)));
  const f = raw / p;
  const nf = f <= 1 ? 1 : f <= 2 ? 2 : f <= 2.5 ? 2.5 : f <= 5 ? 5 : 10;
  const step = nf * p;
  const top = Math.ceil(max / step - 1e-9) * step;
  const ticks = [];
  for (let k = 0; k <= 40; k++) {
    const v = k * step;
    if (v > top + step * 1e-6) break;
    ticks.push(Math.round(v / step) * step);
  }
  return { ticks, step };
}
function qAxisNum(v, step) {
  let d = 0;
  if (step < 1) d = (step * 10) % 1 < 1e-9 ? 1 : 2;
  else if (Math.abs(v - Math.round(v)) > 1e-6) d = 2;
  return Number(v).toLocaleString('en-US', { minimumFractionDigits: d, maximumFractionDigits: Math.max(d, 2) });
}
// X ticks always cover the full [x0, x1] filter span, both ends labelled.
function qTimeAxis(x0, x1, pw) {
  const span = Math.max(1e-3, x1 - x0);
  const target = Math.max(3, Math.min(8, Math.floor(pw / 115) + 1));
  let step = Q_STEPS[Q_STEPS.length - 1];
  for (const s of Q_STEPS) { if (span / s <= target) { step = s; break; } }
  const out = [{ t: x0, x: 0, label: qFmtTime(x0, span), anchor: 'start' }];
  const minGap = 64, edge = 46;
  let lastX = edge;
  const k0 = Math.ceil((x0 + Q_TZOFF) / step);
  for (let k = k0; k < k0 + 120; k++) {
    const t = k * step - Q_TZOFF;
    if (t <= x0 + span * 0.06 || t >= x1 - span * 0.06) continue;
    const x = (t - x0) / span * pw;
    if (x - lastX < minGap) continue;
    if (pw - x < edge + minGap * 0.2) break;
    out.push({ t, x, label: qFmtTime(t, span), anchor: 'middle' });
    lastX = x;
  }
  out.push({ t: x1, x: pw, label: qFmtTime(x1, span), anchor: 'end' });
  return out;
}
function qDur(sec) {
  if (sec >= 86400) return (sec / 86400).toFixed(1) + ' 天';
  if (sec >= 3600) return (sec / 3600).toFixed(1) + ' 小时';
  return Math.max(1, Math.round(sec / 60)) + ' 分钟';
}

function comboBalanceTile(d) {
  const hasData = d.limit != null && d.used != null;
  let mainLabel = '当前余额', mainVal = '—', mainSub = '等待首次采样';
  if (d.unlimited) {
    mainLabel = '已用额度';
    mainVal = hasData ? fmtQ(d.used) : '—';
    mainSub = '额度不限';
  } else if (hasData) {
    mainVal = fmtQ(d.remaining);
    mainSub = '';
  } else if (d.error_kind === 'no_key') {
    mainSub = '未配置 API Key';
  } else if (d.error) {
    mainSub = '余额接口异常';
  }
  const fq = (LAST_STATS && LAST_STATS.free_quota) || (QUOTA && QUOTA.free_quota) || {};
  const fqm = (LAST_STATS && LAST_STATS.free_quota_meta) || (QUOTA && QUOTA.free_quota_meta) || {};
  let freeVal = '—', freeSub = '等待首次同步';
  if (fq.percent != null) {
    const used = Math.max(0, Math.min(100, Number(fq.percent) || 0));
    const left = 100 - used;
    const hhmm = (v) => {
      const t = Number(v);
      return Number.isFinite(t) ? new Date(t * 1000).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' }) : '';
    };
    const reset = fq.reset_at ? (Number.isFinite(Number(fq.reset_at)) ? hhmm(fq.reset_at) : String(fq.reset_at)) : '';
    freeVal = left.toFixed(0) + '%';
    freeSub = '已用 ' + used.toFixed(0) + '%' + (reset ? ' · 重置 ' + reset : '');
  } else if (fqm.error) {
    freeSub = '同步失败，重试中';
  }
  const half = (label, val, sub) => '<div class="combo-half"><span>' + esc(label)
    + '</span><b>' + esc(val) + '</b>' + (sub ? '<small>' + esc(sub) + '</small>' : '') + '</div>';
  return '<div class="tile combo-tile">'
    + half(mainLabel, mainVal, mainSub)
    + half('Hy4 免费额度', freeVal, freeSub)
    + '</div>';
}

function renderQuotaTiles(d) {
  const tiles = [comboBalanceTile(d)];
  const hasData = d.limit != null && d.used != null;
  const cyc = d.cycle || {};
  const cs = String(cyc.start || '').slice(0, 10);
  const ce = String(cyc.end || '').slice(0, 10);
  let sub2 = cs && ce ? cs.slice(5) + ' → ' + ce.slice(5) : '等待周期信息';
  tiles.push(tile('本周期已用', hasData ? fmtQ(d.used) : '—', sub2));

  const b = d.burn || {};
  const fullWin = (k) => !!(b[k] && b[k].span_s >= Q_BURN_SEC[k] * 0.8);
  const positive = (k) => !!(b[k] && b[k].per_hour > 0);
  const pickKey = ['1h', '15m', '6h', '24h'].find((k) => fullWin(k) && positive(k))
    || ['1h', '15m', '6h', '24h'].find((k) => positive(k)) || null;
  const pick = pickKey ? b[pickKey] : null;
  let speedVal = '—', speedSub = '数据不足';
  if (pick) {
    speedVal = fmtQ(pick.per_hour, 1) + ' / 时';
    speedSub = fullWin(pickKey)
      ? '近 ' + Q_BURN_LABEL[pickKey]
      : '仅覆盖 ' + Math.round(pick.span_s) + 's，窗口累积中';
  } else if (b['1h'] && b['1h'].per_hour === 0) {
    speedSub = '近 1 小时无消耗';
  }
  tiles.push(tile('消耗速度', speedVal, speedSub));

  $('qtiles').innerHTML = tiles.join('');
}

function renderQuota() {
  const d = QUOTA;
  if (!d) return;
  const st = $('qstatus');
  if (d.ok) { st.textContent = '实时'; st.className = 'badge ok'; }
  else if (d.error_kind === 'no_key') { st.textContent = '未配置 Key'; st.className = 'badge warn'; }
  else if (d.updated_ts) { st.textContent = '重试中'; st.className = 'badge warn'; }
  else { st.textContent = '不可用'; st.className = 'badge err'; }

  const h = d.history || {}, sy = h.sync || {};
  const meta = [];
  if (d.updated_at) meta.push('余额更新 ' + fmtClock(d.updated_at));
  if (h.mode === 'admin') meta.push('历史 ' + (h.row_count || 0) + ' 笔');
  else meta.push('本机采样 ' + (d.ledger_count || 0) + ' 点');
  if (d.age_s != null && !d.ok) meta.push(d.age_s + 's 前');
  $('qmeta').textContent = meta.join(' · ');

  renderQuotaTiles(d);
  drawQuotaChart(d);

  const notes = [];
  if (h.backfill) notes.push('虚线：采样前按请求明细回推（推算值）');
  else if (h.stale_ledger_ignored) notes.push('虚线：已按实时余额重新锚定，推算段以虚线显示');
  if (h.mode === 'admin') {
    if (sy.error) notes.push('同步失败：' + sy.error);
  } else {
    notes.push('仅本机采样' + (d.series_start ? '（' + fmtFull(d.series_start) + ' 起）' : ''));
    const lg = sy.login || {};
    if (lg.state === 'waiting') notes.push('等待浏览器窗口登录 workbuddy.cn…');
    else if (sy.error) notes.push('后台历史不可用：' + sy.error);
    else if (!sy.has_auth) notes.push(QUOTA_AUTO_TRIED
      ? '未连接后台历史，点「后台登录态 · 自动」检测本地登录态'
      : '正在自动检测本地登录态…');
  }
  const topups = h.topups || [];
  if (topups.length) {
    const tp = topups[topups.length - 1];
    notes.push('额度调整 +' + fmtQ(tp.d, 0) + '（' + qFmtMDHM(tp.t) + '）');
  }
  if (h.truncated) notes.push('数据点过多已抽稀');
  if (d.error_kind === 'no_key') notes.push('请先在下方「凭证」卡片保存 WorkBuddy API Key');
  else if (d.error) notes.push('余额接口错误：' + d.error);
  $('qnote').textContent = notes.join(' · ');
}

function drawQuotaChart(d) {
  const box = $('qchart');
  if (!box) return;
  const W = Math.max(360, Math.floor(box.clientWidth || 960));
  const H = Math.max(230, Math.floor(box.clientHeight || 270));
  const m = { l: 68, r: 18, t: 30, b: 30 };
  const pw = W - m.l - m.r, ph = H - m.t - m.b, bottom = m.t + ph, right = W - m.r;
  const h = d.history || {};
  const view = QUOTA_VIEW;
  const fail = (msg) => { box.innerHTML = '<div class="qempty">' + esc(msg) + '</div>'; QUOTA_CHART = null; };
  if (!h.points) { fail('等待额度数据…'); return; }
  let x0 = Number(h.x0), x1 = Number(h.x1);
  if (!isFinite(x0) || !isFinite(x1) || !(x1 > x0)) { x1 = Date.now() / 1000; x0 = x1 - 3600; }
  const span = x1 - x0;
  const sx = (t) => m.l + (Math.max(x0, Math.min(x1, t)) - x0) / span * pw;
  const noData = !(h.points || []).length && !(h.events || []).length && !d.updated_ts && d.remaining == null;
  if (noData) {
    fail(d.error_kind === 'no_key' ? '未配置 API Key，无法读取账户额度' : '暂无额度数据，等待首次轮询…');
    return;
  }

  let pts = [], bins = [], ratePts = [], rateW = 0, title = '';
  let yMin = 0, yMax = 1, tickInfo = null, limitedPlot = false;
  if (view === 'balance') {
    limitedPlot = h.balance_available !== false && d.unlimited !== true;
    const baseV = Number(h.base && h.base.b);
    const baseT = Math.max(x0, Number(h.base && h.base.t) || x0);
    pts.push({ t: baseT, v: isFinite(baseV) ? baseV : 0, k: 'base',
      derived: !!(h.base && h.base.derived) });
    for (const p of (h.points || [])) {
      if (p.b == null || !isFinite(p.b) || p.t <= x0) continue;
      pts.push({ t: p.t, v: p.b, k: p.k, c: p.c, m: p.m, d: p.d, lim: p.lim,
        derived: !!p.derived || p.k === 'hist' });
    }
    let maxV = 0;
    for (const p of pts) if (p.v > maxV) maxV = p.v;
    if (limitedPlot) {
      // Top of the axis follows the peak inside the selected range only.
      yMax = maxV > 0 ? maxV : Math.max(1, Number(d.limit) || 1);
      tickInfo = qBalanceTicks(yMax);
      yMax = tickInfo.ticks[tickInfo.ticks.length - 1];
      title = '余额 (credits)';
    } else {
      title = '累计已用 (credits' + (d.unlimited ? ' · 额度不限' : '') + ')';
      if (!(maxV > 0) && !pts.some((p) => p.k !== 'base')) { fail('该时间范围内没有消耗记录'); return; }
      tickInfo = qNiceTicks(0, Math.max(maxV, 1) * 1.12, 4);
      yMin = 0; yMax = tickInfo.max;
    }
  } else if (view === 'delta') {
    const evs = (h.events || []).filter((e) => e.t > x0 && e.t <= x1 && e.c > 0);
    if (!evs.length) { fail('该时间范围内没有扣减记录'); return; }
    const binPx = Math.max(1.5, Math.min(8, pw / Math.max(1, evs.length) * 0.9));
    const map = new Map();
    for (const e of evs) {
      const idx = Math.floor((sx(e.t) - m.l) / binPx);
      let b = map.get(idx);
      if (!b) { b = { idx, sum: 0, n: 0, models: {}, t0: e.t, t1: e.t }; map.set(idx, b); }
      b.sum += e.c; b.n += 1;
      if (e.t < b.t0) b.t0 = e.t;
      if (e.t > b.t1) b.t1 = e.t;
      const mm = e.m || '未知模型';
      b.models[mm] = (b.models[mm] || 0) + 1;
    }
    bins = [...map.values()].sort((a, b) => a.idx - b.idx);
    let total = 0, maxV = 0;
    for (const b of bins) {
      b.v = Math.round(b.sum * 100) / 100;
      total += b.sum;
      if (b.v > maxV) maxV = b.v;
      let best = '', bn = 0;
      for (const k in b.models) if (b.models[k] > bn) { bn = b.models[k]; best = k; }
      b.top = best;
      b.tx0 = m.l + b.idx * binPx;
      b.w = Math.max(1, Math.min(10, binPx * 0.82));
      b.tx1 = Math.min(right, b.tx0 + b.w);
    }
    tickInfo = qNiceTicks(0, Math.max(maxV, 0.01) * 1.12, 4);
    yMin = 0; yMax = tickInfo.max;
    title = '单次扣减 (credits) · 区间合计 ' + fmtQ(total) + ' · ' + evs.length + ' 次扣减'
      + (evs.length > bins.length ? ' · 按像素聚合' : '');
  } else {
    const evs = (h.events || []).slice().sort((a, b) => a.t - b.t);
    rateW = Number(h.rate_window_s) || 3600;
    const N = Math.max(48, Math.min(260, Math.floor(pw / 2)));
    let l = 0, r = 0, winSum = 0, maxV = 0;
    for (let i = 0; i <= N; i++) {
      const t = x0 + span * i / N;
      while (r < evs.length && evs[r].t <= t) { winSum += evs[r].c; r++; }
      while (l < r && evs[l].t <= t - rateW) { winSum -= evs[l].c; l++; }
      const v = Math.max(0, winSum / rateW * 3600);
      ratePts.push({ t, v, sum: Math.max(0, winSum) });
      if (v > maxV) maxV = v;
    }
    if (!(maxV > 0)) { fail('该时间段内没有消耗记录'); return; }
    tickInfo = qNiceTicks(0, maxV * 1.12, 4);
    yMin = 0; yMax = tickInfo.max;
    title = '消耗速率 (credits/时) · 近 ' + (Q_WIN_LABEL[rateW] || (rateW / 3600) + ' 小时') + '滚动窗口';
  }
  if (!tickInfo) return;
  if (yMax - yMin < 1e-9) yMax = yMin + 1;
  const sy = (v) => m.t + ph - (Math.max(yMin, Math.min(yMax, v)) - yMin) / (yMax - yMin) * ph;

  let svg = '<svg viewBox="0 0 ' + W + ' ' + H + '" width="' + W + '" height="' + H
    + '" xmlns="http://www.w3.org/2000/svg" font-family="-apple-system,BlinkMacSystemFont,Segoe UI,sans-serif">';
  svg += '<defs><linearGradient id="qgrad" x1="0" y1="0" x2="0" y2="1">'
    + '<stop offset="0%" stop-color="var(--acc)" stop-opacity="0.30"/>'
    + '<stop offset="100%" stop-color="var(--acc)" stop-opacity="0.02"/></linearGradient>'
    + '<clipPath id="qclip"><rect x="' + m.l + '" y="' + m.t + '" width="' + pw + '" height="' + ph + '"/></clipPath></defs>';

  for (const tv of tickInfo.ticks) {
    const y = sy(tv);
    svg += '<line x1="' + m.l + '" y1="' + y.toFixed(1) + '" x2="' + right + '" y2="' + y.toFixed(1)
      + '" stroke="var(--bd)" stroke-width="1" opacity="' + (Math.abs(tv) < 1e-9 ? '0.85' : '0.4') + '"/>';
    svg += '<text x="' + (m.l - 8) + '" y="' + (y + 4).toFixed(1)
      + '" text-anchor="end" font-size="11" fill="var(--mut)">' + esc(qAxisNum(tv, tickInfo.step)) + '</text>';
  }
  const xt = qTimeAxis(x0, x1, pw);
  for (const tk of xt) {
    const x = m.l + tk.x;
    if (tk.anchor === 'middle') {
      svg += '<line x1="' + x.toFixed(1) + '" y1="' + m.t + '" x2="' + x.toFixed(1) + '" y2="' + bottom
        + '" stroke="var(--bd)" stroke-width="1" opacity="0.22"/>';
    }
    svg += '<text x="' + x.toFixed(1) + '" y="' + (H - 8) + '" text-anchor="' + tk.anchor
      + '" font-size="11" fill="var(--mut)">' + esc(tk.label) + '</text>';
  }
  svg += '<text x="' + m.l + '" y="15" font-size="11" fill="var(--mut)">' + esc(title) + '</text>';

  svg += '<g clip-path="url(#qclip)">';
  if (view === 'balance') {
    const stepPath = (a, b) => {
      let d = 'M' + sx(pts[a].t).toFixed(1) + ',' + sy(pts[a].v).toFixed(1);
      let pv = pts[a].v;
      for (let i = a + 1; i <= b; i++) {
        const p = pts[i], x = sx(p.t).toFixed(1);
        d += 'L' + x + ',' + sy(pv).toFixed(1) + 'L' + x + ',' + sy(p.v).toFixed(1);
        pv = p.v;
      }
      return d;
    };
    const lastV = pts[pts.length - 1].v;
    const xr = sx(x1).toFixed(1);
    const full = stepPath(0, pts.length - 1) + 'L' + xr + ',' + sy(lastV).toFixed(1);
    const xl = sx(pts[0].t).toFixed(1);
    const area = full + 'L' + xr + ',' + bottom.toFixed(1) + 'L' + xl + ',' + bottom.toFixed(1) + 'Z';
    svg += '<path d="' + area + '" fill="url(#qgrad)"/>';
    // Every derived segment (backfilled from request rows, or inferred from
    // a stale ledger) is drawn dashed. The step into the first live point is
    // dashed too, so a reconstructed balance never looks like a real drop.
    let solidFrom = 0;
    for (let i = 0; i < pts.length; i++) {
      if (pts[i].derived) solidFrom = Math.min(pts.length - 1, i + 1);
    }
    const allDerived = pts.length > 0 && solidFrom === pts.length - 1 && pts[solidFrom].derived;
    if (solidFrom > 0) {
      const dpath = stepPath(0, solidFrom)
        + (allDerived ? 'L' + xr + ',' + sy(lastV).toFixed(1) : '');
      svg += '<path d="' + dpath + '" fill="none" stroke="var(--acc)" stroke-width="2"'
        + ' stroke-dasharray="5 4" opacity="0.65" stroke-linejoin="round"/>';
    }
    if (!allDerived) {
      const solid = (solidFrom > 0 ? stepPath(solidFrom, pts.length - 1) + 'L' + xr + ',' + sy(lastV).toFixed(1) : full);
      svg += '<path d="' + solid + '" fill="none" stroke="var(--acc)" stroke-width="2" stroke-linejoin="round" stroke-linecap="round"/>';
    }
    for (const p of pts) {
      if (p.k === 'topup') {
        svg += '<circle cx="' + sx(p.t).toFixed(1) + '" cy="' + sy(p.v).toFixed(1)
          + '" r="4" fill="var(--warn)" stroke="var(--bg)" stroke-width="1.5"/>';
      }
    }
    svg += '<circle cx="' + xr + '" cy="' + sy(lastV).toFixed(1) + '" r="7" fill="var(--acc)" opacity="0.18"/>';
    svg += '<circle cx="' + xr + '" cy="' + sy(lastV).toFixed(1) + '" r="3.5" fill="var(--acc)"/>';
  } else if (view === 'delta') {
    for (const b of bins) {
      const y = sy(b.v), hgt = Math.max(1, bottom - y);
      svg += '<rect x="' + b.tx0.toFixed(1) + '" y="' + y.toFixed(1) + '" width="' + b.w.toFixed(2)
        + '" height="' + hgt.toFixed(1) + '" fill="var(--warn)" opacity="0.88"/>';
    }
  } else {
    let dl = '';
    for (let i = 0; i < ratePts.length; i++) {
      const p = ratePts[i];
      dl += (i ? 'L' : 'M') + sx(p.t).toFixed(1) + ',' + sy(p.v).toFixed(1);
    }
    const area = dl + 'L' + sx(x1).toFixed(1) + ',' + bottom.toFixed(1) + 'L' + m.l + ',' + bottom.toFixed(1) + 'Z';
    svg += '<path d="' + area + '" fill="url(#qgrad)"/>';
    svg += '<path d="' + dl + '" fill="none" stroke="var(--acc)" stroke-width="2" stroke-linejoin="round"/>';
    const lp = ratePts[ratePts.length - 1];
    svg += '<circle cx="' + sx(lp.t).toFixed(1) + '" cy="' + sy(lp.v).toFixed(1) + '" r="3.5" fill="var(--acc)"/>';
  }
  svg += '</g>';
  svg += '<g class="qh" style="display:none;pointer-events:none">'
    + '<line class="qh-line" y1="' + m.t + '" y2="' + bottom + '" stroke="var(--mut)" stroke-width="1" stroke-dasharray="3 3"/>'
    + '<circle class="qh-dot" r="4" fill="var(--fg)" stroke="var(--bg)" stroke-width="2"/></g>';
  svg += '</svg>';
  box.innerHTML = svg;
  QUOTA_CHART = { view, W, H, m, pw, ph, x0, x1, yMin, yMax, sx, sy, pts, bins, ratePts, rateW, span, limitedPlot,
    limit: Number(h.allowance != null ? h.allowance : d.limit) || 0 };
}

function initQuotaChartHover() {
  const box = $('qchart');
  const tip = $('qtip');
  if (!box || !tip) return;
  const hide = () => {
    tip.hidden = true;
    const g = box.querySelector('.qh');
    if (g) g.style.display = 'none';
  };
  box.addEventListener('mousemove', (ev) => {
    const g = QUOTA_CHART, d = QUOTA;
    if (!g || !d) { hide(); return; }
    const rect = box.getBoundingClientRect();
    if (!rect.width || !rect.height) { hide(); return; }
    const px = (ev.clientX - rect.left) * (g.W / rect.width);
    if (px < g.m.l - 2 || px > g.W - g.m.r + 2) { hide(); return; }
    const t = g.x0 + (px - g.m.l) / g.pw * (g.x1 - g.x0);
    const rows = [];
    let cx = px, cy = null;
    if (g.view === 'balance') {
      if (!g.pts.length) { hide(); return; }
      if (t < g.pts[0].t) { hide(); return; }
      let p = g.pts[0];
      for (const q of g.pts) { if (q.t <= t + 1e-9) p = q; else break; }
      cy = g.sy(p.v);
      rows.push('<div><b>' + qFmtFull(t) + '</b></div>');
      if (g.limitedPlot) {
        rows.push('<div><span class="m">余额 </span><b>' + fmtQ(p.v) + '</b>'
          + '<span class="m"> / ' + fmtQ(g.limit > 0 ? g.limit : g.yMax, 2) + '</span></div>');
      } else {
        rows.push('<div><span class="m">累计已用 </span><b>' + fmtQ(p.v) + '</b></div>');
      }
      if (p.k === 'use' && p.c != null) {
        rows.push('<div><span class="m">本次扣减 </span><b>−' + fmtQ(p.c, 2) + '</b>'
          + (p.m ? '<span class="m"> · ' + esc(p.m) + '</span>' : '') + '</div>');
      } else if (p.k === 'reset') {
        rows.push('<div class="m">新计费周期开始 · 额度恢复</div>');
      } else if (p.k === 'topup') {
        rows.push('<div><span class="m">额度调整 </span><b>+' + fmtQ(p.d, 2) + '</b>'
          + (p.lim != null ? '<span class="m"> → 额度 ' + fmtQ(p.lim, 0) + '</span>' : '') + '</div>');
      }
      if (p.derived) {
        rows.push('<div class="m">' + (p.k === 'hist'
          ? '按后台请求明细回推（虚线推算值，非实时采样）'
          : '虚线推算值（非实时采样）') + '</div>');
      } else if (p.k === 'live') {
        rows.push('<div class="m">实时余额（' + (d.updated_at ? fmtClock(d.updated_at) : '—') + ' 采样）</div>');
      } else if (p.k === 'base') {
        rows.push('<div class="m">区间起点余额</div>');
      }
    } else if (g.view === 'delta') {
      if (!g.bins.length) { hide(); return; }
      let best = null, bd = Infinity;
      for (const b of g.bins) {
        const dd = Math.abs((b.tx0 + b.tx1) / 2 - px);
        if (dd < bd) { bd = dd; best = b; }
      }
      if (!best || bd > 14) { hide(); return; }
      cx = (best.tx0 + best.tx1) / 2; cy = g.sy(best.v);
      const t0 = qFmtFull(best.t0), t1 = qFmtFull(best.t1);
      rows.push('<div><b>' + (t0 !== t1 ? t0 + ' – ' + t1.slice(11) : t0) + '</b></div>');
      rows.push('<div><span class="m">扣减合计 </span><b>' + fmtQ(best.v) + '</b><span class="m"> · ' + best.n + ' 次扣减</span></div>');
      if (best.top) rows.push('<div class="m">主要模型 ' + esc(best.top) + '</div>');
    } else {
      if (!g.ratePts.length) { hide(); return; }
      let best = g.ratePts[0], bd = Infinity;
      for (const p of g.ratePts) { const dd = Math.abs(p.t - t); if (dd < bd) { bd = dd; best = p; } }
      cx = g.sx(best.t); cy = g.sy(best.v);
      rows.push('<div><b>' + qFmtFull(best.t) + '</b></div>');
      rows.push('<div><span class="m">速率 </span><b>' + fmtQ(best.v, 1) + '</b><span class="m"> / 时</span></div>');
      rows.push('<div class="m">近 ' + (Q_WIN_LABEL[g.rateW] || Math.round(g.rateW / 60) + ' 分钟') + ' 消耗 ' + fmtQ(best.sum) + '</div>');
    }
    const grp = box.querySelector('.qh');
    if (grp && cy != null) {
      grp.style.display = '';
      const line = grp.querySelector('.qh-line'), dot = grp.querySelector('.qh-dot');
      const lx = Math.max(g.m.l, Math.min(g.W - g.m.r, cx));
      line.setAttribute('x1', lx.toFixed(1)); line.setAttribute('x2', lx.toFixed(1));
      dot.setAttribute('cx', lx.toFixed(1)); dot.setAttribute('cy', cy.toFixed(1));
    }
    tip.innerHTML = rows.join('');
    tip.hidden = false;
    const tw = tip.offsetWidth, th = tip.offsetHeight;
    const relX = ev.clientX - rect.left, relY = ev.clientY - rect.top;
    let left = relX + 14;
    if (left + tw > rect.width - 4) left = Math.max(4, relX - tw - 14);
    let top = relY - th - 12;
    if (top < 4) top = Math.min(rect.height - th - 4, relY + 14);
    tip.style.left = left + 'px';
    tip.style.top = Math.max(4, top) + 'px';
  });
  box.addEventListener('mouseleave', hide);
}

function quotaRange() {
  return ($('qrange') || {}).value || '24h';
}

let QUOTA_SEQ = 0;

async function loadQuota(force) {
  const seq = ++QUOTA_SEQ;
  const rkey = quotaRange();
  try {
    const r = await apiFetch('/api/quota?range=' + encodeURIComponent(rkey)
      + (force ? '&refresh=1' : ''));
    if (!r.ok) throw new Error('HTTP ' + r.status);
    const d = await r.json();
    if (seq !== QUOTA_SEQ || rkey !== quotaRange()) return false;
    QUOTA = d;
    renderQuota();
    maybeAutoConnectQuota();
    return true;
  } catch (e) {
    if (seq === QUOTA_SEQ) {
      const st = $('qstatus');
      if (st) { st.textContent = QUOTA ? '同步失败 · 旧数据' : '离线'; st.className = 'badge err'; }
      const qn = $('qnote');
      if (qn) { qn.textContent = '余额同步失败：' + (e.message || '网络错误'); qn.className = 'tip err'; }
    }
    return false;
  }
}

async function refreshQuota() {
  const btn = $('qrefresh');
  if (btn) btn.disabled = true;
  const rkey = quotaRange();
  try {
    const r = await apiFetch('/api/quota/refresh?range=' + encodeURIComponent(rkey), { method: 'POST' });
    if (r.ok && rkey === quotaRange()) {
      QUOTA = await r.json();
      QUOTA_SEQ++;
      renderQuota();
      await loadStats();
    }
  } catch (e) {} finally {
    if (btn) btn.disabled = false;
  }
}

async function syncQuotaHistory() {
  const btn = $('qsync');
  if (btn) { btn.disabled = true; btn.textContent = '同步中…'; }
  const rkey = quotaRange();
  try {
    const r = await apiFetch('/api/quota/history/sync?full=1&range=' + encodeURIComponent(rkey), { method: 'POST' });
    if (r.ok && rkey === quotaRange()) {
      QUOTA = await r.json();
      QUOTA_SEQ++;
      renderQuota();
      await loadStats();
    }
  } catch (e) {} finally {
    if (btn) { btn.disabled = false; btn.textContent = '同步历史'; }
  }
}

function setQuotaView(v) {
  QUOTA_VIEW = v;
  const seg = $('qview');
  if (seg) [...seg.querySelectorAll('button')].forEach((b) => b.classList.toggle('on', b.dataset.view === v));
  if (QUOTA) renderQuota();
}

let QUOTA_AUTO_TRIED = false;
let QUOTA_AUTO_TRIED_AT = 0;
let QUOTA_LOGIN_TIMER = null;

const QSRC_TEXT = {
  ok: '已登录 workbuddy.cn',
  no_session: '未登录 workbuddy.cn',
  app_bound: '已登录，但 Cookie 受系统级加密保护，无法自动读取',
  error: '读取失败',
  missing: '尚未创建登录窗口配置',
};
function qsrcClass(status) {
  if (status === 'ok') return 'ok';
  if (status === 'app_bound') return 'warn';
  if (status === 'no_session' || status === 'missing') return '';
  return 'err';
}
function renderQuotaSources(sources) {
  const box = $('qauthsources');
  if (!box) return;
  if (!sources || !sources.length) {
    box.innerHTML = '<li class="loading"><span>未发现可检测的本地登录态</span></li>';
    return;
  }
  box.innerHTML = sources.map((s) => {
    const txt = s.status === 'error' ? (s.detail || QSRC_TEXT.error)
      : (QSRC_TEXT[s.status] || s.detail || s.status);
    return '<li class="' + qsrcClass(s.status) + '"><b>' + esc(s.label) + '</b><span>'
      + esc(txt) + '</span></li>';
  }).join('');
}
function openQuotaAuth() {
  const dlg = $('qauthdlg');
  if (!dlg) return;
  const msg = $('qauthmsg');
  if (msg) { msg.textContent = ''; msg.className = 'tip'; }
  const box = $('qauthsources');
  if (box) box.innerHTML = '<li class="loading"><span>正在检测本地登录态…</span></li>';
  if (dlg.showModal) dlg.showModal(); else dlg.setAttribute('open', '');
  autoConnectQuotaAuth(false, true);
}
function closeQuotaAuth() {
  const dlg = $('qauthdlg');
  if (!dlg) return;
  if (dlg.close) dlg.close(); else dlg.removeAttribute('open');
}
function quotaAuthMsg(text, cls) {
  const msg = $('qauthmsg');
  if (msg) { msg.textContent = text; msg.className = 'tip' + (cls ? ' ' + cls : ''); }
}
async function loadQuotaAuthSources() {
  try {
    const r = await apiFetch('/api/quota/auth/sources');
    if (!r.ok) return null;
    const info = await r.json();
    renderQuotaSources(info.sources || []);
    const lg = info.login || {};
    if (lg.state === 'waiting') {
      quotaAuthMsg('已打开浏览器窗口，请在窗口中登录 workbuddy.cn；登录成功后会自动完成…', 'warn');
      startQuotaLoginPolling();
    } else if (lg.state === 'failed' && lg.error) {
      quotaAuthMsg(lg.error, 'err');
    } else if (info.auto && info.auto.error) {
      quotaAuthMsg(info.auto.error, 'warn');
    }
    return info;
  } catch (e) { return null; }
}
function maybeAutoConnectQuota() {
  if (QUOTA_AUTO_TRIED) return;
  const sy = (QUOTA && QUOTA.history && QUOTA.history.sync) || {};
  QUOTA_AUTO_TRIED = true;
  if (sy.has_auth && sy.ok) return;
  const lg = sy.login || {};
  if (lg.state === 'waiting') { startQuotaLoginPolling(); return; }
  // Skip a guaranteed-to-fail auto POST when a local scan already found zero
  // usable session cookies; manual retry stays available on the dialog button.
  const srcs = Array.isArray(sy.local_sources) ? sy.local_sources : [];
  if (srcs.length && !srcs.some((s) => s && s.status === 'ok')) return;
  QUOTA_AUTO_TRIED_AT = Date.now();
  autoConnectQuotaAuth(true);
}
async function autoConnectQuotaAuth(silent, fromDialog) {
  if (!silent) quotaAuthMsg('正在检测本地登录态并校验…');
  const btn = $('qauthauto');
  if (btn) btn.disabled = true;
  try {
    const r = await apiFetch('/api/quota/auth/auto?range=' + encodeURIComponent(quotaRange()), { method: 'POST' });
    const body = await r.json().catch(() => ({}));
    if (r.ok) {
      QUOTA = body; QUOTA_SEQ++; renderQuota();
      await loadStats();
      if (!silent) { quotaAuthMsg('已自动连接并同步历史', 'ok'); closeQuotaAuth(); }
      return true;
    }
    const err = (body.error && body.error.message) || '未检测到可用的本地登录态';
    if (fromDialog) {
      quotaAuthMsg(err, 'warn');
      await loadQuotaAuthSources();
    } else if (!silent) {
      quotaAuthMsg(err, 'warn');
    }
    return false;
  } catch (e) {
    if (!silent) quotaAuthMsg('请求失败', 'err');
    return false;
  } finally {
    if (btn) btn.disabled = false;
  }
}
async function startQuotaBrowserLogin() {
  const btn = $('qauthlogin');
  if (btn) btn.disabled = true;
  quotaAuthMsg('正在打开浏览器登录窗口…');
  try {
    const r = await apiFetch('/api/quota/auth/browser-login', { method: 'POST' });
    const body = await r.json().catch(() => ({}));
    if (r.ok) {
      quotaAuthMsg('已打开浏览器窗口，请在窗口中登录 workbuddy.cn；登录成功后会自动完成…', 'warn');
      startQuotaLoginPolling();
    } else {
      quotaAuthMsg((body.error && body.error.message) || '无法打开登录窗口', 'err');
    }
  } catch (e) { quotaAuthMsg('请求失败', 'err'); }
  if (btn) btn.disabled = false;
}
function stopQuotaLoginPolling() {
  if (QUOTA_LOGIN_TIMER) { clearInterval(QUOTA_LOGIN_TIMER); QUOTA_LOGIN_TIMER = null; }
}
function startQuotaLoginPolling() {
  if (QUOTA_LOGIN_TIMER) return;
  const startedAt = Date.now();
  QUOTA_LOGIN_TIMER = setInterval(async () => {
    if (Date.now() - startedAt > 330000) { stopQuotaLoginPolling(); return; }
    try {
      const r = await apiFetch('/api/quota/history');
      if (!r.ok) return;
      const st = await r.json();
      const lg = st.login || {};
      if (lg.state === 'done') {
        stopQuotaLoginPolling();
        const dlg = $('qauthdlg');
        if (dlg && dlg.open) closeQuotaAuth();
        await loadQuota();
        await loadStats();
      } else if (lg.state === 'failed') {
        stopQuotaLoginPolling();
        quotaAuthMsg(lg.error || '登录未完成', 'err');
        loadQuotaAuthSources();
      } else if (lg.state === 'waiting' && lg.detail) {
        quotaAuthMsg(lg.detail, 'warn');
      }
    } catch (e) {}
  }, 1500);
}
async function saveQuotaAuth() {
  const ta = $('qauthcookie');
  const val = ((ta && ta.value) || '').trim();
  if (!val) { quotaAuthMsg('请粘贴 Cookie', 'warn'); return; }
  const btn = $('qauthsave');
  if (btn) btn.disabled = true;
  quotaAuthMsg('校验登录态并回填全部历史…');
  try {
    const r = await apiFetch('/api/quota/auth?range=' + encodeURIComponent(quotaRange()), {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ cookie: val }),
    });
    const body = await r.json().catch(() => ({}));
    if (r.ok) {
      QUOTA = body; QUOTA_SEQ++; renderQuota();
      await loadStats();
      if (ta) ta.value = '';
      closeQuotaAuth();
    } else {
      quotaAuthMsg((body.error && body.error.message) || '保存失败', 'err');
    }
  } catch (e) { quotaAuthMsg('请求失败', 'err'); }
  if (btn) btn.disabled = false;
}
async function importQuotaAuthChrome() {
  // Legacy alias: /api/quota/auth/import-chrome now performs the same local auto-detection.
  return autoConnectQuotaAuth(false);
}

$('modelsbody').addEventListener('input', renderModelState);
initLogCols();
try { USAGE_TAB = localStorage.getItem('wb_usage_tab') === 'local' ? 'local' : 'account'; } catch (e) {}
setUsageTab(USAGE_TAB);
loadConfig(true);
loadUpstream();
loadKeyStatus();
refreshMerged(true);
initQuotaChartHover();
setInterval(() => refreshMerged(false), 5000);
setInterval(() => loadConfig(false), 30000);
setInterval(() => loadUpstream(false), 20000);
let __qResizeT = 0;
window.addEventListener('resize', () => {
  clearTimeout(__qResizeT);
  __qResizeT = setTimeout(() => { if (QUOTA) renderQuota(); }, 120);
});
