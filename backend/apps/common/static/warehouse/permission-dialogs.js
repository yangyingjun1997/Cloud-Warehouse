// 账号编辑弹窗（2026-12-02 从「每行一个 dialog」改为模板克隆）
//
// 为什么改：
//   原来服务端为 20 个账号渲染 20 个完整 <dialog>，共 61 KB，
//   但用户一次只会打开一个。改成 <template> + 克隆后，
//   弹窗 HTML 只渲染一次，页面体积减少约 55 KB。
//
// 数据传递：
//   每行的「编辑」按钮带 data-account（JSON），
//   JS 读取后填入克隆出的 dialog。

(() => {
  const TEMPLATE = document.getElementById('account-dialog-template');
  if (!TEMPLATE) return;

  // 打开指定账号的编辑弹窗
  function openDialog(data) {
    const fragment = TEMPLATE.content.cloneNode(true);
    const dialog = fragment.querySelector('.account-dialog');
    const form = dialog.querySelector('form');

    // 目标账号：data-account 的 user_id 来自视图 row（User 主键，整数）。
    // 模板里的 user_id 为空，必须在提交前写入真实值，不能留占位符。
    const userIdInput = dialog.querySelector('input[name="user_id"]');
    if (userIdInput) userIdInput.value = data.user_id == null ? '' : String(data.user_id);

    // 填基础字段
    const userEl = dialog.querySelector('[data-field="username"]');
    if (userEl) userEl.textContent = data.username || '';

    const displayEl = dialog.querySelector('[data-field="display-name"]');
    if (displayEl) {
      displayEl.textContent = data.display_name ? ' · ' + data.display_name : '';
    }

    const empEl = dialog.querySelector('[data-field="employee_no"]');
    if (empEl) empEl.value = data.employee_no || '';

    const dingEl = dialog.querySelector('[data-field="dingtalk"]');
    if (dingEl) dingEl.value = data.dingtalk || '';

    // 部门下拉选中
    const deptEl = dialog.querySelector('[name="department_id"]');
    if (deptEl) {
      const department = data.department_id == null ? '' : String(data.department_id);
      [...deptEl.options].forEach((opt) => {
        opt.selected = opt.value === department;
      });
    }

    // 权限复选框
    const perms = new Set((data.permissions || '').split(',').filter(Boolean));
    dialog.querySelectorAll('input[name="permissions"]').forEach((cb) => {
      const on = perms.has(cb.value);
      cb.checked = on;
      const chip = cb.closest('.permission-chip');
      if (chip) chip.classList.toggle('is-on', on);
    });

    // 管理员开关
    const adminCb = dialog.querySelector('input[name="is_admin"]');
    if (adminCb) {
      adminCb.checked = !!data.is_admin;
      const chip = adminCb.closest('.permission-chip');
      if (chip) chip.classList.toggle('is-on', !!data.is_admin);
    }

    // 复选框视觉联动
    dialog.querySelectorAll('.permission-chip input').forEach((cb) => {
      cb.addEventListener('change', () => {
        const chip = cb.closest('.permission-chip');
        if (chip) chip.classList.toggle('is-on', cb.checked);
      });
    });

    // 关闭按钮
    dialog.querySelectorAll('.account-dialog-close').forEach((btn) => {
      btn.addEventListener('click', () => dialog.close());
    });

    // 背板点击关闭
    dialog.addEventListener('click', (event) => {
      if (event.target === dialog) dialog.close();
    });

    // 关闭后移除节点
    dialog.addEventListener('close', () => dialog.remove());

    document.body.appendChild(dialog);
    dialog.showModal();

    // 真实 id 缺失时不要让浏览器把空值/字面占位符提交给服务端。
    form?.addEventListener('submit', (event) => {
      if (!/^\d+$/.test(userIdInput ? userIdInput.value : '')) {
        event.preventDefault();
        window.alert('账号信息不完整或已失效，请关闭弹窗后刷新页面重试。');
      }
    });
  }

  // 绑定所有「编辑」按钮
  document.querySelectorAll('.account-edit-open[data-account]').forEach((btn) => {
    btn.addEventListener('click', () => {
      let data;
      try {
        data = JSON.parse(btn.dataset.account);
      } catch (err) {
        return;
      }
      openDialog(data);
    });
  });
})();
