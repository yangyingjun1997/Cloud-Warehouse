// 库存中心：批量选择与全选（2026-12-02 重做时新增）
//
// 为什么需要：
// 打印标签和导出 CSV 是批量操作，但底部操作条一直显示会占版面。
// 这里让操作条只在勾选后出现，并显示已选数量。

(() => {
  const bar = document.getElementById('bulk-bar');
  const countEl = document.getElementById('bulk-count');
  const selectAll = document.getElementById('select-all-assets');
  const clearBtn = document.getElementById('bulk-clear');
  if (!bar || !countEl) return;

  const boxes = () => [...document.querySelectorAll('.asset-selector')];

  function sync() {
    const selected = boxes().filter((box) => box.checked);
    const n = selected.length;
    countEl.textContent = String(n);
    bar.hidden = n === 0;

    // 全选框状态：全选 / 部分选 / 未选
    if (selectAll) {
      const total = boxes().length;
      selectAll.checked = total > 0 && n === total;
      selectAll.indeterminate = n > 0 && n < total;
    }
  }

  // 事件委托：分组视图下明细是动态展开的，绑在 document 上更稳
  document.addEventListener('change', (event) => {
    const target = event.target;
    if (target.classList?.contains('asset-selector')) {
      sync();
    } else if (target === selectAll) {
      const checked = target.checked;
      boxes().forEach((box) => { box.checked = checked; });
      sync();
    }
  });

  if (clearBtn) {
    clearBtn.addEventListener('click', () => {
      boxes().forEach((box) => { box.checked = false; });
      if (selectAll) {
        selectAll.checked = false;
        selectAll.indeterminate = false;
      }
      sync();
    });
  }

  // 分组视图：折叠状态记到 localStorage，下次进来保持
  document.querySelectorAll('.asset-group').forEach((group) => {
    const head = group.querySelector('.asset-group-head');
    if (!head) return;
    const key = 'warehouse-asset-group:' + (head.querySelector('.asset-group-name')?.textContent || '').trim();
    const saved = window.localStorage.getItem(key);
    if (saved === 'closed') group.open = false;
    group.addEventListener('toggle', () => {
      window.localStorage.setItem(key, group.open ? 'open' : 'closed');
    });
  });

  sync();
})();
