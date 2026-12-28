import logging
from pathlib import Path

from datetime import date

from django.contrib.auth import get_user_model
from django.db import DatabaseError, OperationalError

from apps.common.models import SiteSettings

logger = logging.getLogger(__name__)
from apps.common.permissions import (
    can_approve_workflow,
    can_execute_inventory,
    can_import_inventory,
    can_manage_code_master,
    can_manage_inventory,
    can_view_financials,
    can_print_asset_labels,
    can_view_reports,
    is_system_administrator,
    is_warehouse_operator,
)
from apps.notifications.models import Notification

# 域名到期提醒阈值：30 天内提示、10 天内升级为警告
DOMAIN_WARN_DAYS = 30
DOMAIN_URGENT_DAYS = 10


def _domain_expiry_alert(site_settings):
    """返回域名到期提醒信息；未到期或无配置时返回 None。"""
    if not site_settings or not site_settings.domain_expiry_date:
        return None
    remaining = (site_settings.domain_expiry_date - date.today()).days
    if remaining > DOMAIN_WARN_DAYS:
        return None
    if remaining <= 0:
        level, text = 'error', f'域名已过期 {abs(remaining)} 天，请立即续费。'
    elif remaining <= DOMAIN_URGENT_DAYS:
        level, text = 'error', f'域名将在 {remaining} 天后到期，请尽快续费。'
    else:
        level, text = 'warning', f'域名将在 {remaining} 天后到期，记得安排续费。'
    return {
        'level': level,
        'remaining_days': remaining,
        'expiry_date': site_settings.domain_expiry_date,
        'domain_name': site_settings.domain_name or '',
        'message': text,
    }


# ── 静态资源版本号（2026-12-02）──────────────────────────────────
#
# 背景：app.css 手写 ?v=20261201-2，改 CSS 后忘记更新，
# 浏览器用缓存的旧文件，新样式（场景按钮等）不生效。
# 表现为「有时正常、有时只剩文字」——取决于是否命中缓存。
#
# 改为按文件 mtime 生成，改一次变一次，无需人工维护。
_CSS_VERSION_CACHE: dict = {}


def _app_css_version() -> str:
    """返回全站 CSS 的版本标识（基于所有模块的 mtime + size）。

    2026-12-07 CSS 拆分为 5 个模块后，版本号必须覆盖全部模块，
    否则只改某一个模块时浏览器仍会使用旧缓存。

    策略：收集 css/ 下所有 .css 的 (文件名, size, mtime_ns)，
         拼成一个短标识。任一模块变化，版本号就变。

    取不到文件时返回固定值，保证模板不崩。
    """
    try:
        from django.contrib.staticfiles import finders

        # 拆分后的模块清单（顺序固定，保证版本号稳定可复现）
        CSS_MODULES = [
            'warehouse/css/00-base.css',
            'warehouse/css/10-components.css',
            'warehouse/css/20-pages.css',
            'warehouse/css/30-responsive.css',
            'warehouse/css/99-late-fixes.css',
        ]
        parts: list[str] = []
        latest_mtime = 0
        total_size = 0
        for rel in CSS_MODULES:
            path = finders.find(rel)
            if not path:
                continue
            stat = Path(path).stat()
            total_size += stat.st_size
            latest_mtime = max(latest_mtime, stat.st_mtime_ns)
        if not parts and total_size == 0:
            # 兜底：回落到旧单文件
            path = finders.find('warehouse/app.css')
            if not path:
                return '1'
            stat = Path(path).stat()
            total_size = stat.st_size
            latest_mtime = stat.st_mtime_ns
        key = (total_size, latest_mtime)
        cached = _CSS_VERSION_CACHE.get('key')
        if cached != key:
            _CSS_VERSION_CACHE['key'] = key
            _CSS_VERSION_CACHE['value'] = f'{total_size:x}{str(latest_mtime)[-8:]}'
        return _CSS_VERSION_CACHE['value']
    except Exception:
        return '1'


# JS 文件版本号（2026-12-03）
#
# 为什么需要自动版本号：
#   之前给 JS 加的是手工版本号 ?v=20261203-1，
#   但改了 filter-bar.js 后忘了改版本号，
#   浏览器一直用旧缓存，用户点按钮没反应。
#   手工版本号漏一次就出问题，改为按文件 mtime 自动生成。
_JS_VERSION_CACHE: dict = {}


def _static_js_version(static_path: str) -> str:
    """返回静态 JS 文件的版本标识（基于 mtime + 大小）。

    取不到文件时返回固定值，保证模板不崩。
    """
    try:
        from django.contrib.staticfiles import finders

        path = finders.find(static_path)
        if not path:
            return '1'
        stat = Path(path).stat()
        key = (static_path, stat.st_mtime_ns, stat.st_size)
        cached = _JS_VERSION_CACHE.get(static_path)
        if cached and cached[0] == key:
            return cached[1]
        # mtime_ns 末 10 位 + 文件大小的十六进制，短且唯一
        version = f'{stat.st_mtime_ns % 10**10:x}{stat.st_size:x}'
        _JS_VERSION_CACHE[static_path] = (key, version)
        return version
    except Exception:
        return '1'


def web_navigation(request):
    site_settings = SiteSettings.load()
    domain_alert = _domain_expiry_alert(site_settings)
    # CSP nonce 由 SecurityHeadersMiddleware 挂在 request 上。
    # 这里转发给模板，供内联 <script nonce="..."> / <style nonce="..."> 使用。
    # 取不到时留空字符串，模板里的 nonce="" 会被浏览器视为无效，
    # 相当于该内联脚本不执行——这是 fail-closed，不是 fail-open。
    base_context = {
        'csp_nonce': getattr(request, 'csp_nonce', ''),
        'app_css_version': _app_css_version(),
        # 核心 JS 版本号（按 mtime 自动生成，2026-12-03）
        'js_v_filter_bar': _static_js_version('warehouse/filter-bar.js'),
        'js_v_ui_actions': _static_js_version('warehouse/ui-actions.js'),
        'js_v_offline': _static_js_version('warehouse/offline.js'),
        'js_v_scanner': _static_js_version('warehouse/scanner.js'),
        'js_v_warehouse_management': _static_js_version('warehouse/warehouse-management.js'),
    }
    if not request.user.is_authenticated:
        return {
            **base_context,
            'global_site_settings': site_settings,
            'global_domain_alert': domain_alert,
        }
    display_name = request.user.get_full_name().strip() or request.user.get_username()
    is_admin = is_system_administrator(request.user)
    return {
        **base_context,
        'global_site_settings': site_settings,
        'global_domain_alert': domain_alert,
        # 只有管理员需要处理「账号资料不全」，普通用户看到只会困惑
        'global_incomplete_profile_count': _incomplete_profile_count() if is_admin else 0,
        'global_user_display_name': display_name,
        'global_user_avatar': display_name[:1] or request.user.get_username()[:1],
        'global_unread_notification_count': Notification.objects.filter(
            recipient=request.user,
            is_read=False,
        ).count(),
        'global_user_is_operator': is_warehouse_operator(request.user),
        'global_user_is_system_admin': is_admin,
        'global_can_manage_inventory': can_manage_inventory(request.user),
        'global_can_execute_inventory': can_execute_inventory(request.user),
        'global_can_approve_workflow': can_approve_workflow(request.user),
        'global_can_view_reports': can_view_reports(request.user),
        'global_can_import_inventory': can_import_inventory(request.user),
        'global_can_print_asset_labels': can_print_asset_labels(request.user),
        'global_can_manage_code_master': can_manage_code_master(request.user),
        'global_can_view_financials': can_view_financials(request.user),
    }


def _incomplete_profile_count():
    """统计缺少中文名（first_name）的启用账号数。

    账号由管理员代建，所以提醒对象是管理员而不是用户本人；
    中文名用于「姓名（账号）」展示，缺失时界面上只能看到拼音账号。
    """
    user_model = get_user_model()
    try:
        # 用统一的维护账号清单，而不是再写一遍字面量。
        # 早期这里写的是 'label_print'（下划线），线上实际账号为 'label-printer'
        # （连字符），导致打印账号一直被算进「缺中文名」的提醒里。
        from apps.accounts.system_accounts import exclude_system_accounts

        return (
            exclude_system_accounts(
                user_model.objects.filter(is_active=True, first_name='')
            ).count()
        )
    except (DatabaseError, OperationalError) as exc:
        # 只兜数据库层异常：这个函数在每个页面渲染时都会跑，
        # 数据库迁移未完成或连接中断时不该让整站 500，退化成「不显示提醒」即可。
        # 但其它异常（例如 system_accounts 导入写错）必须冒出来，不能被伪装成「0 个」。
        logger.warning('统计缺中文名账号数失败（本次不显示提醒）: %s', exc)
        return 0

