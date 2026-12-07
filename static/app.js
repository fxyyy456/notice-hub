'use strict';

// 所有消息内容均通过 textContent 写入；HTML 只保留静态页面骨架。
const $ = (selector) => document.querySelector(selector);
const PAGES = {
  tasks: ['TASKS', '待办清单', '从群通知中整理事项，也可以随手记下一条。'],
  inbox: ['INBOX', '通知收件箱', '消息和判定依据都留在这里，需要的可以转成待办。'],
  calendar: ['CALENDAR', '日历日程', '按日期安排事项，也能导出到常用日历。'],
  digests: ['DIGESTS', '处理摘要', '回看每个窗口处理了哪些消息、生成了哪些待办。'],
  settings: ['SETTINGS', '基础设置', '查看消息接入状态，按需开启模型判定。'],
};
const METHOD = { manual: '手动整理', llm: '模型判定', rules: '规则判定', 'rules-fallback': '规则回退', 'llm+fallback': '模型与规则' };
const CATEGORY = { action: '待办', urgent: '紧急', info: '通知' };
const PAGE_SIZE = 20;
const pad = (number) => String(number).padStart(2, '0');
const state = {
  view: 'tasks', tasks: [], messages: [], status: null, digests: [], messageTotal: 0, offset: 0,
  taskSelection: new Set(), messageSelection: new Set(), expanded: new Set(),
  selectedDate: localDate(new Date()), month: new Date(new Date().getFullYear(), new Date().getMonth(), 1),
  request: 0, busy: 0, loaded: false, settingsLoaded: false, editor: null, confirmAction: null,
};

function node(tag, className, text) {
  const element = document.createElement(tag);
  if (className) element.className = className;
  if (text !== undefined && text !== null) element.textContent = text;
  return element;
}
function button(text, handler, className = 'button small') {
  const element = node('button', className, text);
  element.type = 'button';
  element.addEventListener('click', () => handler(element));
  return element;
}
function checkBox(label, checked, handler, disabled = false) {
  const input = node('input');
  input.type = 'checkbox'; input.checked = checked; input.disabled = disabled;
  input.setAttribute('aria-label', label);
  input.addEventListener('change', () => handler(input.checked));
  return input;
}
function localDate(date) { return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}`; }
function dateOf(iso) { return iso ? new Date(iso) : null; }
function fmt(iso) {
  const date = dateOf(iso);
  if (!date || Number.isNaN(date.getTime())) return '未设截止时间';
  return `${date.getMonth() + 1}月${date.getDate()}日 ${pad(date.getHours())}:${pad(date.getMinutes())}`;
}
function dayKey(task) { return task.deadline ? task.deadline.slice(0, 10) : ''; }
function sourceId(item) {
  if (item.group_id === 'manual' || item.source === 'manual') return 'manual';
  if (item.source) return item.source;
  return ['wechat', 'dingtalk', 'chaoxing'].find((id) => String(item.group_id || '').startsWith(id + ':')) || 'qq';
}
function sourceLabel(item) {
  const source = sourceId(item);
  if (source === 'manual') return '手动新建';
  const prefix = { qq: 'QQ 群', wechat: '微信群', dingtalk: '钉钉群', chaoxing: '学习通课程' }[source] || '来源';
  const name = item.group_name || String(item.group_id || '').replace(/^(wechat|dingtalk|chaoxing):/, '');
  return `${prefix} ${name || '未命名'}`;
}
function isOverdue(task) { return task.status === 'open' && task.deadline && dateOf(task.deadline) < new Date(); }
function contains(text, query) { return String(text || '').toLocaleLowerCase().includes(query.toLocaleLowerCase()); }

// 统一处理鉴权、超时和后端失败，写操作不会因为收到 HTTP 响应就被当作成功。
async function api(path, options = {}) {
  let response;
  try {
    response = await fetch(path, {
      credentials: 'same-origin', signal: AbortSignal.timeout(330000), ...options,
      headers: { 'X-NOTICEHUB': '1', ...(options.headers || {}) },
    });
  } catch (error) {
    throw new Error(error.name === 'TimeoutError' ? '请求超时，请确认服务仍在运行，再点刷新重试。' : '无法连接本机服务，请确认程序正在运行，再点刷新重试。');
  }
  const data = await response.json().catch(() => null);
  if (response.status === 401) throw new Error('访问凭据已失效，请使用启动日志里带 ?token= 的完整网址重新打开。');
  if (!response.ok || !data || data.ok === false) throw new Error(data?.error || `请求失败（HTTP ${response.status}），请刷新后重试。`);
  return data;
}
function post(path, body = {}) {
  return api(path, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
}
function showError(error) {
  $('#feedback-text').textContent = error.message || String(error);
  $('#feedback').hidden = false;
}
function toast(text) {
  const target = $('#toast'); target.textContent = text; target.hidden = false;
  clearTimeout(toast.timer); toast.timer = setTimeout(() => { target.hidden = true; }, 4000);
}
function connection(online) {
  $('#connection-dot').className = 'status-dot ' + (online ? 'online' : 'offline');
  $('#connection-label').textContent = online ? '本机服务已连接' : '服务连接失败';
}
function empty(title, description, actionText, handler) {
  const box = node('div', 'empty'); box.append(node('h2', '', title), node('p', '', description));
  if (actionText) box.append(button(actionText, handler, 'button'));
  return box;
}
function skeleton(target) { target.replaceChildren(...Array.from({ length: 3 }, () => node('div', 'skeleton'))); }
function details(key, title, text) {
  const element = node('details', 'source');
  element.open = state.expanded.has(key);
  element.append(node('summary', '', title), node('pre', '', text));
  element.addEventListener('toggle', () => {
    // 旧 DOM 被刷新替换后发出的 toggle 不改变新一轮的展开状态。
    if (!element.isConnected) return;
    if (element.open) state.expanded.add(key); else state.expanded.delete(key);
  });
  return element;
}
function fillGroups(select, groups, manual = false, scopes = []) {
  const value = select.value;
  const source = $(manual ? '#task-source' : '#inbox-source').value;
  const byId = new Map(scopes.map((scope) => [String(scope.id), scope]));
  select.replaceChildren(new Option(manual ? '全部来源' : '全部群聊与课程', ''));
  [...new Set(groups)].sort().forEach((group) => {
    const scope = byId.get(String(group));
    const item = { group_id: group, source: scope?.source, group_name: scope?.name };
    if (!source || sourceId(item) === source) select.add(new Option(sourceLabel(item), group));
  });
  if ([...select.options].some((option) => option.value === value)) select.value = value;
}
function fillTaskGroups() {
  fillGroups($('#task-group'), state.tasks.map((task) => task.group_id), true,
    state.tasks.map((task) => ({ id: task.group_id, source: sourceId(task), name: task.group_name })));
}

// 每次请求有序号，旧视图的慢请求不能覆盖新视图。自动刷新不打断编辑或批量选择。
async function refresh({ propagate = false } = {}) {
  const request = ++state.request;
  const view = state.view;
  try {
    const jobs = [api('/api/status'), api('/api/tasks?status=all')];
    if (view === 'inbox') {
      const query = new URLSearchParams({ source: $('#inbox-source').value, verdict: $('#inbox-verdict').value, q: $('#inbox-search').value.trim(), group: $('#inbox-group').value, limit: PAGE_SIZE, offset: state.offset });
      jobs.push(api('/api/messages?' + query));
    } else if (view === 'digests') jobs.push(api('/api/digests?limit=200'));
    const [status, taskData, pageData] = await Promise.all(jobs);
    if (request !== state.request || view !== state.view) return null;
    state.status = status; state.tasks = taskData.tasks; state.loaded = true;
    if (view === 'inbox') {
      state.messages = pageData.messages; state.messageTotal = pageData.total;
      fillGroups($('#inbox-group'), pageData.groups, false, pageData.scopes || []);
      // 删完最后一页后回到前一页，而不是展示一页空结果。
      if (state.offset && state.offset >= state.messageTotal) {
        state.offset = Math.max(0, Math.floor((state.messageTotal - 1) / PAGE_SIZE) * PAGE_SIZE);
        return await refresh({ propagate });
      }
    }
    if (view === 'digests') state.digests = pageData.digests;
    connection(true); renderStatus();
    fillTaskGroups();
    if (view === 'tasks') renderTasks();
    if (view === 'calendar') renderCalendar();
    if (view === 'inbox') renderMessages();
    if (view === 'digests') renderDigests();
    return { status, tasks: state.tasks };
  } catch (error) {
    if (request === state.request) {
      connection(false); showError(error);
      if (!state.loaded) {
        const target = { tasks: '#task-list', inbox: '#message-list', digests: '#digest-list', calendar: '#calendar-day-list' }[view];
        if (target) $(target).replaceChildren(empty('数据暂时没有读到', '请检查本机服务，再重新加载。', '重新加载', () => refresh()));
      }
    }
    if (propagate) throw error;
    return null;
  }
}
function renderStatus() {
  document.dispatchEvent(new CustomEvent('noticehub:status', { detail: { view: state.view } }));
  const status = state.status;
  $('#nav-open').textContent = status.open;
  $('#nav-pending').textContent = status.pending;
  $('#window-status').textContent = `${status.pending} 条消息待处理 · ${status.window_minutes} 分钟合并窗口` + (status.pending && status.next_due ? ` · 预计 ${fmt(status.next_due)} 处理` : '');
  $('#settings-groups').textContent = (status.groups || []).join('、') || '未订阅任何群';
  $('#settings-window').textContent = `${status.window_minutes} 分钟`;
  $('#settings-method').textContent = status.llm_enabled ? `模型 ${status.llm_model}（失败时回退规则）` : '本地规则';
  $('#model-warning').hidden = !status.llm_last_error;
  $('#model-warning').textContent = status.llm_last_error ? `最近一次模型判定失败，消息已按本地规则处理：${status.llm_last_error}` : '';
}
function setView(view, { reload = true } = {}) {
  state.view = PAGES[view] ? view : 'tasks';
  state.request++; state.taskSelection.clear(); state.messageSelection.clear();
  const [kicker, title, description] = PAGES[state.view];
  $('#page-kicker').textContent = kicker; $('#page-title').textContent = title; $('#page-description').textContent = description;
  $('#new-task').hidden = state.view !== 'tasks';
  Object.keys(PAGES).forEach((key) => { $(`#view-${key}`).hidden = key !== state.view; });
  document.querySelectorAll('[data-view]').forEach((link) => {
    if (link.dataset.view === state.view) link.setAttribute('aria-current', 'page'); else link.removeAttribute('aria-current');
  });
  if (state.view === 'tasks' && !state.loaded) skeleton($('#task-list'));
  if (state.view === 'inbox') skeleton($('#message-list'));
  if (state.view === 'digests') skeleton($('#digest-list'));
  if (reload) refresh();
  if (state.view === 'settings' && !state.settingsLoaded) loadSettings();
  document.dispatchEvent(new CustomEvent('noticehub:view', { detail: { view: state.view } }));
}

// 待办列表、统计和侧栏都从完整任务列表计算，不拿筛选结果冒充全量统计。
function filteredTasks() {
  const query = $('#task-search').value.trim();
  const group = $('#task-group').value, status = $('#task-status').value, source = $('#task-source').value;
  return state.tasks.filter((task) => (!source || sourceId(task) === source) && (status === 'all' || task.status === status) && (!group || task.group_id === group)
    && (!query || [task.summary, task.source_text, task.sender].some((value) => contains(value, query))));
}
function bucket(task) {
  if (task.status === 'done') return 6;
  if (!task.deadline) return 5;
  if (isOverdue(task)) return 0;
  const now = new Date(), date = dateOf(task.deadline);
  const days = Math.round((new Date(date.getFullYear(), date.getMonth(), date.getDate()) - new Date(now.getFullYear(), now.getMonth(), now.getDate())) / 86400000);
  return days <= 0 ? 1 : days === 1 ? 2 : days <= 7 ? 3 : 4;
}
function taskCard(task, { selectable = false, idPrefix = 'task' } = {}) {
  const card = node('article', 'task-card' + (task.status === 'done' ? ' is-done' : ''));
  card.id = `${idPrefix}-${task.id}`;
  if (selectable) card.append(checkBox(`选择待办：${task.summary}`, state.taskSelection.has(task.id), (checked) => {
    if (checked) state.taskSelection.add(task.id); else state.taskSelection.delete(task.id);
    updateTaskSelection();
  }));
  const body = node('div', 'task-body'), title = node('h3', 'task-title', task.summary);
  body.append(title);
  const meta = node('div', 'task-meta');
  if (task.pinned && task.status === 'open') meta.append(node('span', 'badge accent', '置顶'));
  if (task.category === 'urgent') meta.append(node('span', 'badge urgent', '紧急'));
  meta.append(node('span', isOverdue(task) ? 'danger-text' : '', (isOverdue(task) ? '已逾期 · ' : '') + fmt(task.deadline)));
  meta.append(node('span', '', sourceLabel(task) + (task.sender ? ` · ${task.sender}` : '')));
  meta.append(node('span', '', METHOD[task.method] || '规则判定'));
  body.append(meta);
  if (task.source_text) body.append(details(`task:${task.id}`, '查看原文', task.source_text));
  const actions = node('div', 'task-actions');
  const done = task.status === 'done';
  actions.append(button(done ? '恢复' : '完成', (control) => mutate(control, () => post(`/api/tasks/${task.id}/${done ? 'reopen' : 'done'}`), done ? '已恢复待办' : '已标记完成', (tasks) => tasks.find((item) => item.id === task.id)?.status === (done ? 'open' : 'done'))));
  const more = node('details', 'more-menu'), summary = node('summary', '', '···');
  summary.setAttribute('aria-label', `更多操作：${task.summary}`);
  const menu = node('div', 'more-content');
  menu.append(button('编辑待办', () => { more.open = false; openEditor('edit', task); }, ''));
  if (!done) menu.append(button(task.pinned ? '取消置顶' : '置顶事项', (control) => {
    more.open = false;
    mutate(control, () => post(`/api/tasks/${task.id}/pin`, { pinned: !task.pinned }), task.pinned ? '已取消置顶' : '已置顶', (tasks) => Boolean(tasks.find((item) => item.id === task.id)?.pinned) === !Boolean(task.pinned));
  }, ''));
  menu.append(button('删除待办', () => { more.open = false; confirmDeleteTask(task); }, 'danger-text'));
  more.append(summary, menu); actions.append(more); card.append(body, actions);
  return card;
}
function renderTasks() {
  renderOverview(); renderAside();
  const filtered = filteredTasks();
  const ids = new Set(filtered.map((task) => task.id));
  state.taskSelection.forEach((id) => { if (!ids.has(id)) state.taskSelection.delete(id); });
  $('#task-count').textContent = `${filtered.length} 件事项`;
  const list = $('#task-list'); list.replaceChildren();
  if (!filtered.length) {
    const hasFilters = $('#task-search').value || $('#task-source').value || $('#task-group').value || $('#task-status').value !== 'open';
    list.append(empty(hasFilters ? '没有符合条件的事项' : '暂时没有待办', hasFilters ? '换个关键词或筛选条件试试。' : '群通知会在处理后出现在这里，也可以先手动新建。', hasFilters ? '清除筛选' : '新建待办', () => hasFilters ? resetTaskFilters() : openEditor('new')));
  } else {
    const groups = Array.from({ length: 7 }, () => []);
    filtered.forEach((task) => groups[bucket(task)].push(task));
    const labels = ['已逾期', '今天', '明天', '7 天内', '更晚', '未设截止时间', '已完成'];
    groups.forEach((items, index) => {
      if (!items.length) return;
      const heading = node('div', 'group-heading');
      heading.append(node('h2', index === 0 ? 'danger-text' : '', labels[index]), node('span', '', items.length));
      list.append(heading, ...items.map((task) => taskCard(task, { selectable: true })));
    });
  }
  updateTaskSelection();
}
function renderOverview() {
  const today = localDate(new Date()), dueToday = state.tasks.filter((task) => dayKey(task) === today);
  const done = dueToday.filter((task) => task.status === 'done').length;
  const progress = dueToday.length ? Math.round(done / dueToday.length * 100) : 0;
  $('#stat-today').textContent = dueToday.length;
  $('#stat-overdue').textContent = state.tasks.filter(isOverdue).length;
  $('#stat-open').textContent = state.tasks.filter((task) => task.status === 'open').length;
  $('#stat-progress').textContent = `${progress}%`;
  $('#today-progress').value = progress;
  $('#stat-today-note').textContent = dueToday.length ? `${done} 件已完成，${dueToday.length - done} 件待完成` : '今天没有到期事项';
}
function renderAside() {
  const pinned = state.tasks.filter((task) => task.pinned && task.status === 'open');
  $('#pinned-count').textContent = pinned.length;
  $('#pinned-list').replaceChildren(...pinned.map((task) => {
    const item = button('', () => locateTask(task.id), 'pinned-item');
    item.append(node('strong', '', task.summary), node('small', '', fmt(task.deadline)));
    return item;
  }));
  if (!pinned.length) $('#pinned-list').append(node('p', 'aside-empty', '在待办的「更多操作」里置顶，常看的事项就会留在这里。'));
  const now = new Date(), monday = new Date(now.getFullYear(), now.getMonth(), now.getDate());
  monday.setDate(monday.getDate() - (monday.getDay() + 6) % 7);
  const days = Array.from({ length: 7 }, (_, index) => { const day = new Date(monday); day.setDate(day.getDate() + index); return localDate(day); });
  const tasks = state.tasks.filter((task) => days.includes(dayKey(task)));
  $('#week-range').textContent = `${monday.getMonth() + 1}/${monday.getDate()} 起`;
  $('#week-total').textContent = tasks.length;
  $('#week-done').textContent = tasks.filter((task) => task.status === 'done').length;
  const counts = days.map((day) => tasks.filter((task) => dayKey(task) === day).length);
  const chart = $('#week-chart'); chart.replaceChildren();
  chart.setAttribute('aria-label', `本周每天到期事项：${counts.join('、')}件`);
  counts.forEach((count, index) => {
    const column = node('div', 'week-column' + (days[index] === localDate(now) ? ' today' : ''));
    const track = node('div', 'week-bar-track'), bar = node('div', 'week-bar');
    bar.style.setProperty('--bar-height', `${count ? Math.max(6, count / Math.max(1, ...counts) * 62) : 2}px`);
    track.append(bar); column.title = `${days[index]}：${count} 件`;
    column.append(track, node('span', '', '一二三四五六日'[index])); chart.append(column);
  });
}
function updateTaskSelection() {
  const count = state.taskSelection.size, tasks = filteredTasks();
  $('#task-bulk').hidden = count === 0;
  $('#task-selection-count').textContent = `已选择 ${count} 件`;
  $('#tasks-select-all').checked = tasks.length > 0 && count === tasks.length;
  $('#tasks-select-all').indeterminate = count > 0 && count < tasks.length;
  $('#tasks-select-all').disabled = tasks.length === 0 || tasks.length > 200;
  $('#tasks-select-all').title = tasks.length > 200 ? '一次最多选择 200 件，请先按群或关键词缩小范围。' : '';
}
function resetTaskFilters() {
  $('#task-search').value = ''; $('#task-source').value = ''; $('#task-group').value = ''; $('#task-status').value = 'open';
  fillTaskGroups();
  state.taskSelection.clear(); renderTasks();
}
function locateTask(id) {
  $('#task-search').value = ''; $('#task-source').value = ''; $('#task-group').value = ''; $('#task-status').value = 'all';
  fillTaskGroups();
  state.taskSelection.clear();
  if (state.view !== 'tasks') { history.replaceState(null, '', '#tasks'); setView('tasks', { reload: false }); }
  renderTasks();
  requestAnimationFrame(() => {
    const card = $(`#task-${id}`);
    if (!card) return showError(new Error('关联待办未找到，请刷新后重试。'));
    card.classList.add('highlight');
    card.setAttribute('tabindex', '-1'); card.focus({ preventScroll: true });
    card.scrollIntoView({ block: 'center', behavior: matchMedia('(prefers-reduced-motion: reduce)').matches ? 'instant' : 'smooth' });
    setTimeout(() => card.classList.remove('highlight'), 2500);
  });
}

// 收件箱的筛选与分页在服务端执行，删除保护按真实关联任务判断。
function renderMessages() {
  $('#message-count').textContent = `共 ${state.messageTotal} 条消息`;
  const available = new Set(state.messages.filter((message) => !message.task_id).map((message) => message.msg_id));
  state.messageSelection.forEach((id) => { if (!available.has(id)) state.messageSelection.delete(id); });
  const list = $('#message-list'); list.replaceChildren();
  if (!state.messages.length) list.append(empty('没有符合条件的消息', '消息接入后会保存在这里，也可以调整筛选条件。'));
  state.messages.forEach((message) => {
    const card = node('article', 'message-card'), top = node('div', 'message-topline');
    top.append(checkBox(`选择消息：${message.text.slice(0, 30)}`, state.messageSelection.has(message.msg_id), (checked) => {
      if (checked) state.messageSelection.add(message.msg_id); else state.messageSelection.delete(message.msg_id);
      updateMessageSelection();
    }, Boolean(message.task_id)));
    const meta = node('div', 'task-meta');
    meta.append(node('span', '', `${sourceLabel(message)} · ${message.sender || '未知发送者'}`), node('span', '', fmt(message.ts)));
    const verdict = message.state === 'pending' ? '待处理' : message.task_id ? '已转待办' : message.verdict === 'task' ? '已判为待办' : '已过滤';
    top.append(meta, node('span', 'badge' + (message.task_id ? ' accent' : ''), verdict));
    card.append(top, node('p', 'message-preview', message.text));
    card.append(details(`message:${message.msg_id}`, '展开完整消息', message.text));
    const bottom = node('div', 'message-bottom'), reason = node('p', 'caption');
    reason.textContent = `${METHOD[message.method] || '等待判定'}${message.score !== null && message.score !== undefined ? ` · 规则分 ${message.score}` : ''}${message.reason ? ` · ${message.reason}` : ''}`;
    const actions = node('div', 'actions');
    actions.append(button(message.task_id ? '查看待办' : '转成待办', () => message.task_id ? locateTask(message.task_id) : openEditor('promote', message), 'button small' + (message.task_id ? '' : ' primary')));
    if (!message.task_id) actions.append(button('删除', () => confirmMessageDelete([message.msg_id]), 'text-button danger-text'));
    else actions.append(node('span', 'caption', '保留原文供待办回溯'));
    bottom.append(reason, actions); card.append(bottom); list.append(card);
  });
  $('#messages-prev').disabled = state.offset === 0;
  $('#messages-next').disabled = state.offset + PAGE_SIZE >= state.messageTotal;
  $('#message-page').textContent = `${state.messageTotal ? Math.floor(state.offset / PAGE_SIZE) + 1 : 0} / ${Math.ceil(state.messageTotal / PAGE_SIZE)} 页`;
  updateMessageSelection();
}
function updateMessageSelection() {
  const available = state.messages.filter((message) => !message.task_id).length;
  const count = state.messageSelection.size;
  $('#message-bulk').hidden = !count; $('#message-selection-count').textContent = `已选择 ${count} 条`;
  $('#messages-select-all').checked = available > 0 && count === available;
  $('#messages-select-all').indeterminate = count > 0 && count < available;
  $('#messages-select-all').disabled = !available;
}
function confirmMessageDelete(ids) {
  confirmAction('删除收件箱消息', `将删除所选 ${ids.length} 条本机消息记录，不影响原平台里的消息。已关联待办的消息不能删除。`, async (control) => {
    await mutate(control, () => post('/api/messages/delete', { ids }), `已删除 ${ids.length} 条消息`, null, true);
    state.messageSelection.clear(); renderMessages();
  });
}

// 月历不使用待办页的搜索结果，因此切换筛选不会让日历上的事项消失。
function renderCalendar() {
  const month = state.month;
  $('#calendar-month').textContent = `${month.getFullYear()} 年 ${month.getMonth() + 1} 月`;
  const start = new Date(month); start.setDate(1 - (start.getDay() + 6) % 7);
  const grid = $('#calendar-grid'); grid.replaceChildren();
  for (let index = 0; index < 42; index++) {
    const date = new Date(start); date.setDate(start.getDate() + index);
    const key = localDate(date), tasks = state.tasks.filter((task) => dayKey(task) === key);
    const day = button('', () => { state.selectedDate = key; renderCalendar(); }, 'calendar-day' + (date.getMonth() !== month.getMonth() ? ' outside' : '') + (key === localDate(new Date()) ? ' is-today' : ''));
    day.setAttribute('aria-label', `${key}，${tasks.length} 件事项`);
    day.setAttribute('aria-pressed', String(key === state.selectedDate));
    if (key === localDate(new Date())) day.setAttribute('aria-current', 'date');
    const dots = node('span', 'calendar-dots'); dots.setAttribute('aria-hidden', 'true');
    tasks.slice(0, 3).forEach((task) => dots.append(node('i', task.status === 'done' ? 'done' : '')));
    day.append(node('span', '', date.getDate()), dots); grid.append(day);
  }
  const tasks = state.tasks.filter((task) => dayKey(task) === state.selectedDate);
  $('#calendar-day-title').textContent = `${state.selectedDate.replaceAll('-', '/')} · ${tasks.length} 件`;
  $('#calendar-day-list').replaceChildren(...tasks.map((task) => taskCard(task, { idPrefix: 'calendar-task' })));
  if (!tasks.length) $('#calendar-day-list').append(empty('这一天没有日程', '可以新建一条待办并设置截止时间。', '新建待办', () => openEditor('new', { deadline: state.selectedDate + 'T18:00:00' })));
}
function renderDigests() {
  const list = $('#digest-list'); list.replaceChildren();
  if (!state.digests.length) list.append(empty('还没有处理摘要', '窗口处理过消息后，这里会留下记录。', '去收件箱', () => { location.hash = 'inbox'; }));
  state.digests.forEach((digest) => {
    const card = node('article', 'digest-card'), heading = node('div', 'section-heading');
    heading.append(node('h2', '', fmt(digest.created_at)), node('span', 'badge', METHOD[digest.method] || digest.method));
    card.append(heading, node('p', 'caption', `${digest.message_count} 条消息 · ${digest.task_count} 件待办 · 窗口 ${fmt(digest.window_start)} 至 ${fmt(digest.window_end)}`), node('pre', '', digest.body));
    list.append(card);
  });
  if (state.digests.length === 200) list.append(node('p', 'caption', '目前展示最近 200 个处理窗口。'));
}

// 对话框共用于新增、编辑和转换。请求失败保留输入，成功后读回数据库再关闭。
function openEditor(mode, item = {}) {
  state.editor = { mode, item };
  $('#task-dialog-title').textContent = { new: '新建待办', edit: '编辑待办', promote: '转成待办' }[mode];
  $('#task-dialog-note').textContent = mode === 'promote' ? '确认内容和截止时间。同一条消息重复转换不会生成副本。' : '截止时间可以留空；有时间的未完成事项会进入导出日历。';
  $('#edit-summary').value = item.summary || (mode === 'promote' ? item.text.trim().slice(0, 200) : '');
  $('#edit-deadline').value = item.deadline || '';
  $('#edit-category').value = item.category || 'action';
  $('#edit-source').textContent = item.source_text || (mode === 'promote' ? item.text : '');
  $('#edit-source-wrap').hidden = !$('#edit-source').textContent;
  $('#task-dialog-error').textContent = '';
  $('#task-dialog').showModal(); $('#edit-summary').focus();
}
async function mutate(control, action, message, verify, propagate = false) {
  state.busy++; control.disabled = true;
  const previous = control.textContent; control.textContent = '处理中…';
  $('#feedback').hidden = true;
  clearTimeout(toast.timer); $('#toast').hidden = true;
  try {
    const response = await action();
    let result;
    try { result = await refresh({ propagate: true }); }
    catch (error) { throw new Error('操作已提交，但未能重新读取结果。请点刷新核对，不要重复提交。' + error.message); }
    if (!result) throw new Error('操作已提交，但页面已切换。请刷新核对结果。');
    if (verify && !verify(result.tasks)) throw new Error('操作结果与预期不一致，请刷新核对后重试。');
    toast(message); return response;
  } catch (error) {
    if (propagate) throw error;
    showError(error); return null;
  } finally {
    state.busy--; control.disabled = false; control.textContent = previous;
  }
}
async function saveTask(event) {
  event.preventDefault();
  if (state.busy) return;
  const { mode, item } = state.editor;
  const values = { summary: $('#edit-summary').value.trim(), deadline: $('#edit-deadline').value, category: $('#edit-category').value };
  if (!values.summary) { $('#task-dialog-error').textContent = '请填写待办内容。'; $('#edit-summary').focus(); return; }
  const path = mode === 'new' ? '/api/tasks' : mode === 'edit' ? `/api/tasks/${item.id}/update` : '/api/messages/promote';
  if (mode === 'promote') values.msg_id = item.msg_id;
  let saved;
  try {
    await mutate($('#task-save'), async () => { saved = await post(path, values); return saved; }, mode === 'promote' ? '已转成待办' : '待办已保存', (tasks) => {
      const stored = tasks.find((task) => task.id === saved.task.id);
      const expected = mode === 'promote' && saved.created === false ? saved.task : values;
      const deadline = expected.deadline && expected.deadline.length === 16 ? expected.deadline + ':00' : expected.deadline;
      return stored && stored.summary === expected.summary && stored.deadline === deadline && stored.category === expected.category;
    }, true);
    $('#task-dialog').close();
    if (mode !== 'edit' || state.view !== 'calendar') locateTask(saved.task.id);
  } catch (error) { $('#task-dialog-error').textContent = error.message; }
}
function confirmAction(title, text, action, submitText = '确认删除') {
  state.confirmAction = action;
  $('#confirm-title').textContent = title; $('#confirm-text').textContent = text;
  $('#confirm-submit').textContent = submitText; $('#confirm-error').textContent = '';
  $('#confirm-dialog').showModal();
}
function confirmDeleteTask(task) {
  confirmAction('删除待办', `确认删除「${task.summary}」？原消息会保留在收件箱；下次读取导出日历时不再包含这件事项。`, async (control) => {
    await mutate(control, () => post(`/api/tasks/${task.id}/delete`), '待办已删除', (tasks) => !tasks.some((item) => item.id === task.id), true);
  });
}
function bulkTaskAction(action) {
  const ids = [...state.taskSelection];
  if (!ids.length) return;
  if (ids.length > 200) return showError(new Error('一次最多处理 200 件，请缩小筛选范围后重试。'));
  const run = async (control) => {
    await mutate(control, () => post('/api/tasks/bulk', { ids, action }), `已处理 ${ids.length} 件事项`, (tasks) => ids.every((id) => action === 'delete' ? !tasks.some((task) => task.id === id) : tasks.find((task) => task.id === id)?.status === (action === 'done' ? 'done' : 'open')), true);
    state.taskSelection.clear(); renderTasks();
  };
  if (action === 'delete') confirmAction('批量删除待办', `确认删除所选 ${ids.length} 件待办？仅作用于已勾选的事项，原消息会保留。`, run);
  else {
    const control = action === 'done' ? $('#bulk-done') : $('#bulk-reopen');
    run(control).catch(showError);
  }
}

// 设置表单仅首次进入时加载，定时刷新不回填用户正在编辑的内容。
async function loadSettings() {
  try {
    const settings = await api('/api/llm-settings');
    applySettings(settings); state.settingsLoaded = true;
    $('#model-fields').disabled = false;
    $('#model-result').textContent = '';
    $('#model-result').classList.remove('danger-text');
  } catch (error) {
    $('#model-result').textContent = error.message + ' 请点刷新数据重试。';
    $('#model-result').classList.add('danger-text');
  }
}
function applySettings(settings) {
  $('#model-enabled').checked = Boolean(settings.enabled);
  $('#model-base').value = settings.base_url || ''; $('#model-name').value = settings.model || '';
  $('#model-timeout').value = settings.timeout || 30; $('#model-key').value = '';
  $('#model-key').placeholder = settings.has_key ? '已配置，留空不修改' : '粘贴 API Key';
  $('#settings-source').textContent = { web: '网页配置', env: '环境变量', none: '仅规则' }[settings.source] || '仅规则';
}
function modelValues() {
  return { enabled: $('#model-enabled').checked, base_url: $('#model-base').value.trim(), model: $('#model-name').value.trim(), timeout: Number($('#model-timeout').value), api_key: $('#model-key').value };
}
async function modelAction(kind) {
  if (state.busy || !$('#model-form').reportValidity()) return;
  const values = modelValues(), result = $('#model-result');
  state.busy++; $('#model-fields').disabled = true;
  result.classList.remove('danger-text'); result.textContent = kind === 'test' ? '正在等待模型回复…' : '正在保存…';
  try {
    const response = await post(`/api/llm-${kind === 'test' ? 'test' : 'settings'}`, values);
    if (kind === 'test') result.textContent = `已收到 ${response.model} 的回复：「${response.reply}」。配置尚未保存，确认后请点保存设置。`;
    else {
      applySettings(response.settings);
      result.textContent = '设置已保存，下一个处理窗口起生效。';
      await refresh({ propagate: true });
    }
  } catch (error) { result.classList.add('danger-text'); result.textContent = error.message; }
  finally { state.busy--; $('#model-fields').disabled = false; }
}
async function downloadCalendar(control) {
  control.disabled = true;
  try {
    const response = await fetch('/calendar.ics', { credentials: 'same-origin' });
    if (!response.ok) throw new Error('日历读取失败，请刷新页面后重试。');
    const blob = await response.blob();
    if (!(await blob.text()).startsWith('BEGIN:VCALENDAR')) throw new Error('服务未返回有效日历，请刷新后重试。');
    const url = URL.createObjectURL(blob), link = node('a');
    link.href = url; link.download = 'noticehub.ics'; document.body.append(link); link.click(); link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 30000);
    toast('已生成日历文件，请在浏览器下载列表中查看。');
  } catch (error) { showError(error); }
  finally { control.disabled = false; }
}
async function copyCalendar(control) {
  control.disabled = true;
  try {
    const { path } = await api('/api/calendar-url'), url = new URL(path, location.origin).href;
    try {
      await navigator.clipboard.writeText(url);
      $('#calendar-url-wrap').hidden = true; toast('已复制私密订阅地址，请在日历 App 中添加订阅。');
    } catch {
      $('#calendar-url').value = url; $('#calendar-url-wrap').hidden = false;
      $('#calendar-url').focus(); $('#calendar-url').select();
    }
  } catch (error) { showError(error); }
  finally { control.disabled = false; }
}

// 事件绑定集中在此，便于查找每个控件的真实行为。
$('#today-label').textContent = new Intl.DateTimeFormat('zh-CN', { year: 'numeric', month: 'long', day: 'numeric', weekday: 'long' }).format(new Date());
window.addEventListener('hashchange', () => setView(location.hash.slice(1)));
$('#new-task').addEventListener('click', () => openEditor('new'));
$('#feedback-close').addEventListener('click', () => { $('#feedback').hidden = true; });
$('#refresh').addEventListener('click', async (event) => {
  const control = event.currentTarget; control.disabled = true;
  try {
    await refresh();
    if (state.view === 'settings' && !state.settingsLoaded) await loadSettings();
  } finally { control.disabled = false; }
});
$('#task-filters').addEventListener('submit', (event) => { event.preventDefault(); state.taskSelection.clear(); renderTasks(); });
['#task-search', '#task-group', '#task-status'].forEach((selector) => $(selector).addEventListener(selector === '#task-search' ? 'input' : 'change', () => { state.taskSelection.clear(); renderTasks(); }));
$('#task-source').addEventListener('change', () => { $('#task-group').value = ''; fillTaskGroups(); state.taskSelection.clear(); renderTasks(); });
$('#tasks-select-all').addEventListener('change', (event) => { state.taskSelection = new Set(event.target.checked ? filteredTasks().slice(0, 200).map((task) => task.id) : []); renderTasks(); });
$('#task-selection-clear').addEventListener('click', () => { state.taskSelection.clear(); renderTasks(); });
['done', 'reopen', 'delete'].forEach((action) => $(`#bulk-${action}`).addEventListener('click', () => bulkTaskAction(action)));
$('#inbox-filters').addEventListener('submit', (event) => { event.preventDefault(); state.offset = 0; state.messageSelection.clear(); refresh(); });
['#inbox-group', '#inbox-verdict'].forEach((selector) => $(selector).addEventListener('change', () => { state.offset = 0; state.messageSelection.clear(); refresh(); }));
$('#inbox-source').addEventListener('change', () => { $('#inbox-group').value = ''; state.offset = 0; state.messageSelection.clear(); refresh(); });
$('#messages-select-all').addEventListener('change', (event) => { state.messageSelection = new Set(event.target.checked ? state.messages.filter((message) => !message.task_id).map((message) => message.msg_id) : []); renderMessages(); });
$('#message-selection-clear').addEventListener('click', () => { state.messageSelection.clear(); renderMessages(); });
$('#messages-delete').addEventListener('click', () => confirmMessageDelete([...state.messageSelection]));
$('#messages-prev').addEventListener('click', () => { state.offset = Math.max(0, state.offset - PAGE_SIZE); state.messageSelection.clear(); refresh(); });
$('#messages-next').addEventListener('click', () => { state.offset += PAGE_SIZE; state.messageSelection.clear(); refresh(); });
$('#process-now').addEventListener('click', (event) => {
  let result;
  mutate(event.currentTarget, async () => { result = await post('/api/tick'); return result; }, '处理完成，已重新读取消息和待办。').then((response) => {
    if (response) toast(response.result ? `已处理 ${response.result.messages} 条消息，本轮判为 ${response.result.tasks} 件待办。` : '当前没有待处理的消息。');
  });
});
$('#calendar-today').addEventListener('click', () => { state.month = new Date(new Date().getFullYear(), new Date().getMonth(), 1); state.selectedDate = localDate(new Date()); renderCalendar(); });
['prev', 'next'].forEach((direction) => $(`#calendar-${direction}`).addEventListener('click', () => {
  state.month = new Date(state.month.getFullYear(), state.month.getMonth() + (direction === 'prev' ? -1 : 1), 1);
  state.selectedDate = localDate(state.month); renderCalendar();
}));
$('#download-calendar').addEventListener('click', (event) => downloadCalendar(event.currentTarget));
$('#copy-calendar').addEventListener('click', (event) => copyCalendar(event.currentTarget));
$('#task-form').addEventListener('submit', saveTask);
$('#confirm-submit').addEventListener('click', async (event) => {
  try { await state.confirmAction(event.currentTarget); $('#confirm-dialog').close(); }
  catch (error) { $('#confirm-error').textContent = error.message; }
});
document.querySelectorAll('[data-close]').forEach((control) => control.addEventListener('click', () => {
  if (!state.busy) document.getElementById(control.dataset.close).close();
}));
document.querySelectorAll('dialog').forEach((dialog) => dialog.addEventListener('cancel', (event) => { if (state.busy) event.preventDefault(); }));
$('#model-form').addEventListener('submit', (event) => { event.preventDefault(); modelAction('save'); });
$('#model-test').addEventListener('click', () => modelAction('test'));
$('#model-clear').addEventListener('click', () => confirmAction('清除网页模型配置', '清除后将恢复环境变量中的配置；如果未配置环境变量，则只用本地规则。', async (control) => {
  const response = await mutate(control, () => post('/api/llm-clear'), '已清除网页配置', null, true);
  applySettings(response.settings);
}, '确认清除'));
setView(location.hash.slice(1));
setInterval(() => {
  if (document.hidden || state.busy || document.querySelector('dialog[open]') || state.taskSelection.size || state.messageSelection.size) return;
  if (document.activeElement?.matches('input,select,textarea,summary,button')) return;
  refresh();
}, 15000);
