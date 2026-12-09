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
       * 点「更多」时进入「选子项」模式：清空所有已选高亮。
       *
       * 2026-12-09 用户实测反馈：
       *   先点「借出」再点「更多」，两个卡片都会亮 —— 歧义。
       * 原因：点「更多」只切换面板显示，没有调用 paint()，
       *       旧的 is-active 残留在「借出」上。
       *
       * 处理：把 select 置空 + 清掉所有高亮 + 「当前选择」显示未选择，
       *       让用户明确「现在请从下面选一个具体处置」。
       *       注意：不隐藏面板，也不改 request_type 的最终值 ——
       *       用户点具体子项时会通过 choose() 正常赋值。
       */
      function enterMoreMode() {
        scenes.forEach((btn) => {
          if (btn.dataset.type === '__more__') return;
          btn.classList.remove('is-active');
          btn.setAttribute('aria-pressed', 'false');
        });
        subs.forEach((btn) => {
          btn.classList.remove('is-active');
          btn.setAttribute('aria-pressed', 'false');
        });
        if (current) current.textContent = '未选择（请从下方选择处置方式）';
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
            // 展开时进入选子项模式，避免与其他已选类型同时高亮
            if (willExpand) enterMoreMode();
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
