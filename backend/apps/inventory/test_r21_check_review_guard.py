"""R21-P1-03 盘点复核终态/活动预占/非可盘点状态守卫回归测试。

覆盖：
  - 正向：无保护的盘盈、状态差异、位置差异复核仍完成并写调整与审计；
  - 反向：快照后已售出/报废/退供应商（及共享终态集合其余成员）拒绝复核，整单零副作用；
  - 反向：活动预占下的盘盈/状态/位置复核拒绝，预占仍 active、资产维度不被写坏；
  - 反向：已借出/已领用等非可盘点状态拒绝复核，状态与持有人不变；
  - 权限反向与状态校正对照不退化；
  - 复核被拒后，资产仍不能被再次借用或转为耗材。
"""

from django.test import TestCase

from apps.common.testing.fixtures import WarehouseTestFixture
from apps.common.models import OperationAuditLog
from apps.notifications.models import Notification
from apps.workflow.models import (
    InventoryReservation,
    InventoryTransaction,
    WorkflowRequest,
    WorkflowRequestLine,
)
from apps.workflow.services import (
    WorkflowError,
    approve_request,
    process_request,
    submit_request,
)

from .check_services import (
    InventoryCheckError,
    create_check_task,
    review_check_task,
    scan_check_value,
    start_check_task,
    submit_check_task,
)
from .conversion_services import InventoryConversionError, convert_assets_to_stock
from .models import (
    Asset,
    AssetLifecycleEvent,
    AssetStateCorrection,
    InventoryCheckAdjustment,
    InventoryCheckLine,
    InventoryCheckTask,
    Location,
    StockItem,
)
from .state_services import (
    TERMINAL_ASSET_STATUSES,
    AssetStateCorrectionError,
    correct_asset_states,
)


REVIEW_NOTE = 'R21 盘点复核隔离回归：核对差异'


class InventoryCheckReviewGuardTests(WarehouseTestFixture, TestCase):
    def setUp(self):
        self.admin = self.make_user('r21-check-admin', is_superuser=True)
        self.operator = self.make_user('r21-check-operator', groups=('warehouse_entry',))
        self.approver = self.make_user('r21-check-approver', groups=('warehouse_approval',))
        self.keeper = self.make_user('r21-check-keeper', groups=('warehouse_outbound',))
        self.employee = self.make_user('r21-check-employee')

        category = self.make_category(name='R21 盘点回归分类', code='R21-CHK-CAT')
        self.item_type = self.make_item_type(
            name='R21 盘点回归类型', code='R21-CHK-TYPE', category=category,
        )
        self.warehouse = self.make_warehouse(name='R21 盘点回归仓', code='R21-CHK-WH')
        self.location = Location.objects.create(
            warehouse=self.warehouse, code='R21-CHK-LOC-A', name='盘点A位',
        )
        self.location_b = Location.objects.create(
            warehouse=self.warehouse, code='R21-CHK-LOC-B', name='盘点B位',
        )

    # ── 夹具 ────────────────────────────────────────────────
    def make_scope(self, suffix):
        warehouse = self.make_warehouse(name=f'R21 回归仓 {suffix}', code=f'R21-WH-{suffix}')
        location_a = Location.objects.create(
            warehouse=warehouse, code=f'R21-LOC-{suffix}-A', name='盘点A位',
        )
        location_b = Location.objects.create(
            warehouse=warehouse, code=f'R21-LOC-{suffix}-B', name='盘点B位',
        )
        return warehouse, location_a, location_b

    def make_check_asset(self, code, warehouse=None, location=None, **overrides):
        overrides.setdefault('status', Asset.Status.IN_STOCK)
        overrides.setdefault('location', location or self.location)
        return self.make_asset(
            name=f'R21 盘点资产 {code}',
            asset_code=code,
            item_type=self.item_type,
            warehouse=warehouse or self.warehouse,
            **overrides,
        )

    def new_task(self, warehouse=None):
        task = create_check_task(
            actor=self.admin, name='R21 盘点复核回归',
            warehouse_id=(warehouse or self.warehouse).id,
        )
        return start_check_task(task, self.operator)

    def scan(self, task, asset):
        return scan_check_value(task, self.operator, asset.asset_code)

    def new_request(self, asset, request_type, applicant):
        request = WorkflowRequest.objects.create(
            applicant=applicant,
            request_type=request_type,
            reason='R21 盘点复核回归夹具',
            usage_location='R21 回归工位',
        )
        WorkflowRequestLine.objects.create(request=request, asset=asset, quantity=1)
        submit_request(request, applicant)
        return request

    def execute_request(self, request):
        approve_request(request, self.approver)
        process_request(request, self.keeper)
        request.refresh_from_db()
        return request

    def execute_for_asset(self, asset, request_type, applicant):
        return self.execute_request(self.new_request(asset, request_type, applicant))

    def snapshot(self):
        models = (
            Asset, InventoryCheckTask, InventoryCheckLine, InventoryCheckAdjustment,
            InventoryReservation, WorkflowRequest, WorkflowRequestLine,
            InventoryTransaction, AssetLifecycleEvent, AssetStateCorrection,
            OperationAuditLog, Notification, StockItem,
        )
        return {
            model.__name__: list(model.objects.order_by('pk').values())
            for model in models
        }

    def assert_rejected_without_side_effects(self, task, message):
        before = self.snapshot()
        with self.assertRaises(InventoryCheckError) as caught:
            review_check_task(task, self.admin, REVIEW_NOTE)
        self.assertIn(message, str(caught.exception))
        self.assertEqual(before, self.snapshot())
        task.refresh_from_db()
        self.assertEqual(task.status, InventoryCheckTask.Status.PENDING_REVIEW)
        self.assertFalse(InventoryCheckAdjustment.objects.filter(task=task).exists())

    # ── 正向对照 ────────────────────────────────────────────
    def test_positive_status_mismatch_review_still_completes_and_audits(self):
        asset = self.make_check_asset('R21-POS-STATUS')
        task = self.new_task()
        asset.status = Asset.Status.REPAIRING
        asset.save(update_fields=['status', 'updated_at'])
        self.scan(task, asset)
        self.assertEqual(
            task.lines.get(asset=asset).result,
            InventoryCheckLine.Result.STATUS_MISMATCH,
        )
        submit_check_task(task, self.operator)

        _, adjustments = review_check_task(task, self.admin, REVIEW_NOTE)

        task.refresh_from_db()
        asset.refresh_from_db()
        self.assertEqual(task.status, InventoryCheckTask.Status.COMPLETED)
        self.assertEqual(len(adjustments), 1)
        self.assertEqual(adjustments[0].action, InventoryCheckAdjustment.Action.STATUS)
        self.assertEqual(asset.status, Asset.Status.IN_STOCK)
        self.assertEqual(asset.availability_state, Asset.AvailabilityState.AVAILABLE)
        self.assertIsNone(asset.current_holder_id)
        self.assertTrue(OperationAuditLog.objects.filter(
            action='inventory_check_adjusted', target_id=adjustments[0].id,
        ).exists())
        self.assertTrue(OperationAuditLog.objects.filter(
            action='inventory_check_completed', target_id=task.id,
        ).exists())
        self.assertTrue(Notification.objects.filter(
            recipient=self.admin, title='盘点任务已完成', related_object_id=str(task.id),
        ).exists())

    def test_positive_location_mismatch_review_still_completes_and_audits(self):
        asset = self.make_check_asset('R21-POS-LOCATION')
        task = self.new_task()
        asset.location = self.location_b
        asset.save(update_fields=['warehouse', 'location', 'updated_at'])
        self.scan(task, asset)
        self.assertEqual(
            task.lines.get(asset=asset).result,
            InventoryCheckLine.Result.LOCATION_MISMATCH,
        )
        submit_check_task(task, self.operator)

        _, adjustments = review_check_task(task, self.admin, REVIEW_NOTE)

        task.refresh_from_db()
        asset.refresh_from_db()
        self.assertEqual(task.status, InventoryCheckTask.Status.COMPLETED)
        self.assertEqual(len(adjustments), 1)
        self.assertEqual(adjustments[0].action, InventoryCheckAdjustment.Action.LOCATION)
        self.assertEqual(asset.location_id, self.location_b.id)
        self.assertEqual(asset.warehouse_id, self.warehouse.id)
        self.assertEqual(asset.status, Asset.Status.IN_STOCK)
        self.assertEqual(asset.availability_state, Asset.AvailabilityState.AVAILABLE)
        self.assertTrue(OperationAuditLog.objects.filter(
            action='inventory_check_adjusted', target_id=adjustments[0].id,
        ).exists())
        self.assertTrue(OperationAuditLog.objects.filter(
            action='inventory_check_completed', target_id=task.id,
        ).exists())

    def test_positive_surplus_review_still_completes_and_audits(self):
        original = self.make_check_asset('R21-POS-SURPLUS-ORIG')
        task = self.new_task()
        self.scan(task, original)
        surplus_asset = self.make_check_asset('R21-POS-SURPLUS-NEW')
        self.scan(task, surplus_asset)
        self.assertEqual(
            task.lines.get(asset=surplus_asset).result,
            InventoryCheckLine.Result.SURPLUS,
        )
        submit_check_task(task, self.operator)

        _, adjustments = review_check_task(task, self.admin, REVIEW_NOTE)

        task.refresh_from_db()
        surplus_asset.refresh_from_db()
        self.assertEqual(task.status, InventoryCheckTask.Status.COMPLETED)
        self.assertEqual(len(adjustments), 1)
        self.assertEqual(adjustments[0].action, InventoryCheckAdjustment.Action.SURPLUS)
        self.assertEqual(adjustments[0].asset_id, surplus_asset.id)
        self.assertEqual(surplus_asset.status, Asset.Status.IN_STOCK)
        self.assertEqual(surplus_asset.availability_state, Asset.AvailabilityState.AVAILABLE)
        self.assertTrue(OperationAuditLog.objects.filter(
            action='inventory_check_adjusted', target_id=adjustments[0].id,
        ).exists())
        self.assertTrue(OperationAuditLog.objects.filter(
            action='inventory_check_completed', target_id=task.id,
        ).exists())

    # ── 终态保护 ────────────────────────────────────────────
    def test_terminal_status_mismatch_review_rejected_zero_side_effects(self):
        for request_type in (
            WorkflowRequest.RequestType.SALE,
            WorkflowRequest.RequestType.SCRAP,
            WorkflowRequest.RequestType.RETURN_TO_VENDOR,
        ):
            with self.subTest(request_type=request_type):
                warehouse = self.make_warehouse(
                    name=f'R21 终态仓 {request_type}', code=f'R21-WH-{request_type}',
                )
                asset = self.make_check_asset(
                    f'R21-TERM-STATUS-{request_type}', warehouse=warehouse,
                    location=None,
                )
                task = self.new_task(warehouse=warehouse)
                request = self.execute_for_asset(asset, request_type, self.keeper)
                self.assertEqual(request.status, WorkflowRequest.Status.DONE)
                asset.refresh_from_db()
                self.assertIn(asset.status, TERMINAL_ASSET_STATUSES)
                self.scan(task, asset)
                self.assertEqual(
                    task.lines.get(asset=asset).result,
                    InventoryCheckLine.Result.STATUS_MISMATCH,
                )
                submit_check_task(task, self.operator)

                self.assert_rejected_without_side_effects(task, '最终状态')

                asset.refresh_from_db()
                self.assertIn(asset.status, TERMINAL_ASSET_STATUSES)
                self.assertNotEqual(asset.status, Asset.Status.IN_STOCK)
                self.assertNotEqual(
                    asset.availability_state, Asset.AvailabilityState.AVAILABLE,
                )

    def test_terminal_surplus_review_rejected_zero_side_effects(self):
        for request_type in (
            WorkflowRequest.RequestType.SALE,
            WorkflowRequest.RequestType.SCRAP,
            WorkflowRequest.RequestType.RETURN_TO_VENDOR,
        ):
            with self.subTest(request_type=request_type):
                warehouse, location_a, _ = self.make_scope(f'SUR-{request_type}')
                original = self.make_check_asset(
                    f'R21-TERM-SUR-ORIG-{request_type}',
                    warehouse=warehouse, location=location_a,
                )
                task = self.new_task(warehouse=warehouse)
                self.scan(task, original)
                target = self.make_check_asset(
                    f'R21-TERM-SUR-TARGET-{request_type}',
                    warehouse=warehouse, location=location_a,
                )
                self.scan(task, target)
                self.assertEqual(
                    task.lines.get(asset=target).result,
                    InventoryCheckLine.Result.SURPLUS,
                )
                submit_check_task(task, self.operator)
                request = self.execute_for_asset(target, request_type, self.keeper)
                self.assertEqual(request.status, WorkflowRequest.Status.DONE)
                target.refresh_from_db()
                self.assertIn(target.status, TERMINAL_ASSET_STATUSES)

                self.assert_rejected_without_side_effects(task, '最终状态')

                target.refresh_from_db()
                self.assertIn(target.status, TERMINAL_ASSET_STATUSES)
                self.assertNotEqual(
                    target.availability_state, Asset.AvailabilityState.AVAILABLE,
                )

    def test_terminal_location_mismatch_review_rejected(self):
        asset = self.make_check_asset('R21-TERM-LOCATION', location=None)
        task = self.new_task()
        asset.location = self.location_b
        asset.save(update_fields=['warehouse', 'location', 'updated_at'])
        self.scan(task, asset)
        self.assertEqual(
            task.lines.get(asset=asset).result,
            InventoryCheckLine.Result.LOCATION_MISMATCH,
        )
        submit_check_task(task, self.operator)
        self.execute_for_asset(asset, WorkflowRequest.RequestType.SCRAP, self.keeper)
        asset.refresh_from_db()
        self.assertEqual(asset.status, Asset.Status.SCRAPPED)

        self.assert_rejected_without_side_effects(task, '最终状态')

        asset.refresh_from_db()
        self.assertEqual(asset.status, Asset.Status.SCRAPPED)
        self.assertEqual(asset.location_id, self.location_b.id)

    def test_all_shared_terminal_statuses_rejected_on_status_mismatch(self):
        expected_terminal = {
            Asset.Status.SOLD,
            Asset.Status.RETURNED_TO_VENDOR,
            Asset.Status.SCRAPPED,
            Asset.Status.CONVERTED_TO_STOCK,
            Asset.Status.DISABLED,
        }
        self.assertEqual(set(TERMINAL_ASSET_STATUSES), expected_terminal)
        for index, status in enumerate(sorted(expected_terminal)):
            with self.subTest(status=status):
                asset = self.make_check_asset(f'R21-ALLTERM-{index}')
                task = self.new_task()
                asset.status = status
                asset.save(update_fields=['status', 'updated_at'])
                self.scan(task, asset)
                self.assertEqual(
                    task.lines.get(asset=asset).result,
                    InventoryCheckLine.Result.STATUS_MISMATCH,
                )
                submit_check_task(task, self.operator)

                self.assert_rejected_without_side_effects(task, '最终状态')

                asset.refresh_from_db()
                self.assertEqual(asset.status, status)
                self.assertNotEqual(
                    asset.availability_state, Asset.AvailabilityState.AVAILABLE,
                )

    # ── 活动预占保护 ────────────────────────────────────────
    def test_active_reservation_surplus_review_rejected_and_blocks_conversion(self):
        original = self.make_check_asset('R21-RES-SUR-ORIG')
        task = self.new_task()
        self.scan(task, original)
        target = self.make_check_asset('R21-RES-SUR-TARGET')
        self.scan(task, target)
        self.assertEqual(
            task.lines.get(asset=target).result,
            InventoryCheckLine.Result.SURPLUS,
        )
        submit_check_task(task, self.operator)
        borrow = self.new_request(target, WorkflowRequest.RequestType.BORROW, self.employee)
        reservation = InventoryReservation.objects.get(
            request_line__request=borrow, asset=target,
        )
        self.assertEqual(reservation.status, InventoryReservation.Status.ACTIVE)
        target.refresh_from_db()
        self.assertEqual(target.availability_state, Asset.AvailabilityState.RESERVED)

        self.assert_rejected_without_side_effects(task, '有效预占')

        target.refresh_from_db()
        reservation.refresh_from_db()
        self.assertEqual(target.status, Asset.Status.IN_STOCK)
        self.assertEqual(target.availability_state, Asset.AvailabilityState.RESERVED)
        self.assertEqual(reservation.status, InventoryReservation.Status.ACTIVE)
        self.assertEqual(reservation.asset_id, target.id)
        self.assertEqual(reservation.quantity, 1)
        before_convert = self.snapshot()
        with self.assertRaises(InventoryConversionError):
            convert_assets_to_stock(actor=self.admin, asset_ids=[target.id])
        self.assertEqual(before_convert, self.snapshot())
        target.refresh_from_db()
        self.assertEqual(target.status, Asset.Status.IN_STOCK)

    def test_active_reservation_status_mismatch_review_rejected(self):
        asset = self.make_check_asset('R21-RES-STATUS')
        task = self.new_task()
        asset.status = Asset.Status.REPAIRING
        asset.save(update_fields=['status', 'updated_at'])
        self.scan(task, asset)
        self.assertEqual(
            task.lines.get(asset=asset).result,
            InventoryCheckLine.Result.STATUS_MISMATCH,
        )
        asset.status = Asset.Status.IN_STOCK
        asset.save(update_fields=['status', 'updated_at'])
        submit_check_task(task, self.operator)
        borrow = self.new_request(asset, WorkflowRequest.RequestType.BORROW, self.employee)
        reservation = InventoryReservation.objects.get(
            request_line__request=borrow, asset=asset,
        )
        asset.refresh_from_db()
        self.assertEqual(asset.availability_state, Asset.AvailabilityState.RESERVED)

        self.assert_rejected_without_side_effects(task, '有效预占')

        asset.refresh_from_db()
        reservation.refresh_from_db()
        self.assertEqual(asset.status, Asset.Status.IN_STOCK)
        self.assertEqual(asset.availability_state, Asset.AvailabilityState.RESERVED)
        self.assertEqual(reservation.status, InventoryReservation.Status.ACTIVE)

    def test_active_reservation_location_mismatch_review_rejected(self):
        asset = self.make_check_asset('R21-RES-LOCATION')
        task = self.new_task()
        asset.location = self.location_b
        asset.save(update_fields=['warehouse', 'location', 'updated_at'])
        self.scan(task, asset)
        self.assertEqual(
            task.lines.get(asset=asset).result,
            InventoryCheckLine.Result.LOCATION_MISMATCH,
        )
        submit_check_task(task, self.operator)
        borrow = self.new_request(asset, WorkflowRequest.RequestType.BORROW, self.employee)
        reservation = InventoryReservation.objects.get(
            request_line__request=borrow, asset=asset,
        )
        asset.refresh_from_db()
        self.assertEqual(asset.availability_state, Asset.AvailabilityState.RESERVED)

        self.assert_rejected_without_side_effects(task, '有效预占')

        asset.refresh_from_db()
        reservation.refresh_from_db()
        self.assertEqual(asset.status, Asset.Status.IN_STOCK)
        self.assertEqual(asset.location_id, self.location_b.id)
        self.assertEqual(asset.availability_state, Asset.AvailabilityState.RESERVED)
        self.assertEqual(reservation.status, InventoryReservation.Status.ACTIVE)

    # ── 已借出/已领用等非可盘点状态 ──────────────────────────
    def test_borrowed_and_issued_status_mismatch_review_rejected(self):
        for request_type, expected_status in (
            (WorkflowRequest.RequestType.BORROW, Asset.Status.BORROWED),
            (WorkflowRequest.RequestType.ISSUE, Asset.Status.ISSUED),
        ):
            with self.subTest(request_type=request_type):
                asset = self.make_check_asset(f'R21-HOLD-{request_type}')
                task = self.new_task()
                request = self.execute_for_asset(asset, request_type, self.employee)
                self.assertEqual(request.status, WorkflowRequest.Status.DONE)
                asset.refresh_from_db()
                self.assertEqual(asset.status, expected_status)
                self.assertEqual(asset.current_holder_id, self.employee.id)
                self.scan(task, asset)
                self.assertEqual(
                    task.lines.get(asset=asset).result,
                    InventoryCheckLine.Result.STATUS_MISMATCH,
                )
                submit_check_task(task, self.operator)

                self.assert_rejected_without_side_effects(task, '不在可盘点状态')

                asset.refresh_from_db()
                request.refresh_from_db()
                self.assertEqual(asset.status, expected_status)
                self.assertEqual(asset.current_holder_id, self.employee.id)
                self.assertNotEqual(
                    asset.availability_state, Asset.AvailabilityState.AVAILABLE,
                )
                self.assertEqual(request.status, WorkflowRequest.Status.DONE)

    def test_other_non_countable_statuses_rejected_on_status_mismatch(self):
        blocked_statuses = [
            Asset.Status.PENDING_OUT,
            Asset.Status.PENDING_RETURN,
            Asset.Status.PENDING_INSPECTION,
            Asset.Status.INTERNAL_BORROW,
            Asset.Status.SHIPPED_OUT,
            Asset.Status.ASSEMBLED,
            Asset.Status.LOST,
        ]
        for index, status in enumerate(blocked_statuses):
            with self.subTest(status=status):
                asset = self.make_check_asset(
                    f'R21-NONCOUNT-{index}', status=Asset.Status.REPAIRING,
                )
                task = self.new_task()
                asset.status = status
                asset.save(update_fields=['status', 'updated_at'])
                self.scan(task, asset)
                self.assertEqual(
                    task.lines.get(asset=asset).result,
                    InventoryCheckLine.Result.STATUS_MISMATCH,
                )
                submit_check_task(task, self.operator)

                self.assert_rejected_without_side_effects(task, '不在可盘点状态')

                asset.refresh_from_db()
                self.assertEqual(asset.status, status)

    # ── 盘亏只记差异、不改资产 ──────────────────────────────
    def test_terminal_shortage_only_records_difference_without_changing_asset(self):
        asset = self.make_check_asset('R21-TERM-SHORTAGE')
        task = self.new_task()
        submit_check_task(task, self.operator, allow_bulk_shortage=True)
        self.assertEqual(
            task.lines.get(asset=asset).result,
            InventoryCheckLine.Result.SHORTAGE,
        )
        self.execute_for_asset(asset, WorkflowRequest.RequestType.SCRAP, self.keeper)
        asset.refresh_from_db()
        self.assertEqual(asset.status, Asset.Status.SCRAPPED)
        before = self.snapshot()

        _, adjustments = review_check_task(task, self.admin, REVIEW_NOTE)

        task.refresh_from_db()
        asset.refresh_from_db()
        self.assertEqual(task.status, InventoryCheckTask.Status.COMPLETED)
        self.assertEqual(len(adjustments), 1)
        self.assertEqual(adjustments[0].action, InventoryCheckAdjustment.Action.SHORTAGE)
        self.assertEqual(asset.status, Asset.Status.SCRAPPED)
        self.assertEqual(asset.availability_state, Asset.AvailabilityState.UNAVAILABLE)
        self.assertTrue(OperationAuditLog.objects.filter(
            action='inventory_check_completed', target_id=task.id,
        ).exists())
        self.assertTrue(Notification.objects.filter(
            recipient=self.admin, title='盘点任务已完成', related_object_id=str(task.id),
        ).exists())
        self.assertEqual(before['Asset'], list(Asset.objects.order_by('pk').values()))
        self.assertEqual(before['InventoryReservation'],
                         list(InventoryReservation.objects.order_by('pk').values()))
        self.assertEqual(before['AssetLifecycleEvent'],
                         list(AssetLifecycleEvent.objects.order_by('pk').values()))

    # ── 整单回滚与权限/HTTP ─────────────────────────────────
    def test_protected_row_rolls_back_earlier_valid_adjustments_in_same_review(self):
        protected = self.make_check_asset('R21-ROLLBACK-ZZZ')
        task = self.new_task()
        protected.status = Asset.Status.REPAIRING
        protected.save(update_fields=['status', 'updated_at'])
        valid = self.make_check_asset('R21-ROLLBACK-AAA')
        self.scan(task, valid)
        self.scan(task, protected)
        self.assertEqual(
            task.lines.get(asset=valid).result,
            InventoryCheckLine.Result.SURPLUS,
        )
        self.assertEqual(
            task.lines.get(asset=protected).result,
            InventoryCheckLine.Result.STATUS_MISMATCH,
        )
        submit_check_task(task, self.operator)
        # 让本条后续才遇到的资产进入活动预占，而前一条盘盈资产本身合法。
        protected.status = Asset.Status.IN_STOCK
        protected.save(update_fields=['status', 'updated_at'])
        self.new_request(protected, WorkflowRequest.RequestType.BORROW, self.employee)

        self.assert_rejected_without_side_effects(task, '有效预占')

        valid.refresh_from_db()
        protected.refresh_from_db()
        self.assertEqual(valid.status, Asset.Status.IN_STOCK)
        self.assertEqual(protected.availability_state, Asset.AvailabilityState.RESERVED)
        self.assertFalse(InventoryCheckAdjustment.objects.filter(asset=valid).exists())
        self.assertFalse(OperationAuditLog.objects.filter(
            action='inventory_check_completed', target_id=task.id,
        ).exists())

    def test_non_admin_cannot_review_pending_task(self):
        asset = self.make_check_asset('R21-PERMISSION')
        task = self.new_task()
        asset.location = self.location_b
        asset.save(update_fields=['warehouse', 'location', 'updated_at'])
        self.scan(task, asset)
        submit_check_task(task, self.operator)
        before = self.snapshot()

        for user in (self.operator, self.approver, self.employee):
            with self.subTest(user=user.username):
                with self.assertRaisesMessage(
                    InventoryCheckError, '只有系统管理员可以创建、复核或取消盘点任务',
                ):
                    review_check_task(task, user, REVIEW_NOTE)
                self.assertEqual(before, self.snapshot())

        self.client.force_login(self.operator)
        response = self.client.post(
            f'/api/inventory/inventory-checks/{task.id}/review/',
            {'review_note': REVIEW_NOTE},
        )
        self.assertEqual(response.status_code, 403)
        self.assertEqual(before, self.snapshot())
        task.refresh_from_db()
        self.assertEqual(task.status, InventoryCheckTask.Status.PENDING_REVIEW)

    def test_protected_review_returns_business_error_not_server_error(self):
        asset = self.make_check_asset('R21-HTTP-PROTECTED')
        task = self.new_task()
        self.execute_for_asset(asset, WorkflowRequest.RequestType.SALE, self.keeper)
        self.scan(task, asset)
        self.assertEqual(
            task.lines.get(asset=asset).result,
            InventoryCheckLine.Result.STATUS_MISMATCH,
        )
        submit_check_task(task, self.operator)
        before = self.snapshot()
        self.client.force_login(self.admin)

        response = self.client.post(
            f'/api/inventory/inventory-checks/{task.id}/review/',
            {'review_note': REVIEW_NOTE},
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn('最终状态', response.json()['detail'])
        self.assertEqual(before, self.snapshot())

        response = self.client.post(
            f'/inventory-checks/{task.id}/',
            # R22-P2-02：仅状态差异现在会先进入确认提示；带确认后仍须由守卫拒绝。
            {'action': 'review', 'review_note': REVIEW_NOTE, 'confirm_review': '1'},
            follow=True,
        )
        self.assertEqual(response.status_code, 200)
        messages = [str(message) for message in response.context['messages']]
        self.assertTrue(any('最终状态' in message for message in messages), messages)
        self.assertEqual(before, self.snapshot())

    # ── 既有状态校正对照不退化 ──────────────────────────────
    def test_state_correction_control_still_rejects_terminal_and_reserved(self):
        sold = self.make_check_asset('R21-CONTROL-SOLD')
        self.execute_for_asset(sold, WorkflowRequest.RequestType.SALE, self.keeper)
        sold.refresh_from_db()
        self.assertEqual(sold.status, Asset.Status.SOLD)
        before = self.snapshot()
        with self.assertRaisesMessage(AssetStateCorrectionError, '最终状态'):
            correct_asset_states(
                assets=[sold], to_status=Asset.Status.IN_STOCK, reason='R21 对照',
                actor=self.admin, warehouse=self.warehouse, location=self.location,
            )
        self.assertEqual(before, self.snapshot())

        reserved = self.make_check_asset('R21-CONTROL-RESERVED')
        self.new_request(reserved, WorkflowRequest.RequestType.BORROW, self.employee)
        reserved.refresh_from_db()
        self.assertEqual(reserved.availability_state, Asset.AvailabilityState.RESERVED)
        before = self.snapshot()
        with self.assertRaisesMessage(AssetStateCorrectionError, '有效预占'):
            correct_asset_states(
                assets=[reserved], to_status=Asset.Status.IN_STOCK, reason='R21 对照',
                actor=self.admin, warehouse=self.warehouse, location=self.location,
            )
        self.assertEqual(before, self.snapshot())
        self.assertEqual(InventoryReservation.objects.get(
            asset=reserved, status=InventoryReservation.Status.ACTIVE,
        ).status, InventoryReservation.Status.ACTIVE)

    def test_rejected_terminal_review_does_not_allow_asset_to_be_borrowed_again(self):
        asset = self.make_check_asset('R21-NO-REBORROW')
        task = self.new_task()
        self.execute_for_asset(asset, WorkflowRequest.RequestType.SALE, self.keeper)
        self.scan(task, asset)
        submit_check_task(task, self.operator)
        self.assert_rejected_without_side_effects(task, '最终状态')

        new_request = WorkflowRequest.objects.create(
            applicant=self.employee,
            request_type=WorkflowRequest.RequestType.BORROW,
            reason='R21 复核被拒后再次尝试借用',
            usage_location='R21 回归工位',
        )
        WorkflowRequestLine.objects.create(request=new_request, asset=asset, quantity=1)
        before = self.snapshot()
        with self.assertRaises(WorkflowError):
            submit_request(new_request, self.employee)
        self.assertEqual(before, self.snapshot())
        asset.refresh_from_db()
        self.assertEqual(asset.status, Asset.Status.SOLD)
        self.assertEqual(asset.availability_state, Asset.AvailabilityState.UNAVAILABLE)
        self.assertFalse(InventoryReservation.objects.filter(
            asset=asset, status=InventoryReservation.Status.ACTIVE,
        ).exists())
