"""R21-P1-04 / R21-P1-05 账号治理与权限页编辑回归（隔离 SQLite 测试库）。

覆盖：
- 非系统管理员账号审批者仍可治理普通员工账号；系统管理员仍可治理非超管账号。
- 审批者不得停用/启用/重置管理员、is_staff、审批、角色组或其它的非普通员工账号，
  且被拒时目标账号、密码哈希、会话、审计均无变化。
- 权限页编辑只更新细粒度组与 warehouse_admin，保留既有标准角色组；权限快照
  审计包含细粒度、角色组、is_admin 与有效能力，并与权限保存同事务。
"""

import json
import re
from unittest import mock

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.contrib.sessions.models import Session
from django.test import TestCase

from apps.accounts.models import AccountSession, Department, UserProfile
from apps.common.models import OperationAuditLog
from apps.common.permissions import (
    PERMISSION_GROUPS,
    ROLE_GROUPS,
    can_approve_workflow,
    can_correct_asset_state,
    can_execute_inventory,
    can_review_accounts,
    can_view_financials,
    can_view_reports,
    is_system_administrator,
)


User = get_user_model()

REVIEWER_ACTOR_GROUPS = (
    ('warehouse_account_review',),
    ('warehouse_role_approver',),
)

# 非系统管理员审批者不得停用/启用/重置的目标权限画像。
# 账号均为非超管；覆盖管理、审批、账号治理、执行、台账校正、导入、财务/报表、
# 只读角色组、历史全权限组以及 is_staff 标记。
PROTECTED_TARGET_GROUPS = (
    ('warehouse_admin',),
    ('warehouse_admin', 'warehouse_entry'),
    ('warehouse_role_approver',),
    ('warehouse_role_approver', 'warehouse_approval', 'warehouse_account_review'),
    ('warehouse_role_operator',),
    ('warehouse_role_editor',),
    ('warehouse_role_viewer',),
    ('warehouse_account_review',),
    ('warehouse_approval',),
    ('warehouse_outbound',),
    ('warehouse_state_correction',),
    ('warehouse_import',),
    ('warehouse_finance',),
    ('warehouse_reports',),
    ('warehouse_entry', 'warehouse_outbound'),
    ('warehouse_entry', 'warehouse_finance'),
    ('warehouse_entry', 'warehouse_approval'),
    ('warehouse_entry', 'warehouse_account_review'),
    ('warehouse_staff',),
    ('warehouse_entry', 'warehouse_staff'),
)


class R21AccountTestBase(TestCase):
    @classmethod
    def setUpTestData(cls):
        for name in (
            *PERMISSION_GROUPS,
            *ROLE_GROUPS,
            'warehouse_admin',
            'warehouse_staff',
        ):
            Group.objects.get_or_create(name=name)

    def make_user(self, username, groups=(), *, password='Pw#2026aa', **extra):
        user = User.objects.create_user(username=username, password=password, **extra)
        user.groups.set([Group.objects.get(name=name) for name in groups])
        return user

    def group_names(self, user):
        return sorted(user.groups.values_list('name', flat=True))

    def audit_count(self, action=None):
        queryset = OperationAuditLog.objects.all()
        if action:
            queryset = queryset.filter(action=action)
        return queryset.count()

    def account_snapshot(self, target):
        target.refresh_from_db()
        rows = list(
            target.account_sessions.order_by('pk').values_list(
                'pk', 'session_key', 'revoked_at', 'revoked_reason',
            )
        )
        return {
            'is_active': target.is_active,
            'password': target.password,
            'is_staff': target.is_staff,
            'is_superuser': target.is_superuser,
            'groups': self.group_names(target),
            'account_sessions': rows,
            # 只统计属于目标账号的 Django 会话，不把操作者自己的登录会话算进来。
            'target_django_session_count': Session.objects.filter(
                session_key__in=[row[1] for row in rows],
            ).count(),
        }

    def post_as(self, actor, data, *, follow=True):
        self.client.force_login(actor)
        return self.client.post('/permissions/', data, follow=follow)


class R21P104AccountReviewGuardTests(R21AccountTestBase):
    """R21-P1-04：审批身份不能借停用/重置越权，普通账号治理与管理员能力保留。"""

    def test_reviewers_can_toggle_and_reset_ordinary_account(self):
        for index, actor_groups in enumerate(REVIEWER_ACTOR_GROUPS):
            for action in ('toggle_active', 'reset_password'):
                with self.subTest(actor=actor_groups, action=action):
                    actor = self.make_user(f'r21p104_actor_{index}_{action}', actor_groups)
                    target = self.make_user(
                        f'r21p104_ordinary_{index}_{action}', ('warehouse_entry',),
                    )
                    AccountSession.objects.create(
                        user=target, session_key=f'r21p104_sk_{index}_{action}',
                        ip_hash='x', revoked_at=None,
                    )
                    old_password = target.password
                    response = self.post_as(actor, {
                        'action': action, 'user_id': str(target.pk),
                    })
                    self.assertEqual(response.status_code, 200)
                    self.assertContains(response, '已')
                    target.refresh_from_db()
                    if action == 'toggle_active':
                        self.assertFalse(target.is_active)
                        self.assertTrue(OperationAuditLog.objects.filter(
                            action='account_disabled', target_id=target.pk,
                        ).exists())
                        self.assertTrue(target.account_sessions.filter(
                            revoked_at__isnull=False,
                        ).exists())
                        # 再次操作为启用，业务仍可用。
                        self.post_as(actor, {
                            'action': 'toggle_active', 'user_id': str(target.pk),
                        })
                        target.refresh_from_db()
                        self.assertTrue(target.is_active)
                        self.assertTrue(OperationAuditLog.objects.filter(
                            action='account_enabled', target_id=target.pk,
                        ).exists())
                    else:
                        self.assertNotEqual(target.password, old_password)
                        self.assertFalse(target.check_password('Pw#2026aa'))
                        self.assertTrue(OperationAuditLog.objects.filter(
                            action='account_password_reset', target_id=target.pk,
                        ).exists())

    def test_reviewers_can_toggle_account_with_no_groups(self):
        actor = self.make_user('r21p104_plain_actor', ('warehouse_account_review',))
        target = self.make_user('r21p104_no_group_target')
        response = self.post_as(actor, {
            'action': 'toggle_active', 'user_id': str(target.pk),
        })
        self.assertEqual(response.status_code, 200)
        target.refresh_from_db()
        self.assertFalse(target.is_active)

    def test_reviewer_cannot_toggle_or_reset_protected_targets(self):
        for actor_index, actor_groups in enumerate(REVIEWER_ACTOR_GROUPS):
            actor = self.make_user(f'r21p104_deny_actor_{actor_index}', actor_groups)
            self.assertTrue(can_review_accounts(actor))
            self.assertFalse(is_system_administrator(actor))
            for target_index, target_groups in enumerate(PROTECTED_TARGET_GROUPS):
                for action in ('toggle_active', 'reset_password'):
                    with self.subTest(actor=actor_groups, target=target_groups, action=action):
                        target = self.make_user(
                            f'r21p104_deny_{actor_index}_{target_index}_{action}',
                            target_groups,
                        )
                        AccountSession.objects.create(
                            user=target,
                            session_key=f'r21p104_deny_sk_{actor_index}_{target_index}_{action}',
                            ip_hash='x', revoked_at=None,
                        )
                        before = self.account_snapshot(target)
                        audit_before = self.audit_count()
                        response = self.post_as(actor, {
                            'action': action, 'user_id': str(target.pk),
                        })
                        self.assertEqual(response.status_code, 200)
                        self.assertContains(response, '只有系统管理员可以停用、启用或重置其密码')
                        self.assertEqual(self.account_snapshot(target), before)
                        self.assertEqual(self.audit_count(), audit_before)
                        self.assertFalse(OperationAuditLog.objects.filter(
                            action__in=['account_disabled', 'account_enabled',
                                        'account_password_reset'],
                            target_id=target.pk,
                        ).exists())

    def test_reviewer_cannot_toggle_or_reset_staff_marked_target(self):
        for actor_index, actor_groups in enumerate(REVIEWER_ACTOR_GROUPS):
            actor = self.make_user(f'r21p104_staff_actor_{actor_index}', actor_groups)
            for action in ('toggle_active', 'reset_password'):
                with self.subTest(actor=actor_groups, action=action):
                    target = self.make_user(
                        f'r21p104_staff_target_{actor_index}_{action}',
                        ('warehouse_entry',), is_staff=True,
                    )
                    before = self.account_snapshot(target)
                    audit_before = self.audit_count()
                    response = self.post_as(actor, {
                        'action': action, 'user_id': str(target.pk),
                    })
                    self.assertContains(response, '只有系统管理员可以停用、启用或重置其密码')
                    self.assertEqual(self.account_snapshot(target), before)
                    self.assertEqual(self.audit_count(), audit_before)

    def test_reviewer_cannot_reenable_disabled_admin(self):
        actor = self.make_user('r21p104_disabled_actor', ('warehouse_account_review',))
        target = self.make_user(
            'r21p104_disabled_admin', ('warehouse_admin',), is_active=False,
        )
        before = self.account_snapshot(target)
        self.assertFalse(before['is_active'])
        audit_before = self.audit_count()
        response = self.post_as(actor, {
            'action': 'toggle_active', 'user_id': str(target.pk),
        })
        self.assertContains(response, '只有系统管理员可以停用、启用或重置其密码')
        self.assertEqual(self.account_snapshot(target), before)
        self.assertEqual(self.audit_count(), audit_before)

    def test_reviewer_cannot_reset_non_super_admin_to_obtain_admin_capability(self):
        actor = self.make_user('r21p104_chain_actor', ('warehouse_account_review',))
        target_admin = self.make_user(
            'r21p104_chain_admin', ('warehouse_admin',), password='Admin#2026aa',
        )
        self.assertFalse(target_admin.is_superuser)
        target_admin.is_staff = True
        target_admin.save(update_fields=['is_staff'])
        before = self.account_snapshot(target_admin)
        audit_before = self.audit_count()
        response = self.post_as(actor, {
            'action': 'reset_password', 'user_id': str(target_admin.pk),
        })
        self.assertContains(response, '只有系统管理员可以停用、启用或重置其密码')
        self.assertNotContains(response, '临时密码：')
        self.assertEqual(self.account_snapshot(target_admin), before)
        self.assertEqual(self.audit_count(), audit_before)
        self.assertFalse(target_admin.check_password('Pw#2026aa'))
        self.assertTrue(target_admin.check_password('Admin#2026aa'))
        self.assertFalse(OperationAuditLog.objects.filter(
            action='account_password_reset', target_id=target_admin.pk,
        ).exists())

    def test_system_admin_can_still_manage_non_super_targets(self):
        admin = self.make_user('r21p104_sys_admin', ('warehouse_admin',), password='Admin#2026aa')
        self.assertTrue(is_system_administrator(admin))
        self.assertFalse(admin.is_superuser)
        for target_groups in (
            ('warehouse_entry',),
            ('warehouse_admin',),
            ('warehouse_role_approver',),
        ):
            for action in ('toggle_active', 'reset_password'):
                with self.subTest(target=target_groups, action=action):
                    target = self.make_user(
                        f'r21p104_admin_target_{target_groups[0]}_{len(target_groups)}_{action}',
                        target_groups,
                    )
                    old_password = target.password
                    response = self.post_as(admin, {
                        'action': action, 'user_id': str(target.pk),
                    })
                    self.assertEqual(response.status_code, 200)
                    self.assertNotContains(response, '只有系统管理员可以停用')
                    target.refresh_from_db()
                    if action == 'toggle_active':
                        self.assertFalse(target.is_active)
                    else:
                        self.assertNotEqual(target.password, old_password)

    def test_system_admin_cannot_touch_superuser_or_self(self):
        admin = self.make_user('r21p104_admin_guard', ('warehouse_admin',))
        superuser = User.objects.create_superuser(
            username='r21p104_super', password='Root#2026aa', email='',
        )
        superuser.groups.add(Group.objects.get(name='warehouse_admin'))
        for action in ('toggle_active', 'reset_password'):
            with self.subTest(action=action, target='superuser'):
                before = self.account_snapshot(superuser)
                audit_before = self.audit_count()
                response = self.post_as(admin, {
                    'action': action, 'user_id': str(superuser.pk),
                })
                self.assertEqual(response.status_code, 200)
                self.assertEqual(self.account_snapshot(superuser), before)
                self.assertEqual(self.audit_count(), audit_before)
            with self.subTest(action=action, target='self'):
                self.client.force_login(admin)
                response = self.client.post('/permissions/', {
                    'action': action, 'user_id': str(admin.pk),
                }, follow=True)
                self.assertEqual(response.status_code, 200)
                admin.refresh_from_db()
                if action == 'toggle_active':
                    self.assertTrue(admin.is_active)
                    self.assertContains(response, '不能停用当前登录账号')
                else:
                    # 既有代码未禁止重置自己；这里只要求仍处于已认证、未被停用，
                    # 不改变既有门槛。
                    self.assertTrue(admin.is_active)

    def test_reviewer_cannot_edit_others_permissions_or_delete(self):
        for index, actor_groups in enumerate(REVIEWER_ACTOR_GROUPS):
            actor = self.make_user(f'r21p104_gate_actor_{index}', actor_groups)
            target = self.make_user(
                f'r21p104_gate_target_{index}',
                ('warehouse_role_operator', 'warehouse_entry'),
            )
            before_groups = self.group_names(target)
            before_audit = self.audit_count('account_permissions_updated')
            response = self.post_as(actor, {
                'action': 'assign_role',
                'user_id': str(target.pk),
                'permissions': ['warehouse_outbound', 'warehouse_entry'],
                'is_admin': '1',
                'employee_no': '',
            })
            self.assertContains(response, '修改账号权限需要系统管理员权限')
            self.assertEqual(self.group_names(target), before_groups)
            self.assertEqual(
                self.audit_count('account_permissions_updated'), before_audit,
            )
            response = self.post_as(actor, {
                'action': 'delete_user', 'user_id': str(target.pk),
            })
            self.assertContains(response, '删除账号需要系统管理员权限')
            self.assertTrue(User.objects.filter(pk=target.pk).exists())


class R21P105PermissionEditTests(R21AccountTestBase):
    """R21-P1-05：编辑权限保留角色组、留完整快照、显式移除可审计。"""

    def setUp(self):
        self.admin = self.make_user('r21p105_admin', ('warehouse_admin',))

    def assign(self, target, permissions, *, is_admin=False, **extra):
        data = {
            'action': 'assign_role',
            'user_id': str(target.pk),
            'permissions': list(permissions),
            'employee_no': '',
        }
        if is_admin:
            data['is_admin'] = '1'
        data.update(extra)
        return self.post_as(self.admin, data)

    def latest_permission_audit(self, target):
        return OperationAuditLog.objects.filter(
            action='account_permissions_updated', target_id=target.pk,
        ).order_by('-created_at', '-id').first()

    def test_profile_only_edit_keeps_role_groups_and_effective_capabilities(self):
        target = self.make_user(
            'r21p105_profile_operator', ('warehouse_role_operator',),
        )
        old_dept = Department.objects.create(name='R21 旧部门', code='R21OLD')
        new_dept = Department.objects.create(name='R21 新部门', code='R21NEW')
        UserProfile.objects.create(
            user=target, employee_no='R21-OLD', department=old_dept,
            dingtalk_user_id='r21-old-ding',
        )
        self.assertTrue(can_execute_inventory(target))
        self.assertTrue(can_correct_asset_state(target))
        response = self.assign(
            target, [], employee_no='R21-NEW', department_id=str(new_dept.pk),
            dingtalk_user_id='r21-new-ding',
        )
        self.assertRedirects(response, '/permissions/')
        target.refresh_from_db()
        self.assertEqual(self.group_names(target), ['warehouse_role_operator'])
        self.assertTrue(can_execute_inventory(target))
        self.assertTrue(can_correct_asset_state(target))
        profile = UserProfile.objects.get(user=target)
        self.assertEqual(profile.employee_no, 'R21-NEW')
        self.assertEqual(profile.department_id, new_dept.pk)
        self.assertEqual(profile.dingtalk_user_id, 'r21-new-ding')
        self.assertTrue(OperationAuditLog.objects.filter(
            action='account_profile_updated', target_id=target.pk,
        ).exists())
        # 未改变权限（含 is_staff 等）就不写权限变更审计，也不得产生“降权”快照。
        self.assertIsNone(self.latest_permission_audit(target))

    def test_profile_only_edit_on_mixed_role_and_fine_keeps_all_groups(self):
        target = self.make_user(
            'r21p105_profile_mixed', ('warehouse_role_operator', 'warehouse_reports'),
        )
        before = (
            can_execute_inventory(target), can_correct_asset_state(target),
            can_view_reports(target),
        )
        self.assertEqual(before, (True, True, True))
        self.assign(target, ['warehouse_reports'], employee_no='R21-MIX')
        target.refresh_from_db()
        self.assertEqual(
            self.group_names(target),
            ['warehouse_reports', 'warehouse_role_operator'],
        )
        self.assertEqual(
            (
                can_execute_inventory(target), can_correct_asset_state(target),
                can_view_reports(target),
            ),
            before,
        )

    def test_adding_fine_grained_permission_keeps_role_and_audits_full_snapshot(self):
        target = self.make_user(
            'r21p105_add_fine', ('warehouse_role_operator',),
        )
        response = self.assign(target, ['warehouse_reports'])
        self.assertRedirects(response, '/permissions/')
        target.refresh_from_db()
        self.assertEqual(
            self.group_names(target), ['warehouse_reports', 'warehouse_role_operator'],
        )
        self.assertTrue(can_view_reports(target))
        self.assertTrue(can_execute_inventory(target))
        self.assertTrue(can_correct_asset_state(target))
        audit = self.latest_permission_audit(target)
        self.assertIsNotNone(audit)
        self.assertEqual(audit.before_data['permissions'], [])
        self.assertEqual(audit.after_data['permissions'], ['warehouse_reports'])
        self.assertEqual(audit.before_data['role_groups'], ['warehouse_role_operator'])
        self.assertEqual(audit.after_data['role_groups'], ['warehouse_role_operator'])
        self.assertFalse(audit.before_data['is_admin'])
        self.assertFalse(audit.after_data['is_admin'])
        self.assertEqual(
            audit.before_data['effective_capabilities'],
            ['warehouse_outbound', 'warehouse_state_correction'],
        )
        self.assertEqual(
            audit.after_data['effective_capabilities'],
            ['warehouse_outbound', 'warehouse_reports', 'warehouse_state_correction'],
        )

    def test_all_standard_role_groups_survive_page_value_round_trip(self):
        """按页面渲染的 permission_value_string 回填 POST 仍保留角色组聚合。"""
        expected = {
            'warehouse_role_viewer': (can_view_reports, can_view_financials),
            'warehouse_role_editor': (),
            'warehouse_role_operator': (can_execute_inventory, can_correct_asset_state),
            'warehouse_role_approver': (can_approve_workflow, can_review_accounts),
        }
        for role, predicates in expected.items():
            with self.subTest(role=role):
                target = self.make_user(f'r21p105_roundtrip_{role}', (role,))
                self.client.force_login(self.admin)
                page = self.client.get('/permissions/')
                self.assertEqual(page.status_code, 200)
                payloads = [
                    json.loads(raw)
                    for raw in re.findall(r"data-account='([^']+)'", page.content.decode('utf-8'))
                ]
                row = next(item for item in payloads if item['username'] == target.username)
                page_permissions = [
                    value for value in row['permissions'].split(',') if value
                ]
                self.assign(target, page_permissions)
                target.refresh_from_db()
                self.assertIn(role, self.group_names(target))
                for predicate in predicates:
                    self.assertTrue(predicate(target))

    def test_explicit_fine_grained_removal_is_audited(self):
        target = self.make_user(
            'r21p105_remove_fine',
            ('warehouse_role_operator', 'warehouse_entry', 'warehouse_reports'),
        )
        self.assign(target, ['warehouse_entry'])
        target.refresh_from_db()
        self.assertEqual(
            self.group_names(target), ['warehouse_entry', 'warehouse_role_operator'],
        )
        self.assertFalse(can_view_reports(target))
        self.assertTrue(can_execute_inventory(target))
        audit = self.latest_permission_audit(target)
        self.assertEqual(
            audit.before_data['permissions'], ['warehouse_entry', 'warehouse_reports'],
        )
        self.assertEqual(audit.after_data['permissions'], ['warehouse_entry'])
        self.assertEqual(audit.before_data['role_groups'], ['warehouse_role_operator'])
        self.assertEqual(audit.after_data['role_groups'], ['warehouse_role_operator'])
        self.assertIn('warehouse_reports', audit.before_data['effective_capabilities'])
        self.assertNotIn('warehouse_reports', audit.after_data['effective_capabilities'])

    def test_explicit_admin_flag_removal_is_audited_and_role_kept(self):
        target = self.make_user(
            'r21p105_remove_admin', ('warehouse_admin', 'warehouse_role_operator'),
        )
        self.assertTrue(is_system_administrator(target))
        self.assign(target, [])
        target.refresh_from_db()
        self.assertEqual(self.group_names(target), ['warehouse_role_operator'])
        self.assertFalse(is_system_administrator(target))
        self.assertFalse(target.is_staff)
        self.assertTrue(can_execute_inventory(target))
        audit = self.latest_permission_audit(target)
        self.assertTrue(audit.before_data['is_admin'])
        self.assertFalse(audit.after_data['is_admin'])
        self.assertEqual(audit.before_data['permissions'], [])
        self.assertEqual(audit.after_data['permissions'], [])
        self.assertEqual(audit.before_data['role_groups'], ['warehouse_role_operator'])
        self.assertEqual(audit.after_data['role_groups'], ['warehouse_role_operator'])
        self.assertIn('warehouse_account_review', audit.before_data['effective_capabilities'])
        self.assertNotIn('warehouse_account_review', audit.after_data['effective_capabilities'])
        self.assertIn('warehouse_outbound', audit.after_data['effective_capabilities'])

    def test_permission_audit_failure_rolls_back_permission_change(self):
        target = self.make_user(
            'r21p105_atomic', ('warehouse_role_operator', 'warehouse_entry'),
        )
        before_groups = self.group_names(target)
        real_record = __import__(
            'apps.common.views.legacy', fromlist=['record_operation'],
        ).record_operation

        def fail_on_permission_audit(actor, action, obj, **kwargs):
            if action == 'account_permissions_updated':
                raise RuntimeError('injected permission audit failure')
            return real_record(actor, action, obj, **kwargs)

        self.client.force_login(self.admin)
        with mock.patch(
            'apps.common.views.legacy.record_operation',
            side_effect=fail_on_permission_audit,
        ):
            with self.assertRaises(RuntimeError):
                self.client.post('/permissions/', {
                    'action': 'assign_role',
                    'user_id': str(target.pk),
                    'permissions': ['warehouse_reports'],
                    'employee_no': '',
                    'is_admin': '1',
                })
        self.assertEqual(self.group_names(target), before_groups)
        self.assertIsNone(self.latest_permission_audit(target))

    def test_page_shows_role_groups_and_effective_capabilities(self):
        self.make_user(
            'r21p105_page_operator', ('warehouse_role_operator', 'warehouse_reports'),
        )
        self.client.force_login(self.admin)
        response = self.client.get('/permissions/')
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '角色·执行')
        self.assertContains(response, '有效能力：')
        self.assertContains(response, '出入库执行')
        self.assertContains(response, '报表与导出')
        self.assertContains(response, '这里只调整细粒度权限和仓库管理员标记，账号已有的标准角色组保持不变')
        self.assertContains(response, 'name="permissions"')

    def test_non_system_administrator_cannot_edit_other_permissions(self):
        actor = self.make_user('r21p105_gate_reviewer', ('warehouse_account_review',))
        target = self.make_user(
            'r21p105_gate_target', ('warehouse_role_viewer', 'warehouse_finance'),
        )
        before = self.group_names(target)
        audit_before = self.audit_count('account_permissions_updated')
        response = self.post_as(actor, {
            'action': 'assign_role',
            'user_id': str(target.pk),
            'permissions': ['warehouse_reports'],
            'is_admin': '1',
            'employee_no': '',
        })
        self.assertContains(response, '修改账号权限需要系统管理员权限')
        self.assertEqual(self.group_names(target), before)
        self.assertEqual(self.audit_count('account_permissions_updated'), audit_before)
