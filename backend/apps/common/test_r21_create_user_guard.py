"""R21-P1-08：/permissions/ create_user 权限门回归（隔离 SQLite 测试库）。

复现事实：仅有账号审批身份（can_review_accounts 为真、can_manage_roles=False）
的账号原先可直接 POST create_user + is_admin=1 建出 warehouse_admin/is_staff
账号，或给新账号授予任意细粒度权限，形成与 R21-P1-04 同源的提权链。

本文件覆盖：
- 两种非系统管理员审批身份（warehouse_account_review / warehouse_role_approver）
  提交管理员标记、管理类标记、任一高权细粒度组、角色组、历史组、伪造组名都被拒，
  且拒绝发生在任何账号/组/Profile/审计写入之前（快照零变化）。
- 允许的最小范围：无业务权限普通账号，或仅 warehouse_entry 的普通账号。
- 系统管理员（warehouse_admin 组 / 超管）仍可按原规则建管理员与授细粒度权限。
- 非审批角色与匿名不能访问 create_user。
- 模板创建表单对非系统管理员只显示 warehouse_entry，不渲染 is_admin；
  编辑弹窗模板占位符保持原样（R21-P2-05 属另案，本次未动）。
"""

import re

from django.contrib.auth import get_user_model
from django.contrib.messages import get_messages
from django.contrib.auth.models import Group
from django.test import Client, TestCase

from apps.accounts.models import UserProfile
from apps.common.models import OperationAuditLog, SecurityAuditEvent
from apps.common.permissions import (
    PERMISSION_GROUPS,
    ROLE_GROUPS,
    can_execute_inventory,
    can_manage_inventory,
    can_review_accounts,
    is_system_administrator,
)

User = get_user_model()

REVIEWER_ACTOR_GROUPS = (
    ('warehouse_account_review',),
    ('warehouse_role_approver',),
)

# 非系统管理员审批身份不得授予的任何非白名单权限名：其余全部细粒度组、全部
# 标准角色组、管理员组、历史全权限组以及伪造组名。唯一允许的是 warehouse_entry。
PROTECTED_CREATE_PERMISSIONS = tuple(
    sorted(
        (set(PERMISSION_GROUPS) - {'warehouse_entry'})
        | set(ROLE_GROUPS)
        | {'warehouse_admin', 'warehouse_staff', 'some_custom_group'}
    )
)

CREATE_FORM_RE = re.compile(
    r'<details class="account-create panel" open>.*?</details>', re.S,
)


class R21P108CreateUserGuardTests(TestCase):
    """R21-P1-08 create_user 服务端权限门与模板最小改动。"""

    def setUp(self):
        # 刻意不预建全部权限组：拒绝路径若仍走到 group get_or_create，会被
        # “组数量/组名集合不变”的快照断言抓住。
        self._group_cache = {}

    def group(self, name):
        if name not in self._group_cache:
            self._group_cache[name], _ = Group.objects.get_or_create(name=name)
        return self._group_cache[name]

    def make_reviewer(self, username, groups=('warehouse_account_review',)):
        actor = User.objects.create_user(username=username, password='Pw#2026aa')
        actor.groups.set([self.group(name) for name in groups])
        return actor

    def make_admin(self, username, *, superuser=False):
        if superuser:
            return User.objects.create_superuser(
                username=username, password='Admin#2026aa', email='',
            )
        actor = User.objects.create_user(username=username, password='Admin#2026aa')
        actor.groups.add(self.group('warehouse_admin'))
        return actor

    def side_effect_snapshot(self):
        return {
            'users': User.objects.count(),
            'groups': Group.objects.count(),
            'group_names': sorted(Group.objects.values_list('name', flat=True)),
            'profiles': UserProfile.objects.count(),
            'audit': OperationAuditLog.objects.count(),
            'security_audit': SecurityAuditEvent.objects.count(),
        }

    def create_payload(self, username, **extra):
        data = {
            'action': 'create_user',
            'username': username,
            'password': 'Wms9#Pass',
            'employee_no': '',
            'phone': '',
            'department_id': '',
            'dingtalk_user_id': '',
        }
        data.update(extra)
        return data

    def post_as(self, actor, data):
        self.client.force_login(actor)
        return self.client.post('/permissions/', data, follow=True)

    def assert_rejected_without_side_effects(self, actor, data, username):
        before = self.side_effect_snapshot()
        # 只发 POST 不跟随重定向：随后的 GET 页面渲染会按既有逻辑补建全部
        # 权限组（与 create_user 无关），因此零副作用必须在 POST 返回时断言。
        self.client.force_login(actor)
        response = self.client.post('/permissions/', data)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, '/permissions/')
        posted_messages = [str(message) for message in get_messages(response.wsgi_request)]
        self.assertTrue(
            any(message.startswith('只有系统管理员可以创建管理员') for message in posted_messages),
            posted_messages,
        )
        self.assertFalse(
            any(message.startswith('已创建账号') for message in posted_messages),
            posted_messages,
        )
        self.assertFalse(User.objects.filter(username=username).exists())
        self.assertEqual(self.side_effect_snapshot(), before)
        self.assertFalse(
            OperationAuditLog.objects.filter(action='account_created').exists(),
        )

    def test_reviewers_cannot_create_admin_or_staff_marked_accounts(self):
        marker_payloads = (
            {'is_admin': '1'},
            {'is_admin': 'true'},
            {'is_admin': 'on'},
            {'is_staff': '1'},
            {'is_staff': 'true'},
            {'is_superuser': '1'},
            {'is_superuser': 'true'},
            {'is_admin': '1', 'permissions': ['warehouse_entry']},
            {'is_staff': '1', 'permissions': ['warehouse_entry']},
            {'is_superuser': '1', 'permissions': ['warehouse_entry']},
        )
        for actor_index, actor_groups in enumerate(REVIEWER_ACTOR_GROUPS):
            actor = self.make_reviewer(
                f'r21p108_marker_actor_{actor_index}', actor_groups,
            )
            self.assertTrue(can_review_accounts(actor))
            self.assertFalse(is_system_administrator(actor))
            for marker_index, markers in enumerate(marker_payloads):
                with self.subTest(actor=actor_groups, markers=markers):
                    username = f'r21p108_marker_new_{actor_index}_{marker_index}'
                    self.assert_rejected_without_side_effects(
                        actor, self.create_payload(username, **markers), username,
                    )

    def test_reviewers_cannot_grant_any_protected_permission_or_group(self):
        for actor_index, actor_groups in enumerate(REVIEWER_ACTOR_GROUPS):
            actor = self.make_reviewer(
                f'r21p108_perm_actor_{actor_index}', actor_groups,
            )
            for perm_index, permission in enumerate(PROTECTED_CREATE_PERMISSIONS):
                with self.subTest(actor=actor_groups, permission=permission):
                    username = f'r21p108_perm_new_{actor_index}_{perm_index}'
                    self.assert_rejected_without_side_effects(
                        actor,
                        self.create_payload(username, permissions=[permission]),
                        username,
                    )
                    mixed_username = f'r21p108_mix_new_{actor_index}_{perm_index}'
                    self.assert_rejected_without_side_effects(
                        actor,
                        self.create_payload(
                            mixed_username,
                            permissions=['warehouse_entry', permission],
                        ),
                        mixed_username,
                    )

    def test_reviewers_cannot_hide_restricted_permissions_in_extra_values(self):
        actor = self.make_reviewer('r21p108_extra_actor')
        payloads = (
            [''],
            [' '],
            ['warehouse_entry '],
            ['WAREHOUSE_ENTRY'],
            ['warehouse_entry', 'warehouse_entry', 'warehouse_outbound'],
            ['warehouse_entry', 'warehouse_admin'],
        )
        for index, permissions in enumerate(payloads):
            with self.subTest(permissions=permissions):
                username = f'r21p108_extra_new_{index}'
                self.assert_rejected_without_side_effects(
                    actor,
                    self.create_payload(username, permissions=permissions),
                    username,
                )

    def test_rejection_happens_before_group_backfill(self):
        actor = self.make_reviewer('r21p108_backfill_actor')
        # 迁移会在测试库预建标准组；这里只断言被拒的 POST 不新建组、不把新账号
        # 加入任何组、不建 Profile、不写操作/安全审计。
        before_groups = sorted(Group.objects.values_list('name', flat=True))
        before_memberships = {
            (group_id, user_id)
            for group_id, user_id in User.groups.through.objects.values_list(
                'group_id', 'user_id',
            )
        }
        self.assertFalse(Group.objects.filter(name='some_custom_group').exists())
        self.client.force_login(actor)
        response = self.client.post(
            '/permissions/',
            self.create_payload(
                'r21p108_backfill_new', is_admin='1',
                permissions=['warehouse_outbound'],
            ),
        )
        self.assertEqual(response.status_code, 302)
        self.assertTrue(
            any(
                str(message).startswith('只有系统管理员可以创建管理员')
                for message in get_messages(response.wsgi_request)
            ),
        )
        self.assertEqual(
            sorted(Group.objects.values_list('name', flat=True)), before_groups,
        )
        self.assertEqual(
            {
                (group_id, user_id)
                for group_id, user_id in User.groups.through.objects.values_list(
                    'group_id', 'user_id',
                )
            },
            before_memberships,
        )
        self.assertEqual(UserProfile.objects.count(), 0)
        self.assertEqual(OperationAuditLog.objects.count(), 0)
        self.assertEqual(SecurityAuditEvent.objects.count(), 0)

    def test_reviewers_can_create_plain_account_without_permissions(self):
        for actor_index, actor_groups in enumerate(REVIEWER_ACTOR_GROUPS):
            with self.subTest(actor=actor_groups):
                actor = self.make_reviewer(
                    f'r21p108_plain_actor_{actor_index}', actor_groups,
                )
                username = f'r21p108_plain_new_{actor_index}'
                response = self.post_as(actor, self.create_payload(
                    username, employee_no=f'R21-P108-{actor_index}',
                ))
                self.assertRedirects(response, '/permissions/')
                self.assertContains(response, f'已创建账号 {username} 并分配所选权限。')
                target = User.objects.get(username=username)
                self.assertEqual(
                    sorted(target.groups.values_list('name', flat=True)), [],
                )
                self.assertFalse(target.is_staff)
                self.assertFalse(target.is_superuser)
                self.assertFalse(is_system_administrator(target))
                self.assertFalse(can_review_accounts(target))
                self.assertFalse(can_manage_inventory(target))
                self.assertFalse(can_execute_inventory(target))
                self.assertTrue(target.check_password('Wms9#Pass'))
                profile = UserProfile.objects.get(user=target)
                self.assertEqual(profile.employee_no, f'R21-P108-{actor_index}')
                log = OperationAuditLog.objects.get(
                    action='account_created', target_id=target.pk,
                )
                self.assertEqual(log.actor_username, actor.username)
                self.assertEqual(log.after_data['permissions'], [])
                self.assertFalse(log.after_data['is_admin'])
                # 新账号是普通员工：可登录，但不能进入账号权限页。
                fresh = Client()
                self.assertTrue(fresh.login(username=username, password='Wms9#Pass'))
                self.assertEqual(fresh.get('/permissions/').status_code, 302)

    def test_reviewers_can_create_account_with_only_entry_permission(self):
        for actor_index, actor_groups in enumerate(REVIEWER_ACTOR_GROUPS):
            with self.subTest(actor=actor_groups):
                actor = self.make_reviewer(
                    f'r21p108_entry_actor_{actor_index}', actor_groups,
                )
                username = f'r21p108_entry_new_{actor_index}'
                response = self.post_as(actor, self.create_payload(
                    username, permissions=['warehouse_entry'],
                ))
                self.assertRedirects(response, '/permissions/')
                self.assertContains(response, f'已创建账号 {username} 并分配所选权限。')
                target = User.objects.get(username=username)
                self.assertEqual(
                    sorted(target.groups.values_list('name', flat=True)),
                    ['warehouse_entry'],
                )
                self.assertFalse(target.is_staff)
                self.assertFalse(target.is_superuser)
                self.assertFalse(is_system_administrator(target))
                self.assertFalse(can_review_accounts(target))
                self.assertTrue(can_manage_inventory(target))
                self.assertFalse(can_execute_inventory(target))
                self.assertTrue(UserProfile.objects.filter(user=target).exists())
                log = OperationAuditLog.objects.get(
                    action='account_created', target_id=target.pk,
                )
                self.assertEqual(log.actor_username, actor.username)
                self.assertEqual(log.after_data['permissions'], ['warehouse_entry'])
                self.assertFalse(log.after_data['is_admin'])
                fresh = Client()
                self.assertTrue(fresh.login(username=username, password='Wms9#Pass'))
                self.assertEqual(fresh.get('/permissions/').status_code, 302)

    def test_system_administrators_keep_admin_and_permission_creation(self):
        for actor_index, superuser in enumerate((False, True)):
            actor = self.make_admin(
                f'r21p108_sys_actor_{actor_index}', superuser=superuser,
            )
            self.assertTrue(is_system_administrator(actor))
            with self.subTest(actor=actor.username, superuser=superuser):
                admin_username = f'r21p108_sys_admin_new_{actor_index}'
                response = self.post_as(actor, self.create_payload(
                    admin_username,
                    permissions=[
                        'warehouse_outbound', 'warehouse_finance',
                        'warehouse_account_review',
                    ],
                    is_admin='1',
                ))
                self.assertRedirects(response, '/permissions/')
                self.assertContains(
                    response, f'已创建账号 {admin_username} 并分配所选权限。',
                )
                target = User.objects.get(username=admin_username)
                self.assertEqual(
                    sorted(target.groups.values_list('name', flat=True)),
                    ['warehouse_account_review', 'warehouse_admin',
                     'warehouse_finance', 'warehouse_outbound'],
                )
                self.assertTrue(target.is_staff)
                self.assertTrue(is_system_administrator(target))
                self.assertTrue(can_review_accounts(target))
                self.assertTrue(target.check_password('Wms9#Pass'))
                log = OperationAuditLog.objects.get(
                    action='account_created', target_id=target.pk,
                )
                self.assertEqual(log.actor_username, actor.username)
                self.assertTrue(log.after_data['is_admin'])
                self.assertEqual(
                    log.after_data['permissions'],
                    ['warehouse_account_review', 'warehouse_finance',
                     'warehouse_outbound'],
                )
                # 既有规则：管理员仍可建无权限普通账号，也可只给一项细粒度。
                plain_username = f'r21p108_sys_plain_new_{actor_index}'
                response = self.post_as(
                    actor, self.create_payload(plain_username),
                )
                self.assertRedirects(response, '/permissions/')
                plain = User.objects.get(username=plain_username)
                self.assertEqual(
                    sorted(plain.groups.values_list('name', flat=True)), [],
                )
                self.assertFalse(plain.is_staff)
                fine_username = f'r21p108_sys_fine_new_{actor_index}'
                response = self.post_as(actor, self.create_payload(
                    fine_username, permissions=['warehouse_reports'],
                ))
                self.assertRedirects(response, '/permissions/')
                fine = User.objects.get(username=fine_username)
                self.assertEqual(
                    sorted(fine.groups.values_list('name', flat=True)),
                    ['warehouse_reports'],
                )
                # 既有规则：is_staff 只在勾选仓库管理员时置真，细粒度权限不置。
                self.assertFalse(fine.is_staff)
                self.assertTrue(UserProfile.objects.filter(user=fine).exists())

    def test_system_administrator_admin_only_and_entry_creation_still_work(self):
        actor = self.make_admin('r21p108_sys_adminonly')
        admin_username = 'r21p108_sys_adminonly_new'
        response = self.post_as(actor, self.create_payload(
            admin_username, is_admin='1',
        ))
        self.assertRedirects(response, '/permissions/')
        target = User.objects.get(username=admin_username)
        self.assertEqual(
            sorted(target.groups.values_list('name', flat=True)),
            ['warehouse_admin'],
        )
        self.assertTrue(target.is_staff)
        entry_username = 'r21p108_sys_entry_new'
        response = self.post_as(actor, self.create_payload(
            entry_username, permissions=['warehouse_entry'],
        ))
        self.assertRedirects(response, '/permissions/')
        entry = User.objects.get(username=entry_username)
        self.assertEqual(
            sorted(entry.groups.values_list('name', flat=True)),
            ['warehouse_entry'],
        )
        self.assertFalse(entry.is_staff)
        self.assertFalse(is_system_administrator(entry))

    def test_non_reviewer_and_anonymous_cannot_reach_create_user(self):
        for actor_index, actor_groups in enumerate(
            (('warehouse_entry',), ('warehouse_outbound',), ('warehouse_role_viewer',)),
        ):
            with self.subTest(actor_groups=actor_groups):
                actor = User.objects.create_user(
                    username=f'r21p108_nonreviewer_{actor_index}', password='Pw#2026aa',
                )
                actor.groups.set([self.group(name) for name in actor_groups])
                self.assertFalse(can_review_accounts(actor))
                username = f'r21p108_nonreviewer_new_{actor_index}'
                before_users = User.objects.count()
                before_profiles = UserProfile.objects.count()
                before_audit = OperationAuditLog.objects.count()
                self.client.force_login(actor)
                response = self.client.post(
                    '/permissions/', self.create_payload(username),
                )
                self.assertEqual(response.status_code, 302)
                self.assertFalse(User.objects.filter(username=username).exists())
                self.assertEqual(User.objects.count(), before_users)
                self.assertEqual(UserProfile.objects.count(), before_profiles)
                self.assertEqual(OperationAuditLog.objects.count(), before_audit)
        self.client.logout()
        before_users = User.objects.count()
        before_audit = OperationAuditLog.objects.count()
        response = self.client.post(
            '/permissions/',
            self.create_payload('r21p108_anonymous_new', is_admin='1'),
        )
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.url.startswith('/login/'))
        self.assertFalse(User.objects.filter(username='r21p108_anonymous_new').exists())
        self.assertEqual(User.objects.count(), before_users)
        self.assertEqual(OperationAuditLog.objects.count(), before_audit)

    def test_reviewer_create_form_hides_admin_and_restricted_permissions(self):
        for actor_index, actor_groups in enumerate(REVIEWER_ACTOR_GROUPS):
            with self.subTest(actor=actor_groups):
                actor = self.make_reviewer(
                    f'r21p108_form_actor_{actor_index}', actor_groups,
                )
                self.client.force_login(actor)
                response = self.client.get('/permissions/')
                self.assertEqual(response.status_code, 200)
                html = response.content.decode('utf-8')
                match = CREATE_FORM_RE.search(html)
                self.assertIsNotNone(match, '未找到创建账号表单')
                create_form = match.group(0)
                self.assertIn(
                    'name="permissions" value="warehouse_entry"', create_form,
                )
                self.assertNotIn('name="is_admin"', create_form)
                for permission in PROTECTED_CREATE_PERMISSIONS:
                    self.assertNotIn(
                        f'name="permissions" value="{permission}"', create_form,
                    )
                self.assertIn(
                    '仅系统管理员可以创建管理员账号、设置管理类标记或授予其他业务权限',
                    create_form,
                )
                # R21-P2-05：编辑弹窗已改为由 JS 回填的稳定 DOM 契约，不再有
                # 未替换的字面占位符；审批者仍看不到创建表单的 is_admin 选项。
                self.assertNotIn('__USERID__', html)
                self.assertNotIn('__ADMIN_CHECKED__', html)
                self.assertIn('name="is_admin" value="1"', html)
                self.assertIn('data-field="username"', html)

    def test_system_administrator_create_form_keeps_all_choices(self):
        actor = self.make_admin('r21p108_form_admin')
        self.client.force_login(actor)
        response = self.client.get('/permissions/')
        self.assertEqual(response.status_code, 200)
        html = response.content.decode('utf-8')
        match = CREATE_FORM_RE.search(html)
        self.assertIsNotNone(match, '未找到创建账号表单')
        create_form = match.group(0)
        for permission in PERMISSION_GROUPS:
            self.assertIn(
                f'name="permissions" value="{permission}"', create_form,
            )
        self.assertIn('name="is_admin" value="1"', create_form)
        self.assertNotIn('仅系统管理员可以创建管理员账号、设置管理类标记', create_form)
