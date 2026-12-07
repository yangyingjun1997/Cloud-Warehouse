"""完整度判定专项测试。"""

from django.contrib.auth import get_user_model
from django.test import TestCase

from apps.inventory.models import Asset, Category, ItemType, Location, Warehouse

User = get_user_model()


class CompletenessRuleTests(TestCase):
    """验证信息完整度判定：no_sn 不应要求序列号。"""

    def setUp(self):
        self.admin = User.objects.create_superuser('comp-admin', '', 'password123')
        self.category = Category.objects.create(name='完整度分类', code='CMP-CAT')
        self.item_type = ItemType.objects.create(
            name='完整度物品', code='CMP-IT', category=self.category,
            is_serialized=True, unit='台',
        )
        self.warehouse = Warehouse.objects.create(name='完整度仓', code='CMP-WH')
        self.location = Location.objects.create(
            warehouse=self.warehouse, name='完整度库位', code='A-01',
        )
        self.other_location = Location.objects.create(
            warehouse=self.warehouse, name='另一个库位', code='A-02',
        )

    def _asset(self, **kwargs):
        defaults = {
            'name': '完整度测试资产',
            'item_type': self.item_type,
            'warehouse': self.warehouse,
            'location': self.location,
            'asset_code': 'CMP-001',
            'serial_number': 'SN-001',
            'sn_status': Asset.SnStatus.PROVIDED,
        }
        defaults.update(kwargs)
        return Asset.objects.create(**defaults)

    def _managed_count(self):
        """复现视图里的完整度判定逻辑。"""
        from django.db.models import Q
        qs = Asset.objects.filter(
            ~Q(asset_code=''), ~Q(asset_code__isnull=True), location__isnull=False,
        ).filter(
            Q(sn_status=Asset.SnStatus.NO_SN) | ~Q(serial_number='')
        )
        return qs.count()

    # ── 1. 全部齐全 → 完整 ──
    def test_all_fields_present_is_complete(self):
        self._asset()
        self.assertEqual(self._managed_count(), 1)

    # ── 2. no_sn + 无序列号 → 完整（核心修复点）──
    def test_no_sn_without_serial_is_complete(self):
        self._asset(
            asset_code='CMP-002', serial_number='',
            sn_status=Asset.SnStatus.NO_SN,
        )
        self.assertEqual(self._managed_count(), 1,
                         '厂家无 SN 的资产不应因为缺序列号被判为待补全')

    # ── 3. pending + 无序列号 → 不完整 ──
    def test_pending_without_serial_is_incomplete(self):
        self._asset(
            asset_code='CMP-003', serial_number='',
            sn_status=Asset.SnStatus.PENDING,
        )
        self.assertEqual(self._managed_count(), 0,
                         '暂未取得 SN 应算待补全')

    # ── 4. 缺资产编码 → 不完整 ──
    def test_missing_asset_code_is_incomplete(self):
        self._asset(asset_code=None)
        self.assertEqual(self._managed_count(), 0)

    # ── 5. 缺库位 → 不完整 ──
    def test_missing_location_is_incomplete(self):
        self._asset(location=None)
        self.assertEqual(self._managed_count(), 0)

    # ── 6. unreadable + 无序列号 → 不完整 ──
    def test_unreadable_without_serial_is_incomplete(self):
        self._asset(
            asset_code='CMP-006', serial_number='',
            sn_status=Asset.SnStatus.UNREADABLE,
        )
        self.assertEqual(self._managed_count(), 0)

    # ── 7. 混合场景 ──
    def test_mixed_scenario(self):
        self._asset(asset_code='CMP-A')                                    # 完整
        self._asset(asset_code='CMP-B', serial_number='',
                    sn_status=Asset.SnStatus.NO_SN)                        # 完整
        self._asset(asset_code='CMP-C', serial_number='',
                    sn_status=Asset.SnStatus.PENDING)                      # 不完整
        self._asset(asset_code=None, serial_number='X',
                    sn_status=Asset.SnStatus.PROVIDED)                     # 不完整
        self._asset(asset_code='CMP-E', location=None)                     # 不完整
        self.assertEqual(self._managed_count(), 2)
