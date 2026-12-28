from functools import wraps
from urllib.parse import quote

from django.conf import settings
from django.contrib import messages
from django.shortcuts import redirect, resolve_url

from .audit_context import get_client_ip
from .security_audit import record_permission_denied


def role_required(test_func, *, message='当前账号没有访问该页面的权限。'):
    """区分未登录和已登录但无业务权限的访问请求。

    R17-P3-12：拒绝时写安全审计。
    此前只发 messages + redirect，批量探测（枚举 URL、试权限）
    在系统里完全查不到。现在两类拒绝都会留痕：
      - 未登录访问受保护页（可能是扫描器）
      - 已登录但无权限（可能是越权尝试）
    同一用户对同一路径的拒绝 1 小时内只记一次，避免正常误点刷屏。
    """

    def decorator(view_func):
        @wraps(view_func)
        def wrapped(request, *args, **kwargs):
            client_ip = get_client_ip(request)
            path = request.get_full_path()[:255]

            if not request.user.is_authenticated:
                # 未登录访问受保护页 —— 可能是扫描器枚举
                try:
                    record_permission_denied(
                        username='', client_ip=client_ip, path=path,
                        reason='not_authenticated',
                    )
                except Exception:  # noqa: BLE001 - 审计失败不能影响主流程
                    pass
                login_url = resolve_url(settings.LOGIN_URL)
                next_url = quote(request.get_full_path(), safe='')
                separator = '&' if '?' in login_url else '?'
                return redirect(f'{login_url}{separator}next={next_url}')

            if not test_func(request.user):
                # 已登录但无业务权限 —— 可能是越权尝试
                try:
                    record_permission_denied(
                        username=request.user.get_username(),
                        client_ip=client_ip, path=path,
                        reason='insufficient_role',
                    )
                except Exception:  # noqa: BLE001
                    pass
                messages.error(request, message)
                return redirect('home')

            return view_func(request, *args, **kwargs)

        return wrapped

    return decorator
