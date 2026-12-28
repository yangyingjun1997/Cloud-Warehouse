from django.conf import settings
from django.conf.urls.static import static
from django.contrib.staticfiles.urls import staticfiles_urlpatterns
from django.contrib import admin
from django.contrib.auth.views import redirect_to_login
from django.core.exceptions import PermissionDenied
from django.urls import include, path
from apps.common.api_views import (
    RateLimitedObtainAuthToken,
    RevokeApiTokenView,
    RotateApiTokenView,
)


# R17-P3-06：Django Admin 默认只要求 is_staff，而本系统部分业务账号
# 被设成了 is_staff=True（用于内部用途），结果他们能进 /admin/ 外壳，
# 虽然看不到数据但多了一个攻击面、交付观感也差。
#
# 实现方式：覆盖 AdminSite.has_permission，只放行 is_superuser。
# （不用「包装 URLconf」的写法 —— 那样会把 admin 的 app_name/namespace
#   弄坏，导致所有 /admin/ 子路由 404。）
def _admin_has_permission(request):
    user = getattr(request, 'user', None)
    return bool(user and user.is_active and user.is_superuser)


admin.site.has_permission = _admin_has_permission


urlpatterns = [
    path('admin/', admin.site.urls),
    path('', include('apps.common.urls')),
    # R21-P1-07：不挂载 DRF bundled 的 /api-auth/ 登录/退出；项目 /login/、
    # /logout/ 负责登录限流、安全审计与设备会话标记。
    path('api/auth/token/', RateLimitedObtainAuthToken.as_view(), name='api-token-auth'),
    path('api/auth/token/rotate/', RotateApiTokenView.as_view(), name='api-token-rotate'),
    path('api/auth/token/revoke/', RevokeApiTokenView.as_view(), name='api-token-revoke'),
    path('api/accounts/', include('apps.accounts.urls')),
    path('api/inventory/', include('apps.inventory.urls')),
    path('api/workflow/', include('apps.workflow.urls')),
    path('api/notifications/', include('apps.notifications.urls')),
]

if settings.DEBUG:
    urlpatterns += staticfiles_urlpatterns()
    urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)

# 中文错误页（2026-12-09，R17-P1-08）
handler404 = 'apps.common.error_views.page_not_found'
handler500 = 'apps.common.error_views.server_error'
handler403 = 'apps.common.error_views.permission_denied'
