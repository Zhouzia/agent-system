const content = document.querySelector('#content');
const panel = document.querySelector('#panel');
const panelContent = document.querySelector('#panel-content');
const notice = document.querySelector('#notice');
const settingsMenu = document.querySelector('#settings-menu');

const taskTypes = {
  code: '编程', review: '代码审查', research: '调研', writing: '写作',
  data: '数据分析', design: '设计', general: '通用', auto: '自动识别',
};

const kinds = {
  codex: 'Codex CLI', claude: 'Claude Code', agy: 'Antigravity CLI',
  deepseek: 'DeepSeek API', chat: 'OpenAI 兼容 API', webhook: 'Webhook', manual: '手动执行', mock: '演示 Agent', kimi_mailbox: 'Kimi Work 共享文件夹',
  kimi_local: 'Kimi Work 本机 JSON-RPC',
};

const statuses = {
  queued: ['排队中', ''], running: ['运行中', 'busy'], succeeded: ['已完成', 'good'],
  failed: ['失败', 'bad'], uncertain: ['待确认', 'warn'], manual: ['待人工处理', 'warn'],
  cancelled: ['已取消', ''], rate_limited: ['厂商限流', 'warn'],
};

const pages = {
  chat: ['聊天', '向主 Agent 发送目标，查看回复并继续追问。'],
  overview: ['额度总览', '查看各账户的剩余额度和任务执行状态。'],
  agents: ['Agent 账户', '管理执行接口、任务类型和每个账户的额度窗口。'],
  discovery: ['本机 AI 发现', '扫描本机 AI 软件，并向已接入共享目录的软件查询模型、用量和额度。'],
  tasks: ['任务队列', '派发子任务，查看结果和执行记录。'],
};
const pendingActions = new Set(['refresh-agent', 'test-deepseek', 'demo-agent', 'retry-job', 'cancel-job', 'refresh-job', 'reload']);

const numberFormat = new Intl.NumberFormat('zh-CN', { maximumFractionDigits: 2 });
const dateFormat = new Intl.DateTimeFormat('zh-CN', {
  month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit', hourCycle: 'h23',
});
const model = { agents: [], jobs: [], types: Object.keys(taskTypes).filter((key) => key !== 'auto') };
let taskFilter = 'all';
let connectionError = '';
let snapshot;
let stateRequest;
let noticeTimer;
let formRowId = 0;
let discovery;
let scanning = false;

function escape(value) {
  return String(value ?? '').replace(/[&<>"']/g, (symbol) => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
  })[symbol]);
}

function date(timestamp) {
  return timestamp ? dateFormat.format(new Date(timestamp * 1000)) : '—';
}

function localDateInput(timestamp) {
  if (!timestamp) return '';
  const dateValue = new Date(timestamp * 1000);
  return new Date(dateValue.valueOf() - dateValue.getTimezoneOffset() * 60000).toISOString().slice(0, 16);
}

function action(label, name, className = '', id = '') {
  return `<button class="button ${className}" type="button" data-action="${name}"${id ? ` data-id="${escape(id)}"` : ''}>${label}</button>`;
}

function statusPill(status) {
  const [label, style] = statuses[status] || [status, ''];
  return `<span class="pill ${style}">${escape(label)}</span>`;
}

function notify(message, error = false) {
  clearTimeout(noticeTimer);
  notice.textContent = message;
  notice.classList.toggle('error', error);
  notice.hidden = false;
  noticeTimer = setTimeout(() => { notice.hidden = true; }, 5000);
}

async function api(path, body) {
  const response = await fetch(path, body === undefined ? undefined : {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
  });
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(data.error?.message || data.error || data.message || `请求失败（${response.status}）`);
  return data;
}

function loadState() {
  if (stateRequest) return stateRequest;
  let changed = false;
  stateRequest = api('/api/state').then((data) => {
    const current = JSON.stringify(data);
    changed = current !== snapshot || Boolean(connectionError);
    snapshot = current;
    connectionError = '';
    Object.assign(model, data);
  }).catch((error) => {
    changed = error.message !== connectionError;
    connectionError = error.message;
  }).finally(() => {
    stateRequest = undefined;
    if (changed) render();
    if (activePage() === 'chat') refreshChat();
  });
  return stateRequest;
}

function activePage() {
  const page = location.hash.slice(1);
  return Object.hasOwn(pages, page) ? page : 'chat';
}

function renderHeader(page) {
  const [title, description] = pages[page];
  const actions = {
    chat: '',
    overview: `${action('添加 Agent', 'new-agent')}${action('<span class="plus" aria-hidden="true">+</span> 新建任务', 'new-group', 'primary')}`,
    agents: action('<span class="plus" aria-hidden="true">+</span> 添加 Agent', 'new-agent', 'primary'),
    discovery: scanning
      ? '<button class="button primary" type="button" disabled>正在扫描…</button>'
      : action(discovery ? '重新扫描' : '开始扫描', 'scan-apps', 'primary'),
    tasks: action('<span class="plus" aria-hidden="true">+</span> 新建任务', 'new-group', 'primary'),
  };
  return `<header class="page-head"><div><h1>${title}</h1><p>${description}</p></div><div class="actions">${actions[page]}</div></header>`;
}

function stats() {
  const enabled = model.agents.filter((agent) => agent.enabled).length;
  const count = (status) => model.counts ? (model.counts[status] || 0) : model.jobs.filter((job) => job.status === status).length;
  const running = count('running');
  const queued = count('queued');
  const waiting = count('manual') + count('uncertain');
  const finished = count('succeeded');
  const items = [
    ['启用账户', enabled, `共 ${model.agents.length} 个账户`],
    ['进行中', queued + running, `${running} 个运行中 · ${queued} 个排队中`],
    ['已完成', finished, `${waiting} 个待人工处理或确认`],
  ];
  return `<div class="overview-band">${items.map(([title, value, detail]) => `<div class="stat"><span class="stat-title">${title}</span><strong class="stat-number">${value}</strong><span class="stat-detail">${detail}</span></div>`).join('')}</div>`;
}

function quotaWindow(window) {
  const remaining = window.remaining;
  const available = window.stale ? remaining : (window.available ?? remaining);
  const valid = Number.isFinite(available) && Number.isFinite(window.capacity) && window.capacity > 0;
  const percentage = valid ? Math.max(0, Math.min(100, available / window.capacity * 100)) : 0;
  const unit = window.unit === 'percent' ? '%' : ' 次';
  const remainingText = valid ? `${numberFormat.format(available)}${unit} / ${numberFormat.format(window.capacity)}${unit}` : '未知';
  const source = window.source === 'provider' ? '接口' : '手动';
  const reserved = !window.stale && Number.isFinite(remaining) && valid && available < remaining;
  return `<div class="quota">
    <div class="quota-head"><span>${escape(window.label)}</span><strong>${remainingText}</strong></div>
    <div class="quota-track" role="progressbar" aria-label="${escape(window.label)}${window.stale ? '上次记录的剩余比例' : '可用比例'}" aria-valuemin="0" aria-valuemax="100"${valid ? ` aria-valuenow="${Math.round(percentage)}"` : ''}><div class="quota-fill ${window.stale ? 'stale' : percentage <= 20 ? 'low' : ''}" style="width:${percentage}%"></div></div>
    <div class="quota-foot"><span>${source}${window.stale ? ' · 待刷新' : ''}${reserved ? ' · 已计入预留' : ''}</span><span>${window.reset_at ? `${date(window.reset_at)} 重置` : '重置时间未知'}</span></div>
  </div>`;
}

function deepseekBalance(agent) {
  const balance = agent.balance;
  if (!agent.has_api_key) return '<p class="balance-message">待配置 API 密钥</p>';
  if (!balance) return '<p class="balance-message">等待同步 API 余额</p>';
  const entries = (balance.balances || []).map((entry) => `
    <div class="balance-row">
      <strong>${escape(entry.total_balance)} ${escape(entry.currency)}</strong>
      <span class="tiny">赠送 ${escape(entry.granted_balance)} · 充值 ${escape(entry.topped_up_balance)}</span>
    </div>`).join('');
  const status = balance.stale ? '待刷新' : balance.is_available ? '余额可用' : '余额不足';
  return `<section class="balance-card" aria-label="DeepSeek API 余额">
    <div class="quota-head"><strong>API 余额</strong><span class="pill ${status === '余额可用' ? 'good' : 'warn'}">${status}</span></div>
    ${entries || '<span class="tiny">暂无余额明细</span>'}
    ${balance.observed_at ? `<span class="tiny">同步于 ${date(balance.observed_at)}</span>` : ''}
  </section>`;
}

function agentCard(agent) {
  const isDeepseek = agent.kind === 'deepseek';
  const info = [agent.provider, kinds[agent.kind], agent.model || (isDeepseek ? 'deepseek-flash' : '')].filter(Boolean).join(' · ');
  const capabilities = (agent.capabilities || []).map((type) => `<span class="chip">${escape(taskTypes[type] || type)}</span>`).join('');
  const windows = (agent.windows || []).map(quotaWindow).join('');
  const refresh = isDeepseek ? agent.has_api_key : agent.quota_url || ['codex', 'kimi_local'].includes(agent.kind);
  const connection = agent.connection;
  return `<article class="agent-card">
    <div class="agent-head"><span class="agent-symbol" aria-hidden="true">${escape(Array.from(agent.provider || agent.name || '?')[0].toUpperCase())}</span><div class="agent-heading"><h3>${escape(agent.name)}</h3><p>${escape(info)}</p></div><span class="pill ${agent.enabled ? 'good' : ''}">${agent.enabled ? '已启用' : '已停用'}</span></div>
    ${capabilities ? `<div class="chip-list" aria-label="擅长的任务类型">${capabilities}</div>` : ''}
    ${isDeepseek ? deepseekBalance(agent) : ''}
    ${connection ? `<div class="tiny ${connection.online ? '' : 'error'}">${escape(connection.online ? '本机 JSON-RPC 已连接' : connection.error || '本机连接离线')}</div>` : ''}
    ${windows || !isDeepseek ? `<div class="quota-list">${windows || '<span class="tiny">额度未知</span>'}</div>` : ''}
    ${agent.quota_error ? `<div class="error tiny">${escape(agent.quota_error)}</div>` : ''}
    <div class="card-foot"><span>${!isDeepseek && agent.quota_updated_at ? `更新于 ${date(agent.quota_updated_at)}` : agent.capability_mode === 'auto' ? '自动匹配任务类型' : '手动配置任务类型'}</span><div class="actions">${refresh ? action(isDeepseek ? '刷新余额' : agent.kind === 'kimi_local' ? '检测连接' : '刷新额度', 'refresh-agent', 'small', agent.id) : ''}${action('编辑', 'edit-agent', 'small', agent.id)}</div></div>
  </article>`;
}

function emptyState(symbol, title, text, actions = '') {
  return `<div class="empty"><div class="empty-symbol" aria-hidden="true">${symbol}</div><h3>${title}</h3><p>${text}</p><div class="actions">${actions}</div></div>`;
}

function agentCards() {
  if (!model.agents.length) return emptyState('◎', '尚未添加 Agent', '连接账户后即可跟踪额度并分配任务。', `${action('添加 Agent', 'new-agent', 'primary')}${action('添加演示 Agent', 'demo-agent')}`);
  return `<div class="card-grid">${model.agents.map(agentCard).join('')}</div>`;
}

function taskTable(jobs, filtered = false) {
  if (!jobs.length) return filtered
    ? emptyState('≡', '没有符合条件的任务', '切换状态筛选查看其他任务。')
    : emptyState('≡', '任务队列为空', '新建任务后，调度器会按类型和额度选择可用账户。', action('新建任务', 'new-group', 'primary'));
  const rows = jobs.map((job) => `<tr>
    <td><button class="job-link" type="button" data-action="job-detail" data-id="${escape(job.id)}">${escape(job.title || '未命名任务')}</button></td>
    <td>${escape(taskTypes[job.type] || job.type || '—')}</td><td>${escape(job.agent_name || '—')}</td>
    <td>${statusPill(job.status)}</td><td>${date(job.updated_at || job.created_at)}</td>
  </tr>`).join('');
  return `<div class="table-wrap"><table><thead><tr><th scope="col">任务</th><th scope="col">类型</th><th scope="col">执行账户</th><th scope="col">状态</th><th scope="col">最近更新</th></tr></thead><tbody>${rows}</tbody></table></div>`;
}

function discoveryQuota(windows) {
  return windows.map((window) => {
    const unit = window.unit === 'jobs' ? '次' : window.unit === 'percent' ? '%' : window.unit;
    return `<div>${escape(window.label)} · ${numberFormat.format(window.remaining)} / ${numberFormat.format(window.capacity)} ${escape(unit)}
      <small>${escape(window.source)}${window.stale ? ' · 待刷新' : ''}${window.reset_at ? ` · ${date(window.reset_at)} 重置` : ''}</small></div>`;
  }).join('');
}

function discoveryTable() {
  if (!discovery) return emptyState('⌕', scanning ? '正在查询本机软件' : '等待扫描', '扫描完成后，这里会显示发现的软件、模型、用量和额度来源。');
  const unknown = '<small>暂无数据</small>';
  const rows = discovery.apps.map((app) => {
    const accounts = app.accounts || [];
    const accountModels = accounts.filter((account) => account.model).map((account) =>
      `<div>${escape(account.model)} <small>${escape(account.name)} · 调度台配置</small></div>`).join('');
    const accountQuota = accounts.filter((account) => account.quota.length).map((account) =>
      `<div><small>${escape(account.name)}</small>${discoveryQuota(account.quota)}</div>`).join('');
    const { model: current, usage, version } = app;
    return `<tr><td><strong>${escape(app.name)}</strong>${version ? `<small>${escape(version.value)} · ${escape(version.source)}</small>` : ''}</td>
      <td>${escape(app.evidence.join(' · ') || '调度台已配置')}${app.accounts && app.evidence.length ? '<small>已关联调度账户</small>' : ''}</td>
      <td>${current ? `<div>${escape(current.value)} <small>${escape(current.source)}</small></div>` : ''}${accountModels}${current || accountModels ? '' : unknown}</td>
      <td>${usage ? `${numberFormat.format(usage.value)} ${escape(usage.unit)} <small>${escape(usage.scope)} · ${escape(usage.source)}</small>` : unknown}</td>
      <td>${discoveryQuota(app.quota || [])}${accountQuota}${app.quota?.length || accountQuota ? '' : unknown}</td></tr>`;
  }).join('');
  const remote = discovery.remote_accounts.map((account) => `<div class="agent-card">
    <h3>${escape(account.name)}</h3>${account.model ? `<p>${escape(account.model)} <small>调度台配置</small></p>` : ''}
    ${account.balance ? deepseekBalance({ ...account, has_api_key: true }) : '<p class="balance-message">暂无同步余额</p>'}
    ${discoveryQuota(account.quota)}</div>`).join('');
  return `<p class="discovery-meta" role="status">${date(discovery.scanned_at)} · ${discovery.apps.length} 项本机记录 · ${discovery.reply_count} 项共享目录应答${discovery.processes_available ? '' : ' · 进程扫描不可用'}</p>
    ${rows ? `<div class="table-wrap"><table class="discovery-table"><thead><tr><th scope="col">软件</th><th scope="col">发现来源</th><th scope="col">模型</th><th scope="col">用量</th><th scope="col">剩余额度</th></tr></thead><tbody>${rows}</tbody></table></div>` : emptyState('⌕', '暂无本机记录', '可在启动 AI 软件或接入共享目录后重新扫描。')}
    ${remote ? `<section class="section"><div class="section-head"><h2>云端账户</h2></div><div class="card-grid">${remote}</div></section>` : ''}
    <p class="discovery-meta">广播目录 <code>${escape(discovery.broadcast_folder)}</code></p>`;
}

async function scanApps() {
  if (scanning) return;
  scanning = true;
  render();
  try {
    discovery = await api('/api/discovery/scan', {});
  } finally {
    scanning = false;
    render();
  }
}

function render() {
  if (chatComposing || draggedAgent) return;
  const focused = content.contains(document.activeElement) ? document.activeElement : null;
  const typingChat = focused?.id === 'chat-message';
  const selection = typingChat ? [focused.selectionStart, focused.selectionEnd] : null;
  const messagePane = content.querySelector('.chat-messages');
  const scroll = messagePane ? {top: messagePane.scrollTop, bottom: messagePane.scrollHeight - messagePane.scrollTop - messagePane.clientHeight < 60} : null;
  const page = activePage();
  renderSidebarHistory(page);
  if (page === 'chat') ensureChatAgents();
  document.querySelectorAll('[data-page]').forEach((link) => {
    if (link.dataset.page === page) link.setAttribute('aria-current', 'page');
    else link.removeAttribute('aria-current');
  });
  document.querySelector('#connection-label').textContent = connectionError ? '调度服务离线' : '调度服务在线';
  document.querySelector('#connection-dot').className = `connection-dot ${connectionError ? 'offline' : 'online'}`;
  const banner = connectionError ? `<div class="banner" role="alert">无法读取最新调度数据。${escape(connectionError)} ${action('重连', 'reload', 'small')}</div>` : '';
  const jobs = [...model.jobs].sort((first, second) => (second.updated_at || second.created_at) - (first.updated_at || first.created_at));
  const sections = {
    chat: chatWorkspace,
    overview: () => `${stats()}<section class="section"><div class="section-head"><h2>账户额度</h2><a class="button quiet small" href="#agents">管理账户 →</a></div>${agentCards()}</section><section class="section"><div class="section-head"><h2>最近任务</h2><a class="button quiet small" href="#tasks">全部任务 →</a></div>${taskTable(jobs.slice(0, 8))}</section>`,
    agents: agentCards,
    discovery: discoveryTable,
    tasks: () => {
      const filters = [['all', '全部'], ['queued', '排队中'], ['running', '运行中'], ['attention', '待处理'], ['succeeded', '已完成'], ['failed', '失败'], ['cancelled', '已取消']];
      const filteredJobs = jobs.filter((job) => taskFilter === 'all' || job.status === taskFilter || (taskFilter === 'attention' && ['manual', 'uncertain'].includes(job.status)));
      return `<div class="job-filter" aria-label="筛选任务状态">${filters.map(([value, label]) => `<button class="button small${value === taskFilter ? ' active' : ''}" type="button" data-action="filter" data-id="${value}" aria-pressed="${value === taskFilter}">${label}</button>`).join('')}</div>${taskTable(filteredJobs, taskFilter !== 'all')}`;
    },
  };
  content.innerHTML = `${renderHeader(page)}${banner}${sections[page]()}`;
  const newPane = content.querySelector('.chat-messages');
  if (newPane) newPane.scrollTop = scroll && !scroll.bottom ? scroll.top : newPane.scrollHeight;
  if (typingChat) {
    const input = content.querySelector('#chat-message');
    input?.focus({ preventScroll: true });
    input?.setSelectionRange(...selection);
    return;
  }
  if (focused) {
    const next = [...content.querySelectorAll('button[data-action], a[href]')].find((element) => focused.matches('a')
      ? element.matches('a') && element.getAttribute('href') === focused.getAttribute('href')
      : element.dataset.action === focused.dataset.action && element.dataset.id === focused.dataset.id);
    next?.focus({ preventScroll: true });
  }
}

function options(choices, selected) {
  return choices.map(([value, label]) => `<option value="${escape(value)}"${value === selected ? ' selected' : ''}>${escape(label)}</option>`).join('');
}

function inputField(label, name, value = '', attributes = '') {
  return `<label class="field"><span>${label}</span><input name="${name}" value="${escape(value)}" ${attributes}></label>`;
}

function selectField(label, name, choices, selected) {
  return `<label class="field"><span>${label}</span><select name="${name}">${options(choices, selected)}</select></label>`;
}

function textareaField(label, name, value = '', attributes = '') {
  return `<label class="field"><span>${label}</span><textarea name="${name}" ${attributes}>${escape(value)}</textarea></label>`;
}

function panelHead(title) {
  return `<header class="panel-head"><h2 id="panel-title">${escape(title)}</h2>${action('关闭', 'close', 'small')}</header>`;
}

function formFoot(label) {
  return `<footer class="panel-foot"><div class="form-error error" role="alert" hidden></div>${action('取消', 'close')}<button type="submit" class="button primary">${label}</button></footer>`;
}

function showPanel(markup) {
  panelContent.innerHTML = markup;
  panel.scrollTop = 0;
  if (!panel.open) panel.showModal();
  (panel.querySelector('input:not([type="hidden"]), textarea') || panel.querySelector('[data-action="close"]'))?.focus();
}

const orchestrationStages = {
  planning: '拆分任务', executing: '执行子任务', summarizing: '汇总结果',
  completed: '已完成', failed: '失败',
};

let chatRunId = null;
let chatDraft = '';
let chatSending = false;
let chatFetching = false;
let chatComposing = false;
let chatError = '';
const chatDetails = new Map();

function chatChain() {
  const chain = [];
  const seen = new Set();
  let id = chatRunId;
  while (id && chatDetails.has(id) && !seen.has(id)) {
    seen.add(id);
    const run = chatDetails.get(id);
    chain.unshift(run);
    id = run.parent_id;
  }
  return chain;
}

function chatWorkspace() {
  const chain = chatChain();
  const run = chatDetails.get(chatRunId);
  const leadId = orchestrationOrder[0];
  const lead = model.agents.find((agent) => agent.id === leadId);
  const busy = chatSending || Boolean(chatRunId && (!run || !['completed', 'failed'].includes(run.stage)));
  const failed = run?.stage === 'failed';
  const messages = chain.map((item) => {
    const summary = item.groups.summarizing?.jobs[0];
    const jobs = Object.values(item.groups).flatMap((group) => group.jobs);
    const status = jobs.filter((job) => job.error).map((job) => job.error).join(' · ');
    return `<article class="chat-message chat-user"><span>你</span><div>${escape(item.goal)}</div></article>
      <article class="chat-message chat-agent"><span>${escape(model.agents.find((agent) => agent.id === item.lead_id)?.name || '主 Agent')}</span>
      <div>${summary?.result ? escape(summary.result) : escape(item.error || status || orchestrationStages[item.stage])}</div>
      <footer>${escape(orchestrationStages[item.stage])} · ${action('查看子任务', 'orchestration-detail', 'small', item.id)}</footer></article>`;
  }).join('');
  return `<div class="chat-layout">
    <section class="chat-main" aria-label="与主 Agent 对话">
      ${agentRoutingBar(busy)}
      <div class="chat-messages" aria-label="消息记录">${messages || '<div class="chat-welcome">把目标交给主 Agent，它会拆分任务并调度执行账户。</div>'}</div>
      <form data-form="chat" class="chat-composer">
        <label for="chat-message" class="tiny">${run?.stage === 'completed' ? '继续向主 Agent 追问' : '发送任务目标'}</label>
        <textarea id="chat-message" name="message" rows="3" maxlength="12000" required placeholder="输入你的任务或问题…">${escape(chatDraft)}</textarea>
        <div class="form-error error" role="alert"${chatError ? '' : ' hidden'}>${escape(chatError)}</div>
        <div class="chat-send-row"><span class="tiny">${busy ? '主 Agent 正在协调本轮任务…' : failed ? '本轮失败，可新建对话或查看子任务处理状态。' : lead ? '主 Agent 将思考、调度并汇总结果。' : '先配置主 Agent 和执行账户。'}</span>
        <button type="submit" class="button primary"${busy || failed ? ' disabled' : ''}>${chatSending ? '发送中…' : '发送'}</button></div>
      </form></section></div>`;
}

let sidebarHistorySnapshot = '';

function renderSidebarHistory(page) {
  const root = document.querySelector('#sidebar-history');
  const markup = (model.orchestrations || []).map((item) => {
    const selected = page === 'chat' && item.id === chatRunId;
    return `<button type="button" class="chat-history-item${selected ? ' selected' : ''}" data-action="chat-select" data-id="${escape(item.id)}" aria-pressed="${selected}" title="${escape(item.goal)}">${escape(item.goal)}<small>${escape(orchestrationStages[item.stage])}</small></button>`;
  }).join('') || '<p class="tiny">发送第一条消息开始。</p>';
  if (markup === sidebarHistorySnapshot) return;
  sidebarHistorySnapshot = markup;
  const focusedId = root.contains(document.activeElement) ? document.activeElement.dataset.id : null;
  const scroll = root.scrollTop;
  root.innerHTML = markup;
  root.scrollTop = scroll;
  if (focusedId) root.querySelector(`[data-id="${focusedId}"]`)?.focus({preventScroll: true});
}

let chatStrategy = 'priority';
let orchestrationOrder = [];
let routingInitialized = false;
let draggedAgent = null;

function ensureChatAgents() {
  const agents = model.agents.filter((agent) => agent.enabled && agent.kind !== 'mock');
  if (routingInitialized) {
    orchestrationOrder = orchestrationOrder.filter((id) => agents.some((agent) => agent.id === id));
    return;
  }
  if (!agents.length) return;
  const last = model.orchestrations?.[0];
  let preference;
  try { preference = JSON.parse(localStorage.getItem('agent-system.chat-routing')); } catch {}
  const previous = Array.isArray(preference?.order) ? preference.order
    : last ? [last.lead_id, ...last.policy.executors] : agents.map((agent) => agent.id);
  orchestrationOrder = [...new Set(previous)].filter((id) => agents.some((agent) => agent.id === id));
  chatStrategy = (preference?.strategy || last?.policy.strategy) === 'fit' ? 'fit' : 'priority';
  routingInitialized = true;
}

function saveRouting() {
  try {
    localStorage.setItem('agent-system.chat-routing', JSON.stringify({order: orchestrationOrder, strategy: chatStrategy}));
  } catch {}
}

function agentRoutingBar(busy) {
  const agents = model.agents.filter((agent) => agent.enabled && agent.kind !== 'mock');
  const selected = orchestrationOrder.map((id) => agents.find((agent) => agent.id === id)).filter(Boolean);
  const available = agents.filter((agent) => !orchestrationOrder.includes(agent.id));
  const marks = {codex: 'C', kimi_mailbox: 'K', kimi_local: 'K', deepseek: 'DS', claude: 'A', agy: 'G'};
  const cards = selected.map((agent, index) => `<li class="agent-node${index === 0 ? ' agent-node-lead' : ''}" data-agent-id="${escape(agent.id)}" data-kind="${escape(agent.kind)}" draggable="${!chatSending}" tabindex="0" aria-label="${escape(agent.name)}，${index === 0 ? '主 Agent' : `执行顺序 ${index}`}，左右方向键调整顺序">
    <span class="agent-icon" aria-hidden="true">${escape(marks[agent.kind] || (agent.provider || agent.name).slice(0, 2).toUpperCase())}</span>
    <strong title="${escape(agent.name)}">${escape(agent.name)}</strong>
    <small>${index === 0 ? '主 Agent' : `执行 ${index}`}</small>
    ${agent.connection ? `<small class="${agent.connection.online ? '' : 'error'}" title="${escape(agent.connection.error || 'WebSocket JSON-RPC')}">${agent.connection.online ? '已连接' : '连接离线'}</small>` : ''}
    <div class="agent-node-tools">
      ${index > 0 ? `<button type="button" data-action="agent-left" data-id="${escape(agent.id)}" aria-label="向前移动 ${escape(agent.name)}" title="向前移动">‹</button>` : ''}
      ${index < selected.length - 1 ? `<button type="button" data-action="agent-right" data-id="${escape(agent.id)}" aria-label="向后移动 ${escape(agent.name)}" title="向后移动">›</button>` : ''}
      <button type="button" data-action="agent-remove" data-id="${escape(agent.id)}" aria-label="移除 ${escape(agent.name)}" title="移除">×</button>
    </div></li>`).join('');
  return `<header class="agent-routing-bar" aria-label="Agent 调用顺序">
    <div class="agent-routing-heading"><span>Agent 调用顺序</span><label class="agent-strategy"><span class="sr-only">调度策略</span>
      <select id="routing-strategy" aria-label="调度策略"${chatSending ? ' disabled' : ''}>${options([['priority', '按顺序消耗额度'], ['fit', '任务适配优先']], chatStrategy)}</select></label></div>
    <div class="agent-routing-row"><ol class="agent-strip" aria-label="拖动 Agent 调整调用顺序">${cards || '<li class="agent-strip-empty">添加已有 Agent 开始调度</li>'}</ol>
      <details class="agent-add-menu"><summary aria-label="添加 Agent" title="添加 Agent">+</summary><div>
        ${available.map((agent) => action(escape(agent.name), 'agent-add', 'small', agent.id)).join('') || '<p class="tiny">已添加所有启用账户</p>'}
        <a class="button small" href="#agents">管理账户</a></div></details></div>
    <p class="tiny agent-routing-hint">${busy ? '本轮正在执行，顺序调整用于下一条消息。' : '拖动图标调整顺序，第一位负责思考与调度。'}</p>
  </header>`;
}

function updateRouting(order) {
  if (chatSending) return;
  const lead = model.agents.find((agent) => agent.id === order[0]);
  if (lead?.kind === 'manual') {
    notify('人工执行账户可放在第二位及以后，请选择自动执行账户作为主 Agent。', true);
    return;
  }
  orchestrationOrder = order;
  saveRouting();
  render();
}

function moveAgent(id, offset) {
  const index = orchestrationOrder.indexOf(id);
  const next = index + offset;
  if (index < 0 || next < 0 || next >= orchestrationOrder.length) return;
  const order = [...orchestrationOrder];
  [order[index], order[next]] = [order[next], order[index]];
  updateRouting(order);
  content.querySelector(`[data-agent-id="${id}"]`)?.focus({preventScroll: true});
}

async function refreshChat() {
  if (!chatRunId || chatFetching) return;
  chatFetching = true;
  const selected = chatRunId;
  try {
    let id = selected;
    const seen = new Set();
    while (id && !seen.has(id)) {
      seen.add(id);
      const cached = chatDetails.get(id);
      const run = id !== selected && cached ? cached : await api(`/api/orchestrations/${encodeURIComponent(id)}`);
      chatDetails.set(id, run);
      id = run.parent_id;
    }
    if (chatRunId === selected && activePage() === 'chat') render();
  } catch (error) {
    if (chatRunId === selected) { chatError = error.message; render(); }
  } finally { chatFetching = false; }
}

async function sendChat(form) {
  if (chatSending) return;
  ensureChatAgents();
  const previous = chatDetails.get(chatRunId);
  const order = [...orchestrationOrder];
  if (order.length < 2) throw new Error('请先配置主 Agent 和至少一个执行账户');
  if (chatRunId && previous?.stage !== 'completed') throw new Error('请等待当前任务完成后继续对话');
  const goal = form.elements.message.value.trim();
  if (!goal) throw new Error('请输入消息');
  chatDraft = goal;
  chatError = '';
  chatSending = true;
  render();
  try {
    const run = await api('/api/orchestrations', {
      goal, lead_id: order[0], executors: order.slice(1),
      strategy: chatStrategy, parent_id: chatRunId,
    });
    chatRunId = run.id;
    chatDetails.set(run.id, run);
    chatDraft = '';
    await loadState();
  } finally {
    chatSending = false;
    render();
  }
}

async function showOrchestration(id) {
  const run = await api(`/api/orchestrations/${encodeURIComponent(id)}`);
  const names = new Map(model.agents.map((agent) => [agent.id, agent.name]));
  const cards = Object.entries(run.groups).map(([stage, group]) => `<section class="detail-block">
    <h3>${escape(orchestrationStages[stage])}</h3>
    ${group.jobs.map((job) => `<div class="window-fields">
      <strong>${escape(job.title)}</strong> ${statusPill(job.status)}
      <p class="tiny">${escape(job.agent_name || names.get(job.requested_agent_id) || '等待派发')}${job.usage?.total_tokens != null ? ` · ${numberFormat.format(job.usage.total_tokens)} tokens` : ''}</p>
      ${detailBlock('状态详情', job.error)}
      ${detailBlock(stage === 'summarizing' ? '最终答复' : '结果', job.result)}
    </div>`).join('')}</section>`).join('');
  showPanel(`${panelHead('编排详情')}<p>${escape(orchestrationStages[run.stage])} · ${escape(names.get(run.lead_id) || run.lead_id)}</p>
    ${detailBlock('目标', run.goal)}${detailBlock('处理状态', run.error)}
    ${cards}
    <div class="panel-foot">${action('在聊天中打开', 'chat-select', '', id)}${action('刷新进度', 'orchestration-detail', '', id)}<a class="button" href="#tasks" data-action="close">打开任务队列</a></div>`);
}

function windowFields(window = {}) {
  return `<div class="window-fields" data-id="${escape(window.id || '')}">
    <div class="row-head"><strong>手动额度窗口</strong>${action('移除', 'remove-row', 'small danger')}</div>
    ${inputField('窗口名称', 'label', window.label, 'required maxlength="80" placeholder="如 5 小时或月度"')}
    <div class="field-grid">
      ${inputField('总额度', 'capacity', window.capacity, 'type="number" min="0.001" step="any" required')}
      ${inputField('剩余额度', 'remaining', window.remaining, 'type="number" min="0" step="any" required')}
      ${selectField('计量单位', 'unit', [['jobs', '任务次数'], ['percent', '百分比']], window.unit || 'jobs')}
      ${inputField('下次重置时间（浏览器本地时间）', 'reset_at', localDateInput(window.reset_at), 'type="datetime-local"')}
      ${inputField('固定重置间隔（小时，选填）', 'period_hours', window.period_seconds == null ? '' : window.period_seconds / 3600, 'type="number" min="0.016666666666666666" step="any" placeholder="如 5"')}
    </div>
  </div>`;
}

function openAgent(agent = {}) {
  const capabilityMode = agent.capability_mode || 'auto';
  const choices = model.types.map((type) => `<label class="check"><input type="checkbox" name="capabilities" value="${escape(type)}"${agent.capabilities?.includes(type) ? ' checked' : ''}>${escape(taskTypes[type] || type)}</label>`).join('');
  const manual = (agent.windows || []).filter((window) => window.source === 'manual').map(windowFields).join('');
  showPanel(`<form data-form="agent" data-id="${escape(agent.id || '')}" data-has-api-key="${Boolean(agent.has_api_key)}">
    ${panelHead(agent.id ? '编辑 Agent 账户' : '添加 Agent 账户')}
    <div class="panel-body">
      <div class="field-grid">
        ${inputField('账户名称', 'name', agent.name, 'required maxlength="100" placeholder="如 Claude 主账户"')}
        ${inputField('厂商', 'provider', agent.provider, 'required maxlength="100" placeholder="如 Anthropic"')}
        ${selectField('执行接口', 'kind', Object.entries(kinds), agent.kind || 'manual')}
        ${inputField('模型', 'model', agent.model, 'maxlength="150" placeholder="使用默认模型可留空"')}
        <datalist id="deepseek-models"></datalist>
        ${inputField('执行接口 URL', 'endpoint', agent.endpoint, 'type="url" placeholder="https://…"')}
        ${inputField('密钥环境变量（选填）', 'key_env', agent.key_env, 'pattern="[A-Za-z_][A-Za-z0-9_]*" placeholder="如 MY_AGENT_API_KEY"')}
      </div>
      ${inputField('额度接口 URL（选填）', 'quota_url', agent.quota_url, 'type="url" placeholder="https://…"')}
      <div class="credential-fields" data-deepseek-fields hidden>
        ${inputField('DeepSeek API 密钥', 'api_key', '', 'type="password" maxlength="4096" autocomplete="new-password" autocapitalize="off" spellcheck="false" aria-describedby="deepseek-key-hint" placeholder="粘贴 API 密钥"')}
        <div class="tiny" id="deepseek-key-hint">${agent.has_api_key ? '已保存密钥。留空可保留现有密钥。' : '使用 DeepSeek 开放平台的 API 密钥。'}</div>
        ${agent.has_api_key ? '<label class="check"><input type="checkbox" name="clear_api_key">移除已保存的 API 密钥</label>' : ''}
        <div class="actions">${action('测试连接', 'test-deepseek', 'small')}</div>
        <div class="connection-result" role="status" data-connection-result hidden></div>
      </div>
      <label class="check"><input type="checkbox" name="enabled"${agent.enabled === false ? '' : ' checked'}>启用调度</label>
      <div class="form-section">
        ${selectField('任务类型匹配', 'capability_mode', [['auto', '使用执行接口的默认类型'], ['manual', '手动选择任务类型']], capabilityMode)}
        <div class="checks" id="capabilities"${capabilityMode === 'manual' ? '' : ' hidden'}>${choices}</div>
      </div>
      <div class="form-section">
        <div class="row-head"><span class="form-section-title">手动额度</span>${action('添加额度窗口', 'add-window', 'small')}</div>
        <div class="tiny">为每个限制单独建一个窗口。填写固定间隔时，可从保存时开始计时。</div>
        <div class="form-section-list" id="manual-windows">${manual}</div>
      </div>
    </div>
    ${formFoot('保存账户')}
  </form>`);
  const form = panel.querySelector('form');
  form.dataset.savedWindows = JSON.stringify(manualWindows(form));
  updateKind(form);
}

function updateKind(form) {
  const kind = form.elements.kind.value;
  const isDeepseek = kind === 'deepseek';
  const isMailbox = kind === 'kimi_mailbox';
  const needsEndpoint = ['chat', 'webhook'].includes(kind);
  form.elements.model.required = kind === 'chat';
  form.elements.model.placeholder = isDeepseek ? '默认 deepseek-flash' : kind === 'chat' ? '填写接口提供的模型 ID' : '使用默认模型可留空';
  form.elements.model.disabled = isMailbox || ['manual', 'mock', 'kimi_local'].includes(kind);
  form.elements.model.closest('.field').hidden = form.elements.model.disabled;
  if (isDeepseek) form.elements.model.setAttribute('list', 'deepseek-models');
  else form.elements.model.removeAttribute('list');
  form.elements.endpoint.required = needsEndpoint;
  form.elements.endpoint.disabled = !needsEndpoint && !isMailbox;
  form.elements.endpoint.type = isMailbox ? 'text' : 'url';
  form.elements.endpoint.placeholder = isMailbox ? '留空使用默认共享文件夹' : kind === 'chat' ? 'https://…/v1/chat/completions' : 'https://…';
  form.elements.endpoint.closest('.field').querySelector('span').textContent = isMailbox ? '共享文件夹绝对路径（选填）' : '执行接口 URL';
  form.elements.endpoint.closest('.field').hidden = !needsEndpoint && !isMailbox;
  form.elements.quota_url.disabled = isDeepseek || isMailbox || kind === 'kimi_local';
  form.elements.quota_url.closest('.field').hidden = isDeepseek || isMailbox || kind === 'kimi_local';
  form.elements.key_env.disabled = isDeepseek || (!needsEndpoint && !form.elements.quota_url.value);
  form.elements.key_env.closest('.field').hidden = form.elements.key_env.disabled;
  form.querySelector('[data-deepseek-fields]').hidden = !isDeepseek;
  form.elements.api_key.disabled = !isDeepseek;
  if (form.elements.clear_api_key) form.elements.clear_api_key.disabled = !isDeepseek;
  if (isDeepseek && !form.elements.provider.value.trim()) form.elements.provider.value = 'DeepSeek';
}

function taskFields(canRemove = true) {
  formRowId += 1;
  return `<div class="task-fields">
    <div class="row-head"><strong>子任务</strong>${canRemove ? action('移除', 'remove-row', 'small danger') : ''}</div>
    ${inputField('标题', `title_${formRowId}`, '', 'required maxlength="160" placeholder="如 审查鉴权逻辑"')}
    ${textareaField('任务说明', `prompt_${formRowId}`, '', 'required placeholder="写明目标、范围和所需输出"')}
    <div class="field-grid">
      ${selectField('任务类型', `type_${formRowId}`, [['auto', '自动识别'], ...model.types.map((type) => [type, taskTypes[type] || type])], 'auto')}
      ${selectField('执行账户', `agent_id_${formRowId}`, [['', '由调度器选择'], ...model.agents.filter((agent) => agent.enabled).map((agent) => [String(agent.id), agent.name])], '')}
    </div>
  </div>`;
}

function openGroup(parentGroupId = '') {
  showPanel(`<form data-form="group" data-parent-id="${escape(parentGroupId)}">
    ${panelHead(parentGroupId ? '派发后续任务' : '新建任务组')}
    <div class="panel-body">
      ${inputField('任务组名称（选填）', 'group_title', '', 'maxlength="160" placeholder="如 上线前检查"')}
      ${parentGroupId ? `<div class="tiny">上游任务组 ${escape(parentGroupId)}</div>` : ''}
      <div class="form-section-list" id="group-tasks">${taskFields(false)}</div>
      <div>${action('添加子任务', 'add-task', 'small')}</div>
    </div>
    ${formFoot('提交调度')}
  </form>`);
}

function detailBlock(title, value) {
  if (value === undefined || value === null || value === '') return '';
  const text = typeof value === 'string' ? value : JSON.stringify(value, null, 2);
  return `<section class="detail-block"><h3>${title}</h3><pre>${escape(text)}</pre></section>`;
}

async function showJob(id) {
  const initial = model.jobs.find((job) => String(job.id) === id);
  if (!initial) return;
  showPanel(jobMarkup(initial));
  if (!initial.group_id) return;
  try {
    const group = await api(`/api/groups/${encodeURIComponent(initial.group_id)}`);
    const job = group.jobs.find((item) => String(item.id) === id);
    if (job && panel.open && panelContent.querySelector('[data-job-id]')?.dataset.jobId === id && !panel.querySelector('textarea')?.value) {
      showPanel(jobMarkup(job, group));
    }
  } catch (error) {
    notify(`任务组详情暂不可用。${error.message}`, true);
  }
}

function jobMarkup(job, group = {}) {
  const needsResult = ['manual', 'uncertain'].includes(job.status);
  const retry = ['failed', 'cancelled'].includes(job.status) ? action('重试任务', 'retry-job', '', job.id) : '';
  const cancel = ['queued', 'manual'].includes(job.status) ? action('取消任务', 'cancel-job', 'danger', job.id) : '';
  const followUp = job.status === 'succeeded' && job.group_id ? action('派发后续任务', 'follow-up', '', job.group_id) : '';
  const attempts = job.attempts?.map((attempt) => `<li>${escape([attempt.agent_name || attempt.agent_id, statuses[attempt.status]?.[0] || attempt.status, attempt.error].filter(Boolean).join(' · '))}</li>`).join('');
  const siblings = group.jobs?.filter((item) => item.id !== job.id).map((item) => `<li><button class="job-link" type="button" data-action="job-detail" data-id="${escape(item.id)}">${escape(item.title)}</button> ${statusPill(item.status)}</li>`).join('');
  const refresh = ['queued', 'running'].includes(job.status) ? action('刷新状态', 'refresh-job', '', job.id) : '';
  return `<form data-form="finish" data-id="${escape(job.id)}" data-job-id="${escape(job.id)}">
    ${panelHead(job.title || '任务详情')}
    <div class="panel-body">
      <div class="detail-line">${statusPill(job.status)}<span>${escape(taskTypes[job.type] || job.type || '')}</span><span>${escape(job.agent_name || '')}</span><span>更新于 ${date(job.updated_at || job.created_at)}</span></div>
      ${job.group_id ? `<div class="tiny">任务组 ${escape(group.title || job.group_id)}</div>` : ''}
      ${detailBlock('任务说明', job.prompt)}
      ${detailBlock('执行结果', job.result)}
      ${job.usage ? detailBlock('Kimi 本地 token 用量', job.usage.total_tokens == null ? '未知' :
        `合计 ${job.usage.total_tokens} · 普通输入 ${job.usage.tokens.inputOther} · 缓存读取 ${job.usage.tokens.inputCacheRead} · 缓存写入 ${job.usage.tokens.inputCacheCreation} · 输出 ${job.usage.tokens.output}`) : ''}
      ${detailBlock('错误信息', job.error)}
      ${job.status === 'uncertain' ? '<div class="banner">远程执行结果未知。可填写已核实的结果，确认原任务未执行后也可重新排队。</div>' : ''}
      ${attempts ? `<section class="detail-block"><h3>执行记录</h3><ul>${attempts}</ul></section>` : ''}
      ${siblings ? `<section class="detail-block"><h3>同组任务</h3><ul>${siblings}</ul></section>` : ''}
      ${needsResult ? textareaField('填写已确认的结果', 'result', '', 'required') : ''}
    </div>
    <footer class="panel-foot"><div class="form-error error" role="alert" hidden></div>${cancel}${retry}${refresh}${followUp}${job.status === 'uncertain' ? action('确认未执行，重新排队', 'retry-job', '', job.id) : ''}${needsResult ? '<button type="submit" class="button primary">保存结果</button>' : ''}${cancel || retry || refresh || followUp || needsResult ? '' : action('关闭', 'close')}</footer>
  </form>`;
}

function manualWindows(form) {
  return [...form.querySelectorAll('.window-fields')].map((row) => {
    const value = (name) => row.querySelector(`[name="${name}"]`).value;
    const reset = value('reset_at');
    const period = value('period_hours');
    const capacity = Number(value('capacity'));
    const remaining = Number(value('remaining'));
    if (remaining > capacity) throw new Error('剩余额度不能高于总额度。');
    return {
      ...(row.dataset.id ? { id: row.dataset.id } : {}), label: value('label').trim(), capacity, remaining,
      unit: value('unit'), reset_at: reset ? Math.floor(new Date(reset).valueOf() / 1000) : null,
      period_seconds: period ? Math.round(Number(period) * 3600) : null,
    };
  });
}

function agentPayload(form) {
  const data = new FormData(form);
  const text = (key) => (data.get(key) || '').trim();
  const kind = data.get('kind');
  const apiKey = kind === 'deepseek' ? text('api_key') : '';
  const windows = manualWindows(form);
  return {
    ...(form.dataset.id ? { id: form.dataset.id } : {}), name: text('name'),
    provider: text('provider'), kind, model: text('model'),
    endpoint: text('endpoint'), key_env: text('key_env'), quota_url: text('quota_url'),
    enabled: data.has('enabled'), capability_mode: data.get('capability_mode'),
    capabilities: data.get('capability_mode') === 'manual' ? data.getAll('capabilities') : [],
    ...(apiKey ? { api_key: apiKey } : kind === 'deepseek' && data.has('clear_api_key') ? { clear_api_key: true } : {}),
    ...(!form.dataset.id || form.dataset.savedWindows !== JSON.stringify(windows) ? { windows } : {}),
  };
}

function groupPayload(form) {
  const tasks = [...form.querySelectorAll('.task-fields')].map((row) => {
    const value = (name) => row.querySelector(`[name^="${name}_"]`).value.trim();
    const agentId = value('agent_id');
    return { title: value('title'), prompt: value('prompt'), type: value('type'), ...(agentId ? { agent_id: agentId } : {}) };
  });
  return { title: form.elements.group_title.value.trim(), tasks, ...(form.dataset.parentId ? { parent_group_id: form.dataset.parentId } : {}) };
}

async function mutate(path, body, message) {
  const data = await api(path, body);
  if (stateRequest) await stateRequest;
  await loadState();
  render();
  notify(message);
  return data;
}

async function refreshAgent(id) {
  const kind = model.agents.find((agent) => agent.id === id)?.kind;
  const label = kind === 'deepseek' ? '余额' : kind === 'kimi_local' ? '连接' : '额度';
  const data = await api(`/api/agents/${encodeURIComponent(id)}/refresh`, {});
  if (stateRequest) await stateRequest;
  await loadState();
  if (!data.ok) throw new Error(data.error || `${label}刷新失败`);
  notify(`已刷新${label}`);
}

function safeCredentialMessage(message, draftKey) {
  const text = typeof message === 'string' ? message : '请检查 API 密钥和网络连接。';
  return draftKey ? text.replaceAll(draftKey, '[已隐藏]') : text;
}

function connectionStatus(form, message, tone = '') {
  const result = form.querySelector('[data-connection-result]');
  result.hidden = !message;
  result.textContent = message;
  result.className = `connection-result ${tone}`;
}

async function testDeepseek(form) {
  const apiKey = form.elements.api_key.value.trim();
  const modelName = form.elements.model.value.trim();
  if (!apiKey && (form.dataset.hasApiKey !== 'true' || form.elements.clear_api_key?.checked)) {
    connectionStatus(form, '请输入要验证的 API 密钥。', 'error');
    return;
  }
  const isCurrent = () => panel.open && form.isConnected && form.elements.kind.value === 'deepseek'
    && form.elements.api_key.value.trim() === apiKey && form.elements.model.value.trim() === modelName
    && !form.elements.clear_api_key?.checked;
  connectionStatus(form, '正在验证连接…');
  try {
    const result = await api('/api/agents/test-deepseek', {
      ...(form.dataset.id ? { id: form.dataset.id } : {}),
      ...(apiKey ? { api_key: apiKey } : {}),
      model: modelName || 'deepseek-flash',
    });
    if (!isCurrent()) return;
    if (!result.ok) {
      connectionStatus(form, safeCredentialMessage(result.error, apiKey), 'error');
      return;
    }
    const options = (result.models || []).filter((id) => typeof id === 'string' && id.length <= 150 && (!apiKey || !id.includes(apiKey))).map((id) => {
      const option = document.createElement('option');
      option.value = id;
      return option;
    });
    form.querySelector('#deepseek-models').replaceChildren(...options);
    const messages = ['连接成功。'];
    if (result.model_available === false) messages.push(options.length ? '所填模型未出现在当前列表中，请从模型输入框选择。' : '请核对所填模型的 ID。');
    if (result.is_available === false) messages.push('API 余额不足。');
    const balances = (result.balances || []).map((item) => `${item.total_balance} ${item.currency}`);
    if (balances.length) messages.push(`API 余额 ${balances.join(' · ')}。`);
    const needsAttention = result.model_available === false || result.is_available === false;
    connectionStatus(form, safeCredentialMessage(messages.join(''), apiKey), needsAttention ? 'warn' : 'good');
  } catch (error) {
    if (isCurrent()) connectionStatus(form, safeCredentialMessage(error.message, apiKey), 'error');
  }
}

async function submitForm(event) {
  const form = event.target;
  if (!form.dataset.form) return;
  event.preventDefault();
  const errorDisplay = form.querySelector('.form-error');
  const button = event.submitter;
  errorDisplay.hidden = true;
  if (button) button.disabled = true;
  try {
    if (form.dataset.form === 'chat') {
      await sendChat(form);
      return;
    } else if (form.dataset.form === 'agent') {
      await mutate('/api/agents', agentPayload(form), '已保存账户');
    } else if (form.dataset.form === 'group') {
      await mutate('/api/groups', groupPayload(form), '已提交任务组');
      location.hash = 'tasks';
      taskFilter = 'all';
    } else if (form.dataset.form === 'finish') {
      await mutate(`/api/jobs/${encodeURIComponent(form.dataset.id)}/finish`, { result: form.elements.result.value.trim() }, '已保存任务结果');
    }
    panel.close();
  } catch (error) {
    if (form.dataset.form === 'chat') { chatError = error.message; render(); return; }
    errorDisplay.textContent = safeCredentialMessage(error.message, form.elements.api_key?.value.trim());
    errorDisplay.hidden = false;
  } finally {
    if (button) button.disabled = false;
  }
}

async function handleAction(event) {
  const button = event.target.closest('[data-action]');
  if (!button) return;
  const { action: name, id } = button.dataset;
  const agent = () => model.agents.find((item) => String(item.id) === id);
  const jobPath = () => `/api/jobs/${encodeURIComponent(id)}`;
  const actions = {
    'new-chat': () => { if (chatSending) return; chatRunId = null; chatDraft = ''; chatError = ''; location.hash = 'chat'; render(); },
    'chat-select': async () => {
      if (chatSending) return;
      chatRunId = id;
      chatError = '';
      chatDraft = '';
      panel.close();
      location.hash = 'chat';
      render();
      await refreshChat();
      const run = chatDetails.get(id);
      if (chatRunId === id && run) {
        orchestrationOrder = [run.lead_id, ...run.policy.executors];
        chatStrategy = run.policy.strategy;
        ensureChatAgents();
        saveRouting();
        render();
      }
    },
    'agent-add': () => { if (!orchestrationOrder.includes(id)) updateRouting([...orchestrationOrder, id]); },
    'agent-remove': () => updateRouting(orchestrationOrder.filter((item) => item !== id)),
    'agent-left': () => moveAgent(id, -1),
    'agent-right': () => moveAgent(id, 1),
    'orchestration-detail': () => showOrchestration(id),
    'new-agent': () => openAgent(),
    'edit-agent': () => openAgent(agent()),
    'refresh-agent': () => refreshAgent(id),
    'scan-apps': scanApps,
    'test-deepseek': () => testDeepseek(button.form),
    'demo-agent': () => mutate('/api/agents', {
      name: '演示 Agent', provider: '本地演示', kind: 'mock', enabled: true, capability_mode: 'auto', capabilities: [],
      windows: [{ label: '演示 5 小时额度', capacity: 8, remaining: 8, unit: 'jobs', reset_at: Math.floor(Date.now() / 1000) + 18000, period_seconds: 18000 },
        { label: '演示总额度', capacity: 30, remaining: 30, unit: 'jobs', reset_at: null, period_seconds: null }],
    }, '已添加演示 Agent'),
    'new-group': () => openGroup(),
    'follow-up': () => openGroup(id),
    'add-window': () => document.querySelector('#manual-windows').insertAdjacentHTML('beforeend', windowFields()),
    'add-task': () => document.querySelector('#group-tasks').insertAdjacentHTML('beforeend', taskFields()),
    'remove-row': () => button.closest('.window-fields, .task-fields').remove(),
    'job-detail': () => showJob(id),
    'refresh-job': async () => { await loadState(); await showJob(id); },
    'retry-job': async () => { await mutate(`${jobPath()}/retry`, {}, '已重新排队'); panel.close(); },
    'cancel-job': async () => { await mutate(`${jobPath()}/cancel`, {}, '已取消任务'); panel.close(); },
    filter: () => { taskFilter = id; render(); content.querySelector('[aria-pressed="true"]')?.focus(); },
    reload: async () => { await loadState(); render(); },
    close: () => panel.close(),
  };
  if (!actions[name]) return;
  const pending = pendingActions.has(name);
  try {
    if (pending) button.disabled = true;
    await actions[name]();
  } catch (error) {
    const display = panel.open && panel.querySelector('.form-error');
    if (display) {
      display.textContent = error.message;
      display.hidden = false;
    } else notify(error.message, true);
  } finally {
    if (pending) button.disabled = false;
  }
}

panel.addEventListener('change', (event) => {
  const { name, value, form } = event.target;
  if (form?.dataset.form !== 'agent') return;
  if (name === 'capability_mode') panel.querySelector('#capabilities').hidden = value !== 'manual';
  if (name === 'kind' || name === 'quota_url') updateKind(form);
  if (name === 'kind') connectionStatus(form, '');
  if (name === 'clear_api_key') {
    if (event.target.checked) form.elements.api_key.value = '';
    connectionStatus(form, '');
  }
});
panel.addEventListener('input', (event) => {
  const { name, value, form } = event.target;
  if (form?.elements.kind?.value !== 'deepseek' || !['api_key', 'model'].includes(name)) return;
  if (name === 'api_key') {
    if (value.trim() && form.elements.clear_api_key) form.elements.clear_api_key.checked = false;
    form.querySelector('#deepseek-models').replaceChildren();
  }
  connectionStatus(form, '');
});
panel.addEventListener('close', () => {
  const keyInput = panel.querySelector('input[name="api_key"]');
  if (!panel.open && keyInput) keyInput.value = '';
});
document.addEventListener('click', handleAction);
document.addEventListener('submit', submitForm);
content.addEventListener('input', (event) => { if (event.target.id === 'chat-message') chatDraft = event.target.value; });
content.addEventListener('compositionstart', (event) => {
  if (event.target.id === 'chat-message') chatComposing = true;
});
content.addEventListener('compositionend', (event) => {
  if (event.target.id !== 'chat-message') return;
  chatDraft = event.target.value;
  chatComposing = false;
  render();
});
document.addEventListener('click', (event) => {
  if (!settingsMenu.contains(event.target) || event.target.closest('a[data-page]')) settingsMenu.open = false;
});
document.addEventListener('keydown', (event) => {
  if (event.key === 'Escape' && settingsMenu.open) {
    settingsMenu.open = false;
    settingsMenu.querySelector('summary').focus();
  }
});
window.addEventListener('hashchange', () => { settingsMenu.open = false; render(); });
loadState();
setInterval(() => { if (!document.hidden) loadState(); }, 4000);

content.addEventListener('change', (event) => {
  if (event.target.id !== 'routing-strategy' || chatSending) return;
  chatStrategy = event.target.value;
  saveRouting();
});
content.addEventListener('keydown', (event) => {
  const card = event.target.closest('.agent-node');
  if (!card || !['ArrowLeft', 'ArrowRight'].includes(event.key)) return;
  event.preventDefault();
  moveAgent(card.dataset.agentId, event.key === 'ArrowLeft' ? -1 : 1);
});
content.addEventListener('dragstart', (event) => {
  const card = event.target.closest('.agent-node');
  if (!card || !event.dataTransfer || chatSending) { event.preventDefault(); return; }
  draggedAgent = card.dataset.agentId;
  event.dataTransfer.effectAllowed = 'move';
  event.dataTransfer.setData('text/plain', draggedAgent);
  card.classList.add('agent-dragging');
});
content.addEventListener('dragover', (event) => {
  const strip = event.target.closest('.agent-strip');
  if (!draggedAgent || !strip) return;
  event.preventDefault();
  event.dataTransfer.dropEffect = 'move';
  strip.querySelectorAll('.agent-drop-before, .agent-drop-after').forEach((card) => card.classList.remove('agent-drop-before', 'agent-drop-after'));
  const target = event.target.closest('.agent-node');
  if (target && target.dataset.agentId !== draggedAgent) {
    const bounds = target.getBoundingClientRect();
    target.classList.add(event.clientX > bounds.left + bounds.width / 2 ? 'agent-drop-after' : 'agent-drop-before');
  }
});
content.addEventListener('drop', (event) => {
  if (!draggedAgent || !event.target.closest('.agent-strip')) return;
  event.preventDefault();
  const id = draggedAgent;
  draggedAgent = null;
  const target = event.target.closest('.agent-node');
  if (target?.dataset.agentId === id) { render(); return; }
  const order = orchestrationOrder.filter((item) => item !== id);
  const targetIndex = target ? order.indexOf(target.dataset.agentId) : -1;
  const bounds = target?.getBoundingClientRect();
  const after = bounds && event.clientX > bounds.left + bounds.width / 2;
  order.splice(targetIndex < 0 ? order.length : targetIndex + Number(after), 0, id);
  updateRouting(order);
  render();
});
content.addEventListener('dragend', () => {
  draggedAgent = null;
  render();
});
