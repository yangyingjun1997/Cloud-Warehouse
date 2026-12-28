"""R21-P1-02 补修 F1 回归：Web 标签打印作业建单与审计同事务。

走真实 URL `/warehouse/qr-labels/` → 权限装饰器 → 视图 → 模型 → 审计；
使用 TransactionTestCase，避免 TestCase 的隐式外层事务把失败“假回滚”。
"""

from unittest import mock
from urllib.parse import urlencode

from django.contrib import messages
from django.contrib.messages import get_messages
from django.db import connection
from django.test import TransactionTestCase
from django.urls import reverse

from apps.common.models import OperationAuditLog
from apps.common.testing.fixtures import WarehouseTestFixture

from apps.inventory.label_services import build_asset_labels, labels_to_print_payload
from apps.inventory.models import (
    Asset,
    AssetLabelPrintJob,
    Category,
    InventoryDomain,
    ItemType,
)


# legacy.py 在 send_to_printer 分支内 `from apps.common.audit import record_operation`，
# 每次请求都取该模块的当前属性，所以 patch 这个路径能打到真实调用方。
AUDIT_PATH = 'apps.common.audit.record_operation'
AUDIT_FAILURE = RuntimeError('R21-P1-02 F1 injected audit write failure')
TEMPLATE = 'asset-label-60x40'


class LegacyQrLabelAtomicTests(WarehouseTestFixture, TransactionTestCase):
    def setUp(self):
        self.printer = self.make_user(
            'r21-f1-printer', groups=('warehouse_label_print',),
        )
        self.category = Category.objects.create(name='F1 事务测试分类', code='R21-F1-CAT')
        self.item_type = ItemType.objects.create(
            name='F1 事务测试类型', code='R21-F1-TYPE',
            category=self.category, is_serialized=True,
        )
        # TransactionTestCase 每个用例后 flush，数据迁移预置的归属域不会保留。
        domain, _ = InventoryDomain.objects.get_or_create(
            code='MARKET',
            defaults={'name': '市场资产', 'code_scheme': InventoryDomain.CodeScheme.MARKET_GENERATED},
        )
        self.asset = Asset.objects.create(
            domain=domain,
            name='F1 事务测试资产甲',
            item_type=self.item_type,
            system_asset_no='AST-R21F1-0001',
            asset_code='SC-R21F1-0001',
            serial_number='SN-R21F1-0001',
        )
        self.asset_b = Asset.objects.create(
            domain=domain,
            name='F1 事务测试资产乙',
            item_type=self.item_type,
            system_asset_no='AST-R21F1-0002',
            asset_code='SC-R21F1-0002',
            serial_number='SN-R21F1-0002',
        )
        self.client.force_login(self.printer)

    def _post(self, asset, *, printer_name='F1 测试打印机'):
        return self.client.post('/warehouse/qr-labels/', {
            'asset_ids': [str(asset.id)],
            'send_to_printer': '1',
            'printer_name': printer_name,
        })

    def _expected_location(self, asset):
        return (
            f"{reverse('warehouse_qr_labels')}?"
            f"{urlencode({'asset_ids': [str(asset.id)]}, doseq=True)}"
        )

    def _audits_for(self, job):
        return OperationAuditLog.objects.filter(
            action='asset_label_job_created',
            target_model='inventory.assetlabelprintjob',
            target_id=job.pk,
        )

    def test_send_to_printer_creates_one_job_one_audit_and_keeps_success_redirect(self):
        before_audits = OperationAuditLog.objects.count()
        response = self._post(self.asset)

        # PRG 重定向与成功消息保持原语义。
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response['Location'], self._expected_location(self.asset))
        sent = list(get_messages(response.wsgi_request))
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0].level, messages.SUCCESS)
        self.assertEqual(sent[0].message, '已发送 1 张标签到贴纸打印机，打印机会自动取走。')

        # 作业恰 1 个，字段与 payload 结构与修复前一致。
        jobs = AssetLabelPrintJob.objects.filter(requested_by=self.printer)
        self.assertEqual(jobs.count(), 1)
        job = jobs.get()
        self.assertEqual(job.status, AssetLabelPrintJob.Status.PENDING)
        self.assertEqual(job.template, TEMPLATE)
        self.assertEqual(job.asset_count, 1)
        self.assertEqual(job.printer_name, 'F1 测试打印机')
        expected_payload = labels_to_print_payload(build_asset_labels([self.asset]))
        self.assertEqual(job.payload, expected_payload)
        self.assertEqual(job.payload['template'], TEMPLATE)
        self.assertEqual(job.payload['count'], 1)
        self.assertEqual(
            [label['asset_id'] for label in job.payload['labels']],
            [str(self.asset.id)],
        )

        # 对应审计恰 1 条，after 快照字段与原文案不变。
        self.assertEqual(OperationAuditLog.objects.count(), before_audits + 1)
        audits = self._audits_for(job)
        self.assertEqual(audits.count(), 1)
        audit = audits.get()
        self.assertEqual(audit.actor_id, self.printer.pk)
        self.assertEqual(audit.before_data, {})
        self.assertEqual(audit.after_data, {
            'asset_count': 1,
            'template': TEMPLATE,
            'source': 'warehouse_management',
        })
        self.assertEqual(audit.summary, '创建标签打印作业，共 1 张')
        self.assertFalse(connection.in_atomic_block)

    def test_audit_failure_rolls_back_new_job_and_audit_and_propagates(self):
        before_jobs = AssetLabelPrintJob.objects.count()
        before_audits = OperationAuditLog.objects.count()
        in_atomic_at_audit = []

        def fail_audit(*args, **kwargs):
            in_atomic_at_audit.append(connection.in_atomic_block)
            raise AUDIT_FAILURE

        with mock.patch(AUDIT_PATH, side_effect=fail_audit) as record:
            with self.assertRaisesMessage(RuntimeError, 'injected audit write failure'):
                self._post(self.asset)

        # 调用方确实走到被注入的函数，且当时已在 atomic 块内；异常未吞、块已退出。
        self.assertEqual(record.call_count, 1)
        self.assertEqual(in_atomic_at_audit, [True])
        self.assertFalse(connection.in_atomic_block)
        # 作业与审计都没有留下（含对应审计、无孤儿作业）。
        self.assertEqual(AssetLabelPrintJob.objects.count(), before_jobs)
        self.assertEqual(OperationAuditLog.objects.count(), before_audits)
        self.assertFalse(
            OperationAuditLog.objects.filter(action='asset_label_job_created').exists()
        )

    def test_audit_failure_does_not_add_job_when_earlier_job_exists(self):
        # 先正常建一个作业，用作“已有作业不新增”的对照。
        first = self._post(self.asset)
        self.assertEqual(first.status_code, 302)
        self.assertEqual(AssetLabelPrintJob.objects.count(), 1)
        self.assertEqual(OperationAuditLog.objects.count(), 1)
        existing_job = AssetLabelPrintJob.objects.get()
        existing_audit = OperationAuditLog.objects.get()
        in_atomic_at_audit = []

        def fail_audit(*args, **kwargs):
            in_atomic_at_audit.append(connection.in_atomic_block)
            raise AUDIT_FAILURE

        with mock.patch(AUDIT_PATH, side_effect=fail_audit) as record:
            with self.assertRaisesMessage(RuntimeError, 'injected audit write failure'):
                self._post(self.asset_b)

        self.assertEqual(record.call_count, 1)
        self.assertEqual(in_atomic_at_audit, [True])
        self.assertFalse(connection.in_atomic_block)
        self.assertEqual(AssetLabelPrintJob.objects.count(), 1)
        self.assertEqual(OperationAuditLog.objects.count(), 1)
        self.assertEqual(AssetLabelPrintJob.objects.get().pk, existing_job.pk)
        self.assertEqual(OperationAuditLog.objects.get().pk, existing_audit.pk)
        self.assertEqual(
            [label['asset_id'] for label in existing_job.payload['labels']],
            [str(self.asset.id)],
        )

    def test_repeated_post_within_30s_reuses_job_with_info_and_redirect(self):
        first = self._post(self.asset)
        self.assertEqual(first.status_code, 302)
        # 像浏览器一样跟随 PRG 的 GET，消费掉首个响应里的 success 消息
        # （消息存于 cookie，真实重定向页会读取并清除，不留到第二次 POST）。
        page = self.client.get(first['Location'])
        self.assertEqual(page.status_code, 200)
        self.assertEqual(AssetLabelPrintJob.objects.count(), 1)
        self.assertEqual(OperationAuditLog.objects.count(), 1)
        job = AssetLabelPrintJob.objects.get()

        second = self._post(self.asset)

        # 幂等复用：不新建第二个作业/审计，给出信息提示并仍重定向回打印页。
        self.assertEqual(second.status_code, 302)
        self.assertEqual(second['Location'], self._expected_location(self.asset))
        # 如果首个 success 消息仍留在队列里，这里会是 2 条；只认本次新增的 info。
        sent = [m for m in get_messages(second.wsgi_request) if m.level == messages.INFO]
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0].level, messages.INFO)
        self.assertEqual(sent[0].message, '该批次标签刚刚已提交过（1 张），未重复创建打印作业。')
        self.assertEqual(AssetLabelPrintJob.objects.count(), 1)
        self.assertEqual(AssetLabelPrintJob.objects.get().pk, job.pk)
        self.assertEqual(OperationAuditLog.objects.count(), 1)
        self.assertEqual(self._audits_for(job).count(), 1)
        self.assertFalse(connection.in_atomic_block)

    def test_user_without_label_print_permission_cannot_create_job_or_audit(self):
        employee = self.make_user('r21-f1-employee')
        self.client.force_login(employee)
        before_jobs = AssetLabelPrintJob.objects.count()
        before_audits = OperationAuditLog.objects.count()

        with mock.patch(AUDIT_PATH, side_effect=AUDIT_FAILURE) as record:
            response = self._post(self.asset)

        # 既有权限装饰器行为：无权限账号被重定向、不进入建单逻辑。
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response['Location'], reverse('home'))
        self.assertEqual(record.call_count, 0)
        self.assertEqual(AssetLabelPrintJob.objects.count(), before_jobs)
        self.assertEqual(OperationAuditLog.objects.count(), before_audits)
        self.assertFalse(AssetLabelPrintJob.objects.exists())
        self.assertFalse(
            OperationAuditLog.objects.filter(action='asset_label_job_created').exists()
        )
