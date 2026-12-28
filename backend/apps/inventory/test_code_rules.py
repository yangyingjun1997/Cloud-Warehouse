"""公开版编码与二维码规则配置回归。"""
from django.test import SimpleTestCase, override_settings

from . import code_rules


class DefaultCodeRuleTests(SimpleTestCase):
    def test_default_system_code(self):
        self.assertEqual(code_rules.system_prefix(), 'AST')
        self.assertEqual(code_rules.system_width(), 8)
        self.assertTrue(code_rules.is_valid_system_code('AST-00000001'))
        self.assertFalse(code_rules.is_valid_system_code('AST-001'))

    def test_default_prefixes(self):
        self.assertTrue(code_rules.is_valid_asset_code('SC-A-0001'))
        self.assertTrue(code_rules.is_valid_asset_code('DZSB-A-0001'))
        self.assertFalse(code_rules.is_valid_asset_code('OTHER-1'))
        self.assertTrue(code_rules.is_valid_admin_code('DZSB-A-0001'))
        self.assertFalse(code_rules.is_valid_admin_code('SC-A-0001'))

    def test_default_qr(self):
        value = code_rules.build_qr_value('ast-00000001')
        self.assertEqual(value, 'WMS2:A:AST-00000001')
        match = code_rules.qr_pattern().fullmatch(value)
        self.assertEqual(match.group('code'), 'AST-00000001')


@override_settings(
    ASSET_SYSTEM_PREFIX='EQ',
    ASSET_SYSTEM_WIDTH=6,
    ASSET_QR_PREFIX='ACME',
    ASSET_QR_OBJECT_TYPE='X',
    ASSET_CODE_PREFIXES=['WH-', 'EXT-'],
    ASSET_ADMIN_CODE_PREFIXES=['EXT-'],
    ASSET_SN_PLACEHOLDERS=['NONE', 'N/A'],
)
class OverriddenCodeRuleTests(SimpleTestCase):
    def test_system_code_override(self):
        self.assertTrue(code_rules.is_valid_system_code('EQ-000001'))
        self.assertFalse(code_rules.is_valid_system_code('AST-00000001'))
        self.assertEqual(code_rules.system_code_example(), 'EQ-000001')

    def test_prefix_override(self):
        self.assertTrue(code_rules.is_valid_asset_code('WH-A-01'))
        self.assertTrue(code_rules.is_valid_admin_code('EXT-A-01'))
        self.assertFalse(code_rules.is_valid_asset_code('SC-A-01'))
        self.assertFalse(code_rules.is_valid_admin_code('WH-A-01'))

    def test_qr_override(self):
        value = code_rules.build_qr_value('eq-000001')
        self.assertEqual(value, 'ACME:X:EQ-000001')
        self.assertTrue(code_rules.qr_pattern().fullmatch(value))

    def test_sn_placeholders_override(self):
        self.assertEqual(code_rules.sn_placeholders(), {'NONE', 'N/A'})
