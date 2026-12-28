"""R21-P1-07 回归：DRF bundled /api-auth/ 登录/退出入口已移除。

A 决策：本系统不使用 DRF 浏览 API 的 bundled 登录/退出页，项目 /login/、
/logout/ 负责登录限流、安全审计与设备会话标记。因此：

- 根 URLconf 不再挂载 rest_framework.urls，/api-auth/ 各路径 404；
- Nginx 部署模板对 /api-auth/ 前缀显式 404，且不拦截 /api/ 业务 API；
- 项目登录/退出、Session 认证与 Token 认证保持原有行为。

全部用 Django 测试框架的隔离测试库、真实 URL 解析与真实 Client，不读取或修改
runtime-data/db.sqlite3，也不连接生产环境。
"""

from __future__ import annotations

import re
from pathlib import Path

from django.contrib.auth import get_user_model
from django.contrib.sessions.models import Session
from django.test import Client, SimpleTestCase, TestCase
from django.urls import NoReverseMatch, Resolver404, reverse, resolve
from rest_framework.test import APIClient

from apps.accounts.models import AccountSession
from apps.common.models import LoginThrottleState, SecurityAuditEvent

User = get_user_model()

USERNAME = 'r21-api-auth-user'
PASSWORD = 'R21-api-auth-pass-07'
WRONG_PASSWORD = 'R21-api-auth-wrong-07'


class ApiAuthBundledRoutesRemovedTests(SimpleTestCase):
    """用真实 URLconf 解析确认入口已移除，而不是只做字符串检查。"""

    def test_api_auth_paths_are_not_resolvable(self):
        for path in (
            '/api-auth/',
            '/api-auth/login/',
            '/api-auth/logout/',
            '/api-auth/login',
            '/api-auth/logout',
        ):
            with self.subTest(path=path):
                with self.assertRaises(Resolver404):
                    resolve(path)

    def test_bundled_reverse_names_are_gone(self):
        for name in ('rest_framework:login', 'rest_framework:logout'):
            with self.subTest(name=name):
                with self.assertRaises(NoReverseMatch):
                    reverse(name)

    def test_root_urlconf_has_no_api_auth_prefix(self):
        from warehouse_backend import urls as root_urls

        prefixes = [str(pattern.pattern) for pattern in root_urls.urlpatterns]
        self.assertFalse(
            [prefix for prefix in prefixes if 'api-auth' in prefix],
            '根 URLconf 不应再挂载 api-auth 前缀。',
        )

    def test_project_and_api_routes_still_resolve(self):
        self.assertEqual(reverse('login'), '/login/')
        self.assertEqual(reverse('logout'), '/logout/')
        self.assertEqual(reverse('api-token-auth'), '/api/auth/token/')
        self.assertEqual(reverse('api-token-rotate'), '/api/auth/token/rotate/')
        self.assertEqual(reverse('api-token-revoke'), '/api/auth/token/revoke/')
        self.assertEqual(resolve('/login/').url_name, 'login')
        self.assertEqual(resolve('/logout/').url_name, 'logout')
        self.assertEqual(resolve('/api/accounts/me/').url_name, 'me')
        self.assertEqual(resolve('/api/auth/token/').url_name, 'api-token-auth')


class ApiAuthRemovedBehaviourTests(TestCase):
    """真实 Django Client / 中间件 / 会话 / 审计表下的行为回归。"""

    def setUp(self):
        self.user = User.objects.create_user(
            username=USERNAME, password=PASSWORD,
        )

    def test_removed_login_and_logout_pages_return_404_without_side_effects(self):
        for path in ('/api-auth/', '/api-auth/login/', '/api-auth/logout/'):
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 404)
                self.assertNotIn('sessionid', response.cookies)

        self.assertNotIn('_auth_user_id', self.client.session)
        self.assertEqual(AccountSession.objects.count(), 0)
        self.assertEqual(LoginThrottleState.objects.count(), 0)
        self.assertEqual(SecurityAuditEvent.objects.count(), 0)

    def test_post_bundled_login_with_valid_credentials_creates_no_session(self):
        response = self.client.post('/api-auth/login/', {
            'username': USERNAME,
            'password': PASSWORD,
        })

        self.assertEqual(response.status_code, 404)
        self.assertNotIn('sessionid', response.cookies)
        self.assertNotIn('_auth_user_id', self.client.session)
        # 404 页面渲染可能产生空的匿名会话行；关键是没有任何会话被写入登录身份。
        for session in Session.objects.all():
            self.assertNotIn('_auth_user_id', session.get_decoded())
        self.assertEqual(AccountSession.objects.count(), 0)
        self.assertEqual(LoginThrottleState.objects.count(), 0)
        self.assertEqual(SecurityAuditEvent.objects.count(), 0)
        # 匿名访问业务 API 仍被拒绝（401），没有因移除路由而放宽认证。
        self.assertEqual(self.client.get('/api/accounts/me/').status_code, 401)

    def test_post_bundled_login_with_wrong_password_writes_no_throttle_or_audit(self):
        response = self.client.post('/api-auth/login/', {
            'username': USERNAME,
            'password': WRONG_PASSWORD,
        })

        self.assertEqual(response.status_code, 404)
        self.assertNotIn('sessionid', response.cookies)
        self.assertEqual(LoginThrottleState.objects.count(), 0)
        self.assertEqual(SecurityAuditEvent.objects.count(), 0)
        self.assertFalse(AccountSession.objects.exists())

    def test_post_bundled_logout_keeps_project_session_and_device_record(self):
        login_response = self.client.post('/login/', {
            'username': USERNAME,
            'password': PASSWORD,
        })
        self.assertRedirects(login_response, '/', fetch_redirect_response=False)
        self.assertIn('_auth_user_id', self.client.session)
        account_session = AccountSession.objects.get(user=self.user)
        self.assertIsNone(account_session.revoked_at)
        events_before = SecurityAuditEvent.objects.count()

        response = self.client.post('/api-auth/logout/')

        self.assertEqual(response.status_code, 404)
        account_session.refresh_from_db()
        self.assertIsNone(
            account_session.revoked_at,
            '已移除的 bundled 退出不应改动项目设备会话记录。',
        )
        self.assertIn('_auth_user_id', self.client.session)
        self.assertEqual(SecurityAuditEvent.objects.count(), events_before)
        self.assertFalse(
            SecurityAuditEvent.objects.filter(event_type='logout_succeeded').exists()
        )
        # 项目登录建立的会话仍可访问经 SessionAuthentication 认证的业务 API。
        me_response = self.client.get('/api/accounts/me/')
        self.assertEqual(me_response.status_code, 200)
        self.assertEqual(me_response.json()['username'], USERNAME)

    def test_project_login_and_logout_flow_and_session_authenticated_api(self):
        get_response = self.client.get('/login/')
        self.assertEqual(get_response.status_code, 200)

        login_response = self.client.post('/login/', {
            'username': USERNAME,
            'password': PASSWORD,
        })
        self.assertRedirects(login_response, '/', fetch_redirect_response=False)
        self.assertIn('_auth_user_id', self.client.session)
        self.assertTrue(
            SecurityAuditEvent.objects.filter(event_type='login_succeeded').exists()
        )
        account_session = AccountSession.objects.get(user=self.user)
        self.assertIsNone(account_session.revoked_at)

        me_response = self.client.get('/api/accounts/me/')
        self.assertEqual(me_response.status_code, 200)
        self.assertEqual(me_response.json()['username'], USERNAME)

        logout_response = self.client.post('/logout/')
        self.assertRedirects(logout_response, '/login/', fetch_redirect_response=False)
        self.assertNotIn('_auth_user_id', self.client.session)
        account_session.refresh_from_db()
        self.assertIsNotNone(account_session.revoked_at)
        self.assertTrue(
            SecurityAuditEvent.objects.filter(event_type='logout_succeeded').exists()
        )
        self.assertEqual(self.client.get('/api/accounts/me/').status_code, 401)

    def test_anonymous_api_is_still_401_and_token_authentication_still_works(self):
        anonymous = Client()
        self.assertEqual(anonymous.get('/api/accounts/me/').status_code, 401)

        token_client = APIClient()
        issued = token_client.post('/api/auth/token/', {
            'username': USERNAME,
            'password': PASSWORD,
        }, format='json')
        self.assertEqual(issued.status_code, 200)
        raw_token = issued.json()['token']
        self.assertTrue(raw_token)

        token_client.credentials(HTTP_AUTHORIZATION=f'Token {raw_token}')
        me_response = token_client.get('/api/accounts/me/')
        self.assertEqual(me_response.status_code, 200)
        self.assertEqual(me_response.json()['username'], USERNAME)

    def test_browsable_api_page_renders_without_bundled_auth_links(self):
        """DRF 模板的 optional_logout 在 reverse 失败时会退化为纯用户名显示。"""

        self.client.force_login(self.user)
        response = self.client.get('/api/accounts/me/', HTTP_ACCEPT='text/html')

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, '/api-auth/')
        self.assertNotContains(response, 'rest_framework:login')
        self.assertNotContains(response, 'rest_framework:logout')


class ApiAuthNginxTemplateTests(SimpleTestCase):
    """仓库 Nginx 模板静态断言；不连接任何主机，也不代替 nginx -t。"""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        repository_root = Path(__file__).resolve().parents[3]
        cls.config_path = (
            repository_root / 'deploy' / 'ubuntu22'
            / 'nginx-asset-warehouse.conf'
        )
        cls.config = cls.config_path.read_text(encoding='utf-8')

    def test_api_auth_prefix_is_denied_with_404(self):
        match = re.search(
            r'^\s*location\s+\^~\s+/api-auth/\s*\{(?P<body>.*?)^\s*\}',
            self.config,
            flags=re.MULTILINE | re.DOTALL,
        )
        self.assertIsNotNone(
            match, 'Nginx 模板必须对 /api-auth/ 前缀单独拒绝。',
        )
        body = match.group('body')
        statements = [
            line.strip() for line in body.splitlines()
            if line.strip() and not line.strip().startswith('#')
        ]
        self.assertEqual(statements, ['return 404;'])
        self.assertNotIn('proxy_pass', body)

    def test_deny_location_precedes_fallback_proxy_location(self):
        deny = re.search(r'^\s*location\s+\^~\s+/api-auth/\s*\{', self.config, re.MULTILINE)
        fallback = re.search(r'^\s*location\s+/\s*\{', self.config, re.MULTILINE)
        self.assertIsNotNone(deny)
        self.assertIsNotNone(fallback)
        self.assertLess(
            deny.start(), fallback.start(),
            '/api-auth/ 的拒绝 location 必须位于兜底 location / 之前。',
        )
        self.assertRegex(
            self.config[fallback.start():],
            r'proxy_pass\s+http://127\.0\.0\.1:8000;',
        )

    def test_no_nginx_location_intercepts_business_api_prefix(self):
        paths = re.findall(
            r'^\s*location\s+(?:(?:=|\^~|~\*|~)\s+)?(\S+)\s*\{',
            self.config,
            flags=re.MULTILINE,
        )
        self.assertIn('/api-auth/', paths)
        self.assertIn('/', paths)
        self.assertEqual(
            [
                path for path in paths
                if path.startswith('/api/') or path in ('/api', '^/api/', '^/api')
            ],
            [],
            '/api/ 业务 API 不应被新增的 Nginx location 截获。',
        )
        # 既有的静态、媒体与归档附件设置仍在（本次只新增 api-auth 拒绝）。
        self.assertIn('/static/', paths)
        self.assertIn('/media/', paths)
        self.assertTrue(
            any('^/media/assets/' in path and path.endswith('/archive/') for path in paths)
        )
        self.assertIn('client_max_body_size 100m;', self.config)
        self.assertIn('proxy_set_header X-Real-IP $remote_addr;', self.config)
        self.assertIn(
            'proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;',
            self.config,
        )
