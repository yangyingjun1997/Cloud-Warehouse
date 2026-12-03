// 成品设备列表页交互（2026-12-03 简化）
//
// 弹窗方案已废弃，改为独立详情页。
// 本文件只负责：
//   1. 新建区的折叠/展开
//   2. 新建区的 tab 切换
//   3. 行点击跳转（加载提示）

(() => {
  // ── 新建区折叠（复用 filter-bar.js 的 data-collapse-*，此处无需重复）──

  // ── tab 切换 ──
  document.querySelectorAll('[data-create-tab]').forEach((tab) => {
    tab.addEventListener('click', () => {
      const name = tab.getAttribute('data-create-tab');
      const root = tab.closest('.unit-create-panel') || document;
      root.querySelectorAll('[data-create-tab]').forEach((t) => {
        const active = t === tab;
        t.classList.toggle('is-active', active);
        t.setAttribute('aria-selected', active ? 'true' : 'false');
      });
      root.querySelectorAll('[data-create-panel]').forEach((panel) => {
        panel.hidden = panel.getAttribute('data-create-panel') !== name;
      });
    });
  });

  // ── 行点击跳转 + 加载提示 ──
  document.querySelectorAll('.unit-row[data-href]').forEach((row) => {
    const go = () => {
      document.body.classList.add('is-navigating');
      window.location.href = row.getAttribute('data-href');
    };

    row.addEventListener('click', (event) => {
      if (event.target.closest('a, button, input, select, textarea, label')) return;
      go();
    });

    row.addEventListener('keydown', (event) => {
      if (event.key !== 'Enter') return;
      go();
    });
  });
})();
