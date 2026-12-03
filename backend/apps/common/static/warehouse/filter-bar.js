/* 筛选栏交互（2026-12-01）
 *
 * 为什么需要 JS：
 * 1. 默认折叠可省垂直空间，但用户刷新页面后如果带着筛选条件，
 *    必须自动展开，否则看不到当前筛选状态、会误以为数据不全。
 * 2. 折叠状态下要显示「已筛选 N 项」徽标 —— 纯 CSS 读不到 URL 参数。
 *
 * 无 JS 时：web_base 会在 <html> 上加 .js-enabled（由本脚本加），
 * 没加上时 CSS 让 filter-body 始终显示，保证功能可用（渐进增强）。
 */
(() => {
  document.documentElement.classList.add('js-enabled');

  const bars = document.querySelectorAll('[data-filter-bar]');
  if (!bars.length) return;

  const IGNORED = new Set(['page', 'page_size', 'asset_page', 'check_page']);

  function countActiveFilters() {
    const params = new URLSearchParams(window.location.search);
    let count = 0;
    params.forEach((value, key) => {
      if (IGNORED.has(key)) return;
      if (value === null || String(value).trim() === '') return;
      count += 1;
    });
    return count;
  }

  bars.forEach((bar) => {
    const toggle = bar.querySelector('[data-filter-toggle]');
    const body = bar.querySelector('[data-filter-body]');
    const badge = bar.querySelector('[data-filter-badge]');
    if (!toggle || !body) return;

    const active = countActiveFilters();

    // 有筛选条件时自动展开
    const shouldOpen = active > 0;
    body.hidden = !shouldOpen;
    toggle.setAttribute('aria-expanded', shouldOpen ? 'true' : 'false');

    // 徽标
    if (badge) {
      if (active > 0) {
        badge.textContent = String(active);
        badge.hidden = false;
        toggle.setAttribute(
          'aria-label', '筛选（已应用 ' + active + ' 个条件）');
      } else {
        badge.hidden = true;
        toggle.setAttribute('aria-label', '筛选');
      }
    }

    toggle.addEventListener('click', () => {
      const expanded = toggle.getAttribute('aria-expanded') === 'true';
      body.hidden = expanded;
      toggle.setAttribute('aria-expanded', expanded ? 'false' : 'true');
      if (!expanded) {
        // 展开后把焦点交给第一个输入框，键盘用户可直接输入
        const first = body.querySelector('input, select');
        if (first) first.focus({preventScroll: true});
      }
    });

    // Esc 折叠
    body.addEventListener('keydown', (event) => {
      if (event.key === 'Escape' && toggle.getAttribute('aria-expanded') === 'true') {
        body.hidden = true;
        toggle.setAttribute('aria-expanded', 'false');
        toggle.focus();
      }
    });
  });
})();


/* 进度条宽度（2026-12-01）
 * 原本用 style="--value: 42%" 驱动，但 CSP 的 style-src 不覆盖 style 属性，
 * 会被浏览器拦掉（宽度恒为 0）。改为 data-value + JS。
 */
(() => {
  document.querySelectorAll('[data-value]').forEach((node) => {
    const value = Number.parseFloat(node.getAttribute('data-value'));
    if (!Number.isFinite(value)) return;
    const clamped = Math.max(0, Math.min(100, value));
    node.style.width = clamped + '%';
    node.setAttribute('aria-valuenow', String(clamped));
  });
})();


/* 折叠展开与 tab 切换（2026-12-01）
 *
 * 用于成品设备的「+ 新建」区域：
 * - data-collapse-toggle 切换 data-collapse-body 的显示
 * - data-collapse-close 强制收起
 * - data-create-tab 在「手工创建 / BOM 导入」间切换
 */
(() => {
  document.querySelectorAll('[data-collapse-toggle]').forEach((btn) => {
    const id = btn.getAttribute('aria-controls');
    const body = id ? document.getElementById(id) : null;
    if (!body) return;

    const setOpen = (open) => {
      body.hidden = !open;
      btn.setAttribute('aria-expanded', open ? 'true' : 'false');
      if (open) {
        const first = body.querySelector('input, select, textarea');
        if (first) first.focus({preventScroll: true});
      }
    };

    btn.addEventListener('click', () => {
      setOpen(btn.getAttribute('aria-expanded') !== 'true');
    });

    // 取消按钮
    body.querySelectorAll('[data-collapse-close]').forEach((closeBtn) => {
      closeBtn.addEventListener('click', () => setOpen(false));
    });

    // Esc 收起
    body.addEventListener('keydown', (event) => {
      if (event.key === 'Escape' && !body.hidden) {
        setOpen(false);
        btn.focus();
      }
    });
  });

  // 外部按钮直接展开指定折叠区（2026-12-03 新增）
  //
  // 为什么需要：
  // 「+ 新建第一台成品」按钮在空状态里，用 data-collapse-open="unit-create-body"，
  // 但之前只处理了 data-collapse-toggle，这个按钮点了没反应。
  document.querySelectorAll('[data-collapse-open]').forEach((opener) => {
    opener.addEventListener('click', () => {
      const id = opener.getAttribute('data-collapse-open');
      const body = id ? document.getElementById(id) : null;
      if (!body) return;
      body.hidden = false;
      // 同步对应的 toggle 按钮状态
      document.querySelectorAll('[data-collapse-toggle]').forEach((btn) => {
        if (btn.getAttribute('aria-controls') === id) {
          btn.setAttribute('aria-expanded', 'true');
        }
      });
      const first = body.querySelector('input, select, textarea');
      if (first) first.focus({preventScroll: true});
      // 滚动到可视区
      if (typeof body.scrollIntoView === 'function') {
        body.scrollIntoView({behavior: 'smooth', block: 'nearest'});
      }
    });
  });

  // tab 切换
  document.querySelectorAll('[data-create-tab]').forEach((tab) => {
    tab.addEventListener('click', () => {
      const name = tab.dataset.createTab;
      const root = tab.closest('#unit-create-body') || document;
      root.querySelectorAll('[data-create-tab]').forEach((t) => {
        const active = t === tab;
        t.classList.toggle('is-active', active);
        t.setAttribute('aria-selected', active ? 'true' : 'false');
      });
      root.querySelectorAll('[data-create-panel]').forEach((panel) => {
        panel.hidden = panel.dataset.createPanel !== name;
      });
    });
  });
})();
