(function () {
  'use strict';

  const DB_NAME = 'warehouse-offline';
  const DB_VERSION = 3;
  const STORE = 'queue';
  const RETENTION_MS = 7 * 24 * 60 * 60 * 1000;

  function currentUserId() {
    return String(document.body?.dataset.userId || '');
  }

  function deviceId() {
    const key = 'warehouse-device-id';
    let value = '';
    try { value = window.localStorage.getItem(key) || ''; } catch (_) {}
    if (!value) {
      value = operationId();
      try { window.localStorage.setItem(key, value); } catch (_) {}
    }
    return value;
  }

  function openDb() {
    return new Promise((resolve, reject) => {
      if (!('indexedDB' in window)) {
        reject(new Error('当前浏览器不支持本地离线存储。'));
        return;
      }
      const request = indexedDB.open(DB_NAME, DB_VERSION);
      request.onupgradeneeded = () => {
        const db = request.result;
        if (!db.objectStoreNames.contains(STORE)) {
          db.createObjectStore(STORE, {keyPath: 'id', autoIncrement: true});
        }
        const store = request.transaction.objectStore(STORE);
        const cursorRequest = store.openCursor();
        cursorRequest.onsuccess = () => {
          const cursor = cursorRequest.result;
          if (!cursor) return;
          const item = cursor.value;
          if (!item.ownerUserId) {
            item.status = 'orphaned';
            item.lastError = '旧版本离线记录未绑定账号，已停止自动同步。';
          }
          if (!item.expiresAt) {
            const createdAt = Date.parse(item.createdAt || '') || Date.now();
            item.expiresAt = new Date(createdAt + RETENTION_MS).toISOString();
          }
          cursor.update(item);
          cursor.continue();
        };
      };
      request.onsuccess = () => resolve(request.result);
      request.onerror = () => reject(request.error || new Error('无法打开本地离线存储。'));
    });
  }

  function isExpired(item, now) {
    const expiresAt = Date.parse(item.expiresAt || '');
    return Number.isFinite(expiresAt) && expiresAt <= now;
  }

  function pruneExpired() {
    return openDb().then(db => new Promise((resolve, reject) => {
      let removed = 0;
      const request = db.transaction(STORE, 'readwrite').objectStore(STORE).openCursor();
      request.onsuccess = () => {
        const cursor = request.result;
        if (!cursor) {
          resolve(removed);
          return;
        }
        if (isExpired(cursor.value, Date.now()) || cursor.value.status === 'synced') {
          cursor.delete();
          removed += 1;
        }
        cursor.continue();
      };
      request.onerror = () => reject(request.error);
    }));
  }

  function readAll() {
    return pruneExpired().then(() => openDb()).then(db => new Promise((resolve, reject) => {
      const request = db.transaction(STORE, 'readonly').objectStore(STORE).getAll();
      request.onsuccess = () => resolve((request.result || []).filter(item => item.ownerUserId === currentUserId()));
      request.onerror = () => reject(request.error);
    }));
  }

  function clearCurrentUser() {
    const ownerUserId = currentUserId();
    if (!ownerUserId) return Promise.resolve(0);
    return openDb().then(db => new Promise((resolve, reject) => {
      let removed = 0;
      const request = db.transaction(STORE, 'readwrite').objectStore(STORE).openCursor();
      request.onsuccess = () => {
        const cursor = request.result;
        if (!cursor) {
          resolve(removed);
          return;
        }
        if (cursor.value.ownerUserId === ownerUserId) {
          cursor.delete();
          removed += 1;
        }
        cursor.continue();
      };
      request.onerror = () => reject(request.error);
    }));
  }

  function put(item) {
    if (!currentUserId() || item.ownerUserId !== currentUserId()) {
      return Promise.reject(new Error('当前登录账号未绑定离线记录，不能保存或修改本机队列。'));
    }
    return openDb().then(db => new Promise((resolve, reject) => {
      const request = db.transaction(STORE, 'readwrite').objectStore(STORE).put(item);
      request.onsuccess = () => resolve(request.result);
      request.onerror = () => reject(request.error);
    }));
  }

  function get(id) {
    return openDb().then(db => new Promise((resolve, reject) => {
      const request = db.transaction(STORE, 'readonly').objectStore(STORE).get(id);
      request.onsuccess = () => {
        const item = request.result;
        resolve(item && item.ownerUserId === currentUserId() ? item : null);
      };
      request.onerror = () => reject(request.error);
    }));
  }

  function remove(id) {
    return get(id).then(item => {
      if (!item) return;
      return openDb().then(db => new Promise((resolve, reject) => {
        const request = db.transaction(STORE, 'readwrite').objectStore(STORE).delete(id);
        request.onsuccess = () => resolve();
        request.onerror = () => reject(request.error);
      }));
    });
  }

  function operationId() {
    if (window.crypto && typeof window.crypto.randomUUID === 'function') return window.crypto.randomUUID();
    return 'xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx'.replace(/[xy]/g, char => {
      const random = Math.random() * 16 | 0;
      return (char === 'x' ? random : (random & 0x3 | 0x8)).toString(16);
    });
  }

  function serializeForm(form) {
    return [...new FormData(form)].map(([name, value]) => ({name, value: String(value)}));
  }

  // 具名控件（如 name="action"）会遮蔽 form.action，使其返回控件/RadioNodeList 而非 URL。
  // 这里只读原始 HTML action 属性，并解析为可请求的字符串；没有或为空时回退当前页。
  function formSubmissionUrl(form) {
    const rawAction = form.getAttribute('action');
    const action = typeof rawAction === 'string' ? rawAction.trim() : '';
    if (!action) return window.location.href;
    try {
      return new URL(action, window.location.href).href;
    } catch (_) {
      return window.location.href;
    }
  }

  // 敏感字段不落盘（2026-11-23，R10-P2-04）。
  //
  // 离线队列把整张表单原样存进 IndexedDB，其中包括接收人姓名、手机号、
  // 外部持有人、申请原因等个人信息。IndexedDB 是明文可读的：任何拿到这台
  // 设备的人（共用电脑、维修、浏览器同步）都能翻出这些内容，而且条目会
  // 保留 7 天。用户填这些字段时并没有预期它们被长期留在浏览器里。
  //
  // 处理：这些字段不入队，只记录「哪些字段被省略了」。同步时提示用户
  // 重新打开页面补齐——丢失一次重填，好过把手机号留在公共电脑上。
  const SENSITIVE_FIELD_PATTERNS = [
    /^recipient_(name|phone|mobile|contact|company)$/i,
    /^external_holder(_name|_company|_phone)?$/i,
    /^(holder|holder_name|borrower|borrower_name)$/i,
    /^(phone|mobile|contact_phone|contact_name)$/i,
    /^(reason|note|remark|comment)$/i,
  ];

  function isSensitiveField(name) {
    return SENSITIVE_FIELD_PATTERNS.some(pattern => pattern.test(name));
  }

  function splitSensitiveFields(fields) {
    const safe = [];
    const omitted = [];
    for (const field of fields) {
      if (isSensitiveField(field.name)) {
        omitted.push(field.name);
      } else {
        safe.push(field);
      }
    }
    return {safe, omitted};
  }

  function csrfToken() {
    const match = document.cookie.match(/(?:^|; )csrftoken=([^;]*)/);
    return match ? decodeURIComponent(match[1]) : '';
  }

  function showStatus(message, tone) {
    let node = document.getElementById('offline-status-message');
    if (!node) {
      node = document.createElement('div');
      node.id = 'offline-status-message';
      node.className = 'notice';
      document.querySelector('.content')?.prepend(node);
    }
    node.textContent = message;
    node.className = `notice ${tone || ''}`;
    node.hidden = false;
    window.setTimeout(() => { node.hidden = true; }, 7000);
  }

  async function updateIndicator() {
    try {
      const items = await readAll();
      const count = items.filter(item => item.status === 'pending').length;
      document.querySelectorAll('[data-offline-queue-count]').forEach(node => {
        node.textContent = count ? `待同步 ${count}` : (navigator.onLine ? '已同步' : '连接中断');
        node.hidden = !count && navigator.onLine;
      });
      return count;
    } catch (_) {
      return 0;
    }
  }

  async function saveOfflineForm(form, action) {
    if (!currentUserId()) throw new Error('当前登录状态无法使用离线队列，请重新登录后重试。');
    const allFields = serializeForm(form);
    if (!allFields.some(field => field.name === 'action')) allFields.push({name: 'action', value: action});
    // 敏感字段不入盘，只记录字段名，同步时提示重填
    const {safe: fields, omitted: omittedFields} = splitSensitiveFields(allFields);
    const item = {
      status: 'pending',
      ownerUserId: currentUserId(),
      deviceId: deviceId(),
      createdAt: new Date().toISOString(),
      expiresAt: new Date(Date.now() + RETENTION_MS).toISOString(),
      url: formSubmissionUrl(form),
      pageUrl: window.location.href,
      title: form.dataset.offlineTitle || document.title,
      action,
      fields,
      omittedFields,
      autoSync: form.dataset.offlineAutoSync === 'true' && omittedFields.length === 0,
      syncUrl: form.dataset.offlineSyncUrl || formSubmissionUrl(form),
    };
    if (form.dataset.offlineMode === 'quick_inventory') {
      item.clientOperationId = operationId();
      fields.push({name: 'client_operation_id', value: item.clientOperationId});
      fields.push({name: 'client_created_at', value: item.createdAt});
    }
    await put(item);
    await updateIndicator();
    if (omittedFields.length) {
      // 含敏感字段时不允许自动同步：缺字段提交必然失败，还可能产生半截单据。
      // 明确告知用户需要回到页面重填。
      showStatus(
        '当前网络不可用。为避免在本机留存接收人姓名、电话等信息，'
        + '这部分内容未保存；联网后请重新打开页面填写并提交。',
        'warning'
      );
      return;
    }
    showStatus(
      item.autoSync ? '当前网络不可用，记录已保存到本机，联网后会自动同步。' : '当前网络不可用，内容已保存到本机；联网后请重新打开页面提交。',
      'success'
    );
  }

  async function syncQueue(targetId) {
    if (!navigator.onLine || !currentUserId()) return;
    const items = (await readAll()).filter(item => (
      item.status === 'pending' && item.autoSync && (!targetId || item.id === targetId)
    ));
    for (const item of items) {
      const body = new URLSearchParams();
      item.fields.forEach(field => body.append(field.name, field.value));
      body.append('offline_sync', '1');
      try {
        const response = await fetch(item.syncUrl || item.url, {
          method: 'POST',
          credentials: 'same-origin',
          headers: {
            'Content-Type': 'application/x-www-form-urlencoded;charset=UTF-8',
            'X-CSRFToken': csrfToken(),
            'X-Offline-Sync': '1',
          },
          body,
        });
        const contentType = response.headers.get('content-type') || '';
        if (!contentType.includes('application/json')) {
          throw new Error(response.redirected ? '登录已失效，请重新登录后同步。' : '服务器未返回有效同步结果。');
        }
        const result = await response.json();
        if (!response.ok || (result && result.ok === false)) {
          throw new Error(result?.message || `服务器返回 ${response.status}`);
        }
        await remove(item.id);
      } catch (error) {
        item.lastError = error.message || '同步失败';
        item.lastAttemptAt = new Date().toISOString();
        await put(item);
        if (targetId) throw error;
        break;
      }
    }
    await updateIndicator();
    window.dispatchEvent(new CustomEvent('warehouse-offline-updated'));
  }

  async function retryItem(id) {
    const item = await get(id);
    if (!item) return;
    item.status = 'pending';
    item.lastError = '';
    await put(item);
    await syncQueue(id);
  }

  async function removeItem(id) {
    await remove(id);
    await updateIndicator();
    window.dispatchEvent(new CustomEvent('warehouse-offline-updated'));
  }

  function registerForms() {
    document.addEventListener('submit', async event => {
      const form = event.target;
      if (!form.matches('form[data-offline-mode]') || event.defaultPrevented) return;
      const action = event.submitter?.value || form.querySelector('[name="action"]')?.value || '';
      const allowed = (form.dataset.offlineActions || '').split(',').filter(Boolean);
      if (form.dataset.offlineMode === 'quick_inventory' && navigator.onLine && allowed.includes(action)) {
        event.preventDefault();
        if (!form.reportValidity()) return;
        const submitter = event.submitter;
        if (submitter) {
          submitter.disabled = true;
          submitter.dataset.originalText = submitter.textContent;
          submitter.textContent = '提交中…';
        }
        try {
          const controller = new AbortController();
          const timeout = window.setTimeout(() => controller.abort(), 4000);
          const response = await fetch('/health/', {cache: 'no-store', credentials: 'same-origin', signal: controller.signal});
          window.clearTimeout(timeout);
          if (!response.ok) throw new Error('服务器健康检查失败。');
          HTMLFormElement.prototype.submit.call(form);
        } catch (_) {
          await saveOfflineForm(form, action).catch(error => showStatus(error.message, 'error'));
          if (submitter) {
            submitter.disabled = false;
            submitter.textContent = submitter.dataset.originalText || '确认执行';
          }
        }
        return;
      }
      if (navigator.onLine) return;
      if (!allowed.includes(action)) {
        event.preventDefault();
        showStatus('当前网络不可用，正式提交不会离线执行，请恢复网络后再提交。', 'error');
        return;
      }
      event.preventDefault();
      saveOfflineForm(form, action).catch(error => showStatus(error.message, 'error'));
    });
  }

  function registerLogoutCleanup() {
    const form = document.querySelector('form[action$="/logout/"]');
    if (!form) return;
    form.addEventListener('submit', async event => {
      if (form.dataset.offlineCleanupComplete === 'true') return;
      event.preventDefault();
      try {
        const items = await readAll();
        if (items.length && !window.confirm(
          `退出登录将清除本账号保存在这台设备上的 ${items.length} 条离线记录，未同步内容无法恢复。确认退出吗？`
        )) return;
        await clearCurrentUser();
      } catch (_) {
        if (!window.confirm('无法确认本机离线记录是否已清理。仍要退出吗？')) return;
      }
      form.dataset.offlineCleanupComplete = 'true';
      HTMLFormElement.prototype.submit.call(form);
    });
  }

  function init() {
    const updateNetwork = () => {
      updateIndicator();
      if (navigator.onLine) syncQueue();
    };
    window.addEventListener('online', updateNetwork);
    window.addEventListener('offline', updateNetwork);
    registerForms();
    registerLogoutCleanup();
    pruneExpired().then(removed => {
      if (removed) showStatus(`已清理 ${removed} 条过期或已同步的本机离线记录。`, 'success');
    }).catch(() => {});
    updateNetwork();
  }

  window.WarehouseOffline = {
    readAll, updateIndicator, syncQueue, retryItem, removeItem,
    clearCurrentUser, pruneExpired, currentUserId,
  };
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init);
  else init();
})();
