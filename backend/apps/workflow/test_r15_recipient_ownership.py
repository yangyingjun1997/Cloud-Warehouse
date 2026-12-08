"""R15-P1-02 端到端效果：内部接收人借出后，对方能在「我的借用」看到。

这是缺陷的**业务后果**验证：修好字段解析只是手段，
真正要保证的是“帮同事代借后，器材落在对方名下、对方能看到还期”。
"""

from django.contrib.auth import get_user_model
from django.test import TestCase

from apps.accounts.models import UserProfile
from apps.common.testing.fixtures import WarehouseTestFixture
from apps.workflow.models import InventoryTransaction, WorkflowRequest

User = get_user_model()


class InternalRecipientOwnershipTests(WarehouseTestFixture, TestCase):
    def setUp(self):
        self.operator = self.make_user(
            'own_op', groups=('warehouse_outbound', 'warehouse_staff'),
        )
        self.colleague = self.make_user('own_colleague')
        self.colleague.first_name = '代借同事'
        self.colleague.save(update_fields=['first_name'])
        UserProfile.objects.create(user=self.colleague, phone='13700003333')
        self.asset = self.make_asset(name='代借设备', system_asset_no='AST-OWN-1')
        self.client.force_login(self.operator)

    def _borrow_for_colleague(self):
        return self.client.post('/warehouse/quick-process/', {
            'request_type': WorkflowRequest.RequestType.BORROW,
            'usage_scope': 'daily',
            'asset_ids': [str(self.asset.id)],
            'recipient_id': str(self.colleague.id),
            'recipient_phone': '13700003333',
            'usage_location': '客户现场',
            'expected_return_date': '2026-12-25',
            'transaction_date': '2026-12-08',
            'contact_source': '现场',
            'reason': '库管代借',
            'action': 'queue_quick_process',
        })

    def test_asset_lands_on_recipient_not_operator(self):
        response = self._borrow_for_colleague()
        self.assertEqual(response.status_code, 302)
        self.asset.refresh_from_db()
        self.assertEqual(self.asset.current_holder_id, self.colleague.pk)
        self.assertEqual(self.asset.status, 'borrowed')
        self.assertEqual(self.asset.external_holder_name, '')

    def test_recipient_sees_the_loan_on_my_loans(self):
        self._borrow_for_colleague()
        self.client.force_login(self.colleague)
        response = self.client.get('/my-loans/')
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '代借设备')
        self.assertContains(response, '2026-12-25')

    def test_operator_does_not_see_it_as_own_loan(self):
        """反向：代借人自己不应把这件设备算进「我的借用」。"""
        self._borrow_for_colleague()
        response = self.client.get('/my-loans/')
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, '代借设备')

    def test_transaction_snapshot_records_recipient(self):
        self._borrow_for_colleague()
        tx = InventoryTransaction.objects.filter(asset=self.asset).latest('created_at')
        self.assertEqual(tx.holder_name, '代借同事')
        self.assertEqual(tx.holder_phone, '13700003333')
