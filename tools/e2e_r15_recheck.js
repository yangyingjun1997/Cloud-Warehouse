// R15 修复复测：用真实浏览器逐条重跑评测中失败的路径。
// 依赖已运行的本地服务（见 README/评测报告 §9）。
const { chromium } = require('playwright-core');
const path = require('path');

const CHROME = process.env.LOCALAPPDATA + '\\ms-playwright\\chromium-1248\\chrome-win64\\chrome.exe';
const BASE = process.env.REVIEW_BASE || 'http://127.0.0.1:8000';
const PASSWORD = process.env.REVIEW_QA_PASSWORD || 'ReviewQA!2026';

const results = [];
function check(id, title, ok, detail) {
  results.push({ id, title, ok, detail });
  console.log((ok ? 'PASS ' : 'FAIL ') + id + ' ' + title + ' :: ' + JSON.stringify(detail).slice(0, 420));
}

async function login(browser, user) {
  const ctx = await browser.newContext({ viewport: { width: 1440, height: 950 } });
  const p = await ctx.newPage();
  p.on('dialog', d => d.accept());
  await p.goto(BASE + '/login/');
  await p.fill('input[name=username]', user);
  await p.fill('input[name=password]', PASSWORD);
  await p.click('button[type=submit]');
  await p.waitForLoadState('domcontentloaded');
  return { ctx, p };
}
const notices = p => p.evaluate(() => [...document.querySelectorAll('.notice, [role=alert], .error')]
  .map(e => e.innerText.trim()).filter(Boolean).slice(0, 3));
const postedAction = async (p, url, clickSel, prepare) => {
  await p.goto(BASE + url, { waitUntil: 'domcontentloaded' });
  if (prepare) await prepare(p);
  const bodies = [];
  const h = r => { if (r.method() === 'POST') bodies.push(r.postData() || ''); };
  p.on('request', h);
  await p.locator(clickSel).first().click({ noWaitAfter: true }).catch(() => { });
  await p.waitForTimeout(2000);
  p.off('request', h);
  const params = new URLSearchParams(bodies[0] || '');
  return { posted: bodies.length, action: params.get('action'), url: new URL(p.url()).pathname, notices: await notices(p) };
};

(async () => {
  const browser = await chromium.launch({ executablePath: CHROME });

  // ── R15-P0-01 提交语义 ──────────────────────────────────────────
  let { ctx, p } = await login(browser, 'rv_employee');

  // 1) 保存草稿必须只存草稿，不能变正式提交
  const draft = await (async () => {
    await p.goto(BASE + '/requests/new/?q=AST-BULK-0137', { waitUntil: 'domcontentloaded' });
    const cands = await p.evaluate(() => [...document.querySelectorAll('button.candidate-add')].map(b => b.dataset.allowedTypes || ''));
    const i = cands.findIndex(a => a.includes('borrow'));
    if (i < 0) return { skipped: 'no candidate' };
    await p.locator('button.candidate-add').nth(i).click();
    await p.locator('.type-scene[data-type=borrow]').click();
    await p.fill('#usage_location', '客户现场');
    await p.fill('#reason', 'R15 复测：草稿');
    return postedAction(p, '/requests/new/?q=AST-BULK-0137', 'button[name=action][value=save_draft]', async (pg) => {
      const c = await pg.evaluate(() => [...document.querySelectorAll('button.candidate-add')].map(b => b.dataset.allowedTypes || ''));
      const k = c.findIndex(a => a.includes('borrow'));
      if (k >= 0) { await pg.locator('button.candidate-add').nth(k).click(); await pg.locator('.type-scene[data-type=borrow]').click(); }
      await pg.fill('#usage_location', '客户现场');
      await pg.fill('#reason', 'R15 复测：草稿');
    });
  })();
  check('P0-01a', '保存草稿提交 action=save_draft 且只存草稿',
    draft.action === 'save_draft' && (draft.notices || []).some(t => t.includes('草稿')),
    draft);
  await ctx.close();

  // 2) 盘点开始：从页面列表里找真正处于草稿的任务（API 不支持 status 过滤）
  ({ ctx, p } = await login(browser, 'rv_admin'));
  await p.goto(BASE + '/inventory-checks/', { waitUntil: 'domcontentloaded' });
  const checkUrls = await p.evaluate(() => {
    const link = [...document.querySelectorAll('tbody tr')]
      .find(tr => /草稿|待开始/.test(tr.innerText));
    return link ? (link.querySelector('a') || {}).getAttribute?.('href') : null;
  });
  if (checkUrls) {
    const start = await postedAction(p, checkUrls.startsWith('/') ? checkUrls : '/inventory-checks/' + checkUrls + '/', 'button[name=action][value=start]');
    check('P0-01b', '盘点「开始」提交 action=start 并真的开始',
      start.action === 'start' && (start.notices || []).some(t => t.includes('已开始')), { start, url: checkUrls });
  } else {
    check('P0-01b', '盘点「开始」', false, { skipped: 'no draft check task in list' });
  }
  await ctx.close();

  // 3) 离线待复核
  ({ ctx, p } = await login(browser, 'rv_admin'));
  const offline = await postedAction(p, '/offline/operations/', 'button[name=action][value=apply]');
  check('P0-01c', '离线「复核执行」提交 action=apply（不再提示不支持）',
    offline.action === 'apply' && !(offline.notices || []).some(t => t.includes('不支持的离线操作')), offline);
  await ctx.close();

  // 4) 库存占用关闭释放
  ({ ctx, p } = await login(browser, 'rv_admin'));
  const reserv = await postedAction(p, '/reservations/', 'button[name=action][value=close_reservation]', async (pg) => {
    await pg.evaluate(() => {
      const f = [...document.querySelectorAll('form[method=post]')].find(x => x.querySelector('[name=action][value=close_reservation]'));
      if (!f) return;
      const det = f.closest('details'); if (det) det.open = true;
      const reason = f.querySelector('[name=reason]'); if (reason) reason.value = 'R15 复测释放';
    });
  });
  check('P0-01d', '库存占用「关闭释放」提交 action=close_reservation',
    reserv.action === 'close_reservation' && !(reserv.notices || []).some(t => t.includes('不支持的操作')), reserv);
  await ctx.close();

  // ── R15-P1-02 快速出入库：内部接收人 ────────────────────────────
  ({ ctx, p } = await login(browser, 'rv_staff'));
  const quick = await (async () => {
    // 每跑一次都会预占一件资产，所以逐一探测候选编号，找到当前可借的那件。
    // 编号来自本地副本库里 free 资产池（见评测报告 §9 的复跑说明）。
    const codes = [];
    for (let n = 128; n <= 240; n++) codes.push('AST-BULK-0' + n);
    for (let n = 100; n <= 160; n++) codes.push('AST-BULK-0' + n);
    let picked = null;
    for (const code of codes.slice(0, 60)) {
      await p.goto(BASE + '/warehouse/quick-process/?q=' + encodeURIComponent(code), { waitUntil: 'domcontentloaded' });
      const found = await p.evaluate(() => [...document.querySelectorAll('button.candidate-add')]
        .map(b => ({ a: b.dataset.allowedTypes || '', c: b.dataset.code }))
        .find(x => x.a.includes('borrow')));
      if (found) { picked = found; break; }
    }
    if (!picked) return { skipped: 'no borrowable asset found in probe list' };
    const code = picked.c;
    const cands = await p.evaluate(() => [...document.querySelectorAll('button.candidate-add')].map(b => b.dataset.allowedTypes || ''));
    const i = cands.findIndex(a => a.includes('borrow'));
    await p.locator('button.candidate-add').nth(i).click();
    await p.locator('.type-scene[data-type=borrow]').click();
    await p.selectOption('#recipient_select', { index: 1 });
    await p.fill('#recipient_phone', '13800001234');
    await p.fill('#usage_location', '客户现场');
    await p.fill('#reason', 'R15 复测：内部接收人');
    const bodies = [];
    const h = r => { if (r.method() === 'POST') bodies.push(r.postData() || ''); };
    p.on('request', h);
    await p.locator('button.button-primary').last().click({ noWaitAfter: true }).catch(() => { });
    await p.waitForTimeout(2400);
    p.off('request', h);
    return { code, action: new URLSearchParams(bodies[0] || '').get('action'), url: new URL(p.url()).pathname, notices: await notices(p) };
  })();
  check('P1-02', '快速出入库选择系统内接收人可提交成功且单号非空',
    !!quick.url && quick.url.startsWith('/workflow/') && !(quick.notices || []).some(t => t.includes('None')),
    quick);
  await ctx.close();

  // ── R15-P1-03 快捷采购：默认日期 ────────────────────────────────
  ({ ctx, p } = await login(browser, 'rv_admin'));
  const purchase = await (async () => {
    await p.goto(BASE + '/warehouse/quick-purchase/', { waitUntil: 'domcontentloaded' });
    await p.evaluate(() => {
      const f = [...document.querySelectorAll('form[method=post]')].find(x => !x.closest('.user-menu'));
      const set = (n, v) => { const e = f.querySelector('[name="' + n + '"]'); if (e) { e.value = v; e.dispatchEvent(new Event('change', { bubbles: true })); } };
      const opt = n => { const e = f.querySelector('[name="' + n + '"]'); return e && e.options ? [...e.options].map(o => o.value).filter(Boolean)[0] : ''; };
      set('stock_item', opt('stock_item')); set('warehouse', opt('warehouse')); set('location', opt('location'));
      set('quantity', '3'); set('unit_cost', '8.8');
    });
    const dateValue = await p.inputValue('[name=received_date]');
    await p.locator('button:has-text("确认入库")').click({ noWaitAfter: true }).catch(() => { });
    await p.waitForTimeout(2200);
    return { date: dateValue, notices: await notices(p), url: new URL(p.url()).pathname };
  })();
  check('P1-03', '快捷采购带默认到货日期可入库（无 format specifier 错误）',
    !(purchase.notices || []).some(t => /format specifier|失败/.test(t)) && (purchase.notices || []).some(t => t.includes('快捷入库完成')),
    purchase);
  await ctx.close();

  // ── R15-P1-04 历史单据详情 ─────────────────────────────────────
  ({ ctx, p } = await login(browser, 'rv_admin'));
  const wf = await p.evaluate(async () => {
    const out = [];
    for (const page of ['/transactions/', '/warehouse/low-stock/']) {
      const res = await fetch(page);
      const html = await res.text();
      const ids = [...html.matchAll(/\/workflow\/([0-9a-f-]{36})\//g)].map(m => m[1]);
      out.push(...ids);
    }
    return [...new Set(out)].slice(0, 15);
  });
  let okCount = 0; const failures = [];
  for (const id of wf) {
    const r = await p.goto(BASE + '/workflow/' + id + '/', { waitUntil: 'domcontentloaded' });
    if (r.status() === 200) okCount++; else failures.push({ id, status: r.status() });
  }
  check('P1-04', '出入库记录/库存预警里的申请详情不再 404',
    wf.length > 0 && failures.length === 0, { sampled: wf.length, ok: okCount, failures });
  await ctx.close();

  // ── R15-P1-05 员工精确扫码 ─────────────────────────────────────
  ({ ctx, p } = await login(browser, 'rv_employee'));
  const lookup = [];
  for (const q of ['AST-00000001', 'WMS2:A:AST-00000001']) {
    const r = await p.goto(BASE + '/assets/lookup/?q=' + encodeURIComponent(q), { waitUntil: 'domcontentloaded' });
    lookup.push({
      q, status: r.status(), url: new URL(p.url()).pathname,
      // 员工结果卡片不渲染资产详情链接，因此用名称/编号判断“看得到”
      showsAsset: await p.evaluate(() => /四足机器人|AST-00000001|AST-00001/.test(document.body.innerText)),
    });
  }
  check('P1-05', '员工精确扫码留在检索结果页且能看到资产',
    lookup.every(x => x.url === '/assets/lookup/' && x.showsAsset), lookup);
  await ctx.close();

  // ── R15-P1-06 通知键盘可达 ─────────────────────────────────────
  ({ ctx, p } = await login(browser, 'rv_admin'));
  await p.goto(BASE + '/notifications/', { waitUntil: 'domcontentloaded' });
  const target = await p.evaluate(() => {
    const tr = document.querySelector('tbody tr[data-href]');
    tr.focus();
    return tr.getAttribute('data-href');
  });
  await p.keyboard.press('Enter');
  await p.waitForTimeout(1500);
  const after = new URL(p.url()).pathname;
  check('P1-06', '通知行可用 Enter 打开（跳离通知中心）',
    after !== '/notifications/', { target, after });
  await ctx.close();

  await browser.close();
  const failed = results.filter(r => !r.ok);
  console.log('\n==== SUMMARY pass', results.length - failed.length, '/', results.length);
  if (failed.length) console.log('FAILED:', failed.map(f => f.id).join(', '));
})();
