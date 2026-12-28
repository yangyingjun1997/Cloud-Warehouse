"""V2 导入解析层的新规则测试：IP 型 SN、父资产列、向后兼容。"""

import io

from django.contrib.auth import get_user_model
from django.test import TestCase
from openpyxl import Workbook

from .models import (
    Asset, AssetCodeSequence, AssetTypeCode, ImportBatch, InventoryDomain,
    ProductModelCode, StockItem,
)
from .code_services import apply_asset_identity
from .v2_import_services import (
    HEADERS,
    OPTIONAL_HEADERS,
    SHEET_NAME,
    build_asset_v2_template,
    parse_asset_v2_workbook,
    validate_asset_v2_records,
)


def _workbook(rows, headers=None):
    """构造一个最小的 V2 导入工作簿。"""
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = SHEET_NAME
    used = headers or HEADERS
    sheet.append(used)
    for values in rows:
        base = {header: '' for header in used}
        base.update(values)
        sheet.append([base[header] for header in used])
    buffer = io.BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


def _base_row(**overrides):
    row = {
        '导入动作*': '新增',
        '资产归属*': 'RND',
        '编码方式*': 'pending_admin',
        '资产名称*': '测试设备',
        '物品类型代码*': 'ASSET_RND',
        'SN状态*': 'provided',
        '仓库代码*': 'RND',
    }
    row.update(overrides)
    return row


class GeneratedCodePrefixTest(TestCase):
    """生成组织自编号使用型号上维护的完整前缀。"""

    def setUp(self):
        self.user = get_user_model().objects.create_user('code_generator', password='test-pass')

    def test_sc_generation_uses_full_source_prefix_in_rnd_domain(self):
        asset_type = AssetTypeCode.objects.get(code='JQR')
        model = ProductModelCode.objects.get(asset_type_code=asset_type, code='MODEL-A')
        model.sc_prefix = 'SC-G1-YS'
        model.sc_serial_width = 4
        model.save(update_fields=['sc_prefix', 'sc_serial_width', 'updated_at'])
        AssetCodeSequence.objects.create(
            scheme=AssetCodeSequence.Scheme.MARKET,
            prefix='SC-G1-YS', width=4, last_number=31,
        )
        asset = apply_asset_identity(Asset(
            domain=InventoryDomain.objects.get(code='RND'),
            code_source=Asset.CodeSource.MARKET_GENERATED,
            asset_type_code=asset_type,
            product_model_code=model,
            name='研发库无 DZSB 资产',
            item_type=command_item_type(),
            sn_status=Asset.SnStatus.NO_SN,
        ), actor=self.user, reason='测试源表格式续号')

        self.assertEqual(asset.asset_code, 'SC-G1-YS-0032')


def command_item_type():
    from .models import Category, ItemType

    category, _ = Category.objects.get_or_create(code='SOURCE-CODE', defaults={'name': '源表编码测试'})
    return ItemType.objects.get_or_create(
        code='SOURCE-CODE-ASSET',
        defaults={'name': '源表编码测试资产', 'category': category, 'is_serialized': True},
    )[0]


class IpSerialParsingTest(TestCase):
    """IP 地址误填进 SN 列时，应转成无 SN 并把 IP 收进备注。"""

    def test_ip_serial_becomes_no_sn_and_moves_to_remarks(self):
        content = _workbook([_base_row(**{
            '外部行号': 'RND-241',
            '生产厂家SN': '203.0.113.86',
            '资产名称*': '浪潮LZJ008A2',
        })])

        record = parse_asset_v2_workbook(content)[0]

        self.assertEqual(record['serial_number'], '')
        self.assertEqual(record['sn_status'], Asset.SnStatus.NO_SN)
        self.assertIn('203.0.113.86', record['remarks'])
        self.assertIn('RND-241', record['remarks'])

    def test_ip_serial_keeps_existing_remarks(self):
        content = _workbook([_base_row(**{
            '生产厂家SN': '203.0.113.1',
            '备注': '滨江展厅',
        })])

        record = parse_asset_v2_workbook(content)[0]

        self.assertEqual(record['serial_number'], '')
        self.assertTrue(record['remarks'].startswith('滨江展厅'))
        self.assertIn('203.0.113.1', record['remarks'])

    def test_real_serial_is_untouched(self):
        content = _workbook([_base_row(**{
            '生产厂家SN': 'E21D6000Q3OAM3G7',
            'SN状态*': 'provided',
        })])

        record = parse_asset_v2_workbook(content)[0]

        self.assertEqual(record['serial_number'], 'E21D6000Q3OAM3G7')
        self.assertEqual(record['sn_status'], Asset.SnStatus.PROVIDED)
        self.assertEqual(record['remarks'], '')

    def test_non_ip_dotted_value_is_not_rewritten(self):
        """型号里带点号不算 IP，不能被改写。"""
        content = _workbook([_base_row(**{
            '生产厂家SN': '1.2.3',
            'SN状态*': 'provided',
        })])

        record = parse_asset_v2_workbook(content)[0]

        self.assertEqual(record['serial_number'], '1.2.3')


class ParentAssetColumnTest(TestCase):
    """父资产列用于表达“同一套设备的多个部件”。"""

    def test_template_exposes_parent_column(self):
        # 2026-12-08（R16-P1-02）：模板里的资产行全部是「示例：」行，
        # 解析时会被有意跳过，所以不能再用「解析结果非空」当作表头存在
        # 的代理断言。直接读表头。
        from openpyxl import load_workbook

        sheet = load_workbook(build_asset_v2_template(), data_only=True)[SHEET_NAME]
        header_row = [cell.value for cell in sheet[1]]
        self.assertIn('父资产永久编号', header_row)

    def test_parent_column_is_optional(self):
        self.assertIn('父资产永久编号', OPTIONAL_HEADERS)

    def test_parent_asset_no_is_parsed(self):
        content = _workbook([_base_row(**{
            '父资产永久编号': 'ast-00000402',
        })])

        record = parse_asset_v2_workbook(content)[0]

        self.assertEqual(record['parent_asset_no'], 'AST-00000402')

    def test_legacy_workbook_without_parent_column_still_parses(self):
        """已发出的旧模板没有父资产列，必须仍能导入。"""
        legacy = [header for header in HEADERS if header != '父资产永久编号']
        content = _workbook([_base_row()], headers=legacy)

        record = parse_asset_v2_workbook(content)[0]

        self.assertEqual(record['parent_asset_no'], '')
        self.assertEqual(record['name'], '测试设备')


class BatchDuplicateSerialTest(TestCase):
    """批次内部重复 SN 必须能在预检阶段暴露出来。

    `validate_sn()` 只比对已入库资产，同批文件里两行写同一个 SN 它发现不了，
    所以这条自检必须独立成立。
    """

    def setUp(self):
        from django.contrib.auth import get_user_model

        from .models import Category, InventoryDomain, ItemType, Warehouse

        self.user = get_user_model().objects.create_user('dup_user', password='test-pass')
        category, _ = Category.objects.get_or_create(code='DUP', defaults={'name': '重复测试'})
        ItemType.objects.get_or_create(
            code='ASSET_RND',
            defaults={'name': '研发资产', 'is_serialized': True, 'category': category},
        )
        Warehouse.objects.get_or_create(code='RND', defaults={'name': '研发库存'})
        self.domain = InventoryDomain.objects.get(code='RND')

    def _record(self, serial, name='设备', row=2, mfg='', model=''):
        return {
            'sheet_name': SHEET_NAME, 'row_number': row, 'external_row_no': f'RND-{row}',
            'source': {}, 'operation': '新增', 'system_asset_no': '',
            'domain_code': 'RND', 'code_source': 'pending_admin', 'asset_code': '',
            'asset_type_code': '', 'product_model_code': model, 'name': name,
            'item_type_code': 'ASSET_RND', 'manufacturer_code': mfg, 'manufacturer_name': mfg,
            'model': '', 'sn_status': 'provided', 'serial_number': serial,
            'manufacturer_barcode': '', 'supplier_code': '', 'supplier_name': '',
            'warehouse_code': 'RND', 'location_code': '', 'project_code': '',
            'work_order_code': '', 'asset_status': 'in_stock', 'asset_status_supplied': True,
            'received_date': None, 'purchase_order_no': '', 'purchase_amount': None,
            'warranty_until': None, 'search_aliases': '', 'remarks': '',
            'parent_asset_no': '',
        }

    def _codes(self, records):
        return [issue['code'] for issue in validate_asset_v2_records(records)]

    def test_duplicate_serial_in_same_batch_is_reported(self):
        codes = self._codes([
            self._record('H2-1063', name='宇树H2 EDU', row=2),
            self._record('H2-1063', name='宇树H2 EDU', row=3),
        ])

        self.assertTrue(
            any(code.startswith('duplicate_sn_in_batch') for code in codes),
            f'同批次重复 SN 未报出：{codes}',
        )

    def test_duplicate_with_same_model_is_marked_high(self):
        codes = self._codes([
            self._record('研发001', name='云台', row=2, mfg='DH', model='DH1'),
            self._record('研发001', name='云台', row=3, mfg='DH', model='DH1'),
        ])

        self.assertIn('duplicate_sn_in_batch_high', codes)

    def test_duplicate_across_products_is_only_warning(self):
        codes = self._codes([
            self._record('研发001', name='云台', row=2, mfg='DH', model='DH1'),
            self._record('研发001', name='相机', row=3, mfg='SY', model='SY1'),
        ])

        self.assertIn('duplicate_sn_in_batch', codes)
        self.assertNotIn('duplicate_sn_in_batch_high', codes)

    def test_unique_serials_produce_no_duplicate_issue(self):
        codes = self._codes([
            self._record('SN-A', row=2),
            self._record('SN-B', row=3),
        ])

        self.assertFalse([code for code in codes if 'duplicate_sn_in_batch' in code])

    def test_blank_serials_are_not_treated_as_duplicates(self):
        """无 SN 的资产可以有多件，不能互相告警。"""
        codes = self._codes([
            self._record('', row=2),
            self._record('', row=3),
            self._record('', row=4),
        ])

        self.assertFalse([code for code in codes if 'duplicate_sn_in_batch' in code])

    def test_serial_comparison_ignores_case(self):
        codes = self._codes([
            self._record('h2-1063', row=2),
            self._record('H2-1063', row=3),
        ])

        self.assertTrue(any('duplicate_sn_in_batch' in code for code in codes))
