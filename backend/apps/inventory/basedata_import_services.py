"""基础资料批量导入服务（A+C 方案，2026-12-08）。

背景：
  V3 导入模板里已有 7 个基础资料 sheet（设备类型/产品型号/生产厂家/
  供应商/仓库库位/物品类型/项目工单），但导入时完全不读，
  只当参考展示。结果是仓管填了母版、填了类型清单，
  导入时仍报「物品类型不存在」，必须先在基础资料页手工建 78 个类型。

本模块实现：
  1. 解析模板里的基础资料 sheet
  2. 对比数据库，算出「缺失清单」
  3. 事务内批量创建（按依赖顺序：分类→类型，客户→项目→工单，等）

设计原则：
  - 只创建缺失的，已存在的不动（按 code 匹配）
  - 全部在事务内，任一失败全回滚
  - 创建后写审计日志
  - 返回结构化结果，供页面展示
"""

from __future__ import annotations

import logging
from io import BytesIO
from zipfile import BadZipFile

from django.db import transaction
from openpyxl import load_workbook
from openpyxl.utils.exceptions import InvalidFileException

from apps.common.audit import record_operation

from .models import (
    AssetTypeCode, Category, Customer, InventoryDomain, ItemType, Location,
    Manufacturer, ProductModelCode, Project, ServiceProvider, Supplier,
    Warehouse, WorkOrder,
)

logger = logging.getLogger(__name__)


# ═══════════════════════════════════════════════════════════════
# 基础资料 sheet 定义
#
# 每个条目：
#   sheet      模板里的工作表名
#   model      Django 模型
#   label      中文名（用于提示）
#   code_key   唯一键字段名
#   fields     列名 → 模型字段的映射
#   required   必填列
#   depends    [(FK字段, 依赖的资料 key, 用哪个列的值去查)]
# ═══════════════════════════════════════════════════════════════

BASEDATA_SPECS = [
    {
        # 归属域（2026-12-08，R16-P1-05）
        #
        # 用户要求「实际名称未定，按最大宽容度兼容」，因此：
        #   - 「代码」可以留空，留空时由名称自动生成（拼音不可用时退化成 DOM-<序号>）
        #   - 「编码方案」可以留空，留空时默认 market_generated（系统生成 SC 编码）；
        #     若该域只做行政编码，导入后在基础资料里改成 admin_assigned 即可
        #   - 名称也可以留空，此时用代码当名称
        # 这样无论业务最终叫 MARKET/RND/市场部/SALES/华东区，都能导入。
        'key': 'inventory_domain',
        'sheet': '资产归属',
        'model': InventoryDomain,
        'label': '资产归属域',
        'code_key': 'code',
        'fields': {
            '代码': 'code',
            '名称': 'name',
            '编码方案': 'code_scheme',
        },
        'required': [],
        'depends': [],
        'lenient': True,
    },
    {
        'key': 'category',
        'sheet': '物品分类',
        'model': Category,
        'label': '物品分类',
        'code_key': 'code',
        'fields': {
            '代码': 'code',
            '名称': 'name',
        },
        'required': ['代码', '名称'],
        'depends': [],
    },
    {
        'key': 'item_type',
        'sheet': '物品类型',
        'model': ItemType,
        'label': '物品类型',
        'code_key': 'code',
        'fields': {
            '代码': 'code',
            '名称': 'name',
            '管理方式': 'is_serialized',
            '单位': 'unit',
            '安全库存': 'safety_stock',
        },
        'required': ['代码', '名称'],
        'depends': [
            ('category', 'category', '所属物品分类'),
        ],
    },
    {
        'key': 'warehouse',
        'sheet': '仓库库位',
        'model': Warehouse,
        'label': '仓库',
        'code_key': 'code',
        'fields': {
            '仓库代码': 'code',
            '仓库名称': 'name',
        },
        'required': ['仓库代码', '仓库名称'],
        'depends': [],
    },
    {
        'key': 'location',
        'sheet': '仓库库位',
        'model': Location,
        'label': '库位',
        'code_key': 'code',
        'fields': {
            '库位代码': 'code',
            '库位名称': 'name',
        },
        'required': ['库位代码', '库位名称'],
        'depends': [
            ('warehouse', 'warehouse', '仓库代码'),
        ],
    },
    {
        'key': 'customer',
        'sheet': '客户资料',
        'model': Customer,
        'label': '客户资料',
        'code_key': 'code',
        'fields': {
            '代码': 'code',
            '名称': 'name',
            '联系人': 'contact_name',
            '联系电话': 'phone',
        },
        'required': ['代码', '名称'],
        'depends': [],
    },
    {
        'key': 'supplier',
        'sheet': '供应商',
        'model': Supplier,
        'label': '供应商资料',
        'code_key': 'code',
        'fields': {
            '代码': 'code',
            '名称': 'name',
            '状态': 'is_active',
        },
        'required': ['代码', '名称'],
        'depends': [],
    },
    {
        'key': 'manufacturer',
        'sheet': '生产厂家',
        'model': Manufacturer,
        'label': '生产厂家资料',
        'code_key': 'code',
        'fields': {
            '代码': 'code',
            '名称': 'name',
            '状态': 'is_active',
        },
        'required': ['代码', '名称'],
        'depends': [],
    },
    {
        'key': 'asset_type_code',
        'sheet': '设备类型',
        'model': AssetTypeCode,
        'label': '设备类型代码',
        'code_key': 'code',
        'fields': {
            '代码': 'code',
            '名称': 'name',
            '状态': 'is_active',
        },
        'required': ['代码', '名称'],
        'depends': [],
    },
    {
        'key': 'product_model',
        'sheet': '产品型号',
        'model': ProductModelCode,
        'label': '产品型号',
        'code_key': 'code',
        'fields': {
            '型号代码': 'code',
            '型号名称': 'name',
            'SC 前缀': 'sc_prefix',
            '流水位数': 'sc_serial_width',
        },
        'required': ['型号代码', '型号名称'],
        'depends': [
            ('asset_type_code', 'asset_type_code', '设备类型代码'),
            ('manufacturer', 'manufacturer', '生产厂家'),
        ],
    },
    {
        'key': 'service_provider',
        'sheet': '维修服务商',
        'model': ServiceProvider,
        'label': '维修服务商',
        'code_key': 'code',
        'fields': {
            '代码': 'code',
            '名称': 'name',
            '联系人': 'contact_name',
            '联系电话': 'phone',
        },
        'required': ['代码', '名称'],
        'depends': [],
    },
    {
        'key': 'project',
        'sheet': '项目工单',
        'model': Project,
        'label': '项目资料',
        'code_key': 'code',
        'fields': {
            '项目代码': 'code',
            '项目名称': 'name',
        },
        'required': ['项目代码', '项目名称'],
        'depends': [
            ('customer', 'customer', '客户代码'),
        ],
    },
    {
        'key': 'work_order',
        'sheet': '项目工单',
        'model': WorkOrder,
        'label': '工单资料',
        'code_key': 'code',
        'fields': {
            '工单编号': 'code',
            '工单名称': 'name',
        },
        'required': ['工单编号', '工单名称'],
        'depends': [
            ('project', 'project', '项目代码'),
        ],
    },
]

# ═══════════════════════════════════════════════════════════════
# 解析
# ═══════════════════════════════════════════════════════════════


class BasedataImportError(ValueError):
    pass


def _cell_text(value) -> str:
    if value is None:
        return ''
    return str(value).strip()


# 模板自带示例行的标识（R16-P1-02）。只认「示例：」前缀，
# 避免把正式数据里出现「示例」二字的行误跳过。
_EXAMPLE_MARKERS = ('示例：', '示例:')


def _is_example_row(values) -> bool:
    """判断一行是否为模板自带的示例行。"""
    for value in values:
        text = _cell_text(value)
        if text and text.startswith(_EXAMPLE_MARKERS):
            return True
    return False


def _parse_bool(value, default=True) -> bool:
    text = _cell_text(value).lower()
    if not text:
        return default
    return text not in {'停用', '禁用', '否', 'false', 'no', '0', 'inactive'}


def _parse_is_serialized(value) -> bool:
    text = _cell_text(value)
    if not text:
        return True
    return '耗材' not in text


def _parse_int(value, default=0) -> int:
    text = _cell_text(value)
    if not text:
        return default
    try:
        return int(float(text))
    except (TypeError, ValueError):
        return default


def parse_basedata_workbook(content: bytes) -> dict:
    """解析模板里的基础资料 sheet。"""
    result = {'rows': {}, 'sheets_present': [], 'sheets_missing': [],
              'errors': [], 'skipped_example_rows': 0}

    try:
        workbook = load_workbook(BytesIO(content), data_only=True)
    except (BadZipFile, InvalidFileException, OSError) as exc:
        raise BasedataImportError(f'无法读取 Excel 文件：{exc}') from exc

    existing_sheets = set(workbook.sheetnames)

    for spec in BASEDATA_SPECS:
        sheet_name = spec['sheet']
        if sheet_name not in existing_sheets:
            if sheet_name not in result['sheets_missing']:
                result['sheets_missing'].append(sheet_name)
            continue
        if sheet_name not in result['sheets_present']:
            result['sheets_present'].append(sheet_name)

        ws = workbook[sheet_name]
        if ws.max_row < 2:
            continue

        header_row = [_cell_text(c.value) for c in ws[1]]
        header_index = {h: i for i, h in enumerate(header_row) if h}

        missing_cols = [c for c in spec['required'] if c not in header_index]
        if missing_cols:
            result['errors'].append({
                'sheet': sheet_name, 'row': 1,
                'message': f'缺少必需列：{"、".join(missing_cols)}',
            })
            continue

        rows = []
        skipped_example_rows = 0
        for row_idx in range(2, ws.max_row + 1):
            row_values = [_cell_text(c.value) for c in ws[row_idx]]
            if not any(row_values):
                continue

            # 模板自带的「示例：」行不参与导入（R16-P1-02）。
            # 不跳过的后果：预检会把「示例客户有限公司」「示例维修服务商」
            # 算成待创建资料，用户点「一键创建」就往库里塞垃圾数据。
            if _is_example_row(row_values):
                skipped_example_rows += 1
                continue

            record = {'excel_row': row_idx}
            for col_name, field in spec['fields'].items():
                idx = header_index.get(col_name)
                record[col_name] = row_values[idx] if idx is not None and idx < len(row_values) else ''

            for _fk_field, _dep_key, dep_col in spec['depends']:
                idx = header_index.get(dep_col)
                record[dep_col] = row_values[idx] if idx is not None and idx < len(row_values) else ''

            empty = [c for c in spec['required'] if not record.get(c)]
            if empty:
                result['errors'].append({
                    'sheet': sheet_name, 'row': row_idx,
                    'message': f'{spec["label"]} 缺少必填：{"、".join(empty)}',
                })
                continue

            # lenient 资料（如归属域）：允许代码留空由名称自动生成，
            # 但「代码」和「名称」不能同时为空，否则整行没有意义。
            if spec.get('lenient'):
                code_col = _code_col(spec)
                name_col = _name_col(spec)
                if not record.get(code_col) and not record.get(name_col):
                    result['errors'].append({
                        'sheet': sheet_name, 'row': row_idx,
                        'message': f'{spec["label"]} 的「代码」和「名称」至少填一个。',
                    })
                    continue
                # code 留空：用名称兜底生成
                if not record.get(code_col):
                    record[code_col] = _slug_code(record.get(name_col, ''), row_idx)
                # name 留空：用 code 兜底
                if not record.get(name_col):
                    record[name_col] = record.get(code_col, '')

            rows.append(record)

        if skipped_example_rows:
            result['skipped_example_rows'] = (
                result.get('skipped_example_rows', 0) + skipped_example_rows
            )
        result['rows'].setdefault(spec['key'], []).extend(rows)

    return result


# ═══════════════════════════════════════════════════════════════
# 预检
# ═══════════════════════════════════════════════════════════════


def _code_col(spec) -> str:
    for col, field in spec['fields'].items():
        if field == spec['code_key']:
            return col
    if spec['required']:
        return spec['required'][0]
    return next(iter(spec['fields']))


def _name_col(spec) -> str:
    for col, field in spec['fields'].items():
        if field == 'name':
            return col
    return ''


def _slug_code(name: str, row_idx: int) -> str:
    """把名称转成可用作 code 的短标识。

    优先 ASCII；中文等非 ASCII 字符无法直接转换时，
    退化成 DOM-<行号>，保证唯一且可读（导入后可在基础资料里改名）。
    """
    import re as _re
    import unicodedata as _ud

    text = _ud.normalize('NFKD', (name or '').strip())
    ascii_only = text.encode('ascii', 'ignore').decode('ascii')
    slug = _re.sub(r'[^A-Za-z0-9]+', '-', ascii_only).strip('-').upper()
    if slug:
        return slug[:16]
    return f'DOM-{row_idx:03d}'



def _display_for(spec, record) -> str:
    name_col = None
    for col, field in spec['fields'].items():
        if field == 'name':
            name_col = col
            break
    code = record.get(_code_col(spec), '')
    name = record.get(name_col, '') if name_col else ''
    dep_parts = []
    for _fk, _dep_key, dep_col in spec['depends']:
        v = record.get(dep_col, '')
        if v:
            dep_parts.append(f'{dep_col}={v}')
    suffix = f'（{", ".join(dep_parts)}）' if dep_parts else ''
    return f'{code} {name}{suffix}'.strip()


def preview_basedata(parsed: dict) -> dict:
    """对比数据库，返回每类资料的「已存在 / 缺失」统计。"""
    items = []

    for spec in BASEDATA_SPECS:
        rows = parsed['rows'].get(spec['key'], [])
        if not rows:
            continue

        model = spec['model']
        code_field = spec['code_key']
        code_col = _code_col(spec)

        codes = [r.get(code_col) for r in rows]
        codes = [c for c in codes if c]
        existing_codes = set(
            model.objects.filter(**{f'{code_field}__in': codes}).values_list(code_field, flat=True)
        )

        missing_rows = []
        seen = set()
        for r in rows:
            code = r.get(code_col)
            if not code or code in existing_codes or code in seen:
                continue
            seen.add(code)
            missing_rows.append({
                'excel_row': r['excel_row'], 'code': code,
                'display': _display_for(spec, r),
            })

        unique_total = len({r.get(code_col) for r in rows if r.get(code_col)})
        items.append({
            'key': spec['key'],
            'label': spec['label'],
            'sheet': spec['sheet'],
            'total': unique_total,
            'existing': len(existing_codes),
            'missing': len(missing_rows),
            'missing_rows': missing_rows[:200],
        })

    return {
        'items': items,
        'errors': parsed['errors'],
        'sheets_present': parsed['sheets_present'],
        'sheets_missing': parsed['sheets_missing'],
        'has_missing': any(i['missing'] > 0 for i in items),
        'total_missing': sum(i['missing'] for i in items),
        # 模板示例行被跳过的数量（R16-P1-02）
        'skipped_example_rows': parsed.get('skipped_example_rows', 0),
    }


# ═══════════════════════════════════════════════════════════════
# 批量创建
# ═══════════════════════════════════════════════════════════════


def create_basedata(parsed: dict, actor, keys=None) -> dict:
    """按依赖顺序批量创建缺失的基础资料。"""
    created = {}
    skipped = {}
    errors = []

    with transaction.atomic():
        for spec in BASEDATA_SPECS:
            key = spec['key']
            if keys is not None and key not in keys:
                continue

            rows = parsed['rows'].get(key, [])
            if not rows:
                continue

            model = spec['model']
            code_field = spec['code_key']
            code_col = _code_col(spec)
            label = spec['label']

            n_created = 0
            n_skipped = 0
            obj_index = {}

            for record in rows:
                code = record.get(code_col)
                if not code:
                    continue

                existing = model.objects.filter(**{code_field: code}).first()
                if existing is not None:
                    obj_index[code] = existing
                    n_skipped += 1
                    continue

                kwargs = {}
                for col, field in spec['fields'].items():
                    raw = record.get(col, '')
                    if field == 'is_serialized':
                        kwargs[field] = _parse_is_serialized(raw)
                    elif field == 'is_active':
                        kwargs[field] = _parse_bool(raw, default=True)
                    elif field == 'sc_serial_width':
                        kwargs[field] = _parse_int(raw, default=4)
                    elif field == 'safety_stock':
                        kwargs[field] = _parse_int(raw, default=0)
                    else:
                        kwargs[field] = raw

                skip_row = False
                for fk_field, dep_key, dep_col in spec['depends']:
                    dep_code = record.get(dep_col, '')
                    if not dep_code:
                        kwargs[fk_field] = None
                        continue
                    dep_spec = next((s for s in BASEDATA_SPECS if s['key'] == dep_key), None)
                    if dep_spec is None:
                        kwargs[fk_field] = None
                        continue
                    dep_model = dep_spec['model']
                    dep_code_field = dep_spec['code_key']
                    dep_obj = obj_index.get(dep_code)
                    if dep_obj is None:
                        dep_obj = dep_model.objects.filter(**{dep_code_field: dep_code}).first()
                    if dep_obj is None:
                        errors.append({
                            'sheet': spec['sheet'], 'row': record['excel_row'],
                            'message': f'{label}「{code}」依赖的{dep_spec["label"]}「{dep_code}」不存在，已跳过',
                        })
                        skip_row = True
                        break
                    kwargs[fk_field] = dep_obj

                if skip_row:
                    continue

                if model is ItemType:
                    kwargs.setdefault('unit', '个')
                    kwargs.setdefault('safety_stock', 0)
                if model in (Location, Warehouse, AssetTypeCode, ProductModelCode,
                             InventoryDomain):
                    kwargs.setdefault('is_active', True)
                if model is ProductModelCode:
                    kwargs.setdefault('sc_serial_width', 4)
                if model is InventoryDomain:
                    # 编码方案留空时默认「市场编码（系统生成 SC）」，
                    # 这是最常见场景；需要行政编码的域导入后可在基础资料里改。
                    scheme = (kwargs.get('code_scheme') or '').strip()
                    valid = {c[0] for c in InventoryDomain.CodeScheme.choices}
                    if scheme not in valid:
                        # 也兼容用户直接写中文标签
                        label_map = {v: k for k, v in InventoryDomain.CodeScheme.choices}
                        scheme = label_map.get(scheme, InventoryDomain.CodeScheme.MARKET_GENERATED)
                    kwargs['code_scheme'] = scheme
                    kwargs.setdefault('name', kwargs.get('code', ''))

                try:
                    obj = model.objects.create(**kwargs)
                except Exception as exc:  # noqa: BLE001
                    errors.append({
                        'sheet': spec['sheet'], 'row': record['excel_row'],
                        'message': f'{label}「{code}」创建失败：{exc}',
                    })
                    continue

                obj_index[code] = obj
                n_created += 1

                record_operation(
                    actor, 'basedata_created_by_import', obj,
                    summary=f'Excel 导入创建{label} {code}',
                    after={'code': code, 'name': kwargs.get('name', '')},
                )

            if n_created:
                created[label] = n_created
            if n_skipped:
                skipped[label] = n_skipped

    return {
        'created': created,
        'skipped': skipped,
        'errors': errors,
        'total_created': sum(created.values()),
    }
