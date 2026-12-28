"""R23-P1-01：PostgreSQL 上采购到货红冲回归。

背景：PurchaseReceipt.inventory_request 是 null=True 的 OneToOne，
select_for_update() + select_related('order', 'inventory_request') 会生成
LEFT OUTER JOIN，PostgreSQL 拒绝对可空外连接一侧加 FOR UPDATE
（FeatureNotSupported）。修复后只锁到货单行（of=('self',)），仍保持并发
重复红冲的串行化。本文件只在 PostgreSQL 上运行；SQLite 下整体 skip。
"""

from concurrent.futures import ThreadPoolExecutor
from datetime import date
from threading import Barrier
from unittest import skipUnless

from django.contrib.auth import get_user_model
from django.db import close_old_connections, connection, connections
from django.test import TestCase, TransactionTestCase, override_settings
from django.test.utils import CaptureQueriesContext

from apps.common.models import OperationAuditLog
from apps.common.testing.fixtures import WarehouseTestFixture
from apps.inventory.models import Asset, Location, StockItem
from apps.workflow.models import (
    InventoryTransaction,
    PurchaseReceipt,
    WorkflowRequest,
    WorkflowRequestLine,
)
from apps.workflow.reversal_services import (
    ReversalError,
    is_reversal_generated_request,
    reverse_purchase_receipt,
    reverse_workflow_request,
)
from apps.workflow.services import (
    approve_purchase_request,
    create_purchase_draft,
    create_purchase_order,
    place_purchase_order,
    receive_purchase_order,
    submit_purchase_request,
)

User = get_user_model()
REASON = 'R23 隔离 PG 回归：纠正登记错误'
ROUNDS = 3


class PurchaseReceiptReversalFixture(WarehouseTestFixture):
    """复用真实服务构造采购到货单，与 test_r21_reversal_guard 同路径。"""

    def setUp(self):
        super().setUp()
        self.admin = self.make_user('r23-admin', is_superuser=True)
        self.approver = self.make_user('r23-approver', groups=('warehouse_approval',))
        self.keeper = self.make_user('r23-keeper', groups=('warehouse_outbound',))
        self.manager = self.make_user('r23-manager', groups=('warehouse_entry',))
        self.category = self.make_category(name='R23 回归分类', code='R23-CAT')
        self.asset_type = self.make_item_type(
            name='R23 回归设备', code='R23-ASSET', category=self.category,
        )
        self.asset_type.is_serialized = True
        self.asset_type.unit = '台'
        self.asset_type.save(update_fields=['is_serialized', 'unit'])
        self.stock_type = self.make_item_type(
            name='R23 回归耗材', code='R23-STOCK', category=self.category,
        )
        self.warehouse = self.make_warehouse(name='R23 回归仓', code='R23-WH')
        self.location = Location.objects.create(
            warehouse=self.warehouse, name='R23 回归位', code='R23-LOC',
        )

    def make_stock(self, quantity=20, code='R23-STK-1'):
        return StockItem.objects.create(
            name='R23 回归耗材', code=code, item_type=self.stock_type,
            warehouse=self.warehouse, location=self.location,
            quantity=quantity, unit='个', unit_cost='12.50',
        )

    def receive_purchase(self, *, selection, quantity):
        purchase_request = create_purchase_draft(
            self.manager, [selection], reason='R23 回归采购',
        )
        submit_purchase_request(purchase_request, self.manager)
        approve_purchase_request(purchase_request, self.approver, '同意采购')
        order = create_purchase_order(purchase_request, self.manager)
        place_purchase_order(order, self.manager, date.today(), '下达采购')
        line = order.lines.get()
        receipt = receive_purchase_order(
            order, self.keeper, {str(line.id): quantity},
            self.warehouse, self.location,
            received_date=date.today(), note='R23 回归到货',
            client_operation_id=None,
        )
        receipt.refresh_from_db()
        return receipt

    def receive_stock(self, quantity=3, initial=20, code='R23-STK-1'):
        stock = self.make_stock(quantity=initial, code=code)
        receipt = self.receive_purchase(
            selection={
                'source_type': 'stock_item',
                'source_id': stock.id,
                'quantity': quantity,
            },
            quantity=quantity,
        )
        stock.refresh_from_db()
        return stock, receipt

    def receive_asset(self, quantity=2):
        return self.receive_purchase(
            selection={
                'source_type': 'item_type',
                'source_id': self.asset_type.id,
                'quantity': quantity,
            },
            quantity=quantity,
        )

    def snapshot(self):
        return {
            'stock': list(StockItem.objects.order_by('pk').values()),
            'requests': list(WorkflowRequest.objects.order_by('pk').values()),
            'request_lines': list(WorkflowRequestLine.objects.order_by('pk').values()),
            'receipts': list(PurchaseReceipt.objects.order_by('pk').values()),
            'transactions': list(InventoryTransaction.objects.order_by('pk').values()),
            'audit': list(OperationAuditLog.objects.order_by('pk').values()),
            'assets': list(Asset.objects.order_by('pk').values()),
        }


@skipUnless(connection.vendor == 'postgresql', '需要 PostgreSQL 外连接锁语义。')
@override_settings(
    DINGTALK_WEBHOOK='',
    DINGTALK_SECRET='',
    DINGTALK_APP_KEY='',
    DINGTALK_APP_SECRET='',
    DINGTALK_AGENT_ID='',
)
class PurchaseReceiptReversalPostgreSQLTests(
    PurchaseReceiptReversalFixture, TestCase,
):
    """真实调用 reverse_purchase_receipt，不做 mock。"""

    def test_query_locks_only_receipt_row_despite_nullable_outer_join(self):
        self.stock, self.receipt = self.receive_stock(quantity=3, initial=20)
        with CaptureQueriesContext(connection) as captured:
            self.red = reverse_purchase_receipt(self.receipt, self.admin, REASON)

        receipt_locks = [
            query['sql'] for query in captured.captured_queries
            if 'FOR UPDATE' in query['sql']
            and 'FROM "workflow_purchasereceipt"' in query['sql']
        ]
        self.assertEqual(len(receipt_locks), 1, receipt_locks)
        lock_sql = receipt_locks[0]
        # 可空外连接仍在，但 FOR UPDATE 只指向到货单表；PostgreSQL 接受。
        self.assertIn('LEFT OUTER JOIN "workflow_workflowrequest"', lock_sql)
        self.assertIn('FOR UPDATE OF "workflow_purchasereceipt"', lock_sql)
        self.assertNotIn('FOR UPDATE OF "workflow_workflowrequest"', lock_sql)
        self.assertNotIn('FOR UPDATE OF "workflow_purchaseorder"', lock_sql)
        self.red.refresh_from_db()
        self.assertEqual(self.red.request_type, WorkflowRequest.RequestType.ISSUE)

    def test_stock_receipt_reversal_completes_with_existing_semantics(self):
        self.stock, self.receipt = self.receive_stock(quantity=3, initial=20)
        self.assertEqual(self.stock.quantity, 23)
        inv = self.receipt.inventory_request
        self.assertIsNotNone(inv)

        red = reverse_purchase_receipt(self.receipt, self.admin, REASON)
        red.refresh_from_db()
        self.stock.refresh_from_db()
        self.receipt.refresh_from_db()

        # 红字出库单：issue/done、原因带原到货单号、沿用关联入库单的申请人/部门。
        self.assertEqual(red.request_type, WorkflowRequest.RequestType.ISSUE)
        self.assertEqual(red.status, WorkflowRequest.Status.DONE)
        self.assertIsNone(red.reversed_at)
        self.assertIsNone(red.reversed_by_id)
        self.assertIn(f'【红冲】{self.receipt.receipt_no}：{REASON}', red.reason)
        self.assertEqual(red.applicant_id, inv.applicant_id)
        self.assertEqual(red.department_id, inv.department_id)
        self.assertEqual(red.lines.count(), 1)
        red_line = red.lines.get()
        self.assertEqual(red_line.stock_item_id, self.stock.id)
        self.assertEqual(red_line.quantity, 3)

        # 库存扣回 + 红字出库流水。
        self.assertEqual(self.stock.quantity, 20)
        tx = InventoryTransaction.objects.get(request=red)
        self.assertEqual(tx.action, WorkflowRequest.RequestType.ISSUE)
        self.assertEqual(tx.stock_item_id, self.stock.id)
        self.assertEqual(tx.quantity, 3)
        self.assertEqual(tx.stock_quantity_before, 23)
        self.assertEqual(tx.stock_quantity_after, 20)
        self.assertEqual(str(tx.cost_amount), '37.50')
        self.assertIn(self.receipt.receipt_no, tx.comment)
        self.assertIn(REASON, tx.comment)
        self.assertEqual(
            InventoryTransaction.objects.filter(request=inv).count(), 1,
        )
        self.assertEqual(
            InventoryTransaction.objects.filter(request=inv).get().action,
            WorkflowRequest.RequestType.PURCHASE_RECEIPT,
        )

        # 原到货单：标记已红冲、双向关联、原因/操作人正确；原入库单未被改写。
        self.assertIsNotNone(self.receipt.reversed_at)
        self.assertEqual(self.receipt.reversed_by_id, self.admin.id)
        self.assertEqual(self.receipt.reverse_reason, REASON)
        self.assertEqual(self.receipt.reverse_request_id, red.id)
        self.assertEqual(
            list(red.reversed_purchase_receipts.all()), [self.receipt],
        )
        self.assertEqual(self.receipt.inventory_request_id, inv.id)
        inv.refresh_from_db()
        self.assertEqual(inv.status, WorkflowRequest.Status.DONE)
        self.assertIsNone(inv.reversed_at)

        # 操作审计。
        audit = OperationAuditLog.objects.get(
            action='purchase_receipt_reversed',
            target_model='workflow.purchasereceipt',
            target_id=self.receipt.pk,
        )
        self.assertEqual(audit.actor_id, self.admin.id)
        self.assertEqual(audit.actor_username, self.admin.get_username())
        self.assertIn(f'红冲到货单 {self.receipt.receipt_no}', audit.summary)
        self.assertIn(red.request_no, audit.summary)
        self.assertEqual(audit.after_data.get('reverse_request_no'), red.request_no)
        self.assertEqual(audit.after_data.get('reason'), REASON)
        self.assertEqual(audit.after_data.get('line_count'), 1)
        self.assertEqual(
            OperationAuditLog.objects.filter(
                action='purchase_receipt_reversed',
                target_id=self.receipt.pk,
            ).count(),
            1,
        )

        # R21-P1-01 守卫在 PG 上同样生效：红字单不可再次红冲、零写入。
        self.assertTrue(is_reversal_generated_request(red))
        self.assertFalse(is_reversal_generated_request(inv))
        before = self.snapshot()
        with self.assertRaises(ReversalError) as ctx:
            reverse_workflow_request(red, self.admin, REASON)
        self.assertIn('红字单', str(ctx.exception))
        self.assertIn('不能再红冲', str(ctx.exception))
        self.assertEqual(before, self.snapshot())
        red.refresh_from_db()
        self.stock.refresh_from_db()
        self.assertEqual(red.status, WorkflowRequest.Status.DONE)
        self.assertIsNone(red.reversed_at)
        self.assertEqual(self.stock.quantity, 20)

    def test_asset_receipt_reversal_completes_with_existing_semantics(self):
        receipt = self.receive_asset(quantity=2)
        assets = list(Asset.objects.order_by('pk'))
        self.assertEqual(len(assets), 2)
        self.assertTrue(all(a.status == Asset.Status.IN_STOCK for a in assets))

        red = reverse_purchase_receipt(receipt, self.admin, REASON)
        red.refresh_from_db()
        receipt.refresh_from_db()
        for asset in assets:
            asset.refresh_from_db()
            self.assertEqual(asset.status, Asset.Status.RETURNED_TO_VENDOR)
            self.assertEqual(
                asset.availability_state, Asset.AvailabilityState.UNAVAILABLE,
            )
            tx = InventoryTransaction.objects.get(request=red, asset=asset)
            self.assertEqual(tx.action, WorkflowRequest.RequestType.ISSUE)
            self.assertEqual(tx.quantity, 1)
            self.assertEqual(tx.asset_status_before, Asset.Status.IN_STOCK)
            self.assertEqual(
                tx.asset_status_after, Asset.Status.RETURNED_TO_VENDOR,
            )
            self.assertEqual(tx.cost_amount, asset.purchase_amount)
            self.assertIsNone(tx.stock_item_id)
        self.assertEqual(red.request_type, WorkflowRequest.RequestType.ISSUE)
        self.assertEqual(red.status, WorkflowRequest.Status.DONE)
        self.assertEqual(red.lines.count(), 2)
        self.assertIsNotNone(receipt.reversed_at)
        self.assertEqual(receipt.reverse_request_id, red.id)
        self.assertTrue(is_reversal_generated_request(red))
        self.assertEqual(
            OperationAuditLog.objects.filter(
                action='purchase_receipt_reversed', target_id=receipt.pk,
            ).count(),
            1,
        )

        # 红字单再次红冲仍按既有语义被拒（资产已退供应商），零写入。
        before = self.snapshot()
        with self.assertRaises(ReversalError) as ctx:
            reverse_workflow_request(red, self.admin, REASON)
        self.assertEqual(before, self.snapshot())
        self.assertIn('已退供应商', str(ctx.exception))
        red.refresh_from_db()
        self.assertIsNone(red.reversed_at)

    def test_historical_receipt_without_inventory_request_rejected(self):
        self.stock, self.receipt = self.receive_stock(quantity=3, initial=20)
        order = self.receipt.order
        historical = PurchaseReceipt.objects.create(
            order=order, inventory_request=None,
            received_by=self.keeper, received_date=date.today(),
            note='R23 历史到货（无关联入库单）',
        )
        self.assertIsNone(historical.inventory_request_id)
        before = self.snapshot()
        with self.assertRaises(ReversalError) as ctx:
            reverse_purchase_receipt(historical, self.admin, REASON)
        self.assertIn('没有关联入库单', str(ctx.exception))
        self.assertEqual(before, self.snapshot())
        historical.refresh_from_db()
        self.assertIsNone(historical.reversed_at)
        self.assertIsNone(historical.reverse_request_id)
        self.assertEqual(self.stock.quantity, 23)

    def test_repeat_receipt_reversal_rejected_without_write(self):
        self.stock, self.receipt = self.receive_stock(quantity=3, initial=20)
        reverse_purchase_receipt(self.receipt, self.admin, REASON)
        self.stock.refresh_from_db()
        self.assertEqual(self.stock.quantity, 20)
        before = self.snapshot()
        with self.assertRaises(ReversalError) as ctx:
            reverse_purchase_receipt(self.receipt, self.admin, REASON)
        self.assertIn('已红冲', str(ctx.exception))
        self.assertEqual(before, self.snapshot())
        self.stock.refresh_from_db()
        self.assertEqual(self.stock.quantity, 20)


@skipUnless(connection.vendor == 'postgresql', '需要 PostgreSQL 行锁并发语义。')
@override_settings(
    DINGTALK_WEBHOOK='',
    DINGTALK_SECRET='',
    DINGTALK_APP_KEY='',
    DINGTALK_APP_SECRET='',
    DINGTALK_AGENT_ID='',
)
class PurchaseReceiptReversalPostgreSQLConcurrencyTests(
    PurchaseReceiptReversalFixture, TransactionTestCase,
):
    """两线程各自独立连接、Barrier 同时红冲同一到货单，只能成功一次。"""

    @classmethod
    def tearDownClass(cls):
        connections.close_all()
        super().tearDownClass()

    def _race(self, receipt_id, actor_id):
        barrier = Barrier(2)

        def run():
            close_old_connections()
            try:
                barrier.wait(timeout=20)
                receipt = PurchaseReceipt.objects.get(pk=receipt_id)
                actor = User.objects.get(pk=actor_id)
                return reverse_purchase_receipt(receipt, actor, REASON)
            except Exception as exc:  # 返回主线程断言，不吞掉
                return exc
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as executor:
            futures = [executor.submit(run) for _ in range(2)]
            return [future.result(timeout=120) for future in futures]

    def test_concurrent_reversal_deducts_stock_once_per_round(self):
        for round_no in range(1, ROUNDS + 1):
            with self.subTest(round=round_no):
                code = f'R23-PG-RACE-{round_no}'
                stock, receipt = self.receive_stock(
                    quantity=3, initial=20, code=code,
                )
                self.assertEqual(stock.quantity, 23)
                before = self.snapshot()
                stock_before = next(
                    row for row in before['stock'] if row['id'] == stock.pk
                )
                results = self._race(receipt.pk, self.admin.pk)

                winners = [r for r in results if isinstance(r, WorkflowRequest)]
                losers = [r for r in results if isinstance(r, Exception)]
                self.assertEqual(len(winners), 1, results)
                self.assertEqual(len(losers), 1, results)
                self.assertIsInstance(losers[0], ReversalError)
                self.assertIn('已红冲', str(losers[0]))

                red = winners[0]
                red.refresh_from_db()
                receipt.refresh_from_db()
                stock.refresh_from_db()
                self.assertEqual(receipt.reverse_request_id, red.id)
                self.assertEqual(red.request_type, WorkflowRequest.RequestType.ISSUE)
                self.assertEqual(stock.quantity, 20)
                self.assertEqual(red.lines.count(), 1)
                self.assertEqual(
                    InventoryTransaction.objects.filter(
                        request=red,
                        action=WorkflowRequest.RequestType.ISSUE,
                    ).count(),
                    1,
                )
                self.assertEqual(
                    OperationAuditLog.objects.filter(
                        action='purchase_receipt_reversed',
                        target_id=receipt.pk,
                    ).count(),
                    1,
                )
                # 本轮只有一张新红字单、一条新流水、一条新审计；到货单本身未新增。
                after = self.snapshot()
                self.assertEqual(
                    len(after['requests']) - len(before['requests']), 1,
                )
                self.assertEqual(
                    len(after['transactions']) - len(before['transactions']), 1,
                )
                self.assertEqual(
                    len(after['audit']) - len(before['audit']), 1,
                )
                self.assertEqual(
                    len(after['receipts']) - len(before['receipts']), 0,
                )
                # 红冲只改库存数量：该耗材行除 quantity/updated_at 外不变，
                # 其他库存行逐字段不变。
                stock_after = next(
                    row for row in after['stock'] if row['id'] == stock.pk
                )
                self.assertEqual(stock_after['quantity'], stock_before['quantity'] - 3)
                for row_before, row_after in zip(before['stock'], after['stock']):
                    self.assertEqual(row_after['id'], row_before['id'])
                    if row_before['id'] == stock.pk:
                        self.assertEqual(
                            {k: v for k, v in row_after.items()
                             if k not in {'quantity', 'updated_at'}},
                            {k: v for k, v in row_before.items()
                             if k not in {'quantity', 'updated_at'}},
                        )
                    else:
                        self.assertEqual(row_after, row_before)
