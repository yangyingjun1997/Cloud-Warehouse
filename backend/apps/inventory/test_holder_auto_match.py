"""方案 B 专项测试：当前持有人自动判断。

覆盖：
  1. 填 username → 关联 current_holder
  2. 填中文姓名 → 关联 current_holder
  3. 填「姓名（账号）」混合格式 → 关联
  4. 填外部人员姓名 → 存 external_holder_name，current_holder 保持 NULL
  5. 空值 → 不关联
  6. 未匹配记录进 summary.unmatched_holders
  7. 导出时优先输出 username
"""

from io import BytesIO

from django.contrib.auth import get_user_model
from django.test import TestCase
from openpyxl import load_workbook

from .import_batch_services import create_import_batch
from .models import Asset, Category, ImportBatch, InventoryDomain, ItemType, Location, Warehouse
from .v2_import_services import HEADERS as ASSET_HEADERS
from .v3_import_services import (
    ASSET_SHEET_NAME, StockItem, build_inventory_v3_template,
    export_inventory_v3_workbook, parse_inventory_v3_workbook,
    validate_inventory_v3_records, apply_inventory_v3_import,
)

User = get_user_model()


class HolderAutoMatchTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_superuser('holder-admin', '', 'password123')
        # 被测用户：有 username 和中文姓名
        self.zhang = User.objects.create_user(
            username='zhangwei', password='password123',
            first_name='张伟', last_name='',
        )
        self.category = Category.objects.create(name='持有人测试分类', code='HD-CAT')
        self.asset_type = ItemType.objects.create(
            name='持有人测试资产', code='HD-ASSET', category=self.category,
            is_serialized=True, unit='台',
        )
        self.warehouse = Warehouse.objects.create(name='持有人测试仓', code='HD-WH')
        self.location = Location.objects.create(
            warehouse=self.warehouse, name='持有人测试库位', code='A-01',
        )
        InventoryDomain.objects.update_or_create(
            code='RND', defaults={
                'name': '研发资产',
                'code_scheme': InventoryDomain.CodeScheme.ADMIN_ASSIGNED,
                'is_active': True,
            },
        )

    def _content(self, asset_rows):
        from .v3_import_services import STOCK_SHEET_NAME
        workbook = load_workbook(build_inventory_v3_template())
        sheet = workbook[ASSET_SHEET_NAME]
        sheet.delete_rows(2, sheet.max_row - 1)
        # 耗材表也清空示例行，否则示例里的假编码会触发校验错误
        stock_sheet = workbook[STOCK_SHEET_NAME]
        if stock_sheet.max_row > 1:
            stock_sheet.delete_rows(2, stock_sheet.max_row - 1)
        for values in asset_rows:
            row = {header.rstrip('*'): '' for header in ASSET_HEADERS}
            row.update(values)
            sheet.append([row[header.rstrip('*')] for header in ASSET_HEADERS])
        out = BytesIO()
        workbook.save(out)
        return out.getvalue()

    def _row(self, **overrides):
        row = {
            '导入动作': '新增', '资产归属': 'RND', '编码方式': 'pending_admin',
            '资产名称': '持有人测试资产', '物品类型代码': self.asset_type.code,
            'SN状态': 'no_sn', '仓库代码': self.warehouse.code,
            '库位代码': self.location.code, '资产状态': '已借出',
        }
        row.update(overrides)
        return row

    def _import(self, asset_rows):
        content = self._content(asset_rows)
        records, issues, summary = parse_inventory_v3_workbook(content)
        issues.extend(validate_inventory_v3_records(records))
        summary = {
            **summary,
            'error_count': sum(i['severity'] == 'error' for i in issues),
            'warning_count': sum(i['severity'] == 'warning' for i in issues),
        }
        errors = [i for i in issues if i.get('severity') == 'error']
        self.assertFalse(errors, f'不应有阻断错误: {errors[:3]}')
        batch = create_import_batch(
            actor=self.admin, filename='holder-test.xlsx', content=content,
            mode=ImportBatch.Mode.INCREMENTAL, records=records,
            issues=issues, summary=summary,
        )
        apply_inventory_v3_import(
            actor=self.admin, batch=batch, records=records,
            warning_reason='测试确认',
        )
        return batch

    # ── 1. username 匹配 ──
    def test_username_matches_current_holder(self):
        batch = self._import([self._row(当前持有人='zhangwei')])
        asset = Asset.objects.get(name='持有人测试资产')
        self.assertEqual(asset.current_holder_id, self.zhang.id)
        self.assertEqual(asset.external_holder_name, '')

    # ── 2. 中文姓名匹配 ──
    def test_chinese_name_matches_current_holder(self):
        batch = self._import([self._row(当前持有人='张伟')])
        asset = Asset.objects.get(name='持有人测试资产')
        self.assertEqual(asset.current_holder_id, self.zhang.id)

    # ── 3. 混合格式「姓名（账号）」──
    def test_mixed_format_matches_current_holder(self):
        batch = self._import([self._row(当前持有人='张伟（zhangwei）')])
        asset = Asset.objects.get(name='持有人测试资产')
        self.assertEqual(asset.current_holder_id, self.zhang.id)

    # ── 4. 外部人员 → external_holder_name ──
    def test_external_name_falls_back_to_text_field(self):
        batch = self._import([self._row(当前持有人='张三丰（外部客户）')])
        asset = Asset.objects.get(name='持有人测试资产')
        self.assertIsNone(asset.current_holder_id)
        self.assertEqual(asset.external_holder_name, '张三丰（外部客户）')
        # summary 里应有未匹配记录
        batch.refresh_from_db()
        self.assertIn('张三丰（外部客户）', batch.summary.get('unmatched_holders', []))

    # ── 5. 空值 ──
    def test_empty_holder_stays_empty(self):
        batch = self._import([self._row(当前持有人='')])
        asset = Asset.objects.get(name='持有人测试资产')
        self.assertIsNone(asset.current_holder_id)
        self.assertEqual(asset.external_holder_name, '')

    # ── 6. 导出时优先输出 username ──
    def test_export_prefers_username(self):
        self._import([self._row(当前持有人='zhangwei')])
        asset = Asset.objects.get(name='持有人测试资产')
        self.assertEqual(asset.current_holder_id, self.zhang.id)

        workbook = load_workbook(export_inventory_v3_workbook())
        sheet = workbook[ASSET_SHEET_NAME]
        # 表头带 * 的必填标记，比较时去掉
        headers = [(c.value or '').rstrip('*') for c in sheet[1]]
        holder_col = headers.index('当前持有人') + 1
        name_col = headers.index('资产名称') + 1
        found = None
        for row_idx in range(2, sheet.max_row + 1):
            if sheet.cell(row=row_idx, column=name_col).value == '持有人测试资产':
                found = sheet.cell(row=row_idx, column=holder_col).value
                break
        self.assertEqual(found, 'zhangwei', '导出应输出 username 而非空值')

    # ── 7. 多个用户重名时的行为 ──
    def test_ambiguous_name_prefers_username_match(self):
        # 再建一个同中文名的用户
        User.objects.create_user(
            username='zhangwei2', password='password123',
            first_name='张伟', last_name='',
        )
        # 用 username 明确指定，应该匹配到 zhangwei 而非 zhangwei2
        self._import([self._row(当前持有人='zhangwei')])
        asset = Asset.objects.get(name='持有人测试资产')
        self.assertEqual(asset.current_holder_id, self.zhang.id)
