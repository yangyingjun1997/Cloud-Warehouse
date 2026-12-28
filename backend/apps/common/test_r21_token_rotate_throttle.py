"""R21-P2-04 回归：令牌 rotate/revoke 必须在写入前消费令牌限流额度。

全部使用 Django 测试框架创建的隔离 SQLite 测试库与合成账号，通过真实
URL /api/auth/token/rotate/ 与 /api/auth/token/revoke/ 走 DRF APIClient；
不读取、不修改 runtime-data/db.sqlite3 或任何真实账号、令牌、审计、限流。
"""

from __future__ import annotations

from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient, APIRequestFactory, force_authenticate

from apps.common.api_throttle import api_account_key, api_ip_key
from apps.common.api_views import RotateApiTokenView
from apps.common.models import (
    ApiAccessToken,
    ApiThrottleState,
    OperationAuditLog,
)
from apps.common.token_services import hash_token, issue_token

User = get_user_model()

PASSWORD = 'R21-token-throttle-pass'
ROTATE_URL = '/api/auth/token/rotate/'
REVOKE_URL = '/api/auth/token/revoke/'
ISSUE_URL = '/api/auth/token/'
ME_URL = '/api/accounts/me/'
TOO_MANY_DETAIL = '请求过于频繁，请稍后再试。'

# 用 override_settings 固定，避免受本机 backend/.env 的环境变量影响。
TOKEN_LIMITS = {
    'API_RATE_LIMIT_IP_REQUESTS': 30,
    'API_RATE_LIMIT_ACCOUNT_REQUESTS': 10,
    'API_RATE_LIMIT_WINDOW_SECONDS': 60,
    'TRUSTED_PROXY_IPS': ('127.0.0.1', '::1'),
}
ACCOUNT_ONE_IP_100 = {
    'API_RATE_LIMIT_IP_REQUESTS': 100,
    'API_RATE_LIMIT_ACCOUNT_REQUESTS': 1,
    'API_RATE_LIMIT_WINDOW_SECONDS': 60,
    'TRUSTED_PROXY_IPS': ('127.0.0.1', '::1'),
}
IP_ONE_ACCOUNT_100 = {
    'API_RATE_LIMIT_IP_REQUESTS': 1,
    'API_RATE_LIMIT_ACCOUNT_REQUESTS': 100,
    'API_RATE_LIMIT_WINDOW_SECONDS': 60,
    'TRUSTED_PROXY_IPS': ('127.0.0.1', '::1'),
}


def token_client(raw_token):
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f'Token {raw_token}')
    return client


class TokenThrottleBase(TestCase):
    def make_user(self, username, password=PASSWORD):
        return User.objects.create_user(username=username, password=password)

    def issue(self, user, **kwargs):
        return issue_token(user, **kwargs)

    def rotate(self, raw_token, **extra):
        return token_client(raw_token).post(ROTATE_URL, **extra)

    def revoke(self, raw_token, **extra):
        return token_client(raw_token).post(REVOKE_URL, **extra)

    def assert_rate_limited(self, response):
        self.assertEqual(response.status_code, 429)
        self.assertEqual(response.json()['detail'], TOO_MANY_DETAIL)
        self.assertGreaterEqual(int(response['Retry-After']), 1)
        self.assertLessEqual(int(response['Retry-After']), 60)

    def audit_count(self, action):
        return OperationAuditLog.objects.filter(action=action).count()

    def assert_no_plaintext_in_throttle_keys(self, *values):
        for value in values:
            self.assertFalse(ApiThrottleState.objects.filter(key__contains=value).exists())


class TokenRotateThrottleTests(TokenThrottleBase):
    @override_settings(**TOKEN_LIMITS)
    def test_rotate_within_limit_returns_new_token_and_invalidates_old(self):
        user = self.make_user('rotate-positive')
        old_token, old_raw = self.issue(user)

        response = self.rotate(old_raw)

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertTrue(body.get('token'))
        self.assertIn('expires_at', body)
        self.assertNotEqual(body['token'], old_raw)
        self.assertEqual(token_client(old_raw).get(ME_URL).status_code, 401)
        self.assertEqual(token_client(body['token']).get(ME_URL).status_code, 200)

        old_token.refresh_from_db()
        self.assertIsNotNone(old_token.revoked_at)
        self.assertIsNotNone(old_token.replaced_by_id)
        self.assertEqual(ApiAccessToken.objects.filter(user=user).count(), 2)
        new_row = ApiAccessToken.objects.get(token_hash=hash_token(body['token']))
        self.assertEqual(new_row.pk, old_token.replaced_by_id)

        audits = OperationAuditLog.objects.filter(action='api_token_rotated')
        self.assertEqual(audits.count(), 1)
        audit = audits.get()
        self.assertEqual(audit.actor_id, user.pk)
        self.assertEqual(audit.target_id, new_row.pk)
        self.assertIn('轮换 API 访问令牌', audit.summary)
        self.assertIn(old_token.token_prefix, audit.summary)
        self.assertIsNotNone(audit.after_data.get('expires_at'))

    @override_settings(**TOKEN_LIMITS)
    def test_small_number_of_rotations_does_not_trigger_throttle(self):
        user = self.make_user('rotate-small')
        _token, raw = self.issue(user)

        for _ in range(3):
            response = self.rotate(raw)
            self.assertEqual(response.status_code, 200)
            raw = response.json()['token']

        self.assertEqual(self.audit_count('api_token_rotated'), 3)
        self.assertEqual(ApiThrottleState.objects.get(key=api_account_key(user.username)).request_count, 3)
        self.assertEqual(ApiThrottleState.objects.get(key=api_ip_key('127.0.0.1')).request_count, 3)

    @override_settings(
        API_RATE_LIMIT_IP_REQUESTS=100,
        API_RATE_LIMIT_ACCOUNT_REQUESTS=2,
        API_RATE_LIMIT_WINDOW_SECONDS=60,
        TRUSTED_PROXY_IPS=('127.0.0.1', '::1'),
    )
    def test_rotation_over_account_limit_returns_429_without_writing(self):
        user = self.make_user('rotate-limited')
        _original, raw = self.issue(user)

        first = self.rotate(raw)
        self.assertEqual(first.status_code, 200)
        second = self.rotate(first.json()['token'])
        self.assertEqual(second.status_code, 200)
        active_raw = second.json()['token']
        token_count = ApiAccessToken.objects.filter(user=user).count()
        self.assertEqual(token_count, 3)
        self.assertEqual(self.audit_count('api_token_rotated'), 2)

        limited = self.rotate(active_raw)

        self.assert_rate_limited(limited)
        # 429 之后没有新令牌、没有撤销、没有新审计；第二次返回的令牌仍有效。
        self.assertEqual(ApiAccessToken.objects.filter(user=user).count(), token_count)
        self.assertEqual(self.audit_count('api_token_rotated'), 2)
        self.assertEqual(self.audit_count('api_token_revoked'), 0)
        active = ApiAccessToken.objects.get(token_hash=hash_token(active_raw))
        self.assertIsNone(active.revoked_at)
        self.assertEqual(token_client(active_raw).get(ME_URL).status_code, 200)

        account_state = ApiThrottleState.objects.get(key=api_account_key(user.username))
        self.assertEqual(account_state.request_count, 2)
        self.assert_no_plaintext_in_throttle_keys(user.username, '127.0.0.1', active_raw)

    @override_settings(
        API_RATE_LIMIT_IP_REQUESTS=2,
        API_RATE_LIMIT_ACCOUNT_REQUESTS=100,
        API_RATE_LIMIT_WINDOW_SECONDS=60,
        TRUSTED_PROXY_IPS=('127.0.0.1', '::1'),
    )
    def test_rotation_over_ip_limit_returns_429_without_writing(self):
        first_user = self.make_user('rotate-ip-first')
        second_user = self.make_user('rotate-ip-second')
        _t1, raw1 = self.issue(first_user)
        _t2, raw2 = self.issue(second_user)

        self.assertEqual(self.rotate(raw1).status_code, 200)
        self.assertEqual(self.rotate(raw2).status_code, 200)
        token_count = ApiAccessToken.objects.count()
        audit_count = self.audit_count('api_token_rotated')

        third_user = self.make_user('rotate-ip-third')
        third_token, raw3 = self.issue(third_user)
        limited = self.rotate(raw3)

        self.assert_rate_limited(limited)
        self.assertEqual(ApiAccessToken.objects.count(), token_count + 1)
        self.assertEqual(self.audit_count('api_token_rotated'), audit_count)
        self.assertEqual(self.audit_count('api_token_revoked'), 0)
        third_token.refresh_from_db()
        self.assertIsNone(third_token.revoked_at)
        ip_state = ApiThrottleState.objects.get(key=api_ip_key('127.0.0.1'))
        self.assertEqual(ip_state.request_count, 2)

    @override_settings(**TOKEN_LIMITS)
    def test_rotation_does_not_consume_business_bucket(self):
        user = self.make_user('rotate-business')
        _token, raw = self.issue(user)

        self.assertEqual(self.rotate(raw).status_code, 200)

        self.assertFalse(ApiThrottleState.objects.filter(key__contains='business:').exists())


class TokenRevokeThrottleTests(TokenThrottleBase):
    @override_settings(**TOKEN_LIMITS)
    def test_revoke_within_limit_succeeds_once_with_single_audit(self):
        user = self.make_user('revoke-positive')
        token, raw = self.issue(user)

        response = self.revoke(raw)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['detail'], '当前令牌已撤销。')
        token.refresh_from_db()
        self.assertIsNotNone(token.revoked_at)
        self.assertEqual(token_client(raw).get(ME_URL).status_code, 401)
        audits = OperationAuditLog.objects.filter(action='api_token_revoked')
        self.assertEqual(audits.count(), 1)
        audit = audits.get()
        self.assertEqual(audit.actor_id, user.pk)
        self.assertEqual(audit.target_id, token.pk)
        self.assertIn('撤销 API 访问令牌', audit.summary)
        self.assertIn(token.token_prefix, audit.summary)

        # 已撤销令牌再次调用由认证层 401，不再消费任何额度。
        account_state = ApiThrottleState.objects.get(key=api_account_key(user.username))
        self.assertEqual(account_state.request_count, 1)
        self.assertEqual(self.revoke(raw).status_code, 401)
        account_state.refresh_from_db()
        self.assertEqual(account_state.request_count, 1)
        self.assertEqual(self.audit_count('api_token_revoked'), 1)

    @override_settings(**ACCOUNT_ONE_IP_100)
    def test_revoke_within_account_limit_is_limited_on_next_active_token(self):
        user = self.make_user('revoke-small')
        _first, first_raw = self.issue(user)
        second, second_raw = self.issue(user)

        self.assertEqual(self.revoke(first_raw).status_code, 200)
        self.assertEqual(token_client(first_raw).get(ME_URL).status_code, 401)
        self.assertEqual(self.audit_count('api_token_revoked'), 1)

        # 账号额度已用完；第二个有效令牌的撤销必须被限流且保持有效。
        limited = self.revoke(second_raw)
        self.assert_rate_limited(limited)
        second.refresh_from_db()
        self.assertIsNone(second.revoked_at)
        self.assertEqual(self.audit_count('api_token_revoked'), 1)
        self.assertEqual(self.audit_count('api_token_rotated'), 0)
        self.assertEqual(token_client(second_raw).get(ME_URL).status_code, 200)

    @override_settings(**ACCOUNT_ONE_IP_100)
    def test_revoke_over_limit_after_rotate_returns_429_and_keeps_token_active(self):
        user = self.make_user('revoke-limited')
        _first, first_raw = self.issue(user)
        second, second_raw = self.issue(user)

        rotated = self.rotate(first_raw)
        self.assertEqual(rotated.status_code, 200)
        # 额度已被 rotate 用完；另一个有效令牌的撤销必须被限流。
        token_count = ApiAccessToken.objects.filter(user=user).count()
        revoked_count = ApiAccessToken.objects.filter(revoked_at__isnull=False).count()
        limited = self.revoke(second_raw)

        self.assert_rate_limited(limited)
        second.refresh_from_db()
        self.assertIsNone(second.revoked_at)
        self.assertEqual(ApiAccessToken.objects.filter(user=user).count(), token_count)
        self.assertEqual(ApiAccessToken.objects.filter(revoked_at__isnull=False).count(), revoked_count)
        self.assertEqual(self.audit_count('api_token_revoked'), 0)
        self.assertEqual(self.audit_count('api_token_rotated'), 1)
        self.assertEqual(token_client(second_raw).get(ME_URL).status_code, 200)

    @override_settings(**TOKEN_LIMITS)
    def test_revoke_success_then_active_rotate_from_new_token_still_allowed(self):
        user = self.make_user('revoke-then-rotate')
        _token, raw = self.issue(user)
        self.assertEqual(self.revoke(raw).status_code, 200)

        _next_token, next_raw = self.issue(user)
        response = self.rotate(next_raw)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.audit_count('api_token_revoked'), 1)
        self.assertEqual(self.audit_count('api_token_rotated'), 1)


class TokenThrottleBucketTests(TokenThrottleBase):
    @override_settings(
        API_RATE_LIMIT_IP_REQUESTS=100,
        API_RATE_LIMIT_ACCOUNT_REQUESTS=1,
        API_RATE_LIMIT_WINDOW_SECONDS=60,
        TRUSTED_PROXY_IPS=('127.0.0.1', '::1'),
    )
    def test_different_accounts_have_independent_account_buckets(self):
        first = self.make_user('bucket-first')
        second = self.make_user('bucket-second')
        _t1, raw1 = self.issue(first)
        _t2, raw2 = self.issue(second)

        self.assertEqual(self.rotate(raw1).status_code, 200)
        self.assertEqual(self.rotate(raw2).status_code, 200)

        self.assertEqual(ApiThrottleState.objects.get(key=api_account_key(first.username)).request_count, 1)
        self.assertEqual(ApiThrottleState.objects.get(key=api_account_key(second.username)).request_count, 1)
        self.assertEqual(self.audit_count('api_token_rotated'), 2)

    @override_settings(
        API_RATE_LIMIT_IP_REQUESTS=100,
        API_RATE_LIMIT_ACCOUNT_REQUESTS=1,
        API_RATE_LIMIT_WINDOW_SECONDS=60,
        TRUSTED_PROXY_IPS=(),
    )
    def test_same_account_across_ips_is_still_limited_by_account_bucket(self):
        user = self.make_user('bucket-cross-ip')
        _first, first_raw = self.issue(user)

        first = self.rotate(first_raw, REMOTE_ADDR='198.51.100.10')
        self.assertEqual(first.status_code, 200)
        replacement_raw = first.json()['token']

        # 新令牌从另一个真实 IP 发起，仍命中同一账号桶（额度 1 已用完）。
        response = self.rotate(replacement_raw, REMOTE_ADDR='198.51.100.11')

        self.assert_rate_limited(response)
        self.assertEqual(self.audit_count('api_token_rotated'), 1)
        self.assertEqual(self.audit_count('api_token_revoked'), 0)
        self.assertEqual(ApiAccessToken.objects.filter(user=user, revoked_at__isnull=True).count(), 1)
        self.assertEqual(ApiThrottleState.objects.get(key=api_account_key(user.username)).request_count, 1)
        self.assertEqual(token_client(replacement_raw).get(ME_URL).status_code, 200)

    @override_settings(**IP_ONE_ACCOUNT_100)
    def test_different_client_ips_have_independent_ip_buckets(self):
        first = self.make_user('bucket-ip-first')
        second = self.make_user('bucket-ip-second')
        _t1, raw1 = self.issue(first)
        _t2, raw2 = self.issue(second)

        self.assertEqual(self.rotate(raw1, REMOTE_ADDR='198.51.100.20').status_code, 200)
        self.assertEqual(self.rotate(raw2, REMOTE_ADDR='198.51.100.21').status_code, 200)

        self.assertEqual(self.audit_count('api_token_rotated'), 2)
        self.assertEqual(ApiThrottleState.objects.get(key=api_ip_key('198.51.100.20')).request_count, 1)
        self.assertEqual(ApiThrottleState.objects.get(key=api_ip_key('198.51.100.21')).request_count, 1)

    @override_settings(**IP_ONE_ACCOUNT_100)
    def test_same_ip_different_accounts_shares_ip_bucket(self):
        first = self.make_user('bucket-ip-one')
        second = self.make_user('bucket-ip-two')
        _t1, raw1 = self.issue(first)
        _t2, raw2 = self.issue(second)

        self.assertEqual(self.rotate(raw1, REMOTE_ADDR='198.51.100.30').status_code, 200)
        self.assert_rate_limited(self.rotate(raw2, REMOTE_ADDR='198.51.100.30'))
        self.assertEqual(self.audit_count('api_token_rotated'), 1)


class TokenThrottleClientIpTests(TokenThrottleBase):
    @override_settings(**IP_ONE_ACCOUNT_100)
    def test_untrusted_remote_cannot_evade_ip_bucket_by_forging_headers(self):
        first = self.make_user('ip-untrusted-one')
        second = self.make_user('ip-untrusted-two')
        _t1, raw1 = self.issue(first)
        _t2, raw2 = self.issue(second)

        first_response = self.rotate(
            raw1,
            REMOTE_ADDR='198.51.100.40',
            HTTP_X_REAL_IP='203.0.113.1',
            HTTP_X_FORWARDED_FOR='203.0.113.2, 203.0.113.3',
        )
        second_response = self.rotate(
            raw2,
            REMOTE_ADDR='198.51.100.40',
            HTTP_X_REAL_IP='203.0.113.99',
            HTTP_X_FORWARDED_FOR='203.0.113.98',
        )

        self.assertEqual(first_response.status_code, 200)
        self.assert_rate_limited(second_response)
        self.assertEqual(ApiThrottleState.objects.filter(key=api_ip_key('198.51.100.40')).count(), 1)
        self.assertFalse(ApiThrottleState.objects.filter(key=api_ip_key('203.0.113.1')).exists())
        self.assertFalse(ApiThrottleState.objects.filter(key=api_ip_key('203.0.113.99')).exists())
        self.assertEqual(self.audit_count('api_token_rotated'), 1)

    @override_settings(**IP_ONE_ACCOUNT_100)
    def test_trusted_proxy_uses_x_real_ip_and_not_forged_xff_leftmost(self):
        first = self.make_user('ip-trusted-one')
        second = self.make_user('ip-trusted-two')
        third = self.make_user('ip-trusted-three')
        _t1, raw1 = self.issue(first)
        _t2, raw2 = self.issue(second)
        _t3, raw3 = self.issue(third)

        from_proxy = self.rotate(
            raw1,
            REMOTE_ADDR='127.0.0.1',
            HTTP_X_REAL_IP='203.0.113.50',
            HTTP_X_FORWARDED_FOR='1.2.3.4, 203.0.113.50',
        )
        same_real_ip = self.rotate(
            raw2,
            REMOTE_ADDR='127.0.0.1',
            HTTP_X_REAL_IP='203.0.113.50',
            HTTP_X_FORWARDED_FOR='9.9.9.9, 203.0.113.50',
        )
        other_real_ip = self.rotate(
            raw3,
            REMOTE_ADDR='127.0.0.1',
            HTTP_X_REAL_IP='203.0.113.51',
            HTTP_X_FORWARDED_FOR='1.2.3.4, 203.0.113.51',
        )

        self.assertEqual(from_proxy.status_code, 200)
        # 同一受信真实 IP 即使换 XFF 最左项也命中同一个已满 IP 桶。
        self.assert_rate_limited(same_real_ip)
        # 另一个受信真实 IP 有自己的桶。
        self.assertEqual(other_real_ip.status_code, 200)
        self.assertEqual(ApiThrottleState.objects.get(key=api_ip_key('203.0.113.50')).request_count, 1)
        self.assertEqual(ApiThrottleState.objects.get(key=api_ip_key('203.0.113.51')).request_count, 1)
        self.assertFalse(ApiThrottleState.objects.filter(key=api_ip_key('1.2.3.4')).exists())
        self.assertEqual(self.audit_count('api_token_rotated'), 2)


class TokenThrottleAuthBoundaryTests(TokenThrottleBase):
    @override_settings(**ACCOUNT_ONE_IP_100)
    def test_anonymous_and_invalid_token_are_401_and_do_not_consume_quota(self):
        user = self.make_user('boundary-anonymous')
        _token, raw = self.issue(user)

        for url in (ROTATE_URL, REVOKE_URL):
            self.assertEqual(APIClient().post(url).status_code, 401)
            self.assertEqual(
                APIClient().post(url, HTTP_AUTHORIZATION='Token not-a-real-token').status_code,
                401,
            )

        self.assertEqual(ApiThrottleState.objects.count(), 0)
        self.assertEqual(self.audit_count('api_token_rotated'), 0)
        self.assertEqual(self.audit_count('api_token_revoked'), 0)
        # 匿名/无效令牌没有消耗额度，第一个有效令牌仍可成功。
        self.assertEqual(self.rotate(raw).status_code, 200)
        self.assertEqual(self.audit_count('api_token_rotated'), 1)

    @override_settings(**ACCOUNT_ONE_IP_100)
    def test_session_user_without_token_is_400_and_does_not_consume_quota(self):
        user = self.make_user('boundary-session')
        client = APIClient()
        client.force_login(user)

        for url, detail in (
            (ROTATE_URL, '当前令牌不支持轮换，请重新申请令牌。'),
            (REVOKE_URL, '当前令牌不支持撤销。'),
        ):
            response = client.post(url)
            self.assertEqual(response.status_code, 400)
            self.assertEqual(response.json()['detail'], detail)

        self.assertEqual(ApiThrottleState.objects.count(), 0)
        self.assertEqual(ApiAccessToken.objects.filter(user=user).count(), 0)
        self.assertEqual(self.audit_count('api_token_rotated'), 0)
        self.assertEqual(self.audit_count('api_token_revoked'), 0)

    @override_settings(**TOKEN_LIMITS)
    def test_inactive_token_rotate_value_error_still_returns_401_without_writes(self):
        user = self.make_user('boundary-stale')
        token, _raw = self.issue(user)
        token.revoked_at = timezone.now()
        token.save(update_fields=['revoked_at', 'updated_at'])
        token_count = ApiAccessToken.objects.filter(user=user).count()

        request = APIRequestFactory().post(ROTATE_URL)
        force_authenticate(request, user=user, token=token)
        response = RotateApiTokenView.as_view()(request)

        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.data['detail'], '当前令牌已失效。')
        self.assertEqual(ApiAccessToken.objects.filter(user=user).count(), token_count)
        self.assertEqual(self.audit_count('api_token_rotated'), 0)
        self.assertEqual(self.audit_count('api_token_revoked'), 0)


class TokenThrottleSharedNamespaceTests(TokenThrottleBase):
    @override_settings(**ACCOUNT_ONE_IP_100)
    def test_rotation_shares_issue_account_and_ip_buckets(self):
        user = self.make_user('namespace-shared')
        client = APIClient()
        issued = client.post(ISSUE_URL, {'username': user.username, 'password': PASSWORD})
        self.assertEqual(issued.status_code, 200)
        raw = issued.json()['token']

        self.assertEqual(ApiThrottleState.objects.get(key=api_account_key(user.username)).request_count, 1)
        token_count = ApiAccessToken.objects.filter(user=user).count()

        limited = self.rotate(raw)

        self.assert_rate_limited(limited)
        self.assertEqual(ApiAccessToken.objects.filter(user=user).count(), token_count)
        self.assertEqual(self.audit_count('api_token_rotated'), 0)
        self.assertEqual(self.audit_count('api_token_issued'), 1)
        self.assertEqual(token_client(raw).get(ME_URL).status_code, 200)

    @override_settings(**ACCOUNT_ONE_IP_100)
    def test_first_issue_after_rotation_is_also_limited_by_shared_bucket(self):
        user = self.make_user('namespace-issue-after-rotate')
        _token, raw = self.issue(user)
        self.assertEqual(self.rotate(raw).status_code, 200)
        self.assertEqual(self.audit_count('api_token_rotated'), 1)

        response = APIClient().post(ISSUE_URL, {'username': user.username, 'password': PASSWORD})

        self.assert_rate_limited(response)
        self.assertEqual(self.audit_count('api_token_issued'), 0)
        self.assertEqual(ApiAccessToken.objects.filter(user=user).count(), 2)


class TokenThrottleWindowTests(TokenThrottleBase):
    @override_settings(**ACCOUNT_ONE_IP_100)
    def test_window_reset_allows_rotation_again(self):
        user = self.make_user('window-reset')
        _token, raw = self.issue(user)

        first = self.rotate(raw)
        self.assertEqual(first.status_code, 200)
        active_raw = first.json()['token']

        limited = self.rotate(active_raw)
        self.assert_rate_limited(limited)
        self.assertEqual(self.audit_count('api_token_rotated'), 1)

        ApiThrottleState.objects.update(window_started_at=timezone.now() - timedelta(seconds=120))

        again = self.rotate(active_raw)
        self.assertEqual(again.status_code, 200)
        self.assertEqual(self.audit_count('api_token_rotated'), 2)
        self.assertEqual(token_client(active_raw).get(ME_URL).status_code, 401)
        self.assertEqual(token_client(again.json()['token']).get(ME_URL).status_code, 200)
