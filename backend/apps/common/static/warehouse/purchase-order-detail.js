document.querySelectorAll('input[data-is-asset="1"]').forEach(function (input) {
  input.addEventListener('input', function () {
    var lineId = input.dataset.line;
    var container = document.getElementById('profiles_' + lineId);
    var count = parseInt(input.value || '0', 10);
    container.innerHTML = '';
    if (!count || count < 1) return;
    var table = document.createElement('table');
    table.className = 'data-table';
    table.innerHTML = '<thead><tr><th>第几件</th><th>生产厂家 SN</th><th>资产编码</th><th>厂家条码</th><th>生产厂家</th><th>型号</th></tr></thead>';
    var tbody = document.createElement('tbody');
    for (var i = 1; i <= Math.min(count, 8); i++) {
      var tr = document.createElement('tr');
      tr.innerHTML = '<td>' + i + '</td>' +
        '<td><input name="profile_' + lineId + '_' + i + '_serial_number" placeholder="可选"></td>' +
        '<td><input name="profile_' + lineId + '_' + i + '_asset_code" placeholder="可选"></td>' +
        '<td><input name="profile_' + lineId + '_' + i + '_manufacturer_barcode" placeholder="可选"></td>' +
        '<td><input name="profile_' + lineId + '_' + i + '_manufacturer" placeholder="可选"></td>' +
        '<td><input name="profile_' + lineId + '_' + i + '_model" placeholder="可选"></td>';
      tbody.appendChild(tr);
    }
    if (count > 8) {
      var hint = document.createElement('tr');
      hint.innerHTML = '<td colspan="6" class="muted">超过 8 件时请使用「资产资料补录」Excel 批量补录。</td>';
      tbody.appendChild(hint);
    }
    table.appendChild(tbody);
    container.appendChild(table);
  });
});
