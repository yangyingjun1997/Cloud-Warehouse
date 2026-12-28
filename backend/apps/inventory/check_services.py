from __future__ import annotations

from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from apps.common.audit import record_operation
from apps.common.permissions import can_manage_inventory, is_system_administrator
from apps.notifications.models import Notification
from apps.workflow.models import InventoryReservation

from .models import (
    Asset,
    AssetIdentifier,
    InventoryCheckAdjustment,
    InventoryCheckLine,
    InventoryCheckScan,
    InventoryCheckTask,
    Location,
    StockItem,
    Warehouse,
)
from .state_services import TERMINAL_ASSET_STATUSES

User = get_user_model()

COUNTABLE_ASSET_STATUSES = {
    Asset.Status.IN_STOCK,
    Asset.Status.MAINTENANCE,
    Asset.Status.REPAIRING,
    Asset.Status.DAMAGED,
}


class InventoryCheckError(Exception):
    pass


def _require_admin(user):
    if not is_system_administrator(user):
        raise InventoryCheckError('只有系统管理员可以创建、复核或取消盘点任务。')


def _require_counter(user):
    if not can_manage_inventory(user):
        raise InventoryCheckError('当前账号没有盘点录入权限。')


def _validate_scope(warehouse, location):
    if location and location.warehouse_id != warehouse.id:
        raise InventoryCheckError('盘点库位不属于选择的仓库。')


def _scope_filter(warehouse_id, location_id):
    query = Q(warehouse_id=warehouse_id)
    if location_id:
        query &= Q(location_id=location_id)
    return query


def _notify(users, title, content, level='info', task=None):
    recipients = [user for user in users if user and user.is_active]
    if not recipients:
        return
    Notification.objects.bulk_create([
        Notification(
            recipient=user,
            title=title,
            content=content,
            level=level,
            related_model='InventoryCheckTask',
            related_object_id=str(task.id) if task else '',
        )
        for user in recipients
    ])


def _administrators():
    return User.objects.filter(
        Q(is_superuser=True) | Q(groups__name='warehouse_admin'),
        is_active=True,
    ).distinct()


def _line_result(line, counted_quantity):
    if line.asset_id:
        if counted_quantity < 1:
            return InventoryCheckLine.Result.SHORTAGE
        if line.expected_status and line.asset.status != line.expected_status:
            return InventoryCheckLine.Result.STATUS_MISMATCH
        if line.expected_location_id and (
            line.observed_warehouse_id != line.expected_warehouse_id
            or line.observed_location_id != line.expected_location_id
        ):
            return InventoryCheckLine.Result.LOCATION_MISMATCH
        if line.observed_warehouse_id and line.observed_warehouse_id != line.expected_warehouse_id:
            return InventoryCheckLine.Result.LOCATION_MISMATCH
        return InventoryCheckLine.Result.MATCHED
    if counted_quantity < line.expected_quantity:
        return InventoryCheckLine.Result.SHORTAGE
    if counted_quantity > line.expected_quantity:
        return InventoryCheckLine.Result.SURPLUS
    if line.expected_location_id and (
        line.observed_warehouse_id != line.expected_warehouse_id
        or line.observed_location_id != line.expected_location_id
    ):
        return InventoryCheckLine.Result.LOCATION_MISMATCH
    if line.observed_warehouse_id and line.observed_warehouse_id != line.expected_warehouse_id:
        return InventoryCheckLine.Result.LOCATION_MISMATCH
    return InventoryCheckLine.Result.MATCHED


@transaction.atomic
def create_check_task(*, actor, name, warehouse_id, location_id=None, note=''):
    _require_admin(actor)
    warehouse = Warehouse.objects.filter(pk=warehouse_id, is_active=True).first()
    location = Location.objects.filter(pk=location_id).first() if location_id else None
    if not warehouse:
        raise InventoryCheckError('请选择有效的盘点仓库。')
    _validate_scope(warehouse, location)
    if not name.strip():
        raise InventoryCheckError('请填写盘点任务名称。')

    task = InventoryCheckTask.objects.create(
        name=name.strip(), warehouse=warehouse, location=location,
        note=note.strip(), created_by=actor,
    )
    asset_query = Asset.objects.select_related('item_type', 'warehouse', 'location').filter(
        _scope_filter(warehouse.id, location.id if location else None),
        status__in=COUNTABLE_ASSET_STATUSES,
    )
    InventoryCheckLine.objects.bulk_create([
        InventoryCheckLine(
            task=task,
            item_type=asset.item_type,
            asset=asset,
            expected_quantity=1,
            counted_quantity=None,
            # R17-P1-03：待行政赋码的资产 asset_code 为 None，
            # 而 InventoryCheckLine.expected_asset_code 是 NOT NULL，
            # 直接传 None 会 IntegrityError（视图只捕 InventoryCheckError → 500）。
            expected_asset_code=asset.asset_code or '',
            expected_serial_number=asset.serial_number,
            expected_status=asset.status,
            expected_warehouse=asset.warehouse,
            expected_location=asset.location,
        )
        for asset in asset_query
    ])
    stock_query = StockItem.objects.select_related('item_type', 'warehouse', 'location').filter(
        _scope_filter(warehouse.id, location.id if location else None),
    )
    InventoryCheckLine.objects.bulk_create([
        InventoryCheckLine(
            task=task,
            item_type=stock.item_type,
            stock_item=stock,
            expected_quantity=stock.quantity,
            counted_quantity=None,
            expected_warehouse=stock.warehouse,
            expected_location=stock.location,
        )
        for stock in stock_query
    ])
    record_operation(actor, 'inventory_check_created', task, summary=f'创建盘点任务 {task.check_no}', after={
        'warehouse': warehouse.name,
        'location': location.code if location else '',
        'line_count': task.lines.count(),
    })
    return task


@transaction.atomic
def start_check_task(task, actor):
    _require_counter(actor)
    task = InventoryCheckTask.objects.select_for_update().get(pk=task.pk)
    if task.status != InventoryCheckTask.Status.DRAFT:
        raise InventoryCheckError('只有草稿状态的盘点任务可以开始。')
    task.status = InventoryCheckTask.Status.IN_PROGRESS
    task.started_by = actor
    task.started_at = timezone.now()
    task.save(update_fields=['status', 'started_by', 'started_at', 'updated_at'])
    record_operation(actor, 'inventory_check_started', task, summary=f'开始盘点任务 {task.check_no}')
    return task


def _resolve_asset(value):
    # 必须走 normalize_scan_value：盘点现场常用中文输入法，冒号会变全角
    # （`WMS2：A：AST-00000238`），扫码枪偶尔带尾随换行；直接 strip().upper()
    # 会让这些「肉眼看起来一样」的输入查不到资产，用户误以为资产不存在。
    from .search import normalize_scan_value

    normalized = normalize_scan_value(value)
    if not normalized:
        return None
    asset_ids = set(AssetIdentifier.objects.filter(
        normalized_value__iexact=normalized,
    ).values_list('asset_id', flat=True))
    asset_ids.update(Asset.objects.filter(
        Q(system_asset_no__iexact=normalized)
        | Q(asset_code__iexact=normalized)
        | Q(qr_value__iexact=normalized)
        | Q(serial_number__iexact=normalized)
        | Q(manufacturer_barcode__iexact=normalized)
    ).values_list('id', flat=True))
    if len(asset_ids) > 1:
        raise InventoryCheckError('该标识匹配到多件资产，请改用系统永久编号或主资产编码。')
    if not asset_ids:
        return None
    return Asset.objects.select_related('item_type', 'warehouse', 'location').get(pk=asset_ids.pop())


def _resolve_stock(value):
    """按编码优先、名称次之解析耗材。

    原实现用 `Q(code) | Q(name)` 后直接 `.first()`：一旦某个耗材的**名称**
    恰好等于另一个耗材的**编码**，就会静默返回错误的那个，盘点数量记到别的物料上。
    这里改为编码精确命中优先；名称命中时若有多条，明确报错而不是猜一个。
    """
    from .search import normalize_scan_value

    normalized = normalize_scan_value(value)
    if not normalized:
        return None
    queryset = StockItem.objects.select_related('item_type', 'warehouse', 'location')

    # 1) 编码精确匹配优先——编码是唯一业务标识，不参与歧义判断
    by_code = list(queryset.filter(code__iexact=normalized)[:2])
    if len(by_code) == 1:
        return by_code[0]
    if len(by_code) > 1:
        raise InventoryCheckError('该编码匹配到多条耗材记录，请先在基础资料中修正重复编码。')

    # 2) 退回到名称精确匹配；多条时必须让用户改用编码
    by_name = list(queryset.filter(name__iexact=normalized)[:2])
    if len(by_name) == 1:
        return by_name[0]
    if len(by_name) > 1:
        raise InventoryCheckError('该名称匹配到多条耗材，请改用耗材编码录入。')
    return None


@transaction.atomic
def scan_check_value(task, actor, value, quantity=1, note=''):
    _require_counter(actor)
    task = InventoryCheckTask.objects.select_for_update().get(pk=task.pk)
    from .search import normalize_scan_value

    value = normalize_scan_value(value)
    if task.status != InventoryCheckTask.Status.IN_PROGRESS:
        raise InventoryCheckError('只有盘点中的任务可以扫码或录入编码。')
    if not value:
        raise InventoryCheckError('请输入资产编码、原厂 SN、二维码内容或物料编码。')
    if quantity < 1:
        raise InventoryCheckError('实盘数量必须大于 0。')

    asset = _resolve_asset(value)
    stock_item = None if asset else _resolve_stock(value)
    line = None
    result = InventoryCheckScan.Result.NOT_FOUND
    observed_warehouse = getattr(asset, 'warehouse', None) or getattr(stock_item, 'warehouse', None)
    observed_location = getattr(asset, 'location', None) or getattr(stock_item, 'location', None)

    if asset:
        line = (
            task.lines.select_for_update(of=('self',))
            .order_by('pk')
            .filter(asset=asset)
            .first()
        )
        in_scope = asset.status in COUNTABLE_ASSET_STATUSES and asset.warehouse_id == task.warehouse_id and (
            not task.location_id or asset.location_id == task.location_id
        )
        if line and line.counted_quantity is not None:
            result = InventoryCheckScan.Result.DUPLICATE
        elif line:
            line.counted_quantity = 1
            line.observed_warehouse = asset.warehouse
            line.observed_location = asset.location
            line.result = _line_result(line, 1)
            line.counted_by, line.counted_at = actor, timezone.now()
            line.save(update_fields=[
                'counted_quantity', 'observed_warehouse', 'observed_location',
                'result', 'counted_by', 'counted_at', 'updated_at',
            ])
            result = InventoryCheckScan.Result.RESOLVED
        elif in_scope:
            line = InventoryCheckLine.objects.create(
                task=task,
                item_type=asset.item_type,
                asset=asset,
                expected_quantity=0,
                counted_quantity=1,
                expected_asset_code='',
                expected_serial_number='',
                expected_status='',
                expected_warehouse=task.warehouse,
                observed_warehouse=asset.warehouse,
                observed_location=asset.location,
                result=InventoryCheckLine.Result.SURPLUS,
                counted_by=actor,
                counted_at=timezone.now(),
            )
            result = InventoryCheckScan.Result.RESOLVED
        else:
            result = InventoryCheckScan.Result.OUT_OF_SCOPE
    elif stock_item:
        line = (
            task.lines.select_for_update(of=('self',))
            .order_by('pk')
            .filter(stock_item=stock_item)
            .first()
        )
        in_scope = stock_item.warehouse_id == task.warehouse_id and (
            not task.location_id or stock_item.location_id == task.location_id
        )
        if line and line.counted_quantity is not None:
            result = InventoryCheckScan.Result.DUPLICATE
        elif line:
            line.counted_quantity = quantity
            line.observed_warehouse = stock_item.warehouse
            line.observed_location = stock_item.location
            line.result = _line_result(line, quantity)
            line.counted_by, line.counted_at = actor, timezone.now()
            line.save(update_fields=[
                'counted_quantity', 'observed_warehouse', 'observed_location',
                'result', 'counted_by', 'counted_at', 'updated_at',
            ])
            result = InventoryCheckScan.Result.RESOLVED
        elif in_scope:
            line = InventoryCheckLine.objects.create(
                task=task,
                item_type=stock_item.item_type,
                stock_item=stock_item,
                expected_quantity=0,
                counted_quantity=quantity,
                expected_warehouse=task.warehouse,
                observed_warehouse=stock_item.warehouse,
                observed_location=stock_item.location,
                result=InventoryCheckLine.Result.SURPLUS,
                counted_by=actor,
                counted_at=timezone.now(),
            )
            result = InventoryCheckScan.Result.RESOLVED

    scan = InventoryCheckScan.objects.create(
        task=task,
        line=line,
        scanned_value=value,
        asset=asset,
        stock_item=stock_item,
        quantity=quantity,
        result=result,
        operator=actor,
        observed_warehouse=observed_warehouse,
        observed_location=observed_location,
        note=note.strip(),
    )
    record_operation(actor, 'inventory_check_scanned', task, summary=f'盘点扫描 {task.check_no}: {value}', after={
        'scan_id': str(scan.id),
        'result': result,
        'quantity': quantity,
    })
    return scan


@transaction.atomic
def correct_check_line(task, actor, line_id, quantity, note=''):
    _require_counter(actor)
    task = InventoryCheckTask.objects.select_for_update().get(pk=task.pk)
    if task.status != InventoryCheckTask.Status.IN_PROGRESS:
        raise InventoryCheckError('只有盘点中的任务可以修正盘点结果。')
    line = task.lines.select_for_update(of=('self',)).select_related(
        'asset', 'stock_item', 'expected_warehouse', 'expected_location',
    ).filter(pk=line_id).first()
    if not line:
        raise InventoryCheckError('未找到对应的盘点明细。')
    if quantity < 0:
        raise InventoryCheckError('实盘数量不能小于 0。')
    if line.asset_id and quantity not in {0, 1}:
        raise InventoryCheckError('单件资产的实盘数量只能填写 0 或 1。')
    if line.counted_quantity is not None and quantity != line.counted_quantity and not note.strip():
        raise InventoryCheckError('修改已录入的实盘数量必须填写修正原因。')

    before = {'counted_quantity': line.counted_quantity, 'result': line.result}
    if line.asset_id and quantity:
        line.observed_warehouse = line.asset.warehouse
        line.observed_location = line.asset.location
    elif line.asset_id:
        line.observed_warehouse = None
        line.observed_location = None
    elif line.stock_item_id:
        line.observed_warehouse = line.stock_item.warehouse
        line.observed_location = line.stock_item.location
    line.counted_quantity = quantity
    line.result = _line_result(line, quantity)
    line.counted_by, line.counted_at = actor, timezone.now()
    if note.strip():
        line.note = note.strip()
    line.save(update_fields=[
        'counted_quantity', 'observed_warehouse', 'observed_location', 'result',
        'counted_by', 'counted_at', 'note', 'updated_at',
    ])
    record_operation(
        actor,
        'inventory_check_line_corrected',
        line,
        summary=f'修正盘点明细 {task.check_no}',
        before=before,
        after={'counted_quantity': line.counted_quantity, 'result': line.result, 'note': line.note},
    )
    return line


@transaction.atomic
def preview_check_submit(task) -> dict:
    """提交前的盘点影响预估（R17-P2-12）。

    返回：
      {
        'total': 总行数,
        'counted': 已盘点数,
        'pending': 未盘点数,
        'pending_ratio': 未盘占比 0~1,
        'needs_confirm': 是否需要二次确认,
        'shortage_count': 已标盘亏数,
      }
    """
    total = task.lines.count()
    counted = task.lines.filter(counted_quantity__isnull=False).count()
    pending = total - counted
    shortage = task.lines.filter(result=InventoryCheckLine.Result.SHORTAGE).count()
    ratio = (pending / total) if total else 0
    return {
        'total': total,
        'counted': counted,
        'pending': pending,
        'pending_ratio': ratio,
        'needs_confirm': pending > 0 and ratio > 0.5,
        'shortage_count': shortage,
    }


def preview_check_review(task) -> dict:
    """复核前的影响预估（R17-P2-12）。

    返回将产生调整的各类数量，供页面展示「本次复核将处理 N 条」。
    R22-P2-02：状态不符（STATUS_MISMATCH）同样需要复核确认，计入 will_adjust。
    """
    from .models import InventoryCheckLine as _Line

    counts = {}
    for result in [_Line.Result.SHORTAGE, _Line.Result.SURPLUS,
                   _Line.Result.LOCATION_MISMATCH, _Line.Result.STATUS_MISMATCH]:
        counts[result] = task.lines.filter(result=result).count()
    return {
        'total_lines': task.lines.count(),
        'shortage': counts[_Line.Result.SHORTAGE],
        'surplus': counts[_Line.Result.SURPLUS],
        'location_mismatch': counts[_Line.Result.LOCATION_MISMATCH],
        'status_mismatch': counts[_Line.Result.STATUS_MISMATCH],
        'will_adjust': sum(counts.values()),
        # 2026-12-09：资产和耗材的盘亏都不再自动改数据，
        # 提示文案要把两件事都说清楚，避免用户以为「复核完就等于调完账」。
        'note': '盘亏仅记录为「账实不符」，不会改动资产状态和耗材库存；'
                '如需认定丢失或调账，请在资产台账 / 库存管理中单独操作。'
                '盘盈会按实盘数量入账。',
    }


@transaction.atomic
def submit_check_task(task, actor, allow_bulk_shortage=False):
    _require_counter(actor)
    task = InventoryCheckTask.objects.select_for_update().get(pk=task.pk)
    if task.status != InventoryCheckTask.Status.IN_PROGRESS:
        raise InventoryCheckError('只有盘点中的任务可以提交复核。')
    now = timezone.now()
    pending_lines = list(
        task.lines.select_for_update(of=('self',))
        .order_by('pk')
        .filter(counted_quantity__isnull=True)
    )
    # R17-P2-12：未盘项过多时必须显式确认。
    #
    # 旧逻辑：提交时把所有「未盘点」的行直接记成盘亏，无任何提示。
    # 盘点人只扫了 100 件就提交，其余 400 件全部变成盘亏，
    # 复核时一键确认就成了 400 件「丢失」。
    #
    # 现在：未盘比例超过一半时，要求调用方显式传 allow_bulk_shortage=True
    # （视图侧会先展示影响预估 + 二次确认，再带这个参数提交）。
    total_lines = task.lines.count()
    if pending_lines and total_lines:
        pending_ratio = len(pending_lines) / total_lines
        if pending_ratio > 0.5 and not allow_bulk_shortage:
            raise InventoryCheckError(
                f'本次有 {len(pending_lines)} / {total_lines} 项尚未盘点'
                f'（超过一半）。请确认是否要把它们全部记为盘亏。'
            )
    for line in pending_lines:
        line.counted_quantity = 0
        line.result = InventoryCheckLine.Result.SHORTAGE
        line.counted_by, line.counted_at = actor, now
        line.save(update_fields=['counted_quantity', 'result', 'counted_by', 'counted_at', 'updated_at'])
    task.status = InventoryCheckTask.Status.PENDING_REVIEW
    task.submitted_at = now
    task.save(update_fields=['status', 'submitted_at', 'updated_at'])
    record_operation(actor, 'inventory_check_submitted', task, summary=f'提交盘点复核 {task.check_no}')
    _notify(
        _administrators(),
        '盘点任务待复核',
        f'盘点任务 {task.check_no} 已提交，请复核盘盈、盘亏和库位差异。',
        level='warning',
        task=task,
    )
    return task


@transaction.atomic
def reopen_check_task(task, actor, note=''):
    _require_admin(actor)
    if not note.strip():
        raise InventoryCheckError('退回重盘必须填写原因。')
    task = InventoryCheckTask.objects.select_for_update().get(pk=task.pk)
    if task.status != InventoryCheckTask.Status.PENDING_REVIEW:
        raise InventoryCheckError('只有待复核状态的盘点任务可以退回重盘。')
    task.status = InventoryCheckTask.Status.IN_PROGRESS
    task.reopened_by = actor
    task.reopened_at = timezone.now()
    task.reopen_note = note.strip()
    task.save(update_fields=['status', 'reopened_by', 'reopened_at', 'reopen_note', 'updated_at'])
    record_operation(
        actor,
        'inventory_check_reopened',
        task,
        summary=f'退回重盘 {task.check_no}',
        after={'note': task.reopen_note},
    )
    _notify(
        [task.started_by, task.created_by],
        '盘点任务退回重盘',
        f'盘点任务 {task.check_no} 已退回重盘，原因：{task.reopen_note}',
        level='warning',
        task=task,
    )
    return task


def _ensure_asset_reviewable(asset):
    """复核写资产前，按数据库当前状态重查终态、活动预占与可盘点状态。

    盘点快照不是当前状态：快照后资产可能已售出、报废、退供应商、转耗材、
    停用，或出现活动预占、借出、领用。复核这些差异会改写资产，必须在
    已锁定资产行的事务内重新校验；不满足时抛出 InventoryCheckError，
    由外层 review_check_task 的整单事务回滚。
    """
    label = asset.asset_code or asset.system_asset_no or asset.name
    if asset.status in TERMINAL_ASSET_STATUSES:
        raise InventoryCheckError(
            f'资产 {label} 已处于最终状态（{asset.get_status_display()}），'
            '不能通过盘点复核恢复在库、调整位置或清空持有人；'
            '必须通过冲销或反向业务单据处理。'
        )
    if InventoryReservation.objects.filter(
        asset=asset, status=InventoryReservation.Status.ACTIVE,
    ).exists():
        raise InventoryCheckError(
            f'资产 {label} 存在有效预占，盘点复核不能改动其状态、位置或持有人；'
            '请先处理有效预占申请后再复核。'
        )
    if asset.status not in COUNTABLE_ASSET_STATUSES:
        raise InventoryCheckError(
            f'资产 {label} 当前为{asset.get_status_display()}，不在可盘点状态，'
            '盘点复核不能改动其状态、位置或持有人；请先完成对应业务单据后再复核。'
        )


def _adjust_asset(line, actor, action, review_note):
    asset = Asset.objects.select_for_update().get(pk=line.asset_id)
    before_status, before_warehouse, before_location = asset.status, asset.warehouse, asset.location
    if action == InventoryCheckAdjustment.Action.SHORTAGE:
        # R17-P2-12：盘亏不再自动把资产置为「已丢失」。
        #
        # 旧逻辑：盘点时没找到 → 复核时 asset.status = LOST。
        # 问题：一次盘点漏扫就能把大量在库资产永久记成「丢失」，
        # 且没有撤销入口（实测一次操作置 117 件 lost）。
        #
        # 语义上「盘亏」= 账实不符、待核查，不等于「东西已经丢了」。
        # 现在只写调整记录、不改资产状态；真要定丢失，
        # 由管理员在资产台账上显式操作（走 lifecycle 服务的报损/丢失流程），
        # 那样才有完整审计与可追溯的责任人。
        pass
    else:
        # R21-P1-03：盘亏只记差异、不写资产；其余动作都会改写资产，复核时
        # 必须按当前数据库状态重新校验，不能相信盘点快照。
        _ensure_asset_reviewable(asset)
        if action == InventoryCheckAdjustment.Action.SURPLUS:
            asset.status = Asset.Status.IN_STOCK
            asset.warehouse = line.observed_warehouse or line.task.warehouse
            asset.location = line.observed_location
        elif action == InventoryCheckAdjustment.Action.LOCATION:
            asset.warehouse = line.observed_warehouse or asset.warehouse
            asset.location = line.observed_location
        elif action == InventoryCheckAdjustment.Action.STATUS:
            asset.status = line.expected_status or Asset.Status.IN_STOCK
            if asset.status == Asset.Status.IN_STOCK:
                asset.current_holder = None
                asset.department = None
                asset.external_holder_name = ''
                asset.external_holder_company = ''
                asset.external_holder_phone = ''
        asset.save(update_fields=[
            'status', 'warehouse', 'location', 'current_holder', 'department',
            'external_holder_name', 'external_holder_company', 'external_holder_phone', 'updated_at',
        ])
    adjustment = InventoryCheckAdjustment.objects.create(
        task=line.task,
        line=line,
        action=action,
        asset=asset,
        before_quantity=1,
        after_quantity=1 if action != InventoryCheckAdjustment.Action.SHORTAGE else 0,
        before_status=before_status,
        after_status=asset.status,
        before_warehouse=before_warehouse,
        after_warehouse=asset.warehouse,
        before_location=before_location,
        after_location=asset.location,
        reviewed_by=actor,
        review_note=review_note,
        executed_at=timezone.now(),
    )
    return adjustment


def _adjust_stock(line, actor, action, review_note):
    stock_item = StockItem.objects.select_for_update().get(pk=line.stock_item_id)
    before_quantity, before_warehouse, before_location = stock_item.quantity, stock_item.warehouse, stock_item.location
    # 2026-12-09 E2E 测试发现：盘亏会把耗材库存直接清零。
    #
    # 旧逻辑：stock_item.quantity = line.counted_quantity or 0
    #   盘点时没扫到的行，counted_quantity 被 submit_check_task 记成 0，
    #   复核时这里直接把库存写成 0。
    #   实测：只扫了 3 件就提交，其余 8 项（含 300 卷标签纸、494 包螺丝）
    #   库存全部归零 —— 实物可能还在货架上，只是没扫。
    #
    # 与资产的处理保持一致（资产盘亏已不再自动置 lost）：
    #   盘亏只记录差异，不改库存；真要调账由管理员在库存管理里显式操作，
    #   那样才有独立的审计与责任人。
    #
    # 盘盈仍然直接写入（多出来的实物是确定的，且不会造成数据丢失）：
    #   盘点扫到 12 个，账面 10 个 → 账实不符，按实际数量入账是合理的。
    if action == InventoryCheckAdjustment.Action.SHORTAGE:
        # 盘亏：库存不变，仅记录差异
        pass
    elif action == InventoryCheckAdjustment.Action.SURPLUS:
        # 盘盈：按实盘数量调增（不会覆盖掉更多库存）
        if line.counted_quantity is not None:
            stock_item.quantity = line.counted_quantity
    elif action == InventoryCheckAdjustment.Action.LOCATION:
        stock_item.warehouse = line.observed_warehouse or stock_item.warehouse
        stock_item.location = line.observed_location
    elif action == InventoryCheckAdjustment.Action.STATUS:
        # 状态类调整对耗材无意义（耗材没有状态机），只记录
        pass
    stock_item.save(update_fields=['quantity', 'warehouse', 'location', 'updated_at'])
    adjustment = InventoryCheckAdjustment.objects.create(
        task=line.task,
        line=line,
        action=action,
        stock_item=stock_item,
        before_quantity=before_quantity,
        # 盘亏时 after_quantity 记「实盘数量」，便于后续人工核查，
        # 但库存本身没变 —— 用 review_note 说明清楚
        after_quantity=(
            line.counted_quantity
            if action == InventoryCheckAdjustment.Action.SHORTAGE
            else stock_item.quantity
        ),
        before_warehouse=before_warehouse,
        after_warehouse=stock_item.warehouse,
        before_location=before_location,
        after_location=stock_item.location,
        reviewed_by=actor,
        review_note=review_note,
        executed_at=timezone.now(),
    )
    return adjustment


@transaction.atomic
def review_check_task(task, actor, review_note=''):
    _require_admin(actor)
    if not review_note.strip():
        raise InventoryCheckError('管理员复核必须填写说明。')
    task = InventoryCheckTask.objects.select_for_update().get(pk=task.pk)
    if task.status != InventoryCheckTask.Status.PENDING_REVIEW:
        raise InventoryCheckError('只有待复核状态的盘点任务可以确认。')
    adjustments = []
    for line in task.lines.select_for_update(of=('self',)).select_related('task', 'asset', 'stock_item'):
        if line.result == InventoryCheckLine.Result.MATCHED:
            continue
        if line.result == InventoryCheckLine.Result.SHORTAGE:
            action = InventoryCheckAdjustment.Action.SHORTAGE
        elif line.result == InventoryCheckLine.Result.SURPLUS:
            action = InventoryCheckAdjustment.Action.SURPLUS
        elif line.result == InventoryCheckLine.Result.STATUS_MISMATCH:
            action = InventoryCheckAdjustment.Action.STATUS
        else:
            action = InventoryCheckAdjustment.Action.LOCATION
        adjustment = _adjust_asset(line, actor, action, review_note) if line.asset_id else _adjust_stock(line, actor, action, review_note)
        adjustments.append(adjustment)
        record_operation(actor, 'inventory_check_adjusted', adjustment, summary=f'执行盘点调整 {task.check_no}', after={
            'action': action,
            'line': str(line.id),
            'after_quantity': adjustment.after_quantity,
            'after_status': adjustment.after_status,
        })
    task.status = InventoryCheckTask.Status.COMPLETED
    task.reviewed_by = actor
    task.completed_at = timezone.now()
    task.save(update_fields=['status', 'reviewed_by', 'completed_at', 'updated_at'])
    record_operation(actor, 'inventory_check_completed', task, summary=f'完成盘点任务 {task.check_no}', after={'adjustment_count': len(adjustments)})
    _notify(
        [task.created_by],
        '盘点任务已完成',
        f'盘点任务 {task.check_no} 已复核完成，共执行 {len(adjustments)} 项调整。',
        level='success',
        task=task,
    )
    return task, adjustments


@transaction.atomic
def cancel_check_task(task, actor):
    _require_admin(actor)
    task = InventoryCheckTask.objects.select_for_update().get(pk=task.pk)
    if task.status not in {InventoryCheckTask.Status.DRAFT, InventoryCheckTask.Status.IN_PROGRESS}:
        raise InventoryCheckError('只有草稿或盘点中的任务可以取消。')
    task.status = InventoryCheckTask.Status.CANCELED
    task.save(update_fields=['status', 'updated_at'])
    record_operation(actor, 'inventory_check_canceled', task, summary=f'取消盘点任务 {task.check_no}')
    return task
