"""R21-P2-03 回归：审计与限流统一使用受信代理解析后的客户端 IP。

全部使用 Django 测试框架创建的隔离 SQLite 测试库与合成账号；通过真实
Django Client 访问 /system/settings/，不读取、不修改 runtime-data/db.sqlite3
或生产审计/限流数据。

覆盖：
- audit_context.get_client_ip 与 auth_throttle.get_client_ip 对同一请求返回同一值；
  不可信 REMOTE 只认 REMOTE；受信 REMOTE 优先 X-Real-IP，其次 XFF 最右一跳，
  绝不取客户端可伪造的 XFF 最左项；无白名单/无 request/请求上下文清理。
- record_operation 写入的 OperationAuditLog.ip_address 使用统一 IP。
- role_required 的 permission_denied 事件 ip_hash 使用统一 IP；同一主体同路径
  同真实客户端重复被拒仍去噪为 1 条，改变 XFF 最左值不新增事件；X-Real-IP
  改变才按新的真实客户端记事件；不可信直连伪造头不改变审计 IP 与去噪。
"""

from __future__ import annotations

import hashlib

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import Client, RequestFactory, SimpleTestCase, TestCase, override_settings

from apps.common import audit_context, auth_throttle
from apps.common.audit_context import (
    clear_current_request,
    get_client_ip as get_audit_client_ip,
    set_current_request,
)
from apps.common.auth_throttle import get_client_ip as get_throttle_client_ip
from apps.common.models import OperationAuditLog, SecurityAuditEvent

User = get_user_model()

DEFAULT_TRUSTED = ('127.0.0.1', '::1')
REAL_IP = '203.0.113.77'
PROXY_SEEN = '203.0.113.10'
FORGED_LEFT = '1.2.3.4'


def digest(value: str) -> str:
    """与安全审计/限流落库口径一致（casefold 后 SHA-256）。"""

    return hashlib.sha256(value.casefold().encode('utf-8')).hexdigest()


class ClientIpResolutionTests(SimpleTestCase):
    """两个入口必须对同一个请求返回同一个受信代理后的客户端 IP。"""

    def assert_unified(self, request, expected):
        self.assertEqual(get_audit_client_ip(request), expected)
        self.assertEqual(get_throttle_client_ip(request), expected)

    @override_settings(TRUSTED_PROXY_IPS=DEFAULT_TRUSTED)
    def test_trusted_proxy_prefers_x_real_ip_over_forged_xff_leftmost(self):
        request = RequestFactory().get(
            '/',
            REMOTE_ADDR='127.0.0.1',
            HTTP_X_REAL_IP=REAL_IP,
            HTTP_X_FORWARDED_FOR=f'{FORGED_LEFT}, {PROXY_SEEN}',
        )
        self.assert_unified(request, REAL_IP)
        self.assertNotEqual(get_audit_client_ip(request), FORGED_LEFT)
        self.assertNotEqual(get_throttle_client_ip(request), FORGED_LEFT)

    @override_settings(TRUSTED_PROXY_IPS=DEFAULT_TRUSTED)
    def test_trusted_proxy_xff_only_uses_rightmost_hop(self):
        request = RequestFactory().get(
            '/',
            REMOTE_ADDR='127.0.0.1',
            HTTP_X_FORWARDED_FOR=f'{FORGED_LEFT}, {PROXY_SEEN}',
        )
        self.assert_unified(request, PROXY_SEEN)
        self.assertNotEqual(get_audit_client_ip(request), FORGED_LEFT)

    @override_settings(TRUSTED_PROXY_IPS=DEFAULT_TRUSTED)
    def test_trusted_proxy_xff_rightmost_ignores_empty_and_extra_left_entries(self):
        request = RequestFactory().get(
            '/',
            REMOTE_ADDR='::1',
            HTTP_X_FORWARDED_FOR=f'9.9.9.9, 198.51.100.1, {PROXY_SEEN}',
        )
        self.assert_unified(request, PROXY_SEEN)

    @override_settings(TRUSTED_PROXY_IPS=DEFAULT_TRUSTED)
    def test_untrusted_remote_ignores_forged_x_real_ip_and_xff(self):
        request = RequestFactory().get(
            '/',
            REMOTE_ADDR='198.51.100.23',
            HTTP_X_REAL_IP=REAL_IP,
            HTTP_X_FORWARDED_FOR=f'{FORGED_LEFT}, {PROXY_SEEN}',
        )
        self.assert_unified(request, '198.51.100.23')

    @override_settings(TRUSTED_PROXY_IPS=('198.51.100.23',))
    def test_custom_allowlisted_proxy_can_supply_forwarded_identity(self):
        request = RequestFactory().get(
            '/',
            REMOTE_ADDR='198.51.100.23',
            HTTP_X_REAL_IP=REAL_IP,
            HTTP_X_FORWARDED_FOR=f'{FORGED_LEFT}, {PROXY_SEEN}',
        )
        self.assert_unified(request, REAL_IP)

    @override_settings(TRUSTED_PROXY_IPS=())
    def test_no_trusted_proxy_configuration_falls_back_to_remote(self):
        request = RequestFactory().get(
            '/',
            REMOTE_ADDR='127.0.0.1',
            HTTP_X_REAL_IP=REAL_IP,
            HTTP_X_FORWARDED_FOR=f'{FORGED_LEFT}, {PROXY_SEEN}',
        )
        self.assert_unified(request, '127.0.0.1')

    @override_settings(TRUSTED_PROXY_IPS=DEFAULT_TRUSTED)
    def test_trusted_proxy_without_forwarded_headers_falls_back_to_remote(self):
        request = RequestFactory().get('/', REMOTE_ADDR='127.0.0.1')
        self.assert_unified(request, '127.0.0.1')

    @override_settings(TRUSTED_PROXY_IPS=DEFAULT_TRUSTED)
    def test_whitespace_only_forwarded_headers_fall_back_to_remote(self):
        request = RequestFactory().get(
            '/',
            REMOTE_ADDR='127.0.0.1',
            HTTP_X_REAL_IP='   ',
            HTTP_X_FORWARDED_FOR='  ,  ',
        )
        self.assert_unified(request, '127.0.0.1')

    @override_settings(TRUSTED_PROXY_IPS=DEFAULT_TRUSTED)
    def test_thread_local_request_is_used_when_argument_omitted(self):
        request = RequestFactory().get(
            '/',
            REMOTE_ADDR='127.0.0.1',
            HTTP_X_REAL_IP=REAL_IP,
            HTTP_X_FORWARDED_FOR=f'{FORGED_LEFT}, {PROXY_SEEN}',
        )
        clear_current_request()
        try:
            self.assertEqual(get_audit_client_ip(), '')
            set_current_request(request)
            self.assertEqual(get_audit_client_ip(), REAL_IP)
            self.assertEqual(get_audit_client_ip(), get_throttle_client_ip(request))
        finally:
            clear_current_request()
        self.assertEqual(get_audit_client_ip(), '')

    def test_missing_request_or_missing_meta_does_not_raise(self):
        clear_current_request()
        try:
            self.assertEqual(audit_context.get_client_ip(None), '')
            self.assertEqual(audit_context.get_client_ip(object()), '')
            # 只有 META 为空字典的请求走共享实现，返回其既有默认值而非抛错。
            self.assertEqual(
                audit_context.get_client_ip(RequestFactory().get('/')),
                auth_throttle.get_client_ip(RequestFactory().get('/')),
            )
        finally:
            clear_current_request()


class AuditIpIntegrationTests(TestCase):
    """真实 Django Client + AuditContextMiddleware 下的审计/拒绝记录。"""

    def setUp(self):
        admin_group, _ = Group.objects.get_or_create(name='warehouse_admin')
        self.admin = User.objects.create_user(
            username='r21-audit-ip-admin', password='R21-audit-ip-pass',
        )
        self.admin.groups.add(admin_group)
        self.operator = User.objects.create_user(
            username='r21-audit-ip-operator', password='R21-audit-ip-pass',
        )

    def post_settings(self, client_ip, *, client=None, **headers):
        client = client or Client()
        client.force_login(self.admin, backend='django.contrib.auth.backends.ModelBackend')
        return client.post(
            '/system/settings/',
            {'site_name': 'R21 审计 IP 测试仓库', 'subtitle': '统一来源口径'},
            REMOTE_ADDR=client_ip,
            **headers,
        )

    def deny_settings(self, client_ip, *, client=None, **headers):
        client = client or Client()
        client.force_login(
            self.operator, backend='django.contrib.auth.backends.ModelBackend',
        )
        return client.get('/system/settings/', REMOTE_ADDR=client_ip, **headers)

    def denied_events(self):
        return SecurityAuditEvent.objects.filter(event_type='permission_denied')

    @override_settings(TRUSTED_PROXY_IPS=DEFAULT_TRUSTED)
    def test_record_operation_uses_x_real_ip_under_trusted_proxy(self):
        response = self.post_settings(
            '127.0.0.1',
            HTTP_X_REAL_IP=REAL_IP,
            HTTP_X_FORWARDED_FOR=f'{FORGED_LEFT}, {PROXY_SEEN}',
        )
        self.assertEqual(response.status_code, 302)
        log = OperationAuditLog.objects.get(action='site_settings_updated')
        self.assertEqual(log.actor, self.admin)
        self.assertEqual(log.ip_address, REAL_IP)
        self.assertNotEqual(log.ip_address, FORGED_LEFT)

    @override_settings(TRUSTED_PROXY_IPS=DEFAULT_TRUSTED)
    def test_record_operation_uses_rightmost_xff_when_trusted_and_no_x_real_ip(self):
        response = self.post_settings(
            '127.0.0.1',
            HTTP_X_FORWARDED_FOR=f'{FORGED_LEFT}, {PROXY_SEEN}',
        )
        self.assertEqual(response.status_code, 302)
        log = OperationAuditLog.objects.get(action='site_settings_updated')
        self.assertEqual(log.ip_address, PROXY_SEEN)
        self.assertNotEqual(log.ip_address, FORGED_LEFT)

    @override_settings(TRUSTED_PROXY_IPS=DEFAULT_TRUSTED)
    def test_record_operation_ignores_forged_headers_from_untrusted_peer(self):
        response = self.post_settings(
            '198.51.100.23',
            HTTP_X_REAL_IP=REAL_IP,
            HTTP_X_FORWARDED_FOR=f'{FORGED_LEFT}, {PROXY_SEEN}',
        )
        self.assertEqual(response.status_code, 302)
        log = OperationAuditLog.objects.get(action='site_settings_updated')
        self.assertEqual(log.ip_address, '198.51.100.23')

    @override_settings(TRUSTED_PROXY_IPS=())
    def test_record_operation_without_trusted_proxies_uses_remote(self):
        response = self.post_settings(
            '127.0.0.1',
            HTTP_X_REAL_IP=REAL_IP,
            HTTP_X_FORWARDED_FOR=f'{FORGED_LEFT}, {PROXY_SEEN}',
        )
        self.assertEqual(response.status_code, 302)
        log = OperationAuditLog.objects.get(action='site_settings_updated')
        self.assertEqual(log.ip_address, '127.0.0.1')

    @override_settings(TRUSTED_PROXY_IPS=DEFAULT_TRUSTED)
    def test_permission_denied_hash_and_metadata_use_x_real_ip(self):
        response = self.deny_settings(
            '127.0.0.1',
            HTTP_X_REAL_IP=REAL_IP,
            HTTP_X_FORWARDED_FOR=f'{FORGED_LEFT}, {PROXY_SEEN}',
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, '/')
        event = self.denied_events().get()
        self.assertEqual(event.ip_hash, digest(REAL_IP))
        self.assertNotEqual(event.ip_hash, digest(FORGED_LEFT))
        self.assertEqual(
            event.metadata,
            {'path': '/system/settings/', 'reason': 'insufficient_role'},
        )
        self.assertEqual(
            event.subject_hash, digest(self.operator.get_username()),
        )
        # 没有写入权限被拒绝的操作审计。
        self.assertFalse(
            OperationAuditLog.objects.filter(action='site_settings_updated').exists()
        )

    @override_settings(TRUSTED_PROXY_IPS=DEFAULT_TRUSTED)
    def test_permission_denied_hash_uses_rightmost_xff_without_x_real_ip(self):
        response = self.deny_settings(
            '127.0.0.1',
            HTTP_X_FORWARDED_FOR=f'{FORGED_LEFT}, {PROXY_SEEN}',
        )
        self.assertEqual(response.status_code, 302)
        event = self.denied_events().get()
        self.assertEqual(event.ip_hash, digest(PROXY_SEEN))
        self.assertNotEqual(event.ip_hash, digest(FORGED_LEFT))

    @override_settings(TRUSTED_PROXY_IPS=DEFAULT_TRUSTED)
    def test_varying_forged_xff_leftmost_under_trusted_proxy_stays_deduped(self):
        headers = {
            'HTTP_X_REAL_IP': REAL_IP,
            'HTTP_X_FORWARDED_FOR': f'{FORGED_LEFT}, {PROXY_SEEN}',
        }
        for _ in range(2):
            response = self.deny_settings('127.0.0.1', **headers)
            self.assertEqual(response.status_code, 302)
        self.assertEqual(self.denied_events().count(), 1)

        for forged_left in ('5.6.7.8', '9.10.11.12', '2001:db8::1'):
            response = self.deny_settings(
                '127.0.0.1',
                HTTP_X_REAL_IP=REAL_IP,
                HTTP_X_FORWARDED_FOR=f'{forged_left}, {PROXY_SEEN}',
            )
            self.assertEqual(response.status_code, 302)
            self.assertEqual(self.denied_events().count(), 1)

        event = self.denied_events().get()
        self.assertEqual(event.ip_hash, digest(REAL_IP))

        # X-Real-IP 变化代表受信代理观测到的真实客户端变化，按新 IP 记一条；
        # 同一伪造 XFF 最左值并不能把新真实客户端隐藏或合并。
        response = self.deny_settings(
            '127.0.0.1',
            HTTP_X_REAL_IP='203.0.113.88',
            HTTP_X_FORWARDED_FOR=f'{FORGED_LEFT}, {PROXY_SEEN}',
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.denied_events().count(), 2)
        self.assertEqual(
            set(self.denied_events().values_list('ip_hash', flat=True)),
            {digest(REAL_IP), digest('203.0.113.88')},
        )

    @override_settings(TRUSTED_PROXY_IPS=DEFAULT_TRUSTED)
    def test_varying_forged_xff_leftmost_under_xff_only_stays_deduped(self):
        for forged_left in ('1.2.3.4', '5.6.7.8', '9.10.11.12'):
            response = self.deny_settings(
                '127.0.0.1',
                HTTP_X_FORWARDED_FOR=f'{forged_left}, {PROXY_SEEN}',
            )
            self.assertEqual(response.status_code, 302)
        self.assertEqual(self.denied_events().count(), 1)
        self.assertEqual(
            self.denied_events().get().ip_hash, digest(PROXY_SEEN),
        )

    @override_settings(TRUSTED_PROXY_IPS=DEFAULT_TRUSTED)
    def test_untrusted_direct_forgeries_do_not_change_ip_or_break_deduping(self):
        for index, forged_left in enumerate(('1.2.3.4', '5.6.7.8', '9.10.11.12')):
            response = self.deny_settings(
                '198.51.100.23',
                HTTP_X_REAL_IP=f'203.0.113.{90 + index}',
                HTTP_X_FORWARDED_FOR=f'{forged_left}, {PROXY_SEEN}',
            )
            self.assertEqual(response.status_code, 302)
        self.assertEqual(self.denied_events().count(), 1)
        event = self.denied_events().get()
        self.assertEqual(event.ip_hash, digest('198.51.100.23'))
        for forged in (FORGED_LEFT, REAL_IP, PROXY_SEEN, '203.0.113.90'):
            self.assertNotEqual(event.ip_hash, digest(forged))

    @override_settings(TRUSTED_PROXY_IPS=())
    def test_no_trusted_proxies_denial_uses_remote_and_stays_deduped(self):
        for forged_left in ('1.2.3.4', '5.6.7.8'):
            response = self.deny_settings(
                '127.0.0.1',
                HTTP_X_REAL_IP=REAL_IP,
                HTTP_X_FORWARDED_FOR=f'{forged_left}, {PROXY_SEEN}',
            )
            self.assertEqual(response.status_code, 302)
        self.assertEqual(self.denied_events().count(), 1)
        self.assertEqual(self.denied_events().get().ip_hash, digest('127.0.0.1'))

    @override_settings(TRUSTED_PROXY_IPS=('198.51.100.23',))
    def test_allowlisted_proxy_denial_uses_x_real_ip_not_remote(self):
        response = self.deny_settings(
            '198.51.100.23',
            HTTP_X_REAL_IP=REAL_IP,
            HTTP_X_FORWARDED_FOR=f'{FORGED_LEFT}, {PROXY_SEEN}',
        )
        self.assertEqual(response.status_code, 302)
        event = self.denied_events().get()
        self.assertEqual(event.ip_hash, digest(REAL_IP))
        self.assertNotEqual(event.ip_hash, digest('198.51.100.23'))
