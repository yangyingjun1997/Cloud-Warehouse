"""安全事件审计，禁止记录明文账号、IP、密码或令牌。"""

from __future__ import annotations

from .auth_throttle import _digest
from .models import SecurityAuditEvent


def record_login_event(*, event_type: str, username: str, client_ip: str, metadata=None):
    return SecurityAuditEvent.objects.create(
        event_type=event_type,
        subject_hash=_digest(username) if username else '',
        ip_hash=_digest(client_ip or 'unknown'),
        metadata=metadata or {},
    )


def record_permission_denied(*, username: str, client_ip: str, path: str,
                             reason: str = '', metadata=None):
    """记录一次权限拒绝（R17-P3-12）。

    背景：此前 role_required 拒绝时只发 messages + redirect，不写任何痕迹。
    批量探测（枚举 URL、试权限）在系统里完全查不到。

    去噪：同一用户对同一路径的拒绝，1 小时内只记一次 ——
    正常用户误点一次不需要刷屏，但持续探测会留下时间线。

    metadata 里存 path 与 reason（不含敏感信息）。
    """
    from datetime import timedelta

    from django.utils import timezone

    subject = _digest(username) if username else ''
    ip_hash = _digest(client_ip or 'unknown')
    one_hour_ago = timezone.now() - timedelta(hours=1)

    # 去噪：同一 subject + path 在 1 小时内已有记录则跳过
    recent = SecurityAuditEvent.objects.filter(
        event_type='permission_denied',
        subject_hash=subject,
        ip_hash=ip_hash,
        created_at__gte=one_hour_ago,
    )
    for event in recent.only('metadata'):
        if (event.metadata or {}).get('path') == path:
            return None

    payload = {'path': path, 'reason': reason}
    if metadata:
        payload.update(metadata)
    return SecurityAuditEvent.objects.create(
        event_type='permission_denied',
        subject_hash=subject,
        ip_hash=ip_hash,
        metadata=payload,
    )
