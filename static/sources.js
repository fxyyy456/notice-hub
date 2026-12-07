'use strict';

// 来源配置独立管理，不读取或覆盖模型表单，也不把凭据写入状态节点。
(() => {
  const definitions = [
    { id: 'wechat', name: '微信', unit: '群', interval: 60, min: 30, note: '本机微信 4.x 数据库，只读临时副本；首次同步建立基线，不导入全部历史。' },
    { id: 'dingtalk', name: '钉钉', unit: '群', interval: 60, min: 30, note: '本机钉钉数据库，填写派生密钥，或 UID 与 salt；不自动查找凭据。' },
    { id: 'chaoxing', name: '学习通', unit: '课程', interval: 1800, min: 1800, note: '使用本人已登录网页的 Cookie，读取所选课程通知及尚未截止的作业。' },
  ];
  const root = document.querySelector('#source-cards');
  if (!root) return;
  const cards = new Map();
  let local = false, pending = null, clearing = null, generation = 0;
  const el = (tag, className, text) => {
    const element = document.createElement(tag);
    if (className) element.className = className;
    if (text !== undefined) element.textContent = text;
    return element;
  };
  const field = (card, name) => card.form.elements.namedItem(name);
  const groupsOf = (card) => [...new Set(field(card, 'groups').value.split(/[\n,，]+/).map((id) => id.trim()).filter(Boolean))];
  function safeText(card, value) {
    let text = String(value || '');
    for (const name of ['key', 'salt', 'cookie']) {
      const secret = field(card, name)?.value;
      if (secret) text = text.split(secret).join('[凭据已隐藏]');
    }
    return text.replace(/\b[0-9a-f]{32,64}\b/gi, '[密钥已隐藏]');
  }
  function result(card, text, failed = false) {
    card.result.textContent = safeText(card, text);
    card.result.classList.toggle('danger-text', failed);
  }
  function errorHint(error) {
    const message = error.message || String(error);
    if (/结构|表不存在|table|schema|版本/i.test(message)) return message + ' 请检查客户端版本及数据库文件，再测试配置。';
    if (/网络|超时|无法连接服务|network|timeout|fetch/i.test(message)) return message + ' 请检查网络和服务，再点重试；网络异常不代表凭据失效。';
    if (/cookie|密钥|凭据|登录|salt|key|decrypt|auth/i.test(message)) return message + ' 请核对或重新填写本人凭据，再点重试。';
    return message + ' 请核对输入后重试，输入内容已保留。';
  }
  async function request(path, body) {
    let response;
    try {
      response = await fetch(path, { credentials: 'same-origin', signal: AbortSignal.timeout(120000),
        headers: { 'X-NOTICEHUB': '1', ...(body ? { 'Content-Type': 'application/json' } : {}) },
        ...(body ? { method: 'POST', body: JSON.stringify(body) } : {}) });
    } catch (error) {
      throw new Error(error.name === 'TimeoutError' ? '请求超时。' : '无法连接服务或网络中断。');
    }
    const data = await response.json().catch(() => null);
    if (!response.ok || !data || data.ok === false) throw new Error(data?.error || `请求失败（HTTP ${response.status}）。`);
    return data;
  }
  function addField(card, name, title, type = 'text', help = '') {
    const wrapper = el('div', 'field'), input = el(name === 'groups' ? 'textarea' : 'input');
    input.name = name; input.id = `source-${card.id}-${name}`;
    if (input.tagName === 'INPUT') input.type = type;
    input.autocomplete = type === 'password' ? 'new-password' : 'off';
    input.spellcheck = false;
    const label = el('label', '', title); label.htmlFor = input.id;
    wrapper.append(label, input);
    if (help) {
      const hint = el('small', '', help); hint.id = input.id + '-hint';
      input.setAttribute('aria-describedby', hint.id); wrapper.append(hint);
    }
    if (name === 'groups') { input.rows = 3; input.placeholder = '每行一个原始 ID，不填写平台前缀'; }
    card.fields.append(wrapper);
    return input;
  }
  function addCheck(card, name, text) {
    const label = el('label', 'check source-check'), input = el('input');
    input.type = 'checkbox'; input.name = name; input.id = `source-${card.id}-${name}`;
    label.append(input, el('span', '', text)); card.fields.append(label); return input;
  }
  function createCard(definition) {
    const card = { ...definition, dirty: false, loaded: false, busy: false, saved: {}, choices: [], retry: null };
    card.element = el('details', 'panel source-card'); card.element.id = `source-${card.id}`;
    const summary = el('summary', 'source-card-heading');
    card.badge = el('span', 'badge', '读取中');
    summary.append(el('strong', '', card.name), card.badge);
    card.status = el('p', 'caption'); card.status.id = `source-${card.id}-status`; card.status.setAttribute('role', 'status');
    card.error = el('p', 'form-result danger-text'); card.error.id = `source-${card.id}-error`; card.error.setAttribute('role', 'status');
    card.form = el('form'); card.form.id = `source-${card.id}-form`;
    card.fields = el('fieldset'); card.fields.id = `source-${card.id}-fields`; card.fields.disabled = true;
    const legend = el('legend', 'sr-only', `${card.name}接入配置`); card.fields.append(legend);
    addCheck(card, 'enabled', `启用${card.name}接收`);
    if (card.id !== 'chaoxing') {
      addField(card, 'path', '数据库目录或文件', 'text', '只填写本人客户端的数据路径，不扫描其他目录。');
      addField(card, 'key', card.id === 'wechat' ? '数据库密钥（64 位十六进制）' : '派生密钥（32 位十六进制）', 'password', '不会回显；留空沿用已保存密钥。');
    }
    if (card.id === 'dingtalk') {
      addField(card, 'uid', 'UID（使用 salt 时填写）');
      addField(card, 'salt', 'salt（32 个 ASCII 字符）', 'password', '与 UID 配对，或使用上方派生密钥。留空沿用已保存值。');
    }
    if (card.id === 'chaoxing') addField(card, 'cookie', '本人学习通 Cookie', 'password', '仅保存在本机，不会回显；留空沿用已有 Cookie。请勿粘贴其他人的账号凭据。');
    const interval = addField(card, 'interval', '同步间隔（秒）', 'number', `最短 ${card.min} 秒，默认 ${card.interval} 秒。`);
    interval.min = card.min; interval.step = '1'; interval.required = true; interval.value = card.interval;
    card.choiceList = el('div', 'source-choices'); card.choiceList.id = `source-${card.id}-choices`;
    card.choiceList.setAttribute('aria-label', `选择订阅${card.unit}`); card.fields.append(card.choiceList);
    card.choiceList.append(el('p', 'caption', `填写凭据后点「读取${card.unit}列表」，或在下方手填原始 ID。`));
    addField(card, 'groups', `订阅${card.unit} ID（可手填）`, 'text', '每行一个，也可用逗号分隔。空名单不接收任何群或课程，不代表全部订阅。');
    addCheck(card, 'confirm', '只读取我指定的本机数据/本人账号');
    const actions = el('div', 'actions');
    for (const [kind, text] of [['test', '测试配置'], ['groups', `读取${card.unit}列表`], ['settings', '保存订阅'], ['sync', '立即同步'], ['clear', '清除配置']]) {
      const button = el('button', kind === 'settings' ? 'button primary' : kind === 'clear' ? 'text-button danger-text' : 'button', text);
      button.type = 'button'; button.id = `source-${card.id}-${kind === 'groups' ? 'read-groups' : kind}`;
      button.addEventListener('click', () => kind === 'clear' ? askClear(card) : act(card, kind)); actions.append(button);
    }
    card.fields.append(actions);
    card.result = el('p', 'form-result'); card.result.id = `source-${card.id}-result`; card.result.setAttribute('role', 'status');
    card.retryButton = el('button', 'button small', '重试'); card.retryButton.type = 'button';
    card.retryButton.id = `source-${card.id}-retry`; card.retryButton.hidden = true;
    card.retryButton.addEventListener('click', () => card.retry ? act(card, card.retry) : load());
    card.form.append(card.fields, card.result, card.retryButton);
    card.form.addEventListener('submit', (event) => { event.preventDefault(); act(card, 'settings'); });
    card.form.addEventListener('input', (event) => {
      if (event.target.name === 'confirm') return;
      card.dirty = true;
      if (event.target.name === 'groups') updateChoices(card);
    });
    card.form.addEventListener('change', (event) => { if (event.target.name !== 'confirm') card.dirty = true; });
    card.element.append(summary, el('p', 'caption', card.note), card.status, card.error, card.form);
    root.append(card.element); cards.set(card.id, card);
  }
  function updateChoices(card) {
    const selected = new Set(groupsOf(card));
    card.choiceList.querySelectorAll('input').forEach((input) => { input.checked = selected.has(input.value); });
  }
  function showChoices(card, choices) {
    card.choices = choices; card.choiceList.replaceChildren();
    if (!choices.length) card.choiceList.append(el('p', 'caption', `未读到可选${card.unit}。请核对账号或数据库，也可手填已知 ID；不会自动全选。`));
    choices.forEach((choice, index) => {
      const label = el('label', 'check source-choice'), input = el('input');
      input.type = 'checkbox'; input.value = String(choice.id); input.id = `source-${card.id}-choice-${index}`;
      label.append(input, el('span', '', `${choice.name || '未命名'} · ${choice.id}`));
      input.addEventListener('change', () => {
        const groups = new Set(groupsOf(card));
        if (input.checked) groups.add(input.value); else groups.delete(input.value);
        field(card, 'groups').value = [...groups].join('\n'); card.dirty = true;
      }); card.choiceList.append(label);
    }); updateChoices(card);
  }
  function apply(card, view, fill = false) {
    // 只接收安全视图字段，绝不把返回的 key/salt/cookie 写入 DOM。
    card.saved = { enabled: view.enabled === true, groups: Array.isArray(view.groups) ? view.groups : [],
      interval: view.interval, path: local ? view.path || '' : '', uid: local ? view.uid || '' : '',
      has_key: view.has_key === true, has_salt: view.has_salt === true, has_cookie: view.has_cookie === true };
    card.badge.textContent = { disabled: '未启用', idle: '待同步', syncing: '同步中', ok: '最近同步成功', error: '同步失败' }[view.state] || '未同步';
    card.badge.classList.toggle('urgent', view.state === 'error');
    card.status.textContent = `最近成功同步：${view.last_sync || '尚无记录'} · 最近新增 ${Number.isInteger(view.last_count) ? view.last_count : 0} 条`;
    card.error.textContent = view.last_error ? safeText(card, errorHint(new Error(view.last_error))) : '';
    if ((fill || !card.loaded) && !card.dirty) {
      field(card, 'enabled').checked = card.saved.enabled;
      field(card, 'groups').value = card.saved.groups.join('\n');
      field(card, 'interval').value = card.saved.interval || card.interval;
      for (const name of ['path', 'uid']) if (field(card, name)) field(card, name).value = card.saved[name];
      updateChoices(card);
    }
    for (const name of ['key', 'salt', 'cookie']) if (field(card, name)) {
      field(card, name).placeholder = card.saved[`has_${name}`] ? '已保存，留空不修改' : '尚未保存，请手动填写';
    }
    card.loaded = true; card.fields.disabled = !local || card.busy;
    card.fields.setAttribute('aria-disabled', String(card.fields.disabled));
    card.retryButton.disabled = !local || card.busy;
    if (view.last_error && !card.retry) { card.retry = 'sync'; card.retryButton.hidden = false; }
  }
  async function load() {
    if (pending) return pending;
    const version = generation;
    pending = (async () => {
      document.querySelector('#sources-refresh').disabled = true;
      try {
        const data = await request('/api/sources');
        if (version !== generation) return;
        local = data.local === true;
        document.querySelector('#sources-access').textContent = local
          ? '凭据只写不回显。保存仅保存配置；请测试或同步后查看实际结果。'
          : '当前不是本机管理访问。请在运行服务的电脑上打开页面，才能配置、读取或同步来源。';
        for (const card of cards.values()) {
          const view = (data.sources || []).find((source) => source.id === card.id);
          if (view) apply(card, view); else { card.fields.disabled = true; result(card, '此来源状态未返回，请刷新来源状态重试。', true); }
        }
      } catch (error) {
        document.querySelector('#sources-access').textContent = '来源状态读取失败，请点「刷新来源状态」重试；已填写内容不会清空。';
      } finally {
        root.setAttribute('aria-busy', 'false');
        document.querySelector('#sources-refresh').disabled = false; pending = null;
      }
    })(); return pending;
  }
  function values(card, kind) {
    if (!local) throw new Error('请在运行服务的电脑上操作。');
    if (!field(card, 'confirm').checked) throw new Error('请先勾选「只读取我指定的本机数据/本人账号」。');
    if (kind === 'sync' || kind === 'clear') return { confirm: true };
    const body = { confirm: true, enabled: field(card, 'enabled').checked, groups: groupsOf(card), interval: Number(field(card, 'interval').value) };
    for (const name of ['path', 'key', 'uid', 'salt', 'cookie']) if (field(card, name)) {
      const value = field(card, name).value;
      body[name] = name === 'salt' ? value : value.trim();
    }
    if (!Number.isInteger(body.interval) || body.interval < card.min) throw new Error(`同步间隔必须是不小于 ${card.min} 的整数秒。`);
    if (body.key && !(card.id === 'wechat' ? /^[0-9a-f]{64}$/i : /^[0-9a-f]{32}$/i).test(body.key)) throw new Error(`密钥应为 ${card.id === 'wechat' ? 64 : 32} 位十六进制字符。`);
    if (body.salt && !/^[\x00-\x7f]{32}$/.test(body.salt)) throw new Error('salt 应为 32 个 ASCII 字符。');
    const needsCredentials = kind !== 'settings' || body.enabled;
    if (needsCredentials) {
      if (card.id === 'chaoxing') {
        if (!(body.cookie || card.saved.has_cookie)) throw new Error('请填写本人学习通 Cookie。');
      } else {
        if (!body.path) throw new Error('请填写本机数据库目录或文件。');
        const hasKey = body.key || card.saved.has_key;
        const hasSalt = body.uid && (body.salt || card.saved.has_salt);
        if (!(hasKey || (card.id === 'dingtalk' && hasSalt))) throw new Error(card.id === 'wechat' ? '请填写数据库密钥。' : '请填写派生密钥，或 UID 与 salt。');
      }
    }
    if (kind === 'settings' && body.enabled && !body.groups.length) throw new Error('启用前请至少选择一个群或课程。空订阅名单不接收任何消息。');
    return body;
  }
  async function act(card, kind) {
    if (card.busy) return;
    card.retry = kind; card.retryButton.hidden = true;
    let body;
    try {
      body = values(card, kind);
      if (kind === 'sync' && card.dirty) throw new Error('有尚未保存的修改，请先保存订阅。立即同步只使用已保存配置。');
    } catch (error) { result(card, error.message, true); return; }
    card.busy = true; card.fields.disabled = true; card.retryButton.disabled = true; generation++;
    result(card, { test: '正在测试配置…', groups: `正在读取${card.unit}列表…`, settings: '正在保存…', sync: '正在同步，请等待实际结果…', clear: '正在清除…' }[kind]);
    try {
      const data = await request(`/api/sources/${card.id}/${kind}`, body);
      if (data.ok !== true) throw new Error('未收到明确操作结果，请刷新状态核对。');
      if (kind === 'groups') {
        if (!Array.isArray(data.groups)) throw new Error('返回的群或课程列表格式不正确。');
        showChoices(card, data.groups); result(card, `已读取 ${data.groups.length} 个${card.unit}，请勾选后保存；不会自动订阅。`);
      } else if (kind === 'settings' || kind === 'clear') {
        if (!data.source || data.source.id !== card.id) throw new Error('操作已提交，但未返回对应来源的保存结果。请刷新来源状态核对。');
        const stored = data.source;
        if (kind === 'settings') {
          const sameGroups = Array.isArray(stored.groups) && JSON.stringify([...stored.groups].sort()) === JSON.stringify([...body.groups].sort());
          if (stored.enabled !== body.enabled || stored.interval !== body.interval || !sameGroups
            || ['key', 'salt', 'cookie'].some((name) => body[name] && stored[`has_${name}`] !== true)) {
            throw new Error('返回的保存结果与输入不一致，请刷新来源状态核对；输入已保留。');
          }
        } else if (stored.enabled || stored.has_key || stored.has_salt || stored.has_cookie || !Array.isArray(stored.groups) || stored.groups.length) {
          throw new Error('返回结果未确认配置已经清空，请刷新来源状态核对。');
        }
        card.dirty = false;
        if (kind === 'clear') { card.form.reset(); showChoices(card, []); }
        for (const name of ['key', 'salt', 'cookie']) if (field(card, name)) field(card, name).value = '';
        apply(card, data.source, true);
        result(card, kind === 'settings' ? '已保存。是否能读取消息，请测试配置或立即同步确认。' : '来源配置已清除。');
      } else if (kind === 'sync') {
        if (!Number.isInteger(data.count) || data.count < 0) throw new Error('同步未返回实际新增条数，请刷新状态核对。');
        result(card, `同步完成，实际新增 ${data.count} 条。完成时间：${new Date().toLocaleString('zh-CN')}。`);
      } else result(card, safeText(card, data.message || '配置测试通过。订阅尚未保存，请确认后保存。'));
      // 写动作后立即重新读取安全状态，不沿用旧缓存；不会重绘脏表单。
      if (pending) await pending;
      await load();
    } catch (error) {
      result(card, errorHint(error), true); card.retryButton.hidden = false;
    } finally {
      card.busy = false; card.fields.disabled = !local; card.fields.setAttribute('aria-disabled', String(!local)); card.retryButton.disabled = !local;
    }
  }
  function askClear(card) {
    try { values(card, 'clear'); } catch (error) { result(card, error.message, true); return; }
    clearing = card;
    document.querySelector('#source-clear-text').textContent = `确认清除${card.name}的凭据、订阅和接入配置？此操作不会删除已有消息与待办。`;
    const dialog = document.querySelector('#source-clear-dialog');
    dialog.returnValue = 'cancel';
    dialog.showModal();
  }
  document.querySelector('#source-clear-dialog').addEventListener('close', (event) => {
    const card = clearing; clearing = null;
    if (event.target.returnValue === 'clear' && card) act(card, 'clear');
  });
  definitions.forEach(createCard);
  document.querySelector('#sources-refresh').addEventListener('click', () => load());
  for (const name of ['noticehub:view', 'noticehub:status']) document.addEventListener(name, (event) => {
    if (event.detail?.view === 'settings') load();
  });
  if (!document.querySelector('#view-settings').hidden) load();
})();
