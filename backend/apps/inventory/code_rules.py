"""可配置的资产编码与二维码规则。

组织可以通过环境变量调整编号前缀、流水位数、允许的外码前缀和二维码协议。
所有入口（页面维护、批量导入、标签、检索）都必须从这里读取同一套规则，
不要在业务代码里再写死前缀或协议名。
"""
from __future__ import annotations

import re

from django.conf import settings


DEFAULT_SYSTEM_PREFIX = 'AST'
DEFAULT_SYSTEM_WIDTH = 8
DEFAULT_QR_PREFIX = 'WMS2'
DEFAULT_QR_OBJECT_TYPE = 'A'
DEFAULT_ASSET_CODE_PREFIXES = ('SC-', 'DZSB-', 'ZSB-', 'QTZC-')
DEFAULT_ADMIN_CODE_PREFIXES = ('DZSB-', 'ZSB-', 'QTZC-')
DEFAULT_SN_PLACEHOLDERS = {'无', '未知', '-', '--', '暂无', '无SN', 'N/A', 'NA', 'NONE', 'NULL'}


def _normalize_prefixes(value) -> tuple[str, ...]:
    if isinstance(value, str):
        items = value.replace(';', ',').split(',')
    else:
        items = value or ()
    result = []
    for item in items:
        prefix = str(item).strip().upper()
        if not prefix:
            continue
        if not prefix.endswith('-'):
            prefix += '-'
        if prefix not in result:
            result.append(prefix)
    return tuple(result)


def system_prefix() -> str:
    return (getattr(settings, 'ASSET_SYSTEM_PREFIX', DEFAULT_SYSTEM_PREFIX) or DEFAULT_SYSTEM_PREFIX).strip().upper()


def system_width() -> int:
    try:
        value = int(getattr(settings, 'ASSET_SYSTEM_WIDTH', DEFAULT_SYSTEM_WIDTH))
    except (TypeError, ValueError):
        value = DEFAULT_SYSTEM_WIDTH
    return max(value, 1)


def system_code_pattern() -> re.Pattern:
    return re.compile(rf'^{re.escape(system_prefix())}-\d{{{system_width()},}}$')


def system_code_example() -> str:
    return f'{system_prefix()}-{"0" * (system_width() - 1)}1'


def is_valid_system_code(value: str | None) -> bool:
    return bool(system_code_pattern().fullmatch((value or '').strip().upper()))


def qr_prefix() -> str:
    return (getattr(settings, 'ASSET_QR_PREFIX', DEFAULT_QR_PREFIX) or DEFAULT_QR_PREFIX).strip().upper()


def qr_object_type() -> str:
    return (getattr(settings, 'ASSET_QR_OBJECT_TYPE', DEFAULT_QR_OBJECT_TYPE) or DEFAULT_QR_OBJECT_TYPE).strip().upper()


def build_qr_value(code: str) -> str:
    return f'{qr_prefix()}:{qr_object_type()}:{(code or "").strip().upper()}'


def qr_pattern() -> re.Pattern:
    return re.compile(
        rf'^{re.escape(qr_prefix())}:(?P<object_type>[A-Z]):(?P<code>[A-Z0-9-]+)$'
    )


def asset_code_prefixes() -> tuple[str, ...]:
    value = getattr(settings, 'ASSET_CODE_PREFIXES', None)
    if value is None:
        value = DEFAULT_ASSET_CODE_PREFIXES
    return _normalize_prefixes(value) or DEFAULT_ASSET_CODE_PREFIXES


def admin_code_prefixes() -> tuple[str, ...]:
    value = getattr(settings, 'ASSET_ADMIN_CODE_PREFIXES', None)
    if value is None:
        value = DEFAULT_ADMIN_CODE_PREFIXES
    prefixes = _normalize_prefixes(value)
    allowed = asset_code_prefixes()
    return tuple(prefix for prefix in prefixes if prefix in allowed)


def asset_code_pattern() -> re.Pattern:
    prefix_body = '|'.join(re.escape(prefix.rstrip('-')) for prefix in asset_code_prefixes())
    return re.compile(rf'(?:{prefix_body})-[A-Z0-9]+(?:-[A-Z0-9]+)*')


def is_valid_asset_code(value: str | None) -> bool:
    normalized = (value or '').strip().upper()
    return bool(normalized and asset_code_pattern().fullmatch(normalized))


def is_valid_admin_code(value: str | None) -> bool:
    normalized = (value or '').strip().upper()
    prefixes = admin_code_prefixes()
    return bool(
        normalized
        and prefixes
        and normalized.startswith(prefixes)
        and asset_code_pattern().fullmatch(normalized)
    )


def asset_code_prefix_hint() -> str:
    return '、'.join(asset_code_prefixes())


def admin_code_prefix_hint() -> str:
    return '、'.join(admin_code_prefixes())


def asset_code_error() -> str:
    return f'资产编码必须以 {asset_code_prefix_hint()} 开头，且只能包含大写字母、数字和连字符。'


def admin_code_error() -> str:
    return f'行政/外部编码必须以 {admin_code_prefix_hint()} 开头。'


def issuer_label() -> str:
    return (getattr(settings, 'ASSET_IDENTIFIER_ISSUER', '') or '资产管理系统').strip()[:120]


def sn_placeholders() -> set[str]:
    value = getattr(settings, 'ASSET_SN_PLACEHOLDERS', None)
    if value is None:
        return set(DEFAULT_SN_PLACEHOLDERS)
    if isinstance(value, str):
        items = value.split(',')
    else:
        items = value
    return {str(item).strip().upper() for item in items if str(item).strip()}
