// 板式偏好保存（2026-12-02 从模板内联抽出）
//
// 为什么抽出来：
// 内联 <script nonce="..."> 的 nonce 每次请求都不同，
// 浏览器无法缓存；抽到静态文件后可以缓存。
// 原来嵌在 JS 里的 {% url %} 和 {{ csrf_token }} 改由 data-* 属性传入。

(() => {
  const root = document.getElementById('management-page-root');
  if (!root) return;
  const prefUrl = root.dataset.prefUrl || '';
  const csrfToken = root.dataset.csrfToken || '';


      const pageSizeSelect = document.getElementById('management-page-size-filter');
      if (!pageSizeSelect) return;
      // 切换每页条数时静默保存到用户偏好，下次进入本页自动沿用。
      pageSizeSelect.addEventListener('change', () => {
        const body = new URLSearchParams({ list_key: 'warehouse_management', page_size: pageSizeSelect.value });
        fetch(prefUrl, {
          method: 'POST',
          headers: { 'X-CSRFToken': csrfToken, 'Content-Type': 'application/x-www-form-urlencoded' },
          body,
          credentials: 'same-origin',
        }).catch(() => {});
      });
    })();

    (() => {
      const warehouse = document.getElementById('management-warehouse');
      const location = document.getElementById('management-location');
      if (!warehouse || !location) return;
      const filterLocations = () => {
        const selected = warehouse.value;
        [...location.options].forEach((option, index) => {
          if (index === 0) return;
          option.hidden = Boolean(selected && option.dataset.warehouse !== selected);
        });
        if (location.selectedOptions[0]?.hidden) location.value = '';
      };
      warehouse.addEventListener('change', filterLocations);
      filterLocations();
    })();

    // 表格高度按实际可用空间设定：从页面容器顶部到视口底部，
    // 这样无论顶栏、标签栏高度如何变化，表格都能吃满剩余空间。
    (() => {
      const fitTable = () => {
        const page = document.querySelector('.management-page');
        if (!page) return;
        const top = page.getBoundingClientRect().top + window.scrollY;
        page.style.height = Math.max(320, window.innerHeight - top - 18) + 'px';
      };
      fitTable();
      window.addEventListener('resize', fitTable);
    })();

    // ---------------------------------------------------------------
    // 整行点击进入详情
    // 点复选框、点表格内的链接/按钮时不跳转，否则勾选资产会误开详情页。
    // ---------------------------------------------------------------
    (() => {
      const isInteractive = (node) => node.closest(
        'input, a, button, select, textarea, label, .cell-select, .cell-action'
      );

      document.querySelectorAll('tr.row-clickable').forEach((row) => {
        const href = row.dataset.rowHref;
        if (!href) return;
        row.addEventListener('click', (event) => {
          // 有文字被选中时不跳转，避免用户拖选内容时误触发
          if (window.getSelection().toString()) return;
          if (isInteractive(event.target)) return;
          window.location.href = href;
        });
        // 键盘可达：整行可聚焦，回车进入详情
        row.tabIndex = 0;
        row.addEventListener('keydown', (event) => {
          if (event.key === 'Enter' && !isInteractive(event.target)) {
            window.location.href = href;
          }
        });
      });
    })();

    // ---------------------------------------------------------------
    // 打印按钮的即时反馈
    // 选中数量实时显示；没选任何资产时主按钮禁用，避免点了没反应的困惑。
    // ---------------------------------------------------------------
    (() => {
      const countEl = document.querySelector('[data-print-count]');
      const submitBtn = document.querySelector('[data-print-submit]');
      const checkboxes = Array.from(document.querySelectorAll('.asset-selector'));
      if (!checkboxes.length) return;

      const sync = () => {
        const n = checkboxes.filter((box) => box.checked).length;
        if (countEl) {
          countEl.textContent = n ? `已选 ${n} 项` : '勾选资产后可打印';
          countEl.classList.toggle('is-empty', n === 0);
        }
        if (submitBtn) submitBtn.disabled = n === 0;
      };

      checkboxes.forEach((box) => box.addEventListener('change', sync));
      // 表头全选也要同步
      const selectAll = document.querySelector('#asset-select-all');
      if (selectAll) selectAll.addEventListener('change', () => setTimeout(sync, 0));
      sync();
      window.addEventListener('pageshow', () => {
        if (!submitBtn) return;
        submitBtn.classList.remove('is-busy');
        submitBtn.innerHTML = '<span class="print-main-icon">&#128424;</span> 打印预览';
        sync();
      });

      // 提交后按钮进入"发送中"，给明确反馈
      const form = submitBtn ? submitBtn.closest('form') : null;
      if (form) {
        form.addEventListener('submit', (event) => {
          if (event.submitter && event.submitter.hasAttribute('data-print-submit')) {
            submitBtn.disabled = true;
            submitBtn.classList.add('is-busy');
            submitBtn.innerHTML = '<span class="print-main-icon">&#8987;</span> 正在打开预览…';
          }
        });
      }
    
})();
