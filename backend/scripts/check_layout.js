// 布局回归检查：用真实 Chrome 验证关键页面的容器滚动行为。
//
// 为什么必须保留这个脚本：
//   之前的教训 —— 只检查 HTML 里有没有 class，结果审批页
//   CSS 选择器写错（.approval-page > div 误匹配 page-heading），
//   导致 page-heading 被撑到 140px、task-list 只剩 6px，
//   但所有"class 存在"的检查全部通过。
//
//   只有真实浏览器的 getBoundingClientRect + scrollHeight
//   才能证明"能滚动"。
//
// 用法：
//   node scripts/check_layout.js            # 检查全部页面
//   node scripts/check_layout.js approvals  # 只检查审批页
//
// 前置：dev server 必须运行在 127.0.0.1:8000

const { spawn } = require('child_process');
const http = require('http');
const fs = require('fs');
const path = require('path');

const CHROME = process.env.CHROME_PATH || 'C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe';
const PORT = 9350;
const BASE = process.env.BASE_URL || 'http://127.0.0.1:8000';
const PROFILE = path.join(process.env.TEMP || '/tmp', 'dsh-layout-profile');

// ── 页面清单：每个页面声明必须可滚动的容器 ──
const PAGES = [
  {
    key: 'home',
    path: '/',
    user: 'admin',
    name: '工作台',
    // 工作台是多 panel 看板，不要求内部滚动，只要求不撑破
    scrollables: [],
  },
  {
    key: 'requests',
    path: '/requests/',
    user: 'zhangwei',
    name: '我的申请',
    scrollables: ['.page-list .table-scroll'],
  },
  {
    key: 'my-loans',
    path: '/my-loans/',
    user: 'zhangwei',
    name: '我的借用',
    scrollables: ['.page-list .table-scroll'],
  },
  {
    key: 'warehouse',
    path: '/warehouse/?tab=assets&view=list',
    user: 'admin',
    name: '库存中心',
    scrollables: ['.page-list .table-scroll'],
  },
  {
    key: 'approvals',
    path: '/approvals/',
    user: 'm1',
    name: '审批队列',
    scrollables: [
      '.approval-pending-section .task-list',
      '.approval-execute-section .task-list',
    ],
  },
  {
    key: 'transactions',
    path: '/transactions/',
    user: 'admin',
    name: '出入库记录',
    scrollables: ['.page-list .table-scroll'],
  },
  {
    key: 'notifications',
    path: '/notifications/',
    user: 'admin',
    name: '通知中心',
    scrollables: ['.page-list .table-scroll'],
  },
  {
    key: 'audit',
    path: '/system/audit/',
    user: 'admin',
    name: '审计日志',
    scrollables: ['.page-list .table-scroll'],
  },
];

function sleep(ms) { return new Promise(r => setTimeout(r, ms)); }
function httpGet(url) {
  return new Promise((resolve, reject) => {
    http.get(url, res => {
      let d = '';
      res.on('data', c => d += c);
      res.on('end', () => resolve(d));
    }).on('error', reject);
  });
}

async function main() {
  const filter = process.argv[2];
  const pages = filter ? PAGES.filter(p => p.key === filter) : PAGES;
  if (!pages.length) {
    console.log(`未找到页面: ${filter}`);
    console.log(`可用: ${PAGES.map(p => p.key).join(', ')}`);
    process.exit(1);
  }

  // 清理 profile
  if (fs.existsSync(PROFILE)) {
    try { fs.rmSync(PROFILE, { recursive: true, force: true }); } catch (e) {}
  }

  console.log('='.repeat(78));
  console.log('布局回归检查（真实 Chrome）');
  console.log('='.repeat(78));

  const chrome = spawn(CHROME, [
    '--headless=new', '--disable-gpu', '--no-sandbox', '--disable-dev-shm-usage',
    `--remote-debugging-port=${PORT}`, `--user-data-dir=${PROFILE}`,
    '--window-size=1600,900', 'about:blank',
  ], { stdio: 'ignore' });

  let ready = false;
  for (let i = 0; i < 40; i++) {
    try { await httpGet(`http://127.0.0.1:${PORT}/json/version`); ready = true; break; }
    catch (e) { await sleep(400); }
  }
  if (!ready) {
    console.log('❌ Chrome 未就绪');
    chrome.kill();
    process.exit(1);
  }

  const tabs = JSON.parse(await httpGet(`http://127.0.0.1:${PORT}/json/list`));
  const page = tabs.find(t => t.type === 'page');
  const ws = new WebSocket(page.webSocketDebuggerUrl);
  let id = 0;
  const pending = new Map();
  ws.onmessage = ev => {
    const m = JSON.parse(ev.data);
    if (m.id && pending.has(m.id)) { pending.get(m.id)(m); pending.delete(m.id); }
  };
  const send = (method, params = {}) => new Promise(res => {
    const i = ++id; pending.set(i, res);
    ws.send(JSON.stringify({ id: i, method, params }));
  });
  await new Promise(r => ws.onopen = r);
  await send('Page.enable');
  await send('Runtime.enable');

  let totalPass = 0, totalFail = 0;
  const failures = [];

  for (const p of pages) {
    console.log(`\n── ${p.name} (${p.path}) ──`);

    // 登录
    await send('Page.navigate', { url: BASE + '/login/' });
    await sleep(1200);
    await send('Runtime.evaluate', {
      expression: `
        document.querySelector('input[name=username]').value=${JSON.stringify(p.user)};
        document.querySelector('input[name=password]').value='LocalTest#2026';
        document.querySelector('form').submit();
      `
    });
    await sleep(2200);

    // 打开页面
    await send('Page.navigate', { url: BASE + p.path });
    await sleep(2500);

    // 测量
    const measure = `
      (function() {
        const out = {
          docHeight: document.documentElement.scrollHeight,
          viewportHeight: window.innerHeight,
          containers: [],
        };
        const sels = ${JSON.stringify(p.scrollables)};
        for (const sel of sels) {
          const el = document.querySelector(sel);
          if (!el) {
            out.containers.push({ sel, exists: false });
            continue;
          }
          const cs = getComputedStyle(el);
          out.containers.push({
            sel,
            exists: true,
            clientH: el.clientHeight,
            scrollH: el.scrollHeight,
            scrollable: el.scrollHeight > el.clientHeight + 2,
            overflowY: cs.overflowY,
          });
        }
        return JSON.stringify(out);
      })()
    `;
    const res = await send('Runtime.evaluate', { expression: measure, returnByValue: true });
    const data = JSON.parse(res.result.result.value);

    // 判定 1：整页不滚动
    const docOk = data.docHeight <= data.viewportHeight + 5;
    if (docOk) { totalPass++; console.log(`  ✅ 整页不滚动 (doc=${data.docHeight} vp=${data.viewportHeight})`); }
    else {
      totalFail++;
      const msg = `整页滚动 doc=${data.docHeight} > vp=${data.viewportHeight}`;
      failures.push(`${p.name}: ${msg}`);
      console.log(`  ❌ ${msg}`);
    }

    // 判定 2：每个声明容器都可滚动
    for (const c of data.containers) {
      if (!c.exists) {
        totalFail++;
        failures.push(`${p.name}: 容器不存在 ${c.sel}`);
        console.log(`  ❌ 容器不存在: ${c.sel}`);
        continue;
      }
      if (c.scrollable && c.overflowY === 'auto') {
        totalPass++;
        console.log(`  ✅ ${c.sel} 可滚动 (client=${c.clientH} scroll=${c.scrollH})`);
      } else if (c.scrollH <= c.clientH + 2) {
        // 数据太少不足以滚动，不算失败
        totalPass++;
        console.log(`  ⚪ ${c.sel} 未溢出 (client=${c.clientH} scroll=${c.scrollH})，数据不足`);
      } else {
        totalFail++;
        const msg = `${c.sel} 不可滚动 (client=${c.clientH} scroll=${c.scrollH} overflow=${c.overflowY})`;
        failures.push(`${p.name}: ${msg}`);
        console.log(`  ❌ ${msg}`);
      }
    }
  }

  console.log();
  console.log('='.repeat(78));
  console.log(`结果: ${totalPass} 通过 / ${totalFail} 失败`);
  if (failures.length) {
    console.log('\n失败项:');
    failures.forEach(f => console.log(`  - ${f}`));
  }
  console.log('='.repeat(78));

  chrome.kill();
  process.exit(totalFail > 0 ? 1 : 0);
}

main().catch(e => {
  console.error('ERROR:', e);
  process.exit(1);
});
