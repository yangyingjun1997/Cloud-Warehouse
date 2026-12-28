(() => {
      // 场景按钮与原生 select 双向同步（2026-12-01）。
      // 与「快速出入库」同一套交互，样式在 app.css 的 type-scene 区块。
      const select = document.getElementById('request_type');
      if (!select) return;

      const scenes = [...document.querySelectorAll('.type-scene[data-type]')];
      const subs = [...document.querySelectorAll('.type-sub[data-type]')];
      const subPanel = document.querySelector('.type-scene-sub');
      const current = document.querySelector('[data-type-current]');

      // 价值标签，用于「当前选择」提示
      const labels = {};
      [...select.options].forEach((o) => { labels[o.value] = o.textContent.trim(); });

      // 哪些值属于「更多」的子集
      const subValues = new Set(subs.map((b) => b.dataset.type));

      function paint(value) {
        scenes.forEach((btn) => {
          const type = btn.dataset.type;
          let active;
          if (type === '__more__') {
            // 选中二级类型时，「更多」也应高亮（你在它的子集里）
            active = subValues.has(value);
          } else {
            active = type === value;
          }
          btn.classList.toggle('is-active', active);
          btn.setAttribute('aria-pressed', active ? 'true' : 'false');
        });

        subs.forEach((btn) => {
          const active = btn.dataset.type === value;
          btn.classList.toggle('is-active', active);
          btn.setAttribute('aria-pressed', active ? 'true' : 'false');
        });

        // 选中二级类型时自动展开「更多」面板，否则用户看不到高亮在哪
        if (subPanel && subValues.has(value)) {
          subPanel.hidden = false;
        }

        if (current) {
          current.textContent = labels[value] || value || '未选择';
        }
      }

      /**
       * 点「更多」时：展开子面板，并让「更多」自身成为唯一高亮。
       *
       * 2026-12-09 用户要求（第二次修订）：
       *   不要花里胡哨，四个卡片的行为必须一致 ——
       *   谁被点，谁亮，其他全灭。
       *
       * 之前两个 bug：
       *   1. 点「更多」只切面板显示，没有把「更多」本身设为 is-active，
       *      旧的「借用」高亮还留着 → 两个同时亮。
       *   2. CSS 里给 [aria-expanded="true"] 加过边框/背景，
       *      aria-expanded 展开后恒为 true → 「更多」永久亮无法熄灭。
       *      （CSS 已回退）
       *
       * 现在：paint('__more__') 让「更多」拿到 is-active，
       *       其他三张卡片因为 type !== '__more__' 自动熄灭。
       */
      function paintMoreActive() {
        scenes.forEach((btn) => {
          const active = btn.dataset.type === '__more__';
          btn.classList.toggle('is-active', active);
          btn.setAttribute('aria-pressed', active ? 'true' : 'false');
        });
        subs.forEach((btn) => {
          btn.classList.remove('is-active');
          btn.setAttribute('aria-pressed', 'false');
        });
        if (current) current.textContent = '请从下方选择处置方式';
      }

      function choose(value) {
        if (!value) return;
        select.value = value;
        select.dispatchEvent(new Event('change', { bubbles: true }));
        paint(value);
      }

      scenes.forEach((btn) => {
        btn.addEventListener('click', () => {
          const type = btn.dataset.type;
          if (type === '__more__') {
            if (!subPanel) return;
            const willExpand = subPanel.hidden;
            subPanel.hidden = !willExpand;
            btn.setAttribute('aria-expanded', String(willExpand));
            if (willExpand) {
              // 展开：只点亮「更多」，其他三张卡片熄灭
              paintMoreActive();
            }
            return;
          }
          choose(type);
        });
      });

      subs.forEach((btn) => {
        btn.addEventListener('click', () => choose(btn.dataset.type));
      });

      select.addEventListener('change', () => paint(select.value));

      // 首屏：如果 URL 带了 request_type（如快捷归还），
      // select 已被后端预选，这里同步高亮
      paint(select.value);
    })();
