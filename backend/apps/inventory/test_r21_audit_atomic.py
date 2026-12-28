"""R21-P1-02 回归：主数据 REST 与标签打印作业的业务写入/审计同事务。

通过真实 URL 路由 → 认证/权限 → DRF 视图 → serializer/模型 → 审计 栈，
在隔离测试库中注入审计写入失败，断言业务回滚且失败不被吞掉。
"""

from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TransactionTestCase
from rest_framework.test import APIClient

from apps.common.models import OperationAuditLog
from apps.common.testing.fixtures import WarehouseTestFixture

from .models import Asset, AssetLabelPrintJob, Category, InventoryDomain, ItemType


AUDIT_FAILURE = RuntimeError('R21-P1-02 injected audit write failure')


class _AuditAtomicBase(WarehouseTestFixture, TransactionTestCase):
    """真实事务语义：不借助 TestCase 的隐式外层 atomic 回滚业务写入。"""

    def setUp(self):
        self.admin = get_user_model().objects.create_superuser(
            username='r21-audit-admin', password='password123', email='',
        )
        self.category = Category.objects.create(name='事务测试分类', code='R21-CAT')
        self.item_type = ItemType.objects.create(
            name='事务测试类型', code='R21-TYPE', category=self.category, is_serialized=True,
        )
        # TransactionTestCase 在每个用例后 flush，数据迁移预置的归属域不会保留。
        domain, _ = InventoryDomain.objects.get_or_create(
            code='MARKET',
            defaults={'name': '市场资产', 'code_scheme': InventoryDomain.CodeScheme.MARKET_GENERATED},
        )
        self.asset = Asset.objects.create(
            domain=domain,
            name='事务测试资产',
            item_type=self.item_type,
            system_asset_no='AST-00000077',
            asset_code='SC-R21-0001',
            serial_number='SN-R21-0001',
        )
        self.client = APIClient()
        self.client.force_authenticate(user=self.admin)

    def _audit_for(self, action, target_id):
        return OperationAuditLog.objects.filter(
            action=action, target_model='inventory.category', target_id=target_id,
        )


class MasterDataAuditAtomicTests(_AuditAtomicBase):
    def test_create_success_exists_and_writes_exactly_one_audit_with_after_snapshot(self):
        response = self.client.post('/api/inventory/categories/', {
            'name': '事务正向新建', 'code': 'R21-CREATE-OK',
        }, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        category = Category.objects.get(id=response.data['id'])
        self.assertEqual(category.code, 'R21-CREATE-OK')
        audits = self._audit_for('category_created', category.pk)
        self.assertEqual(audits.count(), 1)
        audit = audits.get()
        self.assertEqual(audit.actor_id, self.admin.pk)
        self.assertEqual(audit.after_data.get('name'), '事务正向新建')
        self.assertEqual(audit.after_data.get('code'), 'R21-CREATE-OK')
        self.assertEqual(audit.before_data, {})
        self.assertIn('事务正向新建', audit.summary)

    def test_update_success_writes_exactly_one_audit_with_before_and_after_snapshot(self):
        target = Category.objects.create(name='修改前名称', code='R21-UPDATE-OK')
        # 先前写入的审计不属于本次更新，用来确认“只新增一条对应审计”。
        prior_audit = OperationAuditLog.objects.create(
            action='category_updated', target_model='inventory.category',
            target_id=target.pk, after_data={'marker': 'pre-existing'},
        )
        before_count = OperationAuditLog.objects.count()
        response = self.client.patch(f'/api/inventory/categories/{target.pk}/', {
            'name': '修改后名称',
        }, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        target.refresh_from_db()
        self.assertEqual(target.name, '修改后名称')
        self.assertEqual(OperationAuditLog.objects.count(), before_count + 1)
        audits = self._audit_for('category_updated', target.pk)
        self.assertEqual(audits.count(), 2)
        audit = audits.exclude(pk=prior_audit.pk).get()
        self.assertEqual(audit.actor_id, self.admin.pk)
        self.assertEqual(audit.before_data.get('name'), '修改前名称')
        self.assertEqual(audit.after_data.get('name'), '修改后名称')
        # 未修改字段不进入本次前后快照。
        self.assertNotIn('code', audit.before_data)
        self.assertNotIn('code', audit.after_data)

    def test_success_does_not_leave_outer_atomic_block_open(self):
        from django.db import connection

        response = self.client.post('/api/inventory/categories/', {
            'name': '事务退出检查', 'code': 'R21-TX-EXIT',
        }, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        self.assertFalse(connection.in_atomic_block)

    def test_create_rolls_back_business_row_and_audit_when_audit_write_fails(self):
        before_objects = Category.objects.count()
        before_audits = OperationAuditLog.objects.count()
        with mock.patch('apps.inventory.views.record_operation', side_effect=AUDIT_FAILURE) as record:
            with self.assertRaisesMessage(RuntimeError, 'injected audit write failure'):
                self.client.post('/api/inventory/categories/', {
                    'name': '不应存在的分类', 'code': 'R21-CREATE-FAIL',
                }, format='json')
        self.assertEqual(record.call_count, 1)
        self.assertFalse(Category.objects.filter(code='R21-CREATE-FAIL').exists())
        self.assertEqual(Category.objects.count(), before_objects)
        self.assertEqual(OperationAuditLog.objects.count(), before_audits)

    def test_update_rolls_back_fields_and_audit_when_audit_write_fails(self):
        target = Category.objects.create(name='保持原名称', code='R21-UPDATE-FAIL')
        before_audits = OperationAuditLog.objects.count()
        with mock.patch('apps.inventory.views.record_operation', side_effect=AUDIT_FAILURE) as record:
            with self.assertRaisesMessage(RuntimeError, 'injected audit write failure'):
                self.client.patch(f'/api/inventory/categories/{target.pk}/', {
                    'name': '不应生效的名称',
                }, format='json')
        self.assertEqual(record.call_count, 1)
        target.refresh_from_db()
        self.assertEqual(target.name, '保持原名称')
        self.assertEqual(OperationAuditLog.objects.count(), before_audits)

    def test_audit_failure_does_not_swallow_exception_or_leave_atomic_block_open(self):
        from django.db import connection

        with mock.patch('apps.inventory.views.record_operation', side_effect=AUDIT_FAILURE):
            with self.assertRaisesMessage(RuntimeError, 'injected audit write failure'):
                self.client.post('/api/inventory/categories/', {
                    'name': '异常向上传播检查', 'code': 'R21-PROPAGATE',
                }, format='json')
        self.assertFalse(connection.in_atomic_block)
        self.assertFalse(Category.objects.filter(code='R21-PROPAGATE').exists())

    def test_permission_denied_does_not_save_or_audit(self):
        employee = self.make_user('r21-no-perm')
        self.client.force_authenticate(user=employee)
        before_objects = Category.objects.count()
        before_audits = OperationAuditLog.objects.count()
        with mock.patch('apps.inventory.views.record_operation', side_effect=AUDIT_FAILURE) as record:
            response = self.client.post('/api/inventory/categories/', {
                'name': '无权限分类', 'code': 'R21-DENIED',
            }, format='json')
        self.assertEqual(response.status_code, 403, response.data)
        self.assertEqual(record.call_count, 0)
        self.assertFalse(Category.objects.filter(code='R21-DENIED').exists())
        self.assertEqual(Category.objects.count(), before_objects)
        self.assertEqual(OperationAuditLog.objects.count(), before_audits)

    def test_anonymous_cannot_write(self):
        self.client.force_authenticate(user=None)
        before_objects = Category.objects.count()
        before_audits = OperationAuditLog.objects.count()
        response = self.client.post('/api/inventory/categories/', {
            'name': '匿名分类', 'code': 'R21-ANON',
        }, format='json')
        self.assertIn(response.status_code, (401, 403), response.data)
        self.assertFalse(Category.objects.filter(code='R21-ANON').exists())
        self.assertEqual(Category.objects.count(), before_objects)
        self.assertEqual(OperationAuditLog.objects.count(), before_audits)

    def test_delete_still_works_and_audits_before_delete(self):
        target = Category.objects.create(name='待删除分类', code='R21-DELETE-OK')
        before_count = OperationAuditLog.objects.count()
        response = self.client.delete(f'/api/inventory/categories/{target.pk}/')
        self.assertEqual(response.status_code, 204, response.data)
        self.assertFalse(Category.objects.filter(pk=target.pk).exists())
        audits = self._audit_for('category_deleted', target.pk)
        self.assertEqual(audits.count(), 1)
        self.assertEqual(audits.get().before_data.get('code'), 'R21-DELETE-OK')
        self.assertEqual(OperationAuditLog.objects.count(), before_count + 1)

    def test_delete_rolls_back_audit_when_delete_is_blocked(self):
        # 被资产引用的分类（ItemType.category 受 PROTECT 保护）：删除失败时
        # 不得留下“已删除”的孤儿审计行。
        before_audits = OperationAuditLog.objects.count()
        response = self.client.delete(f'/api/inventory/categories/{self.category.pk}/')
        self.assertEqual(response.status_code, 400, response.data)
        self.assertTrue(Category.objects.filter(pk=self.category.pk).exists())
        self.assertEqual(OperationAuditLog.objects.count(), before_audits)
        self.assertFalse(self._audit_for('category_deleted', self.category.pk).exists())


class LabelJobAuditAtomicTests(_AuditAtomicBase):
    def setUp(self):
        super().setUp()
        self.printer = self.make_user('r21-printer', groups=('warehouse_label_print',))
        self.client.force_authenticate(user=self.printer)

    def _create_job(self):
        return self.client.post(
            '/api/inventory/label-jobs/', {'asset_ids': [str(self.asset.id)]}, format='json',
        )

    def test_create_success_writes_job_and_exactly_one_audit(self):
        before_count = OperationAuditLog.objects.count()
        response = self._create_job()
        self.assertEqual(response.status_code, 201, response.data)
        job = AssetLabelPrintJob.objects.get(id=response.data['job_id'])
        self.assertEqual(job.status, AssetLabelPrintJob.Status.PENDING)
        self.assertEqual(job.requested_by_id, self.printer.pk)
        self.assertEqual(response.data, {
            'job_id': str(job.id), 'asset_count': job.asset_count, 'status': 'pending',
        })
        audits = OperationAuditLog.objects.filter(
            action='asset_label_job_created', target_model='inventory.assetlabelprintjob', target_id=job.pk,
        )
        self.assertEqual(audits.count(), 1)
        audit = audits.get()
        self.assertEqual(audit.actor_id, self.printer.pk)
        self.assertEqual(audit.after_data.get('asset_count'), 1)
        self.assertEqual(audit.after_data.get('template'), 'asset-label-60x40')
        self.assertEqual(OperationAuditLog.objects.count(), before_count + 1)

    def test_create_rolls_back_job_and_audit_when_audit_write_fails(self):
        before_jobs = AssetLabelPrintJob.objects.count()
        before_audits = OperationAuditLog.objects.count()
        with mock.patch('apps.inventory.label_views.record_operation', side_effect=AUDIT_FAILURE) as record:
            with self.assertRaisesMessage(RuntimeError, 'injected audit write failure'):
                self._create_job()
        self.assertEqual(record.call_count, 1)
        self.assertEqual(AssetLabelPrintJob.objects.count(), before_jobs)
        self.assertEqual(OperationAuditLog.objects.count(), before_audits)

    def test_cancel_pending_job_success_sets_state_and_audits_once(self):
        job = AssetLabelPrintJob.objects.create(payload={'labels': []}, asset_count=1, requested_by=self.printer)
        before_count = OperationAuditLog.objects.count()
        response = self.client.post(f'/api/inventory/label-jobs/{job.id}/cancel/', {}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data, {'job_id': str(job.id), 'status': 'cancelled'})
        job.refresh_from_db()
        self.assertEqual(job.status, AssetLabelPrintJob.Status.CANCELLED)
        self.assertIsNotNone(job.finished_at)
        audits = OperationAuditLog.objects.filter(
            action='asset_label_job_cancelled', target_model='inventory.assetlabelprintjob', target_id=job.pk,
        )
        self.assertEqual(audits.count(), 1)
        self.assertEqual(audits.get().actor_id, self.printer.pk)
        self.assertEqual(OperationAuditLog.objects.count(), before_count + 1)

    def test_cancel_rolls_back_status_and_audit_when_audit_write_fails(self):
        job = AssetLabelPrintJob.objects.create(payload={'labels': []}, asset_count=1, requested_by=self.printer)
        original_finished_at = job.finished_at
        before_audits = OperationAuditLog.objects.count()
        with mock.patch('apps.inventory.label_views.record_operation', side_effect=AUDIT_FAILURE) as record:
            with self.assertRaisesMessage(RuntimeError, 'injected audit write failure'):
                self.client.post(f'/api/inventory/label-jobs/{job.id}/cancel/', {}, format='json')
        self.assertEqual(record.call_count, 1)
        job.refresh_from_db()
        self.assertEqual(job.status, AssetLabelPrintJob.Status.PENDING)
        self.assertEqual(job.finished_at, original_finished_at)
        self.assertEqual(OperationAuditLog.objects.count(), before_audits)

    def _claim(self, client_name='r21-pc'):
        return self.client.post('/api/inventory/label-jobs/claim/', {'client_name': client_name}, format='json')

    def test_claim_success_sets_lease_and_writes_one_audit(self):
        job = AssetLabelPrintJob.objects.create(payload={'labels': []}, asset_count=1, requested_by=self.printer)
        response = self._claim()
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['job']['id'], str(job.id))
        job.refresh_from_db()
        self.assertEqual(job.status, AssetLabelPrintJob.Status.CLAIMED)
        self.assertEqual(job.claimed_by, 'r21-pc')
        self.assertEqual(job.claimed_by_user_id, self.printer.pk)
        self.assertTrue(job.claim_token_hash)
        self.assertEqual(job.attempt_count, 1)
        audits = OperationAuditLog.objects.filter(
            action='asset_label_job_claimed', target_id=job.pk,
        )
        self.assertEqual(audits.count(), 1)
        self.assertEqual(audits.get().actor_id, self.printer.pk)

    def test_claim_rolls_back_lease_and_audit_when_audit_write_fails(self):
        job = AssetLabelPrintJob.objects.create(payload={'labels': []}, asset_count=1, requested_by=self.printer)
        before_audits = OperationAuditLog.objects.count()
        with mock.patch('apps.inventory.label_views.record_operation', side_effect=AUDIT_FAILURE) as record:
            with self.assertRaisesMessage(RuntimeError, 'injected audit write failure'):
                self._claim()
        self.assertEqual(record.call_count, 1)
        job.refresh_from_db()
        self.assertEqual(job.status, AssetLabelPrintJob.Status.PENDING)
        self.assertEqual(job.claimed_by, '')
        self.assertIsNone(job.claimed_by_user_id)
        self.assertEqual(job.claim_token_hash, '')
        self.assertIsNone(job.claim_expires_at)
        self.assertEqual(job.attempt_count, 0)
        self.assertEqual(OperationAuditLog.objects.count(), before_audits)

    def _claimed_job(self):
        created = self._create_job()
        self.assertEqual(created.status_code, 201, created.data)
        claimed = self._claim()
        self.assertEqual(claimed.status_code, 200, claimed.data)
        return AssetLabelPrintJob.objects.get(id=created.data['job_id']), claimed.data['job']['claim_token']

    def test_finish_success_sets_printed_and_audits_once(self):
        job, token = self._claimed_job()
        response = self.client.post(
            f'/api/inventory/label-jobs/{job.id}/finish/',
            {'success': True, 'claim_token': token}, format='json',
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data, {'job_id': str(job.id), 'status': 'printed'})
        job.refresh_from_db()
        self.assertEqual(job.status, AssetLabelPrintJob.Status.PRINTED)
        self.assertIsNotNone(job.finished_at)
        self.assertEqual(OperationAuditLog.objects.filter(
            action='asset_label_job_printed', target_id=job.pk,
        ).count(), 1)

    def test_finish_failure_report_sets_failed_and_audits_once(self):
        job, token = self._claimed_job()
        response = self.client.post(
            f'/api/inventory/label-jobs/{job.id}/finish/',
            {'success': False, 'message': '打印机脱机', 'claim_token': token}, format='json',
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data, {'job_id': str(job.id), 'status': 'failed'})
        job.refresh_from_db()
        self.assertEqual(job.status, AssetLabelPrintJob.Status.FAILED)
        self.assertIn('打印机脱机', job.error_message)
        self.assertEqual(OperationAuditLog.objects.filter(
            action='asset_label_job_failed', target_id=job.pk,
        ).count(), 1)

    def test_finish_rolls_back_status_and_audit_when_audit_write_fails(self):
        job, token = self._claimed_job()
        before_audits = OperationAuditLog.objects.count()
        with mock.patch('apps.inventory.label_views.record_operation', side_effect=AUDIT_FAILURE) as record:
            with self.assertRaisesMessage(RuntimeError, 'injected audit write failure'):
                self.client.post(
                    f'/api/inventory/label-jobs/{job.id}/finish/',
                    {'success': True, 'claim_token': token}, format='json',
                )
        self.assertEqual(record.call_count, 1)
        job.refresh_from_db()
        self.assertEqual(job.status, AssetLabelPrintJob.Status.CLAIMED)
        self.assertIsNone(job.finished_at)
        self.assertEqual(OperationAuditLog.objects.count(), before_audits)

    def test_retry_success_requeues_and_audits_once(self):
        job = AssetLabelPrintJob.objects.create(
            payload={'labels': []}, asset_count=1, requested_by=self.printer,
            status=AssetLabelPrintJob.Status.FAILED, error_message='打印机脱机',
            claimed_by='pc', claimed_by_user=self.printer,
            claim_token_hash='x' * 64, attempt_count=1,
        )
        response = self.client.post(f'/api/inventory/label-jobs/{job.id}/retry/', {}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data, {'job_id': str(job.id), 'status': 'pending'})
        job.refresh_from_db()
        self.assertEqual(job.status, AssetLabelPrintJob.Status.PENDING)
        self.assertEqual(job.claimed_by, '')
        self.assertEqual(job.claim_token_hash, '')
        self.assertEqual(OperationAuditLog.objects.filter(
            action='asset_label_job_retried', target_id=job.pk,
        ).count(), 1)

    def test_retry_rolls_back_status_and_audit_when_audit_write_fails(self):
        job = AssetLabelPrintJob.objects.create(
            payload={'labels': []}, asset_count=1, requested_by=self.printer,
            status=AssetLabelPrintJob.Status.FAILED, error_message='打印机脱机',
            claimed_by='pc', claimed_by_user=self.printer,
            claim_token_hash='x' * 64, attempt_count=1,
        )
        before_audits = OperationAuditLog.objects.count()
        with mock.patch('apps.inventory.label_views.record_operation', side_effect=AUDIT_FAILURE) as record:
            with self.assertRaisesMessage(RuntimeError, 'injected audit write failure'):
                self.client.post(f'/api/inventory/label-jobs/{job.id}/retry/', {}, format='json')
        self.assertEqual(record.call_count, 1)
        job.refresh_from_db()
        self.assertEqual(job.status, AssetLabelPrintJob.Status.FAILED)
        self.assertEqual(job.claimed_by, 'pc')
        self.assertEqual(job.claim_token_hash, 'x' * 64)
        self.assertEqual(OperationAuditLog.objects.count(), before_audits)

    def test_claim_token_and_permission_rules_unchanged(self):
        job, token = self._claimed_job()
        wrong = self.client.post(
            f'/api/inventory/label-jobs/{job.id}/finish/',
            {'success': True, 'claim_token': 'wrong'}, format='json',
        )
        self.assertEqual(wrong.status_code, 403, wrong.data)
        job.refresh_from_db()
        self.assertEqual(job.status, AssetLabelPrintJob.Status.CLAIMED)

        other = self.make_user('r21-other-printer', groups=('warehouse_label_print',))
        self.client.force_authenticate(user=other)
        other_user = self.client.post(
            f'/api/inventory/label-jobs/{job.id}/finish/',
            {'success': True, 'claim_token': token}, format='json',
        )
        self.assertEqual(other_user.status_code, 403, other_user.data)
        no_client = self.client.post('/api/inventory/label-jobs/claim/', {'client_name': ''}, format='json')
        self.assertEqual(no_client.status_code, 400, no_client.data)
        job.refresh_from_db()
        self.assertEqual(job.status, AssetLabelPrintJob.Status.CLAIMED)
        self.assertEqual(OperationAuditLog.objects.filter(action='asset_label_job_claimed').count(), 1)

    def test_user_without_print_permission_cannot_create_or_cancel(self):
        job = AssetLabelPrintJob.objects.create(payload={'labels': []}, asset_count=1, requested_by=self.printer)
        other = self.make_user('r21-not-printer')
        self.client.force_authenticate(user=other)
        before_jobs = AssetLabelPrintJob.objects.count()
        before_audits = OperationAuditLog.objects.count()
        with mock.patch('apps.inventory.label_views.record_operation', side_effect=AUDIT_FAILURE) as record:
            created = self._create_job()
            cancelled = self.client.post(f'/api/inventory/label-jobs/{job.id}/cancel/', {}, format='json')
        self.assertEqual(created.status_code, 403, created.data)
        self.assertEqual(cancelled.status_code, 403, cancelled.data)
        self.assertEqual(record.call_count, 0)
        self.assertEqual(AssetLabelPrintJob.objects.count(), before_jobs)
        job.refresh_from_db()
        self.assertEqual(job.status, AssetLabelPrintJob.Status.PENDING)
        self.assertEqual(OperationAuditLog.objects.count(), before_audits)

    def test_anonymous_cannot_create_or_cancel(self):
        job = AssetLabelPrintJob.objects.create(payload={'labels': []}, asset_count=1, requested_by=self.printer)
        self.client.force_authenticate(user=None)
        before_jobs = AssetLabelPrintJob.objects.count()
        before_audits = OperationAuditLog.objects.count()
        created = self._create_job()
        cancelled = self.client.post(f'/api/inventory/label-jobs/{job.id}/cancel/', {}, format='json')
        self.assertIn(created.status_code, (401, 403), created.data)
        self.assertIn(cancelled.status_code, (401, 403), cancelled.data)
        self.assertEqual(AssetLabelPrintJob.objects.count(), before_jobs)
        job.refresh_from_db()
        self.assertEqual(job.status, AssetLabelPrintJob.Status.PENDING)
        self.assertEqual(OperationAuditLog.objects.count(), before_audits)

    def test_invalid_create_and_invalid_cancel_remain_unchanged(self):
        before_audits = OperationAuditLog.objects.count()
        invalid_create = self.client.post('/api/inventory/label-jobs/', {'asset_ids': []}, format='json')
        self.assertEqual(invalid_create.status_code, 400)
        self.assertEqual(AssetLabelPrintJob.objects.count(), 0)

        job = AssetLabelPrintJob.objects.create(payload={'labels': []}, asset_count=1, requested_by=self.printer)
        job.status = AssetLabelPrintJob.Status.PRINTED
        job.save(update_fields=['status', 'updated_at'])
        before_jobs = AssetLabelPrintJob.objects.count()
        invalid_cancel = self.client.post(f'/api/inventory/label-jobs/{job.id}/cancel/', {}, format='json')
        self.assertEqual(invalid_cancel.status_code, 409, invalid_cancel.data)
        job.refresh_from_db()
        self.assertEqual(job.status, AssetLabelPrintJob.Status.PRINTED)
        self.assertEqual(AssetLabelPrintJob.objects.count(), before_jobs)
        self.assertEqual(OperationAuditLog.objects.count(), before_audits)
