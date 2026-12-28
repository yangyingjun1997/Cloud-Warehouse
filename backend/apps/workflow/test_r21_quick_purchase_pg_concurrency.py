"""R21-P1-09：真实 PostgreSQL 下快捷采购同 actor 同键两线程并发回归。

两线程各自独立数据库连接，Barrier(2) 同时进入 quick_purchase_receive：
- 只产生一套采购申请/订单/到货/入库单/流水及审计/通知/outbox；
- 库存只 +quantity（不是 +2×quantity）；
- 两线程都无异常，并返回同一个三元组（胜者创建，败者等待胜者提交后查回）；
- 串行重放 +0；不同 actor 同键各自 +1；同 actor 不同键各自 +1；无键兼容；
- 权限/业务验证不退化，失败零副作用；ID 为真实 UUID。
仅 PostgreSQL 跑；SQLite 下本文件整体 skip（串行/约束回归见
test_r21_quick_purchase_idempotency.py，SQLite 不能证明并发）。
"""

from concurrent.futures import ThreadPoolExecutor
from datetime import date
from threading import Barrier
from unittest import skipUnless
from uuid import UUID, uuid4

from django.contrib.auth import get_user_model
from django.db import close_old_connections, connection, connections
from django.test import TransactionTestCase, override_settings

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
from apps.workflow.services import WorkflowError, quick_purchase_receive

User = get_user_model()

ROUNDS = 5
QUANTITY = 5
INITIAL_STOCK = 20
UNIT_COST = '12.50'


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
    return {key: after.get(key, 0) - before.get(key, 0) for key in set(before) | set(after)}


@skipUnless(connection.vendor == 'postgresql', '需要 PostgreSQL 唯一约束/事务并发语义。')
@override_settings(
    DINGTALK_WEBHOOK='',
    DINGTALK_SECRET='',
    DINGTALK_APP_KEY='',
    DINGTALK_APP_SECRET='',
    DINGTALK_AGENT_ID='',
)
class QuickPurchasePostgreSQLConcurrencyTests(WarehouseTestFixture, TransactionTestCase):
    @classmethod
    def tearDownClass(cls):
        # 多线程用过连接；先关闭，避免 DROP DATABASE 报仍有会话。
        connections.close_all()
        super().tearDownClass()

    def setUp(self):
        self.operator = self.make_user(
            'r21_pg_qp_actor_a', groups=('warehouse_outbound', 'warehouse_staff'),
        )
        self.other_actor = self.make_user(
            'r21_pg_qp_actor_b', groups=('warehouse_outbound', 'warehouse_staff'),
        )
        self.nobody = self.make_user('r21_pg_qp_no_perm')
        self.warehouse = self.make_warehouse(name='R21 PG 快采仓', code='R21-PG-WH')
        self.location = Location.objects.create(
            warehouse=self.warehouse, code='R21-PG-A01', name='R21-PG-A01',
        )
        self.other_warehouse = self.make_warehouse(name='R21 PG 别仓', code='R21-PG-WH2')
        self.other_location = Location.objects.create(
            warehouse=self.other_warehouse, code='R21-PG-B01', name='R21-PG-B01',
        )
        self.stock = StockItem.objects.create(
            name='R21 PG 快采耗材', code='R21-PG-STOCK', quantity=INITIAL_STOCK,
            warehouse=self.warehouse, location=self.location,
        )
        # 线程内需要重新取 User 对象，避免跨线程共享连接状态。
        self.actor_a_id = self.operator.pk
        self.actor_b_id = self.other_actor.pk
        self.nobody_id = self.nobody.pk

    def _call(self, actor, key, *, quantity=QUANTITY, **overrides):
        kwargs = dict(
            actor=actor,
            stock_item=StockItem.objects.get(pk=self.stock.pk),
            quantity=quantity,
            unit_cost=UNIT_COST,
            supplier_name='R21 PG 供应商',
            warehouse=self.warehouse,
            location=self.location,
            received_date='2026-12-26',
            note='R21 PG 并发回归',
            client_operation_id=key,
        )
        kwargs.update(overrides)
        return quick_purchase_receive(**kwargs)

    def _serial(self, *, actor_id=None, key=None, quantity=QUANTITY, **overrides):
        actor = User.objects.get(pk=actor_id or self.actor_a_id)
        return self._call(actor, key, quantity=quantity, **overrides)

    def _race(self, callbacks):
        barrier = Barrier(len(callbacks))

        def run(callback):
            close_old_connections()
            try:
                barrier.wait(timeout=20)
                return callback()
            except Exception as exc:  # 返回主线程断言，不吞掉
                return exc
            finally:
                # 每个工作线程关闭自己打开的连接，避免测试库销毁时仍有会话占用。
                connections.close_all()

        with ThreadPoolExecutor(max_workers=len(callbacks)) as executor:
            futures = [executor.submit(run, cb) for cb in callbacks]
            return [future.result(timeout=120) for future in futures]

    def _race_same_key(self, key):
        def call(actor_id):
            actor = User.objects.get(pk=actor_id)
            request, order, receipt = self._call(actor, key)
            return (request.pk, order.pk, receipt.pk)

        return self._race([
            lambda: call(self.actor_a_id),
            lambda: call(self.actor_a_id),
        ])

    def _assert_single_set(self, delta, *, quantity=QUANTITY):
        self.assertEqual(delta, {
            'PurchaseRequest': 1, 'PurchaseRequestLine': 1,
            'PurchaseOrder': 1, 'PurchaseOrderLine': 1,
            'PurchaseReceipt': 1, 'PurchaseReceiptLine': 1,
            'InventoryTransaction': 1, 'PurchaseReceiptWorkflowRequest': 1,
            'WorkflowRequestLine': 1, 'OperationAuditLog': 2,
            'Notification': 1, 'DingTalkOutbox': 1,
        })

    # ── 主回归：>=5 轮同 actor 同键并发 ─────────────────────────────
    def test_same_actor_same_key_concurrent_rounds_produce_one_set(self):
        for round_no in range(1, ROUNDS + 1):
            with self.subTest(round=round_no):
                self.stock.refresh_from_db()
                before, stock_before = _counts(), self.stock.quantity
                key = uuid4()
                results = self._race_same_key(key)
                errors = [r for r in results if isinstance(r, Exception)]
                self.assertEqual(errors, [], f'round {round_no}: 两线程不应有异常')
                self.assertEqual(len(results), 2)
                self.assertEqual(results[0], results[1], f'round {round_no}: 应返回同一三元组')
                for pk in results[0]:
                    self.assertIsInstance(pk, UUID)
                delta = _delta(before, _counts())
                self._assert_single_set(delta)
                self.stock.refresh_from_db()
                self.assertEqual(
                    self.stock.quantity, stock_before + QUANTITY,
                    f'round {round_no}: 库存只能 +{QUANTITY}，不是 +2×{QUANTITY}',
                )
                receipt = PurchaseReceipt.objects.get(pk=results[0][2])
                self.assertEqual(receipt.received_by_id, self.actor_a_id)
                self.assertEqual(str(receipt.quick_operation_id), str(key))
                self.assertEqual(str(receipt.client_operation_id), str(key))
                self.assertEqual(receipt.order_id, results[0][1])
                self.assertEqual(receipt.order.purchase_request_id, results[0][0])
                self.assertEqual(receipt.inventory_request_id is not None, True)
                self.assertEqual(
                    PurchaseReceipt.objects.filter(
                        client_operation_id=key, received_by_id=self.actor_a_id,
                    ).count(), 1,
                )
                self.assertEqual(
                    PurchaseRequest.objects.filter(purchase_order__receipts__client_operation_id=key).count(), 1,
                )
                self.assertEqual(
                    InventoryTransaction.objects.filter(
                        request=receipt.inventory_request,
                        action=WorkflowRequest.RequestType.PURCHASE_RECEIPT,
                    ).count(), 1,
                )
                tx = InventoryTransaction.objects.get(request=receipt.inventory_request)
                self.assertEqual(tx.quantity, QUANTITY)
                self.assertEqual(tx.stock_quantity_after - tx.stock_quantity_before, QUANTITY)
                self.assertEqual(tx.stock_quantity_after, self.stock.quantity)
                # 无半套单据：每个采购申请/订单都恰有 1 个订单/1 张到货/1 张入库单。
                for purchase_request in PurchaseRequest.objects.all():
                    self.assertEqual(PurchaseOrder.objects.filter(purchase_request=purchase_request).count(), 1)
                for order in PurchaseOrder.objects.all():
                    self.assertEqual(order.receipts.count(), 1)
                    self.assertEqual(order.lines.count(), 1)
                for pr in PurchaseReceipt.objects.all():
                    self.assertEqual(pr.lines.count(), 1)
                    self.assertEqual(WorkflowRequest.objects.filter(
                        purchase_receipt=pr,
                    ).count(), 1)
        # 5 轮后库存 = 20 + 5×5 = 45。
        self.stock.refresh_from_db()
        self.assertEqual(self.stock.quantity, INITIAL_STOCK + ROUNDS * QUANTITY)

    # ── 串行同键重放 ────────────────────────────────────────────────
    def test_serial_replay_same_key_changes_nothing(self):
        key = uuid4()
        first = self._serial(key=key)
        self.stock.refresh_from_db()
        before, stock_before = _counts(), self.stock.quantity
        second = self._serial(key=key)
        third = self._serial(key=key)
        for replay in (second, third):
            self.assertEqual(tuple(o.pk for o in replay), tuple(o.pk for o in first))
        self.assertEqual(_delta(before, _counts()), {name: 0 for name in before})
        self.stock.refresh_from_db()
        self.assertEqual(self.stock.quantity, stock_before)
        self.assertEqual(self.stock.quantity, INITIAL_STOCK + QUANTITY)

    # ── 不同 actor 同键 / 同 actor 不同键 ──────────────────────────
    def test_different_actors_same_key_each_succeed(self):
        key = uuid4()
        before, stock_before = _counts(), self.stock.quantity
        first = self._serial(actor_id=self.actor_a_id, key=key)
        second = self._serial(actor_id=self.actor_b_id, key=key)
        self.assertNotEqual(first[0].pk, second[0].pk)
        self.assertNotEqual(first[2].pk, second[2].pk)
        self.assertEqual(first[2].received_by_id, self.actor_a_id)
        self.assertEqual(second[2].received_by_id, self.actor_b_id)
        delta = _delta(before, _counts())
        self.assertEqual(delta, {
            'PurchaseRequest': 2, 'PurchaseRequestLine': 2,
            'PurchaseOrder': 2, 'PurchaseOrderLine': 2,
            'PurchaseReceipt': 2, 'PurchaseReceiptLine': 2,
            'InventoryTransaction': 2, 'PurchaseReceiptWorkflowRequest': 2,
            'WorkflowRequestLine': 2, 'OperationAuditLog': 4,
            'Notification': 2, 'DingTalkOutbox': 2,
        })
        self.stock.refresh_from_db()
        self.assertEqual(self.stock.quantity, stock_before + 2 * QUANTITY)

    def test_different_actors_same_key_concurrent_each_succeed(self):
        key = uuid4()
        before, stock_before = _counts(), self.stock.quantity

        def call(actor_id):
            actor = User.objects.get(pk=actor_id)
            request, order, receipt = self._call(actor, key)
            return (request.pk, order.pk, receipt.pk)

        results = self._race([
            lambda: call(self.actor_a_id),
            lambda: call(self.actor_b_id),
        ])
        self.assertEqual([r for r in results if isinstance(r, Exception)], [])
        self.assertEqual(len({r[2] for r in results}), 2)
        delta = _delta(before, _counts())
        self.assertEqual(delta['PurchaseRequest'], 2)
        self.assertEqual(delta['PurchaseOrder'], 2)
        self.assertEqual(delta['PurchaseReceipt'], 2)
        self.assertEqual(delta['InventoryTransaction'], 2)
        self.assertEqual(delta['Notification'], 2)
        self.assertEqual(delta['DingTalkOutbox'], 2)
        self.assertEqual(delta['OperationAuditLog'], 4)
        self.stock.refresh_from_db()
        self.assertEqual(self.stock.quantity, stock_before + 2 * QUANTITY)

    def test_same_actor_different_keys_each_succeed(self):
        before, stock_before = _counts(), self.stock.quantity
        first = self._serial(key=uuid4())
        second = self._serial(key=uuid4())
        self.assertNotEqual(first[2].pk, second[2].pk)
        self.assertNotEqual(first[1].pk, second[1].pk)
        delta = _delta(before, _counts())
        self.assertEqual(delta['PurchaseRequest'], 2)
        self.assertEqual(delta['PurchaseOrder'], 2)
        self.assertEqual(delta['PurchaseReceipt'], 2)
        self.assertEqual(delta['InventoryTransaction'], 2)
        self.stock.refresh_from_db()
        self.assertEqual(self.stock.quantity, stock_before + 2 * QUANTITY)

    # ── 无键兼容 ────────────────────────────────────────────────────
    def test_no_key_calls_are_still_allowed(self):
        before, stock_before = _counts(), self.stock.quantity
        first = self._serial(key=None)
        second = self._serial(key=None)
        self.assertNotEqual(first[2].pk, second[2].pk)
        self.assertIsNone(first[2].quick_operation_id)
        self.assertIsNone(second[2].quick_operation_id)
        self.assertIsNone(first[2].client_operation_id)
        delta = _delta(before, _counts())
        self.assertEqual(delta['PurchaseReceipt'], 2)
        self.assertEqual(delta['PurchaseOrder'], 2)
        self.assertEqual(delta['InventoryTransaction'], 2)
        self.stock.refresh_from_db()
        self.assertEqual(self.stock.quantity, stock_before + 2 * QUANTITY)

    # ── 权限/业务验证不退化 ─────────────────────────────────────────
    def test_permission_and_business_validation_unchanged(self):
        before, stock_before = _counts(), self.stock.quantity
        with self.assertRaises(WorkflowError):
            self._serial(actor_id=self.nobody_id, key=uuid4())
        for overrides in (
            {'quantity': 0}, {'quantity': -2}, {'unit_cost': '-1'},
            {'received_date': '2026/12/26'},
            {'warehouse': self.other_warehouse},
        ):
            with self.subTest(overrides=overrides):
                with self.assertRaises(WorkflowError):
                    self._serial(key=uuid4(), **overrides)
        self.assertEqual(_delta(before, _counts()), {name: 0 for name in before})
        self.stock.refresh_from_db()
        self.assertEqual(self.stock.quantity, stock_before)

    def test_invalid_key_rejected_without_side_effects(self):
        before, stock_before = _counts(), self.stock.quantity
        with self.assertRaises(WorkflowError):
            self._serial(key='not-a-uuid')
        self.assertEqual(_delta(before, _counts()), {name: 0 for name in before})
        self.stock.refresh_from_db()
        self.assertEqual(self.stock.quantity, stock_before)

    # ── 唯一约束事实 / 败者不留下半套 ───────────────────────────────
    def test_constraint_exists_on_received_by_and_quick_operation_id(self):
        # 条件唯一约束在 PostgreSQL 上是部分唯一索引（pg_indexes/pg_index）。
        with connection.cursor() as cur:
            cur.execute(
                "SELECT indexdef FROM pg_indexes "
                "WHERE tablename = 'workflow_purchasereceipt' AND indexname = %s",
                ('unique_purchase_receipt_quick_operation',),
            )
            row = cur.fetchone()
        self.assertIsNotNone(row, '缺少同 actor + 同键的条件唯一约束')
        definition = row[0].lower()
        self.assertIn('unique', definition)
        self.assertIn('(received_by_id, quick_operation_id)', definition)
        self.assertIn('where (quick_operation_id is not null)', definition)
        # 既有 (order, client_operation_id) 约束仍在，语义不变。
        with connection.cursor() as cur:
            cur.execute(
                "SELECT count(*) FROM pg_indexes "
                "WHERE tablename = 'workflow_purchasereceipt' AND indexname = %s",
                ('unique_purchase_receipt_client_operation',),
            )
            self.assertEqual(cur.fetchone()[0], 1)

    def test_replay_after_rollback_leaves_key_free_for_next_attempt(self):
        """事务回滚不留下“已占用”键：首次失败后同键可成功，且只成功一次。"""
        key = uuid4()
        before, stock_before = _counts(), self.stock.quantity
        # 库位不属于仓库：在已有的采购申请/订单写入之后才失败，整体回滚。
        with self.assertRaises(WorkflowError):
            self._serial(key=key, warehouse=self.other_warehouse)
        self.assertEqual(_delta(before, _counts()), {name: 0 for name in before})
        self.assertFalse(PurchaseReceipt.objects.filter(quick_operation_id=key).exists())
        request, order, receipt = self._serial(key=key)
        self.stock.refresh_from_db()
        self.assertEqual(self.stock.quantity, stock_before + QUANTITY)
        self.assertEqual(str(receipt.quick_operation_id), str(key))
        self._assert_single_set(_delta(before, _counts()))
        self.assertEqual(receipt.order.purchase_request_id, request.pk)
        self.assertEqual(receipt.order_id, order.pk)

    def test_integrity_conflict_full_rollback_then_returns_committed_receipt(self):
        """确定性地走到 IntegrityError 分支：跳过事务外预查，让到货单写入撞约束。

        断言败者路径在 PostgreSQL 上：外层 atomic 整体回滚（不留采购申请/订单/
        到货/流水/审计/通知/outbox），连接可用，随后查回胜者已提交的三元组。
        """
        from unittest.mock import patch

        import apps.workflow.services as services

        key = uuid4()
        first = self._serial(key=key)
        self.stock.refresh_from_db()
        before, stock_before = _counts(), self.stock.quantity
        real_replay = services._quick_purchase_replay
        calls = []

        def miss_first_then_replay(actor, operation_id):
            calls.append(operation_id)
            if len(calls) == 1:
                return None  # 模拟两个事务都先查不到对方回执
            return real_replay(actor, operation_id)

        with patch.object(services, '_quick_purchase_replay', side_effect=miss_first_then_replay):
            second = self._serial(key=key)

        self.assertEqual(len(calls), 2, '应走过 IntegrityError 捕获后的重查分支')
        self.assertEqual(tuple(o.pk for o in second), tuple(o.pk for o in first))
        self.assertEqual(_delta(before, _counts()), {name: 0 for name in before})
        self.stock.refresh_from_db()
        self.assertEqual(self.stock.quantity, stock_before)
        # 连接仍然可用（没有 broken transaction）。
        self.assertEqual(PurchaseReceipt.objects.count(), 1)
        self.assertEqual(PurchaseRequest.objects.count(), 1)
        self.assertEqual(PurchaseOrder.objects.count(), 1)
        self.assertEqual(InventoryTransaction.objects.count(), 1)
