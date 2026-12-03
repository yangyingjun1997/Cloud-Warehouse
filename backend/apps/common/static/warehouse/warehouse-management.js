// 库存中心：分组折叠 + 行点击进入详情（2026-12-02）

(() => {
  // ── 分组折叠 ──
  // 单表格方案：分组行控制后续 data-group-body 相同的行显示/隐藏
  const toggles = document.querySelectorAll('[data-group-toggle]');
  toggles.forEach((btn, index) => {
    btn.addEventListener('click', () => {
      const expanded = btn.getAttribute('aria-expanded') === 'true';
      const next = !expanded;
      btn.setAttribute('aria-expanded', String(next));
      document.querySelectorAll(`[data-group-body="${index}"]`).forEach((row) => {
        row.hidden = !next;
      });
      window.localStorage.setItem('warehouse-group-open:' + index, next ? '1' : '0');
    });
    // 恢复上次折叠状态
    const saved = window.localStorage.getItem('warehouse-group-open:' + index);
    if (saved === '0') {
      btn.setAttribute('aria-expanded', 'false');
      document.querySelectorAll(`[data-group-body="${index}"]`).forEach((row) => {
        row.hidden = true;
      });
    }
  });

  // ── 行点击进入详情 ──
  // 行上有 data-href，由 ui-actions.js 统一处理跳转。
  // 但点击复选框/链接/按钮时不应该跳转，这里提前拦截冒泡。
  document.addEventListener('click', (event) => {
    const row = event.target.closest?.('.asset-row[data-href]');
    if (!row) return;
    const interactive = event.target.closest('input, a, button, select, textarea, label');
    if (interactive) {
      event.stopPropagation();
    }
  }, true);

  // 键盘回车也能进入详情（无障碍）
  document.addEventListener('keydown', (event) => {
    if (event.key !== 'Enter') return;
    const row = event.target.closest?.('.asset-row[data-href]');
    if (!row || event.target !== row) return;
    window.location.href = row.getAttribute('data-href');
  });

  // ── 批量选择条 ──
  const bar = document.getElementById('bulk-bar');
  const countEl = document.getElementById('bulk-count');
  const selectAll = document.getElementById('select-all-assets');
  const clearBtn = document.getElementById('bulk-clear');

  if (bar && countEl) {
    const boxes = () => [...document.querySelectorAll('.asset-selector')];

    function sync() {
      const selected = boxes().filter((box) => box.checked);
      countEl.textContent = String(selected.length);
      bar.hidden = selected.length === 0;
      if (selectAll) {
        const total = boxes().length;
        selectAll.checked = total > 0 && selected.length === total;
        selectAll.indeterminate = selected.length > 0 && selected.length < total;
      }
    }

    // 用 id 判断而不是对象引用比较（2026-12-03）
    // 原因：selectAll 是脚本加载时 getElementById 的结果，
    // 若该元素当时不存在（如分组视图动态渲染），引用为 null，
    // 用 target === selectAll 永远不成立，全选框就没反应。
    document.addEventListener('change', (event) => {
      const target = event.target;
      if (!target || target.tagName !== 'INPUT') return;
      if (target.classList?.contains('asset-selector')) {
        sync();
      } else if (target.id === 'select-all-assets') {
        const checked = target.checked;
        boxes().forEach((box) => { box.checked = checked; });
        sync();
      }
    });

    // 兜底：全选框的 click 也直接处理一次，
    // 避免某些浏览器/环境下 change 不触发。
    document.addEventListener('click', (event) => {
      const target = event.target;
      if (target?.id !== 'select-all-assets') return;
      // 等浏览器切换 checked 后再同步
      window.setTimeout(() => {
        const checked = target.checked;
        boxes().forEach((box) => { box.checked = checked; });
        sync();
      }, 0);
    });

    clearBtn?.addEventListener('click', () => {
      boxes().forEach((box) => { box.checked = false; });
      if (selectAll) {
        selectAll.checked = false;
        selectAll.indeterminate = false;
      }
      sync();
    });

    sync();
  }
})();
