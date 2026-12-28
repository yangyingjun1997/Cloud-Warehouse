"""R21-P2-02 回归：静态缓存版本的真正来源，以及 scanner URL 版本统一。

覆盖：
- `_static_cache_version()` 从 staticfiles finders 找到的真实目录读取最大 mtime，
  当前工作区不再固定回落 `'v5'`，且 `/sw.js` 的 STATIC_CACHE 使用同一版本；
- 版本随静态文件 mtime 变化（临时目录 + patch finders，不碰仓库真实静态文件）；
- 找不到目录 / 空目录时仍回落 `'v5'`，Service Worker 仍可注册；
- 四个模板渲染出的 scanner URL 版本相同，且等于 `_static_js_version('warehouse/scanner.js')`；
- 模板中不再残留手写的日期版本（如 `?v=20261105-3` / `?v=20261116-1`）。
"""
import os
import re
import tempfile
from pathlib import Path
from unittest import mock

from django.conf import settings
from django.contrib.staticfiles import finders
from django.test import TestCase

from apps.common.context_processors import _static_js_version, web_navigation
from apps.common.testing.fixtures import WarehouseTestFixture
from apps.common.views.legacy import _static_cache_version

STATIC_CACHE_RE = re.compile(r"const STATIC_CACHE = '([^']+)';")
SCANNER_SRC_RE = re.compile(r"/static/warehouse/scanner\.js\?v=([^\"'\s>]+)")
HARDCODED_VERSION_RE = re.compile(r"\?v=20\d{6}")


class StaticCacheVersionTests(WarehouseTestFixture, TestCase):
    def test_real_static_dir_resolves_through_finders(self):
        """finders 必须指向真实的 common/static/warehouse，而不是 views/static。"""
        static_dir = finders.find('warehouse')
        self.assertIsNotNone(static_dir)
        expected_dir = Path(__file__).resolve().parent / 'static' / 'warehouse'
        self.assertEqual(Path(static_dir).resolve(), expected_dir.resolve())
        self.assertTrue(expected_dir.is_dir())
        self.assertFalse((Path(__file__).resolve().parent / 'views' / 'static' / 'warehouse').exists())

    def test_version_is_real_static_mtime_not_fixed_fallback(self):
        static_dir = Path(finders.find('warehouse'))
        files = [p for p in static_dir.rglob('*') if p.is_file()]
        self.assertTrue(files)
        expected = str(max(p.stat().st_mtime_ns for p in files))

        version = _static_cache_version()
        self.assertIsInstance(version, str)
        self.assertEqual(version, expected)
        self.assertNotIn(version, {'v5', '5', ''})
        self.assertTrue(version.isdigit(), version)

    def test_version_changes_when_static_file_mtime_changes_in_temp_dir(self):
        """临时副本内仅移动一个文件的 mtime，版本必须变化；仓库真实文件保持不变。"""
        real_dir = Path(finders.find('warehouse'))
        real_files = [p for p in real_dir.rglob('*') if p.is_file()]
        real_before = {p: (p.stat().st_mtime_ns, p.stat().st_size) for p in real_files}
        real_version_before = _static_cache_version()

        with tempfile.TemporaryDirectory(prefix='r21-p2-02-') as tmp:
            tmp_root = Path(tmp) / 'warehouse'
            (tmp_root / 'nested').mkdir(parents=True)
            first = tmp_root / 'a.js'
            newest = tmp_root / 'nested' / 'b.js'
            first.write_text('a', encoding='utf-8')
            newest.write_text('b', encoding='utf-8')
            base_ns = max(first.stat().st_mtime_ns, newest.stat().st_mtime_ns)
            os.utime(first, ns=(base_ns, base_ns))
            os.utime(newest, ns=(base_ns, base_ns))

            with mock.patch.object(finders, 'find', return_value=str(tmp_root)):
                version_base = _static_cache_version()
                self.assertEqual(version_base, str(base_ns))
                self.assertNotEqual(version_base, 'v5')

                new_ns = base_ns + 1_000_000_000
                os.utime(newest, ns=(new_ns, new_ns))
                version_after = _static_cache_version()

            self.assertNotEqual(version_after, version_base)
            self.assertEqual(version_after, str(new_ns))

        # 临时目录测试不改变仓库真实静态文件及其版本。
        self.assertEqual(_static_cache_version(), real_version_before)
        self.assertEqual(
            {p: (p.stat().st_mtime_ns, p.stat().st_size) for p in real_files},
            real_before,
        )

    def test_missing_or_empty_static_dir_keeps_safe_v5_fallback(self):
        with tempfile.TemporaryDirectory(prefix='r21-p2-02-empty-') as tmp:
            with mock.patch.object(finders, 'find', return_value=None):
                self.assertEqual(_static_cache_version(), 'v5')
            with mock.patch.object(finders, 'find', return_value=tmp):
                self.assertEqual(_static_cache_version(), 'v5')

    def test_service_worker_cache_name_uses_dynamic_version(self):
        version = _static_cache_version()
        self.assertNotEqual(version, 'v5')

        response = self.client.get('/sw.js')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Cache-Control'], 'no-cache')
        body = response.content.decode('utf-8')
        match = STATIC_CACHE_RE.search(body)
        self.assertIsNotNone(match)
        self.assertEqual(match.group(1), f'warehouse-static-{version}')
        self.assertNotIn("warehouse-static-v5'", body)
        self.assertNotIn('__CACHE_VERSION__', body)
        # 缓存策略本身不做重构：fresh 路径与 activate 清理条件保持原样。
        self.assertIn(
            "const FRESH_STATIC_PATHS = new Set([\n"
            "  '/static/warehouse/scanner.js',\n"
            "  '/static/warehouse/offline.js',\n"
            "]);",
            body,
        )
        self.assertIn("key.startsWith('warehouse-static-') && key !== STATIC_CACHE", body)

    def test_service_worker_still_registers_when_static_dir_missing(self):
        with mock.patch.object(finders, 'find', return_value=None):
            self.assertEqual(_static_cache_version(), 'v5')
            response = self.client.get('/sw.js')
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "const STATIC_CACHE = 'warehouse-static-v5';")


class ScannerVersionTemplateTests(WarehouseTestFixture, TestCase):
    PAGES = (
        ('/', 'web_base'),
        ('/assets/lookup/', 'asset_lookup'),
        ('/warehouse/quick-process/', 'quick_inventory_process'),
        ('/requests/new/', 'request_create'),
    )

    def setUp(self):
        self.operator = self.make_operator('r21-scanner-version')
        self.client.force_login(self.operator)

    def test_web_navigation_injects_scanner_version_from_real_file(self):
        response = self.client.get('/assets/lookup/')
        self.assertEqual(response.status_code, 200)
        context = response.context
        expected = _static_js_version('warehouse/scanner.js')
        self.assertEqual(context['js_v_scanner'], expected)
        # 同一字典也注入给匿名请求路径的 base_context。
        anon_request = mock.Mock()
        anon_request.user.is_authenticated = False
        anon_request.csp_nonce = ''
        anon_context = web_navigation(anon_request)
        self.assertEqual(anon_context['js_v_scanner'], expected)

    def test_four_templates_render_same_scanner_version(self):
        expected = _static_js_version('warehouse/scanner.js')
        self.assertRegex(expected, r'^[0-9a-f]+$')
        self.assertNotIn(expected, {'20261105-3', '20261116-1'})

        seen = {}
        for url, label in self.PAGES:
            with self.subTest(template=label, url=url):
                response = self.client.get(url)
                self.assertEqual(response.status_code, 200)
                html = response.content.decode('utf-8')
                versions = SCANNER_SRC_RE.findall(html)
                self.assertTrue(versions, f'{label} 未渲染 scanner.js 引用')
                self.assertEqual(set(versions), {expected})
                self.assertNotIn('?v=20261105-3', html)
                self.assertNotIn('?v=20261116-1', html)
                seen[label] = set(versions)

        self.assertEqual(
            {label: versions for label, versions in seen.items()},
            {label: {expected} for _, label in self.PAGES},
        )

    def test_scanner_js_version_tracks_mtime_and_size(self):
        """注入值来自真实 scanner.js 的 mtime+size，而非模板常量。"""
        scanner_path = Path(finders.find('warehouse/scanner.js'))
        stat = scanner_path.stat()
        expected = f'{stat.st_mtime_ns % 10**10:x}{stat.st_size:x}'
        self.assertEqual(_static_js_version('warehouse/scanner.js'), expected)

        with tempfile.TemporaryDirectory(prefix='r21-p2-02-js-') as tmp:
            tmp_file = Path(tmp) / 'scanner.js'
            tmp_file.write_text('scanner-v1', encoding='utf-8')
            base_ns = tmp_file.stat().st_mtime_ns
            with mock.patch.object(finders, 'find', return_value=str(tmp_file)):
                version_v1 = _static_js_version('warehouse/scanner.js')
                os.utime(tmp_file, ns=(base_ns + 2_000_000_000, base_ns + 2_000_000_000))
                version_mtime = _static_js_version('warehouse/scanner.js')
                tmp_file.write_text('scanner-v2-longer', encoding='utf-8')
                version_size = _static_js_version('warehouse/scanner.js')
            self.assertNotEqual(version_v1, version_mtime)
            self.assertNotEqual(version_mtime, version_size)

        # 真实扫描器文件未被修改，注入值仍等于测试前的真实值。
        self.assertEqual(scanner_path.stat().st_mtime_ns, stat.st_mtime_ns)
        self.assertEqual(scanner_path.stat().st_size, stat.st_size)

    def test_templates_no_longer_hardcode_date_versions(self):
        templates_dir = Path(settings.BASE_DIR) / 'templates'
        offenders = []
        for template in templates_dir.rglob('*.html'):
            text = template.read_text(encoding='utf-8')
            for match in HARDCODED_VERSION_RE.finditer(text):
                line = text.count('\n', 0, match.start()) + 1
                offenders.append(f'{template.relative_to(templates_dir)}:{line}')
        self.assertEqual(offenders, [])

        template_names = ('web_base.html', 'asset_lookup.html', 'quick_inventory_process.html', 'request_create.html')
        for name in template_names:
            text = (templates_dir / name).read_text(encoding='utf-8')
            self.assertIn("{% static 'warehouse/scanner.js' %}?v={{ js_v_scanner }}", text)
