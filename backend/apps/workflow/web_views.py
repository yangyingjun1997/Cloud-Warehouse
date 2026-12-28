from datetime import date, timedelta
from uuid import UUID

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.views.decorators.http import require_POST
from django.db import OperationalError
from django.db.models import Q, Sum
from django.utils import timezone
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render

from apps.common.permissions import can_approve_workflow, can_execute_inventory, is_system_administrator, is_warehouse_operator
from apps.common.database import retry_database_operation
from apps.inventory.models import Asset, StockItem, Warehouse

from .models import ApprovalTask, InventoryReservation, LoanExtensionRequest, OfflineOperation, PurchaseRequest, StockItemLoan, WorkflowRequest, WorkflowRequestLine
from .offline_services import (
    apply_offline_operation,
    querydict_payload,
    receive_offline_operation,
    reject_offline_operation,
)
from .services import (
    ensure_approval_tasks,
    WorkflowError, approve_request, close_request_and_release_reservations,
    create_loan_extension_request, extend_request_reservation,
    hide_request_for_applicant, process_request, reject_request,
    review_loan_extension, withdraw_request,
)


def _role_label(user):
    if is_system_administrator(user):
        return '系统管理员'
    if is_warehouse_operator(user):
        return '仓库人员'
    return '普通员工'


def _base_context(user):
    return {
        'user_is_operator': is_warehouse_operator(user),
        'user_is_system_admin': is_system_administrator(user),
        'user_can_use_admin': is_system_administrator(user),
        'user_role_label': _role_label(user),
    }


def _parse_date(value):
    try:
        return date.fromisoformat(value) if value else None
    except ValueError:
        return None


@login_required
def offline_operation_sync(request):
    if request.method != 'POST':
        return JsonResponse({'ok': False, 'message': '仅支持提交离线操作。'}, status=405)
    if not can_execute_inventory(request.user):
        return JsonResponse({'ok': False, 'message': '当前账号没有离线出入库权限。'}, status=403)
    try:
        operation, created = receive_offline_operation(
            operator=request.user,
            client_operation_id=request.POST.get('client_operation_id', ''),
            client_created_at=request.POST.get('client_created_at', ''),
            payload=querydict_payload(request.POST),
        )
    except WorkflowError as exc:
        return JsonResponse({'ok': False, 'message': str(exc)}, status=400)
    return JsonResponse({
        'ok': True,
        'created': created,
        'operation_id': str(operation.id),
        'status': operation.status,
        'status_label': operation.get_status_display(),
        'message': '离线记录已送达服务器，等待仓库人员复核后执行。',
    })


@login_required
def offline_operation_list(request):
    if not can_execute_inventory(request.user):
        messages.error(request, '当前账号没有查看离线操作的权限，如需开通请联系系统管理员。')
        return redirect('home')
    if request.method == 'POST':
        operation = get_object_or_404(OfflineOperation, pk=request.POST.get('operation_id'))
        action = request.POST.get('action', '')
        try:
            if action == 'apply':
                # R17-P1-06：离线复核同样会分配出入库单号（build_daily_code），
                # 并发场景下需与审批/执行路径一致地包一层写锁重试。
                operation = retry_database_operation(
                    lambda: apply_offline_operation(operation, request.user)
                )
                if operation.status == OfflineOperation.Status.APPLIED:
                    # R17-P2-17：apply_offline_operation 内部在事务里改了
                    # resulting_request.inventory_no，但调用方手里的实例是旧的，
                    # 首次执行会显示「出入库单 None」。这里刷新关联对象。
                    _resulting = operation.resulting_request
                    if _resulting is not None:
                        _resulting.refresh_from_db(fields=['inventory_no'])
                    messages.success(
                        request,
                        f'离线记录已执行，生成出入库单 '
                        f'{_resulting.inventory_no if _resulting else "（生成中）"}。')
                else:
                    messages.error(request, f'库存状态发生冲突：{operation.error_message}')
            elif action == 'reject':
                reject_offline_operation(operation, request.user, request.POST.get('reason', ''))
                messages.success(request, '离线记录已拒绝，库存未发生变化。')
            else:
                raise WorkflowError('不支持的离线操作。')
        except WorkflowError as exc:
            messages.error(request, str(exc))
        except OperationalError as exc:
            # 并发冲突兜底（2026-12-03 R14-P1-04）
            #
            # 多人同时审批同一条申请时，SQLite 写锁冲突，
            # retry_database_operation 重试 3 次后仍失败会抛 OperationalError。
            # 之前只捕获 WorkflowError，导致这种情况直接 500。
            messages.warning(
                request,
                '系统繁忙：该申请正在被其他同事处理，请刷新页面确认最新状态后重试。',
            )
        return redirect('offline_operation_list')

    operations = OfflineOperation.objects.select_related(
        'operator', 'reviewed_by', 'resulting_request'
    )
    selected_status = request.GET.get('status', '')
    query = request.GET.get('q', '').strip()
    if selected_status:
        operations = operations.filter(status=selected_status)
    if query:
        operations = operations.filter(
            Q(operator__username__icontains=query)
            | Q(error_message__icontains=query)
            | Q(resulting_request__inventory_no__icontains=query)
        )
    operations = list(operations[:200])
    def valid_ids(key):
        values = set()
        for operation in operations:
            for item_id in operation.payload.get(key, []):
                try:
                    values.add(str(UUID(str(item_id))))
                except (TypeError, ValueError):
                    continue
        return values

    asset_ids = valid_ids('asset_ids')
    stock_item_ids = valid_ids('stock_item_ids')
    assets = {
        str(item.id): item
        for item in Asset.objects.filter(pk__in=asset_ids).select_related('warehouse', 'location')
    }
    stock_items = {
        str(item.id): item
        for item in StockItem.objects.filter(pk__in=stock_item_ids).select_related('warehouse', 'location')
    }
    request_type_labels = dict(WorkflowRequest.RequestType.choices)
    for operation in operations:
        payload = operation.payload
        value = lambda key: (payload.get(key) or [''])[0] if isinstance(payload.get(key), list) else payload.get(key, '')
        operation.request_type_label = request_type_labels.get(value('request_type'), value('request_type') or '未知类型')
        operation.item_count = len(payload.get('asset_ids', [])) + len(payload.get('stock_item_ids', []))
        operation.contact_source_label = value('contact_source') or '-'
        operation.reason_label = value('reason') or '-'
        operation.recipient_label = value('recipient_name') or '-'
        operation.project_label = value('project_code') or '-'
        operation.work_order_label = value('work_order_no') or '-'
        operation.item_rows = []
        for item_id in payload.get('asset_ids', []):
            item = assets.get(str(item_id))
            operation.item_rows.append({
                'name': item.name if item else '资产已不存在',
                'code': item.asset_code if item else str(item_id),
                'status': item.get_status_display() if item else '无法执行',
                'position': f'{item.warehouse.name if item and item.warehouse else "未分配仓库"} / {item.location.code if item and item.location else "未分配库位"}',
                'quantity': '1 件',
            })
        for item_id in payload.get('stock_item_ids', []):
            item = stock_items.get(str(item_id))
            quantity = value(f'stock_quantity_{item_id}') or '1'
            operation.item_rows.append({
                'name': item.name if item else '耗材配件已不存在',
                'code': item.code if item else str(item_id),
                'status': f'当前库存 {item.quantity} {item.unit}' if item else '无法执行',
                'position': f'{item.warehouse.name if item and item.warehouse else "未分配仓库"} / {item.location.code if item and item.location else "未分配库位"}',
                'quantity': f'{quantity} {item.unit if item else "件"}',
            })
    # 分页（2026-12-04 问题 2：全站统一分页，每页默认 50）
    from django.core.paginator import Paginator as _Paginator

    try:
        page_size = int(request.GET.get('page_size', '50'))
    except (TypeError, ValueError):
        page_size = 50
    if page_size not in (20, 50, 100):
        page_size = 50

    _paginator = _Paginator(operations, page_size)
    page_obj = _paginator.get_page(request.GET.get('page', '1'))
    operations = list(page_obj.object_list)

    _params = request.GET.copy()
    _params.pop('page', None)
    _params.pop('page_size', None)
    filter_suffix = ('&' + _params.urlencode()) if _params else ''

    return render(request, 'workflow/offline_operation_list.html', {
        **_base_context(request.user),
        'operations': operations,
        'page_obj': page_obj,
        'page_size': page_size,
        'filter_suffix': filter_suffix,
        'status_choices': OfflineOperation.Status.choices,
        'selected_status': selected_status,
        'query': query,
    })


def _filter_workflow_queryset(queryset, params, prefix=''):
    path = prefix
    line_path = f'{path}lines__'
    query = params.get('q', '').strip()
    if query:
        queryset = queryset.filter(
            Q(**{f'{path}request_no__icontains' if prefix else 'request_no__icontains': query})
            | Q(**{f'{path}inventory_no__icontains' if prefix else 'inventory_no__icontains': query})
            | Q(**{f'{path}reason__icontains' if prefix else 'reason__icontains': query})
            | Q(**{f'{path}recipient_name__icontains' if prefix else 'recipient_name__icontains': query})
            | Q(**{f'{path}project_code__icontains' if prefix else 'project_code__icontains': query})
            | Q(**{f'{path}work_order_no__icontains' if prefix else 'work_order_no__icontains': query})
            | Q(**{f'{path}applicant__username__icontains' if prefix else 'applicant__username__icontains': query})
            | Q(**{f'{line_path}asset__search_index__icontains' if prefix else 'lines__asset__search_index__icontains': query})
            | Q(**{f'{line_path}stock_item__name__icontains' if prefix else 'lines__stock_item__name__icontains': query})
            | Q(**{f'{line_path}stock_item__code__icontains' if prefix else 'lines__stock_item__code__icontains': query})
        )
    for field in ('request_type', 'status'):
        value = params.get(field, '').strip()
        if value:
            queryset = queryset.filter(**{f'{path}{field}' if prefix else field: value})
    if params.get('warehouse'):
        warehouse_lookup = f'{path}target_warehouse_id' if prefix else 'target_warehouse_id'
        asset_warehouse_lookup = f'{path}lines__asset__warehouse_id' if prefix else 'lines__asset__warehouse_id'
        stock_warehouse_lookup = f'{path}lines__stock_item__warehouse_id' if prefix else 'lines__stock_item__warehouse_id'
        queryset = queryset.filter(
            Q(**{warehouse_lookup: params['warehouse']})
            | Q(**{asset_warehouse_lookup: params['warehouse']})
            | Q(**{stock_warehouse_lookup: params['warehouse']})
        )
    for field in ('project_code', 'work_order_no'):
        if params.get(field):
            queryset = queryset.filter(**{f'{path}{field}__icontains' if prefix else f'{field}__icontains': params[field].strip()})
    for field, lookup in (
        ('application_start', 'application_date__gte'),
        ('application_end', 'application_date__lte'),
        ('return_start', 'expected_return_date__gte'),
        ('return_end', 'expected_return_date__lte'),
    ):
        parsed = _parse_date(params.get(field, ''))
        if parsed:
            queryset = queryset.filter(**{f'{path}{lookup}' if prefix else lookup: parsed})
    return queryset.distinct()


# 没有 ApprovalTask 但仍应允许仓库运营角色查看的单据状态。
# 这些状态代表单据已经走完审批（或由库管直接办理），列表里本来就可见，
# 详情页不应因为缺少任务行而 404（R15-P1-04）。
_VISIBLE_WITHOUT_TASK_STATUSES = frozenset({
    WorkflowRequest.Status.DONE,
    WorkflowRequest.Status.REJECTED,
    WorkflowRequest.Status.CANCELED,
    WorkflowRequest.Status.CLOSED,
})


def _can_view_request(user, workflow_request):
    # 「删除个人记录」只影响申请人在「我的申请」列表里是否看到它，
    # 不撤销仓库运营角色对业务单据的查看权（单据是审计凭证）。
    # 之前申请人自己隐藏的单据会在这里直接 False，而「出入库记录」仍然
    # 列出该单号，点进去就是 404（R15-P1-04 的其中一条）。
    if workflow_request.applicant_id == user.id and not workflow_request.is_hidden_by_applicant:
        return True
    if not is_warehouse_operator(user):
        return False
    task = workflow_request.approval_tasks.first()
    if workflow_request.status == WorkflowRequest.Status.WAITING_WAREHOUSE:
        return True
    if task and (task.assigned_to_id is None or task.assigned_to_id == user.id):
        return True
    # 历史单据与快捷出入库单据没有 ApprovalTask（库里 478 条申请有 273 条无任务，
    # 其中 done 208 条）。旧逻辑要求必须有任务，导致「出入库记录」「库存预警」
    # 里点单号直接 404 —— 仓管与管理员都打不开自己刚做的单据（R15-P1-04）。
    # 仓库运营角色本来就能在流水列表看到这些记录，详情页不应比列表更严：
    # 只要单据已经进入可查询的终态/已出库状态，就允许运营角色查看。
    if workflow_request.status in _VISIBLE_WITHOUT_TASK_STATUSES:
        return True
    return False


@login_required
def approval_queue(request):
    """审批与执行（2026-12-04 按用户要求简化）。

    用户明确要求：
      「我的审批只有一个表格一个tab，页面表格默认筛选所有的审批记录，
       表格内的待审批、待执行出入库、已办都用不同个状态或者颜色标记即可！
       表他妈给我整花里胡哨的，然后顶部的筛选栏不变」

    结构：
      顶部筛选栏（搜索 / 类型 / 仓库）—— 保留
      一个表格，默认显示全部记录
      状态用颜色标签区分：待审批(黄) / 待执行(蓝) / 已通过(绿) / 已驳回(灰)

    数据来源合并：
      pending_tasks             → ApprovalTask(PENDING)
      waiting_requests          → WorkflowRequest(WAITING_WAREHOUSE)
      completed_tasks           → ApprovalTask(APPROVED/REJECTED) 最近 20 条
      pending_purchase_requests → PurchaseRequest(PENDING_APPROVAL)

    Bug 修复（2026-12-04）：
      原 _filter_workflow_queryset 会把 GET 的 status 当数据库字段过滤，
      而 UI 状态筛选只是显示用，两者叠加导致其他分组被过滤成 0，
      表现为「点一次全部，数量从 199 跳到 4」。现在 UI 不再有状态筛选，
      也不再把这个参数传给筛选函数。
    """
    # R20-P2-04：日常查看队列不应写库（原实现每次 GET 都跑一次自愈写操作，
    # 并发时放大锁竞争）。只有确实存在缺失任务时才触发补建。
    if WorkflowRequest.objects.filter(
        status__in=[
            WorkflowRequest.Status.PENDING,
            WorkflowRequest.Status.WAITING_WAREHOUSE,
            WorkflowRequest.Status.APPROVED,
        ],
    ).exclude(approval_tasks__isnull=False).exists():
        ensure_approval_tasks()
    if not (can_approve_workflow(request.user) or can_execute_inventory(request.user)):
        messages.error(request, '当前账号没有仓库审批权限，如需开通请联系系统管理员。')
        return redirect('home')

    # 只把真正的筛选条件传给查询函数（去掉 status，避免与 UI 状态冲突）
    filter_params = request.GET.copy()
    filter_params.pop('status', None)
    filter_params.pop('page', None)

    def _prefetch_lines(qs, prefix=''):
        key = (prefix + 'lines__') if prefix else 'lines__'
        return qs.prefetch_related(
            key + 'asset__item_type', key + 'asset__warehouse',
            key + 'asset__location', key + 'stock_item__item_type',
            key + 'stock_item__warehouse', key + 'stock_item__location',
        )

    # ── 1. 待我审批 ──
    pending_tasks = ApprovalTask.objects.filter(
        status=ApprovalTask.Status.PENDING,
    ).filter(
        Q(assigned_to__isnull=True) | Q(assigned_to=request.user)
    ).select_related('request', 'request__applicant', 'assigned_to').order_by(
        'request__application_date', 'request__created_at',
    )
    pending_tasks = _filter_workflow_queryset(pending_tasks, filter_params, prefix='request__')

    # ── 2. 待执行出入库 ──
    waiting_requests = WorkflowRequest.objects.filter(
        status=WorkflowRequest.Status.WAITING_WAREHOUSE,
    ).select_related('applicant').order_by('application_date', 'created_at')
    waiting_requests = _filter_workflow_queryset(waiting_requests, filter_params)

    # ── 3. 近期已办（最近 20 条）──
    completed_tasks = ApprovalTask.objects.filter(
        approver=request.user,
        status__in=[ApprovalTask.Status.APPROVED, ApprovalTask.Status.REJECTED],
    ).select_related('request').order_by('-acted_at')
    completed_tasks = _filter_workflow_queryset(completed_tasks, filter_params, prefix='request__')[:20]
    completed_tasks = list(completed_tasks)

    # ── 4. 采购申请审批 ──
    #
    # 2026-12-04 修复：采购申请原先完全不走筛选函数，
    # 导致搜索 q=zzzzz 仍返回全部采购申请。
    # 这里补上与出入库申请一致的筛选语义。
    pending_purchase_requests = PurchaseRequest.objects.none()
    _purchase_type_filter = filter_params.get('request_type', '').strip()
    _has_warehouse_filter = bool(filter_params.get('warehouse', '').strip())
    # 类型筛选：选了「采购申请」或其他类型时不显示采购行
    _show_purchase_rows = (
        can_approve_workflow(request.user)
        and (not _purchase_type_filter or _purchase_type_filter == 'purchase')
        and not _has_warehouse_filter  # 采购申请无仓库归属，有仓库筛选就排除
    )
    if _show_purchase_rows:
        pending_purchase_requests = PurchaseRequest.objects.filter(
            status=PurchaseRequest.Status.PENDING_APPROVAL,
        ).filter(
            Q(designated_approver__isnull=True) | Q(designated_approver=request.user),
        )
        _pq = filter_params.get('q', '').strip()
        if _pq:
            pending_purchase_requests = pending_purchase_requests.filter(
                Q(purchase_no__icontains=_pq)
                | Q(reason__icontains=_pq)
                | Q(applicant__username__icontains=_pq)
                | Q(lines__name_snapshot__icontains=_pq)
                | Q(lines__code_snapshot__icontains=_pq)
            ).distinct()
        pending_purchase_requests = pending_purchase_requests.select_related(
            'applicant', 'designated_approver'
        ).prefetch_related('lines').order_by('application_date', 'created_at')

    # ── 5. 合并为统一列表（单表格，全部记录）+ 数据库级分页 ──
    #
    # R20-P2-04：原实现把四个来源的全部记录塞进 Python 列表再排序分页，
    # 待办越多内存与请求耗时越高。现在只把「排序键 + 主键」放进度数查询，
    # 当前页对象再按主键批量取；排序分组与原来完全一致：
    #   组 0 待审批（申请 + 采购）→ 组 1 待执行 → 组 2 近期已办。
    from django.core.paginator import Paginator as _Paginator
    from django.db.models import CharField, F, Value

    try:
        page_size = int(request.GET.get('page_size', '50'))
    except (TypeError, ValueError):
        page_size = 50
    if page_size not in (20, 50, 100):
        page_size = 50

    pending_count = pending_tasks.count()
    purchase_count = pending_purchase_requests.count()
    waiting_count = waiting_requests.count()
    completed_count = len(completed_tasks)
    total_count = pending_count + purchase_count + waiting_count + completed_count

    # union 的子查询里不能带 ORDER BY（SQLite 直接报错），排序统一放到 union 之后。
    pending_meta = pending_tasks.order_by().annotate(
        queue_kind=Value('request', output_field=CharField()),
        # 直接用 UUID 原值，不要 Cast 成 CharField：SQLite 下会变成无连字符的
        # 32 位字符串，和 str(obj.id) 对不上，导致整组行被静默丢弃。
        queue_row_id=F('request_id'),
        queue_date=F('request__application_date'),
        queue_created=F('request__created_at'),
    ).values_list('queue_kind', 'queue_row_id', 'queue_date', 'queue_created')
    purchase_meta = pending_purchase_requests.order_by().annotate(
        queue_kind=Value('purchase', output_field=CharField()),
        queue_row_id=F('id'),
        queue_date=F('application_date'),
        queue_created=F('created_at'),
    ).values_list('queue_kind', 'queue_row_id', 'queue_date', 'queue_created')
    pending_union = pending_meta.union(purchase_meta).order_by('queue_date', 'queue_created')

    def _fetch_group0(start, stop):
        meta = list(pending_union[start:stop])
        request_ids = [str(row[1]) for row in meta if row[0] == 'request']
        purchase_ids = [str(row[1]) for row in meta if row[0] == 'purchase']
        req_map = {
            str(obj.id): obj for obj in _prefetch_lines(
                WorkflowRequest.objects.filter(id__in=request_ids).select_related(
                    'applicant', 'department', 'designated_approver',
                    'target_warehouse', 'target_location',
                )
            )
        }
        purchase_map = {
            str(obj.id): obj for obj in PurchaseRequest.objects.filter(
                id__in=purchase_ids,
            ).select_related('applicant', 'designated_approver').prefetch_related('lines')
        }
        rows = []
        for kind, row_id, _date, _created in meta:
            row_id = str(row_id)
            if kind == 'request' and row_id in req_map:
                rows.append({
                    'kind': 'request', 'status_key': 'pending',
                    'request': req_map[row_id],
                })
            elif kind == 'purchase' and row_id in purchase_map:
                rows.append({
                    'kind': 'purchase', 'status_key': 'pending',
                    'purchase': purchase_map[row_id],
                })
        return rows

    def _fetch_group1(start, stop):
        return [
            {'kind': 'request', 'status_key': 'waiting_warehouse', 'request': obj}
            for obj in _prefetch_lines(waiting_requests)[start:stop]
        ]

    def _fetch_group2(start, stop):
        ordered = sorted(
            completed_tasks,
            key=lambda task: (
                task.request.application_date,
                task.request.created_at,
            ),
        )
        return [
            {
                'kind': 'request',
                'status_key': 'done' if task.status == ApprovalTask.Status.APPROVED else 'rejected',
                'request': task.request,
            }
            for task in ordered[start:stop]
        ]

    def _fetch_rows(start, stop):
        rows = []
        offset = 0
        for group_size, fetcher in (
            (pending_count + purchase_count, _fetch_group0),
            (waiting_count, _fetch_group1),
            (completed_count, _fetch_group2),
        ):
            group_start, group_end = offset, offset + group_size
            offset = group_end
            overlap_start = max(start, group_start)
            overlap_end = min(stop, group_end)
            if overlap_start < overlap_end:
                rows.extend(fetcher(overlap_start - group_start, overlap_end - group_start))
        return rows

    class _QueueSource:
        def count(self):
            return total_count

        def __getitem__(self, key):
            if not isinstance(key, slice):
                raise TypeError('审批队列只支持切片访问。')
            start, stop, _step = key.indices(total_count)
            return _fetch_rows(start, stop)

    _paginator = _Paginator(_QueueSource(), page_size)
    page_obj = _paginator.get_page(request.GET.get('page', '1'))
    unified_rows = list(page_obj.object_list)

    # 分页链接需要保留现有筛选条件（去掉 page 本身）
    _params = request.GET.copy()
    _params.pop('page', None)
    _params.pop('page_size', None)
    filter_suffix = ('&' + _params.urlencode()) if _params else ''

    return render(request, 'workflow/approval_queue.html', {
        **_base_context(request.user),
        'unified_rows': unified_rows,
        'page_obj': page_obj,
        'page_size': page_size,
        'filter_suffix': filter_suffix,
        'query': request.GET.get('q', '').strip(),
        'selected_request_type': request.GET.get('request_type', ''),
        'selected_warehouse': request.GET.get('warehouse', ''),
        'project_code': request.GET.get('project_code', ''),
        'work_order_no': request.GET.get('work_order_no', ''),
        'application_start': request.GET.get('application_start', ''),
        'application_end': request.GET.get('application_end', ''),
        'return_start': request.GET.get('return_start', ''),
        'return_end': request.GET.get('return_end', ''),
        'request_types': [c for c in WorkflowRequest.RequestType.choices
                          if c[0] != WorkflowRequest.RequestType.PURCHASE_RECEIPT],
        'warehouses': Warehouse.objects.filter(is_active=True).order_by('name'),
        'can_approve': can_approve_workflow(request.user),
        'can_execute': can_execute_inventory(request.user),
    })


def approval_batch_action(request):
    """批量审批/拒绝申请任务。"""
    if not can_approve_workflow(request.user):
        messages.error(request, '当前账号没有审批权限，如需开通请联系系统管理员。')
        return redirect('approval_queue')

    action = request.POST.get('batch_action', '').strip()
    comment = request.POST.get('batch_comment', '').strip()
    task_ids_raw = request.POST.get('task_ids', '').strip()

    if action not in {'approve', 'reject'}:
        messages.error(request, '无效的批量操作类型。')
        return redirect('approval_queue')

    if action == 'reject' and not comment:
        messages.error(request, '批量拒绝必须填写拒绝原因。')
        return redirect('approval_queue')

    if not task_ids_raw:
        messages.error(request, '请先勾选要处理的审批任务。')
        return redirect('approval_queue')

    # ApprovalTask 使用 UUID 主键。保留用户选择顺序并去重，逐项处理，
    # 这样一批中某个坏 ID、已处理任务或权限不匹配不会静默丢失。
    task_ids = []
    invalid_ids = []
    for raw_id in task_ids_raw.split(','):
        raw_id = raw_id.strip()
        if not raw_id or raw_id in {str(value) for value in task_ids}:
            continue
        try:
            task_ids.append(UUID(raw_id))
        except (ValueError, AttributeError):
            invalid_ids.append(raw_id[:80])

    if not task_ids and not invalid_ids:
        messages.error(request, '请先勾选要处理的审批任务。')
        return redirect('approval_queue')

    task_map = {
        task.id: task
        for task in ApprovalTask.objects.filter(id__in=task_ids).select_related('request')
    }
    success_count = 0
    failed = []
    for raw_id in invalid_ids:
        failed.append(f'{raw_id}: 任务编号格式错误')
    for task_id in task_ids:
        task = task_map.get(task_id)
        if task is None:
            failed.append(f'{task_id}: 任务不存在或已不可见')
            continue
        if task.status != ApprovalTask.Status.PENDING:
            failed.append(f'{task.request.request_no}: 当前已是“{task.get_status_display()}”')
            continue
        if task.assigned_to_id and task.assigned_to_id != request.user.id:
            failed.append(f'{task.request.request_no}: 当前账号无权处理')
            continue
        try:
            if action == 'approve':
                approve_request(task.request, request.user, comment=comment)
            else:
                reject_request(task.request, request.user, comment=comment)
            success_count += 1
        except WorkflowError as e:
            failed.append(f'{task.request.request_no}: {e}')
        except Exception as e:
            failed.append(f'{task.request.request_no}: 系统错误')

    if success_count:
        action_label = '批准' if action == 'approve' else '拒绝'
        messages.success(request, f'已批量{action_label} {success_count} 条申请。')
    if failed:
        messages.warning(request, f'{len(failed)} 条处理失败：' + '；'.join(failed[:3]))

    return redirect('approval_queue')


@login_required
def reservation_dashboard(request):
    if not is_warehouse_operator(request.user):
        messages.error(request, '当前账号没有仓库业务权限，如需开通请联系系统管理员。')
        return redirect('home')
    if request.method == 'POST':
        action = request.POST.get('action', '')
        try:
            if action in {'close_reservation', 'extend_reservation'}:
                request_obj = WorkflowRequest.objects.filter(pk=request.POST.get('request_id')).first()
                if not request_obj:
                    raise WorkflowError('未找到对应申请。')
                if action == 'close_reservation':
                    close_request_and_release_reservations(
                        request_obj,
                        request.user,
                        request.POST.get('reason', ''),
                    )
                    messages.success(request, '申请已关闭，全部预约库存已释放。')
                else:
                    expires_at = extend_request_reservation(
                        request_obj,
                        request.user,
                        request.POST.get('hours', 24),
                        request.POST.get('reason', ''),
                    )
                    messages.success(request, f'预约已延长至 {expires_at:%Y-%m-%d %H:%M}。')
            elif action in {'approve_extension', 'reject_extension'}:
                extension = LoanExtensionRequest.objects.filter(pk=request.POST.get('extension_id')).first()
                if not extension:
                    raise WorkflowError('未找到延期申请。')
                review_loan_extension(
                    extension,
                    request.user,
                    action == 'approve_extension',
                    request.POST.get('comment', ''),
                )
                messages.success(request, '延期申请已处理。')
            else:
                raise WorkflowError('不支持的操作。')
        except WorkflowError as exc:
            messages.error(request, str(exc))
        except OperationalError:
            messages.error(request, '数据库正在处理其他操作，请稍后重试。')
        query_string = request.POST.get('return_query', '').strip()
        return redirect(f'{request.path}?{query_string}' if query_string else request.path)

    now = timezone.now()
    reservations = InventoryReservation.objects.filter(
        status=InventoryReservation.Status.ACTIVE,
        request_line__request__status__in=[
            WorkflowRequest.Status.PENDING,
            WorkflowRequest.Status.WAITING_WAREHOUSE,
        ],
    ).select_related(
        'request_line__request__applicant', 'request_line__request__department',
        'request_line__asset__warehouse', 'request_line__asset__location',
        'request_line__stock_item__warehouse', 'request_line__stock_item__location',
    )
    query = request.GET.get('q', '').strip()
    if query:
        reservations = reservations.filter(
            Q(request_line__request__request_no__icontains=query)
            | Q(request_line__request__applicant__username__icontains=query)
            | Q(request_line__request__project_code__icontains=query)
            | Q(request_line__request__work_order_no__icontains=query)
            | Q(request_line__asset__search_index__icontains=query)
            | Q(request_line__stock_item__name__icontains=query)
            | Q(request_line__stock_item__code__icontains=query)
        )
    selected_status = request.GET.get('status', '')
    if selected_status == 'pending':
        reservations = reservations.filter(request_line__request__status=WorkflowRequest.Status.PENDING)
    elif selected_status == 'waiting':
        reservations = reservations.filter(request_line__request__status=WorkflowRequest.Status.WAITING_WAREHOUSE)
    elif selected_status == 'expiring':
        reservations = reservations.filter(expires_at__isnull=False, expires_at__lte=now + timedelta(hours=24))
    selected_warehouse = request.GET.get('warehouse', '')
    if selected_warehouse:
        reservations = reservations.filter(
            Q(request_line__asset__warehouse_id=selected_warehouse)
            | Q(request_line__stock_item__warehouse_id=selected_warehouse)
        )
    for field, lookup in (
        ('application_start', 'request_line__request__application_date__gte'),
        ('application_end', 'request_line__request__application_date__lte'),
        ('return_start', 'request_line__request__expected_return_date__gte'),
        ('return_end', 'request_line__request__expected_return_date__lte'),
    ):
        parsed = _parse_date(request.GET.get(field, ''))
        if parsed:
            reservations = reservations.filter(**{lookup: parsed})
    # 排序（2026-12-07）：表头「阶段与有效期」可切换排序
    # 默认按到期时间，?sort=expires 显式指定（保持默认行为不变）
    sort_param = request.GET.get('sort', '').strip()
    if sort_param == 'expires':
        reservations = list(reservations.order_by('expires_at', 'created_at')[:300])
    else:
        reservations = list(reservations.order_by('expires_at', 'created_at')[:300])
    for reservation in reservations:
        reservation.is_expiring = bool(
            reservation.expires_at and reservation.expires_at <= now + timedelta(hours=24)
        )

    active_asset_count = InventoryReservation.objects.filter(
        status=InventoryReservation.Status.ACTIVE,
        asset__isnull=False,
    ).count()
    active_stock_quantity = InventoryReservation.objects.filter(
        status=InventoryReservation.Status.ACTIVE,
        stock_item__isnull=False,
    ).aggregate(total=Sum('quantity'))['total'] or 0
    expiring_reservation_count = InventoryReservation.objects.filter(
        status=InventoryReservation.Status.ACTIVE,
        expires_at__isnull=False,
        expires_at__lte=now + timedelta(hours=24),
        request_line__request__status=WorkflowRequest.Status.PENDING,
    ).count()
    overdue_asset_rows = list(WorkflowRequestLine.objects.filter(
        request__request_type=WorkflowRequest.RequestType.BORROW,
        request__status=WorkflowRequest.Status.DONE,
        request__expected_return_date__lt=timezone.localdate(),
        asset__status='borrowed',
    ).select_related(
        'request__applicant', 'asset__item_type', 'asset__warehouse', 'asset__location',
    ).order_by('request__expected_return_date', 'request__applicant__username')[:100])
    overdue_stock_rows = list(StockItemLoan.objects.filter(
        status=StockItemLoan.Status.ACTIVE,
        outstanding_quantity__gt=0,
        expected_return_date__lt=timezone.localdate(),
    ).select_related(
        'borrower', 'stock_item__warehouse', 'stock_item__location', 'source_line__request',
    ).order_by('expected_return_date', 'borrower__username')[:100])
    overdue_asset_count = len(overdue_asset_rows)
    overdue_stock_quantity = sum(item.outstanding_quantity for item in overdue_stock_rows)
    pending_extensions = LoanExtensionRequest.objects.filter(
        status=LoanExtensionRequest.Status.PENDING,
    ).select_related('applicant', 'source_request').prefetch_related(
        'source_request__lines__asset', 'source_request__lines__stock_item',
    ).order_by('created_at')
    # 分页（2026-12-07 问题 3 统一）
    from django.core.paginator import Paginator as _Paginator

    try:
        page_size = int(request.GET.get('page_size', '50'))
    except (TypeError, ValueError):
        page_size = 50
    if page_size not in (20, 50, 100):
        page_size = 50

    _paginator = _Paginator(reservations, page_size)
    page_obj = _paginator.get_page(request.GET.get('page', '1'))
    reservations = list(page_obj.object_list)

    _params = request.GET.copy()
    _params.pop('page', None)
    _params.pop('page_size', None)
    filter_suffix = ('&' + _params.urlencode()) if _params else ''

    return render(request, 'workflow/reservation_dashboard.html', {
        **_base_context(request.user),
        'reservations': reservations,
        'page_obj': page_obj,
        'page_size': page_size,
        'filter_suffix': filter_suffix,
        'active_asset_count': active_asset_count,
        'active_stock_quantity': active_stock_quantity,
        'expiring_reservation_count': expiring_reservation_count,
        'sort': locals().get('sort_param', ''),
        'overdue_asset_count': overdue_asset_count,
        'overdue_stock_quantity': overdue_stock_quantity,
        'overdue_asset_rows': overdue_asset_rows,
        'overdue_stock_rows': overdue_stock_rows,
        'pending_extensions': pending_extensions,
        'can_manage_reservations': can_approve_workflow(request.user),
        'query': query,
        'selected_status': selected_status,
        'selected_warehouse': selected_warehouse,
        'warehouses': Warehouse.objects.filter(is_active=True).order_by('name'),
        'current_query': request.GET.urlencode(),
        'application_start': request.GET.get('application_start', ''),
        'application_end': request.GET.get('application_end', ''),
        'return_start': request.GET.get('return_start', ''),
        'return_end': request.GET.get('return_end', ''),
        'now': now,
    })


@login_required
def loan_extension_create(request, request_id):
    source_request = WorkflowRequest.objects.filter(
        pk=request_id,
        applicant=request.user,
        request_type=WorkflowRequest.RequestType.BORROW,
        status=WorkflowRequest.Status.DONE,
    ).first()
    if not source_request:
        raise Http404('未找到可延期的借用单。')
    if request.method != 'POST':
        return redirect('my_loans')
    try:
        create_loan_extension_request(
            source_request,
            request.user,
            request.POST.get('requested_return_date', ''),
            request.POST.get('reason', ''),
        )
        messages.success(request, '延期申请已提交，等待审批。')
    except WorkflowError as exc:
        messages.error(request, str(exc))
    except OperationalError:
        messages.error(request, '数据库正在处理其他操作，请稍后重试。')
    return redirect('my_loans')


@login_required
def workflow_detail(request, request_id):
    workflow_request = WorkflowRequest.objects.select_related(
        'applicant', 'department', 'designated_approver', 'target_warehouse', 'target_location'
    ).prefetch_related(
        'lines__asset__item_type', 'lines__asset__warehouse', 'lines__asset__location',
        'lines__stock_item__item_type', 'lines__stock_item__warehouse', 'lines__stock_item__location',
        'approval_tasks__assigned_to', 'approval_tasks__approver',
        'approval_logs__actor', 'inventory_transactions__actor',
        'inventory_transactions__asset', 'inventory_transactions__stock_item',
    ).filter(pk=request_id).first()
    if not workflow_request or not _can_view_request(request.user, workflow_request):
        raise Http404('未找到可查看的出入库申请。')
    approval_task = workflow_request.approval_tasks.first()
    can_approve = bool(
        can_approve_workflow(request.user)
        and workflow_request.status == WorkflowRequest.Status.PENDING
        and approval_task
        and (approval_task.assigned_to_id is None or approval_task.assigned_to_id == request.user.id)
    )
    can_process = bool(
        can_execute_inventory(request.user)
        and workflow_request.status == WorkflowRequest.Status.WAITING_WAREHOUSE
    )
    can_withdraw = bool(
        workflow_request.applicant_id == request.user.id
        and workflow_request.status == WorkflowRequest.Status.PENDING
    )
    can_hide = bool(
        workflow_request.applicant_id == request.user.id
        and workflow_request.status in {
            WorkflowRequest.Status.REJECTED,
            WorkflowRequest.Status.CANCELED,
            WorkflowRequest.Status.CLOSED,
        }
    )
    # M20 红冲（2026-12-14）：仅管理员，且只对已执行的借用/领用单开放。
    # R21-P1-01：红字单身份与服务层共用同一判定，红字单不显示按钮。
    from apps.workflow.reversal_services import (
        ReversalError,
        can_reverse_workflow_request,
        reverse_workflow_request,
    )
    can_reverse = can_reverse_workflow_request(workflow_request, request.user)
    if request.method == 'POST':
        action = request.POST.get('action')
        comment = request.POST.get('comment', '').strip()
        try:
            if action == 'approve' and can_approve:
                retry_database_operation(lambda: approve_request(workflow_request, request.user, comment))
                messages.success(request, '已同意该申请，审批人已自动记录为当前登录账号。')
            elif action == 'reject' and can_approve:
                retry_database_operation(lambda: reject_request(workflow_request, request.user, comment))
                messages.success(request, '已拒绝该申请，并已将原因通知申请人。')
            elif action == 'process' and can_process:
                return_received = request.POST.getlist('return_received_lines') or None
                retry_database_operation(lambda: process_request(
                    workflow_request,
                    request.user,
                    comment,
                    transaction_date=request.POST.get('transaction_date'),
                    return_received_line_ids=return_received,
                ))
                if return_received is not None and workflow_request.request_type == WorkflowRequest.RequestType.RETURN:
                    total = workflow_request.lines.filter(asset__isnull=False).count()
                    if len(return_received) < total:
                        messages.warning(request, f'出入库已执行。差异验收：{total - len(return_received)} 件组件未收回，已记录差异并通知申请人。')
                    else:
                        messages.success(request, '出入库已执行，库存动作台账已生成。')
                else:
                    messages.success(request, '出入库已执行，库存动作台账已生成。')
            elif action == 'withdraw' and can_withdraw:
                retry_database_operation(lambda: withdraw_request(workflow_request, request.user, comment))
                messages.success(request, '申请已撤回，仓库人员已收到通知。')
            elif action == 'hide' and can_hide:
                retry_database_operation(lambda: hide_request_for_applicant(workflow_request, request.user))
                messages.success(request, '申请已从“我的申请”中删除，审计记录仍由管理员保留。')
                return redirect('request_list')
            elif action == 'reverse':
                # M20：红冲已执行的借用/领用单，生成红字归还单。
                # R21-P1-01：不依赖按钮的 can_reverse 前端条件，伪造 POST
                # 也交给服务层做权限、状态、红字身份校验。
                try:
                    red = reverse_workflow_request(workflow_request, request.user, comment)
                    messages.success(
                        request,
                        f'已红冲单据 {workflow_request.request_no}，'
                        f'生成红字单 {red.request_no}，资产已回库。',
                    )
                except ReversalError as exc:
                    messages.error(request, str(exc))
                return redirect('workflow_detail', request_id=workflow_request.id)
            else:
                raise WorkflowError('当前状态不允许执行该操作。')
        except WorkflowError as exc:
            messages.error(request, str(exc))
        except OperationalError:
            messages.error(request, '数据库正在处理其他操作，请稍后重试。')
        return redirect('workflow_detail', request_id=workflow_request.id)
    return render(request, 'workflow/workflow_detail.html', {
        **_base_context(request.user),
        'workflow_request': workflow_request,
        'approval_task': approval_task,
        'can_approve': can_approve,
        'can_process': can_process,
        'can_withdraw': can_withdraw,
        'can_hide': can_hide,
        'can_reverse': can_reverse,
    })
