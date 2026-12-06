const $ = id => document.getElementById(id);
let settings = {};
let running = false;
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
  return ({registered: '注册成功', registered_with_key: '成功 · 已取 Key', failed: '失败', created_alias: '已创建邮箱', code_sent: '验证码已发送'})[status] || status;
}

function addResult(result) {
  const body = $('results');
  body.querySelector('.empty')?.parentElement?.remove();
  const row = document.createElement('tr');
  [result.email, result.password].forEach(value => { const td = document.createElement('td'); td.textContent = value; row.appendChild(td); });
  const status = document.createElement('td');
  status.className = `table-status ${result.status}`;
  status.textContent = statusText(result.status);
  row.appendChild(status);
  const detail = document.createElement('td');
  detail.textContent = result.client_key || result.error || '—';
  row.appendChild(detail);
  body.prepend(row);
}

function renderSettings(data) {
  settings = data;
  $('source-name').textContent = data.source || '本地 Chrome / Edge';
  $('source-profile').textContent = data.profile ? data.profile.replace(/.*User Data[\\/]/, 'Chrome · ') : '只读 localStorage，不修改浏览器数据';
  const pickupCount = (data.aliases || []).filter(alias => alias.pickup_url).length;
  $('token').textContent = data.aliases?.length ? `${data.aliases.length} 个邮箱 · ${pickupCount} 个取件地址` : '尚未导入';
  $('import-time').textContent = data.imported_at ? `保存于 ${data.imported_at.replace('T', ' ').slice(0, 19)}` : '邮箱与取件地址保存到本地清单';
  const badge = $('source-badge');
  badge.textContent = data.token_masked ? '浏览器已连接' : '等待同步';
  badge.className = `badge${data.token_masked ? '' : ' waiting'}`;
  const select = $('account');
  const current = data.account_id;
  select.replaceChildren();
  (data.accounts || []).forEach(account => {
    const option = document.createElement('option');
    option.value = account.id;
    option.textContent = `${account.name} · ${account.icloud_email || account.real_email || account.id}`;
    option.selected = account.id === current;
    select.appendChild(option);
  });
  if (!data.accounts?.length) { const option = document.createElement('option'); option.textContent = '未发现账号'; select.appendChild(option); }
  const selected = data.accounts?.find(a => a.id === current);
  $('account-detail').textContent = selected ? `${selected.status || '未知状态'} · ${selected.host || 'iCloud'}` : '读取账号与隐私邮箱列表';
  $('alias-count').textContent = String(data.aliases?.length || 0);
  const aliases = $('aliases');
  aliases.replaceChildren();
  if (!data.aliases?.length) { aliases.innerHTML = '<div class="empty">当前账号还没有隐私邮箱</div>'; }
  (data.aliases || []).forEach(alias => {
    const item = document.createElement('div'); item.className = 'alias';
    item.dataset.email = (alias.email || '').toLowerCase();
    const email = document.createElement('div'); email.className = 'alias-email'; email.textContent = alias.email;
    const meta = document.createElement('div'); meta.className = 'alias-meta';
    meta.innerHTML = `<span class="active-dot"></span>${alias.active === false ? '已停用' : '可接收邮件'}${alias.label ? ' · ' + alias.label : ''}`;
    const pickup = document.createElement('div'); pickup.className = 'alias-pickup';
    if (alias.pickup_url) {
      const code = document.createElement('code'); code.textContent = alias.pickup_url; code.title = alias.pickup_url;
      const copy = document.createElement('button'); copy.className = 'copy-pickup'; copy.textContent = '复制取件地址';
      copy.addEventListener('click', async () => { await navigator.clipboard.writeText(alias.pickup_url); copy.textContent = '已复制'; setTimeout(() => copy.textContent = '复制取件地址', 1500); });
      pickup.append(code, copy);
    } else { pickup.innerHTML = '<span class="no-pickup">未生成取件地址</span>'; }
    item.append(email, meta, pickup); aliases.appendChild(item);
  });
  if (data.proxy) renderProxy(data.proxy);
}

function renderProxy(proxy) {
  $('ycProxy').value = proxy.yescaptcha_proxy || '';
  $('mailProxy').value = proxy.icloud_proxy || '';
  $('proxyUser').value = proxy.username || '';
  $('rotateUrl').value = proxy.rotate_url || '';
  $('proxyPassword').placeholder = proxy.password_set ? '已保存，留空保持不变' : '无认证可留空';
}

function proxyPayload() {
  return {yescaptcha_proxy: $('ycProxy').value.trim(), icloud_proxy: $('mailProxy').value.trim(), username: $('proxyUser').value.trim(), password: $('proxyPassword').value, rotate_url: $('rotateUrl').value.trim()};
}

async function request(url, options = {}) {
  const response = await fetch(url, {headers: {'Content-Type': 'application/json'}, ...options});
  const data = await response.json();
  if (!response.ok) throw new Error(data.detail || '请求失败');
  return data;
}

async function syncBrowser() {
  const button = $('sync'); button.disabled = true; button.textContent = '正在读取浏览器…';
  try { const data = await request('/api/import-browser', {method: 'POST', body: '{}'}); renderSettings(data.settings); toast(data.message); }
  catch (error) { toast(error.message, true); addLog({time: new Date().toLocaleTimeString(), message: error.message, kind: 'error'}); }
  finally { button.disabled = false; button.innerHTML = '<span>↻</span> 从浏览器同步邮箱'; }
}

function setRunning(value) { running = value; $('start').disabled = value; $('stop').disabled = !value; $('run-state').textContent = value ? '注册任务运行中…' : '准备就绪'; }

$('sync').addEventListener('click', syncBrowser);
$('account').addEventListener('change', async event => {
  try { renderSettings(await request('/api/select-account', {method: 'POST', body: JSON.stringify({account_id: event.target.value})})); }
  catch (error) { toast(error.message, true); }
});
$('start').addEventListener('click', async () => {
  const config = {count: Number($('count').value), interval: Number($('interval').value), headless: $('headless').checked, fetch_key: $('fetchKey').checked, mail_timeout: Number($('mailTimeout').value), captcha_timeout: Number($('captchaTimeout').value)};
  try { await request('/api/run', {method: 'POST', body: JSON.stringify(config)}); setRunning(true); }
  catch (error) { toast(error.message, true); }
});
$('stop').addEventListener('click', async () => { await request('/api/stop', {method: 'POST', body: '{}'}); $('stop').disabled = true; });
$('clear-log').addEventListener('click', () => $('logs').replaceChildren());
$('aliasSearch').addEventListener('input', event => {
  const keyword = event.target.value.trim().toLowerCase();
  document.querySelectorAll('.alias').forEach(item => { item.style.display = item.dataset.email.includes(keyword) ? '' : 'none'; });
});
$('save-proxy').addEventListener('click', async () => {
  try { renderProxy(await request('/api/proxy', {method: 'POST', body: JSON.stringify(proxyPayload())})); $('proxyPassword').value = ''; toast('代理配置已保存'); }
  catch (error) { toast(error.message, true); }
});
$('test-proxy').addEventListener('click', async () => {
  $('proxy-result').textContent = '正在测试两个出口……';
  try {
    const result = await request('/api/proxy/test', {method: 'POST', body: JSON.stringify(proxyPayload())});
    $('proxy-result').textContent = `iCloud ${result.icloud.ok ? '正常' : '失败'} · YesCaptcha ${result.yescaptcha.ok ? '正常' : '失败'}`;
    toast($('proxy-result').textContent, !result.icloud.ok || !result.yescaptcha.ok);
  } catch (error) { toast(error.message, true); $('proxy-result').textContent = error.message; }
});

async function init() {
  try { const state = await request('/api/state'); renderSettings(state.settings); (state.results || []).reverse().forEach(addResult); setRunning(state.running); } catch (error) { toast(error.message, true); }
  const events = new EventSource('/api/events');
  events.onmessage = event => {
    const item = JSON.parse(event.data);
    if (item.type === 'snapshot') { $('logs').replaceChildren(); item.data.forEach(addLog); }
    if (item.type === 'log') { addLog(item.data); if (/任务完成|任务结束/.test(item.data.message)) setRunning(false); }
    if (item.type === 'result') addResult(item.data);
  };
  setInterval(async () => {
    if (running) {
      const state = await request('/api/state');
      setRunning(state.running);
    }
  }, 5000);
}
init();
