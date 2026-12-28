'use strict';

// R21-P2-01 回归：offline.js 保存离线条目时，url / syncUrl 不得取被具名
// name="action" 控件遮蔽的 form.action（RadioNodeList / HTMLInputElement）。
//
// 这是 JS 层回归，不替代真实浏览器 / 真机 / Django 测试：
// - 用 vm 执行真实 offline.js（不复制业务逻辑）；
// - 用最小 DOM / IndexedDB 桩模拟浏览器；
// - IndexedDB 桩的 put() 先做 structuredClone 以判定可克隆性；DOM 控件桩带方法
//   （函数不可克隆），等价于真实 RadioNodeList / HTMLInputElement 被 put 拒绝。
//   本文件证明的是 JS 层可克隆性与字段取值，不是真实 Chrome 的 IndexedDB 行为。
//
// 运行：node --test backend/apps/common/test_offline_url.js

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const {randomUUID} = require('node:crypto');

const OFFLINE_JS = path.join(__dirname, 'static', 'warehouse', 'offline.js');
const SOURCE = fs.readFileSync(OFFLINE_JS, 'utf8');
const PAGE_URL = 'https://warehouse.test/requests/new/';

function radioNodeList(value) {
  return {
    constructor: 'RadioNodeList',
    length: 2,
    value,
    item() { return null; },
    [Symbol.toStringTag]: 'RadioNodeList',
  };
}

function htmlInputElement(value) {
  return {
    constructor: 'HTMLInputElement',
    tagName: 'INPUT',
    name: 'action',
    value,
    focus() {},
    [Symbol.toStringTag]: 'HTMLInputElement',
  };
}

function makeForm(spec) {
  const form = {
    dataset: {
      offlineMode: spec.mode,
      offlineActions: spec.allowed,
      offlineTitle: spec.title || '离线回归测试页',
      offlineAutoSync: spec.autoSync === undefined ? 'true' : spec.autoSync,
    },
    _entries: spec.entries,
    getAttribute(name) {
      if (name !== 'action') return null;
      return spec.actionAttr === undefined ? null : spec.actionAttr;
    },
    matches(selector) { return selector === 'form[data-offline-mode]'; },
    querySelector(selector) {
      if (selector !== '[name="action"]') return null;
      return {value: String(spec.actionProp && spec.actionProp.value || '')};
    },
    reportValidity() { return true; },
  };
  if (spec.syncUrlAttr !== undefined) form.dataset.offlineSyncUrl = spec.syncUrlAttr;
  // 模拟 HTMLFormElement 的具名属性遮蔽：form.action 返回控件，而不是 URL。
  Object.defineProperty(form, 'action', {
    get() { return spec.actionProp; },
    enumerable: false,
    configurable: true,
  });
  return form;
}

function createRuntime(source, options) {
  const opts = options || {};
  const pageUrl = opts.pageUrl || PAGE_URL;
  const state = {
    stored: new Map(),
    putErrors: [],
    fetchCalls: [],
    status: {id: 'offline-status-message', textContent: '', className: '', hidden: false},
    submitHandlers: [],
    events: [],
  };
  let nextId = 1;

  const objectStore = {
    openCursor() {
      const request = {};
      queueMicrotask(() => {
        request.result = null;
        if (request.onsuccess) request.onsuccess({target: request});
      });
      return request;
    },
    put(item) {
      const request = {};
      try {
        // 真实 IDBObjectStore.put 的可克隆性门槛。
        const cloned = structuredClone(item);
        const id = nextId++;
        // 用 JSON 往返保存普通对象；structuredClone 已先行证明可克隆。
        cloned.id = id;
        const storedCopy = JSON.parse(JSON.stringify(cloned));
        storedCopy.id = id;
        state.stored.set(id, storedCopy);
        queueMicrotask(() => {
          request.result = id;
          if (request.onsuccess) request.onsuccess({target: request});
        });
      } catch (error) {
        state.putErrors.push(error);
        queueMicrotask(() => {
          request.error = error;
          if (request.onerror) request.onerror({target: request});
        });
      }
      return request;
    },
    getAll() {
      const request = {};
      queueMicrotask(() => {
        request.result = [...state.stored.values()].map(item => structuredClone(item));
        if (request.onsuccess) request.onsuccess({target: request});
      });
      return request;
    },
    get(id) {
      const request = {};
      queueMicrotask(() => {
        const item = state.stored.get(id);
        request.result = item ? structuredClone(item) : undefined;
        if (request.onsuccess) request.onsuccess({target: request});
      });
      return request;
    },
    delete(id) {
      const request = {};
      queueMicrotask(() => {
        state.stored.delete(id);
        if (request.onsuccess) request.onsuccess({target: request});
      });
      return request;
    },
  };

  const db = {
    objectStoreNames: {contains: () => false},
    transaction() { return {objectStore() { return objectStore; }}; },
  };

  const indexedDB = {
    open() {
      const request = {};
      queueMicrotask(() => {
        request.result = db;
        if (request.onsuccess) request.onsuccess({target: request});
      });
      return request;
    },
  };

  const storage = new Map();
  const localStorage = {
    getItem(key) { return storage.has(key) ? storage.get(key) : null; },
    setItem(key, value) { storage.set(key, String(value)); },
  };

  let uuidCounter = 0;
  const crypto = {
    randomUUID() {
      uuidCounter += 1;
      return `00000000-0000-4000-8000-${String(uuidCounter).padStart(12, '0')}`;
    },
  };

  const document = {
    readyState: 'complete',
    title: '离线回归页面标题',
    cookie: 'csrftoken=test-token',
    body: {dataset: {userId: '42'}},
    getElementById(id) { return id === 'offline-status-message' ? state.status : null; },
    createElement() { return {id: '', className: '', textContent: '', hidden: false}; },
    querySelector(selector) {
      if (selector === '.content') return {prepend() {}};
      return null; // 包括退出表单查询
    },
    querySelectorAll() { return []; },
    addEventListener(type, handler) {
      if (type === 'submit') state.submitHandlers.push(handler);
    },
  };

  const navigator = {onLine: false};
  const windowListeners = {};
  const window = {
    location: {href: pageUrl},
    indexedDB,
    localStorage,
    crypto,
    // showStatus 的自动隐藏计时器不需要真的等待；不让它挂住 Node 进程。
    setTimeout() { return 0; },
    clearTimeout() {},
    confirm() { return false; },
    addEventListener(type, handler) { (windowListeners[type] = windowListeners[type] || []).push(handler); },
    dispatchEvent(event) { state.events.push(event.type); return true; },
  };

  class FakeCustomEvent {
    constructor(type, init) {
      this.type = type;
      this.detail = init && init.detail;
    }
  }

  // FormData 桩：返回表单成功字段（含具名 action 业务字段）的 [name, value] 对。
  function FakeFormData(form) {
    return form._entries;
  }

  async function fetchStub(url, init) {
    state.fetchCalls.push({url: String(url), init});
    return {
      ok: true,
      status: 200,
      redirected: false,
      headers: {get: () => 'application/json; charset=utf-8'},
      json: async () => ({ok: true}),
    };
  }

  const sandbox = {
    window,
    document,
    navigator,
    indexedDB,
    localStorage,
    crypto,
    FormData: FakeFormData,
    URL,
    URLSearchParams,
    CustomEvent: FakeCustomEvent,
    structuredClone,
    fetch: fetchStub,
    console,
  };
  window.window = window;
  vm.createContext(sandbox);
  vm.runInContext(source, sandbox, {filename: 'offline.js'});

  async function settle() {
    for (let i = 0; i < 8; i += 1) {
      await new Promise(resolve => setImmediate(resolve));
    }
  }

  async function submitForm(form, submitterValue) {
    assert.equal(state.submitHandlers.length, 1, 'offline.js 应恰好注册一个 submit 监听');
    const event = {
      target: form,
      defaultPrevented: false,
      submitter: submitterValue === undefined ? null : {value: submitterValue},
      preventDefault() { this.defaultPrevented = true; },
    };
    for (const handler of state.submitHandlers) await handler(event);
    await settle();
    return event;
  }

  function cloneable(value) {
    try {
      structuredClone(value);
      return true;
    } catch (_) {
      return false;
    }
  }

  return {
    sandbox,
    window,
    navigator,
    state,
    submitForm,
    settle,
    cloneable,
    getAll: async () => {
      await settle();
      return [...state.stored.values()];
    },
    offline: window.WarehouseOffline,
  };
}

function quickForm(overrides) {
  const spec = Object.assign({
    mode: 'quick_inventory',
    allowed: 'queue_quick_process',
    title: '离线快速出入库',
    autoSync: 'true',
    syncUrlAttr: '/offline/operations/sync/',
    actionAttr: undefined,
    actionProp: radioNodeList('queue_quick_process'),
    entries: [
      ['action', 'queue_quick_process'],
      ['request_type', 'borrow'],
      ['asset_ids', '11111111-1111-4111-8111-111111111111'],
      ['reason', '外出维修'],
      ['recipient_phone', '13800000000'],
    ],
  }, overrides || {});
  return spec;
}

function draftForm(overrides) {
  const spec = Object.assign({
    mode: 'draft',
    allowed: 'save_draft',
    title: '申请草稿',
    autoSync: 'true',
    actionAttr: undefined,
    actionProp: radioNodeList('save_draft'),
    entries: [
      ['action', 'save_draft'],
      ['request_type', 'borrow'],
      ['reason', '办公使用'],
    ],
  }, overrides || {});
  return spec;
}

function scanForm(overrides) {
  const spec = Object.assign({
    mode: 'scan',
    allowed: 'scan',
    title: '盘点扫描',
    autoSync: 'true',
    actionAttr: undefined,
    actionProp: htmlInputElement('scan'),
    entries: [
      ['action', 'scan'],
      ['scanned_value', 'AST-00000001'],
      ['quantity', '1'],
    ],
  }, overrides || {});
  return spec;
}

function fieldsNamed(fields, name) {
  return fields.filter(field => field.name === name).map(field => field.value);
}

test('快捷页：具名 action 控件遮蔽 form.action 时 url/syncUrl 仍是字符串，syncUrl 用 data-offline-sync-url', async () => {
  const spec = quickForm();
  const rt = createRuntime(SOURCE);
  const form = makeForm(spec);
  assert.equal(rt.cloneable(form.action), false, '前提：被测表单的 form.action 是不可克隆的控件');
  await rt.submitForm(form, 'queue_quick_process');

  assert.equal(rt.state.status.className.includes('error'), false, `保存不应报错：${rt.state.status.textContent}`);
  assert.equal(rt.state.putErrors.length, 0);
  assert.equal(rt.state.stored.size, 1);
  const [item] = [...rt.state.stored.values()];

  assert.equal(typeof item.url, 'string');
  assert.equal(item.url, PAGE_URL);
  assert.equal(typeof item.syncUrl, 'string');
  assert.equal(item.syncUrl, '/offline/operations/sync/');
  assert.equal(item.status, 'pending');
  assert.equal(item.ownerUserId, '42');
  assert.equal(item.pageUrl, PAGE_URL);
  assert.equal(item.title, '离线快速出入库');
  assert.equal(item.action, 'queue_quick_process');
  assert.equal(item.autoSync, false, '含敏感字段时不得自动同步');
  assert.equal(rt.cloneable(item), true);
  assert.deepEqual(item.omittedFields.sort(), ['reason', 'recipient_phone']);
  assert.deepEqual(fieldsNamed(item.fields, 'action'), ['queue_quick_process']);
  assert.equal(item.fields.some(field => field.name === 'reason'), false);
  assert.equal(item.fields.some(field => field.name === 'recipient_phone'), false);
  assert.match(item.clientOperationId, /^[0-9a-f-]{36}$/);
  assert.deepEqual(fieldsNamed(item.fields, 'client_operation_id'), [item.clientOperationId]);
  assert.deepEqual(fieldsNamed(item.fields, 'client_created_at'), [item.createdAt]);
  assert.equal(rt.state.fetchCalls.length, 0, '离线保存不发同步 POST');
  assert.equal(rt.state.status.hidden, false);
  assert.match(rt.state.status.textContent, /避免在本机留存/);
});

test('草稿页：无 data-offline-sync-url 且无 action 属性时 url/syncUrl 回退当前页，业务 action 保留', async () => {
  const rt = createRuntime(SOURCE);
  const form = makeForm(draftForm());
  assert.equal(rt.cloneable(form.action), false, '前提：草稿页 form.action 为不可克隆的 RadioNodeList');
  await rt.submitForm(form, 'save_draft');

  assert.equal(rt.state.putErrors.length, 0);
  assert.equal(rt.state.stored.size, 1);
  const [item] = [...rt.state.stored.values()];

  assert.equal(typeof item.url, 'string');
  assert.equal(typeof item.syncUrl, 'string');
  assert.equal(item.url, PAGE_URL);
  assert.equal(item.syncUrl, PAGE_URL);
  assert.deepEqual(fieldsNamed(item.fields, 'action'), ['save_draft']);
  assert.equal(item.action, 'save_draft');
  assert.equal(item.autoSync, false);
  assert.deepEqual(item.omittedFields, ['reason']);
  assert.equal('clientOperationId' in item, false, '只有快捷出入库生成客户端幂等编号');
  assert.equal(rt.cloneable(item), true);
});

test('盘点页：隐藏 action 输入遮蔽 form.action 时两处 URL 回退当前页，fields 保留 scan 且无敏感字段时仍 autoSync', async () => {
  const rt = createRuntime(SOURCE);
  const form = makeForm(scanForm());
  assert.equal(rt.cloneable(form.action), false, '前提：盘点页 form.action 为不可克隆的 HTMLInputElement');
  await rt.submitForm(form, 'scan');

  assert.equal(rt.state.putErrors.length, 0);
  assert.equal(rt.state.stored.size, 1);
  const [item] = [...rt.state.stored.values()];

  assert.equal(typeof item.url, 'string');
  assert.equal(typeof item.syncUrl, 'string');
  assert.equal(item.url, PAGE_URL);
  assert.equal(item.syncUrl, PAGE_URL);
  assert.deepEqual(fieldsNamed(item.fields, 'action'), ['scan']);
  assert.deepEqual(item.omittedFields, []);
  assert.equal(item.autoSync, true);
  assert.equal(item.status, 'pending');
  assert.match(rt.state.status.textContent, /联网后会自动同步/);
  assert.equal(rt.cloneable(item), true);
});

test('相对与绝对 action 属性保留为可请求的 URL 字符串，无属性/空/空白回退当前页', async () => {
  const cases = [
    {name: '无属性', attr: undefined, expected: PAGE_URL},
    {name: '空字符串', attr: '', expected: PAGE_URL},
    {name: '仅空白', attr: '   ', expected: PAGE_URL},
    {name: '相对路径', attr: '/requests/new/', expected: 'https://warehouse.test/requests/new/'},
    {name: '仅查询串相对路径', attr: '?from=offline', expected: 'https://warehouse.test/requests/new/?from=offline'},
    {name: '绝对 URL', attr: 'https://warehouse.test/custom/sync-endpoint/', expected: 'https://warehouse.test/custom/sync-endpoint/'},
  ];
  for (const entry of cases) {
    await test(`${entry.name}`, async () => {
      const rt = createRuntime(SOURCE);
      const form = makeForm(draftForm({actionAttr: entry.attr, entries: [['action', 'save_draft'], ['request_type', 'borrow']]}));
      await rt.submitForm(form, 'save_draft');
      assert.equal(rt.state.putErrors.length, 0, `${entry.name}: 应写入成功`);
      assert.equal(rt.state.stored.size, 1);
      const [item] = [...rt.state.stored.values()];
      assert.equal(typeof item.url, 'string');
      assert.equal(typeof item.syncUrl, 'string');
      assert.equal(item.url, entry.expected);
      assert.equal(item.syncUrl, entry.expected);
      // 业务 action 字段值与取值逻辑无关，仍进入 fields。
      assert.deepEqual(fieldsNamed(item.fields, 'action'), ['save_draft']);
      assert.equal(item.action, 'save_draft');
      assert.doesNotThrow(() => new URL(item.url));
      assert.doesNotThrow(() => new URL(item.syncUrl));
    });
  }
});

test('有 data-offline-sync-url 时 syncUrl 优先用该值，url 仍取 action 属性解析结果', async () => {
  const rt = createRuntime(SOURCE);
  const form = makeForm(quickForm({
    actionAttr: '/warehouse/quick-process/',
    syncUrlAttr: '/offline/operations/sync/',
    entries: [['action', 'queue_quick_process'], ['request_type', 'borrow']],
  }));
  await rt.submitForm(form, 'queue_quick_process');

  assert.equal(rt.state.putErrors.length, 0);
  assert.equal(rt.state.stored.size, 1);
  const [item] = [...rt.state.stored.values()];
  assert.equal(item.url, 'https://warehouse.test/warehouse/quick-process/');
  assert.equal(item.syncUrl, '/offline/operations/sync/');
  assert.deepEqual(fieldsNamed(item.fields, 'action'), ['queue_quick_process']);
  assert.equal(item.autoSync, true);
});

test('对照：旧实现直接读 form.action 时，三条入口在相同夹具下都不可克隆、入队 0 条', async () => {
  const legacy = SOURCE
    .replace('url: formSubmissionUrl(form),', 'url: form.action || window.location.href,');
  const legacyWithSync = legacy
    .replace('syncUrl: form.dataset.offlineSyncUrl || formSubmissionUrl(form),', 'syncUrl: form.dataset.offlineSyncUrl || form.action || window.location.href,');
  assert.notEqual(legacyWithSync, SOURCE, '旧实现替换必须实际生效');
  assert.equal(legacyWithSync.includes('url: formSubmissionUrl(form)'), false, '旧实现不再在保存对象中调用 helper');

  for (const [name, spec, submitter] of [
    ['快捷', quickForm(), 'queue_quick_process'],
    ['草稿', draftForm(), 'save_draft'],
    ['盘点', scanForm(), 'scan'],
  ]) {
    await test(name, async () => {
      const rt = createRuntime(legacyWithSync);
      const form = makeForm(spec);
      await rt.submitForm(form, submitter);
      assert.equal(rt.state.putErrors.length, 1, `${name}: 旧实现应触发 put 失败`);
      const error = rt.state.putErrors[0];
      assert.match(String(error.name), /DataCloneError|Clone/);
      assert.match(String(error.message), /could not be cloned/i);
      assert.equal(rt.state.stored.size, 0, `${name}: 旧实现不得入队`);
      assert.equal(rt.state.status.className.includes('error'), true);
      assert.match(rt.state.status.textContent, /could not be cloned/i);
    });
  }
});

test('对照：只修 url、syncUrl 仍读 form.action 时，无 data 属性的草稿/盘点仍不可克隆入队', async () => {
  const partial = SOURCE.replace(
    'syncUrl: form.dataset.offlineSyncUrl || formSubmissionUrl(form),',
    'syncUrl: form.dataset.offlineSyncUrl || form.action || window.location.href,',
  );
  assert.notEqual(partial, SOURCE);

  for (const [name, spec, submitter] of [
    ['草稿', draftForm(), 'save_draft'],
    ['盘点', scanForm(), 'scan'],
  ]) {
    await test(name, async () => {
      const rt = createRuntime(partial);
      await rt.submitForm(makeForm(spec), submitter);
      assert.equal(rt.state.putErrors.length, 1, `${name}: syncUrl 仍为 DOM 对象应导致 put 失败`);
      assert.match(String(rt.state.putErrors[0].message), /could not be cloned/i);
      assert.equal(rt.state.stored.size, 0);
    });
  }
});

test('敏感字段继续分流，autoSync=false 的条目不会被 syncQueue 发送', async () => {
  const rt = createRuntime(SOURCE);
  const form = makeForm(scanForm({
    entries: [['action', 'scan'], ['scanned_value', 'AST-00000001'], ['quantity', '1'], ['note', '外观正常']],
  }));
  await rt.submitForm(form, 'scan');

  assert.equal(rt.state.putErrors.length, 0);
  const [item] = [...rt.state.stored.values()];
  assert.deepEqual(item.omittedFields, ['note']);
  assert.equal(item.autoSync, false);
  assert.equal(item.fields.some(field => field.name === 'note'), false);
  assert.deepEqual(fieldsNamed(item.fields, 'action'), ['scan']);
  assert.equal(rt.state.status.className, 'notice warning');

  rt.navigator.onLine = true;
  await rt.offline.syncQueue();
  await rt.settle();
  assert.equal(rt.state.fetchCalls.length, 0, 'autoSync=false 不得被自动同步');
  assert.equal(rt.state.stored.size, 1, '条目应继续保留在本机队列');
  const [stillThere] = [...rt.state.stored.values()];
  assert.equal(stillThere.status, 'pending');
});

test('无敏感字段的盘点条目 autoSync=true，syncQueue 发往回退的当前页 URL 且 body 保留 action=scan', async () => {
  const rt = createRuntime(SOURCE);
  await rt.submitForm(makeForm(scanForm()), 'scan');
  const [item] = [...rt.state.stored.values()];
  assert.equal(item.autoSync, true);
  assert.equal(item.syncUrl, PAGE_URL);

  rt.navigator.onLine = true;
  await rt.offline.syncQueue();
  await rt.settle();

  assert.equal(rt.state.fetchCalls.length, 1);
  const call = rt.state.fetchCalls[0];
  assert.equal(call.url, PAGE_URL);
  assert.equal(call.init.method, 'POST');
  assert.equal(call.init.credentials, 'same-origin');
  assert.equal(call.init.headers['X-CSRFToken'], 'test-token');
  assert.equal(call.init.headers['X-Offline-Sync'], '1');
  assert.equal(call.init.body.get('action'), 'scan');
  assert.equal(call.init.body.get('offline_sync'), '1');
  assert.equal(call.init.body.get('scanned_value'), 'AST-00000001');
  assert.equal(rt.state.stored.size, 0, '同步成功后按现有逻辑移除本机条目');
});
