function createInboxBulk(refresh) {
  var list = document.getElementById('inbox-items');
  var toggle = document.getElementById('inbox-bulk-toggle');
  var tools = document.getElementById('inbox-bulk-tools');
  var all = document.getElementById('inbox-bulk-all');
  var clear = document.getElementById('inbox-bulk-clear');
  var count = document.getElementById('inbox-bulk-count');
  var remove = document.getElementById('inbox-bulk-delete');
  var status = document.getElementById('inbox-bulk-status');
  var dialog = document.getElementById('inbox-bulk-dialog');
  var selected = new Set();
  var query = '';
  var filterRevision = 0;
  var ready = false;
  var total = 0;
  var active = false;
  var working = false;
  var pendingDeletion = null;

  function update() {
    tools.hidden = !active;
    toggle.textContent = active ? '退出批量管理' : '批量管理';
    toggle.setAttribute('aria-expanded', String(active));
    toggle.disabled = working || (!active && (!ready || !total));
    all.disabled = working || !ready || !total;
    clear.disabled = working || !selected.size;
    remove.disabled = working || !ready || !selected.size;
    count.textContent = '已选 ' + selected.size + ' 条';

    list.querySelectorAll('.inbox-check input').forEach(function (checkbox) {
      checkbox.parentElement.hidden = !active;
      checkbox.disabled = working || !ready;
      checkbox.checked = selected.has(checkbox.value);
      checkbox.closest('.inbox-item').classList.toggle('is-selected', active && checkbox.checked);
    });
  }

  function addCheckbox(row, id, title) {
    var label = el('label', 'inbox-check');
    label.hidden = !active;
    var checkbox = el('input');
    checkbox.type = 'checkbox';
    checkbox.value = id;
    checkbox.setAttribute('aria-label', '选择通知：' + (title.slice(0, 80) || id));
    checkbox.addEventListener('change', function () {
      if (checkbox.checked) selected.add(id);
      else selected.delete(id);
      status.textContent = '';
      update();
    });
    label.appendChild(checkbox);
    row.appendChild(label);
  }

  toggle.addEventListener('click', function () {
    active = !active;
    selected.clear();
    status.textContent = '';
    update();
  });
  clear.addEventListener('click', function () {
    selected.clear();
    status.textContent = '';
    update();
  });
  all.addEventListener('click', async function () {
    var revision = filterRevision;
    var params = new URLSearchParams(query);
    params.set('selection', 'ids');
    working = true;
    status.textContent = '正在选择当前筛选结果…';
    update();
    try {
      var data = await api('/api/inbox?' + params, {cache: 'no-store'});
      if (revision !== filterRevision) return;
      if (!data.ok || !Array.isArray(data.msg_ids)) throw new Error(data.error || '返回的消息编号无效');
      selected = new Set(data.msg_ids);
      status.textContent = selected.size ? '' : '当前筛选没有可选通知。';
    } catch (error) {
      if (revision === filterRevision) status.textContent = '全选失败：' + error.message + '。可重新全选。';
    } finally {
      working = false;
      update();
    }
  });

  remove.addEventListener('click', function () {
    if (!selected.size || !ready || working || dialog.open) return;
    pendingDeletion = Array.from(selected);
    document.getElementById('inbox-bulk-scope').textContent = '将删除 ' + pendingDeletion.length +
      ' 条群务台收件箱通知及其原文和图片。QQ 群里的聊天记录和已生成的待办会保留。删除后无法撤销。';
    dialog.returnValue = 'cancel';
    dialog.showModal();
  });
  dialog.addEventListener('close', function () {
    var ids = pendingDeletion;
    pendingDeletion = null;
    if (dialog.returnValue === 'delete' && ids) deleteSelected(ids);
  });

  function* deleteBatches(ids) {
    var encoder = new TextEncoder();
    var envelopeSize = '{"msg_ids":[]}'.length;
    var bytes = envelopeSize;
    var batch = [];
    for (var id of ids) {
      var size = encoder.encode(JSON.stringify(id)).length + 1;
      if (batch.length === 200 || bytes + size > 64 * 1024) {
        yield batch;
        batch = [];
        bytes = envelopeSize;
      }
      batch.push(id);
      bytes += size;
    }
    if (batch.length) yield batch;
  }

  async function deleteSelected(ids) {
    working = true;
    update();
    var processed = 0;
    var deleted = 0;
    try {
      for (var batch of deleteBatches(ids)) {
        status.textContent = '正在删除 ' + processed + ' / ' + ids.length + ' 条…';
        var data = await api('/api/inbox/delete', {
          method: 'POST',
          headers: {'Content-Type': 'application/json'},
          body: JSON.stringify({msg_ids: batch})
        });
        if (!data.ok || !Number.isInteger(data.deleted)) throw new Error(data.error || '删除未确认');
        deleted += data.deleted;
        processed += batch.length;
        var finished = new Set(batch);
        batch.forEach(function (id) { selected.delete(id); });
        list.querySelectorAll('.inbox-check input').forEach(function (checkbox) {
          if (finished.has(checkbox.value)) checkbox.closest('.inbox-item').remove();
        });
        update();
      }
      status.textContent = deleted ? '已删除 ' + deleted + ' 条通知。' : '所选通知已不在收件箱。';
    } catch (error) {
      status.textContent = '已确认删除 ' + deleted + ' 条，还有 ' + (ids.length - processed) +
        ' 条未确认。' + error.message + '。刷新后可重试。';
    } finally {
      await refresh();
      working = false;
      update();
    }
  }

  return {
    addCheckbox: addCheckbox,
    forget: function (id) { selected.delete(id); update(); },
    loading: function (nextQuery) {
      if (nextQuery !== query) {
        query = nextQuery;
        filterRevision += 1;
        selected.clear();
        status.textContent = '';
      }
      ready = false;
      update();
    },
    loaded: function (size) {
      total = size;
      ready = true;
      update();
    }
  };
}
