const $ = id => document.getElementById(id);
let settings = {};
let running = false;
let claimBusy = false;
let claimEmail = '';
let claimStage = '';
let toastTimer;

function toast(message, error = false) {
  const el = $('toast');
  el.textContent = message;
  el.className = `toast show${error ? ' error' : ''}`;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => el.className = 'toast', 4000);
}

function addLog(item) {
  const logs = $('logs');
  logs.querySelector('.empty')?.remove();
  const line = document.createElement('div');
  line.className = `log-line ${item.kind || 'info'}`;
  const time = document.createElement('span');
  time.className = 'log-time';
  time.textContent = item.time;
  const message = document.createElement('span');
  message.className = 'log-message';
  message.textContent = item.message;
  line.append(time, message);
  logs.appendChild(line);
  logs.scrollTop = logs.scrollHeight;
}

function statusText(status) {
  return ({registered: '注册成功', registered_with_key: '成功 · 已取 Key', registering: '注册中', failed: '失败', created_alias: '准备注册', code_sent: '验证码已发送'})[status] || status || '未注册';
}

function trialText(result) {
  if (result.trial_points) return `+${result.trial_points} 点`;
  if (result.trial_status === 'contact') return '需联系客服';
  if (result.trial_status === 'failed') return '未领取';
  if (result.trial_status === 'partial') return '部分领取';
  return '—';
}

function claimButton(stage, label) {
  const button = document.createElement('button');
  button.className = `claim-btn ${stage}`;
  button.dataset.stage = stage;
  button.textContent = label;
  return button;
}

function updateClaimButtons(row) {
  const registered = String(row.dataset.status || '').startsWith('registered');
  const first = row.dataset.trialFirst === '1';
  const second = row.dataset.trialSecond === '1';
  row.querySelectorAll('.claim-btn').forEach(button => {
    const stage = button.dataset.stage;
    const done = stage === 'first' ? first : second;
    let disabled = claimBusy || !registered;
    if (stage === 'first') disabled = disabled || first;
    else disabled = disabled || !first || second;
    button.disabled = disabled;
    const active = claimBusy && row.dataset.email === claimEmail && claimStage === stage;
    button.textContent = active ? '领取中…' : done ? (stage === 'first' ? '已领 500' : '已领 1000') : (stage === 'first' ? '领 500' : '领 1000');
    button.classList.toggle('loading', active);
  });
}

function setClaimRunning(value, email = '', stage = '') {
  claimBusy = value;
  claimEmail = email;
  claimStage = stage;
  document.querySelectorAll('#results tr[data-email]').forEach(updateClaimButtons);
  $('start').disabled = value || running;
  $('run-state').textContent = value ? '正在领取体验点…' : (running ? '注册任务运行中…' : '准备就绪');
}

function addResult(result) {
  const body = $('results');
  body.querySelector('.empty')?.parentElement?.remove();
  const row = document.createElement('tr');
  row.dataset.email = String(result.email || '').toLowerCase();
  row.dataset.status = result.status || '';
  row.dataset.trialFirst = result.trial_first === '1' ? '1' : '';
  row.dataset.trialSecond = result.trial_second === '1' ? '1' : '';
  [result.email, result.password].forEach(value => { const td = document.createElement('td'); td.textContent = value; row.appendChild(td); });
  const status = document.createElement('td');
  status.className = `table-status ${result.status}`;
  status.textContent = statusText(result.status);
  row.appendChild(status);
  const trial = document.createElement('td');
  trial.textContent = trialText(result);
  if (result.trial_error) trial.title = result.trial_error;
  trial.className = `trial-cell ${result.trial_status || ''}`;
  row.appendChild(trial);
  const detail = document.createElement('td');
  detail.className = 'detail-cell';
  detail.textContent = result.client_key || result.error || result.trial_error || '—';
  if (result.client_key && result.trial_error) detail.title = result.trial_error;
  row.appendChild(detail);
  const action = document.createElement('td');
  action.className = 'action-cell';
  action.append(claimButton('first', '领 500'), claimButton('second', '领 1000'));
  row.appendChild(action);
  updateClaimButtons(row);
  body.prepend(row);
}

function updateTrialRow(result) {
  const row = [...document.querySelectorAll('#results tr')].find(item => item.dataset.email === String(result.email || '').toLowerCase());
  if (!row) { addResult(result); return; }
  const trial = row.querySelector('.trial-cell');
  if (trial) {
    trial.textContent = trialText(result);
    trial.title = result.trial_error || '';
    trial.className = `trial-cell ${result.trial_status || ''}`;
  }
  const detail = row.querySelector('.detail-cell');
  if (detail && result.client_key && !result.error) detail.textContent = result.client_key;
  const status = row.querySelector('.table-status');
  if (status && result.status) { status.textContent = statusText(result.status); status.className = `table-status ${result.status}`; }
  if (result.status) row.dataset.status = result.status;
  if (result.trial_first !== undefined) row.dataset.trialFirst = result.trial_first === '1' ? '1' : '';
  if (result.trial_second !== undefined) row.dataset.trialSecond = result.trial_second === '1' ? '1' : '';
  updateClaimButtons(row);
}

function pickupLabel(row) {
  return row.pickup_url ? '有取件地址' : '缺少取件地址';
}

function buildMailboxCard(row) {
  const item = document.createElement('div');
  item.className = `alias ${row.status || ''}`;
  item.dataset.email = String(row.email || '').toLowerCase();

  const head = document.createElement('div');
  head.className = 'alias-head';
  const email = document.createElement('div');
  email.className = 'alias-email';
  email.textContent = row.email || '';
  const badge = document.createElement('span');
  badge.className = `alias-status ${row.status || 'available'}`;
  badge.textContent = statusText(row.status);
  head.append(email, badge);

  const meta = document.createElement('div');
  meta.className = 'alias-meta';
  const bits = [pickupLabel(row)];
  if (row.label) bits.push(row.label);
  if (row.trial_status || row.trial_points) bits.push(`体验点 ${trialText(row)}`);
  meta.textContent = bits.join(' · ');

  const pickup = document.createElement('div');
  pickup.className = 'alias-pickup';
  if (row.pickup_url) {
    const code = document.createElement('code');
    code.textContent = row.pickup_url;
    code.title = row.pickup_url;
    const copy = document.createElement('button');
    copy.className = 'copy-pickup';
    copy.textContent = '复制取件地址';
    copy.addEventListener('click', async () => {
      await navigator.clipboard.writeText(row.pickup_url);
      copy.textContent = '已复制';
      setTimeout(() => copy.textContent = '复制取件地址', 1500);
    });
    pickup.append(code, copy);
  } else {
    const missing = document.createElement('span');
    missing.className = 'no-pickup';
    missing.textContent = '缺少 pickup_url，无法收取验证码';
    pickup.appendChild(missing);
  }

  item.append(head, meta, pickup);
  if (row.status === 'failed' || row.status === 'registering') {
    const retry = document.createElement('button');
    retry.className = 'alias-retry';
    retry.textContent = row.status === 'failed' ? '重试' : '重置状态';
    item.appendChild(retry);
  }
  return item;
}

function applySearchFilter() {
  const keyword = $('aliasSearch').value.trim().toLowerCase();
  document.querySelectorAll('.alias').forEach(item => { item.style.display = item.dataset.email.includes(keyword) ? '' : 'none'; });
}

function refreshCounts() {
  const rows = settings.mailboxes || settings.aliases || [];
  const registered = rows.filter(row => ['registered', 'registered_with_key'].includes(row.status)).length;
  const failed = rows.filter(row => row.status === 'failed').length;
  const available = rows.filter(row => ['', 'available'].includes(row.status || '') && row.pickup_url).length;
  $('token').textContent = rows.length ? `${rows.length} 个邮箱 · ${rows.filter(row => row.pickup_url).length} 个取件地址` : '尚未导入';
  $('mailbox-progress').textContent = rows.length ? `已注册 ${registered} · 可用 ${available} · 失败 ${failed}` : '等待导入';
  $('alias-count').textContent = String(rows.length);
  const badge = $('source-badge');
  badge.textContent = rows.length ? '已导入' : '等待导入';
  badge.className = `badge${rows.length ? '' : ' waiting'}`;
}

function renderMailboxCard(row) {
  const email = String(row.email || '').toLowerCase();
  const mailboxes = settings.mailboxes || settings.aliases || [];
  const base = mailboxes.find(item => String(item.email || '').toLowerCase() === email);
  const merged = {...(base || {}), ...row, email: row.email || base?.email || ''};
  const index = mailboxes.findIndex(item => String(item.email || '').toLowerCase() === email);
  if (index >= 0) mailboxes[index] = merged; else mailboxes.push(merged);
  const list = $('aliases');
  list.querySelector('.empty')?.remove();
  const card = buildMailboxCard(merged);
  const existing = [...list.querySelectorAll('.alias')].find(item => item.dataset.email === card.dataset.email);
  if (existing) existing.replaceWith(card); else list.prepend(card);
  refreshCounts();
  applySearchFilter();
}

function renderAliases(rows) {
  const list = $('aliases');
  list.replaceChildren();
  if (!rows.length) {
    list.innerHTML = '<div class="empty">导入邮箱清单后显示</div>';
    return;
  }
  rows.forEach(row => list.appendChild(buildMailboxCard(row)));
  applySearchFilter();
}

function renderSettings(data) {
  settings = data;
  $('source-name').textContent = data.source || '本地邮箱清单';
  $('import-time').textContent = data.imported_at ? `最近更新 ${data.imported_at.replace('T', ' ').slice(0, 19)}` : '导入后保存到 mailboxes.csv';
  renderAliases(data.mailboxes || data.aliases || []);
  refreshCounts();
  if (data.proxy) renderProxy(data.proxy);
}

function renderProxy(proxy) {
  $('ycProxy').value = proxy.yescaptcha_proxy || '';
  $('mailProxy').value = proxy.icloud_proxy || '';
  $('proxyUser').value = proxy.username || '';
  $('rotateUrl').value = proxy.rotate_url || '';
  $('proxyScheme').value = proxy.extract_scheme || 'socks5';
  $('proxyPassword').placeholder = proxy.password_set ? '已保存，留空保持不变' : '无认证可留空';
}

function proxyPayload() {
  return {yescaptcha_proxy: $('ycProxy').value.trim(), icloud_proxy: $('mailProxy').value.trim(), username: $('proxyUser').value.trim(), password: $('proxyPassword').value, rotate_url: $('rotateUrl').value.trim(), extract_scheme: $('proxyScheme').value};
}

async function request(url, options = {}) {
  const response = await fetch(url, {headers: {'Content-Type': 'application/json'}, ...options});
  const data = await response.json();
  if (!response.ok) throw new Error(data.detail || '请求失败');
  return data;
}

async function importMailboxes() {
  const input = $('mailbox-file');
  const file = input.files?.[0];
  if (!file) return;
  const button = $('import-mailboxes');
  button.disabled = true;
  button.textContent = '正在导入…';
  try {
    const content = await file.text();
    const data = await request('/api/mailboxes/import', {method: 'POST', body: JSON.stringify({content})});
    renderSettings(data.settings);
    toast(data.message);
  } catch (error) {
    toast(error.message, true);
    addLog({time: new Date().toLocaleTimeString(), message: error.message, kind: 'error'});
  } finally {
    input.value = '';
    button.disabled = false;
    button.innerHTML = '<span>↑</span> 导入邮箱 CSV';
  }
}

function setRunning(value) {
  running = value;
  $('start').disabled = value || claimBusy;
  $('stop').disabled = !value;
  $('run-state').textContent = value ? '注册任务运行中…' : (claimBusy ? '正在领取体验点…' : '准备就绪');
}

$('import-mailboxes').addEventListener('click', () => $('mailbox-file').click());
$('mailbox-file').addEventListener('change', importMailboxes);

$('aliases').addEventListener('click', async event => {
  const button = event.target.closest('.alias-retry');
  if (!button) return;
  const email = button.closest('.alias')?.dataset.email || '';
  button.disabled = true;
  try {
    const data = await request('/api/mailboxes/reset', {method: 'POST', body: JSON.stringify({email})});
    renderSettings(data.settings);
    toast(`${email} 已重置为未注册`);
  } catch (error) {
    toast(error.message, true);
    button.disabled = false;
  }
});

$('start').addEventListener('click', async () => {
  const config = {count: Number($('count').value), interval: Number($('interval').value), headless: $('headless').checked, fetch_key: $('fetchKey').checked, claim_trial: false, mail_timeout: Number($('mailTimeout').value), captcha_timeout: Number($('captchaTimeout').value)};
  try { await request('/api/run', {method: 'POST', body: JSON.stringify(config)}); setRunning(true); }
  catch (error) { toast(error.message, true); }
});
$('stop').addEventListener('click', async () => { await request('/api/stop', {method: 'POST', body: '{}'}); $('stop').disabled = true; });
$('results').addEventListener('click', async event => {
  const button = event.target.closest('.claim-btn');
  if (!button) return;
  const row = button.closest('tr');
  const email = row?.dataset.email || '';
  const stage = button.dataset.stage;
  try {
    await request('/api/accounts/claim', {method: 'POST', body: JSON.stringify({email, stage})});
    setClaimRunning(true, email, stage);
  } catch (error) { toast(error.message, true); }
});
$('clear-log').addEventListener('click', () => $('logs').replaceChildren());
$('aliasSearch').addEventListener('input', applySearchFilter);
$('save-proxy').addEventListener('click', async () => {
  try { renderProxy(await request('/api/proxy', {method: 'POST', body: JSON.stringify(proxyPayload())})); $('proxyPassword').value = ''; toast('代理配置已保存'); }
  catch (error) { toast(error.message, true); }
});
$('test-proxy').addEventListener('click', async () => {
  $('proxy-result').textContent = '正在测试两个出口……';
  try {
    const result = await request('/api/proxy/test', {method: 'POST', body: JSON.stringify(proxyPayload())});
    $('proxy-result').textContent = `取件 ${result.icloud.ok ? '正常' : '失败'} · YesCaptcha ${result.yescaptcha.ok ? '正常' : '失败'}`;
    toast($('proxy-result').textContent, !result.icloud.ok || !result.yescaptcha.ok);
  } catch (error) { toast(error.message, true); $('proxy-result').textContent = error.message; }
});

async function init() {
  try {
    const state = await request('/api/state');
    renderSettings(state.settings);
    (state.results || []).reverse().forEach(addResult);
    setRunning(state.running);
    setClaimRunning(state.claim_running, state.claim_email, state.claim_stage);
  } catch (error) { toast(error.message, true); }
  const events = new EventSource('/api/events');
  events.onmessage = event => {
    const item = JSON.parse(event.data);
    if (item.type === 'snapshot') { $('logs').replaceChildren(); item.data.forEach(addLog); }
    if (item.type === 'log') {
      addLog(item.data);
      if (/任务完成|任务结束/.test(item.data.message)) setRunning(false);
    }
    if (item.type === 'result') { addResult(item.data); renderMailboxCard(item.data); }
    if (item.type === 'trial') { updateTrialRow(item.data); renderMailboxCard(item.data); }
    if (item.type === 'mailbox') renderMailboxCard(item.data);
    if (item.type === 'claim') setClaimRunning(item.data.running, item.data.email || '', item.data.stage || '');
  };
  setInterval(async () => {
    if (running || claimBusy) {
      try {
        const state = await request('/api/state');
        setRunning(state.running);
        setClaimRunning(state.claim_running, state.claim_email, state.claim_stage);
      } catch (error) { /* 忽略轮询失败 */ }
    }
  }, 5000);
}
init();
