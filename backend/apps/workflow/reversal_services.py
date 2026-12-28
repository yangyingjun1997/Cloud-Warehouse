"""单据红冲服务（2026-12-14 M20）。

设计目标：
  已执行的业务单据出错时，不改原数据、不删记录，
  而是标记「已红冲」并生成一张红字单完成反向操作。
  这样审计链完整：原单 + 红字单 + 双向关联 + 原因 + 操作人。

本期范围（P1 两类）：
  1. 借用 / 领用单红冲 → 生成红字归还单，资产回库
  2. 采购入库单红冲 → 生成红字出库单，库存扣减

约束：
  - 仅系统管理员可红冲
  - 必须填原因（≥5 字符）
  - 已红冲不能再红冲（幂等）
  - 原单状态清空后由红字单接管
  - 全程事务 + 审计

不做：
  - 归还单红冲（P2）
  - 盘点调整红冲（P3）
  - 红冲的撤销（需新开正向单）
"""

from __future__ import annotations

from django.db import transaction
from django.utils import timezone

from apps.common.audit import record_operation
from apps.common.permissions import is_system_administrator
from apps.inventory.models import Asset, StockItem, StockItemHolding
from apps.workflow.models import (
    InventoryTransaction,
    PurchaseReceipt,
    StockItemLoan,
    WorkflowRequest,
    WorkflowRequestLine,
)


class ReversalError(Exception):
    """红冲失败（业务原因）。"""


# 可红冲的申请类型（P1）。
REVERSIBLE_REQUEST_TYPES = {
    WorkflowRequest.RequestType.BORROW,
    WorkflowRequest.RequestType.ISSUE,
}

# 不允许红冲的资产状态（已经流转到终态，红冲无意义）。
NOT_REVERSIBLE_ASSET_STATUSES = {
    Asset.Status.SCRAPPED,
    Asset.Status.SOLD,
    Asset.Status.RETURNED_TO_VENDOR,
    Asset.Status.LOST,
    Asset.Status.DISABLED,
}


def _require_admin(actor):
    if not is_system_administrator(actor):
        raise ReversalError('只有系统管理员可以执行红冲操作。')


def _require_reason(reason: str) -> str:
    reason = (reason or '').strip()
    if len(reason) < 5:
        raise ReversalError('红冲必须填写原因，且不少于 5 个字。')
    return reason


def _already_reversed(req: WorkflowRequest):
    if req.status == WorkflowRequest.Status.REVERSED:
        raise ReversalError(f'单据 {req.request_no} 已经是红冲状态，不能重复红冲。')
    if req.reversed_at is not None:
        raise ReversalError(f'单据 {req.request_no} 已有红冲记录，不能重复红冲。')


def is_reversal_generated_request(req: WorkflowRequest) -> bool:
    """本单是否由红冲生成（红字单）。

    R21-P1-01：红字单自身的 reversed_at 为空，不能靠红冲状态判断。
    申请红冲生成的红字单由原单 reverse_request 指向（即红字单的
    reversed_from 反向关系）；采购到货红冲生成的红字单由到货单
    reverse_request 指向（即红字单的 reversed_purchase_receipts 反向关系）。
    两类来源都用现有持久关系判定，不新增字段或迁移。
    """
    if not getattr(req, 'pk', None):
        return False
    if WorkflowRequest.objects.filter(reverse_request_id=req.pk).exists():
        return True
    if PurchaseReceipt.objects.filter(reverse_request_id=req.pk).exists():
        return True
    return False


def can_reverse_workflow_request(req: WorkflowRequest, actor) -> bool:
    """红冲按钮/入口可见性判定，与服务层拒绝规则共用同一身份判定。"""
    return bool(
        is_system_administrator(actor)
        and req.request_type in REVERSIBLE_REQUEST_TYPES
        and req.status == WorkflowRequest.Status.DONE
        and req.reversed_at is None
        and not is_reversal_generated_request(req)
    )


# ══════════════════════════════════════════════════════════════
# 1. 借用 / 领用单红冲
# ══════════════════════════════════════════════════════════════
@transaction.atomic
def reverse_workflow_request(request_obj: WorkflowRequest, actor, reason: str) -> WorkflowRequest:
    """红冲一张已执行的借用/领用单。

    做法：生成一张红字「归还单」，把资产收回库，
    原单标记为 REVERSED，双向关联。
    """
    _require_admin(actor)
    reason = _require_reason(reason)

    req = WorkflowRequest.objects.select_for_update().get(pk=request_obj.pk)

    if req.request_type not in REVERSIBLE_REQUEST_TYPES:
        raise ReversalError(
            f'当前只支持红冲借用/领用单，'
            f'「{req.get_request_type_display()}」不在范围内。'
        )
    if req.status != WorkflowRequest.Status.DONE:
        raise ReversalError(
            f'只有已执行完成的单据可以红冲，当前状态：{req.get_status_display()}。'
        )
    _already_reversed(req)

    lines = list(
        req.lines.select_for_update(of=('self',)).select_related('asset', 'stock_item').order_by('id')
    )
    if not lines:
        raise ReversalError('该单据没有明细，无法红冲。')

    # 校验资产状态：已被报废/售出等终态的不允许红冲
    for line in lines:
        if line.asset_id:
            asset = Asset.objects.select_for_update().get(pk=line.asset_id)
            if asset.status in NOT_REVERSIBLE_ASSET_STATUSES:
                raise ReversalError(
                    f'资产 {asset.asset_code or asset.name} 当前状态为'
                    f'「{asset.get_status_display()}」，无法红冲。'
                )

    # R21-P1-01：采购到货红冲生成的耗材红字单是 issue/done 且自身
    # reversed_at 为空，必须按红字来源关系拒绝，且发生在任何写入之前。
    # 放在既有的类型/状态/已红冲/资产终态校验之后，保留原有拒绝语义。
    if is_reversal_generated_request(req):
        raise ReversalError(
            f'单据 {req.request_no} 是红冲生成的红字单，不能再红冲。'
        )

    # ── 创建红字归还单 ──
    red = WorkflowRequest.objects.create(
        applicant=req.applicant,
        request_type=WorkflowRequest.RequestType.RETURN,
        status=WorkflowRequest.Status.DONE,
        reason=f'【红冲】{req.request_no}：{reason}',
        department=req.department,
        expected_return_date=req.expected_return_date,
        transaction_date=timezone.localdate(),
        usage_location=req.usage_location,
        project_code=req.project_code,
        work_order_no=req.work_order_no,
        customer_ref=req.customer_ref,
        supplier_ref=req.supplier_ref,
    )
    for line in lines:
        WorkflowRequestLine.objects.create(
            request=red,
            asset=line.asset,
            stock_item=line.stock_item,
            quantity=line.quantity,
        )

    # ── 逐条执行反向：资产回库 / 耗材回库 ──
    for line in lines:
        if line.asset_id:
            _reverse_asset(req, red, line, actor, reason)
        else:
            _reverse_stock(req, red, line, actor, reason)

    # ── 标记原单 ──
    req.status = WorkflowRequest.Status.REVERSED
    req.reversed_at = timezone.now()
    req.reversed_by = actor
    req.reverse_reason = reason
    req.reverse_request = red
    req.save(update_fields=[
        'status', 'reversed_at', 'reversed_by', 'reverse_reason',
        'reverse_request', 'updated_at',
    ])

    record_operation(
        actor, 'workflow_reversed', req,
        summary=f'红冲单据 {req.request_no}，生成红字单 {red.request_no}',
        before={'status': 'done'},
        after={
            'status': 'reversed',
            'reverse_request_no': red.request_no,
            'reason': reason,
            'line_count': len(lines),
        },
    )
    return red


def _reverse_asset(original, red, line, actor, reason):
    """资产反向：回到在库、清空持有人，并写库存动作台账。"""
    asset = Asset.objects.select_for_update().get(pk=line.asset_id)
    before_status = asset.status
    before_holder = asset.current_holder.get_username() if asset.current_holder else ''
    source_warehouse = asset.warehouse

    asset.status = Asset.Status.IN_STOCK
    asset.current_holder = None
    asset.department = None
    asset.external_holder_name = ''
    asset.external_holder_company = ''
    asset.external_holder_phone = ''
    asset.availability_state = Asset.AvailabilityState.AVAILABLE
    asset.save(update_fields=[
        'status', 'current_holder', 'department',
        'external_holder_name', 'external_holder_company', 'external_holder_phone',
        'availability_state', 'updated_at',
    ])

    # 生命周期事件
    from apps.inventory.models import AssetLifecycleEvent
    AssetLifecycleEvent.objects.create(
        asset=asset,
        event_type=AssetLifecycleEvent.EventType.RETURN,
        title=f'红冲归还：{original.request_no}',
        description=(f'红冲单据 {original.request_no}（红字单 {red.request_no}）；'
                     f'状态 {before_status} → in_stock；原因：{reason}'),
        actor=actor,
        related_model='WorkflowRequest',
        related_object_id=str(red.id),
    )

    # R20-P2-02：红冲必须进入库存动作台账，否则出入库记录、金额报表
    # 与资产履历对不上（原实现只写生命周期事件）。
    InventoryTransaction.objects.create(
        request=red,
        asset=asset,
        actor=actor,
        action=WorkflowRequest.RequestType.RETURN,
        business_date=red.transaction_date,
        quantity=1,
        asset_status_before=before_status,
        asset_status_after=asset.status,
        source_warehouse=source_warehouse,
        target_warehouse=asset.warehouse,
        holder_name=before_holder,
        holder_company='',
        holder_phone='',
        project_code=red.project_code,
        work_order_no=red.work_order_no,
        comment=f'红冲单据 {original.request_no}：{reason}',
    )


def _reverse_stock(original, red, line, actor, reason):
    """耗材反向：库存回加、Holding/Loan 回收，并写库存动作台账。"""
    stock = StockItem.objects.select_for_update().get(pk=line.stock_item_id)
    qty = line.quantity or 0
    before_quantity = stock.quantity

    stock.quantity += qty
    stock.save(update_fields=['quantity', 'updated_at'])

    holder = original.applicant
    if holder:
        holding = StockItemHolding.objects.select_for_update().filter(
            stock_item=stock, holder=holder,
        ).first()
        if holding:
            holding.quantity = max(holding.quantity - qty, 0)
            holding.save(update_fields=['quantity', 'updated_at'])

        # 回收借出单：只回收由本单产生的借用记录，避免误核销借用人其他单据。
        remaining = qty
        loans = StockItemLoan.objects.select_for_update().filter(
            source_line__request=original,
            borrower=holder,
            stock_item=stock,
            status=StockItemLoan.Status.ACTIVE,
            outstanding_quantity__gt=0,
        ).order_by('-created_at')
        for loan in loans:
            take = min(loan.outstanding_quantity, remaining)
            loan.outstanding_quantity -= take
            remaining -= take
            fields = ['outstanding_quantity', 'updated_at']
            if loan.outstanding_quantity == 0:
                loan.status = StockItemLoan.Status.RETURNED
                loan.returned_at = timezone.now()
                fields += ['status', 'returned_at']
            loan.save(update_fields=fields)
            if remaining == 0:
                break

    InventoryTransaction.objects.create(
        request=red,
        stock_item=stock,
        actor=actor,
        action=WorkflowRequest.RequestType.RETURN,
        business_date=red.transaction_date,
        quantity=qty,
        stock_quantity_before=before_quantity,
        stock_quantity_after=stock.quantity,
        source_warehouse=stock.warehouse,
        target_warehouse=stock.warehouse,
        holder_name=holder.get_full_name() or holder.get_username() if holder else '',
        project_code=red.project_code,
        work_order_no=red.work_order_no,
        comment=f'红冲单据 {original.request_no}：{reason}',
    )


# ══════════════════════════════════════════════════════════════
# 2. 采购入库单红冲
# ══════════════════════════════════════════════════════════════
@transaction.atomic
def reverse_purchase_receipt(receipt: PurchaseReceipt, actor, reason: str) -> WorkflowRequest:
    """红冲一张采购入库单。

    做法：生成一张红字「出库单」，把库存扣回，
    原到货单标记已红冲，双向关联。
    """
    _require_admin(actor)
    reason = _require_reason(reason)

    # R23-P1-01：inventory_request 是 null=True 的 OneToOne，select_related
    # 会生成 LEFT OUTER JOIN；PostgreSQL 不允许对可空外连接一侧加 FOR UPDATE。
    # 这里只锁到货单行（红冲只改到货单、红字单与库存/台账，不写到货单的 order
    # 或 inventory_request），既合法又保留并发重复红冲的串行化。
    rcpt = PurchaseReceipt.objects.select_for_update(
        of=('self',),
    ).select_related('order', 'inventory_request').get(pk=receipt.pk)

    if rcpt.reversed_at is not None:
        raise ReversalError(f'到货单 {rcpt.receipt_no} 已红冲，不能重复操作。')

    inv = rcpt.inventory_request
    if inv is None:
        raise ReversalError(
            f'到货单 {rcpt.receipt_no} 没有关联入库单，无法红冲（可能是历史数据）。'
        )
    if inv.status != WorkflowRequest.Status.DONE:
        raise ReversalError(
            f'关联入库单 {inv.request_no} 状态为「{inv.get_status_display()}」，不能红冲。'
        )

    lines = list(
        inv.lines.select_for_update(of=('self',)).select_related('asset', 'stock_item').order_by('id')
    )
    if not lines:
        raise ReversalError('入库单没有明细，无法红冲。')

    # ── 创建红字出库单 ──
    # 用 issue（领用出库）作为红字单类型：语义上是「把货出回去」，
    # 且 issue 是标准的出库类型，会被出库统计正确归集。
    red = WorkflowRequest.objects.create(
        applicant=inv.applicant,
        request_type=WorkflowRequest.RequestType.ISSUE,
        status=WorkflowRequest.Status.DONE,
        reason=f'【红冲】{rcpt.receipt_no}：{reason}',
        department=inv.department,
        transaction_date=timezone.localdate(),
    )
    for line in lines:
        WorkflowRequestLine.objects.create(
            request=red, asset=line.asset, stock_item=line.stock_item,
            quantity=line.quantity,
        )

    # ── 反向：扣减库存 / 资产退回，并写库存动作台账 ──
    for line in lines:
        if line.stock_item_id:
            stock = StockItem.objects.select_for_update().get(pk=line.stock_item_id)
            qty = line.quantity or 0
            before_quantity = stock.quantity
            if stock.quantity < qty:
                raise ReversalError(
                    f'耗材 {stock.name} 当前库存 {stock.quantity} 少于入库数量 {qty}，'
                    f'无法红冲（可能已被领用）。'
                )
            stock.quantity -= qty
            stock.save(update_fields=['quantity', 'updated_at'])
            InventoryTransaction.objects.create(
                request=red, stock_item=stock, actor=actor,
                action=WorkflowRequest.RequestType.ISSUE,
                business_date=red.transaction_date, quantity=qty,
                stock_quantity_before=before_quantity, stock_quantity_after=stock.quantity,
                source_warehouse=stock.warehouse, target_warehouse=stock.warehouse,
                cost_amount=(stock.unit_cost * qty) if stock.unit_cost is not None else None,
                comment=f'红冲到货单 {rcpt.receipt_no}：{reason}',
            )
        elif line.asset_id:
            asset = Asset.objects.select_for_update().get(pk=line.asset_id)
            if asset.current_holder_id or asset.status != Asset.Status.IN_STOCK:
                raise ReversalError(
                    f'资产 {asset.asset_code or asset.name} 已不在库，无法红冲入库单。'
                )
            before_status = asset.status
            asset.status = Asset.Status.RETURNED_TO_VENDOR
            asset.availability_state = Asset.AvailabilityState.UNAVAILABLE
            asset.save(update_fields=['status', 'availability_state', 'updated_at'])
            InventoryTransaction.objects.create(
                request=red, asset=asset, actor=actor,
                action=WorkflowRequest.RequestType.ISSUE,
                business_date=red.transaction_date, quantity=1,
                asset_status_before=before_status, asset_status_after=asset.status,
                source_warehouse=asset.warehouse, target_warehouse=None,
                cost_amount=asset.purchase_amount,
                comment=f'红冲到货单 {rcpt.receipt_no}：{reason}',
            )

    # ── 标记到货单 ──
    rcpt.reversed_at = timezone.now()
    rcpt.reversed_by = actor
    rcpt.reverse_reason = reason
    rcpt.reverse_request = red
    rcpt.save(update_fields=[
        'reversed_at', 'reversed_by', 'reverse_reason', 'reverse_request', 'updated_at',
    ])

    record_operation(
        actor, 'purchase_receipt_reversed', rcpt,
        summary=f'红冲到货单 {rcpt.receipt_no}，生成红字单 {red.request_no}',
        after={
            'reverse_request_no': red.request_no,
            'reason': reason,
            'line_count': len(lines),
        },
    )
    return red
