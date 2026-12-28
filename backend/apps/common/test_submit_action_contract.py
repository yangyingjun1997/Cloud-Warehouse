"""R15-P0-01 模板级防回退：提交防重脚本必须在禁用按钮前固化 name/value。

真正的行为验证在浏览器里做（`tools/e2e_submit_action.js`），
这里只守住“载体隐藏字段”这段代码不被后续重构悄悄删掉。
"""

from django.template.loader import get_template
from django.test import SimpleTestCase


class SubmitActionCarrierTests(SimpleTestCase):
    def _base_source(self):
        return get_template('web_base.html').template.source

    def test_base_template_persists_submitter_name_value(self):
        source = self._base_source()
        self.assertIn('data-pending-action-carrier', source)
        # 载体必须在禁用之前创建，否则规范上依然会丢值。
        # 只匹配真实语句（带分号），避免命中上方解释该规范的注释。
        carrier_pos = source.find('data-pending-action-carrier')
        disable_pos = source.find('submitter.disabled = true;')
        self.assertGreater(carrier_pos, 0)
        self.assertGreater(disable_pos, 0)
        self.assertLess(carrier_pos, disable_pos, '必须先固化 action 再禁用按钮')

    def test_forms_with_action_buttons_still_declare_name_and_value(self):
        """回归护栏：这些页面的按钮依赖 name=action，不能被改成纯 JS 调用。"""
        for template_name, expected in (
            ('request_create.html', ('name="action"', 'value="save_draft"', 'value="submit"')),
            ('inventory_check_detail.html', ('value="start"', 'value="cancel"')),
            ('quick_inventory_process.html', ('value="queue_quick_process"',)),
            ('workflow/offline_operation_list.html', ('value="apply"', 'value="reject"')),
            ('reservation_dashboard.html', ('value="close_reservation"',)),
        ):
            with self.subTest(template=template_name):
                source = get_template(template_name).template.source
                for token in expected:
                    self.assertIn(token, source)
