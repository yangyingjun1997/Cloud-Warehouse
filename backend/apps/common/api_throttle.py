"""不依赖进程内缓存的匿名 API 请求限流。"""

from __future__ import annotations

from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.utils import timezone
from rest_framework.throttling import BaseThrottle

from .auth_throttle import _digest, get_client_ip
from .models import ApiThrottleState


def _state_key(prefix: str, value: str) -> str:
    return f'api-{prefix}:{_digest(value or "unknown")}'


def api_ip_key(client_ip: str) -> str:
    return _state_key('ip', client_ip)


def api_account_key(username: str) -> str | None:
    username = (username or '').strip()
    return _state_key('account', username) if username else None


def _limits() -> tuple[int, int, int]:
    return (
        max(1, settings.API_RATE_LIMIT_IP_REQUESTS),
        max(1, settings.API_RATE_LIMIT_ACCOUNT_REQUESTS),
        max(1, settings.API_RATE_LIMIT_WINDOW_SECONDS),
    )


def _consume_one(key: str, limit: int, now, window_seconds: int) -> tuple[bool, int]:
    state, _ = ApiThrottleState.objects.select_for_update().get_or_create(
        key=key,
        defaults={'window_started_at': now},
    )
    window_end = state.window_started_at + timedelta(seconds=window_seconds)
    if now >= window_end:
        state.window_started_at = now
        state.request_count = 0
        window_end = now + timedelta(seconds=window_seconds)
    if state.request_count >= limit:
        return False, max(1, int((window_end - now).total_seconds()))

    state.request_count += 1
    state.save(update_fields=['request_count', 'window_started_at', 'updated_at'])
    return True, max(1, int((window_end - now).total_seconds()))


def consume_token_request(*, username: str, client_ip: str) -> tuple[bool, int]:
    """消费一次令牌请求额度，返回 (是否允许, 建议等待秒数)。"""

    ip_limit, account_limit, window_seconds = _limits()
    now = timezone.now()
    keys = [(api_ip_key(client_ip), ip_limit)]
    account_key = api_account_key(username)
    if account_key:
        keys.append((account_key, account_limit))

    with transaction.atomic():
        waits = []
        allowed = True
        for key, limit in keys:
            current_allowed, wait = _consume_one(key, limit, now, window_seconds)
            allowed = allowed and current_allowed
            waits.append(wait)
        return allowed, max(waits)


def client_ip_from_request(request) -> str:
    return get_client_ip(request)


def consume_business_api_request(*, username: str, client_ip: str) -> tuple[bool, int]:
    """消费一次业务 API 请求额度。

    R20-P1-04：此前只有令牌申请入口限流，业务 API（资产/流程/盘点等）
    可被 30 天长令牌无限拉取。这里按账号 + IP 双维度、使用数据库计数，
    保证 Gunicorn 多进程共享；额度通过环境变量可调。
    """

    account_limit = max(1, int(getattr(settings, 'API_BUSINESS_RATE_LIMIT_ACCOUNT_REQUESTS', 600)))
    ip_limit = max(1, int(getattr(settings, 'API_BUSINESS_RATE_LIMIT_IP_REQUESTS', 1200)))
    window_seconds = max(1, int(getattr(settings, 'API_BUSINESS_RATE_LIMIT_WINDOW_SECONDS', 60)))
    now = timezone.now()
    keys = [(api_ip_key(f'business:{client_ip}'), ip_limit)]
    if username:
        keys.append((api_account_key(f'business:{username}'), account_limit))
    with transaction.atomic():
        waits = []
        allowed = True
        for key, limit in keys:
            current_allowed, wait = _consume_one(key, limit, now, window_seconds)
            allowed = allowed and current_allowed
            waits.append(wait)
        return allowed, max(waits)


class DatabaseBusinessApiThrottle(BaseThrottle):
    """DRF 业务 API 限流（R20-P1-04）。

    - 使用数据库计数，Gunicorn 多进程共享，不依赖进程内缓存；
    - 同时按账号与 IP 计数，防止单账号无限拉取或单出口批量探测；
    - 令牌申请/轮换/撤销等认证入口由 api_views 单独限流，这里放行。
    """

    def __init__(self):
        self._allowed = True
        self._wait = 0

    def allow_request(self, request, view):
        path = getattr(request, 'path', '') or ''
        if path.startswith('/api/auth/token/'):
            return True
        user = getattr(request, 'user', None)
        if user is None or not user.is_authenticated:
            return True
        from .api_throttle import client_ip_from_request, consume_business_api_request

        allowed, wait = consume_business_api_request(
            username=user.get_username(),
            client_ip=client_ip_from_request(request),
        )
        self._allowed, self._wait = allowed, wait
        return allowed

    def wait(self):
        return self._wait or None


def consume_scan_quota(*, username: str, client_ip: str) -> tuple[bool, int]:
    """扫码查询额度，单独计数。

    扫码是申请页的高频动作，和令牌接口共用计数会互相挤占；同时它又是
    枚举资产台账的入口，必须有自己的上限。
    """

    limit = max(1, int(getattr(settings, 'SCAN_RATE_LIMIT_REQUESTS', 120)))
    window_seconds = max(1, int(getattr(settings, 'SCAN_RATE_LIMIT_WINDOW_SECONDS', 300)))
    now = timezone.now()
    keys = [(api_ip_key(f'scan:{client_ip}'), limit)]
    account_key = api_account_key(f'scan:{username}' if username else '')
    if account_key:
        keys.append((account_key, limit))
    with transaction.atomic():
        waits = []
        allowed = True
        for key, key_limit in keys:
            current_allowed, wait = _consume_one(key, key_limit, now, window_seconds)
            allowed = allowed and current_allowed
            waits.append(wait)
        return allowed, max(waits)
