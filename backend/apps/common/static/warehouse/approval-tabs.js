// 审批页 Tab 切换（2026-12-03）
//
// 为什么需要：
//   三个区块纵向并列时，748px 视口每个只能分到 100-200px，
//   待审批 86 项只能看 3 行。改 Tab 后单个区块占满，可见 10-12 行。
//
// 功能：
//   1. 点击 Tab 切换面板（显示对应 data-approval-panel，隐藏其他 + 去掉 hidden）
//   2. 记住选中状态（URL hash，刷新不丢）
//   3. 键盘左右箭头切换（无障碍）
//   4. Tab 徽标数量实时更新（审批后）

(() => {
  const tabs = [...document.querySelectorAll('[data-approval-tab]')];
  const panels = [...document.querySelectorAll('[data-approval-panel]')];

  if (!tabs.length || !panels.length) return;

  const STORAGE_KEY = 'approval-active-tab';
  const VALID = tabs.map((t) => t.getAttribute('data-approval-tab'));

  function activate(name, { scroll = true } = {}) {
    if (!VALID.includes(name)) name = VALID[0];

    for (const tab of tabs) {
      const active = tab.getAttribute('data-approval-tab') === name;
      tab.classList.toggle('is-active', active);
      tab.setAttribute('aria-selected', active ? 'true' : 'false');
      tab.setAttribute('tabindex', active ? '0' : '-1');
    }

    for (const panel of panels) {
      const show = panel.getAttribute('data-approval-panel') === name;
      if (show) {
        panel.removeAttribute('hidden');
      } else {
        panel.setAttribute('hidden', '');
      }
    }

    try {
      window.localStorage.setItem(STORAGE_KEY, name);
    } catch (e) { /* localStorage 不可用时忽略 */ }
    // URL hash 同步，便于分享/刷新
    if (window.history && window.history.replaceState) {
      window.history.replaceState(null, '', '#' + name);
    }
    if (scroll) {
      const panel = panels.find((p) => p.getAttribute('data-approval-panel') === name);
      if (panel) {
        const list = panel.querySelector('.task-list, .table-scroll');
        if (list) list.scrollTop = 0;
      }
    }
  }

  // 初始 Tab：URL hash > localStorage > 第一个
  const hash = (window.location.hash || '').replace('#', '');
  let initial = VALID.includes(hash) ? hash : null;
  if (!initial) {
    try {
      const saved = window.localStorage.getItem(STORAGE_KEY);
      if (VALID.includes(saved)) initial = saved;
    } catch (e) { /* ignore */ }
  }
  activate(initial || VALID[0], { scroll: false });

  // 点击切换
  for (const tab of tabs) {
    tab.addEventListener('click', () => {
      activate(tab.getAttribute('data-approval-tab'));
    });
    // 键盘左右切换
    tab.addEventListener('keydown', (event) => {
      if (event.key !== 'ArrowLeft' && event.key !== 'ArrowRight') return;
      event.preventDefault();
      const idx = tabs.indexOf(tab);
      const next = event.key === 'ArrowRight'
        ? tabs[(idx + 1) % tabs.length]
        : tabs[(idx - 1 + tabs.length) % tabs.length];
      next.focus();
      activate(next.getAttribute('data-approval-tab'));
    });
  }

  // 监听 hash 变化（浏览器前进/后退）
  window.addEventListener('hashchange', () => {
    const h = (window.location.hash || '').replace('#', '');
    if (VALID.includes(h)) activate(h, { scroll: false });
  });

  // 批量操作成功后，Tab 徽标里的数量需要刷新 —— 交给页面重载处理
  // （审批是 POST 跳转，页面会重新渲染，无需 JS 维护）
})();
