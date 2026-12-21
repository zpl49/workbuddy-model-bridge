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

async function loadConfig() {
  try {
    const d = await (await apiFetch('/api/config')).json();
    $('status').textContent = '运行中';
    $('status').className = 'badge ok';
    $('port').textContent = ':' + d.port;
    $('base_url').textContent = d.base_url;
    $('ep_chat').textContent = d.endpoints.chat;
    $('ep_resp').textContent = d.endpoints.responses;
    $('upstream_url').textContent = d.upstream || '—';
    renderModels(d.models);
  } catch (e) {
    $('status').textContent = '离线';
    $('status').className = 'badge';
  }
}

async function loadUpstream() {
  const s = $('upstream');
  s.innerHTML = '<option value="">加载中…</option>';
  try {
    const d = await (await apiFetch('/api/upstream-models')).json();
    UPSTREAM = d.data || [];
    if (!UPSTREAM.length) {
      s.innerHTML = '<option value="">无模型</option>';
      $('srcnote').textContent = 'product.json 不可读';
      $('srcnote').className = 'tip err';
      return;
    }
    $('srcnote').textContent = 'product.json · ' + UPSTREAM.length + ' 个模型';
    $('srcnote').className = 'tip';
    s.innerHTML = '<option value="">选择模型…</option>' + UPSTREAM.map((m) => {
      const name = (m.name && m.name !== m.id) ? m.name + ' (' + m.id + ')' : m.id;
      const ctx = m.context_window ? Math.round(m.context_window / 1000) + 'k' : '';
      return '<option value="' + esc(m.id) + '">' + esc(name) + (ctx ? ' · ' + ctx : '') + '</option>';
    }).join('');
  } catch (e) {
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
}

function addRow() {
  const cur = readTable();
  cur.push({ name: '', id: '', real_model: null, context_window: 200000,
             capabilities: ['chat', 'tools', 'reasoning'] });
  renderModels(cur);
  flash('已新增一行');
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

function delRow(i) { $('modelsbody').deleteRow(i); }

function addFromUpstream() {
  const id = $('upstream').value;
  if (!id) return flash('先选模型');
  const cur = readTable();
  if (cur.some((m) => m.id === id)) return flash('已存在');
  const src = UPSTREAM.find((m) => m.id === id) || {};
  cur.push({
    name: src.name || id, id, real_model: id,
    context_window: src.context_window || 200000,
    capabilities: src.capabilities || ['chat', 'tools', 'reasoning'],
  });
  renderModels(cur);
  flash('已加入');
}

async function saveModels() {
  const models = readTable();
  if (!models.length) return flash('至少保留一个模型');
  try {
    const r = await apiFetch('/api/models', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ models }),
    });
    const d = await r.json();
    if (!r.ok) throw new Error(d.error?.message || '保存失败');
    flash('已保存 ' + models.length + ' 个');
    await loadConfig();
  } catch (e) { flash('保存失败'); }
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

function renderStats(d) {
  const agg = d.aggregate_usage || {};
  const recent = d.recent || [];
  const totalTok = (agg.input_tokens || 0) + (agg.output_tokens || 0);
  $('statsbox').innerHTML =
      tile('请求总数', fmtInt(d.total_requests), '失败 ' + fmtInt(d.failed_requests))
    + tile('成功率', (d.success_rate_pct || 0).toFixed(1) + '%', '窗口 ' + recent.length + ' 条')
    + tile('Token 总量', fmtTok(totalTok), '入 ' + fmtTok(agg.input_tokens) + ' · 出 ' + fmtTok(agg.output_tokens))
    + tile('缓存命中率', (d.cache_hit_rate_pct || 0).toFixed(1) + '%', '缓存读 ' + fmtTok(agg.cache_read_input_tokens))
    + tile('Credits', fmtCred(d.total_credits), '推理 ' + fmtTok(agg.reasoning_tokens))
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
  $('statsmeta').textContent = '更新 ' + fmtClock(new Date().toISOString());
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

function renderLogs() {
  if (!LAST_STATS) return;
  const list = (LAST_STATS.recent || []).slice().reverse();
  const status = ($('logstatus') || {}).value || 'all';
  const q = (($('logsearch') || {}).value || '').trim().toLowerCase();
  const filtered = list.filter((r) => {
    if (status !== 'all' && r.status !== status) return false;
    if (!q) return true;
    return [r.request_id, r.model, r.real_model, r.endpoint, r.upstream_id]
      .some((v) => String(v || '').toLowerCase().includes(q));
  });
  const LIMIT = 100;
  const rows = filtered.slice(0, LIMIT);
  $('logbody').innerHTML = rows.length ? rows.map((r) => {
    const u = r.usage || {};
    const ok = r.status === 'ok';
    const id = String(r.request_id || '');
    const open = EXPANDED.has(id);
    const ep = String(r.endpoint || '').replace('/v1/', '');
    let html = '<tr class="log-row" data-id="' + esc(id) + '" onclick="toggleLog(this.dataset.id)">'
      + '<td class="mono">' + esc(fmtClock(r.ts)) + '</td>'
      + '<td class="mono">' + esc(r.real_model || r.model || '—') + '</td>'
      + '<td>' + esc(ep || '—') + (r.streaming ? ' <span class="tag">stream</span>' : '') + '</td>'
      + '<td><span class="pill ' + (ok ? 'ok' : 'err') + '">' + (ok ? '成功' : '失败') + '</span></td>'
      + '<td class="num">' + esc(fmtMs(r.latency_ms)) + '</td>'
      + '<td class="num">' + esc(r.ttft_ms ? fmtMs(r.ttft_ms) : '—') + '</td>'
      + '<td class="num">' + esc(fmtTok(u.input_tokens)) + '</td>'
      + '<td class="num">' + esc(fmtTok(u.output_tokens)) + '</td>'
      + '<td class="num">' + esc(fmtTok(u.cache_read_input_tokens)) + '</td>'
      + '<td class="num">' + esc(fmtCred(r.credits)) + '</td>'
      + '<td class="arrow">' + (open ? '▾' : '▸') + '</td>'
      + '</tr>';
    if (open) html += '<tr class="log-detail"><td colspan="11">' + detailHtml(r) + '</td></tr>';
    return html;
  }).join('') : '<tr><td colspan="11" class="empty">无匹配记录</td></tr>';
  $('lognote').textContent = '共 ' + filtered.length + ' 条'
    + (filtered.length > LIMIT ? '，显示最近 ' + LIMIT + ' 条' : '')
    + ' · 点击记录查看详情';
}

function toggleLog(id) {
  if (!id) return;
  if (EXPANDED.has(id)) EXPANDED.delete(id); else EXPANDED.add(id);
  renderLogs();
}

async function loadStats() {
  try {
    const d = await (await apiFetch('/stats')).json();
    LAST_STATS = d;
    renderStats(d);
    renderLogs();
  } catch (e) {}
}

function setKeyStatus(text, cls) {
  const el = $('keystatus');
  el.textContent = text;
  el.className = 'tip' + (cls ? ' ' + cls : '');
}

async function loadKeyStatus() {
  try {
    const d = await (await apiFetch('/api/key-status')).json();
    if (d.configured) setKeyStatus(d.masked + ' · ' + d.source, 'ok');
    else setKeyStatus('未配置', 'warn');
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
  try {
    const r = await apiFetch('/api/key', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ key: k }),
    });
    const d = await r.json();
    if (!r.ok) throw new Error(d.error?.message || '保存失败');
    $('apikey').value = '';
    setKeyStatus(d.masked, 'ok');
    runDiag();
  } catch (e) { setKeyStatus('保存失败', 'err'); }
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
    loadKeyStatus();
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

loadConfig();
loadUpstream();
loadStats();
loadKeyStatus();
setInterval(loadStats, 5000);
setInterval(loadConfig, 30000);
