"""R15 修复回归：快捷采购日期、快速出入库接收人、历史单据详情可见性。

对应缺陷（详见 docs/全站多角色评测报告-20261207.md 与 ISSUES.md）：
- R15-P1-02 快速出入库：选择「系统内接收人」时被误判为未填写接收人。
- R15-P1-03 快捷采购：表单默认带到货日期，字符串日期直接抛
  "Invalid format specifier ... for object of type 'str'"。
- R15-P1-04 无 ApprovalTask 的历史单据详情 404。
- R15-P1-05 普通员工精确扫码后被重定向到无权限的资产履历页。

每个缺陷至少一个正向用例和一个反向/约束用例。
"""

from datetime import date

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import TestCase

from apps.accounts.models import UserProfile
from apps.common.testing.fixtures import WarehouseTestFixture
from apps.inventory.models import Location, StockItem
from apps.workflow.models import WorkflowRequest
from apps.workflow.services import quick_purchase_receive

User = get_user_model()


class QuickPurchaseDateTests(WarehouseTestFixture, TestCase):
    """R15-P1-03：到货日期为 ISO 字符串时必须正常入库。"""

    def setUp(self):
        self.operator = self.make_user(
            'qp_op', groups=('warehouse_outbound', 'warehouse_staff'),
        )
        self.warehouse = self.make_warehouse()
        self.location = Location.objects.create(
            warehouse=self.warehouse, code='A-01', name='A-01 货架',
        )
        self.stock_item = StockItem.objects.create(
            name='快采耗材', code='QP-STK-1', item_type=self.make_item_type(),
            warehouse=self.warehouse, location=self.location, quantity=10,
        )

    def test_iso_string_received_date_is_accepted(self):
        """视图传字符串日期（表单原样提交）时不能崩。"""
        request_obj, order, receipt = quick_purchase_receive(
            actor=self.operator,
            stock_item=self.stock_item,
            quantity=3,
            unit_cost='9.5',
            supplier_name='快采供应商',
            warehouse=self.warehouse,
            location=self.location,
            received_date='2026-12-05',
            note='字符串日期回归',
        )
        self.assertEqual(receipt.received_date, date(2026, 12, 5))
        self.assertTrue(receipt.receipt_no)
        self.assertTrue(receipt.inventory_request.inventory_no)
        self.assertTrue(receipt.inventory_request.inventory_no.startswith('IO-20261205-'))
        self.stock_item.refresh_from_db()
        self.assertEqual(self.stock_item.quantity, 13)

    def test_empty_received_date_falls_back_to_today(self):
        """日期留空仍走默认今天，保持原有行为。"""
        _request, _order, receipt = quick_purchase_receive(
            actor=self.operator,
            stock_item=self.stock_item,
            quantity=2,
            unit_cost='1',
            supplier_name='',
            warehouse=self.warehouse,
            location=self.location,
            received_date='',
        )
        self.assertIsNotNone(receipt.received_date)

    def test_invalid_received_date_is_rejected_with_business_error(self):
        """格式非法时返回业务错误，而不是 500 / 格式化异常。"""
        from apps.workflow.services import WorkflowError

        with self.assertRaises(WorkflowError):
            quick_purchase_receive(
                actor=self.operator,
                stock_item=self.stock_item,
                quantity=1,
                unit_cost='1',
                supplier_name='',
                warehouse=self.warehouse,
                location=self.location,
                received_date='2026/12/05',
            )
        self.stock_item.refresh_from_db()
        self.assertEqual(self.stock_item.quantity, 10, '失败时不应改动库存')


class QuickPurchaseIdempotencyTests(WarehouseTestFixture, TestCase):
    """R20-P2-03：快捷采购重复提交同一幂等键只入库一次。"""

    def setUp(self):
        self.operator = self.make_user(
            'qp_idem_op', groups=('warehouse_outbound', 'warehouse_staff'),
        )
        self.warehouse = self.make_warehouse()
        self.location = Location.objects.create(
            warehouse=self.warehouse, code='A-02', name='A-02 货架',
        )
        self.stock_item = StockItem.objects.create(
            name='幂等快采耗材', code='QP-IDEM-1', item_type=self.make_item_type(),
            warehouse=self.warehouse, location=self.location, quantity=10,
        )

    def _call(self, operation_id):
        return quick_purchase_receive(
            actor=self.operator,
            stock_item=self.stock_item,
            quantity=2,
            unit_cost='5',
            supplier_name='幂等供应商',
            warehouse=self.warehouse,
            location=self.location,
            received_date='2026-12-05',
            client_operation_id=operation_id,
        )

    def test_same_operation_id_only_adjusts_inventory_once(self):
        from uuid import uuid4

        operation_id = str(uuid4())
        first = self._call(operation_id)
        second = self._call(operation_id)
        self.assertEqual(first[2].pk, second[2].pk)
        self.stock_item.refresh_from_db()
        self.assertEqual(self.stock_item.quantity, 12)

    def test_invalid_operation_id_is_rejected(self):
        from apps.workflow.services import WorkflowError

        with self.assertRaises(WorkflowError):
            self._call('not-a-uuid')
        self.stock_item.refresh_from_db()
        self.assertEqual(self.stock_item.quantity, 10)


class QuickProcessRecipientTests(WarehouseTestFixture, TestCase):
    """R15-P1-02：快速出入库选择系统内接收人时必须成功并记录外键。"""

    def setUp(self):
        self.operator = self.make_user(
            'qr_op', groups=('warehouse_outbound', 'warehouse_staff'),
        )
        self.borrower = self.make_user('qr_borrower')
        self.borrower.first_name = '借用同事'
        self.borrower.save(update_fields=['first_name'])
        UserProfile.objects.create(user=self.borrower, phone='13900002222')
        self.asset = self.make_asset(name='待借资产', system_asset_no='AST-QR-1')

    def _post(self, **overrides):
        payload = {
            'request_type': WorkflowRequest.RequestType.BORROW,
            'usage_scope': 'daily',
            'asset_ids': [str(self.asset.id)],
            'recipient_id': str(self.borrower.id),
            'recipient_phone': '13900002222',
            'usage_location': '客户现场',
            'expected_return_date': '2026-12-20',
            'transaction_date': '2026-12-08',
            'contact_source': '现场',
            'reason': '帮同事代借',
            'action': 'queue_quick_process',
        }
        payload.update(overrides)
        return self.client.post('/warehouse/quick-process/', payload)

    def test_internal_recipient_is_accepted(self):
        self.client.force_login(self.operator)
        response = self._post()
        self.assertEqual(response.status_code, 302, '选系统内接收人应能提交成功')
        created = WorkflowRequest.objects.filter(reason='帮同事代借').latest('created_at')
        self.assertEqual(created.recipient_id, self.borrower.pk)
        self.assertEqual(created.recipient_name, '借用同事')
        self.assertFalse(created.is_external_recipient)
        self.assertTrue(created.inventory_no, '成功提示里的单号不能为空')

    def test_external_recipient_has_no_account_link(self):
        """勾选外部接收人时只留姓名，不关联账号（反向约束）。"""
        self.client.force_login(self.operator)
        response = self._post(
            recipient_id='',
            is_external_recipient='1',
            recipient_name='外来工程师',
            reason='外部人员借用',
        )
        self.assertEqual(response.status_code, 302)
        created = WorkflowRequest.objects.filter(reason='外部人员借用').latest('created_at')
        self.assertIsNone(created.recipient_id)
        self.assertEqual(created.recipient_name, '外来工程师')
        self.assertTrue(created.is_external_recipient)

    def test_missing_recipient_still_blocked(self):
        """既没选账号也没填姓名时仍要拦下（不能因为放宽而放过空值）。"""
        self.client.force_login(self.operator)
        response = self._post(
            recipient_id='', recipient_name='', reason='缺少接收人',
        )
        self.assertEqual(response.status_code, 200, '校验失败应回渲染表单')
        self.assertFalse(WorkflowRequest.objects.filter(reason='缺少接收人').exists())


class HistoricalRequestVisibilityTests(WarehouseTestFixture, TestCase):
    """R15-P1-04：没有 ApprovalTask 的历史/快捷单据，运营角色应能打开详情。"""

    def setUp(self):
        self.operator = self.make_user('hv_op', groups=('warehouse_staff',))
        self.employee = self.make_user('hv_emp')
        self.outsider = self.make_user('hv_out')

    def _make(self, status, *, applicant=None, hidden=False):
        return WorkflowRequest.objects.create(
            request_type=WorkflowRequest.RequestType.BORROW,
            applicant=applicant or self.employee,
            status=status,
            reason='历史单据可见性',
            is_hidden_by_applicant=hidden,
        )

    def test_done_request_without_task_is_viewable_by_operator(self):
        done = self._make(WorkflowRequest.Status.DONE)
        self.client.force_login(self.operator)
        response = self.client.get(f'/workflow/{done.id}/')
        self.assertEqual(response.status_code, 200)

    def test_terminal_statuses_are_viewable(self):
        for status in (
            WorkflowRequest.Status.REJECTED,
            WorkflowRequest.Status.CANCELED,
            WorkflowRequest.Status.CLOSED,
        ):
            with self.subTest(status=status):
                obj = self._make(status)
                self.client.force_login(self.operator)
                self.assertEqual(self.client.get(f'/workflow/{obj.id}/').status_code, 200)

    def test_pending_request_without_task_stays_private(self):
        """待审批但无任务的单据不属于“历史可见”，避免被拿来做越权探测。"""
        pending = self._make(WorkflowRequest.Status.PENDING)
        self.client.force_login(self.outsider)
        self.assertEqual(self.client.get(f'/workflow/{pending.id}/').status_code, 404)

    def test_non_operator_cannot_view_others_done_request(self):
        """普通员工仍看不到别人的历史单据（角色边界不回退）。"""
        done = self._make(WorkflowRequest.Status.DONE)
        self.client.force_login(self.outsider)
        self.assertEqual(self.client.get(f'/workflow/{done.id}/').status_code, 404)

    def test_applicant_still_controls_hidden_flag(self):
        """申请人隐藏后自己不再看到，但运营角色仍能查看这张业务凭证。"""
        hidden = self._make(WorkflowRequest.Status.DONE, hidden=True)
        self.client.force_login(self.employee)
        self.assertEqual(self.client.get(f'/workflow/{hidden.id}/').status_code, 404)
        self.client.force_login(self.operator)
        self.assertEqual(self.client.get(f'/workflow/{hidden.id}/').status_code, 200)
        # 列表层面仍然尊重隐藏标记
        self.client.force_login(self.employee)
        listed = self.client.get('/requests/')
        self.assertNotContains(listed, hidden.request_no)

    def test_hidden_pending_request_still_needs_permission(self):
        """隐藏标记不会把待审批单据变成任何人都能看。"""
        hidden = self._make(WorkflowRequest.Status.PENDING, hidden=True)
        self.client.force_login(self.outsider)
        self.assertEqual(self.client.get(f'/workflow/{hidden.id}/').status_code, 404)


class EmployeeLookupRedirectTests(WarehouseTestFixture, TestCase):
    """R15-P1-05：员工精确扫码不再被送往无权限的资产履历页。"""

    def setUp(self):
        self.operator = self.make_user('lk_op', groups=('warehouse_staff',))
        self.employee = self.make_user('lk_emp')
        self.asset = self.make_asset(
            name='扫码资产', system_asset_no='AST-LK-1', asset_code='LK-0001',
        )

    def test_operator_exact_scan_goes_to_lifecycle(self):
        self.client.force_login(self.operator)
        response = self.client.get('/assets/lookup/', {'q': 'AST-LK-1'})
        self.assertEqual(response.status_code, 302)
        self.assertIn(f'/warehouse/assets/{self.asset.id}/lifecycle/', response['Location'])

    def test_employee_exact_scan_stays_on_results(self):
        self.client.force_login(self.employee)
        response = self.client.get('/assets/lookup/', {'q': 'AST-LK-1'})
        self.assertEqual(response.status_code, 200, '员工不应被重定向到无权限页面')
        self.assertContains(response, '扫码资产')

    def test_employee_qr_payload_also_stays_on_results(self):
        self.client.force_login(self.employee)
        response = self.client.get('/assets/lookup/', {'q': 'WMS2:A:AST-LK-1'})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '扫码资产')
