(() => {
      const requestForm = document.getElementById('request-form');
      const searchForm = document.getElementById('candidate-search-form');
      const type = document.getElementById('request_type');
      const searchType = document.getElementById('search-request-type');
      const selectedItems = document.getElementById('selected-items');
      const empty = document.getElementById('selection-empty');

      // 接收人二选一：勾选「不在系统内」才显示手工姓名输入框，
      // 否则用下拉框里的账号（与新建申请表单逻辑一致）。
      //
      // 注意：显示/隐藏统一由下方 refresh() 负责，这里只保留元素引用。
      // 以前这里另写了一份 nameField.hidden 控制，会被 refresh() 覆盖，
      // 表现为「选了物品后姓名框又冒出来」。
      const externalBox = document.getElementById('recipient_external');
      const nameField = document.getElementById('recipient-name-field');
      const nameInput = document.getElementById('recipient_name');
      const recipientSelect = document.getElementById('recipient_select');
      const count = document.getElementById('selected-count');
      const warning = document.getElementById('selection-warning');
      const queryInput = document.getElementById('item-query');
      // ── 出入库类型场景按钮（2026-12-01）──────────────────────────────
// 主按钮借用/归还/领用直接映射 request_type；「更多」展开二级。
// 真实提交仍走 #request_type 这个 <select>，此处只同步值与高亮，
// 不改变后端与原有 data-types 条件显示逻辑。
(() => {
  const nativeSelect = document.getElementById('request_type');
  if (!nativeSelect) return;

  const sceneButtons = [...document.querySelectorAll('.type-scene')];
  const subButtons = [...document.querySelectorAll('.type-sub')];
  const subPanel = document.querySelector('.type-scene-sub');
  const currentLabel = document.querySelector('[data-type-current]');
  const PRIMARY = new Set(['borrow', 'return', 'issue']);
  const SUB_TYPES = new Set(['scrap', 'sale', 'return_to_vendor',
                             'transfer', 'repair', 'damage']);

  function labelOf(value) {
    const option = [...nativeSelect.options].find(o => o.value === value);
    return option ? option.textContent.trim() : (value || '未选择');
  }

  function paint(value) {
    sceneButtons.forEach(btn => {
      const type = btn.dataset.type;
      const active = PRIMARY.has(type) && type === value;
      btn.classList.toggle('is-active', active);
      btn.setAttribute('aria-pressed', active ? 'true' : 'false');
    });
    const isSub = SUB_TYPES.has(value);
    const moreBtn = sceneButtons.find(b => b.dataset.type === '__more__');
    if (moreBtn) {
      moreBtn.classList.toggle('is-active', isSub);
      moreBtn.setAttribute('aria-pressed', isSub ? 'true' : 'false');
    }
    if (subPanel) subPanel.hidden = !isSub;
    subButtons.forEach(btn => {
      const active = btn.dataset.type === value;
      btn.classList.toggle('is-active', active);
      btn.setAttribute('aria-pressed', active ? 'true' : 'false');
    });
    if (currentLabel) currentLabel.textContent = labelOf(value);
  }

  function apply(value) {
    if (!value) return;
    if (nativeSelect.value !== value) {
      nativeSelect.value = value;
      nativeSelect.dispatchEvent(new Event('change', {bubbles: true}));
    }
    paint(value);
  }

  sceneButtons.forEach(btn => {
    btn.addEventListener('click', () => {
      const type = btn.dataset.type;
      if (type === '__more__') {
        if (subPanel) {
          const expand = subPanel.hidden;
          subPanel.hidden = !expand;
          btn.setAttribute('aria-pressed', expand ? 'true' : 'false');
        }
        return;
      }
      apply(type);
    });
  });

  subButtons.forEach(btn => {
    btn.addEventListener('click', () => apply(btn.dataset.type));
  });

  paint(nativeSelect.value);
  nativeSelect.addEventListener('change', () => paint(nativeSelect.value));
})();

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
      const typeLabels = {borrow: '借用', return: '归还', issue: '领用', transfer: '调拨', repair: '维修', damage: '报损', sale: '出售', return_to_vendor: '退货给供应商', scrap: '报废'};
      const targetWarehouse = document.getElementById('target_warehouse');
      const targetLocation = document.getElementById('target_location');
      const allowed = (element) => (element.dataset.allowedTypes || '').split(',').filter(Boolean);
      const selectedRows = () => [...selectedItems.querySelectorAll('.selected-line')];
      const exists = (kind, id) => selectedRows().some((row) => row.dataset.kind === kind && row.dataset.id === id);

      function filterLocations() {
        const warehouseId = targetWarehouse.value;
        [...targetLocation.options].forEach((option) => {
          if (!option.value) return;
          option.hidden = Boolean(warehouseId) && option.dataset.warehouse !== warehouseId;
          option.disabled = Boolean(warehouseId) && option.dataset.warehouse !== warehouseId;
        });
        if (targetLocation.selectedOptions[0]?.disabled) targetLocation.value = '';
      }

      function refresh() {
        const currentType = type.value;
        searchType.value = currentType;
        // 与新建申请同样的坑：手工姓名框同时带 data-types，通用可见性逻辑
        // 会把它无条件放出来，导致「下拉框 + 姓名框」两个接收人域同时可见。
        // 这里让通用逻辑尊重「接收人不在系统内」勾选。
        const wantsExternalRecipient = Boolean(externalBox && externalBox.checked);
        document.querySelectorAll('[data-types]').forEach((field) => {
          let visible = field.dataset.types.split(',').includes(currentType);
          if (field === nameField) visible = visible && wantsExternalRecipient;
          field.hidden = !visible;
          field.querySelectorAll('input, select, textarea').forEach((input) => {
            input.disabled = !visible;
            input.required = visible && (field.dataset.requiredTypes || '').split(',').includes(currentType);
          });
        });
        // 下拉框与姓名框互斥：外部接收人时禁用下拉，否则禁用姓名框
        if (recipientSelect) {
          recipientSelect.disabled = wantsExternalRecipient;
          recipientSelect.required = !wantsExternalRecipient;
        }
        if (nameInput) {
          nameInput.required = wantsExternalRecipient;
          if (!wantsExternalRecipient) nameInput.value = '';
        }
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
            ? `当前状态：${statusLabel} · 不能办理${typeLabels[currentType] || '当前操作'}`
            : `当前状态：${statusLabel} · 可办理${typeLabels[currentType] || '当前操作'}`;
          hasInvalid ||= invalid;
        });
        const total = selectedRows().length;
        empty.hidden = total > 0;
        count.textContent = `${total} 项`;
        warning.hidden = !hasInvalid;
        const labels = {return: '归还说明', transfer: '调拨原因', repair: '维修原因', damage: '报损原因', sale: '出售说明', return_to_vendor: '退货原因', scrap: '报废原因'};
        document.querySelector('[data-reason-label]').textContent = labels[currentType] || '处理原因';
        filterLocations();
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
        meta.textContent = `${button.dataset.code} · ${button.dataset.meta}`;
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
        url.searchParams.set('quick', '1');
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
          const message = added ? '已加入待处理清单' : '已在待处理清单中';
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
            ? `扫码已停止，本次已加入 ${addedCount} 项，已保存在下方“待处理物品”中。`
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
              // 去重窗口从 1500ms 放宽到 3000ms：摄像头保持在同一个码上时会持续解码，
              // 窗口太短会导致同一件物品被反复处理并刷屏。
              if (value === lastScannedValue && now - lastScannedAt <= 3000) return;
              lastScannedValue = value;
              lastScannedAt = now;
              const outcome = await enqueueScan(value);
              scanResults.record(value, outcome);
              if (outcome.state === 'added') await WarehouseScanner.feedback();
              cameraStatus.textContent = outcome.state === 'added'
                ? `已加入：${outcome.item.name}，请移开换下一个`
                : outcome.state === 'invalid' ? `已加入待修正：${outcome.item.name}，请移开换下一个`
                  : outcome.state === 'existing' ? `已在清单中：${outcome.item.name}` : `未识别：${value}`;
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
      // 「接收人不在系统内」勾选变化统一走 refresh()，
      // 保证姓名框与下拉框的显示/禁用只由一处逻辑决定。
      if (externalBox) externalBox.addEventListener('change', refresh);

      // ── 用途开关：日常只留基础字段，项目/客户才展开客户与项目信息 ──
      //
      // 额外的类型约束（2026-11-20 按业务语义修正）：
      //   出售 → 必须挂客户，用途强制为「项目/客户」并锁定，避免用户选「日常」
      //          导致客户字段被禁用、customer_ref 永远关联不上。
      //   归还 / 调拨 → 设备回仓或换仓，没有「接收人」，整个接收人区块隐藏。
      //   维修 / 报损 / 报废 / 退供应商 → 设备不再交给人，同样隐藏接收人。
      const scopeRadios = document.querySelectorAll('input[name="usage_scope"]');
      const projectFields = document.querySelectorAll('.usage-project-field');
      const scopeWrap = document.querySelector('.usage-scope-row');

      // 这些类型不把设备交给某个人，接收人区块应整体隐藏
      const NO_RECIPIENT_TYPES = new Set([
        'return', 'transfer', 'repair', 'damage', 'scrap', 'return_to_vendor',
      ]);

      const syncScope = () => {
        const currentType = type.value;
        const mustBeProject = currentType === 'sale';

        // 出售：用途必然挂客户，整块「日常使用 / 项目·客户」选择没有意义，
        // 直接隐藏并强制置为 project。早期只禁用「日常」单选，区块仍显示，
        // 用户会疑惑「出售为什么还要选日常」。
        if (mustBeProject) {
          const projectRadio = document.querySelector('input[name="usage_scope"][value="project"]');
          if (projectRadio) projectRadio.checked = true;
        }
        const scopeField = scopeWrap?.closest('.form-field');
        if (scopeField) scopeField.hidden = mustBeProject;
        scopeRadios.forEach((radio) => {
          radio.disabled = mustBeProject;
        });

        const isProject = mustBeProject
          || document.querySelector('input[name="usage_scope"]:checked')?.value === 'project';
        projectFields.forEach((field) => {
          // 接收人单位已改为接收人区块成员，不再随项目字段一起隐藏
          if (field.contains(document.getElementById('recipient_company'))) return;
          field.hidden = !isProject;
          field.querySelectorAll('input, select, textarea').forEach((input) => {
            input.disabled = !isProject;
          });
        });

        // 出售时客户单位必填：优先从「客户资料」下拉自动带出，
        // 未选客户资料才让用户手工填未建档单位。
        const companyInput = document.getElementById('recipient_company');
        if (companyInput) {
          companyInput.required = false;  // 由后端统一校验，避免与客户下拉二选一冲突
          companyInput.placeholder = mustBeProject
            ? '选择客户资料后自动带出，或手工填写未建档客户'
            : '未建档时可手工填写';
        }

        // 回仓类与处置类不把设备交给个人：隐藏整个接收人区块，
        // 同时禁用其字段，避免把上一类型填过的内容带进本次提交。
        const hideRecipient = NO_RECIPIENT_TYPES.has(currentType);
        document.querySelectorAll('[data-recipient-block]').forEach((field) => {
          field.hidden = hideRecipient;
          field.querySelectorAll('input, select').forEach((input) => {
            if (input.type === 'checkbox') return;
            input.disabled = hideRecipient;
          });
        });
      };
      scopeRadios.forEach((radio) => radio.addEventListener('change', syncScope));
      // 类型变化时既要刷新字段可见性，也要重新套用场景约束
      type.addEventListener('change', syncScope);
      syncScope();

      // 选择客户资料后，自动把客户名带进「接收人单位」，
      // 避免用户在两处重复填写同一个单位名。
      const customerSelect = document.getElementById('customer_ref');
      const companyField = document.getElementById('recipient_company');
      if (customerSelect && companyField) {
        customerSelect.addEventListener('change', () => {
          const picked = customerSelect.selectedOptions[0];
          const name = picked?.dataset?.name || '';
          if (name) companyField.value = name;
        });
      }

      // ── 预计归还日期快捷按钮 ──
      const returnDateInput = document.getElementById('expected_return_date');
      const txDateInput = document.getElementById('transaction_date');
      document.querySelectorAll('.date-quick').forEach((button) => {
        button.addEventListener('click', () => {
          if (!returnDateInput) return;
          const base = txDateInput?.value ? new Date(txDateInput.value) : new Date();
          base.setDate(base.getDate() + Number(button.dataset.days || 7));
          const pad = (n) => String(n).padStart(2, '0');
          returnDateInput.value = `${base.getFullYear()}-${pad(base.getMonth() + 1)}-${pad(base.getDate())}`;
        });
      });

      // ── 处理原因快捷选项 ──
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
      targetWarehouse.addEventListener('change', filterLocations);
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
        if (!selectedRows().length || selectedRows().some((row) => row.classList.contains('invalid'))) {
          event.preventDefault();
          warning.hidden = false;
          return;
        }
        if (!window.confirm('确认立即执行这批出入库操作吗？')) event.preventDefault();
      });
      window.addEventListener('pagehide', () => stopScan(false));
      refresh();
    })();
