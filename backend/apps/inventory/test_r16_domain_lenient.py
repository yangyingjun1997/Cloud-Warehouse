"""R16-P1-05 回归：归属域去硬编码 + 最大宽容度兼容 + 母版自动创建。

对应缺陷：
  v2_import_services.py 用 `domain.code == 'MARKET'` 判断 SN 校验分支，
  等于强制归属域必须叫 MARKET。业务上一旦换名（市场部/SALES/华东区），
  这段校验静默失效。用户要求「实际名称未知，按最大宽容度、最低校验标准兼容」。
"""

from io import BytesIO

from django.contrib.auth import get_user_model
from django.test import TestCase
from openpyxl import load_workbook

from .basedata_import_services import (
    BASEDATA_SPECS, create_basedata, parse_basedata_workbook, preview_basedata,
)
from .models import InventoryDomain
from .v2_import_services import (
    _domain_hint, _resolve_domain, normalize_domain_key,
)
from .v3_import_services import build_inventory_v3_template

User = get_user_model()


class DomainResolveLenientTests(TestCase):
    """归属域解析必须宽容：代码/名称/大小写/空格/分隔符/部分名都能匹配。"""

    def setUp(self):
        # 用 DL- 前缀避免与种子数据/其他测试的 MARKET/RND 冲突
        InventoryDomain.objects.filter(code__startswith='DL-').delete()
        InventoryDomain.objects.filter(name__startswith='DL-').delete()
        self.market = InventoryDomain.objects.create(
            code='DL-MARKET', name='市场资产',
            code_scheme=InventoryDomain.CodeScheme.MARKET_GENERATED,
        )
        self.rnd = InventoryDomain.objects.create(
            code='DL-RND', name='研发资产',
            code_scheme=InventoryDomain.CodeScheme.ADMIN_ASSIGNED,
        )
        self.east = InventoryDomain.objects.create(
            code='DL-EAST', name='华东区资产',
            code_scheme=InventoryDomain.CodeScheme.MARKET_GENERATED,
        )

    def test_exact_code(self):
        self.assertEqual(_resolve_domain('DL-MARKET'), self.market)

    def test_lowercase_code(self):
        self.assertEqual(_resolve_domain('dl-market'), self.market)

    def test_code_with_spaces(self):
        self.assertEqual(_resolve_domain('  DL-MARKET  '), self.market)

    def test_match_by_name(self):
        self.assertEqual(_resolve_domain('市场资产'), self.market)

    def test_match_by_partial_name(self):
        # 「华东区」是「华东区资产」的一部分；唯一命中时放行
        self.assertEqual(_resolve_domain('华东区'), self.east)

    def test_underscore_and_hyphen_equivalent(self):
        # 下划线归一成连字符，所以「华东区_资产」也能匹配名称
        self.assertEqual(normalize_domain_key('市场_资产'), normalize_domain_key('市场-资产'))

    def test_unknown_returns_none(self):
        self.assertIsNone(_resolve_domain('不存在的域'))

    def test_empty_returns_none(self):
        self.assertIsNone(_resolve_domain(''))
        self.assertIsNone(_resolve_domain(None))

    def test_ambiguous_partial_returns_none(self):
        """多个候选时不猜，返回 None（避免误关联）。"""
        InventoryDomain.objects.create(
            code='DL-E1', name='华南一区',
            code_scheme=InventoryDomain.CodeScheme.MARKET_GENERATED,
        )
        InventoryDomain.objects.create(
            code='DL-E2', name='华南二区',
            code_scheme=InventoryDomain.CodeScheme.MARKET_GENERATED,
        )
        self.assertIsNone(_resolve_domain('华南'))


class DomainHintTests(TestCase):
    """错误提示必须动态列出实际可用的归属域，不能写死 MARKET / RND。"""

    def test_hint_lists_actual_domains(self):
        InventoryDomain.objects.create(
            code='DL-SALES', name='销售部',
            code_scheme=InventoryDomain.CodeScheme.MARKET_GENERATED,
        )
        hint = _domain_hint()
        self.assertIn('DL-SALES', hint)

    def test_hint_when_empty(self):
        InventoryDomain.objects.all().delete()
        hint = _domain_hint()
        self.assertIn('还没有任何归属域', hint)
        self.assertNotIn('MARKET 或 RND', hint)

    def test_hint_never_hardcodes_domain_names(self):
        """提示里不该出现「必须是 MARKET 或 RND」这类写死措辞。"""
        InventoryDomain.objects.all().delete()
        InventoryDomain.objects.create(
            code='DL-X', name='某业务域',
            code_scheme=InventoryDomain.CodeScheme.MARKET_GENERATED,
        )
        hint = _domain_hint()
        self.assertIn('DL-X', hint)
        self.assertNotIn('必须', hint)


class DomainTemplateAutoCreateTests(TestCase):
    """母版「资产归属」sheet 必须支持自动创建任意命名的归属域。"""

    def setUp(self):
        self.admin = User.objects.create_superuser('dom-admin', '', 'password123')

    def test_domain_in_basedata_specs(self):
        keys = [s['key'] for s in BASEDATA_SPECS]
        self.assertIn('inventory_domain', keys)

    def test_template_domain_sheet_has_scheme_column(self):
        wb = load_workbook(BytesIO(build_inventory_v3_template().getvalue()))
        self.assertIn('资产归属', wb.sheetnames)
        headers = [c.value for c in wb['资产归属'][1]]
        self.assertEqual(headers, ['代码', '名称', '编码方案'])

    def test_template_example_rows_are_skipped(self):
        """模板自带示例行不得被当成待创建资料。

        注意：模板构建会读数据库——库里已有归属域时导出的是真实数据，
        只有库为空时才填「示例：」行。所以先清空再验证。
        """
        InventoryDomain.objects.all().delete()
        content = build_inventory_v3_template().getvalue()

        # 确认示例行确实写进了模板
        from openpyxl import load_workbook
        wb = load_workbook(BytesIO(content))
        ws = wb['资产归属']
        texts = [str(c.value or '') for row in ws.iter_rows() for c in row]
        self.assertTrue(
            any('示例：' in x for x in texts),
            f'库为空时模板应含示例行，实际: {texts}',
        )

        # 确认解析时被跳过
        parsed = parse_basedata_workbook(content)
        self.assertEqual(len(parsed['rows'].get('inventory_domain', [])), 0)

    def _content_with_domains(self, rows):
        wb = load_workbook(BytesIO(build_inventory_v3_template().getvalue()))
        ws = wb['资产归属']
        if ws.max_row > 1:
            ws.delete_rows(2, ws.max_row - 1)
        for row in rows:
            ws.append(row)
        out = BytesIO()
        wb.save(out)
        return out.getvalue()

    def test_create_arbitrary_named_domain(self):
        """业务实际名称未知：填任何中文名都能建。"""
        content = self._content_with_domains([
            ['DL-SALES2', '销售部资产', '市场编码（系统生成）'],
        ])
        parsed = parse_basedata_workbook(content)
        result = create_basedata(parsed, self.admin, keys=['inventory_domain'])

        self.assertEqual(result['errors'], [])
        domain = InventoryDomain.objects.get(code='DL-SALES2')
        self.assertEqual(domain.name, '销售部资产')
        self.assertEqual(domain.code_scheme,
                         InventoryDomain.CodeScheme.MARKET_GENERATED)

    def test_code_optional_auto_generated(self):
        """只填名称、代码留空：自动生成代码。"""
        content = self._content_with_domains([
            ['', '华东区资产', ''],
        ])
        parsed = parse_basedata_workbook(content)
        result = create_basedata(parsed, self.admin, keys=['inventory_domain'])

        self.assertEqual(result['errors'], [])
        domain = InventoryDomain.objects.get(name='华东区资产')
        # 中文无法转 ASCII，退化成 DOM-xxx；关键是可用且唯一
        self.assertTrue(domain.code.startswith('DOM-'))

    def test_name_optional_falls_back_to_code(self):
        """只填代码、名称留空：名称取代码。"""
        content = self._content_with_domains([
            ['DL-WHX', '', ''],
        ])
        parsed = parse_basedata_workbook(content)
        create_basedata(parsed, self.admin, keys=['inventory_domain'])

        domain = InventoryDomain.objects.get(code='DL-WHX')
        self.assertEqual(domain.name, 'DL-WHX')

    def test_scheme_optional_defaults_to_market(self):
        """编码方案留空：默认 market_generated，不报错。"""
        content = self._content_with_domains([
            ['DL-NORT', '北方区', ''],
        ])
        parsed = parse_basedata_workbook(content)
        create_basedata(parsed, self.admin, keys=['inventory_domain'])

        domain = InventoryDomain.objects.get(code='DL-NORT')
        self.assertEqual(domain.code_scheme,
                         InventoryDomain.CodeScheme.MARKET_GENERATED)

    def test_scheme_accepts_chinese_label(self):
        """编码方案列也接受中文标签。"""
        content = self._content_with_domains([
            ['DL-ADM', '行政资产', '外部/行政编码'],
        ])
        parsed = parse_basedata_workbook(content)
        create_basedata(parsed, self.admin, keys=['inventory_domain'])

        domain = InventoryDomain.objects.get(code='DL-ADM')
        self.assertEqual(domain.code_scheme,
                         InventoryDomain.CodeScheme.ADMIN_ASSIGNED)

    def test_both_empty_is_rejected(self):
        """代码和名称都空 → 报错（整行无意义）。"""
        content = self._content_with_domains([
            ['', '', '市场编码（系统生成）'],
        ])
        parsed = parse_basedata_workbook(content)
        messages = [e['message'] for e in parsed['errors']]
        self.assertTrue(
            any('至少填一个' in m for m in messages),
            f'应报「至少填一个」，实际: {messages}',
        )

    def test_create_is_idempotent(self):
        content = self._content_with_domains([['DL-IDEM', '幂等测试域', '']])
        parsed = parse_basedata_workbook(content)
        r1 = create_basedata(parsed, self.admin, keys=['inventory_domain'])
        self.assertEqual(r1['created'].get('资产归属域'), 1)

        parsed2 = parse_basedata_workbook(content)
        r2 = create_basedata(parsed2, self.admin, keys=['inventory_domain'])
        self.assertFalse(r2['created'].get('资产归属域'))
        self.assertEqual(InventoryDomain.objects.filter(code='DL-IDEM').count(), 1)
