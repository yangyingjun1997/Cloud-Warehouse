"""审批流核心业务服务。

按职责分区：
- 申请生命周期（create/submit/approve/reject/withdraw）
- 出入库执行（process_request / quick_process_request，含归还差异验收）
- 成品设备联动（_sync_composite_unit_status）
- 借用延期（LoanExtensionRequest 相关）
- 预占（InventoryReservation 生命周期）

说明：process_request 目前集中处理全部单据类型，行数已接近 850。
如继续加差异类型（如归还部分报损），建议按单据类型拆 services/ 子包。
"""
from __future__ import annotations

from datetime import date, timedelta

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction
from django.db.models import Q, Sum
from django.utils import timezone

from apps.common.audit import record_operation
from apps.common.permissions import (
    PERMISSION_GROUPS,
    can_approve_workflow,
    can_execute_inventory,
    can_manage_inventory,
    can_request_type,
    holder_violation_message,
    is_warehouse_operator,
    requires_holder,
)
from apps.common.utils import build_daily_code
from apps.inventory.lifecycle_services import ensure_maintenance_from_workflow
from apps.inventory.availability import is_asset_available
from apps.inventory.customer_matching import match_customer_by_name
from apps.inventory.models import Asset, CompositeUnit, ItemType, Location, StockItem, StockItemHolding, Warehouse
from apps.inventory.state_services import RETURNABLE_ASSET_STATUSES
from apps.notifications.models import Notification
from apps.notifications.outbox import enqueue_users_or_group, outbox_key

from .models import (
    ApprovalLog,
    ApprovalTask,
    InventoryReservation,
    InventoryTransaction,
    LoanExtensionRequest,
    PurchaseRequest,
    PurchaseRequestLine,
    PurchaseOrder,
    PurchaseOrderLine,
    PurchaseReceipt,
    PurchaseReceiptLine,
    StockItemLoan,
    WorkflowRequest,
    WorkflowRequestLine,
    sync_asset_availability_states,
)

User = get_user_model()


class WorkflowError(Exception):
    pass


def is_operator(user) -> bool:
    return is_warehouse_operator(user)


def _notify_users(users, title: str, content: str, *, level='info', request=None):
    users = list({user.id: user for user in users if user and user.is_active}.values())
    notifications = [Notification(recipient=user, title=title, content=content, level=level, related_model='WorkflowRequest' if request else '', related_object_id=str(request.id) if request else '') for user in users]
    if notifications:
        Notification.objects.bulk_create(notifications)
    enqueue_users_or_group(
        users,
        title,
        content,
        idempotency_key=outbox_key('workflow', request.id if request else '', title, content),
    )


def _notify_purchase_users(users, title: str, content: str, *, level='info', purchase_request=None):
    users = [user for user in users if user and user.is_active]
    notifications = [
        Notification(
            recipient=user,
            title=title,
            content=content,
            level=level,
            related_model='PurchaseRequest' if purchase_request else '',
            related_object_id=str(purchase_request.id) if purchase_request else '',
        )
        for user in users
    ]
    if notifications:
        Notification.objects.bulk_create(notifications)
    enqueue_users_or_group(
        users,
        title,
        content,
        idempotency_key=outbox_key(
            'purchase-request', purchase_request.id if purchase_request else '', title, content,
        ),
    )


# 审批动作的中文名（供审计 summary 使用）
_ACTION_LABELS = {
    'submit': '提交申请',
    'approve': '审核通过',
    'reject': '审核驳回',
    'withdraw': '撤回申请',
    'process': '执行出入库',
    'quick_process': '快捷办理',
    'cancel': '取消申请',
    'loan_extend': '借用延期',
}


def _log(request, actor, action: str, comment=''):
    """写审批日志 + 同步写审计留痕（R17-P1-01）。

    此前只写 ApprovalLog，OperationAuditLog 完全没有审批记录，
    导致审计页对 472 张申请单的覆盖率是 0% —— 出了纠纷无法回答
    「谁在什么时候把这张单从 A 状态推到 B 状态」。

    这里统一补上：所有审批/出入库流转都经过 _log，
    因此一处改动即可覆盖 submit/approve/reject/withdraw/process/quick_process。
    """
    log = ApprovalLog.objects.create(
        request=request, actor=actor, action=action, comment=comment,
    )
    record_operation(
        actor, f'workflow_{action}', request,
        summary=f'{request.request_no} {_ACTION_LABELS.get(action, action)}',
        after={
            'request_no': request.request_no,
            'status': request.status,
            'request_type': request.request_type,
            'action': action,
            'comment': comment,
        },
    )
    return log


def _operator_users():
    """所有具备仓库业务权限的启用账号。

    R20-P2-01：角色组（warehouse_role_*）必须计入，否则仅持角色组的
    仓管/执行人员收不到通知、也不参与自批防线判断。
    """
    from apps.common.permissions import ROLE_GROUPS, READONLY_ONLY_GROUPS

    writable_roles = [name for name in ROLE_GROUPS if name not in READONLY_ONLY_GROUPS]
    return User.objects.filter(
        Q(is_superuser=True) | Q(groups__name__in=[
            'warehouse_staff', 'warehouse_admin', *PERMISSION_GROUPS, *writable_roles,
        ]),
        is_active=True,
    ).distinct()


def _approver_users():
    """只返回真正能审批的账号。

    原先通知发给全部仓库操作员，其中录入、报表、财务权限的人点进去也无法审批，
    造成待办噪音和"任务池"语义误导。

    R20-P2-01：warehouse_role_approver 覆盖 warehouse_approval，
    自批防线和通知收件人都必须包含它。
    """
    return User.objects.filter(
        Q(is_superuser=True)
        | Q(groups__name__in=[
            'warehouse_staff', 'warehouse_admin', 'warehouse_approval',
            'warehouse_role_approver',
        ]),
        is_active=True,
    ).distinct()


def _person_display(user) -> str:
    """通知文案里的人员显示，与页面保持一致：中文姓名（登录账号）。"""
    if not user:
        return '已删除账号'
    username = (user.get_username() or '').strip()
    display_name = ''
    try:
        display_name = (user.get_full_name() or '').strip()
    except AttributeError:
        display_name = ''
    if display_name and username and display_name != username:
        return f'{display_name}（{username}）'
    return display_name or username


OUTBOUND_REQUEST_TYPES = {WorkflowRequest.RequestType.BORROW, WorkflowRequest.RequestType.ISSUE, WorkflowRequest.RequestType.SALE}
STOCK_REQUEST_TYPES = OUTBOUND_REQUEST_TYPES | {WorkflowRequest.RequestType.RETURN, WorkflowRequest.RequestType.TRANSFER}
TERMINAL_ASSET_STATUSES = {Asset.Status.SOLD, Asset.Status.RETURNED_TO_VENDOR, Asset.Status.SCRAPPED}
ACTIVE_RETURN_STATUSES = {
    WorkflowRequest.Status.PENDING,
    WorkflowRequest.Status.APPROVED,
    WorkflowRequest.Status.WAITING_WAREHOUSE,
}


def reservation_expiry_time(now=None):
    hours = max(int(getattr(settings, 'RESERVATION_EXPIRY_HOURS', 72)), 1)
    return (now or timezone.now()) + timedelta(hours=hours)


def active_stock_reservation_quantity(stock_item, *, exclude_request=None):
    queryset = InventoryReservation.objects.filter(
        stock_item=stock_item,
        status=InventoryReservation.Status.ACTIVE,
    )
    if exclude_request is not None:
        queryset = queryset.exclude(request_line__request=exclude_request)
    return queryset.aggregate(total=Sum('quantity'))['total'] or 0


def _raise_if_asset_reserved_by_other(asset, request_obj):
    """Expose the reservation conflict before the generic state error."""
    reservation = InventoryReservation.objects.filter(
        asset=asset,
        status=InventoryReservation.Status.ACTIVE,
    ).exclude(request_line__request=request_obj).select_related('request_line__request').first()
    if reservation:
        raise WorkflowError(f'资产 {asset.asset_code or asset.name} 已被其他申请预约，请重新选择。')


def _create_outbound_reservations(request_obj):
    if request_obj.request_type not in OUTBOUND_REQUEST_TYPES:
        return
    lines = list(request_obj.lines.select_related('asset', 'stock_item').order_by('id'))
    asset_ids = sorted(str(line.asset_id) for line in lines if line.asset_id)
    stock_item_ids = sorted(str(line.stock_item_id) for line in lines if line.stock_item_id)
    locked_assets = {
        str(asset.id): asset
        for asset in Asset.objects.select_for_update().filter(pk__in=asset_ids).order_by('id')
    }
    locked_stock_items = {
        str(item.id): item
        for item in StockItem.objects.select_for_update().filter(pk__in=stock_item_ids).order_by('id')
    }
    for line in lines:
        if line.asset_id:
            asset = locked_assets[str(line.asset_id)]
            _raise_if_asset_reserved_by_other(asset, request_obj)
            # 成品出库：组件处于"已组装"锁定态，视为可随成品出库。
            allowed_status = Asset.Status.ASSEMBLED if request_obj.composite_unit_id else Asset.Status.IN_STOCK
            if (
                asset.status != allowed_status
                or (not request_obj.composite_unit_id and not is_asset_available(asset))
            ):
                raise WorkflowError(f'资产 {asset.asset_code or asset.name} 当前不可出库。')
            try:
                InventoryReservation.objects.create(
                    request_line=line,
                    asset=asset,
                    quantity=1,
                    expires_at=reservation_expiry_time(),
                )
            except IntegrityError as exc:
                raise WorkflowError(f'资产 {asset.asset_code} 已被其他申请预约，请重新选择。') from exc
        else:
            stock_item = locked_stock_items[str(line.stock_item_id)]
            available_quantity = stock_item.quantity - active_stock_reservation_quantity(stock_item)
            if available_quantity < line.quantity:
                raise WorkflowError(
                    f'耗材配件 {stock_item.name} 可申请 {max(available_quantity, 0)} {stock_item.unit}，'
                    f'不足以预占 {line.quantity} {stock_item.unit}。'
                )
            InventoryReservation.objects.create(
                request_line=line,
                stock_item=stock_item,
                quantity=line.quantity,
                expires_at=reservation_expiry_time(),
            )


def _finish_reservations(request_obj, status, *, actor=None, reason=''):
    now = timezone.now()
    fields = {'status': status}
    if status == InventoryReservation.Status.RELEASED:
        fields.update({
            'released_at': now,
            'released_by': actor,
            'release_reason': reason[:255],
        })
    elif status == InventoryReservation.Status.CONSUMED:
        fields['consumed_at'] = now
    reservations = InventoryReservation.objects.filter(
        request_line__request=request_obj,
        status=InventoryReservation.Status.ACTIVE,
    )
    asset_ids = list(reservations.exclude(asset_id=None).values_list('asset_id', flat=True))
    reservations.update(**fields, updated_at=now)
    sync_asset_availability_states(asset_ids)


@transaction.atomic
def close_request_and_release_reservations(request_obj, actor=None, reason='', *, automatic=False):
    if actor is not None and not can_approve_workflow(actor):
        raise WorkflowError('只有审批人员可以关闭并释放预约。')
    request_obj = WorkflowRequest.objects.select_for_update().get(pk=request_obj.pk)
    # 已审批但仓库尚未执行的单子同样需要能被关闭：否则审批一通过就再也
    # 走不到释放分支，库存被永久占用。
    if request_obj.status not in (
        WorkflowRequest.Status.PENDING,
        WorkflowRequest.Status.APPROVED,
        WorkflowRequest.Status.WAITING_WAREHOUSE,
    ):
        raise WorkflowError('只有待审批或待仓库处理的申请可以关闭并释放预约。')
    reason = reason.strip() or ('预约超过有效期，系统自动关闭。' if automatic else '')
    if not reason:
        raise WorkflowError('请填写关闭并释放预约的原因。')
    now = timezone.now()
    request_obj.approval_tasks.select_for_update().filter(
        status=ApprovalTask.Status.PENDING,
    ).update(
        status=ApprovalTask.Status.CANCELED,
        comment=reason,
        acted_at=now,
        updated_at=now,
    )
    request_obj.status = WorkflowRequest.Status.CLOSED
    request_obj.save(update_fields=['status', 'updated_at'])
    _finish_reservations(
        request_obj,
        InventoryReservation.Status.RELEASED,
        actor=actor,
        reason=reason,
    )
    action = 'reservation_expire' if automatic else 'reservation_close'
    _log(request_obj, actor, action, reason)
    record_operation(
        actor,
        action,
        request_obj,
        summary=f'{request_obj.request_no} 已关闭并释放预约',
        after={'status': request_obj.status, 'reason': reason},
    )
    _notify_users(
        [request_obj.applicant],
        '库存预约已关闭',
        f'申请 {request_obj.request_no} 已关闭，预约库存已释放。原因：{reason}',
        level='warning',
        request=request_obj,
    )
    return request_obj


def approved_reservation_expiry_time(now=None):
    """审批通过后预约的有效期。

    审批通过不代表货已出库。若把 expires_at 置空，仓库长期不执行时库存
    会被无限期锁死（恶意申请+审批即可囤积库存），所以给一个较长的固定
    期限，超期由定时任务自动关闭并释放。
    """

    hours = max(int(getattr(settings, 'RESERVATION_APPROVED_EXPIRY_HOURS', 168)), 1)
    return (now or timezone.now()) + timedelta(hours=hours)


def expire_pending_reservations(now=None):
    """关闭过期未执行的预约。

    覆盖两类单据：还没审批的（PENDING）和审批通过但仓库迟迟不处理的
    （WAITING_WAREHOUSE）。后者以前因为 expires_at 被置空而永远不会过期。
    """

    now = now or timezone.now()
    request_ids = list(InventoryReservation.objects.filter(
        status=InventoryReservation.Status.ACTIVE,
        expires_at__isnull=False,
        expires_at__lte=now,
        request_line__request__status__in=(
            WorkflowRequest.Status.PENDING,
            WorkflowRequest.Status.WAITING_WAREHOUSE,
        ),
    ).values_list('request_line__request_id', flat=True).distinct())
    closed = 0
    for request_id in request_ids:
        request_obj = WorkflowRequest.objects.filter(pk=request_id).first()
        if not request_obj:
            continue
        try:
            close_request_and_release_reservations(
                request_obj,
                reason='预约超过有效期，系统自动关闭。',
                automatic=True,
            )
            closed += 1
        except WorkflowError:
            continue
    return closed


@transaction.atomic
def extend_request_reservation(request_obj, actor, hours=24, reason=''):
    if not can_approve_workflow(actor):
        raise WorkflowError('只有审批人员可以延长预约。')
    try:
        hours = int(hours)
    except (TypeError, ValueError) as exc:
        raise WorkflowError('延长时长必须是整数小时。') from exc
    if hours < 1 or hours > 720:
        raise WorkflowError('单次延长时长应为 1 至 720 小时。')
    request_obj = WorkflowRequest.objects.select_for_update().get(pk=request_obj.pk)
    if request_obj.status != WorkflowRequest.Status.PENDING:
        raise WorkflowError('只有待审批申请可以延长预约。')
    reservations = InventoryReservation.objects.select_for_update().filter(
        request_line__request=request_obj,
        status=InventoryReservation.Status.ACTIVE,
    )
    if not reservations.exists():
        raise WorkflowError('该申请当前没有有效预约。')
    now = timezone.now()
    current_expiry = reservations.order_by('-expires_at').values_list('expires_at', flat=True).first()
    new_expiry = max(current_expiry or now, now) + timedelta(hours=hours)
    reservations.update(expires_at=new_expiry, updated_at=now)
    comment = reason.strip() or f'预约延长 {hours} 小时。'
    _log(request_obj, actor, 'reservation_extend', f'{comment} 新有效期：{new_expiry:%Y-%m-%d %H:%M}')
    record_operation(
        actor,
        'reservation_extend',
        request_obj,
        summary=f'{request_obj.request_no} 预约延长至 {new_expiry:%Y-%m-%d %H:%M}',
        after={'expires_at': new_expiry, 'hours': hours, 'reason': comment},
    )
    _notify_users(
        [request_obj.applicant],
        '库存预约已延长',
        f'申请 {request_obj.request_no} 的预约有效期已延长至 {new_expiry:%Y-%m-%d %H:%M}。',
        request=request_obj,
    )
    return new_expiry


def _business_date(value, fallback):
    if value in (None, ''):
        return fallback or timezone.localdate()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value))
    except ValueError as exc:
        raise WorkflowError('出入库日期格式不正确。') from exc


def _recipient_snapshot(request_obj):
    if request_obj.recipient_name or request_obj.recipient_company or request_obj.recipient_phone:
        return request_obj.recipient_name, request_obj.recipient_company, request_obj.recipient_phone
    return request_obj.applicant.get_username() if request_obj.applicant else '', request_obj.department.name if request_obj.department else '', ''


def _assert_active_location(warehouse, location, *, label='目标'):
    """写入前校验仓库与库位均处于启用状态。

    历史实现只校验「库位属于仓库」，停用状态只在表单 queryset 里过滤，
    服务层没有兜底。旧书签、离线队列或直接调用 API 的请求仍可把库存
    写进已停用的位置，导致停用语义失效、盘点口径出现盲区。
    """
    if warehouse is not None and not getattr(warehouse, 'is_active', True):
        raise WorkflowError(f'{label}仓库「{warehouse.name}」已停用，不能写入新的出入库记录。')
    if location is not None and not getattr(location, 'is_active', True):
        raise WorkflowError(f'{label}库位「{location.name}」已停用，不能写入新的出入库记录。')


def _validate_target_location(request_obj, *, require_active=False):
    if request_obj.target_location_id and request_obj.target_warehouse_id and request_obj.target_location.warehouse_id != request_obj.target_warehouse_id:
        raise WorkflowError('目标库位不属于目标仓库。')
    # 只在「新建/提交」这类新增写入时要求启用；process_request 是执行
    # 已经审批通过的在途单据，若在此拦截，管理员一停用库位就会让在途单据
    # 永远卡死。停用语义应作用于新单，不应追溯阻断已批准的业务。
    if require_active:
        _assert_active_location(
            request_obj.target_warehouse, request_obj.target_location,
        )


def _validate_line(line, request_obj):
    if bool(line.asset_id) == bool(line.stock_item_id):
        raise WorkflowError('每条申请明细必须且只能选择一项资产或耗材配件。')
    if line.quantity < 1:
        raise WorkflowError('申请数量必须大于 0。')
    if line.asset_id and line.quantity != 1:
        raise WorkflowError('单件资产每条申请明细的数量必须为 1。')
    if line.stock_item_id and request_obj.request_type not in STOCK_REQUEST_TYPES:
        raise WorkflowError('耗材配件仅支持借用、领用、归还、调拨或售出。')


def _available_stock_return_quantity(request_obj, stock_item):
    holding_quantity = StockItemHolding.objects.filter(
        stock_item=stock_item,
        holder=request_obj.applicant,
    ).values_list('quantity', flat=True).first() or 0
    pending_quantity = WorkflowRequestLine.objects.filter(
        request__applicant=request_obj.applicant,
        request__request_type=WorkflowRequest.RequestType.RETURN,
        request__status__in=ACTIVE_RETURN_STATUSES,
        stock_item=stock_item,
    ).exclude(request=request_obj).aggregate(total=Sum('quantity'))['total'] or 0
    return max(holding_quantity - pending_quantity, 0)


@transaction.atomic
def submit_request(request_obj: WorkflowRequest, actor, comment=''):
    request_obj = WorkflowRequest.objects.select_for_update().get(pk=request_obj.pk)
    if actor != request_obj.applicant and not is_operator(actor):
        raise WorkflowError('只能由申请人提交自己的申请。')
    if request_obj.status != WorkflowRequest.Status.DRAFT:
        raise WorkflowError('只有草稿状态的申请可以提交。')
    # R20-P1-03：申请类型权限必须在服务层统一校验。
    # 此前只有 Web 视图校验，API 入口可直接提交调拨/出售/报废等仓管类型；
    # 「角色·只读」也能提交借用申请，与服务层语义不一致。
    if not can_request_type(actor, request_obj.request_type):
        type_label = dict(WorkflowRequest.RequestType.choices).get(
            request_obj.request_type, request_obj.request_type or '当前类型',
        )
        raise WorkflowError(
            f'当前账号不能提交「{type_label}」类型的申请。'
            '普通员工可提交借用、归还、领用、维修、报损。'
            '如需办理其他类型，请联系仓库管理员。'
        )
    if not request_obj.lines.exists():
        raise WorkflowError('申请至少需要一条资产或耗材明细。')
    if request_obj.request_type == WorkflowRequest.RequestType.TRANSFER and not request_obj.target_warehouse_id:
        raise WorkflowError('调拨申请必须指定目标仓库。')
    if request_obj.request_type in OUTBOUND_REQUEST_TYPES:
        if not request_obj.usage_location.strip():
            raise WorkflowError('出库申请必须填写使用地点。')
    if request_obj.designated_approver and (
        not request_obj.designated_approver.is_active
        or not can_approve_workflow(request_obj.designated_approver)
    ):
        raise WorkflowError('指定审批人不存在、已停用或没有审批处理权限。')
    _validate_target_location(request_obj, require_active=True)
    for line in request_obj.lines.select_related('asset', 'stock_item'):
        _validate_line(line, request_obj)
        if line.asset and request_obj.request_type in OUTBOUND_REQUEST_TYPES:
            _raise_if_asset_reserved_by_other(line.asset, request_obj)
            # 成品出库：组件处于"已组装"锁定态，视为可随成品出库。
            allowed_status = Asset.Status.ASSEMBLED if request_obj.composite_unit_id else Asset.Status.IN_STOCK
            if (
                line.asset.status != allowed_status
                or (not request_obj.composite_unit_id and not is_asset_available(line.asset))
            ):
                raise WorkflowError(f'资产 {line.asset.asset_code or line.asset.name} 当前不可出库。')
        # R20-P1-03：归属绑定（归还/报损必须本人名下）下沉到服务层。
        # 此前 Web 层用 requires_holder 拦截，但 API 入口可绕过，
        # 普通员工能对他人名下资产创建并提交报损。
        if (
            line.asset
            and requires_holder(request_obj.request_type)
            and not is_operator(actor)
            and line.asset.current_holder_id != request_obj.applicant_id
        ):
            type_label = dict(WorkflowRequest.RequestType.choices).get(
                request_obj.request_type, '该操作',
            )
            raise WorkflowError(
                holder_violation_message(line.asset.name, request_obj.request_type, type_label)
            )
        if line.asset and request_obj.request_type == WorkflowRequest.RequestType.RETURN and line.asset.status not in RETURNABLE_ASSET_STATUSES:
            raise WorkflowError(
                f'资产 {line.asset.asset_code or line.asset.name} 当前为'
                f'{line.asset.get_status_display()}，不能通过普通归还入库。'
            )
        if line.asset and request_obj.request_type == WorkflowRequest.RequestType.TRANSFER and not is_asset_available(line.asset):
            raise WorkflowError(f'资产 {line.asset.asset_code} 不在库，无法调拨。')
        if line.asset and request_obj.request_type in {WorkflowRequest.RequestType.REPAIR, WorkflowRequest.RequestType.DAMAGE, WorkflowRequest.RequestType.RETURN_TO_VENDOR, WorkflowRequest.RequestType.SCRAP} and line.asset.status in TERMINAL_ASSET_STATUSES:
            raise WorkflowError(f'资产 {line.asset.asset_code} 已处于最终状态，不能重复处理。')
        # 维修要求资产已收回在库：否则会出现「状态是维修中，东西还在员工手上」的矛盾，
        # 维修完成后也无从判断该回到哪个库位。库管可直接用快速出入库处理在途设备。
        if line.asset and request_obj.request_type == WorkflowRequest.RequestType.REPAIR and line.asset.status != Asset.Status.IN_STOCK:
            raise WorkflowError(
                f'资产 {line.asset.asset_code} 当前为{line.asset.get_status_display()}，'
                '维修申请要求资产已归还入库。请先办理归还，或由库管在快速出入库中处理。'
            )
        if (
            line.stock_item
            and request_obj.request_type == WorkflowRequest.RequestType.RETURN
            and not is_operator(actor)
            and _available_stock_return_quantity(request_obj, line.stock_item) < line.quantity
        ):
            raise WorkflowError(f'耗材配件 {line.stock_item.name} 的本人可归还数量不足。')
    _create_outbound_reservations(request_obj)
    request_obj.status = WorkflowRequest.Status.PENDING
    request_obj.save(update_fields=['status', 'updated_at'])
    ApprovalTask.objects.get_or_create(
        request=request_obj,
        status=ApprovalTask.Status.PENDING,
        defaults={'assigned_to': request_obj.designated_approver},
    )
    _log(request_obj, actor, 'submit', request_obj.reason)
    recipients = [request_obj.designated_approver] if request_obj.designated_approver else _approver_users().exclude(pk=actor.pk)
    _notify_users(recipients, '新的仓库申请待处理', f'{_person_display(request_obj.applicant)} 提交了申请 {request_obj.request_no}，请及时审核。', request=request_obj)
    return request_obj


# ══════════════════════════════════════════════════════════
# 审批任务自愈（2026-12-03 新增）
#
# 背景：审批队列按 ApprovalTask 查询，而 approve_request() 强制要求
#      task 存在。若申请处于非终态但没有 ApprovalTask（历史数据、
#      外部导入、异常回滚），它在审批队列里完全不可见，也永远无法审批 ——
#      这种「静默卡死」是最危险的故障模式。
#
# 做法：查询前先补建缺失的任务，保证队列能看到所有待处理申请。
# ══════════════════════════════════════════════════════════

_NON_TERMINAL_STATUSES = (
    WorkflowRequest.Status.PENDING,
    WorkflowRequest.Status.WAITING_WAREHOUSE,
    WorkflowRequest.Status.APPROVED,
)

# 申请状态 -> 缺失时应该补建的 task 状态
_STATUS_TO_TASK_STATUS = {
    WorkflowRequest.Status.PENDING: ApprovalTask.Status.PENDING,
    WorkflowRequest.Status.WAITING_WAREHOUSE: ApprovalTask.Status.APPROVED,
    WorkflowRequest.Status.APPROVED: ApprovalTask.Status.APPROVED,
}


@transaction.atomic
def ensure_approval_tasks():
    """补建缺失的审批任务，返回补建数量。

    只处理非终态申请。幂等：已有 task 的申请不受影响。
    """
    fixed = 0
    candidates = (
        WorkflowRequest.objects
        .filter(status__in=_NON_TERMINAL_STATUSES)
        .exclude(approval_tasks__isnull=False)
        .select_related('designated_approver')
    )
    for request_obj in candidates:
        want = _STATUS_TO_TASK_STATUS.get(request_obj.status)
        if not want:
            continue
        ApprovalTask.objects.get_or_create(
            request=request_obj,
            status=want,
            defaults={'assigned_to': request_obj.designated_approver},
        )
        fixed += 1
    return fixed


@transaction.atomic
def approve_request(request_obj: WorkflowRequest, actor, comment=''):
    if not can_approve_workflow(actor):
        raise WorkflowError('只有仓库人员或管理员可以审核申请。')
    request_obj = WorkflowRequest.objects.select_for_update().get(pk=request_obj.pk)
    if request_obj.status != WorkflowRequest.Status.PENDING:
        raise WorkflowError('只有待审核状态的申请可以审核。')
    task = request_obj.approval_tasks.select_for_update().filter(status=ApprovalTask.Status.PENDING).first()
    if not task:
        raise WorkflowError('申请没有待处理的审核任务。')
    if task.assigned_to_id and task.assigned_to_id != actor.id:
        raise WorkflowError('该申请已指定其他审批人处理。')
    # 职责分离：只要有其他可用审批人，就不允许审批自己的申请。
    # 系统里只剩这一位审批人时放行，但记录自批事实并通知超管，避免业务被完全堵死。
    self_approved = request_obj.applicant_id == actor.id
    if self_approved and _approver_users().exclude(pk=actor.pk).exists():
        raise WorkflowError('不能审批自己提交的申请，请由其他具备审批权限的同事处理。')
    task.approver, task.status, task.comment, task.acted_at = actor, ApprovalTask.Status.APPROVED, comment, timezone.now()
    task.save(update_fields=['approver', 'status', 'comment', 'acted_at', 'updated_at'])
    request_obj.status = WorkflowRequest.Status.WAITING_WAREHOUSE
    request_obj.save(update_fields=['status', 'updated_at'])
    InventoryReservation.objects.filter(
        request_line__request=request_obj,
        status=InventoryReservation.Status.ACTIVE,
    ).update(expires_at=approved_reservation_expiry_time(), updated_at=timezone.now())
    _log(request_obj, actor, 'approve', comment)
    if self_approved:
        # 自批是例外而非正常路径，必须留下可检索的痕迹并提醒超管。
        record_operation(
            actor, 'request_self_approved', request_obj,
            summary=f'自批申请 {request_obj.request_no}（系统中没有其他可用审批人）',
            after={'comment': comment, 'self_approved': True},
        )
        _notify_users(
            User.objects.filter(is_superuser=True, is_active=True),
            '自批提醒',
            f'{_person_display(actor)} 审批了自己提交的申请 {request_obj.request_no}；'
            f'当前系统没有其他具备审批权限的活跃账号。',
            level='warning',
            request=request_obj,
        )
    _notify_users([request_obj.applicant], '仓库申请审核通过', f'申请 {request_obj.request_no} 已通过审核，等待仓库处理。', level='success', request=request_obj)
    return request_obj


@transaction.atomic
def reject_request(request_obj: WorkflowRequest, actor, comment=''):
    if not can_approve_workflow(actor):
        raise WorkflowError('只有仓库人员或管理员可以驳回申请。')
    request_obj = WorkflowRequest.objects.select_for_update().get(pk=request_obj.pk)
    if request_obj.status != WorkflowRequest.Status.PENDING:
        raise WorkflowError('只有待审核状态的申请可以驳回。')
    if not comment.strip():
        raise WorkflowError('驳回申请必须填写原因。')
    task = request_obj.approval_tasks.select_for_update().filter(status=ApprovalTask.Status.PENDING).first()
    if task and task.assigned_to_id and task.assigned_to_id != actor.id:
        raise WorkflowError('该申请已指定其他审批人处理。')
    if task:
        task.approver, task.status, task.comment, task.acted_at = actor, ApprovalTask.Status.REJECTED, comment, timezone.now()
        task.save(update_fields=['approver', 'status', 'comment', 'acted_at', 'updated_at'])
    request_obj.status = WorkflowRequest.Status.REJECTED
    request_obj.save(update_fields=['status', 'updated_at'])
    _finish_reservations(
        request_obj,
        InventoryReservation.Status.RELEASED,
        actor=actor,
        reason=f'审批驳回：{comment}',
    )
    _log(request_obj, actor, 'reject', comment)
    _notify_users([request_obj.applicant], '仓库申请被驳回', f'申请 {request_obj.request_no} 已被驳回：{comment}', level='warning', request=request_obj)
    return request_obj


@transaction.atomic
def withdraw_request(request_obj: WorkflowRequest, actor, comment=''):
    request_obj = WorkflowRequest.objects.select_for_update().get(pk=request_obj.pk)
    if request_obj.applicant_id != actor.id:
        raise WorkflowError('只有申请人可以撤回自己的申请。')
    if request_obj.status != WorkflowRequest.Status.PENDING:
        raise WorkflowError('只有待审批状态的申请可以撤回。')
    task = request_obj.approval_tasks.select_for_update().filter(status=ApprovalTask.Status.PENDING).first()
    if task:
        task.status = ApprovalTask.Status.CANCELED
        task.comment = '申请人已撤回申请。'
        task.acted_at = timezone.now()
        task.save(update_fields=['status', 'comment', 'acted_at', 'updated_at'])
    request_obj.status = WorkflowRequest.Status.CANCELED
    request_obj.save(update_fields=['status', 'updated_at'])
    _finish_reservations(
        request_obj,
        InventoryReservation.Status.RELEASED,
        actor=actor,
        reason=comment or '申请人主动撤回。',
    )
    _log(request_obj, actor, 'withdraw', comment or '申请人主动撤回。')
    recipients = [task.assigned_to] if task and task.assigned_to else _operator_users().exclude(pk=actor.pk)
    _notify_users(recipients, '申请已撤回', f'申请 {request_obj.request_no} 已由申请人撤回。', level='warning', request=request_obj)
    return request_obj


@transaction.atomic
def hide_request_for_applicant(request_obj: WorkflowRequest, actor, comment=''):
    request_obj = WorkflowRequest.objects.select_for_update().get(pk=request_obj.pk)
    if request_obj.applicant_id != actor.id:
        raise WorkflowError('只有申请人可以删除自己的申请记录。')
    if request_obj.status not in {WorkflowRequest.Status.REJECTED, WorkflowRequest.Status.CANCELED, WorkflowRequest.Status.CLOSED}:
        raise WorkflowError('只有被驳回、已撤回或已关闭的申请可以删除。')
    request_obj.is_hidden_by_applicant = True
    request_obj.save(update_fields=['is_hidden_by_applicant', 'updated_at'])
    _log(request_obj, actor, 'hide', '申请人从个人列表中删除记录。')
    return request_obj


def _request_has_active_loan(request_obj, applicant):
    asset_active = request_obj.lines.filter(
        asset__status=Asset.Status.BORROWED,
        asset__current_holder=applicant,
    ).exists()
    stock_active = StockItemLoan.objects.filter(
        source_line__request=request_obj,
        borrower=applicant,
        status=StockItemLoan.Status.ACTIVE,
        outstanding_quantity__gt=0,
    ).exists()
    return asset_active or stock_active


@transaction.atomic
def create_loan_extension_request(source_request, applicant, requested_return_date, reason):
    source_request = WorkflowRequest.objects.select_for_update().get(pk=source_request.pk)
    if source_request.applicant_id != applicant.id:
        raise WorkflowError('只能为本人的借用单申请延期。')
    if source_request.request_type != WorkflowRequest.RequestType.BORROW or source_request.status != WorkflowRequest.Status.DONE:
        raise WorkflowError('只有已完成出库且尚未归还的借用单可以延期。')
    if not source_request.expected_return_date:
        raise WorkflowError('该借用单没有原预计归还日期，请联系仓库人员处理。')
    if not _request_has_active_loan(source_request, applicant):
        raise WorkflowError('该借用单当前没有未归还物品。')
    if isinstance(requested_return_date, str):
        try:
            requested_return_date = date.fromisoformat(requested_return_date)
        except ValueError as exc:
            raise WorkflowError('新的预计归还日期格式不正确。') from exc
    if not requested_return_date or requested_return_date <= source_request.expected_return_date:
        raise WorkflowError('新的预计归还日期必须晚于当前归还日期。')
    reason = reason.strip()
    if not reason:
        raise WorkflowError('请填写延期原因。')
    if LoanExtensionRequest.objects.filter(
        source_request=source_request,
        status=LoanExtensionRequest.Status.PENDING,
    ).exists():
        raise WorkflowError('该借用单已有待审批的延期申请。')
    extension = LoanExtensionRequest.objects.create(
        applicant=applicant,
        source_request=source_request,
        original_return_date=source_request.expected_return_date,
        requested_return_date=requested_return_date,
        reason=reason,
    )
    _log(
        source_request,
        applicant,
        'loan_extension_submit',
        f'申请延期至 {requested_return_date:%Y-%m-%d}：{reason}',
    )
    record_operation(
        applicant,
        'loan_extension_submit',
        extension,
        summary=f'{source_request.request_no} 申请延期至 {requested_return_date:%Y-%m-%d}',
    )
    _notify_users(
        _operator_users().exclude(pk=applicant.pk),
        '新的借用延期申请',
        f'{applicant.get_username()} 申请将借用单 {source_request.request_no} 延期至 '
        f'{requested_return_date:%Y-%m-%d}。',
        request=source_request,
    )
    return extension


@transaction.atomic
def review_loan_extension(extension, actor, approve, comment=''):
    if not can_approve_workflow(actor):
        raise WorkflowError('只有审批人员可以处理借用延期。')
    extension = LoanExtensionRequest.objects.select_for_update(of=('self',)).select_related(
        'source_request', 'applicant'
    ).get(pk=extension.pk)
    if extension.status != LoanExtensionRequest.Status.PENDING:
        raise WorkflowError('该延期申请已经处理。')
    if not approve and not comment.strip():
        raise WorkflowError('拒绝延期时必须填写原因。')
    now = timezone.now()
    extension.status = LoanExtensionRequest.Status.APPROVED if approve else LoanExtensionRequest.Status.REJECTED
    extension.reviewed_by = actor
    extension.review_comment = comment.strip()
    extension.reviewed_at = now
    extension.save(update_fields=['status', 'reviewed_by', 'review_comment', 'reviewed_at', 'updated_at'])
    action = 'loan_extension_approve' if approve else 'loan_extension_reject'
    if approve:
        source_request = WorkflowRequest.objects.select_for_update().get(pk=extension.source_request_id)
        source_request.expected_return_date = extension.requested_return_date
        source_request.save(update_fields=['expected_return_date', 'updated_at'])
        StockItemLoan.objects.filter(
            source_line__request=source_request,
            status=StockItemLoan.Status.ACTIVE,
        ).update(expected_return_date=extension.requested_return_date, updated_at=now)
    _log(
        extension.source_request,
        actor,
        action,
        comment.strip() or f'同意延期至 {extension.requested_return_date:%Y-%m-%d}',
    )
    record_operation(
        actor,
        action,
        extension,
        summary=f'{extension.source_request.request_no} 延期申请{extension.get_status_display()}',
        after={'status': extension.status, 'review_comment': extension.review_comment},
    )
    _notify_users(
        [extension.applicant],
        '借用延期审批结果',
        f'借用单 {extension.source_request.request_no} 的延期申请已{extension.get_status_display()}。'
        + (f'审批备注：{extension.review_comment}' if extension.review_comment else ''),
        level='success' if approve else 'warning',
        request=extension.source_request,
    )
    return extension


def _process_asset(request_obj, line, actor, comment, *, return_received=True):
    asset = Asset.objects.select_for_update(of=('self',)).select_related('warehouse').get(pk=line.asset_id)
    before_status, source_warehouse, target_warehouse = asset.status, asset.warehouse, None
    holder_name, holder_company, holder_phone = _recipient_snapshot(request_obj)
    conflicting_reservation = InventoryReservation.objects.filter(
        asset=asset,
        status=InventoryReservation.Status.ACTIVE,
    ).exclude(request_line=line).select_related('request_line__request').first()
    own_reservation = InventoryReservation.objects.filter(
        asset=asset,
        request_line=line,
        status=InventoryReservation.Status.ACTIVE,
    ).exists()
    if conflicting_reservation and request_obj.request_type != WorkflowRequest.RequestType.RETURN:
        raise WorkflowError(
            f'资产 {asset.asset_code} 已被申请 '
            f'{conflicting_reservation.request_line.request.request_no} 预约。'
        )
    is_composite = bool(request_obj.composite_unit_id)
    if request_obj.request_type in OUTBOUND_REQUEST_TYPES:
        # 成品出库：组件处于"已组装"锁定态，可随成品出库。
        allowed_status = Asset.Status.ASSEMBLED if is_composite else Asset.Status.IN_STOCK
        if (
            asset.status != allowed_status
            or (
                not is_composite
                and not is_asset_available(asset, allow_reserved=own_reservation)
            )
        ):
            raise WorkflowError(f'资产 {asset.asset_code or asset.name} 已不在库，无法出库。')
        # ── 持有人归属（2026-11-20 修复）──────────────────────────────
        #
        # 旧逻辑：只要 is_quick_process 且填了接收人文本，就无条件把
        # current_holder 置空、把接收人存成 external_holder_* 文本。
        # 后果：库管代借时即使「接收人」选的是系统内账号，也会走外部文本分支，
        # 资产 current_holder 变成空——实际借用人既看不到设备，也查不到单据，
        # 系统里没有任何人能追溯设备去向（实测确认）。
        #
        # 新逻辑按「接收人是什么」分流，而不是按「是不是快速出入库」分流：
        #   1) 有 recipient 外键（系统账号）→ current_holder 落外键
        #   2) 只有文本（外部客户/工程师）→ current_holder 置空，存 external_*
        #   3) 都没有（回仓类/处置类，或申请人是实际使用人）→ 落申请人
        #
        # 注意：只有「真正出库到人」的类型才设持有人；归还/调拨/维修/报损/
        # 报废/退供应商不设，避免把报废设备挂到某个人名下。
        _HOLDER_TYPES = {
            WorkflowRequest.RequestType.BORROW,
            WorkflowRequest.RequestType.ISSUE,
            WorkflowRequest.RequestType.SALE,
        }
        if request_obj.request_type in _HOLDER_TYPES:
            if request_obj.recipient_id:
                # 系统账号接收人：落外键，让「我的借用」和资产详情都能解析到人
                asset.current_holder = request_obj.recipient
                asset.department = getattr(
                    getattr(request_obj.recipient, 'profile', None), 'department', None,
                )
                asset.external_holder_name = asset.external_holder_company = asset.external_holder_phone = ''
            elif request_obj.recipient_name or request_obj.recipient_company or request_obj.recipient_phone:
                # 外部接收人：没有账号，只能留文本
                asset.current_holder, asset.department = None, None
                asset.external_holder_name, asset.external_holder_company, asset.external_holder_phone = _recipient_snapshot(request_obj)
            else:
                # 没指定接收人：默认就是申请人本人
                asset.current_holder, asset.department = request_obj.applicant, request_obj.department
                asset.external_holder_name = asset.external_holder_company = asset.external_holder_phone = ''

        # 售出时若「持有人单位」精确匹配到已有客户档案，顺手把资产的客户关联补上，
        # 便于将来按客户维度查设备去向。匹配不到或同名多条都不关联（只保留文本），
        # 避免自动建档产出重复脏数据——这是与用户确认过的取舍。
        if (
            request_obj.request_type == WorkflowRequest.RequestType.SALE
            and not asset.customer_ref_id
        ):
            _company = asset.external_holder_company or request_obj.recipient_company
            if _company:
                matched, status = match_customer_by_name(_company)
                if matched is not None:
                    asset.customer_ref = matched
        asset.status = {WorkflowRequest.RequestType.BORROW: Asset.Status.BORROWED, WorkflowRequest.RequestType.ISSUE: Asset.Status.ISSUED, WorkflowRequest.RequestType.SALE: Asset.Status.SOLD}[request_obj.request_type]
    elif request_obj.request_type == WorkflowRequest.RequestType.RETURN:
        if asset.status not in RETURNABLE_ASSET_STATUSES:
            raise WorkflowError(
                f'资产 {asset.asset_code or asset.name} 当前为{asset.get_status_display()}，'
                '不能通过普通归还入库。'
            )
        if not return_received:
            # 差异验收：该组件未随归还收回，保持原状态（仍为借出/已组装在途），仅记录差异台账。
            InventoryTransaction.objects.create(
                request=request_obj, asset=asset, actor=actor, action=WorkflowRequest.RequestType.RETURN,
                quantity=0, business_date=request_obj.transaction_date,
                asset_status_before=before_status, asset_status_after=asset.status,
                source_warehouse=source_warehouse, target_warehouse=None,
                holder_name=holder_name, holder_company=holder_company, holder_phone=holder_phone,
                project_code=request_obj.project_code, work_order_no=request_obj.work_order_no,
                cost_amount=asset.purchase_amount, comment=f'归还差异：未收回。{comment}'.strip('。'),
            )
            return
        asset.current_holder = asset.department = None
        asset.external_holder_name = asset.external_holder_company = asset.external_holder_phone = ''
        # 成品归还：组件回到"已组装"锁定态，仍挂在成品下。
        asset.status = Asset.Status.ASSEMBLED if is_composite else Asset.Status.IN_STOCK
        if request_obj.target_warehouse_id:
            asset.warehouse, target_warehouse = request_obj.target_warehouse, request_obj.target_warehouse
        if request_obj.target_location_id:
            asset.location = request_obj.target_location
    elif request_obj.request_type == WorkflowRequest.RequestType.TRANSFER:
        if not is_asset_available(asset):
            raise WorkflowError(f'资产 {asset.asset_code} 不在库，无法调拨。')
        asset.warehouse, asset.location, target_warehouse = request_obj.target_warehouse, request_obj.target_location, request_obj.target_warehouse
    else:
        if asset.status in TERMINAL_ASSET_STATUSES:
            raise WorkflowError(f'资产 {asset.asset_code} 已处于最终状态，不能重复处理。')
        status_map = {WorkflowRequest.RequestType.REPAIR: Asset.Status.REPAIRING, WorkflowRequest.RequestType.DAMAGE: Asset.Status.DAMAGED, WorkflowRequest.RequestType.RETURN_TO_VENDOR: Asset.Status.RETURNED_TO_VENDOR, WorkflowRequest.RequestType.SCRAP: Asset.Status.SCRAPPED}
        if request_obj.request_type not in status_map:
            raise WorkflowError('不支持的资产处理类型。')
        asset.status = status_map[request_obj.request_type]
    asset.save()
    if request_obj.request_type == WorkflowRequest.RequestType.REPAIR:
        ensure_maintenance_from_workflow(
            asset=asset,
            request_obj=request_obj,
            actor=actor,
            previous_status=before_status,
        )
    InventoryTransaction.objects.create(
        request=request_obj, asset=asset, actor=actor, action=request_obj.request_type,
        quantity=1, business_date=request_obj.transaction_date,
        asset_status_before=before_status, asset_status_after=asset.status,
        source_warehouse=source_warehouse, target_warehouse=target_warehouse,
        holder_name=holder_name, holder_company=holder_company, holder_phone=holder_phone,
        project_code=request_obj.project_code, work_order_no=request_obj.work_order_no,
        cost_amount=asset.purchase_amount, comment=comment,
    )
    # 生命周期事件（R17-P1-02）：
    # 此前借出/归还/领用/报废/报损/调拨等动作只写 InventoryTransaction，
    # 资产履历（/warehouse/assets/<id>/lifecycle/）里看不到这些关键节点。
    # 这里按申请类型补一条 AssetLifecycleEvent，让「什么时候借出、谁还回来的」
    # 能在资产详情页直接追溯。
    _record_asset_lifecycle_event(
        asset=asset, request_obj=request_obj, actor=actor,
        before_status=before_status, comment=comment,
    )


def _record_asset_lifecycle_event(*, asset, request_obj, actor, before_status, comment=''):
    """为资产的出入库流转补一条生命周期事件（R17-P1-02）。

    映射规则：申请类型 → EventType + 中文标题。
    未在映射里的类型不写（避免产生无意义的噪音事件）。
    """
    from apps.inventory.models import AssetLifecycleEvent

    MAPPING = {
        WorkflowRequest.RequestType.BORROW: (
            AssetLifecycleEvent.EventType.BORROW, '借出'),
        WorkflowRequest.RequestType.RETURN: (
            AssetLifecycleEvent.EventType.RETURN, '归还'),
        WorkflowRequest.RequestType.ISSUE: (
            AssetLifecycleEvent.EventType.ISSUE, '领用'),
        WorkflowRequest.RequestType.SCRAP: (
            AssetLifecycleEvent.EventType.SCRAP, '报废'),
        WorkflowRequest.RequestType.DAMAGE: (
            AssetLifecycleEvent.EventType.DAMAGE, '报损'),
        WorkflowRequest.RequestType.TRANSFER: (
            AssetLifecycleEvent.EventType.TRANSFER, '调拨'),
        WorkflowRequest.RequestType.REPAIR: (
            AssetLifecycleEvent.EventType.MAINTENANCE, '维修'),
        WorkflowRequest.RequestType.SALE: (
            AssetLifecycleEvent.EventType.SALE, '售出'),
        WorkflowRequest.RequestType.RETURN_TO_VENDOR: (
            AssetLifecycleEvent.EventType.RETURN_TO_VENDOR, '退货给供应商'),
    }
    entry = MAPPING.get(request_obj.request_type)
    if not entry:
        return None
    event_type, action_label = entry

    holder = ''
    if asset.current_holder_id:
        holder = (asset.current_holder.get_full_name()
                  or asset.current_holder.get_username())
    elif asset.external_holder_name:
        holder = asset.external_holder_name

    parts = [f'单据 {request_obj.request_no}',
             f'状态 {before_status} → {asset.status}']
    if holder:
        parts.append(f'持有人 {holder}')
    if comment:
        parts.append(f'备注 {comment}')

    return AssetLifecycleEvent.objects.create(
        asset=asset,
        event_type=event_type,
        title=f'{action_label}：{request_obj.request_no}',
        description='；'.join(parts),
        actor=actor,
        related_model='WorkflowRequest',
        related_object_id=str(request_obj.id),
    )


def _stock_holder_for_request(request_obj):
    """耗材借还记到谁名下（与 _process_asset 的持有人规则保持一致）。

    - 借用：系统内接收人 → 接收人；外部接收人（只有文本）→ 无系统账号可挂，
      不记个人余额；公开借用单未指定接收人 → 申请人本人。
    - 归还：系统内接收人 → 接收人；快捷归还页面不收集借用人，
      无接收人时无法判定归属，返回 None（不扣任何人的余额，避免误扣库管）；
      普通自助归还单的接收人被清空，按申请人本人核销。
    """
    if request_obj.request_type == WorkflowRequest.RequestType.BORROW:
        if request_obj.recipient_id:
            return request_obj.recipient
        if request_obj.recipient_name or request_obj.recipient_company or request_obj.recipient_phone:
            return None
        return request_obj.applicant
    if request_obj.request_type == WorkflowRequest.RequestType.RETURN:
        if request_obj.recipient_id:
            return request_obj.recipient
        if request_obj.is_quick_process:
            return None
        return request_obj.applicant
    return None


def _process_stock_item(request_obj, line, actor, comment):
    stock_item = StockItem.objects.select_for_update().get(pk=line.stock_item_id)
    if request_obj.request_type not in STOCK_REQUEST_TYPES:
        raise WorkflowError('该申请类型不支持耗材配件。')
    before_quantity, source_warehouse, target_warehouse = stock_item.quantity, stock_item.warehouse, None
    other_reserved_quantity = active_stock_reservation_quantity(
        stock_item,
        exclude_request=request_obj,
    )
    if request_obj.request_type == WorkflowRequest.RequestType.TRANSFER and other_reserved_quantity:
        raise WorkflowError(f'耗材配件 {stock_item.name} 仍有 {other_reserved_quantity} {stock_item.unit} 被申请预占，暂不能调拨。')
    if request_obj.request_type in OUTBOUND_REQUEST_TYPES:
        available_quantity = stock_item.quantity - other_reserved_quantity
        if available_quantity < line.quantity:
            raise WorkflowError(f'耗材配件 {stock_item.name} 可用数量不足。')
        stock_item.quantity -= line.quantity
    elif request_obj.request_type == WorkflowRequest.RequestType.RETURN:
        stock_item.quantity += line.quantity
        if request_obj.target_warehouse_id:
            stock_item.warehouse, target_warehouse = request_obj.target_warehouse, request_obj.target_warehouse
        if request_obj.target_location_id:
            stock_item.location = request_obj.target_location
    elif request_obj.request_type == WorkflowRequest.RequestType.TRANSFER:
        stock_item.warehouse, stock_item.location, target_warehouse = request_obj.target_warehouse, request_obj.target_location, request_obj.target_warehouse
    stock_item.save()
    # R20-P2-03：快捷借出的耗材同样记个人余额与借用单，
    # 否则不会进入「我的借用」和超期提醒，归还时也无法核销。
    holder = _stock_holder_for_request(request_obj)
    if holder is not None:
        holding, _ = StockItemHolding.objects.select_for_update().get_or_create(
            stock_item=stock_item,
            holder=holder,
            defaults={'quantity': 0},
        )
        if request_obj.request_type == WorkflowRequest.RequestType.BORROW:
            holding.quantity += line.quantity
            StockItemLoan.objects.update_or_create(
                source_line=line,
                defaults={
                    'borrower': holder,
                    'stock_item': stock_item,
                    'original_quantity': line.quantity,
                    'outstanding_quantity': line.quantity,
                    'expected_return_date': request_obj.expected_return_date,
                    'status': StockItemLoan.Status.ACTIVE,
                    'returned_at': None,
                },
            )
        else:
            if holding.quantity < line.quantity:
                raise WorkflowError(f'耗材配件 {stock_item.name} 的本人可归还数量不足。')
            holding.quantity -= line.quantity
            remaining = line.quantity
            loans = StockItemLoan.objects.select_for_update().filter(
                borrower=holder,
                stock_item=stock_item,
                status=StockItemLoan.Status.ACTIVE,
                outstanding_quantity__gt=0,
            ).order_by('expected_return_date', 'created_at')
            for loan in loans:
                returned = min(loan.outstanding_quantity, remaining)
                loan.outstanding_quantity -= returned
                remaining -= returned
                update_fields = ['outstanding_quantity', 'updated_at']
                if loan.outstanding_quantity == 0:
                    loan.status = StockItemLoan.Status.RETURNED
                    loan.returned_at = timezone.now()
                    update_fields.extend(['status', 'returned_at'])
                loan.save(update_fields=update_fields)
                if remaining == 0:
                    break
        holding.save(update_fields=['quantity', 'updated_at'])
    holder_name, holder_company, holder_phone = _recipient_snapshot(request_obj)
    InventoryTransaction.objects.create(
        request=request_obj, stock_item=stock_item, actor=actor, action=request_obj.request_type,
        quantity=line.quantity, business_date=request_obj.transaction_date,
        stock_quantity_before=before_quantity, stock_quantity_after=stock_item.quantity,
        source_warehouse=source_warehouse, target_warehouse=target_warehouse,
        holder_name=holder_name, holder_company=holder_company, holder_phone=holder_phone,
        project_code=request_obj.project_code, work_order_no=request_obj.work_order_no,
        cost_amount=(stock_item.unit_cost * line.quantity) if stock_item.unit_cost is not None else None,
        comment=comment,
    )


def _sync_composite_unit_status(request_obj, missing_count=0, actor=None):
    """成品出库/归还执行完成后，同步成品设备自身状态。

    归还时若存在未收回组件（missing_count>0），成品保持"已借出"状态，
    待组件全部收回后再归还申请改为"已组装"。
    """
    if not request_obj.composite_unit_id:
        return
    # R20-P2-05：审计操作人应为实际执行人，而不是申请人。
    actor = actor or request_obj.applicant
    unit = CompositeUnit.objects.select_for_update().get(pk=request_obj.composite_unit_id)
    status_map = {
        WorkflowRequest.RequestType.BORROW: CompositeUnit.Status.BORROWED,
        WorkflowRequest.RequestType.SALE: CompositeUnit.Status.SOLD,
        WorkflowRequest.RequestType.RETURN: CompositeUnit.Status.ASSEMBLED,
    }
    new_status = status_map.get(request_obj.request_type)
    if request_obj.request_type == WorkflowRequest.RequestType.RETURN and missing_count > 0:
        new_status = CompositeUnit.Status.BORROWED  # 部分归还，成品仍视为借出
    if new_status is None or unit.status == new_status:
        return
    before = unit.status
    unit.status = new_status
    unit.save(update_fields=['status', 'updated_at'])
    record_operation(
        actor,
        'composite_unit_status_synced',
        unit,
        summary=f'成品设备 {unit} 随申请单 {request_obj.request_no} 流转为{unit.get_status_display()}' + (f'（差异：{missing_count} 件未收回）' if missing_count else ''),
        before={'status': before},
        after={'status': new_status, 'request_no': request_obj.request_no, 'missing_count': missing_count},
    )


@transaction.atomic
def process_request(request_obj: WorkflowRequest, actor, comment='', transaction_date=None, return_received_line_ids=None):
    if not can_execute_inventory(actor):
        raise WorkflowError('只有仓库人员或管理员可以执行出入库。')
    request_obj = WorkflowRequest.objects.select_for_update().get(pk=request_obj.pk)
    if request_obj.status != WorkflowRequest.Status.WAITING_WAREHOUSE:
        raise WorkflowError('只有审核通过并等待仓库处理的申请可以执行。')
    request_obj.transaction_date = _business_date(transaction_date, request_obj.transaction_date)
    _validate_target_location(request_obj)
    if not request_obj.inventory_no:
        request_obj.inventory_no = build_daily_code('IO', request_obj.transaction_date)
    request_obj.save(update_fields=['inventory_no', 'transaction_date', 'updated_at'])

    # 差异验收：归还单可逐件勾选实际收回；未勾选的组件保持借出并记录差异。
    received_set = set(return_received_line_ids) if return_received_line_ids is not None else None
    is_return = request_obj.request_type == WorkflowRequest.RequestType.RETURN
    missing_lines = []
    # 按主键排序加锁：两张申请若含相同资产但行序不同，固定加锁顺序才能
    # 避免互相等待成环。这里与 _create_outbound_reservations 的做法保持一致。
    lines = list(
        request_obj.lines.select_for_update(of=('self',)).select_related('asset', 'stock_item').order_by('id')
    )
    # R17-P2-14：空明细单不能执行。
    # 此前不校验，0 明细单会被推成 done 并分配出入库单号，
    # 但产生 0 条台账 —— 审计上「单据完成」与「实际没动任何东西」矛盾。
    if not lines:
        raise WorkflowError('该申请没有明细，无法执行出入库。请补充物品或作废该单据。')
    # 再把涉及的资产与耗材按主键顺序一次性锁定，_process_asset /
    # _process_stock_item 内部的 select_for_update 命中的是同一批已持有
    # 的行锁，不会出现交叉等待。
    asset_ids = sorted(str(line.asset_id) for line in lines if line.asset_id)
    stock_item_ids = sorted(str(line.stock_item_id) for line in lines if line.stock_item_id)
    if asset_ids:
        list(Asset.objects.select_for_update().filter(pk__in=asset_ids).order_by('id'))
    if stock_item_ids:
        list(StockItem.objects.select_for_update().filter(pk__in=stock_item_ids).order_by('id'))
    for line in lines:
        _validate_line(line, request_obj)
        if line.asset_id:
            received = not is_return or received_set is None or str(line.id) in received_set
            _process_asset(request_obj, line, actor, comment, return_received=received)
            if is_return and not received:
                missing_lines.append(line)
        else:
            _process_stock_item(request_obj, line, actor, comment)
    _sync_composite_unit_status(request_obj, missing_count=len(missing_lines), actor=actor)
    request_obj.status = WorkflowRequest.Status.DONE
    request_obj.save(update_fields=['status', 'updated_at'])
    _finish_reservations(request_obj, InventoryReservation.Status.CONSUMED)
    _log(request_obj, actor, 'process', comment)
    if missing_lines:
        missing_names = '、'.join(f'{l.asset.asset_code or l.asset.name}' for l in missing_lines)
        _log(request_obj, actor, 'process_variance', f'归还差异：{len(missing_lines)} 件未收回（{missing_names}）')
        record_operation(
            actor,
            'return_variance',
            request_obj,
            summary=f'归还单 {request_obj.request_no} 差异验收：{len(missing_lines)} 件未收回',
            after={'missing_lines': [{'asset_code': l.asset.asset_code, 'name': l.asset.name} for l in missing_lines]},
        )
        _notify_users(
            [request_obj.applicant],
            '归还存在差异',
            f'归还单 {request_obj.request_no} 验收完成，但有 {len(missing_lines)} 件组件未收回（{missing_names}），请尽快补齐或联系仓库处理。',
            level='warning',
            request=request_obj,
        )
    _notify_users([request_obj.applicant], '仓库申请已完成', f'申请 {request_obj.request_no} 已完成仓库处理。', level='success', request=request_obj)
    return request_obj


@transaction.atomic
def quick_process_request(request_obj: WorkflowRequest, actor, comment='', transaction_date=None):
    """Execute a warehouse-created transaction without an approval task."""
    if not can_execute_inventory(actor):
        raise WorkflowError('只有仓库人员或管理员可以快速出入库。')
    request_obj = WorkflowRequest.objects.select_for_update().get(pk=request_obj.pk)
    if not request_obj.is_quick_process or request_obj.status != WorkflowRequest.Status.DRAFT:
        raise WorkflowError('该单据不能按快速出入库处理。')
    if not request_obj.contact_source.strip():
        raise WorkflowError('请填写外部沟通来源。')
    request_obj.transaction_date = _business_date(transaction_date, request_obj.transaction_date)
    _validate_target_location(request_obj, require_active=True)
    if not request_obj.inventory_no:
        request_obj.inventory_no = build_daily_code('IO', request_obj.transaction_date)
    request_obj.save(update_fields=['inventory_no', 'transaction_date', 'updated_at'])
    lines = list(
        request_obj.lines.select_for_update(of=('self',))
        .select_related('asset', 'stock_item')
        .order_by('id')
    )
    asset_ids = sorted(str(line.asset_id) for line in lines if line.asset_id)
    stock_item_ids = sorted(str(line.stock_item_id) for line in lines if line.stock_item_id)
    if asset_ids:
        list(Asset.objects.select_for_update().filter(pk__in=asset_ids).order_by('id'))
    if stock_item_ids:
        list(StockItem.objects.select_for_update().filter(pk__in=stock_item_ids).order_by('id'))
    for line in lines:
        _validate_line(line, request_obj)
        if line.asset_id:
            _process_asset(request_obj, line, actor, comment)
        else:
            _process_stock_item(request_obj, line, actor, comment)
    request_obj.status = WorkflowRequest.Status.DONE
    request_obj.save(update_fields=['status', 'updated_at'])
    _log(request_obj, actor, 'process', f'快速出入库：{request_obj.contact_source}。{comment}'.strip())
    return request_obj


def _purchase_line_snapshot(source_type, source_id, quantity):
    """读取补货建议来源并生成采购草稿明细快照。"""
    try:
        quantity = int(quantity)
    except (TypeError, ValueError) as exc:
        raise WorkflowError('采购数量必须是正整数。') from exc
    if quantity < 1:
        raise WorkflowError('采购数量必须大于 0。')

    if source_type == 'item_type':
        try:
            item_type = ItemType.objects.get(pk=source_id, is_serialized=True)
        except (ItemType.DoesNotExist, ValueError) as exc:
            raise WorkflowError('所选单件资产类型不存在或已不再可用。') from exc
        assets = Asset.objects.filter(
            item_type=item_type,
            status=Asset.Status.IN_STOCK,
        ).exclude(
            reservations__status=InventoryReservation.Status.ACTIVE,
        ).select_related('warehouse', 'location')
        locations = sorted({
            ' / '.join(filter(None, [
                asset.warehouse.name if asset.warehouse else '未分配仓库',
                asset.location.code if asset.location else '未分配库位',
            ]))
            for asset in assets
        })
        return {
            'item_type': item_type,
            'stock_item': None,
            'name_snapshot': item_type.name,
            'code_snapshot': item_type.code,
            'management_mode': '单件资产',
            'quantity': quantity,
            'unit': item_type.unit,
            'reference_unit_cost': None,
            'reference_amount': None,
            'supplier_snapshot': '按具体资产供应商确认',
            'warehouse_snapshot': '；'.join(locations) or '未定位',
            'location_snapshot': '补货建议按物品类型汇总',
        }

    if source_type == 'stock_item':
        try:
            stock_item = StockItem.objects.select_related(
                'supplier_ref', 'warehouse', 'location', 'item_type',
            ).get(pk=source_id)
        except (StockItem.DoesNotExist, ValueError) as exc:
            raise WorkflowError('所选耗材配件不存在或已不再可用。') from exc
        supplier = stock_item.supplier_ref.name if stock_item.supplier_ref_id else stock_item.supplier
        unit_cost = stock_item.unit_cost
        return {
            'item_type': None,
            'stock_item': stock_item,
            'name_snapshot': stock_item.name,
            'code_snapshot': stock_item.code,
            'management_mode': '耗材配件',
            'quantity': quantity,
            'unit': stock_item.unit,
            'reference_unit_cost': unit_cost,
            'reference_amount': unit_cost * quantity if unit_cost is not None else None,
            'supplier_snapshot': supplier or '未填写',
            'warehouse_snapshot': stock_item.warehouse.name if stock_item.warehouse else '未分配仓库',
            'location_snapshot': stock_item.location.code if stock_item.location else '未分配库位',
        }

    raise WorkflowError('采购草稿包含无法识别的补货项目。')


@transaction.atomic
def create_purchase_draft(actor, selections, reason='', note=''):
    if not can_manage_inventory(actor):
        raise WorkflowError('只有具备录入与基础资料权限的账号可以创建采购草稿。')
    if not selections:
        raise WorkflowError('请至少选择一项补货项目。')

    seen_sources = set()
    for selection in selections:
        source_key = (selection.get('source_type'), str(selection.get('source_id')))
        if source_key in seen_sources:
            raise WorkflowError('同一补货项目不能重复加入采购草稿。')
        seen_sources.add(source_key)

    purchase_request = PurchaseRequest.objects.create(
        applicant=actor,
        reason=reason.strip(),
        note=note.strip(),
    )
    for selection in selections:
        snapshot = _purchase_line_snapshot(
            selection.get('source_type'),
            selection.get('source_id'),
            selection.get('quantity'),
        )
        PurchaseRequestLine.objects.create(purchase_request=purchase_request, **snapshot)
    record_operation(
        actor,
        'purchase_draft_created',
        purchase_request,
        summary=f'创建采购草稿 {purchase_request.purchase_no}',
        after={
            'line_count': purchase_request.lines.count(),
            'reason': purchase_request.reason,
            'note': purchase_request.note,
        },
    )
    return purchase_request


@transaction.atomic
def update_purchase_draft(purchase_request, actor, quantities, reason='', note=''):
    if not can_manage_inventory(actor):
        raise WorkflowError('只有具备录入与基础资料权限的账号可以编辑采购草稿。')
    purchase_request = PurchaseRequest.objects.select_for_update().get(pk=purchase_request.pk)
    if purchase_request.status != PurchaseRequest.Status.DRAFT:
        raise WorkflowError('只有采购草稿可以编辑。')
    before = {
        'reason': purchase_request.reason,
        'note': purchase_request.note,
        'lines': list(purchase_request.lines.values('id', 'name_snapshot', 'quantity')),
    }
    lines = list(purchase_request.lines.select_for_update())
    for line in lines:
        raw_quantity = quantities.get(str(line.id), quantities.get(line.id, line.quantity))
        try:
            quantity = int(raw_quantity)
        except (TypeError, ValueError) as exc:
            raise WorkflowError(f'{line.name_snapshot} 的采购数量必须是正整数。') from exc
        if quantity < 1:
            raise WorkflowError(f'{line.name_snapshot} 的采购数量必须大于 0。')
        line.quantity = quantity
        if line.reference_unit_cost is not None:
            line.reference_amount = line.reference_unit_cost * quantity
        line.save(update_fields=['quantity', 'reference_amount', 'updated_at'])
    purchase_request.reason = reason.strip()
    purchase_request.note = note.strip()
    purchase_request.save(update_fields=['reason', 'note', 'updated_at'])
    record_operation(
        actor,
        'purchase_draft_updated',
        purchase_request,
        summary=f'编辑采购草稿 {purchase_request.purchase_no}',
        before=before,
        after={
            'reason': purchase_request.reason,
            'note': purchase_request.note,
            'lines': list(purchase_request.lines.values('id', 'name_snapshot', 'quantity')),
        },
    )
    return purchase_request


@transaction.atomic
def delete_purchase_draft(purchase_request, actor):
    if not can_manage_inventory(actor):
        raise WorkflowError('只有具备录入与基础资料权限的账号可以删除采购草稿。')
    purchase_request = PurchaseRequest.objects.select_for_update().get(pk=purchase_request.pk)
    if purchase_request.status != PurchaseRequest.Status.DRAFT:
        raise WorkflowError('只有采购草稿可以删除。')
    summary = f'删除采购草稿 {purchase_request.purchase_no}'
    record_operation(
        actor,
        'purchase_draft_deleted',
        purchase_request,
        summary=summary,
        before={
            'purchase_no': purchase_request.purchase_no,
            'line_count': purchase_request.lines.count(),
        },
    )
    purchase_request.delete()


def _purchase_approver_users():
    # R20-P2-01：采购审批同样接受角色组审批人。
    return User.objects.filter(
        Q(is_superuser=True) | Q(groups__name__in=[
            'warehouse_staff', 'warehouse_admin', 'warehouse_approval',
            'warehouse_role_approver',
        ]),
        is_active=True,
    ).distinct()


@transaction.atomic
def submit_purchase_request(purchase_request, actor):
    if not can_manage_inventory(actor):
        raise WorkflowError('只有具备录入与基础资料权限的账号可以提交采购申请。')
    purchase_request = PurchaseRequest.objects.select_for_update().get(pk=purchase_request.pk)
    if purchase_request.status != PurchaseRequest.Status.DRAFT:
        raise WorkflowError('只有采购草稿可以提交审批。')
    if not purchase_request.lines.exists():
        raise WorkflowError('采购申请至少需要一项物品。')
    if not purchase_request.reason.strip():
        raise WorkflowError('提交采购申请前必须填写采购原因。')
    if purchase_request.designated_approver and (
        not purchase_request.designated_approver.is_active
        or not can_approve_workflow(purchase_request.designated_approver)
    ):
        raise WorkflowError('指定审批人不存在、已停用或没有采购审批权限。')
    now = timezone.now()
    purchase_request.status = PurchaseRequest.Status.PENDING_APPROVAL
    purchase_request.submitted_at = now
    purchase_request.decided_at = None
    purchase_request.approved_by = None
    purchase_request.approval_comment = ''
    purchase_request.save(update_fields=[
        'status', 'submitted_at', 'decided_at', 'approved_by', 'approval_comment', 'updated_at',
    ])
    record_operation(
        actor,
        'purchase_request_submitted',
        purchase_request,
        summary=f'提交采购申请 {purchase_request.purchase_no} 审批',
        after={'status': purchase_request.status, 'submitted_at': now},
    )
    recipients = [purchase_request.designated_approver] if purchase_request.designated_approver_id else _purchase_approver_users()
    _notify_purchase_users(
        recipients,
        '新的采购申请待审批',
        f'{actor.get_username()} 提交了采购申请 {purchase_request.purchase_no}，请及时处理。',
        purchase_request=purchase_request,
    )
    return purchase_request


def _check_purchase_approver(purchase_request, actor):
    if not can_approve_workflow(actor):
        raise WorkflowError('只有具备审批权限的账号可以处理采购申请。')
    if purchase_request.designated_approver_id and purchase_request.designated_approver_id != actor.id:
        raise WorkflowError('该采购申请已指定其他审批人处理。')


@transaction.atomic
def approve_purchase_request(purchase_request, actor, comment=''):
    purchase_request = PurchaseRequest.objects.select_for_update().get(pk=purchase_request.pk)
    _check_purchase_approver(purchase_request, actor)
    if purchase_request.status != PurchaseRequest.Status.PENDING_APPROVAL:
        raise WorkflowError('只有待采购审批的申请可以同意。')
    now = timezone.now()
    purchase_request.status = PurchaseRequest.Status.APPROVED
    purchase_request.approved_by = actor
    purchase_request.decided_at = now
    purchase_request.approval_comment = comment.strip()
    purchase_request.save(update_fields=['status', 'approved_by', 'decided_at', 'approval_comment', 'updated_at'])
    record_operation(
        actor,
        'purchase_request_approved',
        purchase_request,
        summary=f'通过采购申请 {purchase_request.purchase_no}',
        after={'status': purchase_request.status, 'comment': purchase_request.approval_comment},
    )
    _notify_purchase_users(
        [purchase_request.applicant],
        '采购申请已通过',
        f'采购申请 {purchase_request.purchase_no} 已通过审批，后续可进入采购订单和到货登记。',
        level='success',
        purchase_request=purchase_request,
    )
    return purchase_request


@transaction.atomic
def reject_purchase_request(purchase_request, actor, comment=''):
    purchase_request = PurchaseRequest.objects.select_for_update().get(pk=purchase_request.pk)
    _check_purchase_approver(purchase_request, actor)
    if purchase_request.status != PurchaseRequest.Status.PENDING_APPROVAL:
        raise WorkflowError('只有待采购审批的申请可以驳回。')
    if not comment.strip():
        raise WorkflowError('驳回采购申请必须填写原因。')
    now = timezone.now()
    purchase_request.status = PurchaseRequest.Status.REJECTED
    purchase_request.approved_by = actor
    purchase_request.decided_at = now
    purchase_request.approval_comment = comment.strip()
    purchase_request.save(update_fields=['status', 'approved_by', 'decided_at', 'approval_comment', 'updated_at'])
    record_operation(
        actor,
        'purchase_request_rejected',
        purchase_request,
        summary=f'驳回采购申请 {purchase_request.purchase_no}',
        after={'status': purchase_request.status, 'comment': purchase_request.approval_comment},
    )
    _notify_purchase_users(
        [purchase_request.applicant],
        '采购申请被驳回',
        f'采购申请 {purchase_request.purchase_no} 已被驳回：{purchase_request.approval_comment}',
        level='warning',
        purchase_request=purchase_request,
    )
    return purchase_request


@transaction.atomic
def reopen_purchase_request(purchase_request, actor):
    if not can_manage_inventory(actor):
        raise WorkflowError('只有具备录入与基础资料权限的账号可以重新编辑采购申请。')
    purchase_request = PurchaseRequest.objects.select_for_update().get(pk=purchase_request.pk)
    if purchase_request.status != PurchaseRequest.Status.REJECTED:
        raise WorkflowError('只有被驳回的采购申请可以重新编辑。')
    before = {'status': purchase_request.status, 'approval_comment': purchase_request.approval_comment}
    purchase_request.status = PurchaseRequest.Status.DRAFT
    purchase_request.submitted_at = None
    purchase_request.decided_at = None
    purchase_request.approved_by = None
    purchase_request.approval_comment = ''
    purchase_request.save(update_fields=[
        'status', 'submitted_at', 'decided_at', 'approved_by', 'approval_comment', 'updated_at',
    ])
    record_operation(
        actor,
        'purchase_request_reopened',
        purchase_request,
        summary=f'重新编辑采购申请 {purchase_request.purchase_no}',
        before=before,
        after={'status': purchase_request.status},
    )
    return purchase_request


def _notify_purchase_order_users(users, title: str, content: str, *, level='info', order=None):
    users = list({user.id: user for user in users if user and user.is_active}.values())
    notifications = [
        Notification(
            recipient=user,
            title=title,
            content=content,
            level=level,
            related_model='PurchaseOrder' if order else '',
            related_object_id=str(order.id) if order else '',
        )
        for user in users
    ]
    if notifications:
        Notification.objects.bulk_create(notifications)
    enqueue_users_or_group(
        users,
        title,
        content,
        idempotency_key=outbox_key('purchase-order', order.id if order else '', title, content),
    )


@transaction.atomic
def create_purchase_order(purchase_request, actor):
    """将已批准的采购申请固化为采购订单，不改变库存。"""
    if not can_manage_inventory(actor):
        raise WorkflowError('只有具备录入与基础资料权限的账号可以创建采购订单。')
    purchase_request = PurchaseRequest.objects.select_for_update().get(pk=purchase_request.pk)
    if purchase_request.status != PurchaseRequest.Status.APPROVED:
        raise WorkflowError('只有已通过审批的采购申请可以生成采购订单。')
    if hasattr(purchase_request, 'purchase_order'):
        raise WorkflowError('该采购申请已经生成采购订单。')
    lines = list(
        purchase_request.lines.select_for_update(of=('self',))
        .select_related('item_type', 'stock_item')
    )
    if not lines:
        raise WorkflowError('采购申请没有有效明细，不能生成采购订单。')

    order = PurchaseOrder.objects.create(
        purchase_request=purchase_request,
        created_by=actor,
        order_date=timezone.localdate(),
    )
    for source in lines:
        PurchaseOrderLine.objects.create(
            order=order,
            purchase_request_line=source,
            item_type=source.item_type,
            stock_item=source.stock_item,
            name_snapshot=source.name_snapshot,
            code_snapshot=source.code_snapshot,
            management_mode=source.management_mode,
            ordered_quantity=source.quantity,
            unit=source.unit,
            unit_cost=source.reference_unit_cost,
            supplier_snapshot=source.supplier_snapshot,
            note=source.note,
        )
    record_operation(
        actor,
        'purchase_order_created',
        order,
        summary=f'从采购申请 {purchase_request.purchase_no} 生成采购订单 {order.order_no}',
        after={'status': order.status, 'line_count': len(lines)},
    )
    _notify_purchase_order_users(
        [purchase_request.applicant, actor],
        '采购订单已生成',
        f'采购申请 {purchase_request.purchase_no} 已生成采购订单 {order.order_no}，请继续下达采购。',
        order=order,
    )
    return order


@transaction.atomic
def place_purchase_order(order, actor, expected_delivery_date=None, note=''):
    if not can_manage_inventory(actor):
        raise WorkflowError('只有具备录入与基础资料权限的账号可以下达采购订单。')
    order = PurchaseOrder.objects.select_for_update().get(pk=order.pk)
    if order.status != PurchaseOrder.Status.DRAFT:
        raise WorkflowError('只有待下达的采购订单可以下达。')
    order.status = PurchaseOrder.Status.ORDERED
    order.ordered_at = timezone.now()
    if expected_delivery_date is not None:
        order.expected_delivery_date = expected_delivery_date
    if note.strip():
        order.note = note.strip()
    order.save(update_fields=['status', 'ordered_at', 'expected_delivery_date', 'note', 'updated_at'])
    record_operation(
        actor,
        'purchase_order_placed',
        order,
        summary=f'下达采购订单 {order.order_no}',
        after={'status': order.status, 'expected_delivery_date': order.expected_delivery_date, 'note': order.note},
    )
    _notify_purchase_order_users(
        [order.purchase_request.applicant, order.created_by],
        '采购订单已下达',
        f'采购订单 {order.order_no} 已下达，后续可登记到货。',
        level='success',
        order=order,
    )
    return order


@transaction.atomic
def cancel_purchase_order(order, actor, reason=''):
    if not can_manage_inventory(actor):
        raise WorkflowError('只有具备录入与基础资料权限的账号可以取消采购订单。')
    order = PurchaseOrder.objects.select_for_update().get(pk=order.pk)
    if order.status not in {PurchaseOrder.Status.DRAFT, PurchaseOrder.Status.ORDERED}:
        raise WorkflowError('只有待下达或已下达且尚未到货完成的采购订单可以取消。')
    if order.receipts.exists():
        raise WorkflowError('已有到货登记的采购订单不能取消。')
    before = {'status': order.status, 'note': order.note}
    order.status = PurchaseOrder.Status.CANCELED
    order.canceled_at = timezone.now()
    if reason.strip():
        order.note = reason.strip()
    order.save(update_fields=['status', 'canceled_at', 'note', 'updated_at'])
    record_operation(actor, 'purchase_order_canceled', order, summary=f'取消采购订单 {order.order_no}', before=before, after={'status': order.status, 'note': order.note})
    _notify_purchase_order_users(
        [order.purchase_request.applicant, order.created_by],
        '采购订单已取消',
        f'采购订单 {order.order_no} 已取消。' + (f'原因：{order.note}' if order.note else ''),
        level='warning',
        order=order,
    )
    return order


def _validate_asset_profile_uniqueness(profiles):
    """校验逐件资料自身及与台账的 SN/ERP 编码冲突，返回中文错误列表。"""
    errors = []
    seen_sn, seen_code = {}, {}
    for index, profile in enumerate(profiles, start=1):
        sn = (profile.get('serial_number') or '').strip()
        code = (profile.get('asset_code') or '').strip()
        if sn:
            if sn.lower() in seen_sn:
                errors.append(f'第 {index} 件与第 {seen_sn[sn.lower()]} 件的生产厂家 SN 重复（{sn}）。')
            else:
                seen_sn[sn.lower()] = index
            if Asset.objects.filter(serial_number__iexact=sn).exists():
                errors.append(f'第 {index} 件的生产厂家 SN「{sn}」与台账已有资产重复。')
        if code:
            if code.lower() in seen_code:
                errors.append(f'第 {index} 件与第 {seen_code[code.lower()]} 件的资产编码重复（{code}）。')
            else:
                seen_code[code.lower()] = index
            if Asset.objects.filter(asset_code__iexact=code).exists():
                errors.append(f'第 {index} 件的资产编码「{code}」已被占用。')
    return errors


@transaction.atomic
def receive_purchase_order(order, actor, quantities, warehouse, location, received_date=None, note='', asset_profiles=None, client_operation_id=None, quick_operation_id=None):
    """登记一次到货，支持部分到货，并生成正式采购入库单和库存流水。

    asset_profiles：可选，{str(order_line_id): [ {serial_number, asset_code, manufacturer_barcode,
    manufacturer, model}, ... ]}，资产类明细按本次到货数量逐件补充资料；列表长度必须等于该行的
    本次到货数量。SN/ERP 资产编码会做批次内与台账全局去重校验，冲突则整批拒绝。

    client_operation_id：可选幂等键（UUID）。同一订单 + 同一键重复提交时，
    直接返回首次生成的回执，不再增加库存。用于响应丢失后的重试与双击提交。

    quick_operation_id：仅供 quick_purchase_receive 内部使用。快捷采购每次都会
    新建订单，(order, client_operation_id) 约束拦不住同 actor 同键换新订单的
    并发重复；把该键同步写到到货单的 quick_operation_id，由数据库条件唯一约束
    (received_by, quick_operation_id) 对「同 actor + 同键」做最终裁决。
    普通到货登记不传该参数，语义不变。
    """
    if not can_execute_inventory(actor):
        raise WorkflowError('只有具备出入库执行权限的账号可以登记采购到货。')
    order = PurchaseOrder.objects.select_for_update(of=('self',)).select_related('purchase_request').get(pk=order.pk)
    if client_operation_id:
        existing = PurchaseReceipt.objects.filter(
            order=order, client_operation_id=client_operation_id,
        ).first()
        if existing is not None:
            # 幂等命中：订单锁已持有，重复提交不产生任何新的库存写入。
            return existing
    if order.status not in {PurchaseOrder.Status.ORDERED, PurchaseOrder.Status.PARTIAL_RECEIVED}:
        raise WorkflowError('只有已下达或部分到货的采购订单可以登记到货。')
    warehouse = Warehouse.objects.filter(pk=getattr(warehouse, 'pk', warehouse)).first()
    location = Location.objects.filter(pk=getattr(location, 'pk', location)).first()
    if not warehouse or not location:
        raise WorkflowError('到货入库必须选择仓库和库位。')
    if location.warehouse_id != warehouse.id:
        raise WorkflowError('所选库位不属于所选仓库。')
    _assert_active_location(warehouse, location, label='入库')
    lines = list(
        order.lines.select_for_update(of=('self',))
        .select_related('item_type', 'stock_item')
    )
    normalized = {}
    for line in lines:
        raw = quantities.get(str(line.id), quantities.get(line.id, 0))
        try:
            quantity = int(raw or 0)
        except (TypeError, ValueError) as exc:
            raise WorkflowError(f'{line.name_snapshot} 的到货数量必须是整数。') from exc
        if quantity < 0:
            raise WorkflowError(f'{line.name_snapshot} 的到货数量不能为负数。')
        if quantity > line.remaining_quantity:
            raise WorkflowError(f'{line.name_snapshot} 本次最多还能到货 {line.remaining_quantity} {line.unit}。')
        normalized[line.id] = quantity
    selected = [(line, normalized[line.id]) for line in lines if normalized[line.id] > 0]
    if not selected:
        raise WorkflowError('请至少填写一项本次到货数量。')

    normalized_profiles = {}
    if asset_profiles:
        for line, quantity in selected:
            if not line.item_type_id:
                continue
            profiles = asset_profiles.get(str(line.id)) or asset_profiles.get(line.id) or []
            profiles = [dict(profile) for profile in profiles if any((profile.get(key) or '').strip() for key in ('serial_number', 'asset_code', 'manufacturer_barcode', 'manufacturer', 'model'))]
            if len(profiles) > quantity:
                raise WorkflowError(f'{line.name_snapshot} 的逐件资料（{len(profiles)} 条）超过本次到货数量（{quantity}）。')
            profile_errors = _validate_asset_profile_uniqueness(profiles)
            if profile_errors:
                raise WorkflowError(f'{line.name_snapshot} 逐件资料有误：' + '；'.join(profile_errors))
            normalized_profiles[line.id] = profiles

    # 到货日期先行归一化（2026-12-08，R15-P1-03）：
    # 视图会把表单里的字符串直接传进来，之前这里只做 `or` 兜底，
    # 于是字符串一路流到 build_daily_code() 的 f'{...:%Y%m%d}'，
    # 直接抛 "Invalid format specifier ... for object of type 'str'"。
    # 快捷采购表单默认带今天日期，等于默认路径必崩。
    # 统一用 _business_date 解析：空值回落到今天，格式错误抛出业务错误。
    received_date = _business_date(received_date, None)
    inventory_request = WorkflowRequest.objects.create(
        request_type=WorkflowRequest.RequestType.PURCHASE_RECEIPT,
        applicant=actor,
        status=WorkflowRequest.Status.DONE,
        reason=f'采购订单 {order.order_no} 到货入库',
        application_date=received_date,
        transaction_date=received_date,
        target_warehouse=warehouse,
        target_location=location,
        is_quick_process=True,
        is_hidden_by_applicant=True,
    )
    inventory_request.inventory_no = build_daily_code('IO', received_date)
    inventory_request.save(update_fields=['inventory_no', 'updated_at'])
    receipt = PurchaseReceipt.objects.create(
        order=order,
        inventory_request=inventory_request,
        received_by=actor,
        received_date=received_date,
        note=note.strip(),
        client_operation_id=client_operation_id,
        quick_operation_id=quick_operation_id,
    )
    for line, quantity in selected:
        line_before = line.received_quantity
        created_asset_ids = []
        if line.stock_item_id:
            stock_item = StockItem.objects.select_for_update().get(pk=line.stock_item_id)
            before_quantity = stock_item.quantity
            stock_item.quantity += quantity
            stock_item.warehouse = warehouse
            stock_item.location = location
            stock_item.save(update_fields=['quantity', 'warehouse', 'location', 'updated_at'])
            InventoryTransaction.objects.create(
                request=inventory_request,
                stock_item=stock_item,
                actor=actor,
                action=WorkflowRequest.RequestType.PURCHASE_RECEIPT,
                business_date=received_date,
                quantity=quantity,
                stock_quantity_before=before_quantity,
                stock_quantity_after=stock_item.quantity,
                target_warehouse=warehouse,
                cost_amount=(line.unit_cost * quantity) if line.unit_cost is not None else None,
                comment=f'采购订单 {order.order_no} 到货入库',
            )
            WorkflowRequestLine.objects.create(
                request=inventory_request,
                stock_item=stock_item,
                quantity=quantity,
                note=f'来源采购订单 {order.order_no}',
            )
        elif line.item_type_id:
            item_type = ItemType.objects.get(pk=line.item_type_id)
            profiles = normalized_profiles.get(line.id) or []
            for index in range(quantity):
                profile = profiles[index] if index < len(profiles) else {}
                asset = Asset.objects.create(
                    name=line.name_snapshot,
                    item_type=item_type,
                    warehouse=warehouse,
                    location=location,
                    status=Asset.Status.IN_STOCK,
                    purchase_amount=line.unit_cost,
                    purchase_order_no=order.order_no,
                    received_date=received_date,
                    supplier=line.supplier_snapshot,
                    serial_number=(profile.get('serial_number') or '').strip(),
                    asset_code=(profile.get('asset_code') or '').strip() or None,
                    manufacturer_barcode=(profile.get('manufacturer_barcode') or '').strip(),
                    manufacturer=(profile.get('manufacturer') or '').strip(),
                    model=(profile.get('model') or '').strip(),
                    remarks='采购到货' if profile else '采购到货待补充资产信息',
                )
                created_asset_ids.append(asset.system_asset_no)
                InventoryTransaction.objects.create(
                    request=inventory_request,
                    asset=asset,
                    actor=actor,
                    action=WorkflowRequest.RequestType.PURCHASE_RECEIPT,
                    business_date=received_date,
                    quantity=1,
                    asset_status_before='',
                    asset_status_after=asset.status,
                    target_warehouse=warehouse,
                    cost_amount=line.unit_cost,
                    comment=f'采购订单 {order.order_no} 到货入库',
                )
                WorkflowRequestLine.objects.create(
                    request=inventory_request,
                    asset=asset,
                    quantity=1,
                    note=f'来源采购订单 {order.order_no}',
                )
        else:
            raise WorkflowError(f'{line.name_snapshot} 缺少可入库的物品来源。')
        line.received_quantity += quantity
        line.save(update_fields=['received_quantity', 'updated_at'])
        PurchaseReceiptLine.objects.create(
            receipt=receipt,
            order_line=line,
            received_quantity=quantity,
            destination_warehouse=warehouse,
            destination_location=location,
            created_asset_ids=created_asset_ids,
        )
        record_operation(
            actor,
            'purchase_receipt_line_received',
            line,
            summary=f'采购订单 {order.order_no} 到货：{line.name_snapshot} {quantity} {line.unit}',
            before={'received_quantity': line_before},
            after={'received_quantity': line.received_quantity, 'asset_ids': created_asset_ids},
        )
    order.status = (
        PurchaseOrder.Status.RECEIVED
        if all(line.remaining_quantity == 0 for line in lines)
        else PurchaseOrder.Status.PARTIAL_RECEIVED
    )
    order.save(update_fields=['status', 'updated_at'])
    record_operation(
        actor,
        'purchase_receipt_created',
        receipt,
        summary=f'完成采购到货登记 {receipt.receipt_no}，关联入库单 {inventory_request.inventory_no}',
        after={'order_no': order.order_no, 'status': order.status, 'inventory_no': inventory_request.inventory_no},
    )
    _notify_purchase_order_users(
        [order.purchase_request.applicant, order.created_by, actor],
        '采购到货已登记',
        f'采购订单 {order.order_no} 已登记到货，生成入库单 {inventory_request.inventory_no}。',
        level='success',
        order=order,
    )
    return receipt


ASSET_PROFILE_FIELDS = ('serial_number', 'asset_code', 'manufacturer_barcode', 'manufacturer', 'model')
ASSET_PROFILE_LABELS = {
    'serial_number': '生产厂家 SN',
    'asset_code': '资产编码',
    'manufacturer_barcode': '生产厂家条码',
    'manufacturer': '生产厂家',
    'model': '型号',
}


def order_pending_profile_assets(order):
    """采购订单下仍缺资产资料（SN 和 ERP 编码均为空）的在库资产。"""
    order = PurchaseOrder.objects.select_related('purchase_request').get(pk=getattr(order, 'pk', order))
    return (
        Asset.objects.filter(purchase_order_no=order.order_no)
        .filter(Q(serial_number='') | Q(asset_code__isnull=True))
        .select_related('item_type', 'warehouse', 'location')
        .order_by('system_asset_no')
    )


@transaction.atomic
def bulk_update_asset_profiles(order, actor, rows):
    """按系统资产编号批量补录采购到货资产的资料。

    rows: [{system_asset_no, serial_number, asset_code, manufacturer_barcode, manufacturer, model}]
    - 只允许补录本订单到货生成的资产；
    - SN/ERP 编码与台账全局查重（排除自身），批次内也查重；
    - 任何一行冲突则整批拒绝，不产生半更新；
    - 每个被修改的资产写入操作审计和资产生命周期事件。
    返回更新的资产数量。
    """
    if not can_manage_inventory(actor):
        raise WorkflowError('只有具备录入与基础资料权限的账号可以批量补录资产资料。')
    order = PurchaseOrder.objects.get(pk=getattr(order, 'pk', order))
    if not rows:
        raise WorkflowError('没有需要补录的内容。')

    order_assets = {asset.system_asset_no: asset for asset in Asset.objects.select_for_update().filter(purchase_order_no=order.order_no)}
    normalized = []
    for index, row in enumerate(rows, start=1):
        system_no = (row.get('system_asset_no') or '').strip()
        if not system_no:
            raise WorkflowError(f'第 {index} 行缺少系统资产编号。')
        asset = order_assets.get(system_no)
        if not asset:
            raise WorkflowError(f'第 {index} 行的系统资产编号「{system_no}」不属于采购订单 {order.order_no} 的到货资产。')
        profile = {key: (row.get(key) or '').strip() for key in ASSET_PROFILE_FIELDS}
        normalized.append((index, asset, profile))

    # 批次内与台账查重（台账校验排除本批次将更新的资产）
    batch_ids = {asset.id for _, asset, _ in normalized}
    seen_sn, seen_code = {}, {}
    for index, asset, profile in normalized:
        sn, code = profile['serial_number'], profile['asset_code']
        if sn:
            if sn.lower() in seen_sn:
                raise WorkflowError(f'第 {index} 行与第 {seen_sn[sn.lower()]} 行的生产厂家 SN 重复（{sn}）。')
            seen_sn[sn.lower()] = index
            if Asset.objects.filter(serial_number__iexact=sn).exclude(id__in=batch_ids).exists():
                raise WorkflowError(f'第 {index} 行的生产厂家 SN「{sn}」与台账已有资产重复。')
        if code:
            if code.lower() in seen_code:
                raise WorkflowError(f'第 {index} 行与第 {seen_code[code.lower()]} 行的资产编码重复（{code}）。')
            seen_code[code.lower()] = index
            if Asset.objects.filter(asset_code__iexact=code).exclude(id__in=batch_ids).exists():
                raise WorkflowError(f'第 {index} 行的资产编码「{code}」已被占用。')

    from apps.inventory.models import AssetLifecycleEvent

    updated = 0
    for index, asset, profile in normalized:
        before = {key: getattr(asset, key) or '' for key in ASSET_PROFILE_FIELDS}
        changed = {key: value for key, value in profile.items() if value and value != (before[key] or '')}
        # asset_code 允许从空补录；非空改动也允许（纠错），但空值不覆盖已有值
        if not changed:
            continue
        for key, value in changed.items():
            setattr(asset, key, value if key != 'asset_code' else (value or None))
        if asset.remarks == '采购到货待补充资产信息':
            asset.remarks = '采购到货'
        asset.save()
        updated += 1
        changed_labels = '、'.join(f'{ASSET_PROFILE_LABELS[key]}={value}' for key, value in changed.items())
        record_operation(
            actor,
            'purchase_asset_profile_updated',
            asset,
            summary=f'补录采购到货资产 {asset.system_asset_no} 资料：{changed_labels}',
            before=before,
            after={key: getattr(asset, key) or '' for key in ASSET_PROFILE_FIELDS},
        )
        AssetLifecycleEvent.objects.create(
            asset=asset,
            event_type=AssetLifecycleEvent.EventType.NOTE,
            title='采购到货资料补录',
            description=f'来源采购订单 {order.order_no}；补录：{changed_labels}',
            actor=actor,
            related_model='PurchaseOrder',
            related_object_id=str(order.id),
        )
    if updated == 0:
        raise WorkflowError('所有行的资料与现有内容一致，没有需要更新的字段。')
    record_operation(
        actor,
        'purchase_asset_profiles_bulk_updated',
        order,
        summary=f'采购订单 {order.order_no} 批量补录 {updated} 件到货资产资料',
        after={'updated_count': updated},
    )
    return updated


def _quick_purchase_replay(actor, client_operation_id):
    """查找已由同一 actor 用同一键完成的快捷采购回执。

    R21-P1-09：新回执写 quick_operation_id，按 (received_by, quick_operation_id)
    查；迁移前生成的历史快捷回执没有 quick_operation_id，继续按原
    (received_by, client_operation_id) 兜底，保证旧键重放仍返回原回执。
    返回三元组或 None。
    """
    if not client_operation_id:
        return None
    related = PurchaseReceipt.objects.select_related('order', 'order__purchase_request')
    # 1) 本修复之后的新快捷回执：按 (received_by, quick_operation_id) 精确命中。
    existing = related.filter(
        received_by=actor, quick_operation_id=client_operation_id,
    ).order_by('-created_at').first()
    if existing is None:
        # 2) 迁移前的历史快捷回执（quick_operation_id 为空）：按原 actor + 键兜底。
        existing = related.filter(
            received_by=actor,
            quick_operation_id__isnull=True,
            client_operation_id=client_operation_id,
        ).order_by('-created_at').first()
    if existing is None:
        return None
    return existing.order.purchase_request, existing.order, existing


def _is_quick_operation_conflict(exc):
    """IntegrityError 是否命中 (received_by, quick_operation_id) 条件唯一约束。"""
    message = str(exc).lower()
    if 'unique_purchase_receipt_quick_operation' in message:
        return True
    # SQLite 的提示是 "UNIQUE constraint failed: workflow_purchasereceipt.received_by_id, ..."。
    return (
        'workflow_purchasereceipt' in message
        and 'quick_operation_id' in message
        and 'unique' in message
    )


def quick_purchase_receive(actor, stock_item, quantity, unit_cost, supplier_name,
                           warehouse, location, received_date=None, note='',
                           client_operation_id=None):
    """快捷采购入库（2026-12-04 新增）：一步完成采购申请→订单→入库。

    用户痛点：
      正规采购流程 6 步（补货建议→采购申请→提交→审批→下单→登记到货），
      临时买点小东西也要走 6 步，太重。

    本函数在后台自动串联完整链路，保证审计与成本可追溯：
      1. PurchaseRequest (approved)  —— 采购申请，直接标记已批准
      2. PurchaseOrder (ordered)     —— 采购订单，直接下达
      3. PurchaseReceipt             —— 到货登记
      4. InventoryTransaction        —— 入库流水（由 receive_purchase_order 内部生成）

    与正规流程的区别：
      - 跳过人工审批（由 actor 本人作为审批人承担）
      - 不生成 ApprovalTask
      - 但保留全部数据记录，报表可查

    参数：
      actor            执行人（需有出入库执行权限）
      stock_item       耗材配件
      quantity         入库数量
      unit_cost        单价（Decimal 或字符串）
      supplier_name    供应商名称（可空）
      warehouse        目标仓库
      location         目标库位
      received_date    到货日期（默认今天）
      note             备注
      client_operation_id  幂等键

    返回：
      (purchase_request, purchase_order, purchase_receipt) 三元组

    幂等（R21-P1-09）：同 actor + 同 client_operation_id 的唯一性由到货单上的
    数据库条件唯一约束 unique_purchase_receipt_quick_operation 裁决。
    整个「采购申请→订单→到货→库存/流水/通知」在同一个 transaction.atomic()
    内完成；并发败者在写入到货单时触发 IntegrityError，外层事务整体回滚
    （不留下任何半套单据/流水/通知/outbox），随后查回胜者已提交的回执返回。
    事务外的预查只用于串行重放的快速路径，不承担并发正确性。
    不传键（None）保持历史行为，不参与去重。
    """
    from decimal import Decimal, InvalidOperation

    if not can_execute_inventory(actor):
        raise WorkflowError('只有具备出入库执行权限的账号可以办理快捷入库。')
    if stock_item is None:
        raise WorkflowError('请选择要入库的耗材配件。')
    try:
        quantity = int(quantity)
    except (TypeError, ValueError) as exc:
        raise WorkflowError('入库数量必须是整数。') from exc
    if quantity <= 0:
        raise WorkflowError('入库数量必须大于 0。')
    try:
        unit_cost = Decimal(str(unit_cost or '0'))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise WorkflowError('单价必须是有效数字。') from exc
    if unit_cost < 0:
        raise WorkflowError('单价不能为负数。')
    supplier_name = (supplier_name or '').strip()
    # 到货日期同样先行归一化（R15-P1-03）：订单的 expected_delivery_date、
    # 到货记录的 received_date 与入库单号都依赖它，必须在进入事务前是 date。
    received_date = _business_date(received_date, None)
    # R20-P2-03 / R21-P1-09：快捷采购每次调用都会新建采购申请/订单，
    # 幂等键按「同一操作人 + 同一键」处理；串行重放先走预查快速路径。
    if client_operation_id:
        from uuid import UUID as _UUID

        try:
            client_operation_id = str(_UUID(str(client_operation_id)))
        except (ValueError, TypeError, AttributeError) as exc:
            raise WorkflowError('幂等键格式不正确。') from exc
        replay = _quick_purchase_replay(actor, client_operation_id)
        if replay is not None:
            return replay

    try:
        with transaction.atomic():
            # ── 1. 采购申请（已批准）──
            purchase_request = PurchaseRequest.objects.create(
                applicant=actor,
                status=PurchaseRequest.Status.APPROVED,
                reason=note or '快捷采购入库',
                note='快捷入库自动创建，跳过人工审批',
                application_date=timezone.localdate(),
                submitted_at=timezone.now(),
                approved_by=actor,
                decided_at=timezone.now(),
            )
            request_line = PurchaseRequestLine.objects.create(
                purchase_request=purchase_request,
                stock_item=stock_item,
                name_snapshot=stock_item.name,
                code_snapshot=stock_item.code,
                management_mode='stock',
                quantity=quantity,
                unit=stock_item.unit,
                supplier_snapshot=supplier_name,
                reference_unit_cost=unit_cost,
                reference_amount=unit_cost * quantity,
            )

            # ── 2. 采购订单（已下达）──
            order = PurchaseOrder.objects.create(
                purchase_request=purchase_request,
                created_by=actor,
                status=PurchaseOrder.Status.ORDERED,
                order_date=timezone.localdate(),
                expected_delivery_date=received_date or timezone.localdate(),
                ordered_at=timezone.now(),
                note='快捷入库自动创建',
            )
            order_line = PurchaseOrderLine.objects.create(
                order=order,
                purchase_request_line=request_line,
                stock_item=stock_item,
                name_snapshot=stock_item.name,
                code_snapshot=stock_item.code,
                management_mode='stock',
                ordered_quantity=quantity,
                received_quantity=0,
                unit=stock_item.unit,
                unit_cost=unit_cost,
                supplier_snapshot=supplier_name,
            )

            # ── 3. 登记到货并入库（复用现有服务）──
            # quick_operation_id 与到货单同事务写入；同 actor 同键的并发败者
            # 在这里被 (received_by, quick_operation_id) 条件唯一约束拦下。
            receipt = receive_purchase_order(
                order,
                actor,
                {str(order_line.id): quantity},
                warehouse,
                location,
                received_date=received_date,
                note=note or '快捷采购入库',
                client_operation_id=client_operation_id,
                quick_operation_id=client_operation_id if client_operation_id else None,
            )

            return purchase_request, order, receipt
    except IntegrityError as exc:
        # 外层 atomic 已整体回滚（含采购申请/订单/到货/库存/流水/审计/通知/outbox），
        # 连接不再处于 broken transaction。仅当确为本幂等约束冲突且胜者已提交时，
        # 才返回既有回执；其他完整性错误原样抛出。
        if client_operation_id and _is_quick_operation_conflict(exc):
            replay = _quick_purchase_replay(actor, client_operation_id)
            if replay is not None:
                return replay
        raise
