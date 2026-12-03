// 成品设备页交互（2026-12-03 重构）
//
// 职责：
//   1. 处理 ?reopen= / ?unit= 参数：自动打开对应弹窗
//   2. 新建/详情弹窗开关
//   3. 弹窗内 tab 切换
//   4. 行点击加载提示

(() => {
  // ── 1. 自动打开弹窗 ──
  //
  // 为什么需要：
  //   弹窗内的表单提交（装入组件、拆散、删除等）会整页刷新，
  //   刷新后弹窗消失，用户感觉"闪退"。
  //   服务端 redirect 时带 ?reopen=<unit_id>，
  //   这里检测到就自动打开对应弹窗，用户看到的是"内容更新了"。
  const params = new URLSearchParams(window.location.search);
  const reopenId = params.get('reopen');
  const unitId = params.get('unit');

  if (reopenId || unitId) {
    const dialog = document.getElementById('unit-detail-dialog');
    if (dialog && !dialog.open) {
      dialog.showModal();
    }
    if (reopenId) {
      params.delete('reopen');
      const cleanUrl = window.location.pathname
        + (params.toString() ? '?' + params.toString() : '');
      window.history.replaceState({}, '', cleanUrl);
    }
  }

  // ── 2. 弹窗开关 ──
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

  // 背板点击关闭
  document.querySelectorAll('dialog.unit-dialog').forEach((dialog) => {
    dialog.addEventListener('click', (event) => {
      if (event.target === dialog) dialog.close();
    });
  });

  // ── 3. tab 切换 ──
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

  // ── 4. 行点击：加载提示 + 键盘支持 ──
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
