from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from uuid import UUID

from django.db.models import Model

from .models import OperationAuditLog


def _json_value(value):
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, (date, datetime, Decimal, UUID)):
        return str(value)
    if isinstance(value, Model):
        return {'id': str(value.pk), 'label': str(value)}
    if isinstance(value, dict):
        return {str(key): _json_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_json_value(item) for item in value]
    return str(value)


def form_change_data(form) -> tuple[dict, dict]:
    before, after = {}, {}
    excluded_fields = set(getattr(form, 'audit_excluded_fields', ()))
    for field_name in form.changed_data:
        if field_name in excluded_fields:
            continue
        before[field_name] = _json_value(form.initial.get(field_name))
        after[field_name] = _json_value(form.cleaned_data.get(field_name))
    return before, after


def record_operation(actor, action: str, target, *, summary: str = '', before=None, after=None):
    real_actor = actor if getattr(actor, 'is_authenticated', False) else None
    # 冗余保存操作人身份：账号被删除后审计行仍然可读（actor 会变成 NULL）。
    username = ''
    display_name = ''
    if real_actor is not None:
        username = (real_actor.get_username() or '')[:150]
        try:
            display_name = (real_actor.get_full_name() or '').strip()[:150]
        except AttributeError:
            display_name = ''
    # R17-P3-11：自动附带请求来源（IP / UA）。
    # 通过中间件写入的 thread-local 读取，无需改 100+ 个调用点。
    # 无请求上下文时（管理命令、测试）留空，不报错。
    from .audit_context import get_client_ip, get_user_agent
    client_ip = get_client_ip()
    # R24-P2-01：get_client_ip 沿用限流入口的 128 字符上限，审计列宽以模型为准；
    # 写出前按列宽截断超长的受信代理 IP，避免 PostgreSQL 上整笔业务因审计写入失败回滚。
    ip_max_length = OperationAuditLog._meta.get_field('ip_address').max_length
    client_ip = (client_ip or '')[:ip_max_length]
    user_agent = get_user_agent()
    return OperationAuditLog.objects.create(
        actor=real_actor,
        actor_username=username,
        actor_display_name=display_name,
        action=action,
        target_model=target._meta.label_lower,
        target_id=target.pk,
        summary=summary,
        before_data=_json_value(before or {}),
        after_data=_json_value(after or {}),
        ip_address=client_ip,
        user_agent=user_agent,
    )
