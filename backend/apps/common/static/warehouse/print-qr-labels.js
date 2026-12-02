// 标签打印任务创建（2026-12-02 从模板内联抽出）
// 模板变量通过 data 属性传入。
(() => {
  const root = document.getElementById('label-print-root');
  if (!root) return;
  const createUrl = root.dataset.createUrl || '';
  const csrfToken = root.dataset.csrfToken || '';
(function () {
      const button = document.getElementById('send-to-printer');
      if (!button) return;
      const assetIds = Array.from(document.querySelectorAll('.asset-label'))
        .map(function (node) { return node.dataset.assetId; })
        .filter(Boolean);

      button.addEventListener('click', function () {
        button.disabled = true;
        button.textContent = '正在提交…';
        fetch(createUrl, {
          method: 'POST',
          headers: {
            'Content-Type': 'application/json',
            'X-CSRFToken': csrfToken,
          },
          body: JSON.stringify({ asset_ids: assetIds }),
        })
          .then(function (response) { return response.json().then(function (body) { return { ok: response.ok, body: body }; }); })
          .then(function (result) {
            if (!result.ok) {
              alert(result.body.detail || '提交失败。');
              button.disabled = false;
              button.textContent = '发送到贴纸打印机';
              return;
            }
            alert('已提交打印作业：' + result.body.asset_count + ' 张，打印机会自动取走。');
            button.textContent = '已提交';
          })
          .catch(function () {
            alert('网络异常，提交失败。');
            button.disabled = false;
            button.textContent = '发送到贴纸打印机';
          });
      });
    
})();
