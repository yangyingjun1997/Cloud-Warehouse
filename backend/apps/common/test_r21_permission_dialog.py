"""R21-P2-05 权限页编辑弹窗回归（隔离 SQLite 测试库）。

覆盖：
- 渲染出的 <template> 不再含任何未替换字面占位符；隐藏 user_id 为空，由 JS 写入。
- 模板 DOM 的 name/data-field/权限 chip 与 permission-dialogs.js 的选择器契约一致。
- 管理员编辑按钮的 data-account JSON 含真实 user_id 与全部回填字段（含特殊字符工号）。
- 审批者/非管理员看不到编辑按钮，创建表单的既有最小权限渲染不回退。
- 非法 user_id（如旧占位符）POST assign_role 被友好拒绝且无副作用、不再 500。
- 合法 user_id 按弹窗回填值 POST 后保留标准角色组、更新档案并写审计（P1-05 语义不变）。
"""

import json
import re
from html.parser import HTMLParser

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import SimpleTestCase, TestCase

from apps.accounts.models import Department, UserProfile
from apps.common.models import OperationAuditLog
from apps.common.permissions import PERMISSION_GROUPS, ROLE_GROUPS

User = get_user_model()

def _dialog_js_source():
    from pathlib import Path

    return (
        Path(__file__).resolve().parent
        / 'static' / 'warehouse' / 'permission-dialogs.js'
    ).read_text(encoding='utf-8')


class _TemplateCollector(HTMLParser):
    """只收集 <template id="account-dialog-template"> 内的元素 / 属性。"""

    VOID = {'input', 'br', 'hr', 'img', 'meta', 'link'}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.in_template = False
        self.depth = 0
        self.elements = []
        self._stack = []

    def handle_starttag(self, tag, attrs):
        attr = {key: (value if value is not None else '') for key, value in attrs}
        if tag == 'template' and attr.get('id') == 'account-dialog-template':
            self.in_template = True
            self.depth = 0
            return
        if not self.in_template:
            return
        self.depth += 1
        element = {
            'tag': tag,
            'attrs': attr,
            'classes': set((attr.get('class') or '').split()),
            'text': '',
        }
        self.elements.append(element)
        if tag not in self.VOID:
            self._stack.append(element)

    def handle_startendtag(self, tag, attrs):
        attr = {key: (value if value is not None else '') for key, value in attrs}
        if self.in_template:
            self.elements.append({
                'tag': tag,
                'attrs': attr,
                'classes': set((attr.get('class') or '').split()),
                'text': '',
            })

    def handle_endtag(self, tag):
        if not self.in_template:
            return
        if tag == 'template' and self.depth == 0:
            self.in_template = False
            return
        if tag in self.VOID:
            return
        self.depth -= 1
        if self._stack:
            self._stack.pop()

    def handle_data(self, data):
        if self.in_template and self._stack:
            self._stack[-1]['text'] += data


def parse_dialog_template(html):
    parser = _TemplateCollector()
    parser.feed(html)
    return parser.elements


def template_html(html):
    match = re.search(
        r'<template id="account-dialog-template">(.*?)</template>',
        html,
        flags=re.S,
    )
    assert match, '页面缺少 account-dialog-template'
    return match.group(1)


def parse_account_payloads(html):
    return [
        json.loads(raw)
        for raw in re.findall(r"data-account='([^']+)'", html)
    ]


class R21P205PermissionDialogBase(TestCase):
    @classmethod
    def setUpTestData(cls):
        for name in (
            *PERMISSION_GROUPS,
            *ROLE_GROUPS,
            'warehouse_admin',
            'warehouse_staff',
        ):
            Group.objects.get_or_create(name=name)
        cls.department_a = Department.objects.create(
            name='R21弹窗部门甲', code='R21-DLG-A',
        )
        cls.department_b = Department.objects.create(
            name='R21弹窗部门乙', code='R21-DLG-B',
        )

    def make_user(self, username, groups=(), *, password='Pw#2026aa', **extra):
        user = User.objects.create_user(username=username, password=password, **extra)
        user.groups.set([Group.objects.get(name=name) for name in groups])
        return user

    def make_admin(self, username='r21p205_admin'):
        return self.make_user(username, ('warehouse_admin',), is_staff=True)

    def group_names(self, user):
        return sorted(user.groups.values_list('name', flat=True))

    def payload_for(self, html, target):
        payloads = parse_account_payloads(html)
        return next(
            item for item in payloads
            if item.get('username') == target.username
        )


class R21P205PermissionDialogMarkupTests(R21P205PermissionDialogBase):
    def setUp(self):
        self.admin = self.make_admin()
        self.target = self.make_user(
            'r21p205_target',
            ('warehouse_role_operator', 'warehouse_entry', 'warehouse_reports'),
            first_name='张工长',
        )
        UserProfile.objects.create(
            user=self.target,
            employee_no='R21-旧工号',
            department=self.department_a,
            dingtalk_user_id='r21-ding-old',
            is_dingtalk_bound=True,
        )
        self.client.force_login(self.admin)

    def test_template_has_no_literal_placeholders(self):
        response = self.client.get('/permissions/')
        self.assertEqual(response.status_code, 200)
        html = response.content.decode('utf-8')
        block = template_html(html)
        # 任何 __XXX__ 形式的服务端模板占位符都不应留在浏览器消费的模板里。
        self.assertEqual(re.findall(r'__[A-Z0-9_]+__', block), [])
        for token in (
            '__USERID__', '__USERNAME__', '__DISPLAY_BLOCK__', '__EMPNO__',
            '__DINGTALK__', '__PERM_CHECKED__', '__ADMIN_CHECKED__',
            '__DEPT_SELECTED__', '__PERM_ISON__', '__ADMIN_ISON__',
        ):
            self.assertNotIn(token, html, token)
        # user_id 隐藏域的初始值为空，真实值只能由 JS 从 data-account 写入。
        elements = parse_dialog_template(html)
        user_id = [
            el for el in elements
            if el['tag'] == 'input' and el['attrs'].get('name') == 'user_id'
        ]
        self.assertEqual(len(user_id), 1)
        self.assertEqual(user_id[0]['attrs'].get('value', ''), '')
        self.assertEqual(user_id[0]['attrs'].get('type'), 'hidden')

    def test_template_dom_contract_matches_dialog_js(self):
        html = self.client.get('/permissions/').content.decode('utf-8')
        elements = parse_dialog_template(html)
        by_name = {}
        by_field = {}
        for el in elements:
            name = el['attrs'].get('name')
            if name:
                by_name.setdefault(name, []).append(el)
            field = el['attrs'].get('data-field')
            if field:
                by_field.setdefault(field, []).append(el)

        # 基础字段：JS 用 textContent / value 回填。
        for field in ('username', 'display-name'):
            self.assertIn(field, by_field, field)
            self.assertNotEqual(by_field[field][0]['tag'], 'input')
        for field, name in (('employee_no', 'employee_no'), ('dingtalk', 'dingtalk_user_id')):
            self.assertIn(field, by_field, field)
            self.assertEqual(by_field[field][0]['tag'], 'input')
            self.assertEqual(by_field[field][0]['attrs'].get('name'), name)
            # 可见/可编辑文本输入，不是旧版隐藏域；空值由 JS 从档案回填。
            self.assertNotEqual(by_field[field][0]['attrs'].get('type'), 'hidden')
            self.assertEqual(by_field[field][0]['attrs'].get('value', ''), '')

        # 部门下拉：真实部门 option，初始无 selected 占位符。
        dept_selects = by_name.get('department_id', [])
        self.assertEqual(len(dept_selects), 1)
        self.assertEqual(dept_selects[0]['tag'], 'select')
        options = [
            el for el in elements
            if el['tag'] == 'option' and el['attrs'].get('value')
        ]
        self.assertEqual(
            {el['attrs']['value'] for el in options},
            {str(self.department_a.pk), str(self.department_b.pk)},
        )
        for option in options:
            self.assertNotIn('selected', option['attrs'])

        # 权限复选：固定 permission-chip 类，无预选中属性，由 JS 按数据勾选。
        perm_inputs = by_name.get('permissions', [])
        self.assertEqual(len(perm_inputs), len(PERMISSION_GROUPS))
        self.assertEqual(
            {el['attrs']['value'] for el in perm_inputs}, set(PERMISSION_GROUPS),
        )
        chips = [el for el in elements if 'permission-chip' in el['classes']]
        self.assertGreaterEqual(len(chips), len(PERMISSION_GROUPS) + 1)
        for chip in chips:
            self.assertFalse(
                any('__' in cls or cls.startswith('permission-chip_') for cls in chip['classes']),
                chip['classes'],
            )
        for el in perm_inputs + by_name.get('is_admin', []):
            self.assertNotIn('checked', el['attrs'])
            self.assertEqual(el['attrs'].get('type'), 'checkbox')
        admin_inputs = by_name.get('is_admin', [])
        self.assertEqual(len(admin_inputs), 1)
        self.assertEqual(admin_inputs[0]['attrs'].get('value'), '1')

        # 标签 for 指向唯一合法 id；模板仅克隆一个 dialog，id 不得重复。
        ids = [el['attrs']['id'] for el in elements if el['attrs'].get('id')]
        self.assertEqual(len(ids), len(set(ids)), ids)
        for label in (el for el in elements if el['tag'] == 'label' and el['attrs'].get('for')):
            self.assertIn(label['attrs']['for'], ids)
        for el in elements:
            el_id = el['attrs'].get('id')
            if el_id:
                self.assertRegex(el_id, r'^[A-Za-z][A-Za-z0-9_-]*$')

        # JS 源码与模板 DOM 的静态契约：每个 [data-field] 与 name 选择器都能对上。
        js = _dialog_js_source()
        for field in re.findall(r'\[data-field="([^"]+)"\]', js):
            self.assertIn(field, by_field, f'JS 查找的 data-field 不存在: {field}')
        for name in ('user_id', 'department_id', 'permissions', 'is_admin'):
            self.assertIn(name, by_name, f'JS 使用的 name 字段不存在: {name}')
        self.assertIn('.permission-chip', js)
        self.assertIn("classList.toggle('is-on'", js)
        self.assertIn('input[name="user_id"]', js)
        self.assertIn('data.user_id', js)
        self.assertIn("fragment.querySelector('.account-dialog')", js)
        # 目标 user_id 写入隐藏字段后才允许提交。
        self.assertRegex(js, r'userIdInput\.value\s*=\s*data\.user_id')
        self.assertIn("TEMPLATE.content.cloneNode(true)", js)

    def test_data_account_has_real_user_id_and_all_backfill_fields(self):
        html = self.client.get('/permissions/').content.decode('utf-8')
        payload = self.payload_for(html, self.target)
        self.assertEqual(str(payload['user_id']), str(self.target.pk))
        self.assertTrue(str(payload['user_id']).isdigit())
        self.assertNotIn('__', str(payload['user_id']))
        self.assertEqual(payload['username'], 'r21p205_target')
        self.assertEqual(payload['display_name'], '张工长')
        self.assertEqual(payload['employee_no'], 'R21-旧工号')
        self.assertEqual(payload['dingtalk'], 'r21-ding-old')
        self.assertEqual(payload['department_id'], str(self.department_a.pk))
        self.assertEqual(
            payload['permissions'],
            'warehouse_entry,warehouse_reports',
        )
        self.assertIs(payload['is_admin'], False)
        # 角色组只读展示，不得混入弹窗可编辑权限值。
        self.assertNotIn('warehouse_role_operator', payload['permissions'])

        admin_payload = self.payload_for(html, self.admin)
        self.assertIs(admin_payload['is_admin'], True)
        self.assertEqual(str(admin_payload['user_id']), str(self.admin.pk))

    def test_data_account_handles_special_characters_and_empty_profile(self):
        special = 'R21-工号\'"<>&\\甲'
        special_target = self.make_user(
            'r21p205_special', ('warehouse_entry',), first_name='李"四',
        )
        UserProfile.objects.create(
            user=special_target,
            employee_no=special,
            department=self.department_b,
            dingtalk_user_id='ding-"<>&\\值',
        )
        no_profile = self.make_user('r21p205_no_profile', ())
        html = self.client.get('/permissions/').content.decode('utf-8')

        payload = self.payload_for(html, special_target)
        self.assertEqual(payload['employee_no'], special)
        self.assertEqual(payload['display_name'], '李"四')
        self.assertEqual(payload['dingtalk'], 'ding-"<>&\\值')
        self.assertEqual(payload['department_id'], str(self.department_b.pk))
        self.assertEqual(payload['permissions'], 'warehouse_entry')

        empty = self.payload_for(html, no_profile)
        self.assertEqual(empty['employee_no'], '')
        self.assertEqual(empty['dingtalk'], '')
        self.assertEqual(empty['department_id'], '')
        self.assertEqual(empty['permissions'], '')
        self.assertIs(empty['is_admin'], False)
        self.assertTrue(str(empty['user_id']).isdigit())
        # data-account 单引号属性内不得出现未转义的原始单引号/双引号 JSON 断点。
        raw_buttons = re.findall(r"data-account='([^']+)'", html)
        self.assertTrue(raw_buttons)

    def test_reviewer_sees_no_edit_button_but_admin_does(self):
        reviewer = self.make_user('r21p205_reviewer', ('warehouse_account_review',))
        self.client.force_login(reviewer)
        html = self.client.get('/permissions/').content.decode('utf-8')
        self.assertNotIn('account-edit-open', html)
        self.assertNotIn('data-account=', html)
        self.assertIn('account-dialog-template', html)

        self.client.force_login(self.admin)
        admin_html = self.client.get('/permissions/').content.decode('utf-8')
        self.assertIn('account-edit-open', admin_html)
        admin_names = {item['username'] for item in parse_account_payloads(admin_html)}
        self.assertIn('r21p205_target', admin_names)
        self.assertIn('r21p205_admin', admin_names)


class R21P205AssignRoleServerTests(R21P205PermissionDialogBase):
    def setUp(self):
        self.admin = self.make_admin()
        self.target = self.make_user(
            'r21p205_edit_target',
            ('warehouse_role_operator', 'warehouse_entry', 'warehouse_reports'),
        )
        self.profile = UserProfile.objects.create(
            user=self.target,
            employee_no='R21-P205-OLD',
            department=self.department_a,
            dingtalk_user_id='r21-p205-old-ding',
            is_dingtalk_bound=True,
        )
        self.client.force_login(self.admin)

    def post_assign(self, **overrides):
        data = {
            'action': 'assign_role',
            'user_id': str(self.target.pk),
            'permissions': ['warehouse_entry', 'warehouse_reports'],
            'employee_no': 'R21-P205-OLD',
            'department_id': str(self.department_a.pk),
            'dingtalk_user_id': 'r21-p205-old-ding',
        }
        data.update(overrides)
        return self.client.post('/permissions/', data, follow=True)

    def state(self):
        self.target.refresh_from_db()
        profile = UserProfile.objects.get(user=self.target)
        return {
            'groups': self.group_names(self.target),
            'is_staff': self.target.is_staff,
            'is_active': self.target.is_active,
            'is_superuser': self.target.is_superuser,
            'password': self.target.password,
            'employee_no': profile.employee_no,
            'department_id': str(profile.department_id or ''),
            'dingtalk_user_id': profile.dingtalk_user_id,
            'is_dingtalk_bound': profile.is_dingtalk_bound,
            'audit_count': OperationAuditLog.objects.count(),
        }

    def test_placeholder_and_malformed_user_id_are_rejected_without_500(self):
        for bad_id in ('__USERID__', '__EMPNO__', '', 'abc', '１２３', '1.5', '-1'):
            with self.subTest(user_id=bad_id):
                before = self.state()
                response = self.post_assign(
                    user_id=bad_id,
                    permissions=['warehouse_reports'],
                    is_admin='1',
                    employee_no='被篡改工号',
                    dingtalk_user_id='tampered',
                )
                # 不应抛 ValueError: Field 'id' expected a number... 变成 500。
                self.assertEqual(response.status_code, 200)
                self.assertRedirects(response, '/permissions/')
                self.assertContains(response, '请选择有效的账号和权限')
                self.assertEqual(self.state(), before)

    def test_missing_user_id_is_rejected_without_500(self):
        before = self.state()
        response = self.client.post('/permissions/', {
            'action': 'assign_role',
            'permissions': ['warehouse_reports'],
            'employee_no': '被篡改工号',
        })
        self.assertRedirects(response, '/permissions/')
        self.assertEqual(self.state(), before)

    def test_round_trip_from_rendered_data_account_preserves_role_groups(self):
        html = self.client.get('/permissions/').content.decode('utf-8')
        payload = self.payload_for(html, self.target)
        permissions = [p for p in payload['permissions'].split(',') if p]
        self.assertEqual(
            permissions, ['warehouse_entry', 'warehouse_reports'],
        )
        permissions.append('warehouse_finance')
        audit_before = OperationAuditLog.objects.count()
        response = self.client.post('/permissions/', {
            'action': 'assign_role',
            'user_id': payload['user_id'],
            'permissions': permissions,
            'is_admin': '1' if payload['is_admin'] else '',
            'employee_no': 'R21-新工号-中文',
            'department_id': str(self.department_b.pk),
            'dingtalk_user_id': 'r21-p205-new-ding',
        }, follow=True)
        self.assertRedirects(response, '/permissions/')
        self.assertContains(response, '已更新 r21p205_edit_target 的账号信息与业务权限')

        self.target.refresh_from_db()
        profile = UserProfile.objects.get(user=self.target)
        self.assertEqual(
            self.group_names(self.target),
            [
                'warehouse_entry',
                'warehouse_finance',
                'warehouse_reports',
                'warehouse_role_operator',
            ],
        )
        # 标准角色组聚合能力仍有效。
        self.assertTrue(self.target.groups.filter(name='warehouse_role_operator').exists())
        self.assertTrue(self.target.is_staff)
        self.assertEqual(profile.employee_no, 'R21-新工号-中文')
        self.assertEqual(profile.department_id, self.department_b.pk)
        self.assertEqual(profile.dingtalk_user_id, 'r21-p205-new-ding')
        self.assertTrue(profile.is_dingtalk_bound)

        audit = OperationAuditLog.objects.filter(
            action='account_permissions_updated', target_id=self.target.pk,
        ).order_by('-created_at').first()
        self.assertIsNotNone(audit)
        self.assertEqual(audit.before_data['permissions'], ['warehouse_entry', 'warehouse_reports'])
        self.assertEqual(
            audit.after_data['permissions'],
            ['warehouse_entry', 'warehouse_finance', 'warehouse_reports'],
        )
        self.assertEqual(audit.before_data['role_groups'], ['warehouse_role_operator'])
        self.assertEqual(audit.after_data['role_groups'], ['warehouse_role_operator'])
        profile_audit = OperationAuditLog.objects.filter(
            action='account_profile_updated', target_id=self.target.pk,
        ).order_by('-created_at').first()
        self.assertIsNotNone(profile_audit)
        self.assertEqual(profile_audit.after_data['employee_no'], 'R21-新工号-中文')
        self.assertGreaterEqual(OperationAuditLog.objects.count(), audit_before + 2)

    def test_special_employee_no_round_trip_saves_exactly(self):
        special = 'R21-工号\'"<>&\\甲'
        html = self.client.get('/permissions/').content.decode('utf-8')
        payload = self.payload_for(html, self.target)
        response = self.client.post('/permissions/', {
            'action': 'assign_role',
            'user_id': payload['user_id'],
            'permissions': [p for p in payload['permissions'].split(',') if p],
            'employee_no': special,
            'department_id': payload['department_id'],
            'dingtalk_user_id': payload['dingtalk'],
        })
        self.assertRedirects(response, '/permissions/')
        self.assertEqual(
            UserProfile.objects.get(user=self.target).employee_no, special,
        )
        self.assertIn('warehouse_role_operator', self.group_names(self.target))

    def test_empty_employee_no_and_department_round_trip(self):
        html = self.client.get('/permissions/').content.decode('utf-8')
        payload = self.payload_for(html, self.target)
        response = self.client.post('/permissions/', {
            'action': 'assign_role',
            'user_id': payload['user_id'],
            'permissions': [p for p in payload['permissions'].split(',') if p],
            'employee_no': '',
            'department_id': '',
            'dingtalk_user_id': '',
        })
        self.assertRedirects(response, '/permissions/')
        profile = UserProfile.objects.get(user=self.target)
        self.assertIsNone(profile.employee_no)
        self.assertIsNone(profile.department_id)
        self.assertEqual(profile.dingtalk_user_id, '')
        self.assertFalse(profile.is_dingtalk_bound)
        self.assertIn('warehouse_role_operator', self.group_names(self.target))

    def test_is_admin_checked_round_trip_keeps_admin_flag_and_role_group(self):
        target = self.make_user(
            'r21p205_admin_target',
            ('warehouse_admin', 'warehouse_role_operator'),
            is_staff=True,
        )
        UserProfile.objects.create(user=target, employee_no='R21-ADMIN-OLD')
        html = self.client.get('/permissions/').content.decode('utf-8')
        payload = self.payload_for(html, target)
        self.assertIs(payload['is_admin'], True)
        response = self.client.post('/permissions/', {
            'action': 'assign_role',
            'user_id': payload['user_id'],
            'permissions': [p for p in payload['permissions'].split(',') if p],
            'is_admin': '1' if payload['is_admin'] else '',
            'employee_no': payload['employee_no'],
            'department_id': payload['department_id'],
            'dingtalk_user_id': payload['dingtalk'],
        })
        self.assertRedirects(response, '/permissions/')
        target.refresh_from_db()
        self.assertEqual(
            self.group_names(target),
            ['warehouse_admin', 'warehouse_role_operator'],
        )
        self.assertTrue(target.is_staff)
        # 未变更权限时不应产生权限快照审计。
        self.assertFalse(OperationAuditLog.objects.filter(
            action='account_permissions_updated', target_id=target.pk,
        ).exists())

    def test_superuser_target_is_still_rejected(self):
        root = self.make_user('r21p205_root', (), is_superuser=True, is_staff=True)
        before = list(root.groups.values_list('name', flat=True))
        response = self.client.post('/permissions/', {
            'action': 'assign_role',
            'user_id': str(root.pk),
            'permissions': ['warehouse_reports'],
            'employee_no': '',
        }, follow=True)
        self.assertRedirects(response, '/permissions/')
        self.assertContains(response, '超级管理员角色只能通过服务器运维账号管理')
        self.assertEqual(list(root.groups.values_list('name', flat=True)), before)


class R21P205DialogJsSourceContractTests(SimpleTestCase):
    """无浏览器也能发现的源码级契约回归：禁止再提交字面占位符/静态 HTML 值。"""

    def test_js_never_hardcodes_placeholders_and_clears_selection(self):
        js = _dialog_js_source()
        self.assertNotIn('__USERID__', js)
        self.assertNotIn('__EMPNO__', js)
        self.assertNotIn('__PERM_CHECKED__', js)
        self.assertIn("const on = perms.has(cb.value)", js)
        self.assertIn("chip.classList.toggle('is-on'", js)
        self.assertIn('dialog.showModal()', js)
        self.assertIn("dialog.addEventListener('close', () => dialog.remove())", js)
        # 模板文件里不得再残留这些占位符。
        from pathlib import Path

        template = (
            Path(__file__).resolve().parents[2]
            / 'templates' / 'permission_management.html'
        ).read_text(encoding='utf-8')
        self.assertEqual(re.findall(r'__[A-Z][A-Z0-9_]*__', template), [])
