"""中文错误页视图（2026-12-09，R17-P1-08）。

背景：
  此前没有 handler404 / handler500 / handler403：
  - DEBUG=1 时 404 返回 Django 英文调试页，泄露完整 URLconf 路由表
  - DEBUG=0 时返回 179 字节的英文裸 HTML「Not Found」
  - CSRF 403 也是英文 Django 页
  对交付观感和信息安全都不合格。

设计：
  - 三个 handler 都返回中文、带业务外壳的页面
  - 不依赖登录态（未登录访问不存在的 URL 也要看到中文 404）
  - 500 不暴露异常细节，只给「已记录」+ 联系管理员提示
  - 403 区分「未登录」与「已登录但无权限」，给不同的下一步动作
"""

from django.http import JsonResponse
from django.shortcuts import render
from django.views.decorators.csrf import requires_csrf_token


def _is_api_request(request) -> bool:
    return request.path.startswith('/api/')


def _api_error(request, detail: str, status: int):
    response = JsonResponse({'detail': detail}, status=status)
    # 保持与 DRF 一致的错误契约；不缓存。
    response['Cache-Control'] = 'no-store'
    return response


@requires_csrf_token
def page_not_found(request, exception=None):
    """404：页面不存在。API 请求返回 JSON，避免外部系统解析 HTML。"""
    if _is_api_request(request):
        return _api_error(request, '接口不存在。', 404)
    return render(request, 'errors/404.html', status=404)


@requires_csrf_token
def server_error(request):
    """500：服务器内部错误。不暴露异常细节。"""
    if _is_api_request(request):
        return _api_error(request, '服务器内部错误，请稍后重试或联系管理员。', 500)
    return render(request, 'errors/500.html', status=500)


@requires_csrf_token
def permission_denied(request, exception=None):
    """403：没有权限。API 请求返回 JSON，页面区分未登录与已登录。"""
    if _is_api_request(request):
        return _api_error(request, '没有权限执行该操作。', 403)
    return render(request, 'errors/403.html', status=403)
