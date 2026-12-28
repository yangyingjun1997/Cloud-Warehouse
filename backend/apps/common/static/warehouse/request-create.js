(() => {
      const requestForm = document.getElementById('request-form');
      const searchForm = document.getElementById('candidate-search-form');
      const type = document.getElementById('request_type');
      const searchType = document.getElementById('search-request-type');
      const selectedItems = document.getElementById('selected-items');
      const empty = document.getElementById('selection-empty');
      const count = document.getElementById('selected-count');
      const warning = document.getElementById('selection-warning');
      const queryInput = document.getElementById('item-query');
      const scanMessage = document.getElementById('scan-message');
      const scanPanel = document.getElementById('continuous-scan-panel');
      const scanVideo = document.getElementById('scan-video');
      const cameraStatus = document.getElementById('camera-scan-status');
      const torchButton = document.getElementById('scan-torch');
      const scanResults = WarehouseScanner.createSessionResults({
        list: document.getElementById('scan-result-list'),
        counter: document.getElementById('scan-result-count'),
        empty: document.getElementById('scan-result-empty'),
      });
      let scannerController = null;
      let facingMode = 'environment';
      let torchEnabled = false;
      let lastScannedValue = '';
      let lastScannedAt = 0;
      let scanQueue = Promise.resolve();
      const typeLabels = {borrow: '借用', return: '归还', issue: '领用'};
      const allowed = (element) => (element.dataset.allowedTypes || '').split(',').filter(Boolean);
      const selectedRows = () => [...selectedItems.querySelectorAll('.selected-line')];
      const exists = (kind, id) => selectedRows().some((row) => row.dataset.kind === kind && row.dataset.id === id);

      function refresh() {
        const currentType = type.value;
        searchType.value = currentType;
        document.querySelectorAll('[data-types]').forEach((field) => {
          const visible = field.dataset.types.split(',').includes(currentType);
          field.hidden = !visible;
          field.querySelectorAll('input, select, textarea').forEach((input) => {
            input.disabled = !visible;
            input.required = visible && (field.dataset.requiredTypes || '').split(',').includes(currentType);
          });
        });
        document.querySelectorAll('.candidate-add').forEach((button) => {
          const incompatible = !allowed(button).includes(currentType);
          button.classList.toggle('incompatible', incompatible);
          button.disabled = incompatible || exists(button.dataset.kind, button.dataset.id);
        });
        let hasInvalid = false;
        selectedRows().forEach((row) => {
          const invalid = !allowed(row).includes(currentType);
          row.classList.toggle('invalid', invalid);
          const statusLabel = row.dataset.statusLabel || '当前状态未知';
          const eligibility = row.querySelector('.selected-eligibility');
          if (eligibility) eligibility.textContent = invalid
            ? `当前状态：${statusLabel} · 不能办理${typeLabels[currentType] || '当前申请'}`
            : `当前状态：${statusLabel} · 可办理${typeLabels[currentType] || '当前申请'}`;
          hasInvalid ||= invalid;
        });
        const total = selectedRows().length;
        empty.hidden = total > 0;
        count.textContent = `${total} 项`;
        warning.hidden = !hasInvalid;
        // 原因字段随类型换标题：报修写的是故障现象，归还是归还说明。
        const reasonLabels = {
          return: '归还说明',
          repair: '故障描述（现象、报错、发生时间）',
        };
        document.querySelector('[data-reason-label]').textContent =
          reasonLabels[currentType] || '申请原因';
        // 报修不需要归还日期与项目信息，顺手把快捷原因换成故障类短语
        const reasonInputEl = document.getElementById('reason');
        if (reasonInputEl && currentType === 'repair') {
          reasonInputEl.placeholder = '例如：开机无反应、屏幕闪烁、无法联网、异响';
        } else if (reasonInputEl) {
          reasonInputEl.placeholder = '选择上方快捷原因，或直接填写';
        }
      }

      function addItem(button) {
        const itemId = String(button.dataset.id || '');
        if (!itemId || exists(button.dataset.kind, itemId)) return false;
        const row = document.createElement('div');
        row.className = 'selected-line';
        row.dataset.kind = button.dataset.kind;
        row.dataset.id = itemId;
        row.dataset.statusLabel = button.dataset.statusLabel || '当前状态未知';
        row.dataset.allowedTypes = button.dataset.allowedTypes;
        const hidden = document.createElement('input');
        hidden.type = 'hidden';
        hidden.name = {asset: 'asset_ids', stock: 'stock_item_ids', unit: 'unit_ids'}[button.dataset.kind] || 'asset_ids';
        hidden.value = itemId;
        hidden.setAttribute('value', itemId);
        const info = document.createElement('span');
        const name = document.createElement('strong');
        name.textContent = button.dataset.name;
        const meta = document.createElement('small');
        meta.textContent = `${button.dataset.code} · ${button.dataset.meta}${button.dataset.kind === 'asset' ? ' · 单件资产固定 1 件' : ''}${button.dataset.kind === 'unit' ? ' · 整台办理' : ''}`;
        const eligibility = document.createElement('small');
        eligibility.className = 'selected-eligibility';
        info.append(name, meta, eligibility);
        const side = document.createElement('span');
        side.className = 'selected-line-side';
        if (button.dataset.kind === 'asset' || button.dataset.kind === 'unit') {
          const fixed = document.createElement('span');
          fixed.className = 'tag neutral';
          fixed.textContent = button.dataset.kind === 'unit' ? '整台' : '1 件';
          side.append(fixed);
        } else {
          const label = document.createElement('label');
          label.append('数量 ');
          const quantity = document.createElement('input');
          quantity.className = 'selected-quantity';
          quantity.name = `stock_quantity_${button.dataset.id}`;
          quantity.type = 'number';
          quantity.min = '1';
          quantity.value = '1';
          quantity.required = true;
          label.append(quantity, ` ${button.dataset.unit}`);
          side.append(label);
        }
        const remove = document.createElement('button');
        remove.type = 'button';
        remove.className = 'remove-selected';
        remove.setAttribute('aria-label', `移除 ${button.dataset.name}`);
        remove.textContent = '×';
        side.append(remove);
        row.append(hidden, info, side);
        selectedItems.insertBefore(row, empty);
        refresh();
        return true;
      }

      function addPayload(item) {
        const source = document.createElement('button');
        source.dataset.kind = item.kind;
        source.dataset.id = item.id;
        source.dataset.name = item.name;
        source.dataset.code = item.code;
        source.dataset.unit = item.unit || '件';
        source.dataset.meta = item.meta;
        source.dataset.statusLabel = item.status_label || '当前状态未知';
        source.dataset.allowedTypes = item.allowed_types;
        return addItem(source);
      }

      async function scanAndAdd(value, quietFailure = false) {
        const normalized = value.trim();
        if (!normalized) return {state: 'error', message: '请输入扫码内容。'};
        scanMessage.textContent = '正在识别...';
        // URL 由 data 属性传入（2026-12-02 抽取 JS 时改造）
        const _scanForm = document.getElementById('candidate-search-form');
        const _scanUrl = (_scanForm && _scanForm.dataset.scanUrl) || '/requests/candidates/scan/';
        const url = new URL(_scanUrl, window.location.origin);
        url.searchParams.set('value', normalized);
        url.searchParams.set('request_type', type.value);
        try {
          const response = await fetch(url, {headers: {'Accept': 'application/json'}});
          const result = await response.json();
          if (response.status === 409 && result.item) {
            const added = addPayload(result.item);
            const state = added ? 'invalid' : 'existing';
            const message = added ? result.message : `已在清单中；${result.message}`;
            scanMessage.textContent = added
              ? `已加入待修正：${result.item.name}。${result.message}`
              : `${result.item.name} 已在清单中。${result.message}`;
            return {state, item: result.item, message};
          }
          if (!response.ok || !result.ok) throw new Error(result.message || '扫码内容无法加入。');
          const added = addPayload(result.item);
          const state = added ? 'added' : 'existing';
          const message = added ? '已加入申请清单' : '已在申请清单中';
          scanMessage.textContent = added ? `已加入：${result.item.name}` : `${result.item.name} 已在清单中`;
          return {state, item: result.item, message};
        } catch (error) {
          if (!quietFailure) scanMessage.textContent = error.message;
          return {state: 'error', message: error.message};
        }
      }

      function enqueueScan(value, quietFailure = false) {
        const captured = String(value || '').trim();
        if (!captured) return Promise.resolve({state: 'error', message: '请输入扫码内容。'});
        const task = scanQueue.then(() => scanAndAdd(captured, quietFailure));
        scanQueue = task.catch(() => null);
        return task;
      }

      function stopScan(showSummary = false) {
        if (scannerController) scannerController.stop();
        scannerController = null;
        torchEnabled = false;
        torchButton.hidden = true;
        torchButton.textContent = '开启手电筒';
        scanPanel.hidden = true;
        if (showSummary) {
          const addedCount = scanResults.getAddedCount();
          scanMessage.textContent = addedCount
            ? `扫码已停止，本次已加入 ${addedCount} 项，已保存在下方“已选物品”中。`
            : '扫码已停止，本次没有新增物品。';
          if (addedCount) window.requestAnimationFrame(() => selectedItems.scrollIntoView({behavior: 'smooth', block: 'center'}));
        }
      }

      async function startScan(resetResults = false) {
        stopScan(false);
        if (resetResults) scanResults.reset();
        try {
          scanPanel.hidden = false;
          cameraStatus.textContent = '正在启动摄像头';
          scannerController = await WarehouseScanner.start({
            video: scanVideo,
            facingMode,
            onStatus: (message) => { cameraStatus.textContent = message; },
            onResult: async (value) => {
              const now = Date.now();
              if (value === lastScannedValue && now - lastScannedAt <= 1500) return;
              lastScannedValue = value;
              lastScannedAt = now;
              const outcome = await enqueueScan(value);
              scanResults.record(value, outcome);
              if (outcome.state === 'added') await WarehouseScanner.feedback();
              cameraStatus.textContent = outcome.state === 'added'
                ? `已加入：${outcome.item.name}`
                : outcome.state === 'invalid' ? `已加入待修正：${outcome.item.name}`
                  : outcome.state === 'existing' ? `已存在：${outcome.item.name}` : `未加入：${value}`;
            },
          });
          torchButton.hidden = !scannerController.torchSupported;
        } catch (error) {
          stopScan(false);
          scanMessage.textContent = WarehouseScanner.readableError(error);
        }
      }

      document.querySelectorAll('.candidate-add').forEach((button) => button.addEventListener('click', () => addItem(button)));
      selectedItems.addEventListener('click', (event) => {
        const remove = event.target.closest('.remove-selected');
        if (!remove) return;
        remove.closest('.selected-line').remove();
        refresh();
      });
      type.addEventListener('change', refresh);

      // ── 用途开关：日常只显示基础字段，项目/客户才展开客户与项目信息 ──
      const scopeRadios = document.querySelectorAll('input[name="usage_scope"]');
      const projectFields = document.querySelectorAll('.usage-project-field');
      const syncScope = () => {
        const picked = document.querySelector('input[name="usage_scope"]:checked');
        const isProject = picked?.value === 'project';
        projectFields.forEach((field) => {
          field.hidden = !isProject;
          // 隐藏时禁用，避免把上次填的项目信息带进日常单
          field.querySelectorAll('input, select, textarea').forEach((input) => {
            input.disabled = !isProject;
          });
        });
      };
      scopeRadios.forEach((radio) => radio.addEventListener('change', syncScope));
      syncScope();

      // 选择客户资料后自动把客户名带进「接收人单位」，避免两处重复填同一单位名
      const customerSelectEl = document.getElementById('customer_ref');
      const companyInputEl = document.getElementById('recipient_company');
      if (customerSelectEl && companyInputEl) {
        customerSelectEl.addEventListener('change', () => {
          const picked = customerSelectEl.selectedOptions[0];
          const name = picked?.dataset?.name || '';
          if (name) companyInputEl.value = name;
        });
      }

      // ── 预计归还日期快捷按钮 ──
      const returnDateInput = document.getElementById('expected_return_date');
      const appDateInput = document.getElementById('application_date');
      document.querySelectorAll('.date-quick').forEach((button) => {
        button.addEventListener('click', () => {
          if (!returnDateInput) return;
          const base = appDateInput?.value ? new Date(appDateInput.value) : new Date();
          base.setDate(base.getDate() + Number(button.dataset.days || 7));
          const pad = (n) => String(n).padStart(2, '0');
          returnDateInput.value = `${base.getFullYear()}-${pad(base.getMonth() + 1)}-${pad(base.getDate())}`;
        });
      });

      // ── 申请原因快捷选项：点击填入，再次点击清空 ──
      const reasonInput = document.getElementById('reason');
      document.querySelectorAll('.reason-quick').forEach((button) => {
        button.addEventListener('click', () => {
          if (!reasonInput) return;
          const value = button.dataset.reason || '';
          if (reasonInput.value.trim() === value) {
            reasonInput.value = '';
            button.classList.remove('is-picked');
          } else {
            reasonInput.value = value;
            document.querySelectorAll('.reason-quick').forEach((b) => b.classList.remove('is-picked'));
            button.classList.add('is-picked');
          }
        });
      });
      queryInput.addEventListener('keydown', async (event) => {
        if (event.key !== 'Enter' && event.key !== 'Tab') return;
        if (event.key === 'Tab' && !queryInput.value.trim()) return;
        event.preventDefault();
        const scannedValue = queryInput.value;
        queryInput.value = '';
        const hidScanAt = Number(queryInput.dataset.hidScanAt || 0);
        if (hidScanAt && Date.now() - hidScanAt < 500) queryInput.blur();
        const exactMatch = await enqueueScan(scannedValue, true);
        if (exactMatch.state === 'added') await WarehouseScanner.feedback();
        if (exactMatch.state === 'error') {
          queryInput.value = scannedValue;
          searchForm.requestSubmit(document.getElementById('item-search'));
        }
      });
      queryInput.addEventListener('warehouse:hid-scan', async (event) => {
        const scannedValue = String(event.detail?.value || '').trim();
        queryInput.value = '';
        queryInput.blur();
        const outcome = await enqueueScan(scannedValue);
        if (outcome.state === 'added') await WarehouseScanner.feedback();
      });
      document.getElementById('scan-start').addEventListener('click', () => startScan(true));
      document.getElementById('scan-stop').addEventListener('click', () => stopScan(true));
      document.getElementById('scan-switch').addEventListener('click', async () => {
        facingMode = facingMode === 'environment' ? 'user' : 'environment';
        await startScan(false);
      });
      torchButton.addEventListener('click', async () => {
        try {
          torchEnabled = !torchEnabled;
          await scannerController.setTorch(torchEnabled);
          torchButton.textContent = torchEnabled ? '关闭手电筒' : '开启手电筒';
        } catch (error) {
          torchEnabled = false;
          scanMessage.textContent = WarehouseScanner.readableError(error);
        }
      });
      searchForm.addEventListener('submit', () => {
        searchForm.querySelectorAll('.preserved-selection').forEach((input) => input.remove());
        selectedRows().forEach((row) => {
          row.querySelectorAll('input').forEach((source) => {
            const input = document.createElement('input');
            input.type = 'hidden';
            input.name = source.name;
            input.value = source.value;
            input.className = 'preserved-selection';
            searchForm.append(input);
          });
        });
      });
      requestForm.addEventListener('submit', (event) => {
        refresh();
        const action = event.submitter?.value || 'submit';
        if (action === 'submit' && (!selectedRows().length || selectedRows().some((row) => row.classList.contains('invalid')))) {
          event.preventDefault();
          warning.hidden = false;
        }
      });
      window.addEventListener('pagehide', () => stopScan(false));
      refresh();
    })();
