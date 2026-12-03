// 成品设备页交互（2026-12-03 重设计时新增）
//
// 职责：
//   1. 弹窗打开/关闭（data-dialog-open / data-dialog-close）
//   2. 新建弹窗内的 tab 切换（手工创建 / BOM 导入）
//   3. 详情弹窗点击背板关闭

(() => {
  // ── 详情弹窗自动打开（2026-12-03 修复）──
  //
  // 为什么这样写：
  //   <dialog open> 只是把 dialog 变成普通块级元素，不是模态弹窗。
  //   真正的弹窗必须调 showModal()，才有背板、居中、Esc 关闭。
  //   服务端渲染时无法调用 JS，所以改为页面加载后自动打开。
  const detailDialog = document.getElementById('unit-detail-dialog');
  if (detailDialog) {
    detailDialog.showModal();
  }

  // ── 弹窗开关 ──
  document.querySelectorAll('[data-dialog-open]').forEach((btn) => {
    btn.addEventListener('click', () => {
      const id = btn.getAttribute('data-dialog-open');
      const dialog = id ? document.getElementById(id) : null;
      if (!dialog) return;
      dialog.showModal();
    });
  });

  document.querySelectorAll('[data-dialog-close]').forEach((btn) => {
    btn.addEventListener('click', () => {
      const dialog = btn.closest('dialog');
      if (dialog) dialog.close();
    });
  });

  // 背板点击关闭（事件目标是 dialog 自身时才视为点背板）
  document.querySelectorAll('dialog.unit-dialog').forEach((dialog) => {
    dialog.addEventListener('click', (event) => {
      if (event.target === dialog) dialog.close();
    });
    // 关闭后如果是详情弹窗，回到列表（去掉 ?unit= 参数）
    dialog.addEventListener('close', () => {
      if (dialog.id === 'unit-detail-dialog') {
        const url = new URL(window.location.href);
        url.searchParams.delete('unit');
        url.searchParams.delete('aq');
        window.location.href = url.toString();
      }
    });
  });

  // ── 新建弹窗的 tab 切换 ──
  document.querySelectorAll('[data-create-tab]').forEach((tab) => {
    tab.addEventListener('click', () => {
      const name = tab.getAttribute('data-create-tab');
      const dialog = tab.closest('dialog') || document;
      dialog.querySelectorAll('[data-create-tab]').forEach((t) => {
        const active = t === tab;
        t.classList.toggle('is-active', active);
        t.setAttribute('aria-selected', active ? 'true' : 'false');
      });
      dialog.querySelectorAll('[data-create-panel]').forEach((panel) => {
        panel.hidden = panel.getAttribute('data-create-panel') !== name;
      });
    });
  });

  // ── 行点击：键盘回车也进详情（无障碍）──
  document.querySelectorAll('.unit-row[data-href]').forEach((row) => {
    row.addEventListener('keydown', (event) => {
      if (event.key !== 'Enter') return;
      window.location.href = row.getAttribute('data-href');
    });
  });
})();
