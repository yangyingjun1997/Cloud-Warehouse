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

    // 全选 / 单选联动（2026-12-03 重写）
    //
    // 之前的写法有两个问题：
    //   1) 同时监听 change 和 click，click 里的 setTimeout 可能在
    //      change 之后又覆盖一次，造成状态错乱
    //   2) 用 target.id 判断，但分组视图的行是动态的，
    //      事件委托到 document 时 target 可能是任意元素
    //
    // 现在只用 change（标准做法），并做防御性判断。
    document.addEventListener('change', (event) => {
      const target = event.target;
      if (!target || target.tagName !== 'INPUT') return;
      if (target.type !== 'checkbox') return;

      const isRowBox = target.classList.contains('asset-selector');
      const isSelectAll = target.id === 'select-all-assets';

      if (!isRowBox && !isSelectAll) return;

      if (isSelectAll) {
        const checked = target.checked;
        boxes().forEach((box) => { box.checked = checked; });
      }
      sync();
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
