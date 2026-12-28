"""R22-P2-02：盘点复核预检须统计 STATUS_MISMATCH，并让 Web 确认/提示与明细一致。

覆盖：
  - 仅一条状态差异时 preview_check_review 的 will_adjust/status_mismatch 与其它计数；
  - 混合差异时各计数、will_adjust=sum、total_lines 与 note 不变；
  - Django Client 管理员真实页面：仅状态差异会展示“将处理/确认”，不带确认被拦、带确认可按
    R21-P1-03 守卫完成合法 repairing→in_stock 复核；
  - 受保护终态的状态差异仍会先进入确认，再被既有守卫拒绝，行为不因预检统计而绕过。
"""

from django.test import TestCase

from apps.common.testing.fixtures import WarehouseTestFixture

from .check_services import (
    create_check_task,
    preview_check_review,
    scan_check_value,
    start_check_task,
    submit_check_task,
)
from .models import (
    Asset,
    InventoryCheckAdjustment,
    InventoryCheckLine,
    InventoryCheckTask,
)

NOTE = (
    '盘亏仅记录为「账实不符」，不会改动资产状态和耗材库存；'
    '如需认定丢失或调账，请在资产台账 / 库存管理中单独操作。'
    '盘盈会按实盘数量入账。'
)
REVIEW_NOTE = 'R22-P2-02 盘点复核预检回归：核对差异'


class PreviewCheckReviewStatusMismatchTests(WarehouseTestFixture, TestCase):
    def setUp(self):
        self.admin = self.make_user('r22-p202-admin', is_superuser=True)
        self.operator = self.make_user('r22-p202-operator', groups=('warehouse_entry',))
        category = self.make_category(name='R22-P2-02 盘点分类', code='R22-P202-CAT')
        self.item_type = self.make_item_type(
            name='R22-P2-02 盘点类型', code='R22-P202-TYPE', category=category,
        )
        self.warehouse = self.make_warehouse(name='R22-P2-02 盘点仓', code='R22-P202-WH')

    def make_check_task_with_asset(self, asset_code):
        asset = self.make_asset(
            name=f'R22-P2-02 盘点资产 {asset_code}',
            asset_code=asset_code,
            item_type=self.item_type,
            warehouse=self.warehouse,
        )
        task = create_check_task(
            actor=self.admin, name=f'R22-P2-02 盘点 {asset_code}',
            warehouse_id=self.warehouse.id,
        )
        self.assertEqual(task.lines.count(), 1)
        start_check_task(task, self.operator)
        return asset, task

    def test_only_status_mismatch_confirms_then_completes_legal_review(self):
        asset, task = self.make_check_task_with_asset('R22-P202-STATUS-ONLY')
        asset.status = Asset.Status.REPAIRING
        asset.save(update_fields=['status', 'updated_at'])
        scan_check_value(task, self.operator, asset.asset_code)
        line = task.lines.get(asset=asset)
        self.assertEqual(line.result, InventoryCheckLine.Result.STATUS_MISMATCH)
        submit_check_task(task, self.operator)

        preview = preview_check_review(task)
        self.assertEqual(preview['will_adjust'], 1)
        self.assertEqual(preview['status_mismatch'], 1)
        self.assertEqual(preview['total_lines'], 1)
        self.assertEqual(preview['shortage'], 0)
        self.assertEqual(preview['surplus'], 0)
        self.assertEqual(preview['location_mismatch'], 0)
        self.assertEqual(preview['note'], NOTE)

        self.client.force_login(self.admin)
        url = f'/inventory-checks/{task.id}/'
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['review_preview']['will_adjust'], 1)
        self.assertEqual(response.context['review_preview']['status_mismatch'], 1)
        self.assertEqual(response.context['status_mismatch_count'], 1)
        self.assertContains(
            response,
            '共 1 条差异（盘亏 0 / 盘盈 0 / 库位不符 0 / 状态不符 1）',
        )
        self.assertContains(response, '确认执行上述 1 条差异调整')
        self.assertContains(response, 'name="confirm_review"')

        # 不带 confirm_review：先停在确认提示，不进入复核、不产生调整。
        response = self.client.post(url, {
            'action': 'review', 'review_note': REVIEW_NOTE,
        }, follow=True)
        self.assertEqual(response.status_code, 200)
        messages = [str(message) for message in response.context['messages']]
        self.assertTrue(
            any(
                '本次复核将处理 1 条差异' in message and '状态不符 1' in message
                for message in messages
            ),
            messages,
        )
        task.refresh_from_db()
        asset.refresh_from_db()
        self.assertEqual(task.status, InventoryCheckTask.Status.PENDING_REVIEW)
        self.assertEqual(asset.status, Asset.Status.REPAIRING)
        self.assertFalse(InventoryCheckAdjustment.objects.filter(task=task).exists())

        # 带确认：合法 repairing→in_stock 状态复核按既有守卫完成。
        response = self.client.post(url, {
            'action': 'review', 'review_note': REVIEW_NOTE, 'confirm_review': '1',
        }, follow=True)
        self.assertEqual(response.status_code, 200)
        messages = [str(message) for message in response.context['messages']]
        self.assertTrue(any('盘点已完成' in message for message in messages), messages)
        task.refresh_from_db()
        asset.refresh_from_db()
        self.assertEqual(task.status, InventoryCheckTask.Status.COMPLETED)
        self.assertEqual(asset.status, Asset.Status.IN_STOCK)
        self.assertEqual(InventoryCheckAdjustment.objects.filter(task=task).count(), 1)

    def test_mixed_difference_counts_sum_into_will_adjust(self):
        task = InventoryCheckTask.objects.create(
            name='R22-P2-02 混合差异预检',
            warehouse=self.warehouse,
            created_by=self.admin,
        )
        results = (
            [InventoryCheckLine.Result.SHORTAGE] * 2
            + [InventoryCheckLine.Result.SURPLUS] * 2
            + [InventoryCheckLine.Result.LOCATION_MISMATCH] * 2
            + [InventoryCheckLine.Result.STATUS_MISMATCH] * 2
            + [InventoryCheckLine.Result.MATCHED] * 2
            + [InventoryCheckLine.Result.PENDING] * 2
        )
        for result in results:
            InventoryCheckLine.objects.create(
                task=task, item_type=self.item_type, expected_quantity=1, result=result,
            )

        preview = preview_check_review(task)
        self.assertEqual(preview, {
            'total_lines': 12,
            'shortage': 2,
            'surplus': 2,
            'location_mismatch': 2,
            'status_mismatch': 2,
            'will_adjust': 8,
            'note': NOTE,
        })

    def test_protected_status_mismatch_still_rejected_after_confirmation(self):
        asset, task = self.make_check_task_with_asset('R22-P202-STATUS-SOLD')
        asset.status = Asset.Status.SOLD
        asset.save(update_fields=['status', 'updated_at'])
        scan_check_value(task, self.operator, asset.asset_code)
        self.assertEqual(
            task.lines.get(asset=asset).result,
            InventoryCheckLine.Result.STATUS_MISMATCH,
        )
        submit_check_task(task, self.operator)
        preview = preview_check_review(task)
        self.assertEqual(preview['will_adjust'], 1)
        self.assertEqual(preview['status_mismatch'], 1)

        self.client.force_login(self.admin)
        url = f'/inventory-checks/{task.id}/'
        # 预检统计所有 STATUS_MISMATCH（含受保护行），因此仍会进入确认提示。
        response = self.client.post(url, {
            'action': 'review', 'review_note': REVIEW_NOTE,
        }, follow=True)
        messages = [str(message) for message in response.context['messages']]
        self.assertTrue(
            any('本次复核将处理 1 条差异' in message for message in messages),
            messages,
        )
        # 确认后仍由 R21-P1-03 守卫拒绝，预检不绕过守卫。
        response = self.client.post(url, {
            'action': 'review', 'review_note': REVIEW_NOTE, 'confirm_review': '1',
        }, follow=True)
        self.assertEqual(response.status_code, 200)
        messages = [str(message) for message in response.context['messages']]
        self.assertTrue(any('最终状态' in message for message in messages), messages)
        task.refresh_from_db()
        asset.refresh_from_db()
        self.assertEqual(task.status, InventoryCheckTask.Status.PENDING_REVIEW)
        self.assertEqual(asset.status, Asset.Status.SOLD)
        self.assertFalse(InventoryCheckAdjustment.objects.filter(task=task).exists())
