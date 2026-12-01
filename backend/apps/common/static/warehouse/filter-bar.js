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
