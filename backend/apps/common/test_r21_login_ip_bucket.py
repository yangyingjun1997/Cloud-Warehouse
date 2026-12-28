"""R21-P1-06 回归：/login/ 表单失败限流必须按真实客户端 IP 分桶。

全部使用 Django 测试框架创建的隔离 SQLite 测试库与合成账号；通过真实
Django Client POST /login/，不读取、不修改 runtime-data/db.sqlite3 或生产限流数据。
"""

from __future__ import annotations

import hashlib

from django.contrib.auth import get_user_model
from django.test import Client, RequestFactory, TestCase, override_settings
from django.utils import timezone

from apps.common.auth_throttle import account_key, get_client_ip, ip_key
from apps.common.auth_views import RateLimitedAuthenticationForm
from apps.common.models import LoginThrottleState, SecurityAuditEvent

User = get_user_model()

PASSWORD = 'R21-login-bucket-pass'
WRONG_PASSWORD = 'R21-login-bucket-wrong'
INVALID_MESSAGE = '用户名或密码不正确，请重新输入。'
BLOCKED_MESSAGE = '登录失败次数过多，请稍后再试。'

# 与 settings.py 的默认值一致；用 override_settings 固定，避免受本机环境变量影响。
DEFAULT_LIMITS = {
    'LOGIN_RATE_LIMIT_FAILURES': 5,
    'LOGIN_RATE_LIMIT_IP_FAILURES': 20,
    'LOGIN_RATE_LIMIT_WINDOW_SECONDS': 300,
    'LOGIN_RATE_LIMIT_LOCKOUT_SECONDS': 900,
}


def digest(value: str) -> str:
    """与限流/安全审计落库口径一致（casefold 后 SHA-256）。"""

    return hashlib.sha256(value.casefold().encode('utf-8')).hexdigest()


class LoginIpBucketRegressionBase(TestCase):
    def make_user(self, username, *, active=True, password=PASSWORD):
        user = User.objects.create_user(username=username, password=password)
        if not active:
            user.is_active = False
            user.save(update_fields=['is_active'])
        return user

    def post_login(self, client_ip, username, password, *, client=None, **headers):
        # 默认每次新建 Client，避免上一个请求的登录会话 Cookie 污染下一个“客户端”。
        return (client or Client()).post(
            '/login/',
            {'username': username, 'password': password},
            REMOTE_ADDR=client_ip,
            **headers,
        )

    def fail_login(self, client_ip, username, *, client=None, **headers):
        return self.post_login(
            client_ip, username, WRONG_PASSWORD, client=client, **headers
        )

    def login(self, client_ip, username, *, password=PASSWORD, client=None, **headers):
        return self.post_login(client_ip, username, password, client=client, **headers)

    def assert_invalid_credentials(self, response):
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, INVALID_MESSAGE)
        self.assertNotContains(response, BLOCKED_MESSAGE)
        self.assertNotIn('sessionid', response.cookies)

    def assert_rate_limited(self, response):
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, BLOCKED_MESSAGE)
        self.assertNotIn('sessionid', response.cookies)

    def assert_success(self, response):
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response['Location'], '/')
        self.assertIn('sessionid', response.cookies)

    def assert_no_unknown_ip_bucket(self):
        self.assertFalse(LoginThrottleState.objects.filter(key=ip_key('unknown')).exists())
        self.assertFalse(SecurityAuditEvent.objects.filter(ip_hash=digest('unknown')).exists())


class LoginIpBucketIsolationTests(LoginIpBucketRegressionBase):
    @override_settings(
        LOGIN_RATE_LIMIT_FAILURES=50,
        LOGIN_RATE_LIMIT_IP_FAILURES=20,
        LOGIN_RATE_LIMIT_WINDOW_SECONDS=300,
        LOGIN_RATE_LIMIT_LOCKOUT_SECONDS=900,
        TRUSTED_PROXY_IPS=(),
    )
    def test_different_remote_addrs_get_their_own_bucket_and_audit_hash(self):
        """直连的三个不同对端分别记账，表单最终保留 request，不再落到 unknown。"""

        cases = [
            ('203.0.113.61', 'r21-bucket-a'),
            ('198.51.100.62', 'r21-bucket-b'),
            ('127.0.0.1', 'r21-bucket-c'),
        ]
        for _ip, username in cases:
            self.make_user(username)

        for ip, username in cases:
            response = self.fail_login(ip, username)
            self.assert_invalid_credentials(response)
            form = response.context['form']
            self.assertIsInstance(form, RateLimitedAuthenticationForm)
            self.assertIsNotNone(form.request)
            self.assertEqual(get_client_ip(form.request), ip)

        for ip, username in cases:
            ip_state = LoginThrottleState.objects.get(key=ip_key(ip))
            self.assertEqual(ip_state.failure_count, 1)
            self.assertIsNone(ip_state.blocked_until)
            account_state = LoginThrottleState.objects.get(key=account_key(username))
            self.assertEqual(account_state.failure_count, 1)
            self.assertIsNone(account_state.blocked_until)

            event = SecurityAuditEvent.objects.get(
                event_type='login_failed',
                subject_hash=digest(username),
            )
            self.assertEqual(event.ip_hash, digest(ip))
            self.assertNotEqual(event.ip_hash, digest('unknown'))

        self.assertEqual(LoginThrottleState.objects.filter(key__startswith='ip:').count(), 3)
        self.assert_no_unknown_ip_bucket()

    @override_settings(**DEFAULT_LIMITS, TRUSTED_PROXY_IPS=())
    def test_default_threshold_twenty_failures_from_distinct_ips_never_share_a_bucket(self):
        """默认阈值下 20 个不同 IP 各记 1 次，不形成可拦其他 IP 的共享 unknown 桶。"""

        cases = [
            (f'203.0.113.{100 + index}', f'r21-default-ip-{index}')
            for index in range(20)
        ]
        for _ip, username in cases:
            self.make_user(username)

        for ip, username in cases:
            self.assert_invalid_credentials(self.fail_login(ip, username))

        ip_states = LoginThrottleState.objects.filter(key__startswith='ip:')
        self.assertEqual(ip_states.count(), 20)
        self.assertEqual(
            set(ip_states.values_list('key', flat=True)),
            {ip_key(ip) for ip, _username in cases},
        )
        self.assertFalse(ip_states.exclude(failure_count=1).exists())
        self.assertFalse(ip_states.exclude(blocked_until=None).exists())
        self.assertFalse(
            LoginThrottleState.objects.filter(blocked_until__gt=timezone.now()).exists()
        )
        # 每个账号只失败 1 次，未到账号阈值 5，也不应被锁。
        self.assertEqual(LoginThrottleState.objects.filter(key__startswith='account:').count(), 20)
        self.assertFalse(
            LoginThrottleState.objects.filter(
                key__startswith='account:', blocked_until__gt=timezone.now()
            ).exists()
        )
        self.assertEqual(SecurityAuditEvent.objects.filter(event_type='login_failed').count(), 20)
        self.assertEqual(SecurityAuditEvent.objects.filter(event_type='login_succeeded').count(), 0)
        self.assertFalse(
            SecurityAuditEvent.objects.filter(event_type='login_failed').exclude(
                ip_hash__in={digest(ip) for ip, _username in cases}
            ).exists()
        )
        self.assert_no_unknown_ip_bucket()

        # 紧接着从第 21 个真实 IP 用另一账号的正确密码：必须能正常登录。
        self.make_user('r21-default-correct')
        new_ip = '203.0.113.250'
        response = self.login(new_ip, 'r21-default-correct')
        self.assert_success(response)
        success = SecurityAuditEvent.objects.get(
            event_type='login_succeeded', subject_hash=digest('r21-default-correct')
        )
        self.assertEqual(success.ip_hash, digest(new_ip))
        self.assertFalse(
            LoginThrottleState.objects.filter(key=account_key('r21-default-correct')).exists()
        )
        self.assertFalse(LoginThrottleState.objects.filter(key=ip_key(new_ip)).exists())
        self.assert_no_unknown_ip_bucket()

    @override_settings(
        LOGIN_RATE_LIMIT_FAILURES=50,
        LOGIN_RATE_LIMIT_IP_FAILURES=2,
        LOGIN_RATE_LIMIT_WINDOW_SECONDS=300,
        LOGIN_RATE_LIMIT_LOCKOUT_SECONDS=900,
        TRUSTED_PROXY_IPS=(),
    )
    def test_ip_threshold_locks_only_that_ip(self):
        """一个 IP 达阈值后，该 IP 换账号也被拦；其他 IP 的正确密码仍可登录。"""

        for username in (
            'r21-lock-victim-a',
            'r21-lock-victim-b',
            'r21-lock-same-ip-other',
            'r21-lock-other-ip',
        ):
            self.make_user(username)

        locked_ip = '203.0.113.70'
        for username in ('r21-lock-victim-a', 'r21-lock-victim-b'):
            self.assert_invalid_credentials(self.fail_login(locked_ip, username))

        state = LoginThrottleState.objects.get(key=ip_key(locked_ip))
        self.assertEqual(state.failure_count, 2)
        self.assertIsNotNone(state.blocked_until)
        self.assertGreater(state.blocked_until, timezone.now())

        # 同一个被锁 IP 换一个从未失败过的账号，即使密码正确也在认证前被拦。
        blocked = self.login(locked_ip, 'r21-lock-same-ip-other')
        self.assert_rate_limited(blocked)
        blocked_event = SecurityAuditEvent.objects.get(
            event_type='login_blocked',
            subject_hash=digest('r21-lock-same-ip-other'),
        )
        self.assertEqual(blocked_event.ip_hash, digest(locked_ip))
        self.assertFalse(
            LoginThrottleState.objects.filter(key=account_key('r21-lock-same-ip-other')).exists()
        )
        # 被拦的请求不再累加 IP 计数。
        state.refresh_from_db()
        self.assertEqual(state.failure_count, 2)

        # 另一个真实 IP 的正确密码账号仍能成功，登录事件也对应这个真实 IP。
        other_ip = '203.0.113.71'
        ok = self.login(other_ip, 'r21-lock-other-ip')
        self.assert_success(ok)
        success = SecurityAuditEvent.objects.get(
            event_type='login_succeeded', subject_hash=digest('r21-lock-other-ip')
        )
        self.assertEqual(success.ip_hash, digest(other_ip))
        self.assertFalse(LoginThrottleState.objects.filter(key=ip_key(other_ip)).exists())
        self.assertFalse(
            LoginThrottleState.objects.filter(key=account_key('r21-lock-other-ip')).exists()
        )

        # 曾在被锁 IP 上失败过 1 次的账号，从第三个 IP 用正确密码仍能成功并清掉账号计数。
        third_ip = '203.0.113.72'
        ok_other_side = self.login(third_ip, 'r21-lock-victim-a')
        self.assert_success(ok_other_side)
        success_other = SecurityAuditEvent.objects.get(
            event_type='login_succeeded', subject_hash=digest('r21-lock-victim-a')
        )
        self.assertEqual(success_other.ip_hash, digest(third_ip))
        self.assertFalse(
            LoginThrottleState.objects.filter(key=account_key('r21-lock-victim-a')).exists()
        )

        # 被锁 IP 的限流没有因其账号在其他 IP 成功而消失。
        state.refresh_from_db()
        self.assertGreater(state.blocked_until, timezone.now())
        self.assertEqual(state.failure_count, 2)
        self.assertFalse(LoginThrottleState.objects.filter(key=ip_key(third_ip)).exists())
        self.assert_no_unknown_ip_bucket()

    @override_settings(
        LOGIN_RATE_LIMIT_FAILURES=2,
        LOGIN_RATE_LIMIT_IP_FAILURES=20,
        LOGIN_RATE_LIMIT_WINDOW_SECONDS=300,
        LOGIN_RATE_LIMIT_LOCKOUT_SECONDS=900,
        TRUSTED_PROXY_IPS=(),
    )
    def test_same_ip_same_account_threshold_still_blocks_and_account_lock_is_per_account(self):
        """同一 IP 同账号失败到账号阈值仍被拦，且不会误伤另一账号。"""

        self.make_user('r21-acct-locked')
        self.make_user('r21-acct-bystander')
        ip = '203.0.113.80'
        other_ip = '203.0.113.81'

        for _ in range(2):
            self.assert_invalid_credentials(self.fail_login(ip, 'r21-acct-locked'))

        account_state = LoginThrottleState.objects.get(key=account_key('r21-acct-locked'))
        self.assertEqual(account_state.failure_count, 2)
        self.assertIsNotNone(account_state.blocked_until)
        self.assertGreater(account_state.blocked_until, timezone.now())
        ip_state = LoginThrottleState.objects.get(key=ip_key(ip))
        self.assertEqual(ip_state.failure_count, 2)
        self.assertIsNone(ip_state.blocked_until)

        blocked = self.login(ip, 'r21-acct-locked')
        self.assert_rate_limited(blocked)
        blocked_event = SecurityAuditEvent.objects.get(
            event_type='login_blocked', subject_hash=digest('r21-acct-locked')
        )
        self.assertEqual(blocked_event.ip_hash, digest(ip))

        # 账号维度的锁不随来源 IP 改变（既有语义）：换 IP 仍被账号桶拦，事件仍按真实 IP 记。
        cross = self.login(other_ip, 'r21-acct-locked')
        self.assert_rate_limited(cross)
        self.assertTrue(
            SecurityAuditEvent.objects.filter(
                event_type='login_blocked',
                subject_hash=digest('r21-acct-locked'),
                ip_hash=digest(other_ip),
            ).exists()
        )

        # 同一来源的其他账号不受影响，仍能成功登录。
        ok = self.login(other_ip, 'r21-acct-bystander')
        self.assert_success(ok)
        self.assertFalse(LoginThrottleState.objects.filter(key=ip_key(other_ip)).exists())
        self.assertFalse(
            LoginThrottleState.objects.filter(key=account_key('r21-acct-bystander')).exists()
        )
        ip_state.refresh_from_db()
        self.assertEqual(ip_state.failure_count, 2)
        self.assert_no_unknown_ip_bucket()

    @override_settings(
        LOGIN_RATE_LIMIT_FAILURES=2,
        LOGIN_RATE_LIMIT_IP_FAILURES=20,
        LOGIN_RATE_LIMIT_WINDOW_SECONDS=300,
        LOGIN_RATE_LIMIT_LOCKOUT_SECONDS=900,
        TRUSTED_PROXY_IPS=(),
    )
    def test_success_clears_account_failures_but_keeps_real_ip_counter(self):
        """成功登录只清账号桶；IP 计数保留且仍落在真实 IP 上。"""

        self.make_user('r21-recover-ip')
        ip = '203.0.113.85'

        self.assert_invalid_credentials(self.fail_login(ip, 'r21-recover-ip'))
        account_state = LoginThrottleState.objects.get(key=account_key('r21-recover-ip'))
        self.assertEqual(account_state.failure_count, 1)
        self.assertEqual(LoginThrottleState.objects.get(key=ip_key(ip)).failure_count, 1)

        first = self.login(ip, 'r21-recover-ip')
        self.assert_success(first)
        self.assertFalse(
            LoginThrottleState.objects.filter(key=account_key('r21-recover-ip')).exists()
        )
        ip_state = LoginThrottleState.objects.get(key=ip_key(ip))
        self.assertEqual(ip_state.failure_count, 1)
        self.assertIsNone(ip_state.blocked_until)
        success = SecurityAuditEvent.objects.get(
            event_type='login_succeeded', subject_hash=digest('r21-recover-ip')
        )
        self.assertEqual(success.ip_hash, digest(ip))

        # 再次失败时账号计数从 0 重新开始，IP 计数继续累加；再次成功仍只清账号桶。
        self.assert_invalid_credentials(self.fail_login(ip, 'r21-recover-ip'))
        account_state = LoginThrottleState.objects.get(key=account_key('r21-recover-ip'))
        self.assertEqual(account_state.failure_count, 1)
        self.assertEqual(LoginThrottleState.objects.get(key=ip_key(ip)).failure_count, 2)

        second = self.login(ip, 'r21-recover-ip')
        self.assert_success(second)
        self.assertFalse(
            LoginThrottleState.objects.filter(key=account_key('r21-recover-ip')).exists()
        )
        self.assertEqual(LoginThrottleState.objects.get(key=ip_key(ip)).failure_count, 2)
        self.assertEqual(
            SecurityAuditEvent.objects.filter(
                event_type='login_succeeded', subject_hash=digest('r21-recover-ip')
            ).count(),
            2,
        )
        self.assert_no_unknown_ip_bucket()


class LoginIpResolutionRegressionTests(LoginIpBucketRegressionBase):
    @override_settings(
        LOGIN_RATE_LIMIT_FAILURES=50,
        LOGIN_RATE_LIMIT_IP_FAILURES=20,
        LOGIN_RATE_LIMIT_WINDOW_SECONDS=300,
        LOGIN_RATE_LIMIT_LOCKOUT_SECONDS=900,
        TRUSTED_PROXY_IPS=('127.0.0.1', '::1'),
    )
    def test_default_loopback_trusted_proxy_and_untrusted_peer_resolution(self):
        """默认信任回环代理时，表单桶/事件与 get_client_ip 同一口径。"""

        for username in (
            'r21-local-direct',
            'r21-proxied-real',
            'r21-proxied-xff',
            'r21-untrusted-peer',
        ):
            self.make_user(username)

        # 默认本机直连（无转发头）：127.0.0.1 就是客户端地址，不是 unknown。
        local = self.fail_login('127.0.0.1', 'r21-local-direct')
        self.assert_invalid_credentials(local)
        self.assertEqual(get_client_ip(local.wsgi_request), '127.0.0.1')
        self.assertEqual(
            LoginThrottleState.objects.get(key=ip_key('127.0.0.1')).failure_count, 1
        )

        # 受信回环代理：X-Real-IP 优先，最左 XFF 的伪造值不参与桶和事件。
        real_ip = '203.0.113.90'
        proxied = self.fail_login(
            '127.0.0.1',
            'r21-proxied-real',
            HTTP_X_REAL_IP=real_ip,
            HTTP_X_FORWARDED_FOR=f'203.0.113.199, {real_ip}',
        )
        self.assert_invalid_credentials(proxied)
        self.assertEqual(get_client_ip(proxied.wsgi_request), real_ip)
        self.assertEqual(LoginThrottleState.objects.get(key=ip_key(real_ip)).failure_count, 1)
        self.assertFalse(
            LoginThrottleState.objects.filter(key=ip_key('203.0.113.199')).exists()
        )
        event = SecurityAuditEvent.objects.get(
            event_type='login_failed', subject_hash=digest('r21-proxied-real')
        )
        self.assertEqual(event.ip_hash, digest(real_ip))
        self.assert_no_unknown_ip_bucket()

        # 受信代理只带 XFF 时取最右一跳（代理追加的真实来源）。
        forwarded_ip = '203.0.113.95'
        forwarded = self.fail_login(
            '127.0.0.1',
            'r21-proxied-xff',
            HTTP_X_FORWARDED_FOR=f'203.0.113.198, {forwarded_ip}',
        )
        self.assert_invalid_credentials(forwarded)
        self.assertEqual(get_client_ip(forwarded.wsgi_request), forwarded_ip)
        self.assertEqual(
            LoginThrottleState.objects.get(key=ip_key(forwarded_ip)).failure_count, 1
        )
        event = SecurityAuditEvent.objects.get(
            event_type='login_failed', subject_hash=digest('r21-proxied-xff')
        )
        self.assertEqual(event.ip_hash, digest(forwarded_ip))

        # 非受信对端即使带同样的转发头，也只认 REMOTE_ADDR，且不污染受信 IP 的桶。
        peer_ip = '198.51.100.91'
        untrusted = self.fail_login(
            peer_ip,
            'r21-untrusted-peer',
            HTTP_X_REAL_IP=real_ip,
            HTTP_X_FORWARDED_FOR=forwarded_ip,
        )
        self.assert_invalid_credentials(untrusted)
        self.assertEqual(get_client_ip(untrusted.wsgi_request), peer_ip)
        self.assertEqual(LoginThrottleState.objects.get(key=ip_key(peer_ip)).failure_count, 1)
        self.assertEqual(LoginThrottleState.objects.get(key=ip_key(real_ip)).failure_count, 1)
        event = SecurityAuditEvent.objects.get(
            event_type='login_failed', subject_hash=digest('r21-untrusted-peer')
        )
        self.assertEqual(event.ip_hash, digest(peer_ip))
        self.assert_no_unknown_ip_bucket()

    @override_settings(
        LOGIN_RATE_LIMIT_FAILURES=50,
        LOGIN_RATE_LIMIT_IP_FAILURES=20,
        LOGIN_RATE_LIMIT_WINDOW_SECONDS=300,
        LOGIN_RATE_LIMIT_LOCKOUT_SECONDS=900,
        TRUSTED_PROXY_IPS=(),
    )
    def test_direct_deployment_ignores_forwarding_headers_for_bucket_and_audit(self):
        """未配置受信代理时，伪造的转发头不能改变表单的 IP 桶或事件 ip_hash。"""

        self.make_user('r21-direct-forged')
        peer_ip = '203.0.113.93'
        response = self.fail_login(
            peer_ip,
            'r21-direct-forged',
            HTTP_X_REAL_IP='203.0.113.94',
            HTTP_X_FORWARDED_FOR='203.0.113.95',
        )
        self.assert_invalid_credentials(response)
        self.assertEqual(get_client_ip(response.wsgi_request), peer_ip)
        form = response.context['form']
        self.assertIsNotNone(form.request)
        self.assertEqual(get_client_ip(form.request), peer_ip)

        states = LoginThrottleState.objects.filter(key__startswith='ip:')
        self.assertEqual(list(states.values_list('key', flat=True)), [ip_key(peer_ip)])
        self.assertEqual(states.get().failure_count, 1)
        event = SecurityAuditEvent.objects.get(
            event_type='login_failed', subject_hash=digest('r21-direct-forged')
        )
        self.assertEqual(event.ip_hash, digest(peer_ip))
        self.assert_no_unknown_ip_bucket()


class LoginFormRequestAndDisabledAccountRegressionTests(LoginIpBucketRegressionBase):
    @override_settings(
        LOGIN_RATE_LIMIT_FAILURES=50,
        LOGIN_RATE_LIMIT_IP_FAILURES=20,
        LOGIN_RATE_LIMIT_WINDOW_SECONDS=300,
        LOGIN_RATE_LIMIT_LOCKOUT_SECONDS=900,
    )
    def test_form_keeps_request_with_keyword_or_positional_data(self):
        """直接构造表单（关键字或位置 data）时父类不会再把 request 重置为 None。"""

        self.make_user('r21-form-user')
        ip = '203.0.113.97'
        request = RequestFactory().post('/login/', REMOTE_ADDR=ip)

        for form in (
            RateLimitedAuthenticationForm(
                request=request,
                data={'username': 'r21-form-user', 'password': WRONG_PASSWORD},
            ),
            RateLimitedAuthenticationForm(
                request,
                {'username': 'r21-form-user', 'password': WRONG_PASSWORD},
            ),
        ):
            self.assertFalse(form.is_valid())
            self.assertIs(form.request, request)
            self.assertEqual(get_client_ip(form.request), ip)
            self.assertIn(INVALID_MESSAGE, form.non_field_errors())

        self.assertEqual(LoginThrottleState.objects.get(key=ip_key(ip)).failure_count, 2)
        self.assertEqual(
            LoginThrottleState.objects.get(key=account_key('r21-form-user')).failure_count, 2
        )
        self.assert_no_unknown_ip_bucket()

        # 正确的凭据仍通过同一表单成功，账号计数被清、request 保留。
        ok = RateLimitedAuthenticationForm(
            request=request,
            data={'username': 'r21-form-user', 'password': PASSWORD},
        )
        self.assertTrue(ok.is_valid())
        self.assertIs(ok.request, request)
        self.assertEqual(ok.get_user().get_username(), 'r21-form-user')
        self.assertFalse(
            LoginThrottleState.objects.filter(key=account_key('r21-form-user')).exists()
        )
        self.assertEqual(LoginThrottleState.objects.get(key=ip_key(ip)).failure_count, 2)

    @override_settings(
        LOGIN_RATE_LIMIT_FAILURES=50,
        LOGIN_RATE_LIMIT_IP_FAILURES=20,
        LOGIN_RATE_LIMIT_WINDOW_SECONDS=300,
        LOGIN_RATE_LIMIT_LOCKOUT_SECONDS=900,
        TRUSTED_PROXY_IPS=(),
    )
    def test_disabled_account_message_stays_and_events_use_real_ip(self):
        """修复 request 传递不改变停用账号提示，也不把停用事件打成 unknown。"""

        self.make_user('r21-disabled-user', active=False)
        ip = '203.0.113.96'

        # 密码正确但账号停用：仍给明确提示，不记失败计数（既有语义）。
        response = self.login(ip, 'r21-disabled-user')
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '该账号已停用，无法登录。如需恢复使用请联系系统管理员。')
        self.assertNotIn('sessionid', response.cookies)
        event = SecurityAuditEvent.objects.get(
            event_type='login_disabled_account', subject_hash=digest('r21-disabled-user')
        )
        self.assertEqual(event.ip_hash, digest(ip))
        self.assertFalse(LoginThrottleState.objects.exists())

        # 停用账号 + 错误密码：保持通用提示，并按真实 IP 记入失败桶与事件。
        wrong = self.fail_login(ip, 'r21-disabled-user')
        self.assertEqual(wrong.status_code, 200)
        self.assertNotContains(wrong, '已停用')
        self.assertContains(wrong, INVALID_MESSAGE)
        self.assertEqual(LoginThrottleState.objects.get(key=ip_key(ip)).failure_count, 1)
        failed = SecurityAuditEvent.objects.get(
            event_type='login_failed', subject_hash=digest('r21-disabled-user')
        )
        self.assertEqual(failed.ip_hash, digest(ip))
        self.assert_no_unknown_ip_bucket()
