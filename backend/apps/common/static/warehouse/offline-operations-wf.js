(() => {
      const list = document.getElementById('local-offline-list');
      const summary = document.getElementById('local-offline-summary');
      const escapeHtml = (value) => String(value).replace(/[&<>'"]/g, char => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', "'": '&#39;', '"': '&quot;'}[char]));
      async function renderLocalQueue() {
        if (!window.WarehouseOffline) return;
        const items = await window.WarehouseOffline.readAll();
        const visible = items.filter(item => item.status !== 'synced');
        summary.textContent = visible.length ? `${visible.length} 条需要处理` : '本机没有待同步记录';
        if (!visible.length) {
          list.innerHTML = '<div class="empty-state">本机没有待同步记录</div>';
          return;
        }
        list.innerHTML = visible.map(item => `<article class="compact-record-row"><div><strong>${escapeHtml(item.title || '离线记录')}</strong><div class="queue-meta">${escapeHtml(new Date(item.createdAt).toLocaleString())} · ${escapeHtml(item.lastError || '等待联网同步')}</div></div><div class="page-actions"><button class="button button-secondary" data-retry="${item.id}" type="button">重新同步</button><button class="button button-danger" data-remove="${item.id}" type="button">从本机清除</button></div></article>`).join('');
      }
      function init() {
        list.addEventListener('click', async event => {
          const retry = event.target.closest('[data-retry]');
          const remove = event.target.closest('[data-remove]');
          try {
            if (retry) await window.WarehouseOffline.retryItem(Number(retry.dataset.retry));
            if (remove && confirm('仅清除本机记录，不会撤销服务器已接收的数据。确认清除吗？')) await window.WarehouseOffline.removeItem(Number(remove.dataset.remove));
          } catch (error) {
            window.alert(error.message);
          }
          await renderLocalQueue();
        });
        window.addEventListener('warehouse-offline-updated', renderLocalQueue);
        renderLocalQueue().catch(error => { list.innerHTML = `<div class="field-error">${escapeHtml(error.message)}</div>`; });
      }
      if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init);
      else init();
    })();
