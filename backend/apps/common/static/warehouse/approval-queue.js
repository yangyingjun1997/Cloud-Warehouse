// 审批队列交互（2026-12-03 修复批量操作无响应）
//
// 修复内容：
//   1. 所有函数显式挂到 window（ui-actions.js 查 window[name]）
//   2. 用 IIFE 包裹，避免全局污染
//   3. 事件监听加 null 保护
//
// 原来的问题：
//   函数在顶层声明，ui-actions.js 用 window['showBatchDialog'] 查找。
//   由于文件加载顺序/严格模式等原因，函数没能挂到 window 上，
//   点击按钮时 ui-actions 找不到函数就静默返回，表现为「没反应」。

(() => {
  // ── 已选计数 ──
  function updateSelectedCount() {
    const checked = document.querySelectorAll('input[name="task_checkbox"]:checked');
    const el = document.getElementById('selected-task-count');
    if (el) el.textContent = `已选 ${checked.length} 项`;
  }

  // ── 显示批量操作对话框 ──
  function showBatchDialog(action) {
    const checked = document.querySelectorAll('input[name="task_checkbox"]:checked');
    if (checked.length === 0) {
      window.alert('请先勾选要处理的审批任务');
      return;
    }
    const typeEl = document.getElementById('batch-action-type');
    const titleEl = document.getElementById('batch-dialog-title');
    const countEl = document.getElementById('batch-dialog-count');
    const dialog = document.getElementById('batch-dialog');

    if (typeEl) typeEl.value = action;
    if (titleEl) titleEl.textContent = action === 'approve' ? '批量批准' : '批量拒绝';
    if (countEl) countEl.textContent = String(checked.length);
    if (dialog) dialog.classList.add('show');
  }

  // ── 关闭对话框 ──
  function closeBatchDialog() {
    const dialog = document.getElementById('batch-dialog');
    const comment = document.getElementById('batch-comment-text');
    if (dialog) dialog.classList.remove('show');
    if (comment) comment.value = '';
  }

  // ── 提交批量操作 ──
  function submitBatchAction() {
    const checked = document.querySelectorAll('input[name="task_checkbox"]:checked');
    const taskIds = Array.from(checked).map((cb) => cb.value).join(',');
    const idsEl = document.getElementById('batch-task-ids');
    const commentEl = document.getElementById('batch-comment-input');
    const textEl = document.getElementById('batch-comment-text');
    const form = document.getElementById('batch-approval-form');

    if (idsEl) idsEl.value = taskIds;
    if (commentEl && textEl) commentEl.value = textEl.value;
    if (form) form.submit();
  }

  // ── 显式挂载到 window（关键修复）──
  // ui-actions.js 通过 window[data-call] 查找函数，
  // 不挂载的话点击就是「没反应」。
  window.updateSelectedCount = updateSelectedCount;
  window.showBatchDialog = showBatchDialog;
  window.closeBatchDialog = closeBatchDialog;
  window.submitBatchAction = submitBatchAction;

  // ── 事件委托：HTMX 替换列表后仍有效 ──
  document.addEventListener('change', (event) => {
    const target = event.target;
    if (!target) return;
    if (target.id === 'select-all-tasks') {
      document.querySelectorAll('input[name="task_checkbox"]').forEach((cb) => {
        cb.checked = target.checked;
      });
      updateSelectedCount();
    } else if (target.matches?.('input[name="task_checkbox"]')) {
      updateSelectedCount();
    }
  });

  // ── 遮罩点击关闭 ──
  document.addEventListener('DOMContentLoaded', () => {
    const dialog = document.getElementById('batch-dialog');
    if (dialog) {
      dialog.addEventListener('click', (event) => {
        if (event.target === dialog) closeBatchDialog();
      });
    }
  });
})();
