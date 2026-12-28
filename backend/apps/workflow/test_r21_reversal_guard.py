"""R21-P1-01 红字单不可再次红冲回归测试。

覆盖：
  - 采购到货红冲生成的耗材红字 issue/done：服务层与 Web reverse POST 均拒绝，
    且库存、流水、操作审计、生命周期、单据状态与反转关系零写入；
  - 正常借用/领用首次红冲仍成功（正向）；
  - 普通申请红字 return、采购资产红字 issue、原单重复红冲等既有拒绝不退化；
  - 非管理员、原因长度等既有约束不退化；
  - 页面 can_reverse / reverse 表单对红字单不展示。
"""

from datetime import date

from django.test import TestCase

from apps.common.models import OperationAuditLog
from apps.common.testing.fixtures import WarehouseTestFixture
from apps.inventory.models import (
    Asset,
    AssetLifecycleEvent,
    Location,
    StockItem,
    StockItemHolding,
)
from apps.workflow.models import (
    InventoryTransaction,
    PurchaseReceipt,
    StockItemLoan,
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
    approve_request,
    create_purchase_draft,
    create_purchase_order,
    place_purchase_order,
    process_request,
    receive_purchase_order,
    submit_purchase_request,
    submit_request,
)


REASON = 'R21 隔离回归：纠正登记错误'


class ReversalGuardTestBase(WarehouseTestFixture, TestCase):
    def setUp(self):
        self.admin = self.make_user('r21-admin', is_superuser=True)
        self.employee = self.make_user('r21-employee')
        self.approver = self.make_user('r21-approver', groups=('warehouse_approval',))
        self.keeper = self.make_user('r21-keeper', groups=('warehouse_outbound',))
        self.manager = self.make_user('r21-manager', groups=('warehouse_entry',))

        self.category = self.make_category(name='R21 回归分类', code='R21-CAT')
        self.asset_type = self.make_item_type(
            name='R21 回归设备', code='R21-ASSET', category=self.category,
        )
        self.asset_type.is_serialized = True
        self.asset_type.unit = '台'
        self.asset_type.save(update_fields=['is_serialized', 'unit'])
        self.stock_type = self.make_item_type(
            name='R21 回归耗材', code='R21-STOCK', category=self.category,
        )
        self.warehouse = self.make_warehouse(name='R21 回归仓', code='R21-WH')
        self.location = Location.objects.create(
            warehouse=self.warehouse, name='R21 回归位', code='R21-LOC',
        )

    # ── 数据构造 ──────────────────────────────────────────────
    def make_stock(self, quantity=20, code='R21-STK-1'):
        return StockItem.objects.create(
            name='R21 回归耗材', code=code, item_type=self.stock_type,
            warehouse=self.warehouse, location=self.location,
            quantity=quantity, unit='个', unit_cost='12.50',
        )

    def make_test_asset(self, code='R21-AST-1', status=Asset.Status.IN_STOCK):
        return self._create_asset(code=code, status=status)

    def _create_asset(self, *, code, status=Asset.Status.IN_STOCK):
        return Asset.objects.create(
            asset_code=code,
            system_asset_no=f'SYS-{code}',
            name=f'R21 回归资产 {code}',
            item_type=self.asset_type,
            warehouse=self.warehouse,
            location=self.location,
            status=status,
        )

    def make_executed(self, request_type, lines_spec, applicant=None):
        applicant = applicant or self.employee
        req = WorkflowRequest.objects.create(
            applicant=applicant,
            request_type=request_type,
            reason=f'R21 回归 {request_type}',
            usage_location='R21 测试工位',
            expected_return_date='2026-12-31',
        )
        for asset, stock, qty in lines_spec:
            WorkflowRequestLine.objects.create(
                request=req, asset=asset, stock_item=stock, quantity=qty,
            )
        submit_request(req, applicant)
        approve_request(req, self.approver)
        process_request(req, self.keeper)
        req.refresh_from_db()
        return req

    def receive_purchase(self, *, selection, quantity):
        purchase_request = create_purchase_draft(
            self.manager, [selection], reason='R21 回归采购',
        )
        submit_purchase_request(purchase_request, self.manager)
        approve_purchase_request(purchase_request, self.approver, '同意采购')
        order = create_purchase_order(purchase_request, self.manager)
        place_purchase_order(order, self.manager, date.today(), '下达采购')
        line = order.lines.get()
        receipt = receive_purchase_order(
            order, self.keeper, {str(line.id): quantity},
            self.warehouse, self.location,
            received_date=date.today(), note='R21 回归到货',
            client_operation_id=None,
        )
        receipt.refresh_from_db()
        return receipt

    def receive_purchase_stock(self, quantity=3, initial=20):
        stock = self.make_stock(quantity=initial)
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

    def receive_purchase_asset(self, quantity=2):
        receipt = self.receive_purchase(
            selection={
                'source_type': 'item_type',
                'source_id': self.asset_type.id,
                'quantity': quantity,
            },
            quantity=quantity,
        )
        return receipt

    # ── 快照：拒绝前后所有相关持久状态必须完全一致 ──────────────
    def snapshot(self):
        return {
            'stock': list(StockItem.objects.order_by('pk').values()),
            'holdings': list(StockItemHolding.objects.order_by('pk').values()),
            'loans': list(StockItemLoan.objects.order_by('pk').values()),
            'requests': list(WorkflowRequest.objects.order_by('pk').values()),
            'request_lines': list(WorkflowRequestLine.objects.order_by('pk').values()),
            'receipts': list(PurchaseReceipt.objects.order_by('pk').values()),
            'transactions': list(InventoryTransaction.objects.order_by('pk').values()),
            'audit': list(OperationAuditLog.objects.order_by('pk').values()),
            'lifecycle': list(
                AssetLifecycleEvent.objects.order_by('pk').values()
            ),
            'assets': list(Asset.objects.order_by('pk').values()),
        }


class PurchaseStockRedIssueGuardTests(ReversalGuardTestBase):
    def setUp(self):
        super().setUp()
        self.stock, self.receipt = self.receive_purchase_stock(quantity=3, initial=20)
        self.assertEqual(self.stock.quantity, 23)
        self.red = reverse_purchase_receipt(self.receipt, self.admin, REASON)
        self.red.refresh_from_db()
        self.stock.refresh_from_db()
        self.assertEqual(self.red.request_type, WorkflowRequest.RequestType.ISSUE)
        self.assertEqual(self.red.status, WorkflowRequest.Status.DONE)
        self.assertIsNone(self.red.reversed_at)
        self.assertEqual(self.stock.quantity, 20)

    def test_identity_helper_detects_purchase_generated_red_issue(self):
        self.assertTrue(is_reversal_generated_request(self.red))
        self.assertFalse(is_reversal_generated_request(self.receipt.inventory_request))

    def test_service_rejects_red_issue_without_any_write(self):
        before = self.snapshot()
        with self.assertRaises(ReversalError) as ctx:
            reverse_workflow_request(self.red, self.admin, REASON)
        self.assertIn('红字单', str(ctx.exception))
        self.assertIn('不能再红冲', str(ctx.exception))
        after = self.snapshot()
        self.assertEqual(before, after)
        self.red.refresh_from_db()
        self.stock.refresh_from_db()
        self.assertEqual(self.stock.quantity, 20)
        self.assertEqual(self.red.status, WorkflowRequest.Status.DONE)
        self.assertIsNone(self.red.reversed_at)
        self.assertIsNone(self.red.reverse_request_id)
        self.assertEqual(
            InventoryTransaction.objects.filter(request=self.red).count(), 1,
        )
        self.assertEqual(InventoryTransaction.objects.count(), 2)

    def test_web_post_rejects_red_issue_without_any_write(self):
        self.client.force_login(self.admin)
        detail = self.client.get(f'/workflow/{self.red.id}/')
        self.assertEqual(detail.status_code, 200)
        html = detail.content.decode('utf-8', errors='replace')
        self.assertNotIn('name="action" value="reverse"', html)
        self.assertNotIn('红冲该单据', html)

        before = self.snapshot()
        resp = self.client.post(
            f'/workflow/{self.red.id}/',
            {'action': 'reverse', 'comment': REASON},
            follow=True,
        )
        self.assertEqual(resp.status_code, 200)
        messages = [str(m) for m in resp.context['messages']]
        self.assertTrue(any('红字单' in m for m in messages), messages)
        after = self.snapshot()
        self.assertEqual(before, after)
        self.red.refresh_from_db()
        self.stock.refresh_from_db()
        self.assertEqual(self.stock.quantity, 20)
        self.assertEqual(self.red.status, WorkflowRequest.Status.DONE)
        self.assertIsNone(self.red.reversed_at)

    def test_non_admin_service_and_web_rejected_without_write(self):
        with self.assertRaises(ReversalError) as ctx:
            reverse_workflow_request(self.red, self.keeper, REASON)
        self.assertIn('管理员', str(ctx.exception))
        before = self.snapshot()

        self.client.force_login(self.keeper)
        resp = self.client.post(
            f'/workflow/{self.red.id}/',
            {'action': 'reverse', 'comment': REASON},
            follow=True,
        )
        self.assertEqual(resp.status_code, 200)
        self.client.force_login(self.keeper)
        get = self.client.get(f'/workflow/{self.red.id}/')
        self.assertNotIn(
            'name="action" value="reverse"',
            get.content.decode('utf-8', errors='replace'),
        )
        after = self.snapshot()
        self.assertEqual(before, after)
        self.red.refresh_from_db()
        self.assertEqual(self.red.status, WorkflowRequest.Status.DONE)
        self.assertIsNone(self.red.reversed_at)

    def test_repeat_receipt_reversal_and_original_request_still_rejected(self):
        before = self.snapshot()
        with self.assertRaises(ReversalError) as ctx:
            reverse_purchase_receipt(self.receipt, self.admin, REASON)
        self.assertIn('已红冲', str(ctx.exception))
        with self.assertRaises(ReversalError) as ctx:
            reverse_workflow_request(
                self.receipt.inventory_request, self.admin, REASON,
            )
        self.assertEqual(before, self.snapshot())

    def test_short_reason_still_rejected(self):
        before = self.snapshot()
        with self.assertRaises(ReversalError) as ctx:
            reverse_workflow_request(self.red, self.admin, '短')
        self.assertIn('不少于', str(ctx.exception))
        self.assertEqual(before, self.snapshot())


class NormalReversalStillWorksTests(ReversalGuardTestBase):
    def test_first_reversal_of_normal_borrow_and_issue_still_works(self):
        borrow_asset = self.make_test_asset('R21-AST-BORROW')
        borrow_req = self.make_executed('borrow', [(borrow_asset, None, 1)])
        self.assertFalse(is_reversal_generated_request(borrow_req))
        borrow_red = reverse_workflow_request(borrow_req, self.admin, REASON)
        borrow_req.refresh_from_db()
        borrow_asset.refresh_from_db()
        self.assertEqual(borrow_req.status, WorkflowRequest.Status.REVERSED)
        self.assertEqual(borrow_req.reverse_request_id, borrow_red.id)
        self.assertEqual(borrow_red.request_type, WorkflowRequest.RequestType.RETURN)
        self.assertEqual(borrow_red.status, WorkflowRequest.Status.DONE)
        self.assertTrue(is_reversal_generated_request(borrow_red))
        self.assertEqual(borrow_asset.status, Asset.Status.IN_STOCK)
        self.assertIsNone(borrow_asset.current_holder_id)

        stock = self.make_stock(quantity=10, code='R21-STK-NORMAL')
        issue_req = self.make_executed('issue', [(None, stock, 2)])
        stock.refresh_from_db()
        self.assertEqual(stock.quantity, 8)
        issue_red = reverse_workflow_request(issue_req, self.admin, REASON)
        issue_req.refresh_from_db()
        stock.refresh_from_db()
        self.assertEqual(issue_req.status, WorkflowRequest.Status.REVERSED)
        self.assertEqual(issue_req.reverse_request_id, issue_red.id)
        self.assertEqual(stock.quantity, 10)

    def test_normal_request_red_return_still_rejected_and_zero_write(self):
        stock = self.make_stock(quantity=10, code='R21-STK-RETURN')
        req = self.make_executed('issue', [(None, stock, 3)])
        red = reverse_workflow_request(req, self.admin, REASON)
        red.refresh_from_db()
        self.assertEqual(red.request_type, WorkflowRequest.RequestType.RETURN)
        self.assertIsNone(red.reversed_at)
        self.assertTrue(is_reversal_generated_request(red))

        before = self.snapshot()
        with self.assertRaises(ReversalError) as ctx:
            reverse_workflow_request(red, self.admin, REASON)
        self.assertIn('只支持', str(ctx.exception))
        self.assertEqual(before, self.snapshot())
        red.refresh_from_db()
        stock.refresh_from_db()
        self.assertEqual(red.status, WorkflowRequest.Status.DONE)
        self.assertIsNone(red.reversed_at)
        self.assertEqual(stock.quantity, 10)

        self.client.force_login(self.admin)
        html = self.client.get(f'/workflow/{red.id}/').content.decode(
            'utf-8', errors='replace',
        )
        self.assertNotIn('name="action" value="reverse"', html)
        post = self.client.post(
            f'/workflow/{red.id}/', {'action': 'reverse', 'comment': REASON},
            follow=True,
        )
        self.assertEqual(post.status_code, 200)
        self.assertEqual(before, self.snapshot())

    def test_purchase_asset_red_issue_still_rejected_and_zero_write(self):
        receipt = self.receive_purchase_asset(quantity=2)
        self.red = reverse_purchase_receipt(receipt, self.admin, REASON)
        self.red.refresh_from_db()
        assets = list(Asset.objects.all())
        self.assertEqual(len(assets), 2)
        self.assertTrue(all(a.status == Asset.Status.RETURNED_TO_VENDOR for a in assets))
        self.assertTrue(is_reversal_generated_request(self.red))
        self.assertEqual(
            self.red.request_type, WorkflowRequest.RequestType.ISSUE,
        )

        before = self.snapshot()
        with self.assertRaises(ReversalError) as ctx:
            reverse_workflow_request(self.red, self.admin, REASON)
        self.assertIn('已退供应商', str(ctx.exception))
        self.assertEqual(before, self.snapshot())
        self.red.refresh_from_db()
        self.assertEqual(self.red.status, WorkflowRequest.Status.DONE)
        self.assertIsNone(self.red.reversed_at)

    def test_original_done_request_repeat_reversal_still_rejected(self):
        asset = self.make_test_asset('R21-AST-REPEAT')
        req = self.make_executed('borrow', [(asset, None, 1)])
        reverse_workflow_request(req, self.admin, REASON)
        before = self.snapshot()
        with self.assertRaises(ReversalError) as ctx:
            reverse_workflow_request(req, self.admin, REASON)
        self.assertIn('已红冲', str(ctx.exception))
        self.assertEqual(before, self.snapshot())

    def test_non_admin_and_short_reason_still_rejected_on_normal_request(self):
        asset = self.make_test_asset('R21-AST-CONSTRAINT')
        req = self.make_executed('borrow', [(asset, None, 1)])
        before = self.snapshot()
        with self.assertRaises(ReversalError) as ctx:
            reverse_workflow_request(req, self.keeper, REASON)
        self.assertIn('管理员', str(ctx.exception))
        with self.assertRaises(ReversalError) as ctx:
            reverse_workflow_request(req, self.admin, '短')
        self.assertIn('不少于', str(ctx.exception))
        self.assertEqual(before, self.snapshot())

    def test_admin_sees_reverse_form_for_normal_done_request_only(self):
        asset = self.make_test_asset('R21-AST-BUTTON')
        req = self.make_executed('borrow', [(asset, None, 1)])
        self.client.force_login(self.admin)
        html = self.client.get(f'/workflow/{req.id}/').content.decode(
            'utf-8', errors='replace',
        )
        self.assertIn('name="action" value="reverse"', html)
        self.assertIn('红冲该单据', html)
