"""M20 红冲机制回归测试（2026-12-14）。

覆盖服务层与视图层：
  1. 借用单红冲 → 资产回库、持有人清空、原单 reversed、双向关联
  2. 领用单红冲
  3. 耗材借用单红冲 → 库存回加、Holding/Loan 回收
  4. 权限：非管理员被拒
  5. 原因校验
  6. 幂等：重复红冲被拒
  7. 状态校验：非 done 被拒
  8. 类型校验：不支持的类型被拒
  9. 审计记录
  10. 视图：管理员可见红冲按钮、非管理员不可见、POST 生效
"""

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import TestCase

from apps.common.models import OperationAuditLog
from apps.inventory.models import (
    Asset,
    AssetLifecycleEvent,
    Category,
    ItemType,
    Location,
    StockItem,
    StockItemHolding,
    Warehouse,
)
from apps.workflow.models import (
    StockItemLoan,
    WorkflowRequest,
    WorkflowRequestLine,
)
from apps.workflow.reversal_services import (
    ReversalError,
    reverse_workflow_request,
)
from apps.workflow.services import approve_request, process_request, submit_request

User = get_user_model()
PASSWORD = 'M20#Test2026'


class ReversalTestBase(TestCase):
    """构造一套最小但真实的业务数据。"""

    @classmethod
    def setUpTestData(cls):
        cls.admin = User.objects.create_user(
            username='rev_admin', password=PASSWORD,
            is_superuser=True, is_staff=True,
        )
        cls.keeper = User.objects.create_user(username='rev_keeper', password=PASSWORD)
        cls.keeper.groups.add(
            Group.objects.get_or_create(name='warehouse_outbound')[0],
            Group.objects.get_or_create(name='warehouse_entry')[0],
        )
        cls.approver = User.objects.create_user(username='rev_approver', password=PASSWORD)
        cls.approver.groups.add(
            Group.objects.get_or_create(name='warehouse_approval')[0],
        )
        cls.alice = User.objects.create_user(username='rev_alice', password=PASSWORD)

        cls.warehouse = Warehouse.objects.create(name='红冲测试仓', code='WH-REV')
        cls.location = Location.objects.create(
            warehouse=cls.warehouse, name='红冲A区', code='LOC-REV-A',
        )
        cls.category = Category.objects.create(name='红冲测试类', code='CAT-REV')
        cls.item_type = ItemType.objects.create(
            name='红冲测试类型', code='IT-REV', category=cls.category,
        )

    def make_asset(self, code, status=Asset.Status.IN_STOCK):
        return Asset.objects.create(
            asset_code=code,
            system_asset_no=f'SYS-{code}',
            name=f'红冲测试资产 {code}',
            item_type=self.item_type,
            warehouse=self.warehouse,
            location=self.location,
            status=status,
        )

    def make_stock(self, code, qty=100):
        return StockItem.objects.create(
            code=code, name=f'红冲测试耗材 {code}',
            item_type=self.item_type, warehouse=self.warehouse,
            location=self.location, quantity=qty, unit='个',
        )

    def make_executed(self, request_type, lines_spec, applicant=None):
        """创建并执行一张单据（提交→审批→执行）。"""
        applicant = applicant or self.alice
        req = WorkflowRequest.objects.create(
            applicant=applicant,
            request_type=request_type,
            reason=f'M20 测试 {request_type}',
            usage_location='测试工位',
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


class BorrowReversalTests(ReversalTestBase):

    def test_borrow_reversal_returns_asset_to_stock(self):
        """借用单红冲：资产回库、持有人清空、原单标记 reversed。"""
        ast = self.make_asset('REV-AST-001')
        req = self.make_executed('borrow', [(ast, None, 1)])

        ast.refresh_from_db()
        self.assertEqual(ast.status, Asset.Status.BORROWED)
        self.assertEqual(ast.current_holder_id, self.alice.id)

        red = reverse_workflow_request(req, self.admin, '借错人了需要纠正')

        req.refresh_from_db()
        ast.refresh_from_db()
        self.assertEqual(req.status, WorkflowRequest.Status.REVERSED)
        self.assertIsNotNone(req.reversed_at)
        self.assertEqual(req.reversed_by_id, self.admin.id)
        self.assertIn('借错人', req.reverse_reason)
        self.assertEqual(req.reverse_request_id, red.id)
        self.assertEqual(red.request_type, WorkflowRequest.RequestType.RETURN)
        self.assertEqual(ast.status, Asset.Status.IN_STOCK)
        self.assertIsNone(ast.current_holder_id)

    def test_issue_reversal(self):
        """领用单红冲同样把资产收回库。"""
        ast = self.make_asset('REV-AST-002')
        req = self.make_executed('issue', [(ast, None, 1)])
        ast.refresh_from_db()
        self.assertEqual(ast.status, Asset.Status.ISSUED)

        reverse_workflow_request(req, self.admin, '领用登记错误需要撤销')

        req.refresh_from_db()
        ast.refresh_from_db()
        self.assertEqual(req.status, WorkflowRequest.Status.REVERSED)
        self.assertEqual(ast.status, Asset.Status.IN_STOCK)

    def test_stock_borrow_reversal_restores_quantity(self):
        """耗材借用单红冲：库存回加、Holding 与 Loan 回收。"""
        stk = self.make_stock('REV-STK-001', qty=100)
        req = self.make_executed('borrow', [(None, stk, 3)])

        stk.refresh_from_db()
        self.assertEqual(stk.quantity, 97)
        holding = StockItemHolding.objects.filter(
            holder=self.alice, stock_item=stk).first()
        self.assertIsNotNone(holding)
        self.assertEqual(holding.quantity, 3)
        self.assertTrue(StockItemLoan.objects.filter(
            borrower=self.alice, stock_item=stk,
            status=StockItemLoan.Status.ACTIVE,
            outstanding_quantity__gt=0,
        ).exists())

        reverse_workflow_request(req, self.admin, '耗材借用登记错误需纠正')

        stk.refresh_from_db()
        holding = StockItemHolding.objects.filter(
            holder=self.alice, stock_item=stk).first()
        self.assertEqual(stk.quantity, 100)
        self.assertTrue(holding is None or holding.quantity == 0)
        self.assertFalse(StockItemLoan.objects.filter(
            borrower=self.alice, stock_item=stk,
            status=StockItemLoan.Status.ACTIVE,
            outstanding_quantity__gt=0,
        ).exists())

    def test_reversal_writes_audit_log(self):
        """红冲必须写审计记录。"""
        ast = self.make_asset('REV-AST-003')
        req = self.make_executed('borrow', [(ast, None, 1)])
        reverse_workflow_request(req, self.admin, '审计验证需要红冲')

        self.assertTrue(OperationAuditLog.objects.filter(
            action='workflow_reversed', target_id=req.id,
        ).exists())

    def test_reversal_writes_inventory_transaction(self):
        """R20-P2-02：红冲必须进入库存动作台账，否则报表/流水对不上。"""
        from apps.workflow.models import InventoryTransaction

        ast = self.make_asset('REV-AST-005')
        req = self.make_executed('borrow', [(ast, None, 1)])
        red = reverse_workflow_request(req, self.admin, '库存流水验证需要红冲')
        tx = InventoryTransaction.objects.filter(request=red, asset=ast)
        self.assertEqual(tx.count(), 1)
        self.assertEqual(tx.get().action, WorkflowRequest.RequestType.RETURN)
        self.assertEqual(tx.get().asset_status_after, Asset.Status.IN_STOCK)

    def test_stock_reversal_only_reclaims_loans_from_original_request(self):
        """R20-P2-02：耗材红冲只核销原单产生的借用记录，不误伤其他单据。"""
        stk = self.make_stock('REV-STK-002', qty=100)
        first = self.make_executed('borrow', [(None, stk, 2)])
        second = self.make_executed('borrow', [(None, stk, 3)])
        from apps.workflow.models import StockItemLoan

        reverse_workflow_request(first, self.admin, '只红冲第一单避免误伤')
        second_loan = StockItemLoan.objects.get(source_line__request=second)
        self.assertEqual(second_loan.outstanding_quantity, 3)
        self.assertEqual(second_loan.status, StockItemLoan.Status.ACTIVE)

    def test_reversal_writes_lifecycle_event(self):
        """红冲必须写资产生命周期事件。"""
        ast = self.make_asset('REV-AST-004')
        req = self.make_executed('borrow', [(ast, None, 1)])
        reverse_workflow_request(req, self.admin, '生命周期验证需要红冲')

        self.assertTrue(AssetLifecycleEvent.objects.filter(
            asset=ast,
            event_type=AssetLifecycleEvent.EventType.RETURN,
            title__contains='红冲',
        ).exists())


class ReversalValidationTests(ReversalTestBase):

    def test_non_admin_cannot_reverse(self):
        """非管理员不能红冲。"""
        ast = self.make_asset('REV-AST-010')
        req = self.make_executed('borrow', [(ast, None, 1)])
        with self.assertRaises(ReversalError) as ctx:
            reverse_workflow_request(req, self.keeper, '非管理员尝试红冲')
        self.assertIn('管理员', str(ctx.exception))

    def test_reason_too_short_rejected(self):
        """红冲原因少于 5 字被拒。"""
        ast = self.make_asset('REV-AST-011')
        req = self.make_executed('borrow', [(ast, None, 1)])
        with self.assertRaises(ReversalError) as ctx:
            reverse_workflow_request(req, self.admin, '短')
        self.assertIn('不少于', str(ctx.exception))

    def test_duplicate_reversal_rejected(self):
        """已红冲的单不能再红冲。"""
        ast = self.make_asset('REV-AST-012')
        req = self.make_executed('borrow', [(ast, None, 1)])
        reverse_workflow_request(req, self.admin, '第一次红冲原因')
        with self.assertRaises(ReversalError) as ctx:
            reverse_workflow_request(req, self.admin, '第二次红冲原因')
        self.assertIn('红冲', str(ctx.exception))

    def test_non_done_status_rejected(self):
        """非 done 状态不能红冲。"""
        ast = self.make_asset('REV-AST-013')
        req = WorkflowRequest.objects.create(
            applicant=self.alice, request_type='borrow',
            reason='草稿', status=WorkflowRequest.Status.DRAFT,
        )
        WorkflowRequestLine.objects.create(request=req, asset=ast, quantity=1)
        with self.assertRaises(ReversalError) as ctx:
            reverse_workflow_request(req, self.admin, '草稿不能红冲测试')
        self.assertIn('已执行', str(ctx.exception))

    def test_unsupported_type_rejected(self):
        """不在范围内的类型不能红冲。"""
        ast = self.make_asset('REV-AST-014')
        req = self.make_executed('repair', [(ast, None, 1)])
        with self.assertRaises(ReversalError) as ctx:
            reverse_workflow_request(req, self.admin, '维修单不应支持红冲')
        self.assertIn('只支持', str(ctx.exception))


class ReversalViewTests(ReversalTestBase):

    def test_admin_sees_reverse_button(self):
        """管理员在详情页能看到红冲按钮。"""
        ast = self.make_asset('REV-AST-020')
        req = self.make_executed('borrow', [(ast, None, 1)])
        self.client.force_login(self.admin)
        resp = self.client.get(f'/workflow/{req.id}/')
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode('utf-8', errors='replace')
        self.assertIn('红冲该单据', html)

    def test_non_admin_does_not_see_reverse_button(self):
        """非管理员看不到红冲按钮。"""
        ast = self.make_asset('REV-AST-021')
        req = self.make_executed('borrow', [(ast, None, 1)])
        self.client.force_login(self.keeper)
        resp = self.client.get(f'/workflow/{req.id}/')
        html = resp.content.decode('utf-8', errors='replace')
        self.assertNotIn('红冲该单据', html)

    def test_post_reverse_works(self):
        """通过 POST 提交红冲生效。"""
        ast = self.make_asset('REV-AST-022')
        req = self.make_executed('borrow', [(ast, None, 1)])
        self.client.force_login(self.admin)
        resp = self.client.post(
            f'/workflow/{req.id}/',
            {'action': 'reverse', 'comment': '视图层红冲测试原因'},
            follow=True,
        )
        self.assertEqual(resp.status_code, 200)
        req.refresh_from_db()
        ast.refresh_from_db()
        self.assertEqual(req.status, WorkflowRequest.Status.REVERSED)
        self.assertEqual(ast.status, Asset.Status.IN_STOCK)
        html = resp.content.decode('utf-8', errors='replace')
        self.assertIn('该单据已被红冲', html)
