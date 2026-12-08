"""R16 修复回归：序列自愈 / 模板示例行跳过 / 通知去重。

对应缺陷（详见 ISSUES.md R16 条目）：
- R16-P1-01 资产编号序列计数器落后于实际数据时，新资产创建撞
  UNIQUE 约束，表现为「新增资产 500 错误」。
- R16-P1-02 模板自带的「示例：」行被当成真实数据：主表报一堆
  「类型/仓库不存在」，基础资料 sheet 被算成待创建资料，
  用户点「一键创建」会写入「示例客户有限公司」这类垃圾数据。
- R16-P1-03 预检有阻断时，视图提示后仍继续调用 apply_*，服务层
  再抛同一异常，页面弹出两条完全相同的错误。

每个缺陷都有正向用例和反向/约束用例。
"""

from io import BytesIO

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase
from openpyxl import load_workbook

from .basedata_import_services import parse_basedata_workbook, preview_basedata
from .code_services import allocate_asset_code, allocate_system_asset_code
from .models import Asset, AssetCodeSequence, Category, ItemType, Location, Warehouse
from .v2_import_services import HEADERS as ASSET_HEADERS
from .v2_import_services import is_example_row
from .v3_import_services import (
    ASSET_SHEET_NAME, STOCK_SHEET_NAME, build_inventory_v3_template,
    parse_inventory_v3_workbook, validate_inventory_v3_records,
)

User = get_user_model()


class SequenceSelfHealTests(TestCase):
    """R16-P1-01：序列计数器落后时应自动对齐，不撞 UNIQUE 约束。"""

    def setUp(self):
        self.admin = User.objects.create_superuser('seq-admin', '', 'password123')
        self.category = Category.objects.create(name='序列测试分类', code='SEQ-CAT')
        self.item_type = ItemType.objects.create(
            name='序列测试类型', code='SEQ-IT', category=self.category,
            is_serialized=True, unit='台',
        )
        self.warehouse = Warehouse.objects.create(name='序列测试仓', code='SEQ-WH')

    def _make_asset(self, system_asset_no):
        return Asset.objects.create(
            name='序列测试资产', item_type=self.item_type,
            warehouse=self.warehouse, system_asset_no=system_asset_no,
        )

    def _set_sequence(self, last_number, prefix='AST'):
        AssetCodeSequence.objects.update_or_create(
            scheme=AssetCodeSequence.Scheme.SYSTEM, prefix=prefix,
            defaults={'width': 8, 'last_number': last_number},
        )

    def test_sequence_behind_data_is_self_healed(self):
        """序列落后于实际最大编号时，新号必须跳过已占用的编号。"""
        self._make_asset('AST-00000007')
        self._make_asset('AST-00000009')
        self._set_sequence(0)   # 故意落后

        code = allocate_system_asset_code()

        self.assertEqual(code, 'AST-00000010')
        # 反复取号不会重复
        codes = {allocate_system_asset_code() for _ in range(5)}
        self.assertEqual(len(codes), 5)

    def test_sequence_ahead_is_not_rewound(self):
        """序列领先时不得回退（避免复用已发过的号）。"""
        self._make_asset('AST-00000003')
        self._set_sequence(50)

        self.assertEqual(allocate_system_asset_code(), 'AST-00000051')

    def test_no_assets_starts_from_one(self):
        self.assertEqual(allocate_system_asset_code(), 'AST-00000001')

    def test_market_prefix_self_heals_too(self):
        """market 前缀走同一套自愈逻辑。"""
        Asset.objects.create(
            name='SC 测试资产', item_type=self.item_type, warehouse=self.warehouse,
            asset_code='SC-TEST-0005', domain=None,
        )
        AssetCodeSequence.objects.update_or_create(
            scheme=AssetCodeSequence.Scheme.MARKET, prefix='SC-TEST',
            defaults={'width': 4, 'last_number': 0},
        )
        code = allocate_asset_code(
            scheme=AssetCodeSequence.Scheme.MARKET, prefix='SC-TEST', width=4,
        )
        self.assertEqual(code, 'SC-TEST-0006')


class ExampleRowSkipTests(TestCase):
    """R16-P1-02：模板示例行不得被当成真实数据。"""

    def setUp(self):
        self.admin = User.objects.create_superuser('ex-admin', '', 'password123')

    # ── 单元：识别函数 ──
    def test_is_example_row_detects_prefix(self):
        self.assertTrue(is_example_row(['A-001', '新增', '示例：既有 SC 资产']))
        self.assertTrue(is_example_row(['CUST-DEMO', '示例：客户有限公司']))
        # 只认「示例：」前缀；仅含「示例」二字的正式数据不得误判
        self.assertFalse(is_example_row(['示例客户有限公司']))

    def test_is_example_row_ignores_normal_rows(self):
        self.assertFalse(is_example_row(['A-001', '新增', '真实资产名称']))
        self.assertFalse(is_example_row(['', '']))  # 空行不算示例

    # ── 集成：V3 模板原样解析不产生数据 ──
    def test_pristine_template_yields_no_records(self):
        content = build_inventory_v3_template().getvalue()
        records, issues, summary = parse_inventory_v3_workbook(content)
        issues.extend(validate_inventory_v3_records(records))
        errors = [i for i in issues if i['severity'] == 'error']

        self.assertEqual(len(records['assets']), 0)
        self.assertEqual(len(records['stocks']), 0)
        self.assertGreater(summary['skipped_example_rows'], 0)
        # 示例行不再制造「类型/仓库不存在」的红字
        self.assertEqual(len(errors), 0, f'不应有阻断错误: {errors[:3]}')

    def test_pristine_template_basedata_has_no_missing(self):
        """基础资料预检不得把示例行算成待创建资料。"""
        content = build_inventory_v3_template().getvalue()
        preview = preview_basedata(parse_basedata_workbook(content))

        self.assertFalse(
            preview['has_missing'],
            f'示例行被误当成待创建资料: {preview["items"]}',
        )
        self.assertEqual(preview['total_missing'], 0)
        self.assertGreater(preview['skipped_example_rows'], 0)

    def test_real_row_is_not_skipped(self):
        """真实数据行必须正常解析（反向约束）。"""
        wb = load_workbook(BytesIO(build_inventory_v3_template().getvalue()))
        for name in [ASSET_SHEET_NAME, STOCK_SHEET_NAME]:
            ws = wb[name]
            if ws.max_row > 1:
                ws.delete_rows(2, ws.max_row - 1)

        row = {h.rstrip('*'): '' for h in ASSET_HEADERS}
        row.update({
            '导入动作': '新增', '资产归属': 'RND', '编码方式': 'pending_admin',
            '资产名称': '真实资产不跳过', '物品类型代码': 'ANY-TYPE',
            'SN状态': 'no_sn', '仓库代码': 'ANY-WH',
        })
        wb[ASSET_SHEET_NAME].append([row[h.rstrip('*')] for h in ASSET_HEADERS])
        out = BytesIO()
        wb.save(out)

        records, issues, summary = parse_inventory_v3_workbook(out.getvalue())
        self.assertEqual(len(records['assets']), 1)
        self.assertEqual(records['assets'][0]['name'], '真实资产不跳过')
        self.assertEqual(summary['skipped_example_rows'], 0)


class DuplicateMessageTests(TestCase):
    """R16-P1-03：预检有阻断时不得重复提示同一条错误。"""

    def setUp(self):
        self.admin = User.objects.create_superuser('msg-admin', '', 'password123')

    def test_blocking_import_shows_single_error(self):
        wb = load_workbook(BytesIO(build_inventory_v3_template().getvalue()))
        for name in wb.sheetnames:
            if name in (ASSET_SHEET_NAME, STOCK_SHEET_NAME):
                ws = wb[name]
                if ws.max_row > 1:
                    ws.delete_rows(2, ws.max_row - 1)
        row = {h.rstrip('*'): '' for h in ASSET_HEADERS}
        row.update({
            '导入动作': '新增', '资产归属': 'RND', '编码方式': 'pending_admin',
            '资产名称': '阻断测试资产', '物品类型代码': 'NO-SUCH-TYPE',
            'SN状态': 'no_sn', '仓库代码': 'NO-SUCH-WH',
        })
        wb[ASSET_SHEET_NAME].append([row[h.rstrip('*')] for h in ASSET_HEADERS])
        out = BytesIO()
        wb.save(out)

        client = Client()
        client.force_login(self.admin)
        upload = SimpleUploadedFile(
            'blocking.xlsx', out.getvalue(),
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        )
        response = client.post('/warehouse/import/', {
            'workbook': upload, 'mode': 'incremental', 'apply': '1',
            'impact_confirmation': '1', 'warning_confirmation': 'x',
        }, follow=True)

        body = response.content.decode('utf-8', errors='replace')
        self.assertEqual(body.count('预检存在阻断问题'), 1,
                         '阻断提示只应出现一次')

    def test_blocking_import_writes_nothing(self):
        """重复提示的根因是「只提示不停止」，这里同时守住「不写库」。"""
        before = Asset.objects.count()
        wb = load_workbook(BytesIO(build_inventory_v3_template().getvalue()))
        for name in wb.sheetnames:
            if name in (ASSET_SHEET_NAME, STOCK_SHEET_NAME):
                ws = wb[name]
                if ws.max_row > 1:
                    ws.delete_rows(2, ws.max_row - 1)
        row = {h.rstrip('*'): '' for h in ASSET_HEADERS}
        row.update({
            '导入动作': '新增', '资产归属': 'RND', '编码方式': 'pending_admin',
            '资产名称': '阻断不应入库', '物品类型代码': 'NO-SUCH-TYPE',
            'SN状态': 'no_sn', '仓库代码': 'NO-SUCH-WH',
        })
        wb[ASSET_SHEET_NAME].append([row[h.rstrip('*')] for h in ASSET_HEADERS])
        out = BytesIO()
        wb.save(out)

        client = Client()
        client.force_login(self.admin)
        upload = SimpleUploadedFile(
            'blocking2.xlsx', out.getvalue(),
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        )
        client.post('/warehouse/import/', {
            'workbook': upload, 'mode': 'incremental', 'apply': '1',
            'impact_confirmation': '1', 'warning_confirmation': 'x',
        }, follow=True)

        self.assertEqual(Asset.objects.count(), before)
        self.assertFalse(Asset.objects.filter(name='阻断不应入库').exists())
