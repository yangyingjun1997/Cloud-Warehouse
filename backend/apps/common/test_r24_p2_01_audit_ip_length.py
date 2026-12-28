"""R24-P2-01 回归：受信超长客户端 IP 不得让 OperationAuditLog 写入失败。

`auth_throttle.get_client_ip` 为限流/去噪摘要保留 128 字符上限；审计列宽以
`OperationAuditLog.ip_address` 的 max_length 为准。`record_operation` 在写出前
按列宽截断超长来源 IP（保留原值前缀），正常 IPv4/IPv6 原样保存。

覆盖：
- 请求 thread-local 中受信 X-Real-IP / XFF 最右一跳 / REMOTE_ADDR 超长时：
  不抛错、ip_address 为原值前缀且不超过模型列宽；限流入口仍返回 128 字符的原值。
- 正常 IPv4/IPv6、空请求上下文、超长 UA 边界。
- 真实 Django Client POST /permissions/ toggle_active：超长受信 IP 不再 500，
  业务对象成功变更且审计写入成功（SQLite 与 PostgreSQL 均执行）。
- PostgreSQL 对照：直接把超长 IP 交给 OperationAuditLog.objects.create 仍会抛
  DataError（证明未放宽模型/列宽，修复点在审计写入前）。
"""

from __future__ import annotations

from unittest import skipUnless

from django.contrib.auth import get_user_model
from django.db import DataError, connection, transaction
from django.test import Client, RequestFactory, TestCase, override_settings

from apps.common.audit import record_operation
from apps.common.audit_context import clear_current_request, set_current_request
from apps.common.auth_throttle import get_client_ip as get_throttle_client_ip
from apps.common.models import OperationAuditLog

User = get_user_model()

TRUSTED = ('127.0.0.1', '::1')
LONG_IP = ('proxy-supplied-' + 'x' * 150)[:128]
assert len(LONG_IP) == 128


def ip_field_max_length() -> int:
    return OperationAuditLog._meta.get_field('ip_address').max_length


def ua_field_max_length() -> int:
    return OperationAuditLog._meta.get_field('user_agent').max_length


class RecordOperationIpLengthTests(TestCase):
    """模型层：record_operation 写出前按列宽截断，正常来源不受影响。"""

    def setUp(self):
        self.actor = User.objects.create_user(
            username='r24-p2-01-actor', password='R24-p2-01-pass',
        )
        self.target = User.objects.create_user(
            username='r24-p2-01-target', password='R24-p2-01-pass',
        )
        clear_current_request()

    def tearDown(self):
        clear_current_request()

    def record(self, action='r24_p2_01_probe'):
        return record_operation(self.actor, action, self.target, summary='R24-P2-01 探针')

    @override_settings(TRUSTED_PROXY_IPS=TRUSTED)
    def test_long_trusted_x_real_ip_is_truncated_to_prefix_without_raising(self):
        request = RequestFactory().post(
            '/permissions/',
            REMOTE_ADDR='127.0.0.1',
            HTTP_X_REAL_IP=LONG_IP,
            HTTP_X_FORWARDED_FOR='1.2.3.4, 198.51.100.1',
        )
        # 修复只发生在审计写入前：限流/摘要入口仍返回原有 128 字符口径。
        self.assertEqual(get_throttle_client_ip(request), LONG_IP)
        set_current_request(request)
        log = self.record()
        max_length = ip_field_max_length()
        self.assertLessEqual(len(log.ip_address), max_length)
        self.assertEqual(log.ip_address, LONG_IP[:max_length])
        self.assertTrue(LONG_IP.startswith(log.ip_address))
        self.assertEqual(log.actor, self.actor)

    @override_settings(TRUSTED_PROXY_IPS=TRUSTED)
    def test_long_trusted_xff_rightmost_hop_is_truncated(self):
        request = RequestFactory().post(
            '/permissions/',
            REMOTE_ADDR='127.0.0.1',
            HTTP_X_FORWARDED_FOR=f'1.2.3.4, {LONG_IP}',
        )
        self.assertEqual(get_throttle_client_ip(request), LONG_IP)
        set_current_request(request)
        log = self.record()
        self.assertEqual(log.ip_address, LONG_IP[:ip_field_max_length()])

    @override_settings(TRUSTED_PROXY_IPS=())
    def test_long_remote_addr_without_trusted_proxy_is_truncated(self):
        # REMOTE_ADDR 实际来自 socket，这里仅验证共享解析入口返回超长值时同样安全。
        request = RequestFactory().post('/', REMOTE_ADDR=LONG_IP)
        self.assertEqual(get_throttle_client_ip(request), LONG_IP)
        set_current_request(request)
        log = self.record()
        self.assertEqual(log.ip_address, LONG_IP[:ip_field_max_length()])

    @override_settings(TRUSTED_PROXY_IPS=TRUSTED)
    def test_long_x_real_ip_without_trusted_proxy_is_ignored(self):
        request = RequestFactory().post(
            '/permissions/', REMOTE_ADDR='198.51.100.23', HTTP_X_REAL_IP=LONG_IP,
        )
        set_current_request(request)
        log = self.record()
        self.assertEqual(log.ip_address, '198.51.100.23')

    @override_settings(TRUSTED_PROXY_IPS=TRUSTED)
    def test_normal_ipv4_and_ipv6_are_saved_unchanged(self):
        for index, client_ip in enumerate(
            ('203.0.113.77', '198.51.100.23', '2001:db8::1', '::ffff:192.0.2.9'),
        ):
            with self.subTest(client_ip=client_ip):
                request = RequestFactory().post(
                    '/permissions/', REMOTE_ADDR='127.0.0.1', HTTP_X_REAL_IP=client_ip,
                )
                set_current_request(request)
                log = self.record(action=f'r24_p2_01_ip_{index}')
                self.assertEqual(log.ip_address, client_ip)

    def test_exact_column_width_ip_is_not_trimmed(self):
        boundary_ip = ('edge-' + 'y' * 100)[:ip_field_max_length()]
        self.assertEqual(len(boundary_ip), ip_field_max_length())
        request = RequestFactory().post('/', REMOTE_ADDR=boundary_ip)
        set_current_request(request)
        log = self.record()
        self.assertEqual(log.ip_address, boundary_ip)

    def test_without_request_context_ip_and_user_agent_are_blank(self):
        log = self.record()
        self.assertEqual(log.ip_address, '')
        self.assertEqual(log.user_agent, '')

    def test_long_user_agent_is_truncated_to_model_width(self):
        long_ua = 'Agent/' + 'u' * 400
        request = RequestFactory().post('/', HTTP_USER_AGENT=long_ua)
        set_current_request(request)
        log = self.record()
        self.assertEqual(len(log.user_agent), ua_field_max_length())
        self.assertEqual(log.user_agent, long_ua[:ua_field_max_length()])


class PermissionToggleWithLongTrustedIpTests(TestCase):
    """真实 Client POST：超长受信 IP 下 toggle_active 成功且审计按列宽保存。"""

    @override_settings(TRUSTED_PROXY_IPS=TRUSTED)
    def test_toggle_active_succeeds_and_audits_truncated_ip(self):
        admin = User.objects.create_superuser(
            username='r24-p2-01-admin', password='R24-p2-01-pass', email='',
        )
        target = User.objects.create_user(
            username='r24-p2-01-toggle-target', password='R24-p2-01-pass',
        )
        client = Client()
        client.force_login(admin, backend='django.contrib.auth.backends.ModelBackend')
        response = client.post(
            '/permissions/',
            {'action': 'toggle_active', 'user_id': str(target.pk)},
            REMOTE_ADDR='127.0.0.1',
            HTTP_X_REAL_IP=LONG_IP,
            HTTP_X_FORWARDED_FOR='1.2.3.4, 198.51.100.1',
        )
        self.assertEqual(response.status_code, 302)
        target.refresh_from_db()
        self.assertFalse(target.is_active)
        log = OperationAuditLog.objects.get(
            action='account_disabled', target_id=target.pk,
        )
        self.assertEqual(log.ip_address, LONG_IP[:ip_field_max_length()])
        self.assertLessEqual(len(log.ip_address), ip_field_max_length())
        self.assertEqual(log.actor, admin)
        self.assertTrue(log.user_agent == '' or len(log.user_agent) <= ua_field_max_length())


@skipUnless(connection.vendor == 'postgresql', '需要 PostgreSQL varchar 列宽校验语义。')
class PostgreSqlAuditIpLengthTests(TestCase):
    """PG 对照：模型列宽与直接 create 的旧 DataError 未被放宽。"""

    def test_long_ip_still_raises_data_error_when_created_directly(self):
        with self.assertRaises(DataError):
            with transaction.atomic():
                OperationAuditLog.objects.create(
                    action='r24_p2_01_direct_long_ip',
                    target_model='auth.user',
                    ip_address=LONG_IP,
                )
        self.assertFalse(
            OperationAuditLog.objects.filter(action='r24_p2_01_direct_long_ip').exists()
        )

    @override_settings(TRUSTED_PROXY_IPS=TRUSTED)
    def test_record_operation_in_postgresql_with_long_trusted_ip(self):
        actor = User.objects.create_user(
            username='r24-p2-01-pg-actor', password='R24-p2-01-pass',
        )
        target = User.objects.create_user(
            username='r24-p2-01-pg-target', password='R24-p2-01-pass',
        )
        request = RequestFactory().post(
            '/permissions/', REMOTE_ADDR='127.0.0.1', HTTP_X_REAL_IP=LONG_IP,
        )
        set_current_request(request)
        try:
            log = record_operation(actor, 'r24_p2_01_pg_probe', target)
        finally:
            clear_current_request()
        log.refresh_from_db()
        self.assertEqual(log.ip_address, LONG_IP[:ip_field_max_length()])
        self.assertEqual(log.ip_address, LONG_IP[:64])
