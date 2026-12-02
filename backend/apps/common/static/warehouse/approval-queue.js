// 使用事件委托，HTMX 替换 #approval-results 后仍能正常全选和计数。
    document.addEventListener('change', function(event) {
      if (event.target.id === 'select-all-tasks') {
        document.querySelectorAll('input[name="task_checkbox"]').forEach(cb => {
          cb.checked = event.target.checked;
        });
        updateSelectedCount();
      } else if (event.target.matches('input[name="task_checkbox"]')) {
        updateSelectedCount();
      }
    });

    // 更新已选数量
    function updateSelectedCount() {
      const checked = document.querySelectorAll('input[name="task_checkbox"]:checked');
      document.getElementById('selected-task-count').textContent = `已选 ${checked.length} 项`;
    }

    // 显示批量操作对话框
    function showBatchDialog(action) {
      const checked = document.querySelectorAll('input[name="task_checkbox"]:checked');
      if (checked.length === 0) {
        alert('请先勾选要处理的审批任务');
        return;
      }
      document.getElementById('batch-action-type').value = action;
      document.getElementById('batch-dialog-title').textContent = action === 'approve' ? '批量批准' : '批量拒绝';
      document.getElementById('batch-dialog-count').textContent = checked.length;
      document.getElementById('batch-dialog').classList.add('show');
    }

    // 关闭对话框
    function closeBatchDialog() {
      document.getElementById('batch-dialog').classList.remove('show');
      document.getElementById('batch-comment-text').value = '';
    }

    // 提交批量操作
    function submitBatchAction() {
      const checked = document.querySelectorAll('input[name="task_checkbox"]:checked');
      const taskIds = Array.from(checked).map(cb => cb.value).join(',');
      document.getElementById('batch-task-ids').value = taskIds;
      document.getElementById('batch-comment-input').value = document.getElementById('batch-comment-text').value;
      document.getElementById('batch-approval-form').submit();
    }

    // 点击遮罩关闭
    document.getElementById('batch-dialog')?.addEventListener('click', function(e) {
      if (e.target === this) closeBatchDialog();
    });
