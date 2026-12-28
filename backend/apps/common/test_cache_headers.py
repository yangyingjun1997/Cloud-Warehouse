from django.test import TestCase
from django.contrib.staticfiles import finders

from apps.common.context_processors import _static_js_version
from apps.common.testing.fixtures import WarehouseTestFixture


class HtmlNoStoreTests(WarehouseTestFixture, TestCase):
    def test_html_pages_are_not_cached(self):
        user = self.make_operator('cache-check')
        self.client.force_login(user)
        response = self.client.get('/warehouse/quick-process/')

        self.assertEqual(response.status_code, 200)
        self.assertIn('no-store', response['Cache-Control'])
        content = response.content.decode()
        self.assertNotIn('id="network-status"', content)
        self.assertIn('id="scanner-status"', content)
        self.assertIn('设备与扫码状态', content)

    def test_security_headers_restrict_external_content_and_capabilities(self):
        response = self.client.get('/login/')

        self.assertEqual(response.status_code, 200)
        self.assertIn("default-src 'self'", response['Content-Security-Policy'])
        self.assertIn("object-src 'none'", response['Content-Security-Policy'])
        self.assertIn("frame-ancestors 'none'", response['Content-Security-Policy'])
        self.assertEqual(response['Referrer-Policy'], 'same-origin')
        self.assertIn('camera=(self)', response['Permissions-Policy'])
        self.assertIn('usb=()', response['Permissions-Policy'])

    def test_scanner_toggle_exists_on_item_entry_pages(self):
        user = self.make_operator('scanner-page')
        self.client.force_login(user)
        for url in ('/warehouse/quick-process/', '/requests/new/'):
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertEqual(response.status_code, 200)
                self.assertContains(response, '设备与扫码状态')
                self.assertContains(response, "扫码监听：<b>' + (supported ? (enabled ? '开' : '关') : '本页不适用')")

    def test_scanner_status_does_not_show_usb_presence(self):
        user = self.make_operator('scanner-status-copy')
        self.client.force_login(user)
        response = self.client.get('/requests/')
        self.assertNotContains(response, 'USB 连接状态')
        self.assertNotContains(response, '浏览器无法判断')
        self.assertNotContains(response, '扫码枪已连接')

    def test_item_entry_pages_queue_scans_and_clear_input_before_request(self):
        user = self.make_operator('scanner-queue')
        self.client.force_login(user)
        for url in ('/warehouse/quick-process/', '/requests/new/'):
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertEqual(response.status_code, 200)
                body = _with_page_js(response.content.decode('utf-8'))
                for snippet in (
                    'let scanQueue = Promise.resolve()',
                    'const scannedValue = queryInput.value',
                    "queryInput.value = ''",
                    'await enqueueScan(scannedValue, true)',
                    "queryInput.addEventListener('warehouse:hid-scan'",
                ):
                    self.assertIn(snippet, body)

    def test_global_hid_scan_uses_dedicated_event_without_focusing_search(self):
        user = self.make_operator('scanner-event')
        self.client.force_login(user)
        response = self.client.get('/warehouse/quick-process/')
        content = response.content.decode()
        self.assertIn("new CustomEvent('warehouse:hid-scan'", content)
        event_branch = content.split("if (candidateInput.id === 'item-query')", 1)[1].split('return;', 1)[0]
        self.assertNotIn('candidateInput.focus()', event_branch)

    def test_global_hid_scan_captures_focused_item_query(self):
        user = self.make_operator('scanner-focused-input')
        self.client.force_login(user)
        response = self.client.get('/warehouse/quick-process/')
        content = response.content.decode()

        self.assertIn("captureEditable: (element) => element?.id === 'item-query'", content)
        # R21-P2-02：scanner 版本改为由 context processor 按真实静态文件注入，
        # 不再手写日期常量；此处断言实际渲染值等于静态文件版本。
        self.assertIn(
            f"/static/warehouse/scanner.js?v={_static_js_version('warehouse/scanner.js')}",
            content,
        )
        scanner_path = finders.find('warehouse/scanner.js')
        self.assertIsNotNone(scanner_path)
        with open(scanner_path, encoding='utf-8') as scanner_file:
            scanner_source = scanner_file.read()
        self.assertIn('event.stopImmediatePropagation()', scanner_source)
        self.assertIn('!captureEditable(event.target)', scanner_source)

    def test_service_worker_fetches_changing_scripts_network_first(self):
        worker = self.client.get('/sw.js')

        # 缓存版本改为按静态资源 mtime 自动生成（避免手工改版本号漏更新），
        # 只断言前缀，具体版本号随资源变化。
        self.assertContains(worker, "const STATIC_CACHE = 'warehouse-static-")
        self.assertNotContains(worker, '__CACHE_VERSION__')
        self.assertContains(worker, 'FRESH_STATIC_PATHS')
        self.assertContains(worker, "fetch(request, {cache: 'no-store'})")
        self.assertNotContains(worker, "'/static/warehouse/scanner.js',\n  '/static/warehouse/offline.js',\n  '/static/warehouse/vendor")

    def test_offline_queue_has_retention_sync_cleanup_and_logout_cleanup(self):
        offline_path = finders.find('warehouse/offline.js')
        self.assertIsNotNone(offline_path)
        with open(offline_path, encoding='utf-8') as offline_file:
            source = offline_file.read()

        self.assertIn('const RETENTION_MS = 7 * 24 * 60 * 60 * 1000', source)
        self.assertIn('function pruneExpired()', source)
        self.assertIn('await remove(item.id)', source)
        self.assertIn('function clearCurrentUser()', source)
        self.assertIn('form[action$="/logout/"]', source)
        self.assertIn('未同步内容无法恢复', source)

    def test_first_html_response_clears_old_cache(self):
        user = self.make_operator('cache-reset')
        self.client.force_login(user)
        response = self.client.get('/warehouse/quick-process/')
        self.assertEqual(response['Clear-Site-Data'], '"cache"')
        self.assertIn('warehouse-cache-reset', response.cookies)

        self.client.cookies['warehouse-cache-reset'] = '4'
        response = self.client.get('/warehouse/quick-process/')
        self.assertNotIn('Clear-Site-Data', response)


def _with_page_js(html):
    """把页面 JS 文件内容附加到响应文本，供断言使用。

    2026-12-02：quick-process.js / request-create.js / request-type-scene.js
    已从模板内联抽到 static，渲染出的 HTML 里只有 <script src>。
    测试若只断言 HTML 会失败，实际行为没变。
    """
    from pathlib import Path as _Path

    base = _Path(__file__).resolve().parent / 'static' / 'warehouse'
    parts = [html]
    for name in ('quick-process.js', 'request-create.js',
                 'request-type-scene.js'):
        f = base / name
        if f.exists():
            parts.append(f.read_text(encoding='utf-8'))
    return '\n'.join(parts)

