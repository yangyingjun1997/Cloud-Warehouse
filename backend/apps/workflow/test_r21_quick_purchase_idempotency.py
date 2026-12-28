"""R21-P1-09：快捷采购幂等（SQLite 可跑的串行/约束回归）。

真实 PostgreSQL 的两线程并发专项在同目录
test_r21_quick_purchase_pg_concurrency.py。本文件不 skip，SQLite/PG 都能跑：
- 串行同键重放返回同一三元组、库存与各类记录不增加；
- 不同 actor 同键各自成功（actor 维度）；同 actor 不同键各自成功；
- 无键（None）旧调用兼容，不被新约束当冲突；
- 数据库约束直接探针：同 actor+quick_operation_id 唯一，NULL 不冲突；
- 权限/数量/单价/日期/仓库库位验证不退化，失败零副作用；
- 既有 (order, client_operation_id) 约束语义不变。
"""

from uuid import UUID, uuid4

from django.db import IntegrityError, transaction
from django.test import TestCase

from apps.common.models import OperationAuditLog
from apps.common.testing.fixtures import WarehouseTestFixture
from apps.inventory.models import Location, StockItem
from apps.notifications.models import DingTalkOutbox, Notification
from apps.workflow.models import (
    InventoryTransaction,
    PurchaseOrder,
    PurchaseOrderLine,
    PurchaseReceipt,
    PurchaseReceiptLine,
    PurchaseRequest,
    PurchaseRequestLine,
    WorkflowRequest,
    WorkflowRequestLine,
)
from apps.workflow.services import (
    WorkflowError,
    quick_purchase_receive,
)


def _counts():
    return {
        'PurchaseRequest': PurchaseRequest.objects.count(),
        'PurchaseRequestLine': PurchaseRequestLine.objects.count(),
        'PurchaseOrder': PurchaseOrder.objects.count(),
        'PurchaseOrderLine': PurchaseOrderLine.objects.count(),
        'PurchaseReceipt': PurchaseReceipt.objects.count(),
        'PurchaseReceiptLine': PurchaseReceiptLine.objects.count(),
        'InventoryTransaction': InventoryTransaction.objects.count(),
        'PurchaseReceiptWorkflowRequest': WorkflowRequest.objects.filter(
            request_type=WorkflowRequest.RequestType.PURCHASE_RECEIPT,
        ).count(),
        'WorkflowRequestLine': WorkflowRequestLine.objects.count(),
        'OperationAuditLog': OperationAuditLog.objects.count(),
        'Notification': Notification.objects.count(),
        'DingTalkOutbox': DingTalkOutbox.objects.count(),
    }


def _delta(before, after):
    keys = set(before) | set(after)
    return {key: after.get(key, 0) - before.get(key, 0) for key in keys}


class QuickPurchaseIdempotencyRegressionTests(WarehouseTestFixture, TestCase):
    def setUp(self):
        self.operator = self.make_user(
            'r21_qp_actor_a', groups=('warehouse_outbound', 'warehouse_staff'),
        )
        self.other_actor = self.make_user(
            'r21_qp_actor_b', groups=('warehouse_outbound', 'warehouse_staff'),
        )
        self.nobody = self.make_user('r21_qp_no_perm')
        self.warehouse = self.make_warehouse(name='R21 快采仓', code='R21-QP-WH')
        self.location = Location.objects.create(
            warehouse=self.warehouse, code='R21-A-01', name='R21-A-01',
        )
        self.other_warehouse = self.make_warehouse(name='R21 别仓', code='R21-QP-WH2')
        self.other_location = Location.objects.create(
            warehouse=self.other_warehouse, code='R21-B-01', name='R21-B-01',
        )
        self.stock = StockItem.objects.create(
            name='R21 快采耗材', code='R21-QP-STOCK', quantity=20,
            warehouse=self.warehouse, location=self.location,
        )

    def _call(self, *, actor=None, key=None, quantity=5, unit_cost='12.50', **overrides):
        kwargs = dict(
            actor=actor or self.operator,
            stock_item=self.stock,
            quantity=quantity,
            unit_cost=unit_cost,
            supplier_name='R21 供应商',
            warehouse=self.warehouse,
            location=self.location,
            received_date='2026-12-26',
            note='R21 快采幂等回归',
            client_operation_id=key,
        )
        kwargs.update(overrides)
        return quick_purchase_receive(**kwargs)

    def test_serial_replay_returns_same_triplet_without_new_rows(self):
        key = uuid4()
        first = self._call(key=key)
        self.assertEqual(len(first), 3)
        request, order, receipt = first
        self.stock.refresh_from_db()
        before, stock_before = _counts(), self.stock.quantity
        second = self._call(key=key)

        self.assertEqual(first[0].pk, second[0].pk)
        self.assertEqual(first[1].pk, second[1].pk)
        self.assertEqual(first[2].pk, second[2].pk)
        self.assertEqual(_delta(before, _counts()), {name: 0 for name in before})
        self.stock.refresh_from_db()
        self.stock.refresh_from_db()
        self.assertEqual(self.stock.quantity, stock_before)
        self.assertEqual(self.stock.quantity, 25)
        self.assertEqual(receipt.order_id, order.pk)
        self.assertEqual(receipt.order.purchase_request_id, request.pk)
        self.assertEqual(str(receipt.client_operation_id), str(key))
        self.assertEqual(str(receipt.quick_operation_id), str(key))

    def test_replay_after_result_changed_returns_original_receipt(self):
        key = uuid4()
        request, order, receipt = self._call(key=key)
        self.stock.refresh_from_db()
        before, stock_before = _counts(), self.stock.quantity
        second = self._call(key=key, quantity=1, unit_cost='99', actor=self.operator)
        self.assertEqual((request.pk, order.pk, receipt.pk),
                         (second[0].pk, second[1].pk, second[2].pk))
        self.assertEqual(_delta(before, _counts()), {name: 0 for name in before})
        self.stock.refresh_from_db()
        self.assertEqual(self.stock.quantity, stock_before)

    def test_different_actors_same_key_each_succeed(self):
        key = uuid4()
        before, stock_before = _counts(), self.stock.quantity
        request_a, order_a, receipt_a = self._call(actor=self.operator, key=key)
        request_b, order_b, receipt_b = self._call(actor=self.other_actor, key=key)
        self.assertNotEqual(request_a.pk, request_b.pk)
        self.assertNotEqual(order_a.pk, order_b.pk)
        self.assertNotEqual(receipt_a.pk, receipt_b.pk)
        self.assertEqual(receipt_a.received_by_id, self.operator.pk)
        self.assertEqual(receipt_b.received_by_id, self.other_actor.pk)
        self.assertEqual(str(receipt_a.quick_operation_id), str(key))
        self.assertEqual(str(receipt_b.quick_operation_id), str(key))
        self.assertEqual(_delta(before, _counts()), {
            'PurchaseRequest': 2, 'PurchaseRequestLine': 2,
            'PurchaseOrder': 2, 'PurchaseOrderLine': 2,
            'PurchaseReceipt': 2, 'PurchaseReceiptLine': 2,
            'InventoryTransaction': 2, 'PurchaseReceiptWorkflowRequest': 2,
            'WorkflowRequestLine': 2, 'OperationAuditLog': 4,
            'Notification': 2, 'DingTalkOutbox': 2,
        })
        self.stock.refresh_from_db()
        self.assertEqual(self.stock.quantity, stock_before + 2 * 5)

    def test_same_actor_different_keys_each_succeed(self):
        before, stock_before = _counts(), self.stock.quantity
        first = self._call(key=uuid4())
        second = self._call(key=uuid4())
        self.assertNotEqual(first[2].pk, second[2].pk)
        self.assertNotEqual(first[1].pk, second[1].pk)
        self.assertEqual(_delta(before, _counts()), {
            'PurchaseRequest': 2, 'PurchaseRequestLine': 2,
            'PurchaseOrder': 2, 'PurchaseOrderLine': 2,
            'PurchaseReceipt': 2, 'PurchaseReceiptLine': 2,
            'InventoryTransaction': 2, 'PurchaseReceiptWorkflowRequest': 2,
            'WorkflowRequestLine': 2, 'OperationAuditLog': 4,
            'Notification': 2, 'DingTalkOutbox': 2,
        })
        self.stock.refresh_from_db()
        self.assertEqual(self.stock.quantity, stock_before + 2 * 5)

    def test_no_key_calls_are_unchanged_and_do_not_conflict(self):
        before, stock_before = _counts(), self.stock.quantity
        first = self._call(key=None)
        second = self._call(key=None)
        self.assertNotEqual(first[2].pk, second[2].pk)
        self.assertIsNone(first[2].quick_operation_id)
        self.assertIsNone(first[2].client_operation_id)
        self.assertIsNone(second[2].quick_operation_id)
        self.assertEqual(_delta(before, _counts())['PurchaseReceipt'], 2)
        self.assertEqual(_delta(before, _counts())['PurchaseOrder'], 2)
        self.assertEqual(_delta(before, _counts())['InventoryTransaction'], 2)
        self.stock.refresh_from_db()
        self.assertEqual(self.stock.quantity, stock_before + 2 * 5)

    def test_ids_are_real_uuids(self):
        request, order, receipt = self._call(key=uuid4())
        for obj in (request, order, receipt, receipt.inventory_request):
            self.assertIsInstance(obj.pk, UUID)
        self.assertIsInstance(receipt.inventory_request_id, UUID)

    def test_database_constraint_rejects_same_actor_and_key_on_another_order(self):
        from datetime import date

        key = uuid4()
        _request_a, order_a, receipt_a = self._call(key=key)
        _request_b, order_b, receipt_b = self._call(key=uuid4())
        # 旧约束维度 (order, client_operation_id) 允许换订单同键；新约束必须拦住。
        with self.assertRaises(IntegrityError) as ctx:
            with transaction.atomic():
                PurchaseReceipt.objects.create(
                    order=order_b,
                    received_by=self.operator,
                    received_date=date(2026, 12, 26),
                    client_operation_id=key,
                    quick_operation_id=key,
                )
        message = str(ctx.exception)
        self.assertTrue(
            'unique_purchase_receipt_quick_operation' in message
            or ('quick_operation_id' in message and 'UNIQUE' in message.upper()),
            message,
        )
        # 失败探针已随 savepoint 回滚，不留下到货单，原单仍是唯一一张。
        self.assertEqual(PurchaseReceipt.objects.count(), 2)
        self.assertEqual(
            PurchaseReceipt.objects.filter(received_by=self.operator).exclude(
                pk__in=[receipt_a.pk, receipt_b.pk],
            ).count(),
            0,
        )
        # 同 actor 同键但 quick_operation_id 为 NULL 的普通到货登记不受新约束影响。
        with transaction.atomic():
            ordinary = PurchaseReceipt.objects.create(
                order=order_a, received_by=self.operator,
                received_date=date(2026, 12, 26), client_operation_id=None,
            )
        self.assertIsNone(ordinary.quick_operation_id)
        self.assertEqual(
            PurchaseReceipt.objects.filter(quick_operation_id__isnull=True).count(), 1,
        )

    def test_invalid_key_keeps_business_error_and_no_side_effects(self):
        before, stock_before = _counts(), self.stock.quantity
        for bad in ('not-a-uuid', '123', '00000000-0000-0000-0000-00000000000g'):
            with self.subTest(bad=bad):
                with self.assertRaises(WorkflowError):
                    self._call(key=bad)
        self.assertEqual(_delta(before, _counts()), {name: 0 for name in before})
        self.stock.refresh_from_db()
        self.assertEqual(self.stock.quantity, stock_before)

    def test_permission_validation_not_degraded(self):
        before, stock_before = _counts(), self.stock.quantity
        with self.assertRaises(WorkflowError):
            self._call(actor=self.nobody, key=uuid4())
        self.assertEqual(_delta(before, _counts()), {name: 0 for name in before})
        self.stock.refresh_from_db()
        self.assertEqual(self.stock.quantity, stock_before)

    def test_business_validations_not_degraded_and_failure_is_atomic(self):
        before, stock_before = _counts(), self.stock.quantity
        cases = [
            {'quantity': 0},
            {'quantity': -1},
            {'quantity': 'abc'},
            {'unit_cost': '-1'},
            {'unit_cost': 'abc'},
            {'received_date': '2026/12/26'},
            {'warehouse': self.other_warehouse},  # 库位不属于仓库
            {'location': self.other_location},
            {'stock_item': None},
        ]
        for overrides in cases:
            with self.subTest(overrides=overrides):
                with self.assertRaises(WorkflowError):
                    self._call(key=uuid4(), **overrides)
        # 到货阶段才失败的情况也在事务内整体回滚：不能残留申请/订单。
        self.assertEqual(_delta(before, _counts()), {name: 0 for name in before})
        self.stock.refresh_from_db()
        self.assertEqual(self.stock.quantity, stock_before)

    def test_ordinary_receipt_semantics_unchanged(self):
        """普通到货登记仍只写入 client_operation_id，不被快捷约束占用。"""
        from datetime import date, timedelta

        from apps.workflow.services import (
            approve_purchase_request, create_purchase_order, place_purchase_order,
            receive_purchase_order,
        )

        employee = self.make_employee('r21_qp_emp')
        approver = self.make_user('r21_qp_approver', groups=('warehouse_approval',))
        purchase_request = PurchaseRequest.objects.create(
            applicant=employee, reason='R21 普通到货回归',
            status=PurchaseRequest.Status.PENDING_APPROVAL,
        )
        purchase_request.lines.create(
            stock_item=self.stock, name_snapshot=self.stock.name,
            code_snapshot=self.stock.code, management_mode='耗材配件',
            quantity=4, unit='个', reference_unit_cost='10.00',
        )
        approve_purchase_request(purchase_request, approver, '同意')
        order = create_purchase_order(purchase_request, self.operator)
        place_purchase_order(order, self.operator, date.today() + timedelta(days=7), '下达')
        line_id = str(order.lines.get().id)
        key = uuid4()
        before = self.stock.quantity
        receipt = receive_purchase_order(
            order, self.operator, {line_id: 2}, self.warehouse, self.location,
            client_operation_id=key,
        )
        self.assertIsNone(receipt.quick_operation_id)
        self.assertEqual(str(receipt.client_operation_id), str(key))
        replay = receive_purchase_order(
            order, self.operator, {line_id: 2}, self.warehouse, self.location,
            client_operation_id=key,
        )
        self.assertEqual(replay.pk, receipt.pk)
        self.stock.refresh_from_db()
        self.assertEqual(self.stock.quantity, before + 2)
