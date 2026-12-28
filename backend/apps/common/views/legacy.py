import re
"""资产仓库系统的 Web 页面视图集合。

说明：本文件按业务域分区（锚点注释 `# region`），后续如继续膨胀可按分区
物理拆分到 `apps/<domain>/web_views/`。当前分区：

- 通用（登录、工作台、搜索、通知、偏好设置）
- 仓库台账（warehouse_management、物品编辑、低库存、成品设备）
- 库存导入与盘点（inventory_import、inventory_check_*）
- 资产生命周期（asset_lifecycle、附件下载）
- 审批申请（request_create、request_list、快速出入库）
- 报表与导出（report_dashboard、transaction_*）
- 基础资料维护（warehouse_setup_*、permission_management）

注意：`apps.common.urls` 用 `views.<name>` 引用本文件全部函数，移动函数时
必须同步更新 URL 配置，否则会 404。
"""

# ────────────────────────────────────────────────────────────────────────────
# region 公共工具函数
# ────────────────────────────────────────────────────────────────────────────

def _build_filter_suffix(request):
    """构造分页链接需要保留的查询串（去掉 page / page_size）。

    2026-12-04 问题 2：全站统一分页后，各页面分页链接都要保留筛选条件。
    """
    params = request.GET.copy()
    params.pop('page', None)
    params.pop('page_size', None)
    query = params.urlencode()
    return ('&' + query) if query else ''


def form_context(request_type, mode):
    """为模板准备字段渲染上下文。

    与 apps.common.form_schema 配合：字段定义只写一份，
    两个入口（新建申请 / 快速出入库）共用，避免漂移。
    """
    from apps.common import form_schema

    return {
        'form_fields': form_schema.fields_for(request_type, mode),
        'form_mode': mode,
        'form_required': form_schema.required_keys(request_type, mode),
    }



def _period_suffix(get_params, skip=('period', 'page')):
    """把当前查询参数拼成 &amp; 前缀的查询串，供报表时间标签使用。

    目的：用户在报表页切换「今天 / 近 7 天 / 近 30 天 / 近一年」时，
    已选的仓库、物品类型等筛选条件不能丢。
    """
    from urllib.parse import urlencode

    parts = []
    for key, value in get_params.items():
        if key in skip:
            continue
        if not str(value).strip():
            continue
        parts.append('&amp;' + urlencode({key: value}))
    return ''.join(parts)


from django.contrib import messages
from urllib.parse import urlencode
from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.contrib.auth import logout as auth_logout
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
import base64
import csv
import json
from collections import defaultdict
from datetime import date, timedelta
from io import BytesIO
from pathlib import Path
from uuid import UUID, uuid4
from decimal import Decimal
from urllib.parse import quote, urlencode

import qrcode
from django.db import DatabaseError, IntegrityError, OperationalError, connection, transaction
from django.db.models import Case, Count, F, IntegerField, Max, Q, Sum, Value, When
from django.db.models.deletion import ProtectedError
from django.http import FileResponse, Http404, HttpResponse, JsonResponse
from django.core.paginator import Paginator
from django.contrib.auth.decorators import login_required
from django.utils import timezone
from django.db.models.functions import Coalesce, TruncDay, TruncMonth, TruncWeek, TruncYear
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_POST

from apps.common.audit import form_change_data, record_operation
from apps.common.api_throttle import client_ip_from_request, consume_scan_quota
from apps.common.database import retry_database_operation
from apps.common.consistency import build_consistency_issues
from apps.common.decorators import role_required
from apps.common.models import OperationAuditLog, SiteSettings, UserListPreference
from apps.common.settings_forms import SiteSettingsForm
from apps.common.version import release_info
from apps.common.middleware import CACHE_RESET_COOKIE, CACHE_RESET_VERSION
from apps.common.permissions import (



    PERMISSION_GROUPS, ROLE_GROUPS, can_approve_workflow, can_change_asset_domain, can_execute_inventory,
    can_import_inventory, can_manage_admin_code, can_manage_code_master, can_manage_inventory,
    can_print_asset_labels, can_correct_asset_state, can_view_financials,
    can_review_accounts,
    can_view_reports,
    is_system_administrator, is_warehouse_operator,
    employee_request_types, operator_process_types,
    OPERATOR_PROCESS_TYPES,
    can_request_type,
    HOLDER_BOUND_TYPES,
    requires_holder,
    holder_violation_message,
    is_approver_candidate,
)
from apps.common.security_audit import record_login_event
from apps.common.utils import generate_temporary_password as _generate_temporary_password
from apps.common.utils import sanitize_csv_row as _csv_safe
from apps.accounts.password_policy import validate_password_strength
from apps.accounts.models import AccountRequest, AccountSession, Department, UserProfile
from apps.accounts.system_accounts import exclude_system_accounts
from apps.accounts.username_services import suggest_username
from apps.accounts.session_services import (
    active_account_sessions,
    is_privileged_session_user,
    mark_current_session_revoked,
    register_account_session,
    revoke_account_session,
    revoke_other_account_sessions,
)
from apps.inventory.forms import (
    AssetAttachmentForm,
    AssetHandoverForm,
    AssetManagementForm,
    AssetStateCorrectionForm,
    AssetDomainChangeForm,
    CategoryManagementForm,
    CustomerManagementForm,
    ItemTypeManagementForm,
    LocationManagementForm,
    DamageApprovalForm,
    MaintenanceCreateForm,
    MaintenanceFinishForm,
    MaintenanceUpdateForm,
    ScrapApprovalForm,
    ServiceProviderManagementForm,
    StockItemManagementForm,
    SupplierManagementForm,
    ManufacturerManagementForm,
    AssetTypeCodeManagementForm,
    ProductModelCodeManagementForm,
    WarehouseManagementForm,
    ProjectManagementForm,
    WorkOrderManagementForm,
)
from apps.inventory.lifecycle_services import (
    AssetLifecycleError,
    archive_asset_attachment,
    create_damage_approval_request,
    create_handover,
    create_maintenance_record,
    create_scrap_approval_request,
    finish_handover,
    finish_maintenance_record,
    update_maintenance_record,
)
from apps.inventory.state_services import (
    AssetStateCorrectionError,
    RETURNABLE_ASSET_STATUSES,
    correct_asset_states,
)
from apps.inventory.holder_forms import AssetHolderRegistrationForm
from apps.inventory.holder_services import (
    HOLDER_REGISTRABLE_STATUSES,
    AssetHolderRegistrationError,
    register_asset_holder,
)
from apps.inventory.availability import available_asset_filter, in_warehouse_asset_filter, is_asset_available
from apps.inventory.conversion_services import (
    InventoryConversionError,
    convert_assets_to_stock,
    convert_stock_to_assets,
)
from apps.inventory.import_batch_services import create_import_batch
from apps.inventory.import_impact import describe_import_impact, estimate_import_impact
from apps.inventory.v2_import_services import (
    AssetV2ImportError,
    apply_asset_v2_import,
    build_asset_v2_template,
    export_asset_v2_workbook,
    is_asset_v2_workbook,
    parse_asset_v2_workbook,
    validate_asset_v2_records,
)
from apps.inventory.v3_import_services import (
    InventoryV3ImportError,
    apply_inventory_v3_import,
    build_inventory_v3_template,
    export_inventory_v3_workbook,
    is_inventory_v3_workbook,
    parse_inventory_v3_workbook,
    validate_inventory_v3_records,
)
from apps.inventory.basedata_import_services import (
    BasedataImportError,
    create_basedata as create_basedata_records,
    parse_basedata_workbook,
    preview_basedata,
)
from apps.inventory.import_recovery_services import (
    ControlledAssetDeletionError,
    ImportRecoveryError,
    asset_deletion_blockers,
    controlled_delete_test_asset,
    rollback_import_batch,
)
from apps.inventory.assembly_import import BomImportError, build_bom_template, import_unit_bom
from apps.inventory.assembly_services import (
    AssemblyError,
    add_components,
    create_unit,
    delete_unit,
    disassemble_unit,
    remove_component,
)
from apps.inventory.models import (
    Asset,
    AssetAttachment,
    AssetHandover,
    AssetStateCorrection,
    AssetLifecycleEvent,
    AssetNetworkEndpoint,
    AssetTypeCode,
    Category,
    ComponentLink,
    CompositeUnit,
    Customer,
    ImportBatch,
    ImportIssue,
    InventoryCheckAdjustment,
    InventoryCheckLine,
    InventoryCheckScan,
    InventoryCheckTask,
    InventoryConversion,
    ItemType,
    Location,
    Manufacturer,
    MaintenanceRecord,
    Project,
    ProductModelCode,
    ServiceProvider,
    StockItem,
    StockItemHolding,
    Warehouse,
    Supplier,
    WorkOrder,
)
from apps.inventory.code_services import AssetCodeError, apply_asset_identity, change_asset_domain
from apps.inventory.search import asset_search_query, normalize_scan_value
from apps.inventory.check_services import (
    InventoryCheckError,
    cancel_check_task,
    create_check_task,
    correct_check_line,
    reopen_check_task,
    review_check_task,
    scan_check_value,
    start_check_task,
    submit_check_task,
    preview_check_review,
    preview_check_submit,
)
from apps.inventory.check_exports import export_check_task_xlsx
from apps.notifications.models import LowStockAlert, Notification
from apps.notifications.dingtalk import dingtalk_configuration_status
from apps.workflow.models import (
    ApprovalLog,
    ApprovalTask,
    InventoryReservation,
    InventoryTransaction,
    LoanExtensionRequest,
    PurchaseRequest,
    PurchaseOrder,
    PurchaseOrderLine,
    PurchaseReceipt,
    PurchaseReceiptLine,
    ReturnReminderLog,
    StockItemLoan,
    WorkflowRequest,
    WorkflowRequestLine,
    WorkflowRequestTemplate,
    OfflineOperation,
)
from apps.workflow.services import (
    WorkflowError,
    create_purchase_draft,
    create_purchase_order,
    place_purchase_order,
    receive_purchase_order,
    cancel_purchase_order,
    delete_purchase_draft,
    approve_purchase_request,
    quick_process_request,
    quick_purchase_receive,
    reject_purchase_request,
    reopen_purchase_request,
    submit_purchase_request,
    submit_request,
    update_purchase_draft,
)

User = get_user_model()

SETUP_SECTIONS = {
    'warehouses': ('仓库', Warehouse, WarehouseManagementForm),
    'locations': ('库位', Location, LocationManagementForm),
    'categories': ('物品分类', Category, CategoryManagementForm),
    'item-types': ('物品类型', ItemType, ItemTypeManagementForm),
    'customers': ('客户资料', Customer, CustomerManagementForm),
    'suppliers': ('供应商资料', Supplier, SupplierManagementForm),
    'manufacturers': ('生产厂家资料', Manufacturer, ManufacturerManagementForm),
    'asset-type-codes': ('设备类型代码', AssetTypeCode, AssetTypeCodeManagementForm),
    'product-model-codes': ('型号与 SC 前缀', ProductModelCode, ProductModelCodeManagementForm),
    'service-providers': ('维修服务商', ServiceProvider, ServiceProviderManagementForm),
    'projects': ('项目资料', Project, ProjectManagementForm),
    'work-orders': ('工单资料', WorkOrder, WorkOrderManagementForm),
}


# 编码基础资料：这几类由仓管通过 `warehouse_code_master` 权限维护，
# 其余基础资料（仓库、库位、客户等）仍只允许系统管理员。
CODE_MASTER_SECTIONS = {'asset-type-codes', 'product-model-codes', 'manufacturers'}


def _split_choices_common(choices, common_values):
    """把 choices 分成「常用」与「更多」两组，供模板用 optgroup 渲染。

    为什么这样做（2026-12-01）：
    库存中心有 18 个资产状态、9 个位置等共 44 个筛选项，
    实习生库管记不住、甲方看不懂。用 optgroup 把高频项放前面，
    低频项收进「更多」分组，原生 HTML 即可，不需要 JS。
    """
    common = []
    more = []
    for value, label in choices:
        (common if value in common_values else more).append((value, label))
    return common, more


def _can_manage_setup_section(user, section: str) -> bool:
    """基础资料维护入口的准入判断。

    编码基础资料（设备类型、型号、厂家）本来由仓管维护，权限项是
    `warehouse_code_master`；其它基础资料仍归系统管理员。按 section 区分，
    避免仓管因为在编码页面获得准入，就顺带能改仓库、库位、客户等资料。
    """
    if is_system_administrator(user):
        return True
    if section in CODE_MASTER_SECTIONS:
        return can_manage_code_master(user)
    return False


def _preserved_query(request, exclude=None) -> str:
    """把当前页面的查询参数拼成可直接追加到相对链接后面的串。

    返回形如 `&q=robot&status=active`，永不以 `?` 开头，方便模板写成
    `?unit={{ id }}{{ unit_list_query }}`。没有需要保留的参数时返回空串。
    """
    skip = set(exclude or ())
    items = [
        (key, value)
        for key, values in request.GET.lists()
        for value in values
        if key not in skip and value != ''
    ]
    if not items:
        return ''
    return '&' + urlencode(items)


def _safe_next_url(request, param='next') -> str:
    """取出仅供站内回跳的目标地址，拒绝绝对地址和协议相对地址。

    允许两种形态：
    - `/warehouse/?tab=assets`：站内绝对路径；
    - `?tab=assets&status=in_stock` / `&tab=assets`：只带查询串，回跳到当前视图。
    以 `//`、`/\\`、`http://` 开头的值一律丢弃，避免开放重定向。
    """
    value = (request.POST.get(param) or request.GET.get(param) or '').strip()
    if not value:
        return ''
    if value[0] in '?&':
        return value
    if not value.startswith('/') or value.startswith('//') or value.startswith('/\\'):
        return ''
    return value


# ────────────────────────────────────────────────────────────────────────────
# region 资产与库存
# ────────────────────────────────────────────────────────────────────────────

def _asset_return_target(request) -> str:
    """资产保存后要跳回的地址。

    - 带整段路径的 next 直接使用；
    - 只带查询串（`&tab=assets&…`）时补回台账路径；
    - 什么都没带时退回台账首页。
    """
    value = _safe_next_url(request)
    if not value:
        return reverse('warehouse_management')
    if value[0] in '?&':
        query = value.lstrip('?&')
        return f'{reverse("warehouse_management")}?{query}' if query else reverse('warehouse_management')
    return value


def _asset_qr_image(asset) -> str:
    """Return a compact inline QR image for authenticated warehouse screens.

    仓库系统编号是本系统二维码的稳定内容。标签按 30x20mm 打印，600dpi 下
    二维码实际约 7mm，默认尺寸的位图会糊成一片，所以这里直接按打印精度
    生成，并加静区、用高纠错等级，扫描枪在仓库光线下也能读。
    """
    if not asset or not asset.system_asset_no:
        return ''
    qr = qrcode.QRCode(
        version=None,
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=10,
        border=4,
    )
    qr.add_data(asset.qr_value or asset.system_asset_no)
    qr.make(fit=True)
    image = qr.make_image(fill_color='black', back_color='white')
    buffer = BytesIO()
    image.save(buffer, format='PNG')
    return base64.b64encode(buffer.getvalue()).decode('ascii')


# ────────────────────────────────────────────────────────────────────────────
# region 健康检查与基础页面
# ────────────────────────────────────────────────────────────────────────────

def health(request):
    try:
        connection.ensure_connection()
    except DatabaseError:
        return JsonResponse({
            'status': 'unavailable',
            'service': 'warehouse-backend',
            'database': 'unavailable',
        }, status=503)
    return JsonResponse({
        'status': 'ok',
        'service': 'warehouse-backend',
        'database': 'ok',
    })


@login_required
def list_preference_save(request):
    """保存当前用户的列表展示偏好（每页条数、可选列等）。

    前端在切换 page_size 或列显示时静默 POST；下次进入同一列表时
    优先使用已保存的偏好，URL 参数仍然优先（便于分享链接）。
    """
    if request.method != 'POST':
        return JsonResponse({'ok': False, 'error': '仅支持 POST'}, status=405)
    list_key = request.POST.get('list_key', '').strip()
    if not list_key or len(list_key) > 80:
        return JsonResponse({'ok': False, 'error': 'list_key 无效'}, status=400)
    page_size = request.POST.get('page_size', '').strip()
    columns_raw = request.POST.get('columns', '').strip()
    updates = {}
    if page_size in {'50', '100', '200'}:
        updates['page_size'] = int(page_size)
    if columns_raw:
        updates['columns'] = [col.strip() for col in columns_raw.split(',') if col.strip()][:20]
    if not updates:
        return JsonResponse({'ok': False, 'error': '没有可保存的偏好项'}, status=400)
    preference, _ = UserListPreference.objects.get_or_create(
        user=request.user,
        list_key=list_key,
        defaults={'columns': []},
    )
    merged = {**preference.columns} if isinstance(preference.columns, dict) else {}
    merged.update(updates)
    preference.columns = merged
    preference.save(update_fields=['columns', 'updated_at'])
    return JsonResponse({'ok': True, 'saved': updates})


def _static_cache_version():
    """按静态资源最后修改时间生成缓存版本，避免手工改版本号漏掉。

    过去 STATIC_CACHE 是硬编码的 'warehouse-static-v5'，前端脚本改了但版本号没改时，
    用户会继续拿到旧缓存。这里取本目录静态文件的最大 mtime，任何资源更新都会自动换版本。
    取不到时退回固定值，保证 service worker 仍可注册。

    2026-12-26 R21-P2-02：源码目录必须经 staticfiles finders 定位
    （'warehouse' -> apps/common/static/warehouse），不能按本文件所在目录
    拼 'static/warehouse'（views/ 下没有静态目录，此前一直回落到 'v5'）。
    使用纳秒 mtime，同一秒内的更新也能生成不同的缓存名。
    """
    try:
        from django.contrib.staticfiles import finders

        static_dir = finders.find('warehouse')
        if static_dir and Path(static_dir).is_dir():
            latest = max(
                (path.stat().st_mtime_ns for path in Path(static_dir).rglob('*') if path.is_file()),
                default=0,
            )
        else:
            latest = 0
    except OSError:
        latest = 0
    return str(int(latest)) if latest else 'v5'


def service_worker(request):
    cache_version = _static_cache_version()
    response = HttpResponse(
        """const STATIC_CACHE = 'warehouse-static-__CACHE_VERSION__';
const STATIC_ASSETS = [
  '/static/warehouse/manifest.webmanifest',
  '/static/warehouse/icon.svg',
  '/static/warehouse/vendor/zxing-browser-0.1.5.min.js',
];
const FRESH_STATIC_PATHS = new Set([
  '/static/warehouse/scanner.js',
  '/static/warehouse/offline.js',
]);

self.addEventListener('install', event => {
  event.waitUntil(caches.open(STATIC_CACHE).then(cache => cache.addAll(STATIC_ASSETS)));
  self.skipWaiting();
});

self.addEventListener('activate', event => {
  event.waitUntil(
    caches.keys().then(keys => Promise.all(keys
      .filter(key => key.startsWith('warehouse-pages-') || (key.startsWith('warehouse-static-') && key !== STATIC_CACHE))
      .map(key => caches.delete(key))))
  );
  self.clients.claim();
});

self.addEventListener('message', event => {
  if (event.data?.type === 'CLEAR_PAGE_CACHES') {
    event.waitUntil(caches.keys().then(keys => Promise.all(
      keys.filter(key => key.startsWith('warehouse-pages-')).map(key => caches.delete(key))
    )));
  }
});

self.addEventListener('fetch', event => {
  const request = event.request;
  if (request.method !== 'GET' || new URL(request.url).origin !== self.location.origin) return;
  const url = new URL(request.url);
  if (FRESH_STATIC_PATHS.has(url.pathname)) {
    event.respondWith(fetch(request, {cache: 'no-store'}).then(response => {
      const copy = response.clone();
      caches.open(STATIC_CACHE).then(cache => cache.put(request, copy));
      return response;
    }).catch(() => caches.match(request)));
    return;
  }
  if (url.pathname.startsWith('/static/')) {
    event.respondWith(caches.match(request).then(cached => cached || fetch(request).then(response => {
      const copy = response.clone();
      caches.open(STATIC_CACHE).then(cache => cache.put(request, copy));
      return response;
    })));
    return;
  }
});
""".replace('__CACHE_VERSION__', cache_version),
        content_type='application/javascript',
    )
    response['Cache-Control'] = 'no-cache'
    return response


@login_required
def logout_view(request):
    if request.method != 'POST':
        return redirect('home')
    username = request.user.get_username()
    client_ip = client_ip_from_request(request)

    def logout_and_record():
        with transaction.atomic():
            mark_current_session_revoked(request)
            record_login_event(
                event_type='logout_succeeded',
                username=username,
                client_ip=client_ip,
            )
            auth_logout(request)

    try:
        retry_database_operation(logout_and_record)
    except DatabaseError:
        messages.error(request, '退出登录时数据库繁忙，请稍后重试。')
        return redirect('home')
    return redirect('login')


# ────────────────────────────────────────────────────────────────────────────
# region 账号与权限
# ────────────────────────────────────────────────────────────────────────────

@login_required
def account_session_list(request):
    current_session = register_account_session(request, request.user)
    if request.method == 'POST':
        action = request.POST.get('action', '')
        if action == 'revoke_others':
            count = revoke_other_account_sessions(request=request, actor=request.user)
            if count:
                messages.success(request, f'已退出其他 {count} 个设备。')
            else:
                messages.info(request, '没有其他有效登录设备。')
            return redirect('account_session_list')
        if action == 'revoke':
            target = get_object_or_404(
                AccountSession,
                pk=request.POST.get('session_id'),
                user=request.user,
                revoked_at__isnull=True,
            )
            if target.session_key == request.session.session_key:
                messages.error(request, '当前设备请使用“退出登录”，不能在这里撤销。')
                return redirect('account_session_list')
            revoke_account_session(
                actor=request.user,
                account_session=target,
                client_ip=client_ip_from_request(request),
            )
            messages.success(request, '指定设备已退出登录。')
            return redirect('account_session_list')
        messages.error(request, '无法识别的会话操作。')
        return redirect('account_session_list')

    sessions = list(active_account_sessions(request.user))
    for item in sessions:
        item.is_current = item.session_key == request.session.session_key
    return render(request, 'account_sessions.html', {
        'account_sessions': sessions,
        'current_account_session': current_session,
        'session_limit_enabled': is_privileged_session_user(request.user),
        'session_limit': settings.PRIVILEGED_MAX_ACTIVE_SESSIONS,
    })


@login_required
def account_profile(request):
    """Allow a user to maintain only the display name used by the UI."""
    profile = UserProfile.objects.filter(user=request.user).select_related('department').first()
    if request.method == 'POST':
        display_name = ' '.join(request.POST.get('display_name', '').split())
        # 手机号（2026-12-03）：借用/领用需要联系人电话，
        # 此前页面没有输入框，用户无处登记。
        phone = ' '.join(request.POST.get('phone', '').split())
        if len(display_name) > 50:
            messages.error(request, '中文姓名最多填写 50 个字符。')
            return redirect('account_profile')
        if phone and not re.fullmatch(r'[0-9+\-() ]{5,32}', phone):
            messages.error(
                request,
                '手机号格式不正确，只能包含数字、+、-、() 和空格，长度 5-32 位。',
            )
            return redirect('account_profile')

        before_name = request.user.get_full_name()
        changed = []
        request.user.first_name = display_name
        request.user.last_name = ''
        request.user.save(update_fields=['first_name', 'last_name'])

        # R20-P1-05：没有 UserProfile 行的账号（历史导入、异常建号）此前
        # 只改姓名，手机号被静默丢弃却提示「已保存」。这里补建档案行，
        # 保证手机号真正落库，借用/领用流程可直接取用。
        if profile is None:
            profile = UserProfile.objects.create(user=request.user)
            changed.append('已补充账号资料')

        if before_name != display_name:
            changed.append(f'姓名 {before_name or "(空)"} → {display_name}')

        if profile:
            before_phone = profile.phone or ''
            if before_phone != phone:
                profile.phone = phone
                profile.save(update_fields=['phone'])
                changed.append(f'手机号 {before_phone or "(空)"} → {phone or "(空)"}')

        if changed:
            record_operation(
                request.user,
                'account_profile_updated',
                request.user,
                summary='用户更新个人资料：' + '；'.join(changed),
                before={'display_name': before_name},
                after={'display_name': display_name},
            )
        messages.success(request, '个人资料已保存。')
        return redirect('account_profile')
    return render(request, 'account_profile.html', {
        'profile': profile,
        'display_name': request.user.get_full_name().strip(),
        'phone': profile.phone if profile else '',
        'dingtalk_bound': bool(profile and profile.is_dingtalk_bound and profile.dingtalk_user_id),
        'dingtalk_bound_at': profile.dingtalk_bound_at if profile else None,
    })


def _user_role_label(user, is_operator: bool, is_system_admin: bool) -> str:
    """按实际角色组给出中文标签（R17-P3-05）。

    此前只读/报表/审批三类角色都统一显示「仓库人员」，
    与「只读访客」的实际权限定位不符，用户会误判自己能做什么。

    优先级：超管 > 管理员 > 细粒度角色 > 粗粒度运营 > 后台 > 普通员工。
    """
    if is_system_admin or user.is_superuser:
        return '系统管理员'
    held = set(user.groups.values_list('name', flat=True))

    # 细粒度角色组（2026-11-23 引入的 4 个角色聚合）
    ROLE_LABELS = {
        'warehouse_role_viewer': '只读访客',
        'warehouse_role_editor': '录入人员',
        'warehouse_role_operator': '执行人员',
        'warehouse_role_approver': '审批人员',
    }
    for group, label in ROLE_LABELS.items():
        if group in held:
            return label

    if is_operator:
        return '仓库人员'
    if user.is_staff:
        return '后台人员'
    return '普通员工'


def _get_by_uuid(model, value):
    normalized = _normalized_uuid(value)
    if not normalized:
        return None
    return model.objects.filter(pk=normalized).first()


def _normalized_uuid(value):
    if not value:
        return ''
    try:
        return str(UUID(str(value)))
    except (TypeError, ValueError, AttributeError):
        return ''


def _unique_uuid_values(values):
    result = []
    for value in values:
        normalized = _normalized_uuid(value)
        if not normalized:
            continue
        if normalized not in result:
            result.append(normalized)
    return result


def _selection_values(request):
    source = request.POST if request.method == 'POST' else request.GET
    asset_values = source.getlist('asset_ids')
    stock_values = source.getlist('stock_item_ids')
    # Keep the original single-item payload working for old bookmarks and clients.
    if not asset_values and source.get('asset_id'):
        asset_values = [source.get('asset_id')]
    if not stock_values and source.get('stock_item_id'):
        stock_values = [source.get('stock_item_id')]
    return _unique_uuid_values(asset_values), _unique_uuid_values(stock_values)


# ────────────────────────────────────────────────────────────────────────────
# region 申请与审批
# ────────────────────────────────────────────────────────────────────────────

def _load_selected_items(request):
    asset_ids, stock_item_ids = _selection_values(request)
    unit_ids = _unique_uuid_values(
        (request.POST if request.method == 'POST' else request.GET).getlist('unit_ids')
    )
    assets_by_id = {
        str(item.id): item
        for item in Asset.objects.select_related(
            'item_type', 'warehouse', 'location', 'current_holder'
        ).filter(pk__in=asset_ids)
    }
    stock_items_by_id = {
        str(item.id): item
        for item in StockItem.objects.select_related(
            'item_type', 'warehouse', 'location'
        ).filter(pk__in=stock_item_ids)
    }
    units_by_id = {
        str(item.id): item
        for item in CompositeUnit.objects.select_related('customer').filter(pk__in=unit_ids)
    }
    selected_assets = [assets_by_id[item_id] for item_id in asset_ids if item_id in assets_by_id]
    selected_stock_items = [stock_items_by_id[item_id] for item_id in stock_item_ids if item_id in stock_items_by_id]
    selected_units = [units_by_id[item_id] for item_id in unit_ids if item_id in units_by_id]
    source = request.POST if request.method == 'POST' else request.GET
    for item in selected_stock_items:
        quantity = source.get(f'stock_quantity_{item.id}', '')
        item.selected_quantity = quantity if str(quantity).isdigit() and int(quantity) > 0 else '1'
    return asset_ids, stock_item_ids, unit_ids, selected_assets, selected_stock_items, selected_units


def _attach_unit_candidate_state(units, user, *, quick=False):
    """计算成品设备的可办理类型与状态文案（与 _attach_request_candidate_state 同款）。"""
    for unit in units:
        allowed = []
        holder_label = ''
        if unit.status == CompositeUnit.Status.ASSEMBLED:
            allowed.append(WorkflowRequest.RequestType.BORROW)
            if quick:
                allowed.append(WorkflowRequest.RequestType.SALE)
        elif unit.status == CompositeUnit.Status.BORROWED:
            active_links = [link for link in unit.component_links.all() if link.disassembled_at is None]
            holders = {
                link.asset.current_holder.username
                for link in active_links
                if link.asset and link.asset.current_holder_id
            }
            if len(holders) == 1:
                holder_label = f'，借用人 {next(iter(holders))}'
            if user.is_superuser or any(link.asset and link.asset.current_holder_id == user.id for link in active_links):
                allowed.append(WorkflowRequest.RequestType.RETURN)
        unit.request_status_label = f'{unit.get_status_display()}{holder_label}'
        unit.allowed_request_types = ','.join(allowed)


def _search_composite_units(query):
    return list(CompositeUnit.objects.select_related('customer').prefetch_related(
        'component_links__asset__current_holder',
    ).filter(
        Q(name__icontains=query) | Q(unit_code__icontains=query) | Q(model__icontains=query)
    ).exclude(
        status=CompositeUnit.Status.DISASSEMBLED
    ).order_by('-created_at')[:12])


def _expand_unit_lines(request_type, selected_units):
    """把选中的成品展开为 (asset_lines, primary_unit)；多选/类型不符时抛 WorkflowError。"""
    primary_unit = None
    if not selected_units:
        return [], None
    if len(selected_units) > 1:
        raise WorkflowError('一次只能办理一台成品设备，请分开提交。')
    primary_unit = selected_units[0]
    active_links = list(primary_unit.component_links.filter(disassembled_at__isnull=True).select_related('asset'))
    if not active_links:
        raise WorkflowError(f'成品设备 {primary_unit} 当前没有组件，无法办理。')
    if request_type == WorkflowRequest.RequestType.BORROW and primary_unit.status != CompositeUnit.Status.ASSEMBLED:
        raise WorkflowError(f'成品设备 {primary_unit} 当前为{primary_unit.get_status_display()}，不能借用出库。')
    if request_type == WorkflowRequest.RequestType.SALE and primary_unit.status != CompositeUnit.Status.ASSEMBLED:
        raise WorkflowError(f'成品设备 {primary_unit} 当前为{primary_unit.get_status_display()}，不能售出。')
    if request_type == WorkflowRequest.RequestType.RETURN:
        if primary_unit.status != CompositeUnit.Status.BORROWED:
            raise WorkflowError(f'成品设备 {primary_unit} 当前为{primary_unit.get_status_display()}，不能归还。')
        # 只纳入仍在借出的组件（差异归还后已收回的不重复）。
        active_links = [link for link in active_links if link.asset and link.asset.status == Asset.Status.BORROWED]
        if not active_links:
            raise WorkflowError(f'成品设备 {primary_unit} 的组件已全部收回，无需再归还。')
    return [link.asset for link in active_links], primary_unit


def _stock_quantity_from_post(request, stock_item_id):
    value = request.POST.get(f'stock_quantity_{stock_item_id}', '').strip()
    if not value and len(request.POST.getlist('stock_item_ids')) <= 1:
        value = request.POST.get('quantity', '').strip()
    try:
        quantity = int(value)
    except (TypeError, ValueError) as exc:
        raise WorkflowError('请为每项耗材配件填写正确数量。') from exc
    if quantity < 1:
        raise WorkflowError('耗材配件数量必须大于 0。')
    return quantity


def _attach_request_candidate_state(assets, stock_items, user, *, quick=False):
    holding_map = {
        str(item.stock_item_id): item.quantity
        for item in StockItemHolding.objects.filter(
            holder=user,
            stock_item_id__in=[stock_item.id for stock_item in stock_items],
            quantity__gt=0,
        )
    }
    reserved_asset_ids = set(
        InventoryReservation.objects.filter(
            asset_id__in=[asset.id for asset in assets],
            status=InventoryReservation.Status.ACTIVE,
        ).values_list('asset_id', flat=True)
    )
    reserved_stock_map = {
        str(row['stock_item_id']): row['total']
        for row in InventoryReservation.objects.filter(
            stock_item_id__in=[item.id for item in stock_items],
            status=InventoryReservation.Status.ACTIVE,
        ).values('stock_item_id').annotate(total=Sum('quantity'))
    }
    for asset in assets:
        allowed = []
        asset.is_reserved = asset.id in reserved_asset_ids
        asset.request_status_label = asset.get_status_display()
        if asset.is_reserved:
            asset.request_status_label = f'{asset.request_status_label}（已被申请占用）'
        elif asset.availability_state != Asset.AvailabilityState.AVAILABLE:
            asset.request_status_label = (
                f'{asset.request_status_label}（{asset.get_availability_state_display()}）'
            )
        if (
            asset.status == Asset.Status.IN_STOCK
            and asset.availability_state == Asset.AvailabilityState.AVAILABLE
            and asset.quality_state == Asset.QualityState.NORMAL
            and asset.disposition_state == Asset.DispositionState.INTERNAL
            and not asset.is_reserved
        ):
            allowed.extend([
                WorkflowRequest.RequestType.BORROW,
                WorkflowRequest.RequestType.ISSUE,
            ])
            if quick:
                allowed.extend([
                    WorkflowRequest.RequestType.SALE,
                    WorkflowRequest.RequestType.TRANSFER,
                ])
        if quick and not asset.is_reserved:
            if asset.status in RETURNABLE_ASSET_STATUSES:
                allowed.append(WorkflowRequest.RequestType.RETURN)
            if asset.status not in {
                Asset.Status.SOLD, Asset.Status.RETURNED_TO_VENDOR, Asset.Status.SCRAPPED,
                Asset.Status.CONVERTED_TO_STOCK, Asset.Status.DISABLED,
            }:
                allowed.extend([
                    WorkflowRequest.RequestType.REPAIR,
                    WorkflowRequest.RequestType.DAMAGE,
                    WorkflowRequest.RequestType.RETURN_TO_VENDOR,
                    WorkflowRequest.RequestType.SCRAP,
                ])
        elif asset.current_holder_id == user.id and asset.status in RETURNABLE_ASSET_STATUSES:
            # 员工对自己的资产（2026-12-03 修正）
            #
            # 之前的 bug：这里只有 RETURN，导致员工无法提交维修/报损，
            # 但 permissions.EMPLOYEE_REQUEST_TYPES 和 request_create 的
            # allowed_types 都允许 repair/damage，三处不一致。
            #
            # 业务上员工应该能对名下资产：
            #   归还 —— 不用了还回去
            #   维修 —— 东西坏了要修
            #   报损 —— 东西废了要上报
            allowed.append(WorkflowRequest.RequestType.RETURN)
            allowed.append(WorkflowRequest.RequestType.REPAIR)
            allowed.append(WorkflowRequest.RequestType.DAMAGE)
        asset.allowed_request_types = ','.join(dict.fromkeys(allowed))
    for stock_item in stock_items:
        held_quantity = holding_map.get(str(stock_item.id), 0)
        reserved_quantity = reserved_stock_map.get(str(stock_item.id), 0)
        available_quantity = max(stock_item.quantity - reserved_quantity, 0)
        stock_item.held_quantity = held_quantity
        stock_item.reserved_quantity = reserved_quantity
        stock_item.available_quantity = available_quantity
        stock_item.request_status_label = f'实存 {stock_item.quantity} {stock_item.unit}，可用 {available_quantity} {stock_item.unit}'
        allowed = []
        if available_quantity > 0:
            allowed.extend([
                WorkflowRequest.RequestType.BORROW,
                WorkflowRequest.RequestType.ISSUE,
            ])
            if quick:
                allowed.append(WorkflowRequest.RequestType.SALE)
        if quick:
            allowed.append(WorkflowRequest.RequestType.RETURN)
            if reserved_quantity == 0:
                allowed.append(WorkflowRequest.RequestType.TRANSFER)
        elif held_quantity > 0:
            allowed.append(WorkflowRequest.RequestType.RETURN)
        stock_item.allowed_request_types = ','.join(dict.fromkeys(allowed))


def _candidate_incompatibility_message(item, request_type):
    type_label = dict(WorkflowRequest.RequestType.choices).get(request_type, request_type or '当前操作')
    status_label = getattr(item, 'request_status_label', '')
    if not status_label and isinstance(item, Asset):
        status_label = item.get_status_display()
    status_label = status_label or '当前不可用'
    return f'{item.name} 当前状态为“{status_label}”，不能办理“{type_label}”。'


def _serialized_type_availability(queryset=None):
    queryset = queryset if queryset is not None else ItemType.objects.all()
    return queryset.annotate(
        available_count=Count(
            'assets',
            filter=available_asset_filter('assets__'),
            distinct=True,
        ),
    )


def _stock_item_availability(queryset=None):
    queryset = queryset if queryset is not None else StockItem.objects.all()
    return queryset.annotate(
        reserved_quantity=Coalesce(
            Sum(
                'reservations__quantity',
                filter=Q(reservations__status=InventoryReservation.Status.ACTIVE),
                output_field=IntegerField(),
            ),
            0,
        ),
    ).annotate(available_count=F('quantity') - F('reserved_quantity'))


@login_required
def home(request):
    user_is_operator = is_warehouse_operator(request.user)
    user_is_system_admin = is_system_administrator(request.user)
    asset_count = Asset.objects.count()
    status_counts = {
        row['status']: row['total']
        for row in Asset.objects.values('status').annotate(total=Count('id'))
    }
    low_serialized_types = _serialized_type_availability(
        ItemType.objects.filter(is_serialized=True, safety_stock__gt=0)
    ).filter(available_count__lt=F('safety_stock'))
    low_stock_items = _stock_item_availability(
        StockItem.objects.filter(safety_stock__gt=0)
    ).filter(available_count__lte=F('safety_stock'))
    status_definitions = [
        ('in_stock', '在库', 'teal'),
        ('borrowed', '借出', 'amber'),
        ('issued', '领用', 'blue'),
        ('maintenance', '维修中', 'coral'),
        ('lost', '丢失', 'ink'),
    ]
    status_breakdown = [
        {
            'key': key,
            'label': label,
            'count': status_counts.get(key, 0),
            'percentage': round(status_counts.get(key, 0) / asset_count * 100) if asset_count else 0,
            'tone': tone,
            'url': f'/warehouse/?tab=assets&status={key}',
        }
        for key, label, tone in status_definitions
    ]
    # R17-P1-11：「待我处理」按角色拆分口径。
    #
    # 原实现把「待审批」和「待执行」合并成一个 QuerySet，
    # 但仓管没有审批权限、审批人没有出入库执行权限，
    # 两类人看到同一个数字，文案「待我处理」对谁都不准确。
    #
    # 现在按当前用户实际能做的工作分别统计：
    #   能审批 → 只看 pending 且（无指定审批人或指定给我）
    #   能执行 → 只看 waiting_warehouse
    #   两者都能（管理员）→ 合并
    _can_approve_tasks = can_approve_workflow(request.user)
    _can_execute_tasks = can_execute_inventory(request.user)

    _approval_qs = WorkflowRequest.objects.filter(
        Q(
            status=WorkflowRequest.Status.PENDING,
            approval_tasks__assigned_to__isnull=True,
        )
        | Q(
            status=WorkflowRequest.Status.PENDING,
            approval_tasks__assigned_to=request.user,
        )
    )
    _execute_qs = WorkflowRequest.objects.filter(
        status=WorkflowRequest.Status.WAITING_WAREHOUSE,
    )

    if _can_approve_tasks and _can_execute_tasks:
        operator_pending_requests = (_approval_qs | _execute_qs)
    elif _can_approve_tasks:
        operator_pending_requests = _approval_qs
    elif _can_execute_tasks:
        operator_pending_requests = _execute_qs
    else:
        operator_pending_requests = WorkflowRequest.objects.none()

    operator_pending_requests = operator_pending_requests.select_related(
        'applicant', 'department',
    ).distinct().order_by('-created_at')

    # 拆分明细：给首页卡片显示「待审批 X · 待执行 Y」
    pending_approval_count = _approval_qs.distinct().count() if _can_approve_tasks else 0
    pending_execute_count = _execute_qs.distinct().count() if _can_execute_tasks else 0
    my_requests = WorkflowRequest.objects.filter(applicant=request.user, is_hidden_by_applicant=False).select_related(
        'department'
    ).order_by('-created_at')
    # 我的资产（2026-12-03 修正口径 R14-P2-01）
    #
    # 原实现不过滤状态，统计 current_holder 的全部资产（含 issued 已领用）。
    # 但卡片链接到「我的借用」页，该页只查 status=BORROWED，
    # 导致工作台显示 2、借用页只有 1，用户认为数据不准。
    #
    # 「在用」和「借用」是两个概念：
    #   issued（已领用）= 长期使用，不需要归还
    #   borrowed（已借出）= 需要归还
    # 卡片链接到借用页，数字就必须是「待归还」口径。
    my_assets = Asset.objects.filter(
        current_holder=request.user,
        status=Asset.Status.BORROWED,
    ).select_related(
        'item_type'
    ).order_by('-updated_at')
    notifications = Notification.objects.filter(recipient=request.user).select_related(
        'recipient'
    ).order_by('-created_at')
    pending_requests = operator_pending_requests if user_is_operator else my_requests.filter(
        status__in=[WorkflowRequest.Status.DRAFT, WorkflowRequest.Status.PENDING, WorkflowRequest.Status.WAITING_WAREHOUSE]
    )
    overdue_asset_count = 0
    overdue_stock_count = 0
    if user_is_operator:
        today = timezone.localdate()
        overdue_asset_count = WorkflowRequestLine.objects.filter(
            request__request_type=WorkflowRequest.RequestType.BORROW,
            request__status=WorkflowRequest.Status.DONE,
            request__expected_return_date__lt=today,
            asset__status=Asset.Status.BORROWED,
        ).values('asset_id').distinct().count()
        overdue_stock_count = StockItemLoan.objects.filter(
            status=StockItemLoan.Status.ACTIVE,
            outstanding_quantity__gt=0,
            expected_return_date__lt=today,
        ).count()
    # 质保到期统计：只有能看报表的角色才计算，普通员工的工作台不需要这个卡片。
    warranty_stats = None
    if can_view_reports(request.user):
        from apps.inventory.warranty_services import warranty_summary

        warranty_stats = warranty_summary()
    # 借用台账盲区：借出但没有任何持有人信息的资产（导入历史数据常见）。
    # 这类资产无法催办，但此前系统里没有任何地方提示，管理者看不到。
    borrower_health = None
    if user_is_operator:
        from apps.inventory.borrow_health import summarize_borrow_health

        borrower_health = summarize_borrow_health()
    # 「资产管住了」统计（2026-12-01，服务甲方视角）
    from django.db.models import Q as _Q

    _total_assets = asset_count
    _managed_qs = Asset.objects.filter(
        # 完整度判定（2026-12-07 修正）
        #
        # 原逻辑：asset_code 非空 + location 非空 + serial_number 非空
        #   问题：忽略了 sn_status。「厂家无 SN」是合法状态（no_sn），
        #        这类资产永远没有序列号，却被永久判定为「待补全」。
        #
        # 新逻辑：有编码 + 有库位 + （有序列号 或 明确标记为无SN）
        #   已提供/人工补充        → 必须有 serial_number
        #   厂家无 SN（no_sn）    → 不要求 serial_number
        #   暂未取得/标签无法识别   → 算待补全（确实还需要补）
        ~_Q(asset_code=''),
        ~_Q(asset_code__isnull=True),
        location__isnull=False,
    ).filter(
        _Q(sn_status=Asset.SnStatus.NO_SN) | ~_Q(serial_number='')
    )
    _managed_count = _managed_qs.count()
    # 待完善的资产：缺编码/库位/序列号 之一
    _unmanaged = (
        Asset.objects.exclude(pk__in=_managed_qs.values('pk'))
        .select_related('item_type', 'warehouse', 'location')
        .order_by('-created_at')
    )
    managed_stats = {
        'managed_total': _total_assets,
        'managed_count': _managed_count,
        'managed_pending': max(_total_assets - _managed_count, 0),
        'managed_rate': (
            round(_managed_count / _total_assets * 100)
            if _total_assets else 100
        ),
        'managed_pending_assets': list(_unmanaged[:5]),
    }

    context = {
        'user_is_operator': user_is_operator,
        'user_is_system_admin': user_is_system_admin,
        'user_can_use_admin': is_system_administrator(request.user),
        'user_can_view_reports': can_view_reports(request.user),
        'user_role_label': _user_role_label(request.user, user_is_operator, user_is_system_admin),
        'asset_count': asset_count,
        'my_asset_count': my_assets.count(),
        'in_stock_count': Asset.objects.filter(available_asset_filter()).count(),
        'borrowed_count': status_counts.get('borrowed', 0) + status_counts.get('issued', 0),
        'low_stock_count': low_serialized_types.count() + low_stock_items.count(),
        # 质保到期（2026-11-23 新增）：只对能看到报表的角色计算，
        # 避免每个员工开工作台都多两次聚合查询。
        # 「资产管住了」指标（2026-12-01）。
        # 甲方最想知道的是"我的东西管住了多少"，而不是"系统有多少功能"。
        # 口径：有资产编码 + 有库位 + 有序列号 = 管住了；缺任何一项算待完善。
        **managed_stats,
        'warranty_expiring_count': warranty_stats['expiring'] if warranty_stats else 0,
        'warranty_expired_count': warranty_stats['expired'] if warranty_stats else 0,
        'borrow_orphan_count': borrower_health['orphan'] if borrower_health else 0,
        'borrow_total_count': borrower_health['total'] if borrower_health else 0,
        'pending_request_count': pending_requests.count(),
        # R17-P1-11：拆分明细，供首页卡片区分「待审批」与「待执行」
        'pending_approval_count': pending_approval_count,
        'pending_execute_count': pending_execute_count,
        'overdue_asset_count': overdue_asset_count,
        'overdue_stock_count': overdue_stock_count,
        'overdue_total': overdue_asset_count + overdue_stock_count,
        'request_count': WorkflowRequest.objects.count() if user_is_operator else my_requests.count(),
        'notification_count': notifications.count(),
        'unread_notification_count': notifications.filter(is_read=False).count(),
        'status_breakdown': status_breakdown,
        'pending_requests': pending_requests[:5],
        'recent_assets': Asset.objects.select_related('item_type', 'warehouse', 'location').order_by('-created_at')[:8]
        if user_is_operator else my_assets[:8],
        'recent_notifications': notifications[:8],
    }
    return render(request, 'home.html', context)


@login_required
def asset_lookup(request):
    # 扫码枪会把二维码原文直接敲进来，可能带全角标点或尾随换行，
    # 必须先归一化再匹配，否则"看着一模一样却查不到"。
    query = normalize_scan_value(request.GET.get('q', ''))
    user_is_operator = is_warehouse_operator(request.user)
    user_is_system_admin = is_system_administrator(request.user)
    assets = Asset.objects.none()
    _total_matches = 0
    if query:
        # R17-P2-08：限制首屏结果数。
        # 原实现一次渲染全部命中（实测 500 条时 HTML 443KB、DOM 7148 节点、
        # DCL 538ms）。现在只取前 50 条，并在页面提示「请补充关键词」。
        # 扫码直达逻辑不受影响（它只查精确命中，count==1 才跳转）。
        _all_assets = Asset.objects.select_related(
            'item_type', 'warehouse', 'location', 'current_holder'
        ).filter(asset_search_query(query)).distinct().order_by('system_asset_no')
        _total_matches = _all_assets.count()
        assets = _all_assets[:50]

        # 扫码直达：二维码/编码精确命中唯一记录时跳过列表直接打开对应页面。
        # 但资产履历页只有仓库运营角色能看（asset_lifecycle 里会再判一次），
        # 普通员工精确命中时若也跳过去，会被弹回工作台并只剩一句无权限提示，
        # 相当于「扫了码什么也看不到」（R15-P1-05）。
        # 因此这里按角色分流：运营角色跳履历，员工留在检索结果页。
        exact_asset = Asset.objects.filter(Q(system_asset_no=query) | Q(qr_value=query) | Q(asset_code=query)).first()
        if (
            exact_asset
            and user_is_operator
            and Asset.objects.filter(Q(system_asset_no=query) | Q(qr_value=query) | Q(asset_code=query)).count() == 1
        ):
            return redirect('asset_lifecycle', asset_id=exact_asset.id)
        exact_unit = CompositeUnit.objects.filter(Q(qr_value=query) | Q(unit_code=query)).first()
        if (
            exact_unit
            and user_is_operator
            and CompositeUnit.objects.filter(Q(qr_value=query) | Q(unit_code=query)).count() == 1
        ):
            return redirect(f'{reverse("composite_unit_management")}?unit={exact_unit.id}')

    reserved_asset_ids = set(InventoryReservation.objects.filter(
        asset_id__in=[asset.id for asset in assets],
        status=InventoryReservation.Status.ACTIVE,
    ).values_list('asset_id', flat=True))
    asset_results = []
    for asset in assets:
        if asset.id in reserved_asset_ids:
            asset_availability = '已被申请预约'
        elif is_asset_available(asset):
            asset_availability = '可申请'
        elif asset.current_holder_id == request.user.id:
            asset_availability = '可归还'
        else:
            asset_availability = '暂不可申请'
        asset_results.append({'asset': asset, 'availability': asset_availability})

    person_results = []
    if query and user_is_operator:
        user_model = get_user_model()
        people = user_model.objects.filter(
            Q(username__icontains=query)
            | Q(first_name__icontains=query)
            | Q(last_name__icontains=query)
            | Q(profile__employee_no__icontains=query)
            | Q(profile__phone__icontains=query)
            | Q(profile__dingtalk_user_id__icontains=query)
        ).select_related('profile').distinct().order_by('username')[:30]
        for person in people:
            person_requests = list(WorkflowRequest.objects.filter(
                applicant=person,
            ).prefetch_related('lines__asset', 'lines__stock_item').order_by(
                '-application_date', '-created_at',
            )[:100])
            person_assets = list(Asset.objects.select_related(
                'item_type', 'warehouse', 'location',
            ).filter(current_holder=person).order_by('asset_code'))
            display_name = ' '.join(filter(None, [person.first_name, person.last_name])) or person.username
            person_results.append({
                'key': f'user:{person.pk}',
                'name': display_name,
                'username': person.username,
                'employee_no': getattr(getattr(person, 'profile', None), 'employee_no', ''),
                'requests': person_requests,
                'assets': person_assets,
            })

        external_requests = WorkflowRequest.objects.filter(
            recipient_name__icontains=query,
        ).exclude(recipient_name='').prefetch_related(
            'lines__asset', 'lines__stock_item',
        ).order_by('-application_date', '-created_at')[:100]
        grouped_external = {}
        for workflow_request in external_requests:
            grouped_external.setdefault(workflow_request.recipient_name.strip(), []).append(workflow_request)
        for name, requests in grouped_external.items():
            if any(result['name'] == name for result in person_results):
                continue
            external_assets = list(Asset.objects.select_related(
                'item_type', 'warehouse', 'location',
            ).filter(external_holder_name__iexact=name).order_by('asset_code'))
            person_results.append({
                'key': f'external:{name}',
                'name': name,
                'username': '',
                'employee_no': '',
                'requests': requests,
                'assets': external_assets,
            })

    unit_results = []
    request_results = []
    if query:
        unit_results = list(
            CompositeUnit.objects.filter(
                Q(name__icontains=query) | Q(unit_code__icontains=query) | Q(model__icontains=query)
            ).select_related('customer').order_by('-created_at')[:30]
        )
        request_results = list(
            WorkflowRequest.objects.filter(
                Q(request_no__icontains=query) | Q(inventory_no__icontains=query) | Q(reason__icontains=query)
            ).select_related('applicant', 'department').order_by('-created_at')[:30]
        )

    return render(request, 'asset_lookup.html', {
        'total_matches': _total_matches,
        'assets': assets,
        'asset_results': asset_results,
        'person_results': person_results,
        'unit_results': unit_results,
        'request_results': request_results,
        'query': query,
        'user_is_operator': user_is_operator,
        'user_is_system_admin': user_is_system_admin,
        'user_can_use_admin': is_system_administrator(request.user),
        'user_role_label': _user_role_label(request.user, user_is_operator, user_is_system_admin),
    })


# ────────────────────────────────────────────────────────────────────────────
# region 系统与审计
# ────────────────────────────────────────────────────────────────────────────

@login_required
def notification_center(request):
    # 通知中心（2026-12-03 R14-P1-03 改表格 + 分页）
    #
    # 原实现写死 notifications[:100]：
    #   1. 超过 100 条的通知永远看不到（没有分页入口）
    #   2. 卡片式排版，已读/未读容器高度不一致
    # 改为标准表格 + 分页。
    notifications = Notification.objects.filter(
        recipient=request.user,
    ).select_related('recipient').order_by('-created_at')
    if request.method == 'POST':
        notifications.filter(is_read=False).update(is_read=True)
        return redirect('notification_center')

    page_size = 50
    paginator = Paginator(notifications, page_size)
    page_obj = paginator.get_page(request.GET.get('page', '1'))

    return render(request, 'notification_center.html', {
        'notifications': page_obj.object_list,
        'page_obj': page_obj,
        'paginator': paginator,
        'unread_count': notifications.filter(is_read=False).count(),
        'total_count': paginator.count,
        'user_can_use_admin': is_system_administrator(request.user),
        'user_is_operator': is_warehouse_operator(request.user),
        'user_is_system_admin': is_system_administrator(request.user),
        'user_role_label': _user_role_label(
            request.user,
            is_warehouse_operator(request.user),
            is_system_administrator(request.user),
        ),
    })


@login_required
def notification_open(request, notification_id):
    notification = Notification.objects.filter(pk=notification_id, recipient=request.user).first()
    if not notification:
        messages.error(request, '未找到该通知。')
        return redirect('notification_center')
    if not notification.is_read:
        notification.is_read = True
        notification.save(update_fields=['is_read', 'updated_at'])
    if notification.related_model == 'WorkflowRequest' and notification.related_object_id:
        return redirect(reverse('workflow_detail', kwargs={'request_id': notification.related_object_id}))
    if notification.related_model == 'PurchaseRequest' and notification.related_object_id:
        return redirect(reverse('purchase_draft_detail', kwargs={'purchase_id': notification.related_object_id}))
    if notification.related_model == 'PurchaseOrder' and notification.related_object_id:
        return redirect(reverse('purchase_order_detail', kwargs={'order_id': notification.related_object_id}))
    return redirect('notification_center')


@role_required(is_system_administrator, message='系统设置只有系统管理员能修改。如需调整配置，请联系系统管理员。')
def system_settings(request):
    instance = SiteSettings.load() or SiteSettings(pk=1)
    form = SiteSettingsForm(request.POST or None, request.FILES or None, instance=instance)
    if request.method == 'POST' and request.POST.get('action') == 'refresh_cache':
        response = redirect('system_settings')
        response.set_cookie(
            CACHE_RESET_COOKIE,
            f'manual-{int(timezone.now().timestamp())}',
            max_age=300,
            samesite='Lax',
        )
        messages.success(request, '已请求浏览器清理页面缓存，下一次加载会重新取回最新页面。')
        return response
    if request.method == 'POST' and form.is_valid():
        before = {
            'site_name': instance.site_name,
            'subtitle': instance.subtitle,
            'logo': instance.logo.name if instance.logo else '',
        }
        settings_obj = form.save(commit=False)
        settings_obj.pk = 1
        settings_obj.updated_by = request.user.get_username()
        try:
            settings_obj.save()
        except DatabaseError:
            form.add_error(None, '数据库当前不可写，系统设置未保存。请确认迁移已应用且数据库可写。')
            return render(request, 'system_settings.html', {
                'form': form,
                'instance': instance,
                'release': release_info(),
                'cache_version': CACHE_RESET_VERSION,
            })
        record_operation(
            request.user, 'site_settings_updated', settings_obj,
            summary='修改系统设置与品牌 Logo',
            before=before,
            after={
                'site_name': settings_obj.site_name,
                'subtitle': settings_obj.subtitle,
                'logo': settings_obj.logo.name if settings_obj.logo else '',
            },
        )
        messages.success(request, '系统设置已保存。')
        return redirect('system_settings')
    return render(request, 'system_settings.html', {
        'form': form,
        'instance': instance,
        'release': release_info(),
        'cache_version': CACHE_RESET_VERSION,
    })


_ACCOUNT_PERMISSION_GROUPS = frozenset(PERMISSION_GROUPS)
_ACCOUNT_ROLE_GROUPS = frozenset(ROLE_GROUPS)
_ACCOUNT_ADMIN_GROUP = 'warehouse_admin'
# 权限页按弹窗列出的只读快照范围：标准细粒度组、标准角色组和仓库管理员标记。
_ACCOUNT_STANDARD_GROUPS = (
    _ACCOUNT_PERMISSION_GROUPS | _ACCOUNT_ROLE_GROUPS | {_ACCOUNT_ADMIN_GROUP}
)
# R21-P1-04：非系统管理员账号审批者只可治理普通员工账号（无任何组，或仅有
# 普通员工录入组 warehouse_entry）。除此之外的任一标准角色组/细粒度组
# （含审批、账号治理、出入库执行、台账校正、批量导入、资产编码、财务/报表、
# 历史全权限组 warehouse_staff）都会带来超出普通员工的权限，必须由系统
# 管理员处理，避免审批者借临时密码冒用目标身份获得更多权限。
_ACCOUNT_REVIEW_ALLOWED_GROUPS = frozenset({'warehouse_entry'})


def _account_create_permission_denial(post_data, can_manage_roles):
    """R21-P1-08：非系统管理员审批者建号时的权限门；允许时返回 None。

    非系统管理员（仅有账号审批身份、can_manage_roles=False）只能创建无业务权限
    或仅持普通录入组 warehouse_entry 的普通账号。管理员标记（is_admin/is_staff/
    is_superuser）以及其他任何标准角色组、细粒度组（审批、账号治理、出入库执行、
    台账校正、财务、报表、导入、编码、打印等）都只能由系统管理员分配。
    这里只读 request.POST，必须在创建 Group/User/UserProfile 或写审计之前调用。
    """
    if can_manage_roles:
        return None
    truthy = {'1', 'true', 'yes', 'on'}
    if any(
        (post_data.get(field) or '').strip().lower() in truthy
        for field in ('is_admin', 'is_staff', 'is_superuser')
    ):
        return '只有系统管理员可以创建管理员或设置管理类账号标记，请联系系统管理员处理。'
    # 不对值做裁剪/归一化：任何非白名单原文（含空串、大小写变体、带空白）都拒绝，
    # 与后续 groups[name] 精确查找保持一致，避免通过畸形值绕过或触发 500。
    requested = set(post_data.getlist('permissions'))
    if requested - _ACCOUNT_REVIEW_ALLOWED_GROUPS:
        return (
            '只有系统管理员可以创建管理员或授予管理类、审批类、执行类及其他高权限业务权限；'
            '当前仅可创建无业务权限或仅「录入与基础资料」的普通账号，请联系系统管理员处理。'
        )
    return None


def _account_review_target_denial(target):
    """非系统管理员账号审批者操作目标的统一拒绝原因；允许时返回 None。"""
    held = set(target.groups.values_list('name', flat=True))
    if target.is_superuser or target.is_staff or (held - _ACCOUNT_REVIEW_ALLOWED_GROUPS):
        return (
            '该账号具有仓库管理、审批或业务权限，只有系统管理员可以停用、启用或重置其密码，'
            '请联系系统管理员处理。'
        )
    return None


_ACCOUNT_CAPABILITY_PREDICATES = {
    'warehouse_entry': can_manage_inventory,
    'warehouse_outbound': can_execute_inventory,
    'warehouse_approval': can_approve_workflow,
    'warehouse_reports': can_view_reports,
    'warehouse_code_master': can_manage_code_master,
    'warehouse_admin_code': can_manage_admin_code,
    'warehouse_domain_change': can_change_asset_domain,
    'warehouse_import': can_import_inventory,
    'warehouse_label_print': can_print_asset_labels,
    'warehouse_state_correction': can_correct_asset_state,
    'warehouse_finance': can_view_financials,
    'warehouse_account_review': can_review_accounts,
}


def _account_effective_capabilities(user):
    """按实际权限谓词计算账号的有效能力（含角色组聚合）。"""
    return sorted(
        capability
        for capability, predicate in _ACCOUNT_CAPABILITY_PREDICATES.items()
        if predicate(user)
    )


def _account_permission_snapshot(user):
    """账号权限完整前后快照：细粒度、角色组、管理员标记、历史兼容组及有效能力。"""
    names = set(user.groups.values_list('name', flat=True))
    return {
        'permissions': sorted(names & _ACCOUNT_PERMISSION_GROUPS),
        'role_groups': sorted(names & _ACCOUNT_ROLE_GROUPS),
        'is_admin': _ACCOUNT_ADMIN_GROUP in names,
        'is_staff': bool(user.is_staff),
        'legacy_groups': sorted(names - _ACCOUNT_STANDARD_GROUPS),
        'effective_capabilities': _account_effective_capabilities(user),
    }


@role_required(can_review_accounts, message='当前账号没有账号开通与建号权限，如需开通请联系系统管理员。')
def permission_management(request):
    # 敏感操作的二次授权：拥有「账号开通与建号」权限可以审批申请、建号、重置密码，
    # 但删除账号和修改他人权限仍限定系统管理员，避免权限被静默放大。
    can_manage_roles = is_system_administrator(request.user)
    if request.method == 'POST' and request.POST.get('action') == 'create_user':
        if denial := _account_create_permission_denial(request.POST, can_manage_roles):
            # R21-P1-08：伪造 POST 也必须在组补建、建号、授权、资料、审计之前拒绝。
            messages.error(request, denial)
            return redirect('permission_management')
    group_names = [*PERMISSION_GROUPS, *ROLE_GROUPS, 'warehouse_admin']
    groups = {}
    for group_name in group_names:
        groups[group_name], _ = Group.objects.get_or_create(name=group_name)
    if request.method == 'POST':
        if request.POST.get('action') == 'create_user':
            username = request.POST.get('username', '').strip()
            password = request.POST.get('password', '')
            employee_no = request.POST.get('employee_no', '').strip()
            permissions = set(request.POST.getlist('permissions'))
            is_admin = request.POST.get('is_admin') == '1'
            department_id = request.POST.get('department_id') or None
            department = Department.objects.filter(pk=department_id).first()
            phone = request.POST.get('phone', '').strip()
            dingtalk_user_id = request.POST.get('dingtalk_user_id', '').strip()
            if not username or not password:
                messages.error(request, '请填写登录账号和初始密码。')
            elif (password_error := validate_password_strength(password, username)):
                messages.error(request, f'初始密码不符合要求：{password_error}')
            elif not permissions.issubset(PERMISSION_GROUPS):
                messages.error(request, '请选择有效的业务权限。')
            elif User.objects.filter(username=username).exists():
                messages.error(request, '该登录账号已存在。')
            elif employee_no and UserProfile.objects.filter(employee_no=employee_no).exists():
                messages.error(request, '该员工工号已存在。')
            else:
                try:
                    with transaction.atomic():
                        target = User.objects.create_user(username=username, password=password)
                        target.groups.add(*(groups[name] for name in permissions))
                        if is_admin:
                            target.groups.add(groups['warehouse_admin'])
                            target.is_staff = True
                            target.save(update_fields=['is_staff'])
                        UserProfile.objects.create(
                            user=target,
                            employee_no=employee_no or None,
                            department=department,
                            phone=phone,
                            dingtalk_user_id=dingtalk_user_id,
                            is_dingtalk_bound=bool(dingtalk_user_id),
                            dingtalk_bound_at=timezone.now() if dingtalk_user_id else None,
                        )
                        # 建号是最高危操作之一，必须留痕：谁、何时、给了什么权限。
                        record_operation(
                            request.user, 'account_created', target,
                            summary=f'创建账号 {username} 并分配权限',
                            after={
                                'username': username,
                                'permissions': sorted(permissions),
                                'is_admin': is_admin,
                                'employee_no': employee_no or '',
                                'department': department.name if department else '',
                                'phone': phone,
                            },
                        )
                except IntegrityError:
                    messages.error(request, '账号或员工工号已存在，请刷新页面后重新检查。')
                else:
                    messages.success(request, f'已创建账号 {username} 并分配所选权限。')
            return redirect('permission_management')
        if request.POST.get('action') == 'toggle_active':
            # 离职、调岗的首选处理方式：停用保留全部历史引用，比删除安全。
            target = User.objects.filter(pk=request.POST.get('user_id')).first()
            if not target:
                messages.error(request, '未找到要停用的账号。')
            elif target.pk == request.user.pk:
                messages.error(request, '不能停用当前登录账号。')
            elif target.is_superuser:
                messages.error(request, '服务器超级管理员账号不能在此停用。')
            elif not can_manage_roles and (denial := _account_review_target_denial(target)):
                messages.error(request, denial)
            else:
                was_active = target.is_active
                with transaction.atomic():
                    target.is_active = not was_active
                    target.save(update_fields=['is_active'])
                    if was_active:
                        target.account_sessions.filter(revoked_at__isnull=True).update(
                            revoked_at=timezone.now(),
                            revoked_reason='账号被停用',
                        )
                    record_operation(
                        request.user,
                        'account_enabled' if not was_active else 'account_disabled',
                        target,
                        summary=('启用' if not was_active else '停用') + f'账号 {target.username}',
                        before={'is_active': was_active},
                        after={'is_active': not was_active},
                    )
                messages.success(request, f'已{"启用" if not was_active else "停用"}账号 {target.username}。')
            return redirect('permission_management')
        if request.POST.get('action') == 'reject_account_request':
            account_request = AccountRequest.objects.filter(
                pk=request.POST.get('request_id'),
                status=AccountRequest.Status.PENDING,
            ).first()
            if not account_request:
                messages.error(request, '未找到待处理的账号开通申请。')
            else:
                note = request.POST.get('handle_note', '').strip()
                with transaction.atomic():
                    account_request.status = AccountRequest.Status.REJECTED
                    account_request.handled_by = request.user
                    account_request.handled_at = timezone.now()
                    account_request.handle_note = note[:255]
                    account_request.save(update_fields=[
                        'status', 'handled_by', 'handled_at', 'handle_note', 'updated_at',
                    ])
                    record_operation(
                        request.user, 'account_request_rejected', account_request,
                        summary=f'驳回账号开通申请 {account_request.real_name}（{account_request.phone}）',
                        after={'handle_note': note[:255]},
                    )
                messages.success(request, '已驳回该开通申请。')
            return redirect('permission_management')
        if request.POST.get('action') == 'resolve_account_request':
            # 建号成功后把申请标记为已处理，避免待办列表长期堆积。
            account_request = AccountRequest.objects.filter(
                pk=request.POST.get('request_id'),
                status=AccountRequest.Status.PENDING,
            ).first()
            if not account_request:
                messages.error(request, '未找到待处理的账号开通申请。')
            else:
                account_request.status = AccountRequest.Status.CREATED
                account_request.handled_by = request.user
                account_request.handled_at = timezone.now()
                account_request.handle_note = request.POST.get('handle_note', '').strip()[:255]
                account_request.save(update_fields=[
                    'status', 'handled_by', 'handled_at', 'handle_note', 'updated_at',
                ])
                messages.success(request, f'已将 {account_request.real_name} 的开通申请标记为已建号。')
            return redirect('permission_management')
        if request.POST.get('action') == 'delete_user':
            if not can_manage_roles:
                messages.error(request, '删除账号需要系统管理员权限。')
                return redirect('permission_management')
            target = User.objects.filter(pk=request.POST.get('user_id')).first()
            if not target:
                messages.error(request, '未找到要删除的账号。')
            elif target.pk == request.user.pk:
                messages.error(request, '不能删除当前登录账号。')
            elif target.is_superuser:
                messages.error(request, '服务器超级管理员账号不能在此页面删除。')
            elif target.groups.filter(name='warehouse_label_print').exists() and target.username == 'label-printer':
                # 打印客户端的专用 API 账号：删掉后所有打印机立刻全部失败，
                # 且失败原因不够直观，这里直接禁止误删。
                messages.error(
                    request,
                    'label-printer 是标签打印客户端的专用接口账号，删除会导致所有打印机停止工作，'
                    '不允许在此页面删除。如确需更换，请先在打印客户端改用其他账号。',
                )
            else:
                try:
                    with transaction.atomic():
                        record_operation(
                            request.user,
                            'user_deleted',
                            target,
                            summary=f'删除系统账号 {target.username}',
                            before={'username': target.username, 'is_staff': target.is_staff},
                        )
                        target.delete()
                except ProtectedError:
                    messages.error(
                        request,
                        '该账号仍被其他记录引用，不能删除。若只是人员离职或调岗，'
                        '请改用「停用」：账号不能再登录，但历史单据和审计仍然完整可查。',
                    )
                else:
                    messages.success(request, f'已删除账号 {target.username}。')
            return redirect('permission_management')
        if request.POST.get('action') == 'reset_password':
            target = User.objects.filter(pk=request.POST.get('user_id')).first()
            if not target:
                messages.error(request, '未找到要重置密码的账号。')
            elif target.is_superuser:
                messages.error(request, '服务器超级管理员密码只能通过服务器运维方式重置。')
            elif not can_manage_roles and (denial := _account_review_target_denial(target)):
                messages.error(request, denial)
            else:
                temporary = _generate_temporary_password()
                with transaction.atomic():
                    target.set_password(temporary)
                    target.save(update_fields=['password'])
                    # 重置后立刻作废该账号的其他登录会话，避免旧会话继续可用。
                    revoked = target.account_sessions.filter(revoked_at__isnull=True).update(
                        revoked_at=timezone.now(),
                        revoked_reason='管理员重置密码后自动作废',
                    )
                    record_operation(
                        request.user, 'account_password_reset', target,
                        summary=f'管理员为账号 {target.username} 重置了临时密码',
                        after={'temporary_password_issued': True, 'revoked_sessions': revoked},
                    )
                messages.success(
                    request,
                    f'已为 {target.username} 生成临时密码：{temporary}　'
                    f'请当面或通过可靠渠道转交，用户登录后应立即修改；同时已作废 {revoked} 个旧登录会话。',
                )
            return redirect('permission_management')
        if not can_manage_roles:
            # 只有「账号开通与建号」权限的账号不能改他人权限，
            # 否则可以给自己加管理员，等于权限提升。
            messages.error(request, '修改账号权限需要系统管理员权限。')
            return redirect('permission_management')
        # R21-P2-05：user_id 可能是空值/字面占位符等非整数字符串；
        # User 主键为整数，直接 filter 会抛 ValueError 导致 500，这里按无效目标拒绝。
        try:
            target = User.objects.filter(pk=request.POST.get('user_id')).first()
        except (TypeError, ValueError):
            target = None
        permissions = set(request.POST.getlist('permissions'))
        is_admin = request.POST.get('is_admin') == '1'
        employee_no = request.POST.get('employee_no', '').strip()
        department_id = request.POST.get('department_id') or None
        department = Department.objects.filter(pk=department_id).first() if department_id else None
        if not target or not permissions.issubset(PERMISSION_GROUPS):
            messages.error(request, '请选择有效的账号和权限。')
        elif target.is_superuser:
            messages.error(request, '超级管理员角色只能通过服务器运维账号管理，不能在此页面降级。')
        elif employee_no and UserProfile.objects.filter(employee_no=employee_no).exclude(user=target).exists():
            messages.error(request, '该员工工号已被其他账号占用。')
        else:
            # R21-P1-05：本弹窗只管理细粒度权限和仓库管理员标记；标准角色组、
            # 历史兼容组保持原样，不能因编辑资料或调整细权限被静默清空。
            # 权限/资料保存与两类审计同事务，审计失败时全部回滚。
            with transaction.atomic():
                before_snapshot = _account_permission_snapshot(target)
                target.groups.remove(*(
                    groups[name] for name in [*PERMISSION_GROUPS, _ACCOUNT_ADMIN_GROUP]
                ))
                target.groups.add(*(groups[name] for name in permissions))
                if is_admin:
                    target.groups.add(groups[_ACCOUNT_ADMIN_GROUP])
                target.is_staff = bool(permissions or is_admin)
                target.save(update_fields=['is_staff'])
                dingtalk_user_id = request.POST.get('dingtalk_user_id', '').strip()
                profile = UserProfile.objects.filter(user=target).first()
                if profile:
                    before_profile = {
                        'employee_no': profile.employee_no,
                        'department': profile.department.name if profile.department_id else '',
                        'dingtalk_user_id': profile.dingtalk_user_id,
                    }
                    profile.dingtalk_user_id = dingtalk_user_id
                    profile.is_dingtalk_bound = bool(dingtalk_user_id)
                    profile.dingtalk_bound_at = timezone.now() if dingtalk_user_id else None
                    profile.employee_no = employee_no or None
                    profile.department = department
                    profile.save(update_fields=[
                        'dingtalk_user_id', 'is_dingtalk_bound', 'dingtalk_bound_at',
                        'employee_no', 'department', 'updated_at',
                    ])
                    after_profile = {
                        'employee_no': employee_no,
                        'department': department.name if department else '',
                        'dingtalk_user_id': dingtalk_user_id,
                    }
                    if before_profile != after_profile:
                        record_operation(
                            request.user, 'account_profile_updated', target,
                            summary=f'更新账号 {target.username} 的工号、部门或钉钉绑定',
                            before=before_profile, after=after_profile,
                        )
                after_snapshot = _account_permission_snapshot(target)
                # 提权和降权是最高危操作：任一权限组成、管理员标记、is_staff
                # 或有效能力前后有变化都要留完整快照。
                if before_snapshot != after_snapshot:
                    record_operation(
                        request.user, 'account_permissions_updated', target,
                        summary=f'变更账号 {target.username} 的业务权限',
                        before=before_snapshot, after=after_snapshot,
                    )
            messages.success(request, f'已更新 {target.username} 的账号信息与业务权限。')
        return redirect('permission_management')
    rows = []
    for user in User.objects.prefetch_related('groups').order_by('username'):
        names = {group.name for group in user.groups.all()}
        granted = names & _ACCOUNT_PERMISSION_GROUPS
        role_groups = names & _ACCOUNT_ROLE_GROUPS
        role_group_labels = [
            label for name, label in ROLE_GROUPS.items() if name in role_groups
        ]
        effective_capabilities = _account_effective_capabilities(user)
        if user.is_superuser:
            role_label = '超级管理员'
        elif _ACCOUNT_ADMIN_GROUP in names:
            role_label = '仓库管理员'
        else:
            # 角色组优先显示，细粒度项只给数量避免拉变形；两者并存时都显示。
            role_parts = list(role_group_labels)
            if granted:
                role_parts.append(f'{len(granted)} 项权限')
            role_label = '、'.join(role_parts) or '普通员工'
        _profile = UserProfile.objects.filter(user=user).first()
        rows.append({
            'user': user,
            # 编辑弹窗 data-account 的显式契约字段：user_id 是 User 整数主键；
            # 工号/钉钉/部门来自档案，档案缺失时回填空值（不是模板占位符）。
            'user_id': user.pk,
            'username': user.username,
            'employee_no': _profile.employee_no if _profile else '',
            'dingtalk': _profile.dingtalk_user_id if _profile else '',
            'department_id': _profile.department_id if _profile else '',
            'profile': _profile,
            'permissions': granted,
            # 逗号分隔的权限值，供前端弹窗回填（2026-12-02）
            'permission_value_string': ','.join(sorted(granted)),
            # 角色组只读展示与保留提示，不作为弹窗可编辑的权限值提交。
            'role_group_label_string': '、'.join(role_group_labels),
            'effective_capability_labels': '、'.join(
                PERMISSION_GROUPS[capability] for capability in effective_capabilities
            ),
            'is_admin': 'warehouse_admin' in names,
            'display_name': user.get_full_name().strip(),
            'role_label': role_label,
            'permission_count': len(granted),
        })
    return render(request, 'permission_management.html', {
        'user_rows': rows,
        'permission_choices': PERMISSION_GROUPS,
        # 只有系统管理员能改他人权限/删号；仅有「账号开通与建号」权限时隐藏这些按钮
        'can_manage_roles': can_manage_roles,
        'departments': Department.objects.filter(is_active=True).order_by('name'),
        'dingtalk_status': dingtalk_configuration_status(),
        'pending_account_requests': [
            {
                'record': record,
                # 管理员建号时不需要自己想英文名，这里按中文名预生成拼音账号。
                'suggested_username': suggest_username(record.real_name),
            }
            for record in AccountRequest.objects.filter(
                status=AccountRequest.Status.PENDING,
            ).order_by('created_at')
        ],
        'user_can_use_admin': True,
        'user_is_operator': is_warehouse_operator(request.user),
        'user_is_system_admin': True,
        'user_role_label': _user_role_label(request.user, is_warehouse_operator(request.user), True),
    })


@role_required(is_system_administrator, message='当前账号没有审计日志查看权限，如需开通请联系系统管理员。')
def audit_log_list(request):
    """系统管理员只读检索业务操作审计日志。"""
    query = request.GET.get('q', '').strip()
    actor_username = request.GET.get('actor', '').strip()
    action = request.GET.get('action', '').strip()
    target_model = request.GET.get('target_model', '').strip()
    target_id = request.GET.get('target_id', '').strip()
    start_date = request.GET.get('start_date', '').strip()
    end_date = request.GET.get('end_date', '').strip()
    start_value = end_value = None
    try:
        start_value = date.fromisoformat(start_date) if start_date else None
        end_value = date.fromisoformat(end_date) if end_date else None
    except ValueError:
        start_value = end_value = None

    logs = OperationAuditLog.objects.select_related('actor').all()
    if query:
        logs = logs.filter(
            Q(summary__icontains=query)
            | Q(action__icontains=query)
            | Q(target_model__icontains=query)
            | Q(actor__username__icontains=query)
        )
    if actor_username:
        logs = logs.filter(actor__username=actor_username)
    if action:
        logs = logs.filter(action=action)
    if target_model:
        logs = logs.filter(target_model=target_model)
    if target_id:
        try:
            logs = logs.filter(target_id=UUID(target_id))
        except ValueError:
            logs = logs.none()
    if start_value:
        logs = logs.filter(created_at__date__gte=start_value)
    if end_value:
        logs = logs.filter(created_at__date__lte=end_value)

    page = Paginator(logs.order_by('-created_at'), 50).get_page(request.GET.get('page'))
    for log in page:
        log.before_json = json.dumps(log.before_data or {}, ensure_ascii=False, indent=2, default=str)
        log.after_json = json.dumps(log.after_data or {}, ensure_ascii=False, indent=2, default=str)

    return render(request, 'audit_log_list.html', {
        'audit_logs': page,
        'page_obj': page,
        'page_size': page.paginator.per_page,
        'filter_suffix': _build_filter_suffix(request),
        'query': query,
        'selected_actor': actor_username,
        'selected_action': action,
        'selected_target_model': target_model,
        'target_id': target_id,
        'start_date': start_date,
        'end_date': end_date,
        'actors': get_user_model().objects.filter(
            operation_audit_logs__isnull=False,
        ).distinct().order_by('username'),
        'actions': OperationAuditLog.objects.values_list('action', flat=True).distinct().order_by('action'),
        'target_models': OperationAuditLog.objects.values_list(
            'target_model', flat=True,
        ).distinct().order_by('target_model'),
        'user_can_use_admin': True,
        'user_is_operator': True,
        'user_is_system_admin': True,
        'user_role_label': _user_role_label(request.user, True, True),
    })


@role_required(is_system_administrator, message='当前账号没有数据一致性检查权限，如需开通请联系系统管理员。')
def consistency_check(request):
    if request.GET.get('download') == 'csv':
        return consistency_check_export(request)
    severity = request.GET.get('severity', '').strip()
    code = request.GET.get('code', '').strip()
    query = request.GET.get('q', '').strip()
    all_issues = build_consistency_issues()
    issues = all_issues[:]
    if severity in {'error', 'warning'}:
        issues = [item for item in issues if item['severity'] == severity]
    if code:
        issues = [item for item in issues if item['code'] == code]
    if query:
        query_lower = query.casefold()
        issues = [
            item for item in issues
            if query_lower in ' '.join(
                str(item[key]) for key in ('code', 'object_type', 'target', 'message')
            ).casefold()
        ]
    page = Paginator(issues, 50).get_page(request.GET.get('page'))
    return render(request, 'consistency_check.html', {
'page_obj': page,
        'page_size': page.paginator.per_page,
        'filter_suffix': _build_filter_suffix(request),
                'issues': page,
        'issue_count': len(issues),
        'error_count': sum(item['severity'] == 'error' for item in issues),
        'warning_count': sum(item['severity'] == 'warning' for item in issues),
        'severity': severity,
        'code': code,
        'query': query,
        'codes': sorted({item['code'] for item in all_issues}),
        'user_can_use_admin': True,
        'user_is_operator': True,
        'user_is_system_admin': True,
        'user_role_label': _user_role_label(request.user, True, True),
    })


@role_required(is_system_administrator, message='当前账号没有数据一致性检查导出权限，如需开通请联系系统管理员。')
def consistency_check_export(request):
    issues = build_consistency_issues()
    response = HttpResponse(content_type='text/csv; charset=utf-8')
    response['Content-Disposition'] = 'attachment; filename="consistency-check.csv"'
    response.write('\ufeff')
    writer = csv.writer(response)
    writer.writerow(['级别', '问题代码', '对象类型', '对象', '问题说明', '处理建议', '详情链接'])
    for item in issues:
        writer.writerow(_csv_safe([
            '错误' if item['severity'] == 'error' else '警告',
            item['code'], item['object_type'], item['target'], item['message'], item['suggestion'], item['url'],
        ]))
    return response


def _warehouse_filtered_assets(request):
    """按仓库管理页的 GET 条件过滤资产 queryset。

    页面视图与 CSV 导出共用，保证「导出的就是当前筛选结果」。
    返回按页面默认顺序排序的资产 queryset（不含分页）。
    """
    query = request.GET.get('q', '').strip()
    status = request.GET.get('status', '').strip()
    location_state = request.GET.get('location_state', '').strip()
    availability_state = request.GET.get('availability_state', '').strip() or request.GET.get('availability', '').strip()
    quality_state = request.GET.get('quality_state', '').strip()
    disposition_state = request.GET.get('disposition_state', '').strip()
    warehouse_text = request.GET.get('warehouse', '').strip()
    location_text = request.GET.get('location', '').strip()
    item_type_text = request.GET.get('item_type', '').strip()
    warehouse_id = _normalized_uuid(warehouse_text)
    location_id = _normalized_uuid(location_text)
    item_type_id = _normalized_uuid(item_type_text)
    assets = Asset.objects.select_related('item_type', 'warehouse', 'location')
    if query:
        assets = assets.filter(asset_search_query(query)).distinct()
    selected_statuses = [value for value in status.split(',') if value]
    if selected_statuses:
        assets = assets.filter(status__in=selected_statuses)
    state_filters = {
        'location_state': location_state,
        'availability_state': availability_state,
        'quality_state': quality_state,
        'disposition_state': disposition_state,
    }
    valid_states = {
        'location_state': {value for value, _ in Asset.LocationState.choices},
        'availability_state': {value for value, _ in Asset.AvailabilityState.choices},
        'quality_state': {value for value, _ in Asset.QualityState.choices},
        'disposition_state': {value for value, _ in Asset.DispositionState.choices},
    }
    for field, value in state_filters.items():
        if value in valid_states[field]:
            assets = assets.filter(**{field: value})
    if warehouse_text and not warehouse_id:
        assets = assets.none()
    elif warehouse_id:
        assets = assets.filter(warehouse_id=warehouse_id)
    if location_text and not location_id:
        assets = assets.none()
    elif location_id:
        assets = assets.filter(location_id=location_id)
    if item_type_text and not item_type_id:
        assets = assets.none()
    elif item_type_id:
        assets = assets.filter(item_type_id=item_type_id)
    return assets


@role_required(can_view_reports, message='当前账号没有报表导出权限，如需开通请联系系统管理员。')
def warehouse_asset_export(request):
    """资产台账 CSV 导出：套用与台账页完全一致的筛选条件。

    采购金额属财务字段，无财务权限时不导出该列（与出入库导出同一口径）。
    """
    assets = _warehouse_filtered_assets(request).order_by(
        'warehouse__name', 'location__code', 'asset_code', 'system_asset_no',
    )
    response = HttpResponse(content_type='text/csv; charset=utf-8')
    response['Content-Disposition'] = 'attachment; filename="warehouse-assets.csv"'
    response.write('﻿')
    writer = csv.writer(response)
    show_financials = can_view_financials(request.user)
    header = ['资产编码', '系统编号', '资产名称', '生产厂家', '型号', '生产厂家 SN',
              '物品类型', '综合状态', '实物位置', '可用性', '质量状态', '处置状态',
              '仓库', '库位', '供应商', '质保到期日']
    if show_financials:
        header.append('采购金额（元）')
    writer.writerow(header)
    for asset in assets.iterator():
        row = [
            asset.asset_code or '暂未赋码', asset.system_asset_no, asset.name,
            asset.manufacturer, asset.model, asset.serial_number,
            asset.item_type.name if asset.item_type else '',
            asset.get_status_display(), asset.get_location_state_display(),
            asset.get_availability_state_display(), asset.get_quality_state_display(),
            asset.get_disposition_state_display(),
            asset.warehouse.name if asset.warehouse else '未入库',
            asset.location.code if asset.location else '',
            asset.supplier, asset.warranty_until.isoformat() if asset.warranty_until else '',
        ]
        if show_financials:
            row.append(asset.purchase_amount if asset.purchase_amount is not None else '')
        writer.writerow(_csv_safe(row))
    return response


@role_required(is_warehouse_operator, message='当前账号没有仓库管理权限，如需开通请联系系统管理员。')
def warehouse_management(request):
    query = request.GET.get('q', '').strip()
    status = request.GET.get('status', '').strip()
    location_state = request.GET.get('location_state', '').strip()
    availability_state = request.GET.get('availability_state', '').strip() or request.GET.get('availability', '').strip()
    quality_state = request.GET.get('quality_state', '').strip()
    disposition_state = request.GET.get('disposition_state', '').strip()
    warehouse_text = request.GET.get('warehouse', '').strip()
    location_text = request.GET.get('location', '').strip()
    item_type_text = request.GET.get('item_type', '').strip()
    warehouse_id = _normalized_uuid(warehouse_text)
    location_id = _normalized_uuid(location_text)
    item_type_id = _normalized_uuid(item_type_text)
    tab = request.GET.get('tab', 'assets')
    # 视图模式（2026-12-02 重做）
    #   list  = 平铺明细（默认，仓管查东西最快）
    #   group = 按物品类型分组，组内仍是明细
    # 原来叫 assets/types，types 是统计表；现在 types 改为分组明细。
    asset_view = request.GET.get('view', 'list').strip()
    if asset_view not in {'list', 'group'}:
        asset_view = 'list'
    # 类型汇总 -> 单件资产是一次性的钻取上下文。
    # 返回汇总页时清掉该上下文带来的 item_type，避免把明细筛选误留在汇总页。
    from_type_drilldown = request.GET.get('from_type') == '1'
    selected_statuses = [value for value in status.split(',') if value]
    # 资产过滤逻辑与 CSV 导出共用 _warehouse_filtered_assets，保证口径一致。
    assets = _warehouse_filtered_assets(request)

    stock_items = StockItem.objects.select_related('item_type', 'warehouse', 'location').order_by('name')
    if query:
        stock_items = stock_items.filter(
            Q(name__icontains=query) | Q(code__icontains=query) | Q(item_type__name__icontains=query)
        ).distinct()
    if warehouse_text and not warehouse_id:
        stock_items = stock_items.none()
    elif warehouse_id:
        stock_items = stock_items.filter(warehouse_id=warehouse_id)
    if location_text and not location_id:
        stock_items = stock_items.none()
    elif location_id:
        stock_items = stock_items.filter(location_id=location_id)
    if item_type_text and not item_type_id:
        stock_items = stock_items.none()
    elif item_type_id:
        stock_items = stock_items.filter(item_type_id=item_type_id)
    low_serialized_types = _serialized_type_availability(
        ItemType.objects.filter(is_serialized=True, safety_stock__gt=0)
    ).filter(available_count__lt=F('safety_stock'))
    low_stock = _stock_item_availability(
        StockItem.objects.filter(safety_stock__gt=0)
    ).filter(available_count__lte=F('safety_stock')).count() + low_serialized_types.count()

    # 类型聚合使用同一个已过滤资产子查询，避免逐类型查询造成 N+1。
    asset_ids = assets.values('pk')
    asset_type_groups = ItemType.objects.filter(
        is_serialized=True,
        assets__in=asset_ids,
    ).annotate(
        total_count=Count('assets', filter=Q(assets__in=asset_ids), distinct=True),
        in_stock_count=Count(
            'assets',
            filter=Q(assets__in=asset_ids, assets__status=Asset.Status.IN_STOCK),
            distinct=True,
        ),
        available_count=Count(
            'assets',
            filter=Q(assets__in=asset_ids) & available_asset_filter('assets__'),
            distinct=True,
        ),
        reserved_count=Count(
            'assets',
            filter=Q(
                assets__in=asset_ids,
                assets__reservations__status=InventoryReservation.Status.ACTIVE,
            ),
            distinct=True,
        ),
        maintenance_count=Count(
            'assets',
            filter=Q(
                assets__in=asset_ids,
                assets__status__in=[Asset.Status.MAINTENANCE, Asset.Status.REPAIRING],
            ),
            distinct=True,
        ),
        terminal_count=Count(
            'assets',
            filter=Q(
                assets__in=asset_ids,
                assets__status__in=[
                    Asset.Status.SOLD, Asset.Status.SCRAPPED, Asset.Status.LOST,
                    Asset.Status.DISABLED, Asset.Status.RETURNED_TO_VENDOR,
                ],
            ),
            distinct=True,
        ),
        history_action_count=Count(
            'assets__transactions',
            filter=Q(assets__in=asset_ids),
            distinct=True,
        ),
        last_activity_at=Max(
            'assets__transactions__created_at',
            filter=Q(assets__in=asset_ids),
        ),
    ).order_by('name')
    for item_type in asset_type_groups:
        item_type.unavailable_count = max(item_type.total_count - item_type.available_count, 0)
        item_type.stock_state = (
            '低于安全库存' if item_type.safety_stock and item_type.available_count < item_type.safety_stock
            else '达到安全库存'
        )
    page_size = request.GET.get('page_size', '').strip()
    if not page_size:
        preference = UserListPreference.objects.filter(
            user=request.user, list_key='warehouse_management',
        ).first()
        if preference and isinstance(preference.columns, dict):
            page_size = str(preference.columns.get('page_size', ''))
    # 2026-12-07 问题 4 修复：
    # 原白名单 {50,100,200} + 默认 100，与其他页面 {20,50,100} + 默认 50 不一致，
    # 导致 ?page_size=20 不合法被静默回退成 100，用户看到「切换无效」。
    page_size = int(page_size) if page_size in {'20', '50', '100'} else 50
    # 列排序：同一列再次点击切换升降序，白名单之外一律回落默认排序。
    asset_sort_fields = {
        'code': 'asset_code',
        'name': 'name',
        'sn': 'serial_number',
        'item_type': 'item_type__name',
        'status': 'status',
        'warehouse': 'warehouse__name',
        'system': 'system_asset_no',
    }
    sort = request.GET.get('sort', '').strip()
    direction = request.GET.get('dir', 'asc').strip()
    if sort not in asset_sort_fields:
        sort = ''
    if direction not in {'asc', 'desc'}:
        direction = 'asc'
    if sort:
        order = asset_sort_fields[sort]
        # 空编码在库里是空字符串而不是 NULL，nulls_last 对它无效，
        # 而空串在升序时会排到最前，把“待赋码”全部顶到首页。
        # 这里显式用「非空优先」打一层排序键，保证空值始终沉底。
        field = F(order)
        blank_flag = Case(
            When(**{f'{order}__isnull': True}, then=Value(1)),
            When(**{f'{order}__exact': ''}, then=Value(1)),
            default=Value(0),
            output_field=IntegerField(),
        )
        order_expr = field.asc() if direction == 'asc' else field.desc()
        assets = assets.annotate(_blank=blank_flag).order_by('_blank', order_expr)
    else:
        assets = assets.order_by(
            'warehouse__name', 'location__code', 'asset_code', 'system_asset_no',
        )
    # 2026-12-07：页码参数兼容统一分页组件的 page
    _asset_page_no = request.GET.get('asset_page') or request.GET.get('page') or '1'
    asset_page = Paginator(assets, page_size).get_page(_asset_page_no)

    # 标记每个资产的预占状态（2026-12-03 R14-P2-02）
    #
    # 为什么需要：
    #   工作台「在库可用资产」统计排除预占后的数量（2），
    #   而资产页筛「在库」得到 status=in_stock 全部（6）。
    #   用户看到不同数字会困惑。给预占资产加标识后可自解释。
    #
    # 注意：必须放在 Paginator 之后 ——
    #   assets 在前面被多次重新赋值（order_by / annotate），
    #   只有在 asset_page.object_list 上标记才能传到模板。
    #
    # 用一次批量查询避免 N+1。
    try:
        # 注意：InventoryReservation 已在模块顶部 import（L268），
        # 这里不要再写局部 import —— 否则 Python 会把它当成局部变量，
        # 导致函数前面 L1967 的引用报 UnboundLocalError。
        _page_assets = list(asset_page.object_list)
        if _page_assets:
            _reserved_ids = set(
                InventoryReservation.objects.filter(
                    status=InventoryReservation.Status.ACTIVE,
                    asset__in=_page_assets,
                ).values_list('asset_id', flat=True)
            )
            for _a in _page_assets:
                _a.is_reserved = _a.id in _reserved_ids
    except Exception:
        # 预占标记是增强信息，失败不能影响页面渲染
        pass


    # 分组视图数据（2026-12-02）
    # 不只给统计数，还要给每个类型的明细行，这样组头可折叠、组内可操作。
    # 注意：分组视图不分页（仓库场景下单个类型很少超过 100 件），
    # 要分页就切回列表视图。
    grouped_assets = []
    if asset_view == 'group':
        from collections import OrderedDict

        # 按物品类型归集当前页的资产
        buckets = OrderedDict()
        for asset in asset_page:
            key = asset.item_type_id
            if key not in buckets:
                buckets[key] = {
                    'item_type': asset.item_type,
                    'assets': [],
                    'in_stock': 0,
                    'unavailable': 0,
                }
            buckets[key]['assets'].append(asset)
            if asset.status == Asset.Status.IN_STOCK:
                buckets[key]['in_stock'] += 1
            else:
                buckets[key]['unavailable'] += 1

        # 附带类型的编码与最低库存，供组头显示
        type_ids = list(buckets.keys())
        type_meta = {
            obj.id: obj
            for obj in ItemType.objects.filter(id__in=type_ids)
        }
        for key, bucket in buckets.items():
            meta = type_meta.get(key)
            bucket['code'] = meta.code if meta else ''
            bucket['safety_stock'] = meta.safety_stock if meta else 0
            bucket['total'] = len(bucket['assets'])
            grouped_assets.append(bucket)
    _stock_page_no = request.GET.get('stock_page') or request.GET.get('page') or '1'
    stock_page = Paginator(stock_items, page_size).get_page(_stock_page_no)
    filter_params = {
        'q': query,
        'status': status,
        'location_state': location_state,
        'availability_state': availability_state,
        'quality_state': quality_state,
        'disposition_state': disposition_state,
        'warehouse': warehouse_id,
        'location': location_id,
        'item_type': item_type_id,
        'page_size': page_size,
        'sort': sort,
        'dir': direction if sort else '',
    }
    filter_params = {key: value for key, value in filter_params.items() if value not in ('', None)}
    type_filter_params = dict(filter_params)
    if from_type_drilldown:
        type_filter_params.pop('item_type', None)
    type_filter_params.pop('sort', None)
    type_filter_params.pop('dir', None)
    # 检索框常驻，其余筛选条件收进面板；这里统计面板里有几项生效。
    advanced_count = sum(1 for value in (
        status, location_state, availability_state, quality_state,
        disposition_state, warehouse_id, location_id, item_type_id,
    ) if value not in ('', None))
    # 表头点击链接：升序 → 降序 → 还原初始顺序，三态循环。
    base_params = {k: v for k, v in filter_params.items() if k not in {'sort', 'dir'}}
    asset_sort_links = {}
    for key in asset_sort_fields:
        if sort == key:
            next_dir = '' if direction == 'desc' else 'desc'
        else:
            next_dir = 'asc'
        params = {**base_params, 'tab': 'assets'}
        if next_dir:
            params.update({'sort': key, 'dir': next_dir})
        asset_sort_links[key] = urlencode(params)
    # 「还原初始顺序」：丢掉 sort/dir，回到默认的按更新时间倒序。
    asset_reset_sort_url = urlencode({**base_params, 'tab': 'assets'})
    # 搜索框旁的「清空」：清掉搜索词与全部筛选条件，但保留当前标签页和视图，
    # 避免用户点清空后跳到另一个视图。每页条数属于显示偏好，不随筛选一起重置。
    current_tab = tab if tab in {'assets', 'stock'} else 'assets'
    reset_params = {'tab': current_tab}
    if current_tab == 'assets':
        reset_params['view'] = asset_view
    asset_reset_filter_query = urlencode(reset_params)
    # page_size 与排序不是"筛选条件"，判断是否可清空时要排除，否则按钮永远是可点状态。
    has_active_filters = bool({
        key: value for key, value in filter_params.items()
        if key not in {'page_size', 'sort', 'dir'}
    })
    return render(request, 'warehouse_management.html', {
        'assets': asset_page,
        'page_obj': asset_page,
        'page_size': page_size,
        'filter_suffix': _build_filter_suffix(request),
        'stock_items': stock_page,
        'query': query,
        'selected_status': status,
        'selected_statuses': selected_statuses,
        'selected_location_state': location_state,
        'selected_availability_state': availability_state,
        'selected_quality_state': quality_state,
        'selected_disposition_state': disposition_state,
        'page_size': page_size,
        'selected_warehouse': warehouse_id,
        'selected_location': location_id,
        'selected_item_type': item_type_id,
        'active_tab': tab if tab in {'assets', 'stock'} else 'assets',
        'asset_view': asset_view,
        'asset_type_groups': asset_type_groups,
        'grouped_assets': grouped_assets,
        'warehouses': Warehouse.objects.filter(is_active=True).order_by('name'),
        'locations': Location.objects.filter(is_active=True).select_related('warehouse').order_by('warehouse__name', 'code'),
        'item_types': ItemType.objects.order_by('name'),
        # 筛选项分组（2026-12-01）：高频项在前，低频项收进「更多」optgroup
        'status_choice_groups': _split_choices_common(
            Asset.Status.choices,
            {'in_stock', 'borrowed', 'issued', 'repairing'}),
        'location_choice_groups': _split_choices_common(
            Asset.LocationState.choices,
            {'in_warehouse', 'out_on_loan', 'out_issued'}),
        'availability_choice_groups': _split_choices_common(
            Asset.AvailabilityState.choices, set()),
        'quality_choice_groups': _split_choices_common(
            Asset.QualityState.choices,
            {'normal', 'maintenance', 'repairing', 'damaged'}),
        'disposition_choice_groups': _split_choices_common(
            Asset.DispositionState.choices, set()),
        # 兼容：保留原变量（其他地方可能引用）
        'status_choices': Asset.Status.choices,
        'location_state_choices': Asset.LocationState.choices,
        'availability_state_choices': Asset.AvailabilityState.choices,
        'quality_state_choices': Asset.QualityState.choices,
        'disposition_state_choices': Asset.DispositionState.choices,
        'asset_filter_query': urlencode({**filter_params, 'tab': 'assets'}),
        'asset_type_filter_query': urlencode({**type_filter_params, 'tab': 'assets', 'view': 'group'}),
        'asset_reset_filter_query': asset_reset_filter_query,
        'has_active_filters': has_active_filters,
        'stock_filter_query': urlencode({**filter_params, 'tab': 'stock'}),
        'asset_count': assets.count(),
        'stock_item_count': stock_items.count(),
        'low_stock_count': low_stock,
        'low_serialized_types': low_serialized_types,
        # 资产行“查看 / 编辑”的返程地址：带着当前筛选和页码进去，
        # 编辑页保存后按这个地址跳回，仓管不会每次都被弹回第一页。
        'asset_return_query': _preserved_query(request),
        'sort': sort,
        'dir': direction,
        'asset_sort_links': asset_sort_links,
        'asset_reset_sort_url': asset_reset_sort_url,
        'sort_label': {
            'code': '资产编码',
            'name': '资产名称',
            'sn': '生产厂家 SN',
            'item_type': '物品类型',
            'status': '状态',
            'warehouse': '仓库 / 库位',
            'system': '系统编号',
        }.get(sort, ''),
        # 高级筛选面板：有任一条件生效时默认展开，并在摘要上显示条件数。
        'advanced_active': advanced_count > 0,
        'advanced_count': advanced_count,
        'user_can_manage_inventory': can_manage_inventory(request.user),
        'user_can_use_admin': is_system_administrator(request.user),
        'user_is_operator': True,
        'user_is_system_admin': is_system_administrator(request.user),
        'user_role_label': _user_role_label(request.user, True, is_system_administrator(request.user)),
    })


@role_required(can_manage_inventory, message='当前账号没有库存资料维护权限，如需开通请联系系统管理员。')
def warehouse_item_create(request):
    return render(request, 'warehouse_item_create.html', {
        'can_edit_asset': is_system_administrator(request.user),
        'user_can_use_admin': is_system_administrator(request.user),
        'user_is_operator': True,
        'user_is_system_admin': is_system_administrator(request.user),
        'user_role_label': _user_role_label(request.user, True, is_system_administrator(request.user)),
    })


@role_required(is_warehouse_operator, message='当前账号没有库存提醒权限，如需开通请联系系统管理员。')
def low_stock_alerts(request):
    serialized_types = _serialized_type_availability(
        ItemType.objects.filter(is_serialized=True, safety_stock__gt=0)
    ).filter(available_count__lt=F('safety_stock')).order_by('name')
    stock_items = _stock_item_availability(
        StockItem.objects.select_related('item_type', 'warehouse', 'location').filter(safety_stock__gt=0)
    ).filter(available_count__lte=F('safety_stock')).order_by('name')
    rows = []
    for item_type in serialized_types:
        location = Asset.objects.filter(
            available_asset_filter(), item_type=item_type,
        ).select_related('warehouse', 'location').first()
        rows.append({
            'kind': '单件资产', 'name': item_type.name, 'code': item_type.code,
            'current': item_type.available_count, 'safety_stock': item_type.safety_stock,
            'shortage': max(item_type.safety_stock - item_type.available_count, 0), 'unit': item_type.unit,
            'warehouse': location.warehouse if location else None,
            'location': location.location if location else None,
            'updated_at': item_type.updated_at,
            'url': f'{reverse("warehouse_management")}?tab=assets&item_type={item_type.id}&status=in_stock',
        })
    for stock_item in stock_items:
        rows.append({
            'kind': '耗材配件', 'name': stock_item.name, 'code': stock_item.code,
            'current': stock_item.available_count, 'safety_stock': stock_item.safety_stock,
            'shortage': max(stock_item.safety_stock - stock_item.available_count, 0), 'unit': stock_item.unit,
            'warehouse': stock_item.warehouse, 'location': stock_item.location,
            'updated_at': stock_item.updated_at,
            'url': reverse('warehouse_stock_item_edit', args=[stock_item.id]),
        })
    rows.sort(key=lambda row: (-row['shortage'], row['name']))
    # 逾期借用明细（2026-12-04 从「库存占用」迁移至此）
    #
    # 为什么迁移：
    #   逾期借用是「风险监控」，不是「库存占用」。
    #   库存占用回答「谁占了库存」，逾期借用回答「谁该还没还」。
    #   放在库存预警页与其它风险提醒同处，职责一致。
    from datetime import timedelta as _td

    from django.utils import timezone as _tz

    from apps.workflow.models import StockItemLoan as _StockItemLoan
    from apps.workflow.models import WorkflowRequest as _WR
    from apps.workflow.models import WorkflowRequestLine as _WRL

    _today = _tz.localdate()
    overdue_asset_rows = list(_WRL.objects.filter(
        request__request_type=_WR.RequestType.BORROW,
        request__status=_WR.Status.DONE,
        request__expected_return_date__lt=_today,
        asset__status='borrowed',
    ).select_related(
        'request__applicant', 'asset__item_type', 'asset__warehouse', 'asset__location',
    ).order_by('request__expected_return_date', 'request__applicant__username')[:100])
    overdue_stock_rows = list(_StockItemLoan.objects.filter(
        status=_StockItemLoan.Status.ACTIVE,
        outstanding_quantity__gt=0,
        expected_return_date__lt=_today,
    ).select_related(
        'borrower', 'stock_item__warehouse', 'stock_item__location', 'source_line__request',
    ).order_by('expected_return_date', 'borrower__username')[:100])
    overdue_total = len(overdue_asset_rows) + len(overdue_stock_rows)

        # 移动端分页（2026-12-04）：29 条卡片 = 3264px，移动端每页 20 条。
    try:
        mobile_limit = int(request.GET.get('mobile_limit', '20'))
    except (TypeError, ValueError):
        mobile_limit = 20
    mobile_limit = max(20, min(mobile_limit, 200))
    mobile_alert_rows = rows[:mobile_limit]
    mobile_has_more = len(rows) > mobile_limit
    mobile_next_limit = min(mobile_limit + 20, len(rows))
    mobile_limit_query = f'mobile_limit={mobile_next_limit}'

    # 分页（2026-12-04 问题 2：全站统一分页，每页默认 50）
    from django.core.paginator import Paginator as _Paginator

    try:
        page_size = int(request.GET.get('page_size', '50'))
    except (TypeError, ValueError):
        page_size = 50
    if page_size not in (20, 50, 100):
        page_size = 50

    _paginator = _Paginator(rows, page_size)
    page_obj = _paginator.get_page(request.GET.get('page', '1'))
    rows = list(page_obj.object_list)

    # 右侧「逾期借用未还」独立分页（2026-12-07 问题 2）
    #
    # 原来左右分栏只有左侧被分页，右侧全量渲染，一个分页条只管左半边。
    # 现在两侧各自独立：左侧 page/page_size，右侧 opage/osize。
    _overdue_rows = []
    for line in overdue_asset_rows:
        _overdue_rows.append({
            'borrower': line.request.applicant.username,
            'item': line.asset.name,
            'code': line.asset.asset_code or '',
            'due_date': line.request.expected_return_date,
            'location': (line.asset.warehouse.name if line.asset.warehouse else '未分配')
                        + ' / ' + (line.asset.location.code if line.asset.location else '—'),
            'request_no': line.request.request_no,
            'request_id': line.request.id,
        })
    for loan in overdue_stock_rows:
        _overdue_rows.append({
            'borrower': loan.borrower.username,
            'item': f'{loan.stock_item.name} × {loan.outstanding_quantity}',
            'code': loan.stock_item.code or '',
            'due_date': loan.expected_return_date,
            'location': (loan.stock_item.warehouse.name if loan.stock_item.warehouse else '未分配')
                        + ' / ' + (loan.stock_item.location.code if loan.stock_item.location else '—'),
            'request_no': loan.source_line.request.request_no,
            'request_id': loan.source_line.request.id,
        })

    try:
        overdue_page_size = int(request.GET.get('osize', '50'))
    except (TypeError, ValueError):
        overdue_page_size = 50
    if overdue_page_size not in (20, 50, 100):
        overdue_page_size = 50
    _overdue_paginator = _Paginator(_overdue_rows, overdue_page_size)
    overdue_page_obj = _overdue_paginator.get_page(request.GET.get('opage', '1'))
    overdue_rows = list(overdue_page_obj.object_list)

    # 右侧分页链接保留左侧页码，避免左侧被重置
    _oparams = request.GET.copy()
    _oparams.pop('opage', None)
    _oparams.pop('osize', None)
    overdue_filter_suffix = ('&' + _oparams.urlencode()) if _oparams else ''

    # 左侧分页链接保留右侧参数
    _params = request.GET.copy()
    _params.pop('page', None)
    _params.pop('page_size', None)
    filter_suffix = ('&' + _params.urlencode()) if _params else ''

    _params = request.GET.copy()
    _params.pop('page', None)
    _params.pop('page_size', None)
    filter_suffix = ('&' + _params.urlencode()) if _params else ''

    return render(request, 'low_stock_alerts.html', {
        'page_obj': page_obj,
        'page_size': page_size,
        'filter_suffix': filter_suffix,
        'alert_rows': rows,
        # 移动端分页（2026-12-04）：窄屏只渲染前 N 条卡片，避免 3264px 长页面
        'mobile_alert_rows': mobile_alert_rows,
        'mobile_limit': mobile_limit,
        'mobile_has_more': mobile_has_more,
        'mobile_next_limit': mobile_next_limit,
        'mobile_limit_query': mobile_limit_query,
        'overdue_rows': overdue_rows,
        'overdue_page_obj': overdue_page_obj,
        'overdue_page_size': overdue_page_size,
        'overdue_filter_suffix': overdue_filter_suffix,
        'overdue_asset_rows': overdue_asset_rows,
        'overdue_stock_rows': overdue_stock_rows,
        'overdue_total': overdue_total,
        'user_can_manage_inventory': can_manage_inventory(request.user),
        'user_can_use_admin': is_system_administrator(request.user),
        'user_is_operator': True,
        'user_is_system_admin': is_system_administrator(request.user),
        'user_role_label': _user_role_label(request.user, True, is_system_administrator(request.user)),
    })


@role_required(can_view_reports, message='当前账号没有质保到期查看权限，如需开通请联系系统管理员。')
def warranty_alerts(request):
    """资产质保到期提醒（2026-11-23 新增）。

    636 件资产里带质保到期日的不少，但此前系统没有任何「即将过保」入口，
    到期日只是一列静态数据。设备过保后维修费用从供应商承担变成自己承担，
    属于资产管理的刚需提示。
    """
    from apps.inventory.warranty_services import (
        DEFAULT_WARNING_DAYS,
        WARRANTY_WARNING_DAYS,
        days_left,
        warranty_expiring_queryset,
    )

    raw_days = request.GET.get('days', '')
    try:
        days = int(raw_days)
    except (TypeError, ValueError):
        days = DEFAULT_WARNING_DAYS
    if days not in WARRANTY_WARNING_DAYS:
        days = DEFAULT_WARNING_DAYS

    today = timezone.localdate()
    rows = []
    expired_count = expiring_count = 0
    for asset in warranty_expiring_queryset(days):
        remaining = days_left(asset)
        if remaining is None:
            continue
        is_expired = remaining < 0
        if is_expired:
            expired_count += 1
        else:
            expiring_count += 1
        rows.append({
            'asset': asset,
            'remaining': remaining,
            'is_expired': is_expired,
            'warranty_until': asset.warranty_until,
            # 已过保按过期最久排前面，即将过保按最快到期排前面
            'sort_key': remaining,
        })
    rows.sort(key=lambda row: row['sort_key'])

        # 移动端分页（2026-12-04）
    # 原因：63 条资产在移动端全渲染成卡片 = 9700px 高，要滑 145 屏。
    # 移动端每页 20 条，点「显示更多」递增。
    try:
        mobile_limit = int(request.GET.get('mobile_limit', '20'))
    except (TypeError, ValueError):
        mobile_limit = 20
    mobile_limit = max(20, min(mobile_limit, 200))
    mobile_rows = rows[:mobile_limit]
    mobile_has_more = len(rows) > mobile_limit
    mobile_next_limit = min(mobile_limit + 20, len(rows))
    mobile_limit_query = f'&mobile_limit={mobile_next_limit}'

    # 分页（2026-12-04 问题 2：全站统一分页，每页默认 50）
    from django.core.paginator import Paginator as _Paginator

    try:
        page_size = int(request.GET.get('page_size', '50'))
    except (TypeError, ValueError):
        page_size = 50
    if page_size not in (20, 50, 100):
        page_size = 50

    _paginator = _Paginator(rows, page_size)
    page_obj = _paginator.get_page(request.GET.get('page', '1'))
    rows = list(page_obj.object_list)

    _params = request.GET.copy()
    _params.pop('page', None)
    _params.pop('page_size', None)
    filter_suffix = ('&' + _params.urlencode()) if _params else ''

    return render(request, 'warranty_alerts.html', {
        'page_obj': page_obj,
        'page_size': page_size,
        'filter_suffix': filter_suffix,
        'rows': rows,
        # 移动端分页（2026-12-04）：窄屏只渲染前 N 条卡片，避免 9713px 长页面
        'mobile_rows': mobile_rows,
        'mobile_limit': mobile_limit,
        'mobile_has_more': mobile_has_more,
        'mobile_next_limit': mobile_next_limit,
        'mobile_limit_query': mobile_limit_query,
        'days': days,
        'day_choices': WARRANTY_WARNING_DAYS,
        'expired_count': expired_count,
        'expiring_count': expiring_count,
        'today': today,
        'user_can_use_admin': is_system_administrator(request.user),
        'user_is_operator': True,
        'user_is_system_admin': is_system_administrator(request.user),
        'user_role_label': _user_role_label(request.user, True, is_system_administrator(request.user)),
    })


@role_required(can_manage_inventory, message='当前账号没有补货建议查看权限，如需开通请联系系统管理员。')
def replenishment_suggestions(request):
    """将安全库存缺口整理为仓管可执行的补货清单。

    这是只读计算结果：不会自动改库存，也不会把建议当作采购订单。
    单件资产按物品类型汇总，耗材配件按具体物品汇总。
    """
    if request.method == 'POST' and request.POST.get('action') == 'create_purchase_draft':
        selections = []
        for selected in request.POST.getlist('selected_item'):
            try:
                source_type, source_id = selected.split(':', 1)
            except ValueError as exc:
                messages.error(request, '补货项目格式不正确，请刷新页面后重试。')
                return redirect('replenishment_suggestions')
            selections.append({
                'source_type': source_type,
                'source_id': source_id,
                'quantity': request.POST.get(f'purchase_quantity_{source_type}_{source_id}', '1'),
            })
        try:
            purchase_request = create_purchase_draft(
                request.user,
                selections,
                reason=request.POST.get('reason', ''),
                note=request.POST.get('note', ''),
            )
        except (ValueError, WorkflowError) as exc:
            messages.error(request, str(exc))
            return redirect('replenishment_suggestions')
        messages.success(request, f'采购草稿 {purchase_request.purchase_no} 已创建，请继续核对数量和说明。')
        return redirect('purchase_draft_edit', purchase_id=purchase_request.id)

    query = request.GET.get('q', '').strip()
    rows = []

    serialized_types = _serialized_type_availability(
        ItemType.objects.filter(is_serialized=True, safety_stock__gt=0)
    ).filter(available_count__lt=F('safety_stock')).order_by('name')
    for item_type in serialized_types:
        if query and not any(
            query.casefold() in value.casefold()
            for value in (item_type.name, item_type.code)
            if value
        ):
            continue
        available_assets = Asset.objects.filter(
            available_asset_filter(), item_type=item_type,
        ).select_related('warehouse', 'location')
        locations = sorted({
            ' / '.join(filter(None, [
                asset.warehouse.name if asset.warehouse else '未分配仓库',
                asset.location.code if asset.location else '未分配库位',
            ]))
            for asset in available_assets
        })
        rows.append({
            'source_type': 'item_type',
            'source_id': str(item_type.id),
            'kind': '单件资产',
            'name': item_type.name,
            'code': item_type.code,
            'current': item_type.available_count,
            'safety_stock': item_type.safety_stock,
            'suggested_quantity': max(item_type.safety_stock - item_type.available_count, 0),
            'unit': item_type.unit,
            'supplier': '按具体资产供应商确认',
            'locations': locations,
            'reference_cost': None,
            'reference_cost_label': '需按型号和供应商询价',
        })

    stock_items = _stock_item_availability(
        StockItem.objects.select_related('item_type', 'supplier_ref', 'warehouse', 'location').filter(
            safety_stock__gt=0,
        )
    ).filter(available_count__lte=F('safety_stock')).order_by('name')
    for stock_item in stock_items:
        searchable = ' '.join(filter(None, [
            stock_item.name,
            stock_item.code,
            stock_item.item_type.name if stock_item.item_type_id else '',
            stock_item.supplier,
            stock_item.supplier_ref.name if stock_item.supplier_ref_id else '',
        ]))
        if query and query.casefold() not in searchable.casefold():
            continue
        shortage = max(stock_item.safety_stock - stock_item.available_count, 0)
        reference_cost = stock_item.unit_cost * shortage if stock_item.unit_cost is not None else None
        rows.append({
            'source_type': 'stock_item',
            'source_id': str(stock_item.id),
            'kind': '耗材配件',
            'name': stock_item.name,
            'code': stock_item.code,
            'current': stock_item.available_count,
            'safety_stock': stock_item.safety_stock,
            'suggested_quantity': shortage,
            'unit': stock_item.unit,
            'supplier': stock_item.supplier_ref.name if stock_item.supplier_ref_id else (stock_item.supplier or '未填写'),
            'locations': [' / '.join(filter(None, [
                stock_item.warehouse.name if stock_item.warehouse else '未分配仓库',
                stock_item.location.code if stock_item.location else '未分配库位',
            ]))],
            'reference_cost': reference_cost,
            'reference_cost_label': f'按单价 {stock_item.unit_cost:.2f} 元估算' if stock_item.unit_cost is not None else '未填写单价',
        })

    rows.sort(key=lambda row: (-row['suggested_quantity'], row['name']))
    if request.GET.get('download') == 'csv':
        response = HttpResponse(content_type='text/csv; charset=utf-8-sig')
        response['Content-Disposition'] = "attachment; filename*=UTF-8''replenishment-suggestions.csv"
        writer = csv.writer(response)
        writer.writerow(['管理方式', '物品名称', '编码', '当前可用量', '最低库存提醒值', '建议补货量', '单位', '供应商', '仓库/库位', '参考补货金额（元）', '说明'])
        for row in rows:
            writer.writerow(_csv_safe([
                row['kind'], row['name'], row['code'], row['current'], row['safety_stock'],
                row['suggested_quantity'], row['unit'], row['supplier'], '；'.join(row['locations']),
                row['reference_cost'] if row['reference_cost'] is not None else '', row['reference_cost_label'],
            ]))
        return response

    return render(request, 'replenishment_suggestions.html', {
        'rows': rows,
        'query': query,
        'total_suggested_quantity': sum(row['suggested_quantity'] for row in rows),
        'reference_cost_total': sum((row['reference_cost'] or Decimal('0')) for row in rows),
        'user_can_use_admin': is_system_administrator(request.user),
        'user_is_operator': True,
        'user_is_system_admin': is_system_administrator(request.user),
        'user_role_label': _user_role_label(request.user, True, is_system_administrator(request.user)),
    })


# ────────────────────────────────────────────────────────────────────────────
# region 报表与看板
# ────────────────────────────────────────────────────────────────────────────

@role_required(can_manage_inventory, message='当前账号没有采购草稿查看权限，如需开通请联系系统管理员。')
def purchase_draft_list(request):
    """采购入库（2026-12-04 问题 7+8：三 Tab 合并为单一列表）。

    用户：
      「采购管理为什么还要采用三个 tab 形式？这三个数据都必须要吗？」
      「只保留采购入库这个功能即可」

    设计：
      数据模型保留三层（PurchaseRequest → PurchaseOrder → PurchaseReceipt），
      因为这是采购入库的必然链路，但 UI 只呈现一个列表。

      每行 = 一次采购的完整记录，状态由链路自动推导：
        草稿 → 待审批 → 已通过 → 已下单 → 部分到货 → 已入库
    """
    if request.method == 'POST' and request.POST.get('action') == 'submit_purchase':
        purchase_request = get_object_or_404(PurchaseRequest, pk=request.POST.get('purchase_id'))
        try:
            submit_purchase_request(purchase_request, request.user)
        except WorkflowError as exc:
            messages.error(request, str(exc))
        else:
            messages.success(request, f'采购申请 {purchase_request.purchase_no} 已提交审批。')
        return redirect('purchase_draft_list')

    # 一次性取全部采购申请，并带上关联的订单和到货单
    requests_qs = PurchaseRequest.objects.select_related(
        'applicant', 'designated_approver', 'approved_by',
    ).prefetch_related(
        'lines',
        'purchase_order__lines',
        'purchase_order__receipts',
    ).exclude(status=PurchaseRequest.Status.ARCHIVED).order_by('-created_at')

    # 合并成统一行
    rows = []
    for pr in requests_qs:
        order = getattr(pr, 'purchase_order', None)
        receipts = list(order.receipts.all()) if order else []
        receipt = receipts[-1] if receipts else None

        # 状态推导
        if receipt:
            if order and order.status == PurchaseOrder.Status.RECEIVED:
                status_key, status_label = 'received', '已入库'
            else:
                status_key, status_label = 'partial', '部分到货'
        elif order:
            status_key, status_label = 'ordered', order.get_status_display()
        else:
            status_key = {
                'draft': 'draft',
                'pending_approval': 'pending',
                'approved': 'approved',
                'rejected': 'rejected',
            }.get(pr.status, 'draft')
            status_label = pr.get_status_display()

        # 物品摘要
        lines = list(pr.lines.all())
        first_line = lines[0] if lines else None
        if first_line:
            item_text = f'{first_line.name_snapshot} × {first_line.quantity} {first_line.unit}'
            if len(lines) > 1:
                item_text += f' 等 {len(lines)} 项'
        else:
            item_text = '—'

        # 金额（取订单明细单价或申请参考单价）
        amount = None
        if order:
            total = sum(
                (line.unit_cost or 0) * line.ordered_quantity
                for line in order.lines.all()
                if line.unit_cost
            )
            amount = total if total else None
        elif first_line and first_line.reference_amount:
            amount = first_line.reference_amount

        rows.append({
            'pr': pr,
            'order': order,
            'receipt': receipt,
            'status_key': status_key,
            'status_label': status_label,
            'item_text': item_text,
            'supplier': (first_line.supplier_snapshot if first_line else '') or '—',
            'amount': amount,
            'received_at': receipt.received_date if receipt else None,
        })

    # 筛选（状态）
    selected_status = request.GET.get('status', '').strip()
    if selected_status:
        rows = [r for r in rows if r['status_key'] == selected_status]

    # 分页
    from django.core.paginator import Paginator as _Paginator

    try:
        page_size = int(request.GET.get('page_size', '50'))
    except (TypeError, ValueError):
        page_size = 50
    if page_size not in (20, 50, 100):
        page_size = 50

    _paginator = _Paginator(rows, page_size)
    page_obj = _paginator.get_page(request.GET.get('page', '1'))
    rows = list(page_obj.object_list)

    _params = request.GET.copy()
    _params.pop('page', None)
    _params.pop('page_size', None)
    filter_suffix = ('&' + _params.urlencode()) if _params else ''

    # 状态筛选选项
    status_choices = [
        ('draft', '草稿'),
        ('pending', '待审批'),
        ('approved', '已通过'),
        ('ordered', '已下单'),
        ('partial', '部分到货'),
        ('received', '已入库'),
        ('rejected', '已驳回'),
    ]

    return render(request, 'purchase_draft_list.html', {
        'rows': rows,
        'page_obj': page_obj,
        'page_size': page_size,
        'filter_suffix': filter_suffix,
        'selected_status': selected_status,
        'status_choices': status_choices,
        'query': '',
        'user_can_manage_inventory': can_manage_inventory(request.user),
        'user_can_use_admin': is_system_administrator(request.user),
        'user_is_operator': True,
        'user_is_system_admin': is_system_administrator(request.user),
        'user_role_label': _user_role_label(request.user, True, is_system_administrator(request.user)),
    })


@role_required(
    # R17-P0-01：补鉴权，但口径要与业务一致 ——
    # 采购详情页要同时服务「录入/下单的人」「审批的人」「执行入库的人」。
    # 只写 can_manage_inventory(warehouse_entry) 会把审批人挡在门外。
    lambda u: (can_manage_inventory(u) or can_approve_workflow(u)
               or can_execute_inventory(u)),
    message='当前账号没有采购入库查看权限，如需开通请联系系统管理员。',
)
def purchase_draft_detail(request, purchase_id):
    purchase_request = get_object_or_404(
        PurchaseRequest.objects.select_related('applicant', 'designated_approver', 'approved_by').prefetch_related('lines'),
        pk=purchase_id,
    )
    if request.method == 'POST':
        action = request.POST.get('action', '')
        try:
            if action == 'submit':
                submit_purchase_request(purchase_request, request.user)
                messages.success(request, f'采购申请 {purchase_request.purchase_no} 已提交审批。')
            elif action == 'approve':
                approve_purchase_request(purchase_request, request.user, request.POST.get('comment', ''))
                messages.success(request, '采购申请已通过审批。')
            elif action == 'reject':
                reject_purchase_request(purchase_request, request.user, request.POST.get('comment', ''))
                messages.success(request, '采购申请已驳回，并已记录原因。')
            elif action == 'reopen':
                reopen_purchase_request(purchase_request, request.user)
                messages.success(request, '采购申请已恢复为草稿，可以重新编辑。')
            elif action == 'create_order':
                create_purchase_order(purchase_request, request.user)
                messages.success(request, '采购订单已生成，请继续下达采购。')
            else:
                raise WorkflowError('不支持的采购申请操作。')
        except WorkflowError as exc:
            messages.error(request, str(exc))
        return redirect('purchase_draft_detail', purchase_id=purchase_request.id)

    can_submit = can_manage_inventory(request.user) and purchase_request.status == PurchaseRequest.Status.DRAFT
    can_approve_purchase = bool(
        can_approve_workflow(request.user)
        and purchase_request.status == PurchaseRequest.Status.PENDING_APPROVAL
        and (not purchase_request.designated_approver_id or purchase_request.designated_approver_id == request.user.id)
    )
    can_reopen = can_manage_inventory(request.user) and purchase_request.status == PurchaseRequest.Status.REJECTED
    purchase_order = getattr(purchase_request, 'purchase_order', None)
    return render(request, 'purchase_draft_detail.html', {
        'purchase_request': purchase_request,
        'purchase_order': purchase_order,
        'can_submit': can_submit,
        'can_approve_purchase': can_approve_purchase,
        'can_reopen': can_reopen,
        'can_create_order': can_manage_inventory(request.user) and purchase_request.status == PurchaseRequest.Status.APPROVED and not purchase_order,
        'user_can_use_admin': is_system_administrator(request.user),
        'user_is_operator': True,
        'user_is_system_admin': is_system_administrator(request.user),
        'user_role_label': _user_role_label(request.user, True, is_system_administrator(request.user)),
    })


@role_required(lambda user: can_manage_inventory(user) or can_execute_inventory(user), message='当前账号没有采购订单权限，如需开通请联系系统管理员。')
def purchase_order_list(request):
    """采购订单（2026-12-04 合并后重定向）。

    保留此路由以兼容旧链接和书签，
    实际内容已合并到「采购管理」页的「采购订单」Tab。
    """
    return redirect('/warehouse/purchase-drafts/?tab=order')


@role_required(lambda user: can_manage_inventory(user) or can_execute_inventory(user), message='当前账号没有采购订单权限，如需开通请联系系统管理员。')
def purchase_order_detail(request, order_id):
    order = get_object_or_404(
        PurchaseOrder.objects.select_related(
            'purchase_request', 'purchase_request__applicant', 'created_by',
        ).prefetch_related('lines__purchase_request_line', 'receipts__lines'),
        pk=order_id,
    )
    if request.method == 'POST':
        action = request.POST.get('action', '')
        try:
            if action == 'place':
                expected_date = request.POST.get('expected_delivery_date', '').strip()
                expected_delivery_date = date.fromisoformat(expected_date) if expected_date else None
                place_purchase_order(order, request.user, expected_delivery_date, request.POST.get('note', ''))
                messages.success(request, '采购订单已下达。')
            elif action == 'cancel':
                cancel_purchase_order(order, request.user, request.POST.get('reason', ''))
                messages.success(request, '采购订单已取消。')
            elif action == 'receive':
                warehouse = get_object_or_404(Warehouse, pk=request.POST.get('warehouse_id'))
                location = get_object_or_404(Location, pk=request.POST.get('location_id'))
                quantities = {
                    str(line.id): request.POST.get(f'received_{line.id}', '0')
                    for line in order.lines.all()
                }
                asset_profiles = {}
                for line in order.lines.all():
                    if not line.item_type_id:
                        continue
                    profiles = []
                    for index in range(1, 9):
                        prefix = f'profile_{line.id}_{index}_'
                        serial = request.POST.get(prefix + 'serial_number', '').strip()
                        code = request.POST.get(prefix + 'asset_code', '').strip()
                        barcode = request.POST.get(prefix + 'manufacturer_barcode', '').strip()
                        manufacturer = request.POST.get(prefix + 'manufacturer', '').strip()
                        model = request.POST.get(prefix + 'model', '').strip()
                        if not any([serial, code, barcode, manufacturer, model]):
                            continue
                        profiles.append({
                            'serial_number': serial, 'asset_code': code,
                            'manufacturer_barcode': barcode, 'manufacturer': manufacturer, 'model': model,
                        })
                    if profiles:
                        asset_profiles[str(line.id)] = profiles
                received_date = request.POST.get('received_date', '').strip()
                # 幂等键：前端每次渲染到货表单时生成一个 UUID。响应丢失后
                # 用户重试、或双击提交时，同一键只生成一张到货单，避免重复入库。
                raw_operation_id = request.POST.get('client_operation_id', '').strip()
                client_operation_id = None
                if raw_operation_id:
                    try:
                        client_operation_id = UUID(raw_operation_id)
                    except (TypeError, ValueError) as exc:
                        # 令牌损坏时不能静默当"无键"处理，否则会退化成可重放。
                        raise WorkflowError('到货登记令牌格式不正确，请刷新页面后重试。') from exc
                receipt = receive_purchase_order(
                    order,
                    request.user,
                    quantities,
                    warehouse,
                    location,
                    date.fromisoformat(received_date) if received_date else None,
                    request.POST.get('receipt_note', ''),
                    asset_profiles=asset_profiles,
                    client_operation_id=client_operation_id,
                )
                if getattr(receipt, 'client_operation_id', None) and receipt.receipt_no:
                    messages.success(request, f'到货已登记（{receipt.receipt_no}），库存和入库流水已更新。')
                else:
                    messages.success(request, '到货已登记，库存和入库流水已更新。')
            elif action == 'complete_profiles':
                from apps.workflow.services import bulk_update_asset_profiles
                upload = request.FILES.get('profile_file')
                if not upload:
                    raise WorkflowError('请上传补录 Excel 文件。')
                rows = _parse_asset_profile_workbook(upload.read())
                updated = bulk_update_asset_profiles(order, request.user, rows)
                messages.success(request, f'已批量补录 {updated} 件资产的资料。')
            else:
                raise WorkflowError('不支持的采购订单操作。')
        except (WorkflowError, ValueError) as exc:
            messages.error(request, str(exc) or '日期格式不正确。')
        return redirect('purchase_order_detail', order_id=order.id)
    order.refresh_from_db()
    from apps.workflow.services import order_pending_profile_assets
    pending_assets = list(order_pending_profile_assets(order))
    return render(request, 'purchase_order_detail.html', {
        'purchase_order': order,
        'purchase_receipts': order.receipts.all(),
        'pending_profile_assets': pending_assets,
        'can_edit_profiles': can_manage_inventory(request.user),
        'warehouses': Warehouse.objects.filter(is_active=True).order_by('name'),
        'locations': Location.objects.filter(is_active=True).select_related('warehouse').order_by('warehouse__name', 'code'),
        'can_place': can_manage_inventory(request.user) and order.status == PurchaseOrder.Status.DRAFT,
        'can_cancel': can_manage_inventory(request.user) and order.status in {PurchaseOrder.Status.DRAFT, PurchaseOrder.Status.ORDERED},
        'can_receive': can_execute_inventory(request.user) and order.status in {PurchaseOrder.Status.ORDERED, PurchaseOrder.Status.PARTIAL_RECEIVED},
        # 幂等键：每次渲染到货表单生成一个新的 UUID。用户在同一次页面停留里
        # 重复提交（双击、超时重试）会复用同一个键，从而只生成一张到货单。
        'receive_operation_id': uuid4(),
        'user_can_use_admin': is_system_administrator(request.user),
        'user_is_operator': True,
        'user_is_system_admin': is_system_administrator(request.user),
        'user_role_label': _user_role_label(request.user, True, is_system_administrator(request.user)),
    })


_ASSET_PROFILE_HEADERS = ['系统资产编号', '生产厂家 SN', '资产编码', '生产厂家条码', '生产厂家', '型号']
_ASSET_PROFILE_KEYS = ['system_asset_no', 'serial_number', 'asset_code', 'manufacturer_barcode', 'manufacturer', 'model']


def _parse_asset_profile_workbook(content: bytes):
    """解析资产资料补录 Excel，返回 rows 列表；表头不匹配或为空时抛 ValueError。"""
    from openpyxl import load_workbook
    try:
        workbook = load_workbook(BytesIO(content), read_only=True, data_only=True)
    except Exception as exc:
        raise WorkflowError('无法读取 Excel 文件，请使用下载的补录模板。') from exc
    sheet = workbook.worksheets[0]
    rows_iter = sheet.iter_rows(values_only=True)
    try:
        header = [str(cell).strip() if cell is not None else '' for cell in next(rows_iter)]
    except StopIteration:
        workbook.close()
        raise WorkflowError('Excel 文件为空。')
    if header[:2] != _ASSET_PROFILE_HEADERS[:2]:
        workbook.close()
        raise WorkflowError('表头不正确，第一列必须是「系统资产编号」，请使用下载的补录模板。')
    rows = []
    for cells in rows_iter:
        values = [str(cell).strip() if cell is not None else '' for cell in cells]
        if not any(values):
            continue
        rows.append(dict(zip(_ASSET_PROFILE_KEYS, values + [''] * (len(_ASSET_PROFILE_KEYS) - len(values)))))
    workbook.close()
    if not rows:
        raise WorkflowError('Excel 中没有需要补录的数据行。')
    return rows


@role_required(can_manage_inventory, message='当前账号没有采购订单权限，如需开通请联系系统管理员。')
def purchase_order_profile_template(request, order_id):
    """下载本订单的到货资产资料补录模板（预填系统资产编号和现有资料）。"""
    from openpyxl import Workbook
    from openpyxl.styles import Font
    from apps.workflow.services import order_pending_profile_assets
    order = get_object_or_404(PurchaseOrder, pk=order_id)
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = '资产资料补录'
    sheet.append(_ASSET_PROFILE_HEADERS)
    for cell in sheet[1]:
        cell.font = Font(bold=True)
    for asset in order_pending_profile_assets(order):
        sheet.append([
            asset.system_asset_no, asset.serial_number or '', asset.asset_code or '',
            asset.manufacturer_barcode or '', asset.manufacturer or '', asset.model or '',
        ])
    notes = workbook.create_sheet('填写说明')
    notes.append(['1. 系统资产编号列不可修改，用于匹配本订单到货生成的资产。'])
    notes.append(['2. 生产厂家 SN、资产编码会与台账全局查重，重复时整批拒绝导入。'])
    notes.append(['3. 留空的字段不会覆盖已有内容。'])
    output = BytesIO()
    workbook.save(output)
    output.seek(0)
    response = HttpResponse(
        output.read(),
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    )
    response['Content-Disposition'] = f'attachment; filename="asset-profiles-{order.order_no}.xlsx"'
    return response


PURCHASE_REPORT_ORDER_STATUSES = (
    PurchaseOrder.Status.ORDERED,
    PurchaseOrder.Status.PARTIAL_RECEIVED,
    PurchaseOrder.Status.RECEIVED,
)


def _supplier_price_rows(supplier_text='', item_text='', start_date=None, end_date=None):
    """按供应商+物品聚合采购价格历史（来源 PurchaseOrderLine）。"""
    lines = (
        PurchaseOrderLine.objects
        .filter(unit_cost__isnull=False)
        .filter(order__status__in=PURCHASE_REPORT_ORDER_STATUSES)
        .select_related('order')
        .order_by('supplier_snapshot', 'name_snapshot', 'order__order_date')
    )
    if supplier_text:
        lines = lines.filter(supplier_snapshot__icontains=supplier_text)
    if item_text:
        lines = lines.filter(Q(name_snapshot__icontains=item_text) | Q(code_snapshot__icontains=item_text))
    if start_date:
        lines = lines.filter(order__order_date__gte=start_date)
    if end_date:
        lines = lines.filter(order__order_date__lte=end_date)
    return lines


@role_required(can_view_financials, message='当前账号没有财务金额查看权限，如需开通请联系系统管理员。')
def supplier_price_history(request):
    """供应商价格历史：按供应商+物品维度的历次采购单价序列。"""
    supplier_text = request.GET.get('supplier', '').strip()
    item_text = request.GET.get('item', '').strip()
    start_text, end_text = request.GET.get('start_date', ''), request.GET.get('end_date', '')
    start_date = end_date = None
    try:
        start_date = date.fromisoformat(start_text) if start_text else None
        end_date = date.fromisoformat(end_text) if end_text else None
    except ValueError:
        pass
    lines = _supplier_price_rows(supplier_text, item_text, start_date, end_date)
    # 按供应商+物品分组
    groups = {}
    for line in lines:
        key = (line.supplier_snapshot or '未填写', line.name_snapshot, line.code_snapshot or '')
        groups.setdefault(key, []).append(line)
    grouped = [
        {
            'supplier': key[0], 'name': key[1], 'code': key[2],
            'entries': [
                {'date': line.order.order_date, 'order_no': line.order.order_no, 'unit_cost': line.unit_cost, 'quantity': line.ordered_quantity, 'unit': line.unit}
                for line in items
            ],
            'latest_cost': items[-1].unit_cost,
            'min_cost': min(item.unit_cost for item in items),
            'max_cost': max(item.unit_cost for item in items),
            'count': len(items),
        }
        for key, items in sorted(groups.items(), key=lambda pair: (pair[0][0], pair[0][1]))
    ]
    suppliers = (
        PurchaseOrderLine.objects.filter(
            unit_cost__isnull=False,
            order__status__in=PURCHASE_REPORT_ORDER_STATUSES,
        )
        .exclude(supplier_snapshot='')
        .values_list('supplier_snapshot', flat=True)
        .distinct().order_by('supplier_snapshot')
    )
    # 分页（2026-11-23，P2-04）。
    # 分组维度是「供应商 + 物品」，行数由不重复的供应商×物品组合决定；
    # 但每组内部的 entries 会持有该组合的全部采购明细，未分页时
    # 一次请求会把所有明细对象拉进内存并渲染成表格，数据量大时明显变慢。
    # 这里对分组结果分页，并给每组的 entries 设置展示上限（最新在前）。
    # 导出接口不受影响，仍导出完整数据。
    from django.core.paginator import Paginator

    page_number = request.GET.get('page', '1')
    per_page = request.GET.get('page_size', '50')
    try:
        per_page_value = int(per_page)
    except (TypeError, ValueError):
        per_page_value = 50
    if per_page_value not in (20, 50, 100, 200):
        per_page_value = 50

    paginator = Paginator(grouped, per_page_value)
    page_obj = paginator.get_page(page_number)
    # 每组最多展示最近 20 条价格记录，避免单组把页面撑爆；完整历史走导出。
    for row in page_obj.object_list:
        row['entries_shown'] = row['entries'][-20:]
        row['entries_truncated'] = len(row['entries']) > 20

    return render(request, 'supplier_price_history.html', {
        'grouped': page_obj.object_list,
        'page_obj': page_obj,
        'paginator': paginator,
        'page_size': per_page_value,
        'page_size_choices': (20, 50, 100, 200),
        'suppliers': suppliers,
        'selected_supplier': supplier_text,
        'item_query': item_text,
        'start_date': start_text,
        'end_date': end_text,
        'user_can_use_admin': is_system_administrator(request.user),
        'user_is_operator': True,
        'user_is_system_admin': is_system_administrator(request.user),
        'user_role_label': _user_role_label(request.user, True, is_system_administrator(request.user)),
    })


@role_required(can_view_financials, message='当前账号没有财务金额查看权限，如需开通请联系系统管理员。')
def supplier_price_history_export(request):
    """供应商价格历史 CSV 导出（与页面筛选一致）。"""
    supplier_text = request.GET.get('supplier', '').strip()
    item_text = request.GET.get('item', '').strip()
    start_text, end_text = request.GET.get('start_date', ''), request.GET.get('end_date', '')
    start_date = end_date = None
    try:
        start_date = date.fromisoformat(start_text) if start_text else None
        end_date = date.fromisoformat(end_text) if end_text else None
    except ValueError:
        pass
    lines = _supplier_price_rows(supplier_text, item_text, start_date, end_date)
    response = HttpResponse(content_type='text/csv; charset=utf-8')
    response['Content-Disposition'] = 'attachment; filename="supplier-price-history.csv"'
    response.write('\ufeff')
    writer = csv.writer(response)
    writer.writerow(['供应商', '物品名称', '物品编码', '采购订单', '下单日期', '单价（元）', '订购数量', '单位'])
    for line in lines:
        writer.writerow(_csv_safe([
            line.supplier_snapshot or '未填写', line.name_snapshot, line.code_snapshot or '',
            line.order.order_no, line.order.order_date.isoformat(),
            line.unit_cost, line.ordered_quantity, line.unit,
        ]))
    return response


def _supplier_reconciliation_lines(supplier_text='', start_date=None, end_date=None, date_basis='order'):
    """返回有效采购订单的对账行和指定期间内的实际到货数量。"""
    lines = list(
        PurchaseOrderLine.objects
        .filter(order__status__in=PURCHASE_REPORT_ORDER_STATUSES)
        .select_related('order')
        .order_by('supplier_snapshot', 'order__order_date')
    )
    if supplier_text:
        lines = [line for line in lines if supplier_text.casefold() in (line.supplier_snapshot or '').casefold()]
    if date_basis == 'order':
        if start_date:
            lines = [line for line in lines if line.order.order_date >= start_date]
        if end_date:
            lines = [line for line in lines if line.order.order_date <= end_date]
        return [(line, line.received_quantity, [line.order.order_date]) for line in lines]

    receipt_lines = PurchaseReceiptLine.objects.filter(
        order_line__order__status__in=PURCHASE_REPORT_ORDER_STATUSES,
    ).select_related('receipt', 'order_line', 'order_line__order')
    if start_date:
        receipt_lines = receipt_lines.filter(receipt__received_date__gte=start_date)
    if end_date:
        receipt_lines = receipt_lines.filter(receipt__received_date__lte=end_date)
    period_receipts = {}
    for receipt_line in receipt_lines:
        key = receipt_line.order_line_id
        bucket = period_receipts.setdefault(key, {'quantity': 0, 'dates': []})
        bucket['quantity'] += receipt_line.received_quantity
        bucket['dates'].append(receipt_line.receipt.received_date)
    return [
        (line, period_receipts[line.id]['quantity'], sorted(set(period_receipts[line.id]['dates'])))
        for line in lines if line.id in period_receipts
    ]


def _supplier_reconciliation_context(request):
    supplier_text = request.GET.get('supplier', '').strip()
    start_text, end_text = request.GET.get('start_date', ''), request.GET.get('end_date', '')
    date_basis = request.GET.get('date_basis', 'order')
    if date_basis not in {'order', 'receipt'}:
        date_basis = 'order'
    start_date = end_date = None
    try:
        start_date = date.fromisoformat(start_text) if start_text else None
        end_date = date.fromisoformat(end_text) if end_text else None
    except ValueError:
        pass
    return supplier_text, start_text, end_text, date_basis, start_date, end_date


@role_required(can_view_financials, message='当前账号没有财务金额查看权限，如需开通请联系系统管理员。')
def supplier_reconciliation(request):
    """采购与到货汇总：默认按下单日期，也可按实际到货日期统计。"""
    supplier_text, start_text, end_text, date_basis, start_date, end_date = _supplier_reconciliation_context(request)
    lines = _supplier_reconciliation_lines(supplier_text, start_date, end_date, date_basis)
    suppliers = {}
    for line, period_received_quantity, report_dates in lines:
        key = line.supplier_snapshot or '未填写'
        bucket = suppliers.setdefault(key, {
            'supplier': key, 'order_nos': set(), 'ordered_qty': 0, 'received_qty': 0,
            'ordered_amount': Decimal('0'), 'received_amount': Decimal('0'), 'lines': [],
        })
        bucket['order_nos'].add(line.order.order_no)
        bucket['ordered_qty'] += line.ordered_quantity
        bucket['received_qty'] += period_received_quantity
        if line.unit_cost is not None:
            bucket['ordered_amount'] += line.unit_cost * line.ordered_quantity
            bucket['received_amount'] += line.unit_cost * period_received_quantity
        bucket['lines'].append({
            'order_no': line.order.order_no,
            'order_date': line.order.order_date,
            'report_dates': report_dates,
            'name': line.name_snapshot,
            'unit_cost': line.unit_cost,
            'unit': line.unit,
            'ordered_quantity': line.ordered_quantity,
            'received_quantity': period_received_quantity,
            'ordered_amount': (line.unit_cost * line.ordered_quantity) if line.unit_cost is not None else None,
            'received_amount': (line.unit_cost * period_received_quantity) if line.unit_cost is not None else None,
        })
    rows = []
    for bucket in suppliers.values():
        bucket['order_count'] = len(bucket['order_nos'])
        rows.append(bucket)
    rows.sort(key=lambda row: row['supplier'])
    # 分页（2026-12-04 问题 2：全站统一分页，每页默认 50）
    from django.core.paginator import Paginator as _Paginator

    try:
        page_size = int(request.GET.get('page_size', '50'))
    except (TypeError, ValueError):
        page_size = 50
    if page_size not in (20, 50, 100):
        page_size = 50

    _paginator = _Paginator(rows, page_size)
    page_obj = _paginator.get_page(request.GET.get('page', '1'))
    rows = list(page_obj.object_list)

    _params = request.GET.copy()
    _params.pop('page', None)
    _params.pop('page_size', None)
    filter_suffix = ('&' + _params.urlencode()) if _params else ''

    return render(request, 'supplier_reconciliation.html', {
        'rows': rows,
        'page_obj': page_obj,
        'page_size': page_size,
        'filter_suffix': filter_suffix,
        'selected_supplier': supplier_text,
        'start_date': start_text,
        'end_date': end_text,
        'date_basis': date_basis,
        'date_basis_choices': [('order', '下单日期'), ('receipt', '到货日期')],
        'suppliers': (
            PurchaseOrderLine.objects.filter(order__status__in=PURCHASE_REPORT_ORDER_STATUSES).exclude(supplier_snapshot='')
            .values_list('supplier_snapshot', flat=True).distinct().order_by('supplier_snapshot')
        ),
        'user_can_use_admin': is_system_administrator(request.user),
        'user_is_operator': True,
        'user_is_system_admin': is_system_administrator(request.user),
        'user_role_label': _user_role_label(request.user, True, is_system_administrator(request.user)),
    })


@role_required(can_view_financials, message='当前账号没有财务金额查看权限，如需开通请联系系统管理员。')
def supplier_reconciliation_export(request):
    """采购与到货汇总明细 CSV 导出，与页面使用相同统计口径。"""
    supplier_text, start_text, end_text, date_basis, start_date, end_date = _supplier_reconciliation_context(request)
    lines = _supplier_reconciliation_lines(supplier_text, start_date, end_date, date_basis)
    response = HttpResponse(content_type='text/csv; charset=utf-8')
    response['Content-Disposition'] = 'attachment; filename="supplier-reconciliation.csv"'
    response.write('\ufeff')
    writer = csv.writer(response)
    writer.writerow(['供应商', '采购订单', '下单日期', '统计到货日期', '物品名称', '物品编码', '单价（元）', '订购数量', '统计期间到货数量', '订购金额（元）', '统计期间到货金额（元）'])
    for line, period_received_quantity, report_dates in lines:
        ordered_amount = (line.unit_cost * line.ordered_quantity) if line.unit_cost is not None else ''
        received_amount = (line.unit_cost * period_received_quantity) if line.unit_cost is not None else ''
        writer.writerow(_csv_safe([
            line.supplier_snapshot or '未填写', line.order.order_no, line.order.order_date.isoformat(),
            '、'.join(value.isoformat() for value in report_dates),
            line.name_snapshot, line.code_snapshot or '', line.unit_cost if line.unit_cost is not None else '',
            line.ordered_quantity, period_received_quantity, ordered_amount, received_amount,
        ]))
    return response


@role_required(can_manage_inventory, message='当前账号没有采购草稿编辑权限，如需开通请联系系统管理员。')
def purchase_draft_edit(request, purchase_id):
    purchase_request = get_object_or_404(
        PurchaseRequest.objects.prefetch_related('lines'),
        pk=purchase_id,
    )
    if request.method == 'POST':
        quantities = {
            str(line.id): request.POST.get(f'quantity_{line.id}', line.quantity)
            for line in purchase_request.lines.all()
        }
        try:
            update_purchase_draft(
                purchase_request,
                request.user,
                quantities,
                reason=request.POST.get('reason', ''),
                note=request.POST.get('note', ''),
            )
        except (ValueError, WorkflowError) as exc:
            messages.error(request, str(exc))
        else:
            messages.success(request, f'采购草稿 {purchase_request.purchase_no} 已保存。')
            return redirect('purchase_draft_list')
    if purchase_request.status != PurchaseRequest.Status.DRAFT:
        messages.error(request, '只有采购草稿可以编辑。')
        return redirect('purchase_draft_detail', purchase_id=purchase_request.id)
    return render(request, 'purchase_draft_form.html', {
        'purchase_request': purchase_request,
        'user_can_use_admin': is_system_administrator(request.user),
        'user_is_operator': True,
        'user_is_system_admin': is_system_administrator(request.user),
        'user_role_label': _user_role_label(request.user, True, is_system_administrator(request.user)),
    })


@role_required(can_manage_inventory, message='当前账号没有采购草稿删除权限，如需开通请联系系统管理员。')
def purchase_draft_delete(request, purchase_id):
    if request.method != 'POST':
        return redirect('purchase_draft_list')
    purchase_request = get_object_or_404(PurchaseRequest, pk=purchase_id)
    try:
        purchase_no = purchase_request.purchase_no
        delete_purchase_draft(purchase_request, request.user)
    except WorkflowError as exc:
        messages.error(request, str(exc))
    else:
        messages.success(request, f'采购草稿 {purchase_no} 已删除。')
    return redirect('purchase_draft_list')


@role_required(can_manage_inventory, message='当前账号没有成品设备管理权限，如需开通请联系系统管理员。')
def composite_unit_management(request):
    """成品设备列表（2026-12-03 拆分为列表 + 详情）。

    列表页只负责：
      - 展示成品列表
      - 新建空壳
      - BOM 批量导入

    组件的装入/拆出/拆散/删除全部移到详情页
    /warehouse/composite-units/<unit_id>/。
    """
    if request.GET.get('download') == 'bom_template':
        response = HttpResponse(
            build_bom_template().getvalue(),
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        )
        response['Content-Disposition'] = "attachment; filename*=UTF-8''unit-bom-template.xlsx"
        return response

    if request.method == 'POST':
        action = request.POST.get('action', '')
        try:
            if action == 'import_bom':
                upload = request.FILES.get('workbook')
                if not upload:
                    raise BomImportError('请选择要导入的 Excel 文件。')
                if not upload.name.lower().endswith('.xlsx'):
                    raise BomImportError('仅支持 .xlsx 文件。')
                if upload.size > 10 * 1024 * 1024:
                    raise BomImportError('Excel 文件不能超过 10 MB。')
                units = import_unit_bom(actor=request.user, content=upload.read())
                messages.success(request, f'BOM 导入完成：新建 {len(units)} 台成品设备并装入组件。')
                return redirect('composite_unit_management')

            if action == 'create_unit':
                unit = create_unit(
                    actor=request.user,
                    name=request.POST.get('name', ''),
                    unit_code=request.POST.get('unit_code', ''),
                    model=request.POST.get('model', ''),
                    remarks=request.POST.get('remarks', ''),
                )
                messages.success(request, f'成品设备已创建：{unit}，请继续装入组件。')
                # 直接进入详情页
                return redirect('composite_unit_detail', unit_id=unit.id)

            raise AssemblyError('未知操作。')
        except AssemblyError as exc:
            messages.error(request, str(exc))
        except BomImportError as exc:
            messages.error(request, f'BOM 导入失败，未写入任何数据。{exc}')

    query = request.GET.get('q', '').strip()
    status_filter = request.GET.get('status', '')

    units = CompositeUnit.objects.select_related('customer').prefetch_related(
        'component_links',
    ).annotate(
        active_component_count=Count(
            'component_links',
            filter=Q(component_links__disassembled_at__isnull=True),
        ),
    )
    if status_filter in dict(CompositeUnit.Status.choices):
        units = units.filter(status=status_filter)
    else:
        units = units.exclude(status=CompositeUnit.Status.DISASSEMBLED)
    if query:
        units = units.filter(
            Q(name__icontains=query)
            | Q(unit_code__icontains=query)
            | Q(model__icontains=query)
        )
    units = units.order_by('-created_at')[:100]

    # 分页（2026-12-07 问题 3 统一）
    from django.core.paginator import Paginator as _Paginator

    try:
        page_size = int(request.GET.get('page_size', '50'))
    except (TypeError, ValueError):
        page_size = 50
    if page_size not in (20, 50, 100):
        page_size = 50

    _paginator = _Paginator(units, page_size)
    page_obj = _paginator.get_page(request.GET.get('page', '1'))
    units = list(page_obj.object_list)

    _params = request.GET.copy()
    _params.pop('page', None)
    _params.pop('page_size', None)
    filter_suffix = ('&' + _params.urlencode()) if _params else ''

    return render(request, 'composite_unit.html', {
        'units': units,
        'page_obj': page_obj,
        'page_size': page_size,
        'filter_suffix': filter_suffix,
        'status_choices': CompositeUnit.Status.choices,
        'status_filter': status_filter,
        'query': query,
        'user_can_use_admin': is_system_administrator(request.user),
        'user_is_operator': True,
        'user_is_system_admin': is_system_administrator(request.user),
        'user_role_label': _user_role_label(
            request.user, True, is_system_administrator(request.user),
        ),
    })


@role_required(
    can_manage_inventory,
    message='当前账号没有成品设备管理权限，如需开通请联系系统管理员。',
)
def composite_unit_detail(request, unit_id):
    """成品设备详情页（2026-12-03 新增）。

    取代原来的弹窗方案。为什么：
      弹窗内的表单提交会整页跳转，导致弹窗消失（用户感觉"闪退"）；
      输入框回车也会触发提交。独立页面没有这个问题。

    所有操作（装入/拆出/拆散/删除）后 redirect 回本页，
    页面完整刷新，用户看到最新状态。
    """
    unit = CompositeUnit.objects.select_related('customer').prefetch_related(
        'component_links__asset__item_type',
        'component_links__asset__warehouse',
    ).filter(pk=unit_id).first()
    if not unit:
        raise Http404('未找到该成品设备。')

    if request.method == 'POST':
        action = request.POST.get('action', '')
        try:
            if action == 'add_components':
                links = add_components(
                    unit=unit,
                    asset_ids=request.POST.getlist('asset_ids'),
                    actor=request.user,
                    note=request.POST.get('note', ''),
                )
                messages.success(request, f'已装入 {len(links)} 件组件。')
            elif action == 'remove_component':
                asset = remove_component(
                    unit=unit,
                    asset_id=request.POST.get('asset_id'),
                    actor=request.user,
                    note=request.POST.get('note', ''),
                )
                messages.success(
                    request,
                    f'已拆出组件 {asset.asset_code or asset.name}，回到在库。',
                )
            elif action == 'disassemble':
                disassemble_unit(
                    unit=unit, actor=request.user,
                    reason=request.POST.get('reason', ''),
                )
                messages.success(request, f'成品设备 {unit} 已拆散，组件已全部回到在库。')
                return redirect('composite_unit_management')
            elif action == 'delete':
                force_delete = (
                    request.POST.get('force') == '1'
                    and is_system_administrator(request.user)
                )
                label = delete_unit(
                    unit=unit,
                    actor=request.user,
                    reason=request.POST.get('reason', ''),
                    force=force_delete,
                )
                if force_delete:
                    messages.success(
                        request,
                        f'成品设备 {label} 已强制删除（含历史履历），在装组件已释放回在库。',
                    )
                else:
                    messages.success(request, f'成品设备 {label} 已删除。')
                return redirect('composite_unit_management')
            else:
                raise AssemblyError('未知操作。')
        except AssemblyError as exc:
            messages.error(request, str(exc))
        return redirect('composite_unit_detail', unit_id=unit.id)

    # 组件筛选
    asset_query = request.GET.get('aq', '').strip()
    candidate_assets = None
    candidate_total = 0
    if unit.status in {CompositeUnit.Status.DRAFT, CompositeUnit.Status.ASSEMBLED}:
        base_qs = Asset.objects.select_related(
            'item_type', 'warehouse', 'location',
        ).filter(available_asset_filter()).order_by('item_type__name', 'asset_code')
        if asset_query:
            base_qs = base_qs.filter(asset_search_query(asset_query)).distinct()
        candidate_total = base_qs.count()
        candidate_assets = base_qs[:30 if not asset_query else 200]

    all_links = sorted(
        unit.component_links.all(), key=lambda link: link.assembled_at, reverse=True,
    )
    active_links = [link for link in all_links if link.disassembled_at is None]
    inactive_links = [link for link in all_links if link.disassembled_at is not None]

    return render(request, 'composite_unit_detail.html', {
        'unit': unit,
        'active_links': active_links,
        'inactive_links': inactive_links,
        'can_force_delete': is_system_administrator(request.user),
        'candidate_assets': candidate_assets,
        'candidate_total': candidate_total,
        'asset_query': asset_query,
        'user_can_use_admin': is_system_administrator(request.user),
        'user_is_operator': True,
        'user_is_system_admin': is_system_administrator(request.user),
        'user_role_label': _user_role_label(
            request.user, True, is_system_administrator(request.user),
        ),
    })


@role_required(
    can_execute_inventory,
    message='当前账号没有库存转换权限，如需开通请联系系统管理员。',
)
def inventory_conversion(request):
    direction = request.GET.get('direction') or request.POST.get('direction') or InventoryConversion.Direction.STOCK_TO_ASSET
    if direction not in dict(InventoryConversion.Direction.choices):
        direction = InventoryConversion.Direction.STOCK_TO_ASSET
    query = request.GET.get('q', '').strip()
    eligible_assets = Asset.objects.select_related('item_type', 'warehouse', 'location').filter(
        available_asset_filter(),
    ).order_by('item_type__name', 'asset_code')
    if query:
        eligible_assets = eligible_assets.filter(asset_search_query(query)).distinct()
    eligible_assets = eligible_assets[:200]
    if request.method == 'POST':
        try:
            if direction == InventoryConversion.Direction.STOCK_TO_ASSET:
                try:
                    quantity = int(request.POST.get('quantity', '0'))
                except ValueError:
                    raise InventoryConversionError('转换数量必须是整数。')
                conversion, _ = convert_stock_to_assets(
                    actor=request.user,
                    stock_item_id=request.POST.get('stock_item_id'),
                    quantity=quantity,
                    serial_numbers=request.POST.get('serial_numbers', ''),
                    note=request.POST.get('note', ''),
                )
            else:
                conversion, _ = convert_assets_to_stock(
                    actor=request.user,
                    asset_ids=request.POST.getlist('asset_ids'),
                    target_stock_item_id=request.POST.get('target_stock_item_id') or None,
                    note=request.POST.get('note', ''),
                )
            messages.success(request, f'转换完成，记录编号 {conversion.conversion_no}。')
            return redirect('inventory_conversion')
        except InventoryConversionError as exc:
            messages.error(request, str(exc))
    return render(request, 'inventory_conversion.html', {
        'direction': direction,
        'direction_choices': InventoryConversion.Direction.choices,
        'stock_items': StockItem.objects.select_related('item_type', 'warehouse', 'location').filter(quantity__gt=0).order_by('name'),
        'target_stock_items': StockItem.objects.select_related('item_type', 'warehouse', 'location').order_by('name'),
        'eligible_assets': eligible_assets,
        'query': query,
        'preselected_asset_id': request.GET.get('asset_id', ''),
        'preselected_stock_item_id': request.GET.get('stock_item_id', ''),
        'recent_conversions': InventoryConversion.objects.select_related('item_type', 'stock_item', 'created_by').prefetch_related('assets')[:20],
        'user_can_use_admin': is_system_administrator(request.user),
        'user_is_operator': True,
        'user_is_system_admin': is_system_administrator(request.user),
        'user_role_label': _user_role_label(request.user, True, is_system_administrator(request.user)),
    })


@role_required(can_import_inventory, message='当前账号没有库存导入权限，如需开通请联系系统管理员。')
def inventory_import(request):
    if request.GET.get('download') == 'template':
        response = HttpResponse(
            build_inventory_v3_template().getvalue(),
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        )
        response['Content-Disposition'] = "attachment; filename*=UTF-8''warehouse-inventory-v3-template.xlsx"
        return response

    if request.method == 'POST' and request.POST.get('action') == 'create_basedata':
        # 一键创建基础资料（2026-12-08，A+C 方案）
        #
        # 用户上传母版后，系统预检发现「物品类型/仓库/库位 等资料不存在」。
        # 点这个按钮就在事务内批量创建，然后回到导入页继续。
        _upload = request.FILES.get('workbook')
        if not _upload:
            messages.error(request, '请选择要导入的 Excel 文件。')
            return redirect('inventory_import')
        try:
            _content = _upload.read()
            _parsed = parse_basedata_workbook(_content)
            # 只创建页面勾选的类别；未传则全部
            _selected = request.POST.getlist('basedata_keys') or None
            _result = create_basedata_records(_parsed, request.user, keys=_selected)
        except BasedataImportError as exc:
            messages.error(request, f'基础资料解析失败：{exc}')
        else:
            if _result['total_created']:
                _detail = '、'.join(f'{k} {v} 个' for k, v in _result['created'].items())
                messages.success(request, f'已创建基础资料：{_detail}。请重新上传母版执行预检。')
            else:
                messages.info(request, '没有需要创建的基础资料（都已存在）。')
            for _err in _result['errors'][:5]:
                messages.warning(request, f'第 {_err["row"]} 行：{_err["message"]}')
        request.session.pop('basedata_preview', None)
        return redirect('inventory_import')

    if request.method == 'POST':
        upload = request.FILES.get('workbook')
        mode = request.POST.get('mode', ImportBatch.Mode.INCREMENTAL)
        should_apply = request.POST.get('apply') == '1'
        if not upload:
            messages.error(request, '请选择要导入的 Excel 文件。')
        elif not upload.name.lower().endswith('.xlsx'):
            messages.error(request, '仅支持 .xlsx 文件。')
        elif upload.size > 10 * 1024 * 1024:
            messages.error(request, 'Excel 文件不能超过 10 MB。')
        elif mode not in dict(ImportBatch.Mode.choices):
            messages.error(request, '导入模式无效。')
        elif should_apply and mode == ImportBatch.Mode.BASELINE and request.POST.get('baseline_confirmation', '').strip() != '确认全量基准导入':
            messages.error(request, '全量基准导入必须输入“确认全量基准导入”。')
        else:
            try:
                content = upload.read()
                if is_inventory_v3_workbook(content):
                    template_version = 3
                    records, issues, summary = parse_inventory_v3_workbook(content)
                    issues.extend(validate_inventory_v3_records(records))
                elif is_asset_v2_workbook(content):
                    template_version = 2
                    records = parse_asset_v2_workbook(content)
                    issues = validate_asset_v2_records(records)
                    summary = {'valid_row_count': len(records), 'asset_count': len(records), 'stock_item_count': 0, 'template_version': 2}
                else:
                    # 两个模板嗅探都不匹配时必须明确拒绝，否则 summary/records 未定义，
                    # 直接掉进下面的引用会变成 500，用户只看到"服务器错误"。
                    raise InventoryV3ImportError(
                        '无法识别该 Excel 模板。请下载最新的“库存 V3”模板'
                        '（需包含「单件资产」和「耗材配件」两个工作表）后重新导入。'
                    )
                summary = {
                    **summary,
                    'error_count': sum(issue['severity'] == 'error' for issue in issues),
                    'warning_count': sum(issue['severity'] == 'warning' for issue in issues),
                }
                # 执行前的影响预估：让用户先看到「将新增 N / 更新 M / 停用 K」再决定。
                # 全量基准的停用是有破坏性的动作，不能只看一个总数就点执行。
                impact = estimate_import_impact(
                    records=records, mode=mode, template_version=template_version,
                )
                summary = {**summary, 'impact': impact}
                # 基础资料预检（2026-12-08，A+C 方案）
                # 解析模板里的基础资料 sheet，算出哪些还没建。
                # 有缺失时页面显示「一键创建」按钮，避免用户被
                # 「物品类型不存在」卡住而必须手工建几十个类型。
                basedata_preview = None
                try:
                    _bd_parsed = parse_basedata_workbook(content)
                    basedata_preview = preview_basedata(_bd_parsed)
                except BasedataImportError:
                    basedata_preview = None
                # 存 session：POST 后会 302 重定向，局部变量会丢
                if basedata_preview and basedata_preview.get('has_missing'):
                    request.session['basedata_preview'] = basedata_preview
                else:
                    request.session.pop('basedata_preview', None)

                batch = create_import_batch(
                    actor=request.user, filename=upload.name, content=content, mode=mode,
                    records=records, issues=issues, summary=summary,
                )
                if should_apply:
                    if summary['error_count']:
                        messages.error(request, '预检存在阻断问题，未写入正式库存。请打开批次查看并修正 Excel。')
                        # R16-P1-03：必须同时停止执行。此前只提示不停，
                        # 会继续调用 apply_*，服务层再抛一次同样的异常，
                        # 被下面的 except 再弹一条完全相同的错误。
                        should_apply = False
                    elif not request.POST.get('impact_confirmation'):
                        # 没有勾选确认就不执行。批次已存为待复核，用户可回到页面确认后再跑。
                        messages.warning(
                            request,
                            f'已生成预检（{describe_import_impact(impact)}），'
                            '但未勾选「我已确认上述影响」，未写入任何数据。'
                            '请确认影响后重新提交并勾选该项。',
                        )
                        should_apply = False
                    elif mode == ImportBatch.Mode.BASELINE and not request.POST.get('baseline_double_confirm'):
                        # 全量基准的二次确认：除了输入短语，还必须再勾一次
                        messages.warning(
                            request,
                            '全量基准导入需要二次确认：请勾选「我确认缺失记录将被停用/归零」。',
                        )
                        should_apply = False

                    if should_apply:
                        if template_version == 3:
                            apply_inventory_v3_import(
                                actor=request.user, batch=batch, records=records,
                                warning_reason=request.POST.get('warning_confirmation', ''),
                            )
                        elif template_version == 2:
                            apply_asset_v2_import(
                                actor=request.user, batch=batch, records=records,
                                warning_reason=request.POST.get('warning_confirmation', ''),
                            )
                        messages.success(
                            request,
                            f'{batch.get_mode_display()}完成：{describe_import_impact(impact)}。',
                        )
                else:
                    messages.success(request, f'预检完成：可处理 {len(records)} 行，发现 {summary["error_count"]} 个阻断问题。')
                # 模板示例行被跳过时明确告知，避免用户以为自己的数据丢了（R16-P1-02）
                _skipped_examples = summary.get('skipped_example_rows', 0)
                if _skipped_examples:
                    messages.info(
                        request,
                        f'已自动跳过 {_skipped_examples} 行模板自带的「示例：」行。'
                        '正式导入前请把这些行删掉或替换成真实数据。',
                    )
                return redirect(f'{reverse("inventory_import")}?batch={batch.id}')
            except (AssetV2ImportError, InventoryV3ImportError) as exc:
                messages.error(request, str(exc))
    selected_batch = _get_by_uuid(ImportBatch, request.GET.get('batch'))
    return render(request, 'inventory_import.html', {
        'mode_choices': ImportBatch.Mode.choices,
        'recent_batches': ImportBatch.objects.select_related('created_by').annotate(issue_count=Count('issues'))[:12],
        'selected_batch': selected_batch,
        'selected_issues': selected_batch.issues.all()[:200] if selected_batch else [],
        'user_can_use_admin': True,
        'user_is_operator': True,
        'user_is_system_admin': True,
        'user_role_label': _user_role_label(request.user, True, True),
        'basedata_preview': request.session.get('basedata_preview'),
    })


@role_required(is_system_administrator, message='当前账号没有资产导出权限，如需开通请联系系统管理员。')
def asset_v2_export(request):
    output = export_asset_v2_workbook()
    response = HttpResponse(
        output.getvalue(),
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    )
    response['Content-Disposition'] = "attachment; filename*=UTF-8''asset-identity-v2-export.xlsx"
    record_operation(
        request.user, 'asset_v2_exported', request.user,
        summary='导出资产身份 V2 工作簿',
        after={'asset_count': Asset.objects.count()},
    )
    return response


@role_required(can_import_inventory, message='当前账号没有库存导出权限，如需开通请联系系统管理员。')
def inventory_v3_export(request):
    output = export_inventory_v3_workbook(include_financials=can_view_financials(request.user))
    response = HttpResponse(
        output.getvalue(),
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    )
    response['Content-Disposition'] = "attachment; filename*=UTF-8''warehouse-inventory-v3-export.xlsx"
    record_operation(
        request.user, 'inventory_v3_exported', request.user,
        summary='导出库存 V3 工作簿',
        after={'asset_count': Asset.objects.count(), 'stock_item_count': StockItem.objects.count()},
    )
    return response


@require_POST
@role_required(is_system_administrator, message='撤销导入批次只有超级管理员能操作。如需撤销，请联系超级管理员。')
def inventory_import_rollback(request, batch_id):
    batch = get_object_or_404(ImportBatch, pk=batch_id)
    try:
        rollback_import_batch(
            actor=request.user,
            batch=batch,
            confirmation=request.POST.get('confirmation', ''),
            reason=request.POST.get('reason', ''),
        )
    except ImportRecoveryError as exc:
        messages.error(request, str(exc))
    else:
        messages.success(request, f'导入批次 {batch.source_filename} 已完整撤销。')
    return redirect(f'{reverse("inventory_import")}?batch={batch.id}')


@login_required
def inventory_check_list(request):
    if not is_warehouse_operator(request.user):
        messages.error(request, '当前账号没有盘点权限。')
        return redirect('home')
    tasks = InventoryCheckTask.objects.select_related('warehouse', 'location', 'created_by', 'reviewed_by').annotate(
        line_total=Count('lines'),
        line_counted=Count('lines', filter=Q(lines__counted_quantity__isnull=False)),
        line_differences=Count('lines', filter=~Q(lines__result=InventoryCheckLine.Result.MATCHED)),
    ).order_by('-created_at')
    status = request.GET.get('status', '').strip()
    if status in dict(InventoryCheckTask.Status.choices):
        tasks = tasks.filter(status=status)
    # 分页（2026-12-04 问题 2：全站统一分页，每页默认 50）
    from django.core.paginator import Paginator as _Paginator

    try:
        page_size = int(request.GET.get('page_size', '50'))
    except (TypeError, ValueError):
        page_size = 50
    if page_size not in (20, 50, 100):
        page_size = 50

    _paginator = _Paginator(tasks, page_size)
    page_obj = _paginator.get_page(request.GET.get('page', '1'))
    tasks = list(page_obj.object_list)

    _params = request.GET.copy()
    _params.pop('page', None)
    _params.pop('page_size', None)
    filter_suffix = ('&' + _params.urlencode()) if _params else ''

    return render(request, 'inventory_check_list.html', {
        'page_obj': page_obj,
        'page_size': page_size,
        'filter_suffix': filter_suffix,
        'tasks': tasks,
        'status_choices': InventoryCheckTask.Status.choices,
        'selected_status': status,
        # 任务详情看完返回时保持按状态筛选，不弹回全部任务。
        'check_return_query': _preserved_query(request),
        'can_create_check': is_system_administrator(request.user),
        'user_can_use_admin': is_system_administrator(request.user),
        'user_is_operator': True,
        'user_is_system_admin': is_system_administrator(request.user),
        'user_role_label': _user_role_label(request.user, True, is_system_administrator(request.user)),
    })


def _check_prefill_from_task(request):
    """从 ?from_task=<id> 预填盘点范围（仓库 + 库位 + 名称）。

    盘点通常按固定范围重复执行（例如「每月 A 仓全盘」）。让用户每次重选
    仓库和库位是纯重复劳动；这里复用上一次任务的范围即可，
    不需要建模型、不需要迁移。比新增「盘点模板表」轻得多。
    """
    raw_id = request.GET.get('from_task', '').strip()
    if not raw_id:
        return None
    normalized = _normalized_uuid(raw_id)
    if not normalized:
        # 非 UUID 直接忽略：?from_task=abc 这类手工拼接不应让页面 500。
        return None
    source = (
        InventoryCheckTask.objects
        .select_related('warehouse', 'location')
        .filter(pk=normalized)
        .first()
    )
    if not source:
        return None
    today = timezone.localdate()
    return {
        'source': source,
        'name': f'{source.warehouse.name}盘点 {today:%Y-%m}',
        'warehouse_id': str(source.warehouse_id) if source.warehouse_id else '',
        'location_id': str(source.location_id) if source.location_id else '',
        'note': f'复用 {source.check_no} 的盘点范围',
    }


@role_required(is_system_administrator, message='当前账号没有盘点任务管理权限，如需开通请联系系统管理员。')
def inventory_check_create(request):
    if request.method == 'POST':
        try:
            task = create_check_task(
                actor=request.user,
                name=request.POST.get('name', ''),
                warehouse_id=request.POST.get('warehouse_id'),
                location_id=request.POST.get('location_id') or None,
                note=request.POST.get('note', ''),
            )
            messages.success(request, f'盘点任务 {task.check_no} 已创建，共生成 {task.lines.count()} 条账面明细。')
            return redirect('inventory_check_detail', task_id=task.id)
        except InventoryCheckError as exc:
            messages.error(request, str(exc))
    return render(request, 'inventory_check_create.html', {
        'warehouses': Warehouse.objects.filter(is_active=True).prefetch_related('locations').order_by('name'),
        'locations': Location.objects.filter(is_active=True).select_related('warehouse').order_by('warehouse__name', 'code'),
        # 复用上次盘点范围（2026-11-23 新增）：盘点通常每月/每季一次，
        # 每次都要重新选仓库和库位。支持 ?from_task=<id> 预填上次的范围，
        # 比建一张「盘点模板表」轻得多，且不需要新模型与迁移。
        'prefill': _check_prefill_from_task(request),
        'user_can_use_admin': True,
        'user_is_operator': True,
        'user_is_system_admin': True,
        'user_role_label': _user_role_label(request.user, True, True),
    })


@login_required
def inventory_check_detail(request, task_id):
    task = InventoryCheckTask.objects.select_related(
        'warehouse', 'location', 'created_by', 'started_by', 'reviewed_by'
    ).filter(pk=task_id).first()
    if not task or not is_warehouse_operator(request.user):
        raise Http404('未找到可查看的盘点任务。')
    can_scan = can_manage_inventory(request.user) and task.status == InventoryCheckTask.Status.IN_PROGRESS
    can_correct = can_scan
    can_start = can_manage_inventory(request.user) and task.status == InventoryCheckTask.Status.DRAFT
    can_submit = can_scan
    can_review = is_system_administrator(request.user) and task.status == InventoryCheckTask.Status.PENDING_REVIEW
    if request.method == 'POST':
        action = request.POST.get('action', '')
        offline_sync = request.headers.get('X-Offline-Sync') == '1' or request.POST.get('offline_sync') == '1'
        try:
            if action == 'start' and can_start:
                start_check_task(task, request.user)
                messages.success(request, '盘点任务已开始，可以扫码或输入编码。')
            elif action == 'scan' and can_scan:
                try:
                    quantity = int(request.POST.get('quantity', '1'))
                except ValueError:
                    raise InventoryCheckError('实盘数量必须是整数。')
                scan = scan_check_value(task, request.user, request.POST.get('scanned_value', ''), quantity, request.POST.get('note', ''))
                messages.success(request, f'扫描完成：{scan.get_result_display()}。')
                if offline_sync:
                    return JsonResponse({'ok': True, 'message': f'扫描完成：{scan.get_result_display()}。'})
            elif action == 'correct' and can_correct:
                try:
                    quantity = int(request.POST.get('quantity', ''))
                except ValueError:
                    raise InventoryCheckError('修正数量必须是整数。')
                correct_check_line(
                    task,
                    request.user,
                    request.POST.get('line_id'),
                    quantity,
                    request.POST.get('correction_note', ''),
                )
                messages.success(request, '盘点明细已修正，并已记录操作审计。')
            elif action == 'submit' and can_submit:
                # R17-P2-12：未盘项过多时要求二次确认。
                # 服务层会在未盘比例 >50% 时抛错，这里先把预估传给页面，
                # 用户勾选「确认全部记为盘亏」后带 allow_bulk_shortage=1 重提。
                submit_preview = preview_check_submit(task)
                if submit_preview['needs_confirm'] and request.POST.get('allow_bulk_shortage') != '1':
                    raise InventoryCheckError(
                        f"本次有 {submit_preview['pending']} / {submit_preview['total']}"
                        f" 项尚未盘点（超过一半）。如需把它们全部记为盘亏，"
                        f"请勾选「确认未盘项全部记为盘亏」后重新提交。"
                    )
                submit_check_task(
                    task, request.user,
                    allow_bulk_shortage=request.POST.get('allow_bulk_shortage') == '1',
                )
                messages.success(
                    request,
                    f"盘点结果已提交，{submit_preview['pending']} 项未盘记为盘亏，等待管理员复核。",
                )
            elif action == 'review' and can_review:
                # R17-P2-12：复核前展示影响预估，避免一键批量调整不可控。
                review_preview = preview_check_review(task)
                if review_preview['will_adjust'] and request.POST.get('confirm_review') != '1':
                    raise InventoryCheckError(
                        f"本次复核将处理 {review_preview['will_adjust']} 条差异"
                        f"（盘亏 {review_preview['shortage']} / 盘盈 {review_preview['surplus']}"
                        f" / 库位不符 {review_preview['location_mismatch']}"
                        f" / 状态不符 {review_preview['status_mismatch']}）。"
                        f"盘亏只记录为「账实不符」，不会自动把资产标为「已丢失」。"
                        f"确认请勾选「确认执行复核」。"
                    )
                _, adjustments = review_check_task(task, request.user, request.POST.get('review_note', '').strip())
                messages.success(request, f'盘点已完成，执行了 {len(adjustments)} 项差异调整。')
            elif action == 'reopen' and can_review:
                reopen_check_task(task, request.user, request.POST.get('reopen_note', '').strip())
                messages.success(request, '盘点任务已退回重盘。')
            elif action == 'cancel' and is_system_administrator(request.user):
                cancel_check_task(task, request.user)
                messages.success(request, '盘点任务已取消。')
            else:
                raise InventoryCheckError('当前状态或账号不允许执行该操作。')
        except InventoryCheckError as exc:
            if offline_sync:
                return JsonResponse({'ok': False, 'message': str(exc)}, status=400)
            messages.error(request, str(exc))
        return redirect('inventory_check_detail', task_id=task.id)

    lines = task.lines.select_related(
        'item_type', 'asset', 'stock_item', 'expected_warehouse', 'expected_location',
        'observed_warehouse', 'observed_location', 'counted_by',
    ).order_by('result', 'item_type__name', 'expected_asset_code', 'stock_item__name')
    scans = task.scans.select_related('line', 'asset', 'stock_item', 'operator').order_by('-created_at')[:30]
    line_total = lines.count()
    counted_count = lines.filter(counted_quantity__isnull=False).count()
    difference_count = lines.exclude(result=InventoryCheckLine.Result.MATCHED).count()
    return render(request, 'inventory_check_detail.html', {
        'task': task,
        'lines': lines,
        'scans': scans,
        'line_total': line_total,
        'counted_count': counted_count,
        'difference_count': difference_count,
        'shortage_count': lines.filter(result=InventoryCheckLine.Result.SHORTAGE).count(),
        'surplus_count': lines.filter(result=InventoryCheckLine.Result.SURPLUS).count(),
        'location_mismatch_count': lines.filter(result=InventoryCheckLine.Result.LOCATION_MISMATCH).count(),
        'status_mismatch_count': lines.filter(result=InventoryCheckLine.Result.STATUS_MISMATCH).count(),
        'can_start': can_start,
        'can_scan': can_scan,
        'can_correct': can_correct,
        'can_submit': can_submit,
        'can_review': can_review,
        # R17-P2-12：提交/复核前的影响预估，供页面展示二次确认
        'submit_preview': preview_check_submit(task) if can_submit else None,
        'review_preview': preview_check_review(task) if can_review else None,
        'can_cancel': is_system_administrator(request.user) and task.status in {InventoryCheckTask.Status.DRAFT, InventoryCheckTask.Status.IN_PROGRESS},
        'user_can_use_admin': is_system_administrator(request.user),
        'user_is_operator': True,
        'user_is_system_admin': is_system_administrator(request.user),
        'user_role_label': _user_role_label(request.user, True, is_system_administrator(request.user)),
    })


@login_required
def inventory_check_export(request, task_id):
    if not is_warehouse_operator(request.user):
        messages.error(request, '当前账号没有导出盘点结果的权限。')
        return redirect('home')
    task = InventoryCheckTask.objects.filter(pk=task_id).first()
    if not task:
        raise Http404('未找到要导出的盘点任务。')
    output = export_check_task_xlsx(task)
    response = HttpResponse(
        output.getvalue(),
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    )
    filename = quote(f'{task.check_no}-盘点结果.xlsx')
    response['Content-Disposition'] = f"attachment; filename*=UTF-8''{filename}"
    return response


@role_required(can_manage_inventory, message='当前账号没有资产资料维护权限，如需开通请联系系统管理员。')
def warehouse_asset_edit(request, asset_id=None):
    asset = Asset.objects.filter(pk=asset_id).first() if asset_id else None
    is_create = asset is None
    is_admin = is_system_administrator(request.user)
    if is_create and not is_admin:
        messages.error(request, '只有管理员可以新增资产。')
        return redirect('warehouse_management')

    # 编辑页顶部的「登记持有人」内联表单：与主表单共用一个 POST 端点，
    # 用 action 区分。放在主表单处理之前，避免被 AssetManagementForm 的校验吞掉。
    holder_form = AssetHolderRegistrationForm(
        request.POST if request.POST.get('action') == 'register_holder' else None,
        prefix='holder',
        asset=asset,
    )
    if asset and request.method == 'POST' and request.POST.get('action') == 'register_holder':
        if holder_form.is_valid():
            data = holder_form.cleaned_data
            try:
                register_asset_holder(
                    asset=asset,
                    actor=request.user,
                    holder=data.get('holder'),
                    external_name=data.get('external_holder_name', ''),
                    external_company=data.get('external_holder_company', ''),
                    external_phone=data.get('external_holder_phone', ''),
                    reason=data['reason'],
                    expected_updated_at=data['expected_asset_updated_at'],
                )
            except AssetHolderRegistrationError as exc:
                messages.error(request, str(exc))
            else:
                messages.success(request, '持有人已登记，并写入审计与资产履历。')
                return redirect(f'{reverse("warehouse_asset_edit", args=[asset.id])}')
        # 校验失败时不落主表单，直接重新渲染（下方 render 会带上 holder_form 的错误）

    if request.method == 'POST' and request.POST.get('action') != 'register_holder' and not is_admin:
        raise PermissionDenied('只有管理员可以编辑资产。')
    # 持有人登记请求不要喂给主表单，否则主表单会把缺失的必填项报一堆错误
    main_form_data = request.POST if request.method == 'POST' and request.POST.get('action') != 'register_holder' else None
    form = AssetManagementForm(main_form_data, instance=asset)
    if not is_admin:
        for field in form.fields.values():
            field.disabled = True
    if not can_view_financials(request.user):
        form.fields.pop('purchase_amount', None)
    if request.method == 'POST' and form.is_valid():
        identity_fields = {'asset_code', 'code_source', 'asset_type_code', 'product_model_code'}
        requested_identity_fields = identity_fields.intersection(request.POST.keys())
        if not is_create and requested_identity_fields.intersection(form.changed_data) and not can_manage_admin_code(request.user):
            form.add_error(None, '当前账号没有行政资产编码维护权限。')
    if request.method == 'POST' and form.is_valid():
        before, after = form_change_data(form)
        try:
            with transaction.atomic():
                asset = form.save(commit=False)
                asset = apply_asset_identity(
                    asset,
                    actor=request.user,
                    reason=form.cleaned_data.get('identity_change_reason', '').strip(),
                )
                form.save_m2m()
                record_operation(
                    request.user,
                    'asset_created' if is_create else 'asset_updated',
                    asset,
                    summary=f'{"录入" if is_create else "修改"}资产 {asset.system_asset_no}',
                    before=before,
                    after=after,
                )
        except AssetCodeError as exc:
            form.add_error(None, str(exc))
        else:
            for warning in form.sn_warnings:
                messages.warning(request, warning)
            messages.success(request, f'已保存资产 {asset.system_asset_no}。')
            return redirect(_asset_return_target(request))
    return render(request, 'warehouse_asset_form.html', {
        'form': form,
        'asset': asset,
        # 表单里带下去的回跳地址，POST 校验失败时也能原样保留。
        'return_to': _safe_next_url(request),
        'asset_qr_image': _asset_qr_image(asset) if asset else '',
        'can_edit_asset': is_admin,
        # 编辑页顶部的状态卡片与「登记持有人」内联表单
        'holder_form': holder_form,
        'holder_registrable': bool(asset) and asset.status in HOLDER_REGISTRABLE_STATUSES,
        'can_correct_state': can_correct_asset_state(request.user),
        'user_can_use_admin': is_admin,
        'user_is_operator': True,
        'user_is_system_admin': is_admin,
        'user_role_label': _user_role_label(request.user, True, is_admin),
    })


@role_required(is_system_administrator, message='删除测试资产只有超级管理员能操作。如需清理，请联系超级管理员。')
def controlled_asset_delete(request, asset_id):
    asset = get_object_or_404(Asset, pk=asset_id)
    blockers = asset_deletion_blockers(asset)
    if request.method == 'POST':
        try:
            label = controlled_delete_test_asset(
                actor=request.user,
                asset=asset,
                confirmation=request.POST.get('confirmation', ''),
                reason=request.POST.get('reason', ''),
            )
        except ControlledAssetDeletionError as exc:
            messages.error(request, str(exc))
        else:
            messages.success(request, f'无业务历史测试资产 {label} 已删除，完整快照已写入审计日志。')
            return redirect('warehouse_management')
    return render(request, 'controlled_asset_delete.html', {
        'asset': asset,
        'blockers': blockers,
        'user_can_use_admin': True,
        'user_is_operator': True,
        'user_is_system_admin': True,
        'user_role_label': _user_role_label(request.user, True, True),
    })


@role_required(can_change_asset_domain, message='当前账号没有资产归属调整权限，如需开通请联系系统管理员。')
def asset_domain_change(request, asset_id):
    asset = get_object_or_404(
        Asset.objects.select_related('domain', 'asset_type_code', 'product_model_code'),
        pk=asset_id,
    )
    form = AssetDomainChangeForm(request.POST or None, asset=asset)
    if request.method == 'POST' and form.is_valid():
        try:
            change_asset_domain(
                asset=asset,
                to_domain=form.cleaned_data['to_domain'],
                actor=request.user,
                reason=form.cleaned_data['reason'],
                asset_type_code=form.cleaned_data.get('asset_type_code'),
                product_model_code=form.cleaned_data.get('product_model_code'),
            )
        except AssetCodeError as exc:
            form.add_error(None, str(exc))
        else:
            messages.success(request, '资产归属已调整，原资产编码保持不变。')
            return redirect('warehouse_asset_edit', asset_id=asset.id)
    return render(request, 'asset_domain_change.html', {
        'asset': asset,
        'form': form,
        'user_can_use_admin': True,
        'user_is_operator': True,
        'user_is_system_admin': True,
        'user_role_label': _user_role_label(request.user, True, True),
    })


@login_required
def asset_lifecycle(request, asset_id):
    if not is_warehouse_operator(request.user):
        messages.error(request, '当前账号没有查看资产生命周期的权限。')
        return redirect('home')
    asset = get_object_or_404(
        Asset.objects.select_related('item_type', 'warehouse', 'location', 'current_holder', 'department'),
        pk=asset_id,
    )
    can_manage = can_manage_inventory(request.user)
    can_handover = can_execute_inventory(request.user)
    can_correct = can_correct_asset_state(request.user)
    tab = request.GET.get('tab', 'timeline')
    if tab not in {'timeline', 'repairs', 'handover', 'attachments', 'corrections'}:
        tab = 'timeline'

    holder_name = asset.external_holder_name
    if asset.current_holder_id:
        holder_name = asset.current_holder.get_full_name() or asset.current_holder.get_username()

    # 当前资产的「在途出库单」：用于从资产直接跳到对应申请单。
    # 只取最近一条已完成、且仍处于借出/领用状态的出库单据（借用/领用/出售）。
    # 库管代借场景下 applicant 是库管、recipient 是实际使用人，
    # 所以这里不按 applicant 过滤，只按资产与类型过滤，保证任何来源都能跳转。
    current_outbound_request = (
        WorkflowRequestLine.objects
        .select_related('request', 'request__applicant', 'request__recipient')
        .filter(
            asset=asset,
            request__request_type__in=[
                WorkflowRequest.RequestType.BORROW,
                WorkflowRequest.RequestType.ISSUE,
                WorkflowRequest.RequestType.SALE,
            ],
            request__status=WorkflowRequest.Status.DONE,
        )
        .order_by('-request__transaction_date', '-request__created_at')
        .first()
    )
    current_outbound_request = (
        current_outbound_request.request if current_outbound_request else None
    )

    maintenance_create_form = MaintenanceCreateForm(prefix='create-repair')
    maintenance_update_form = None
    maintenance_finish_form = None
    handover_form = AssetHandoverForm(
        prefix='handover',
        initial={
            'from_holder_name': holder_name,
            'handover_date': timezone.localdate(),
        },
    )
    attachment_form = AssetAttachmentForm(prefix='attachment', asset=asset)
    correction_form = AssetStateCorrectionForm(
        prefix='correction',
        user=request.user,
        asset=asset,
        initial={'target_warehouse': asset.warehouse, 'target_location': asset.location},
    )
    scrap_form = ScrapApprovalForm(prefix='scrap')
    damage_form = DamageApprovalForm(prefix='damage')
    # 持有人登记：只对「已离开仓库」的资产开放，与状态校正刻意分开
    holder_form = AssetHolderRegistrationForm(
        prefix='holder',
        asset=asset,
        initial={'expected_asset_updated_at': asset.updated_at},
    )

    selected_maintenance = None
    selected_maintenance_id = request.GET.get('maintenance') or request.POST.get('maintenance_id')
    if selected_maintenance_id:
        selected_maintenance = MaintenanceRecord.objects.filter(
            pk=selected_maintenance_id,
            asset=asset,
        ).select_related('responsible_user', 'source_request').first()
    if selected_maintenance:
        maintenance_update_form = MaintenanceUpdateForm(instance=selected_maintenance, prefix='repair')
        maintenance_finish_form = MaintenanceFinishForm(
            prefix='finish',
            historical=selected_maintenance.source == MaintenanceRecord.Source.LEGACY_IMPORT,
            initial={
                'resolution': selected_maintenance.resolution,
                'actual_cost': selected_maintenance.actual_cost,
                'returned_date': selected_maintenance.returned_date,
                'destination': (
                    MaintenanceFinishForm.Destination.WAREHOUSE
                    if selected_maintenance.source == MaintenanceRecord.Source.LEGACY_IMPORT
                    else MaintenanceFinishForm.Destination.RESTORE
                ),
                'target_warehouse': asset.warehouse,
                'target_location': asset.location,
            },
        )

    if request.method == 'POST':
        action = request.POST.get('action', '')
        redirect_tab = 'timeline'
        try:
            if action == 'create_maintenance' and can_manage:
                redirect_tab = 'repairs'
                maintenance_create_form = MaintenanceCreateForm(request.POST, prefix='create-repair')
                if maintenance_create_form.is_valid():
                    record = create_maintenance_record(
                        asset=asset,
                        actor=request.user,
                        **maintenance_create_form.cleaned_data,
                    )
                    messages.success(request, f'已新建维修单 {record.maintenance_no}。')
                    return redirect(f'{reverse("asset_lifecycle", args=[asset.id])}?tab=repairs&maintenance={record.id}')
            elif action == 'update_maintenance' and can_manage and selected_maintenance:
                redirect_tab = 'repairs'
                maintenance_update_form = MaintenanceUpdateForm(
                    request.POST,
                    instance=selected_maintenance,
                    prefix='repair',
                )
                if maintenance_update_form.is_valid():
                    record = update_maintenance_record(
                        selected_maintenance,
                        request.user,
                        **maintenance_update_form.cleaned_data,
                    )
                    messages.success(request, f'维修单 {record.maintenance_no} 已更新。')
                    return redirect(f'{reverse("asset_lifecycle", args=[asset.id])}?tab=repairs&maintenance={record.id}')
            elif action in {'complete_maintenance', 'cancel_maintenance'} and can_manage and selected_maintenance:
                redirect_tab = 'repairs'
                maintenance_finish_form = MaintenanceFinishForm(
                    request.POST,
                    prefix='finish',
                    historical=selected_maintenance.source == MaintenanceRecord.Source.LEGACY_IMPORT,
                )
                if maintenance_finish_form.is_valid():
                    record = finish_maintenance_record(
                        selected_maintenance,
                        request.user,
                        cancel=action == 'cancel_maintenance',
                        **maintenance_finish_form.cleaned_data,
                    )
                    messages.success(request, f'维修单 {record.maintenance_no} 已{record.get_status_display()}。')
                    return redirect(f'{reverse("asset_lifecycle", args=[asset.id])}?tab=repairs')
            elif action == 'create_handover' and can_handover:
                redirect_tab = 'handover'
                handover_form = AssetHandoverForm(request.POST, prefix='handover')
                if handover_form.is_valid():
                    handover = create_handover(
                        asset=asset,
                        actor=request.user,
                        **handover_form.cleaned_data,
                    )
                    messages.success(request, f'已新建交接记录 {handover.handover_no}。')
                    return redirect(f'{reverse("asset_lifecycle", args=[asset.id])}?tab=handover')
            elif action in {'confirm_handover', 'cancel_handover'} and can_handover:
                redirect_tab = 'handover'
                handover = AssetHandover.objects.filter(
                    pk=request.POST.get('handover_id'),
                    asset=asset,
                ).first()
                if not handover:
                    raise AssetLifecycleError('未找到要处理的交接记录。')
                finish_handover(handover, request.user, cancel=action == 'cancel_handover')
                messages.success(request, f'交接记录 {handover.handover_no} 已处理。')
                return redirect(f'{reverse("asset_lifecycle", args=[asset.id])}?tab=handover')
            elif action == 'archive_attachment' and can_manage:
                redirect_tab = 'attachments'
                attachment_form = AssetAttachmentForm(
                    request.POST,
                    request.FILES,
                    prefix='attachment',
                    asset=asset,
                )
                if attachment_form.is_valid():
                    attachment = archive_asset_attachment(
                        asset=asset,
                        actor=request.user,
                        **attachment_form.cleaned_data,
                    )
                    messages.success(request, f'附件“{attachment.display_name}”已归档。')
                    return redirect(f'{reverse("asset_lifecycle", args=[asset.id])}?tab=attachments')
            elif action == 'correct_state' and can_correct:
                redirect_tab = 'corrections'
                correction_form = AssetStateCorrectionForm(
                    request.POST,
                    prefix='correction',
                    user=request.user,
                    asset=asset,
                )
                if correction_form.is_valid():
                    data = correction_form.cleaned_data
                    correction = correct_asset_states(
                        assets=[asset],
                        actor=request.user,
                        to_status=data['to_status'],
                        source=data['source'],
                        reason=data['reason'],
                        warehouse=data['target_warehouse'],
                        location=data['target_location'],
                        expected_updated_at_by_id={
                            asset.pk: data['expected_asset_updated_at'],
                        },
                    )[0]
                    messages.success(request, f'台账校正已记录：{correction.get_to_status_display()}。')
                    return redirect(f'{reverse("asset_lifecycle", args=[asset.id])}?tab=corrections')
            elif action == 'register_holder' and can_correct:
                redirect_tab = 'overview'
                holder_form = AssetHolderRegistrationForm(
                    request.POST,
                    prefix='holder',
                    asset=asset,
                )
                if holder_form.is_valid():
                    data = holder_form.cleaned_data
                    try:
                        register_asset_holder(
                            asset=asset,
                            actor=request.user,
                            holder=data.get('holder'),
                            external_name=data.get('external_holder_name', ''),
                            external_company=data.get('external_holder_company', ''),
                            external_phone=data.get('external_holder_phone', ''),
                            reason=data['reason'],
                            expected_updated_at=data['expected_asset_updated_at'],
                        )
                    except AssetHolderRegistrationError as exc:
                        messages.error(request, str(exc))
                    else:
                        messages.success(request, '持有人已登记，并写入审计与资产履历。')
                        return redirect(f'{reverse("asset_lifecycle", args=[asset.id])}?tab=overview')
            elif action == 'request_scrap' and can_manage:
                scrap_form = ScrapApprovalForm(request.POST, prefix='scrap')
                if scrap_form.is_valid():
                    request_obj = create_scrap_approval_request(
                        asset=asset,
                        actor=request.user,
                        **scrap_form.cleaned_data,
                    )
                    messages.success(request, f'报废申请 {request_obj.request_no} 已提交审批。')
                    return redirect('workflow_detail', request_id=request_obj.id)
            elif action == 'request_damage' and can_manage:
                damage_form = DamageApprovalForm(request.POST, prefix='damage')
                if damage_form.is_valid():
                    request_obj = create_damage_approval_request(
                        asset=asset,
                        actor=request.user,
                        **damage_form.cleaned_data,
                    )
                    messages.success(request, f'报损申请 {request_obj.request_no} 已提交审批。')
                    return redirect('workflow_detail', request_id=request_obj.id)
            else:
                raise AssetLifecycleError('当前账号或资产状态不允许执行该操作。')
        except (AssetLifecycleError, AssetStateCorrectionError, WorkflowError) as exc:
            messages.error(request, str(exc))
        tab = redirect_tab

    maintenance_records = asset.maintenance_records.select_related(
        'source_request', 'responsible_user', 'created_by', 'completed_by',
    ).prefetch_related('attachments')
    handovers = asset.handovers.select_related('to_user', 'created_by', 'confirmed_by').prefetch_related('attachments')
    attachments = asset.attachments.select_related('maintenance', 'handover', 'uploaded_by')
    corrections = asset.state_corrections.select_related(
        'actor', 'verified_by', 'target_warehouse', 'target_location',
    )

    timeline = []
    for event in asset.lifecycle_events.select_related('actor'):
        related_url = ''
        if event.related_model == 'inventory.maintenancerecord':
            related_url = f'{reverse("asset_lifecycle", args=[asset.id])}?tab=repairs&maintenance={event.related_object_id}'
        elif event.related_model == 'inventory.assethandover':
            related_url = f'{reverse("asset_lifecycle", args=[asset.id])}?tab=handover'
        elif event.related_model == 'inventory.assetattachment':
            related_url = f'{reverse("asset_lifecycle", args=[asset.id])}?tab=attachments'
        elif event.related_model == 'workflow.workflowrequest':
            related_url = reverse('workflow_detail', args=[event.related_object_id])
        timeline.append({
            'at': event.event_at,
            'kind': event.get_event_type_display(),
            'title': event.title,
            'description': event.description,
            'actor': event.actor,
            'url': related_url,
        })
    for item in asset.transactions.select_related('request', 'actor', 'source_warehouse', 'target_warehouse'):
        timeline.append({
            'at': item.created_at,
            'kind': '出入库',
            'title': f'{item.get_action_display()} · {item.request.inventory_no or item.request.request_no}',
            'description': f'状态：{dict(Asset.Status.choices).get(item.asset_status_before, item.asset_status_before)} -> {dict(Asset.Status.choices).get(item.asset_status_after, item.asset_status_after)}',
            'actor': item.actor,
            'url': reverse('workflow_detail', args=[item.request_id]),
        })
    for line in asset.inventory_check_lines.exclude(counted_at__isnull=True).select_related('task', 'counted_by'):
        timeline.append({
            'at': line.counted_at,
            'kind': '盘点',
            'title': f'{line.task.check_no} · {line.get_result_display()}',
            'description': line.note,
            'actor': line.counted_by,
            'url': reverse('inventory_check_detail', args=[line.task_id]),
        })
    timeline.sort(key=lambda row: row['at'], reverse=True)

    return render(request, 'asset_lifecycle.html', {
        'asset': asset,
        'holder_name': holder_name,
        # 资产当前对应的出库单据，供详情页跳转
        'current_outbound_request': current_outbound_request,
        'holder_form': holder_form,
        # 只有「已离开仓库」的状态才显示登记表单；在库资产不该有持有人
        'holder_registrable': asset.status in HOLDER_REGISTRABLE_STATUSES,
        'tab': tab,
        'timeline': timeline,
        'maintenance_records': maintenance_records,
        'selected_maintenance': selected_maintenance,
        'maintenance_create_form': maintenance_create_form,
        'maintenance_update_form': maintenance_update_form,
        'maintenance_finish_form': maintenance_finish_form,
        'handovers': handovers,
        'handover_form': handover_form,
        'attachments': attachments,
        'attachment_form': attachment_form,
        'corrections': corrections,
        'correction_form': correction_form,
        'scrap_form': scrap_form,
        'damage_form': damage_form,
        'can_manage_lifecycle': can_manage,
        'can_handover': can_handover,
        'can_correct_state': can_correct,
        'user_can_use_admin': is_system_administrator(request.user),
        'user_is_operator': True,
        'user_is_system_admin': is_system_administrator(request.user),
        'user_role_label': _user_role_label(request.user, True, is_system_administrator(request.user)),
    })


@login_required
def asset_attachment_download(request, attachment_id):
    if not is_warehouse_operator(request.user):
        raise Http404('未找到该附件。')
    attachment = get_object_or_404(AssetAttachment, pk=attachment_id)
    try:
        file_handle = attachment.file.open('rb')
    except (FileNotFoundError, OSError):
        raise Http404('附件文件不存在。')
    download_name = attachment.display_name
    original_suffix = Path(attachment.file.name).suffix
    if original_suffix and not Path(download_name).suffix:
        download_name = f'{download_name}{original_suffix}'
    return FileResponse(
        file_handle,
        as_attachment=True,
        filename=download_name,
    )


@role_required(can_manage_inventory, message='当前账号没有耗材配件维护权限，如需开通请联系系统管理员。')
def warehouse_stock_item_edit(request, stock_item_id=None):
    stock_item = StockItem.objects.filter(pk=stock_item_id).first() if stock_item_id else None
    is_create = stock_item is None
    form = StockItemManagementForm(request.POST or None, instance=stock_item)
    # 来源校验（2026-12-04 问题 5）
    #
    # 正规流转中新物品应走采购入库。直接新增必须说明来源，
    # 选「采购入库」时拒绝，引导用户去快捷入库页。
    if is_create and request.method == 'POST':
        source_type = (request.POST.get('source_type') or '').strip()
        source_note = (request.POST.get('source_note') or '').strip()
        if not source_type:
            form.add_error('source_type', '请选择物品来源类型。')
        elif source_type == 'purchase':
            form.add_error(
                'source_type',
                '采购来的物品请使用「快捷采购入库」，这样成本、供应商、'
                '入库流水都能追溯。',
            )
        elif source_type == 'other' and not source_note:
            form.add_error('source_note', '选择「其他」时必须填写来源说明。')

    if request.method == 'POST' and form.is_valid():
        before, after = form_change_data(form)
        with transaction.atomic():
            stock_item = form.save()
            if is_create:
                after['quantity'] = stock_item.quantity
            record_operation(
                request.user,
                'stock_item_created' if is_create else 'stock_item_updated',
                stock_item,
                summary=(
                    f'录入耗材配件 {stock_item.code}'
                    f'（来源：{dict(form.fields["source_type"].choices).get(request.POST.get("source_type", ""), "未填写")}）'
                    if is_create else f'修改耗材配件 {stock_item.code}'
                ),
                before=before,
                after=after,
            )
        messages.success(request, f'已保存耗材配件 {stock_item.name}。')
        return redirect('warehouse_management')
    return render(request, 'warehouse_stock_item_form.html', {
        'form': form,
        'stock_item': stock_item,
        'user_can_use_admin': is_system_administrator(request.user),
        'user_is_operator': True,
        'user_is_system_admin': is_system_administrator(request.user),
        'user_role_label': _user_role_label(request.user, True, is_system_administrator(request.user)),
    })
@login_required
def system_setup_center(request):
    """系统配置中心（2026-12-02 新建）。

    为什么需要这一页：
    warehouse_setup 页面本身是完整的（12 个基础资料 section 自动渲染），
    但此前只有 3 个入口散落在库存中心的折叠区里，
    厂家、型号、客户、供应商、设备类型码等 9 项没有任何页面入口，
    用户只能手敲 URL 才能进入。

    这一页把全部基础资料做成卡片网格，作为唯一的配置入口。
    同时提供 Django 维护后台入口（仅超级管理员）。
    """
    # 准入：至少能管一个 section 就能进这页。
    # 不要硬判 warehouse_admin 组——仓管的权限项是
    # warehouse_code_master（只管编码类资料），不是 admin 组。
    manageable = [
        key for key in SETUP_SECTIONS
        if _can_manage_setup_section(request.user, key)
    ]
    if not manageable:
        messages.error(
            request,
            '当前账号没有系统配置权限，如需开通请联系系统管理员。',
        )
        return redirect('warehouse_management')

    # 统计每一项的条目数，让用户知道哪里有内容
    groups = {
        '库存结构': ['warehouses', 'locations', 'categories', 'item-types'],
        '编码与型号': ['asset-type-codes', 'product-model-codes',
                       'manufacturers', 'service-providers'],
        '业务资料': ['customers', 'suppliers', 'projects', 'work-orders'],
    }

    cards = []
    for group_name, keys in groups.items():
        items = []
        for key in keys:
            config = SETUP_SECTIONS.get(key)
            if not config:
                continue
            # 只显示当前账号有权限维护的项
            if not _can_manage_setup_section(request.user, key):
                continue
            title, model, _form = config
            items.append({
                'key': key,
                'title': title,
                'count': model.objects.count(),
            })
        if items:
            cards.append({'group': group_name, 'items': items})

    return render(request, 'system_setup_center.html', {
        'cards': cards,
        'user_can_use_admin': is_system_administrator(request.user),
        'user_is_operator': is_warehouse_operator(request.user),
        'user_is_system_admin': is_system_administrator(request.user),
        'user_role_label': _user_role_label(
            request.user,
            is_warehouse_operator(request.user),
            is_system_administrator(request.user),
        ),
    })




@login_required
def warehouse_setup(request, section):
    if not _can_manage_setup_section(request.user, section):
        messages.error(request, '当前账号没有基础资料维护权限。')
        return redirect('warehouse_management')
    config = SETUP_SECTIONS.get(section)
    if not config:
        messages.error(request, '未找到该基础资料页面。')
        return redirect('warehouse_management')
    title, model, _ = config
    entries = model.objects.all()
    if section == 'locations':
        entries = entries.select_related('warehouse')
    elif section == 'item-types':
        entries = entries.select_related('category')
    elif section == 'projects':
        entries = entries.select_related('customer')
    elif section == 'work-orders':
        entries = entries.select_related('project', 'customer')
    elif section == 'product-model-codes':
        entries = entries.select_related('asset_type_code', 'manufacturer')
    return render(request, 'warehouse_setup.html', {
        'section': section,
        'section_title': title,
        'entries': entries,
        'setup_sections': [(key, config[0]) for key, config in SETUP_SECTIONS.items()],
        'user_can_use_admin': True,
        'user_is_operator': True,
        'user_is_system_admin': True,
        'user_role_label': _user_role_label(request.user, True, True),
    })


@login_required
def warehouse_setup_edit(request, section, object_id=None):
    if not _can_manage_setup_section(request.user, section):
        messages.error(request, '当前账号没有基础资料维护权限。')
        return redirect('warehouse_management')
    config = SETUP_SECTIONS.get(section)
    if not config:
        messages.error(request, '未找到该基础资料页面。')
        return redirect('warehouse_management')
    title, model, form_class = config
    instance = model.objects.filter(pk=object_id).first() if object_id else None
    if object_id and not instance:
        messages.error(request, '未找到需要编辑的记录。')
        return redirect('warehouse_setup', section=section)
    form = form_class(request.POST or None, instance=instance)
    if request.method == 'POST' and form.is_valid():
        is_create = instance is None
        save_succeeded = False
        with transaction.atomic():
            if not is_create:
                locked_instance = model.objects.select_for_update().filter(pk=instance.pk).first()
                expected_updated_at = form.cleaned_data.get('expected_updated_at')
                if not locked_instance or locked_instance.updated_at != expected_updated_at:
                    form.add_error(
                        None,
                        '该记录已被其他账号修改，本次未保存。请刷新页面后重新核对。',
                    )
                else:
                    # ModelForm 在 is_valid() 时已把提交值写入旧实例。
                    # 锁定最新行后重新绑定，才能把同一份数据安全应用到加锁实例。
                    form = form_class(request.POST, instance=locked_instance)
                    if not form.is_valid():
                        form.add_error(None, '记录内容已变化，请刷新页面后重新填写。')
            if not form.errors:
                before, after = form_change_data(form)
                instance = form.save(commit=False)
                if hasattr(instance, 'created_by_id') and not instance.created_by_id:
                    instance.created_by = request.user
                instance.save()
                form.save_m2m()
                record_operation(
                    request.user,
                    f'{section}_created' if is_create else f'{section}_updated',
                    instance,
                    summary=f'{"新建" if is_create else "修改"}{title} {instance}',
                    before=before,
                    after=after,
                )
                save_succeeded = True
        if save_succeeded:
            messages.success(request, f'已保存{title}“{instance}”。')
            return redirect('warehouse_setup', section=section)
    return render(request, 'warehouse_setup_form.html', {
        'section': section,
        'section_title': title,
        'form': form,
        'instance': instance,
        'setup_sections': [(key, config[0]) for key, config in SETUP_SECTIONS.items() if key != 'categories'],
        'user_can_use_admin': True,
        'user_is_operator': True,
        'user_is_system_admin': True,
        'user_role_label': _user_role_label(request.user, True, True),
    })


@role_required(can_print_asset_labels, message='当前账号没有二维码标签管理权限，如需开通请联系系统管理员。')
def warehouse_qr_labels(request):
    raw_asset_ids = request.POST.getlist('asset_ids') or request.GET.getlist('asset_ids')
    asset_ids = _unique_uuid_values(raw_asset_ids)

    # 按筛选条件打印全部（2026-11-23 新增）：跨页批量打标签。
    # 台账分页后只能勾当前页，30 件以上就要翻页重复操作；
    # 带上 all_filtered=1 与原始筛选参数即可一次打完当前筛选结果。
    print_all_filtered = (
        request.POST.get('all_filtered') == '1' or request.GET.get('all_filtered') == '1'
    )
    if not raw_asset_ids and not print_all_filtered:
        messages.error(request, '请先勾选至少一项资产再打印二维码。')
        return redirect('warehouse_management')
    if asset_ids and len(asset_ids) != len(raw_asset_ids):
        messages.error(request, '标签资产编号格式不正确，请重新勾选后再试。')
        return redirect('warehouse_management')

    if print_all_filtered:
        # 复用台账的筛选逻辑，保证「打印全部」与页面所见一致。
        # _warehouse_filtered_assets 读的是 request.GET，因此批量打印入口
        # 采用 GET 提交（携带当前筛选参数 + all_filtered=1）。
        filtered = _warehouse_filtered_assets(request)
        asset_ids = list(
            filtered.exclude(system_asset_no='')
            .order_by('system_asset_no')
            .values_list('pk', flat=True)
        )
        if not asset_ids:
            messages.error(request, '当前筛选条件下没有可打印的资产。')
            return redirect('warehouse_management')
        # 批量打印上限：一次最多 500 张，避免误点后生成超大 PDF。
        max_labels = 500
        if len(asset_ids) > max_labels:
            messages.warning(
                request,
                f'当前筛选匹配 {len(asset_ids)} 件，超过单次上限 {max_labels} 件，'
                f'已按编号顺序取前 {max_labels} 件。请缩小筛选范围后再打印剩余部分。',
            )
            asset_ids = asset_ids[:max_labels]
    assets = Asset.objects.select_related('item_type').filter(pk__in=asset_ids).order_by('system_asset_no')
    labels = []
    skipped = 0
    for asset in assets:
        if not asset.system_asset_no:
            skipped += 1
            continue
        labels.append({
            'asset': asset,
            'qr_image': _asset_qr_image(asset),
        })
    if skipped:
        messages.warning(request, f'{skipped} 件资产尚未生成仓库系统编号，未生成标签。')
    if not labels:
        return redirect('warehouse_management')

    # 勾选「发送到贴纸打印机」时直接建作业，由打印电脑上的客户端取走；
    # 否则退回浏览器打印预览页（兼容没有客户端的场景）。
    if request.POST.get('send_to_printer'):
        from datetime import timedelta

        from apps.inventory.label_services import build_asset_labels, labels_to_print_payload
        from apps.inventory.models import AssetLabelPrintJob
        from apps.common.audit import record_operation

        printable = [label['asset'] for label in labels]
        built = build_asset_labels(printable)

        # 2026-12-09 R18-P1-01 验收要求：重复点击不得创建重复作业。
        #
        # 场景：用户在打印页连续点两次「发送到贴纸打印机」，
        # 或提交后刷新导致 POST 重放。
        # 直接 create 会产生 2 个作业，打印机把同一批标签打两遍。
        #
        # 幂等策略：同一用户 + 同一批资产 + 30 秒内，
        # 如果已有 pending 状态的作业，直接复用并提示，不再新建。
        # 30 秒窗口足够覆盖「手抖双击」和「刷新重放」，
        # 又不会阻止用户过一会儿想再打一遍（补打场景）。
        # R21-P1-02 补修：建作业与写审计必须同进同退，审计写入失败不允许
        # 留下没有审计的待打印作业。幂等查重也放进同一事务，并按发起人加行锁：
        # 同一用户的并发提交被串行化，后提交者在先提交者提交后能查到新作业，
        # 不会在 30 秒窗口内各建一个。SQLite 下 select_for_update 不生效，
        # 仍按原串行逻辑复用最近作业。
        with transaction.atomic():
            User.objects.select_for_update().get(pk=request.user.pk)
            _idempotency_key = '|'.join(sorted(str(a.id) for a in printable))
            _recent = (
                AssetLabelPrintJob.objects
                .filter(
                    requested_by=request.user,
                    status=AssetLabelPrintJob.Status.PENDING,
                    asset_count=len(built),
                    created_at__gte=timezone.now() - timedelta(seconds=30),
                )
                .order_by('-created_at')
            )
            job = None
            for candidate in _recent:
                _payload = candidate.payload or {}
                _labels = _payload.get('labels') or []
                _candidate_key = '|'.join(sorted(
                    str(item.get('asset_id', '')) for item in _labels
                ))
                if _candidate_key == _idempotency_key:
                    job = candidate
                    break

            if job is not None:
                messages.info(
                    request,
                    f'该批次标签刚刚已提交过（{job.asset_count} 张），未重复创建打印作业。',
                )
                return redirect(f"{reverse('warehouse_qr_labels')}?{urlencode({'asset_ids': asset_ids}, doseq=True)}")

            job = AssetLabelPrintJob.objects.create(
                payload=labels_to_print_payload(built),
                asset_count=len(built),
                printer_name=str(request.POST.get('printer_name') or '')[:128],
                template='asset-label-60x40',
                requested_by=request.user,
            )
            record_operation(
                request.user, 'asset_label_job_created', job,
                summary=f'创建标签打印作业，共 {len(built)} 张',
                after={'asset_count': job.asset_count, 'template': job.template, 'source': 'warehouse_management'},
            )
        messages.success(
            request,
            f'已发送 {len(built)} 张标签到贴纸打印机，打印机会自动取走。',
        )
        # 使用 PRG，避免刷新预览页时重复创建打印作业。
        return redirect(f"{reverse('warehouse_qr_labels')}?{urlencode({'asset_ids': asset_ids}, doseq=True)}")

    return render(request, 'warehouse_qr_labels.html', {
        'labels': labels,
        'asset_ids': asset_ids,
        'user_can_use_admin': is_system_administrator(request.user),
        'user_is_operator': True,
        'user_is_system_admin': is_system_administrator(request.user),
        'user_role_label': _user_role_label(request.user, True, is_system_administrator(request.user)),
    })


def _query_date(value):
    try:
        return date.fromisoformat(value) if value else None
    except ValueError:
        return None


def _filter_request_queryset(queryset, params):
    query = params.get('q', '').strip()
    if query:
        queryset = queryset.filter(
            Q(request_no__icontains=query)
            | Q(inventory_no__icontains=query)
            | Q(reason__icontains=query)
            | Q(recipient_name__icontains=query)
            | Q(recipient_company__icontains=query)
            | Q(recipient_phone__icontains=query)
            | Q(usage_location__icontains=query)
            | Q(project_code__icontains=query)
            | Q(work_order_no__icontains=query)
            | Q(applicant__username__icontains=query)
            | Q(designated_approver__username__icontains=query)
            | Q(lines__asset__search_index__icontains=query)
            | Q(lines__stock_item__name__icontains=query)
            | Q(lines__stock_item__code__icontains=query)
        )
    if params.get('request_type'):
        queryset = queryset.filter(request_type=params['request_type'])
    if params.get('status'):
        queryset = queryset.filter(status=params['status'])
    warehouse_text = params.get('warehouse', '').strip()
    warehouse_id = _normalized_uuid(warehouse_text)
    if warehouse_text and not warehouse_id:
        queryset = queryset.none()
    elif warehouse_id:
        queryset = queryset.filter(
            Q(target_warehouse_id=warehouse_id)
            | Q(lines__asset__warehouse_id=warehouse_id)
            | Q(lines__stock_item__warehouse_id=warehouse_id)
        )
    if params.get('project_code'):
        queryset = queryset.filter(project_code__icontains=params['project_code'].strip())
    if params.get('work_order_no'):
        queryset = queryset.filter(work_order_no__icontains=params['work_order_no'].strip())
    application_start = _query_date(params.get('application_start', ''))
    application_end = _query_date(params.get('application_end', ''))
    return_start = _query_date(params.get('return_start', ''))
    return_end = _query_date(params.get('return_end', ''))
    if application_start:
        queryset = queryset.filter(application_date__gte=application_start)
    if application_end:
        queryset = queryset.filter(application_date__lte=application_end)
    if return_start:
        queryset = queryset.filter(expected_return_date__gte=return_start)
    if return_end:
        queryset = queryset.filter(expected_return_date__lte=return_end)
    return queryset.distinct()


@login_required
def request_list(request):
    # 默认只看自己的申请（隐私）。管理员可通过 scope=all 查看全部，
    # 用于代查历史、处理他人提交的单据；接收人也应能看到自己名下的单。
    is_admin = is_system_administrator(request.user)
    scope = request.GET.get('scope', '').strip()
    show_all = is_admin and scope == 'all'

    base = WorkflowRequest.objects.all()
    if show_all:
        queryset = base
    else:
        # 申请人本人 + 作为接收人被指定的（跨人代提时仍能追溯）。
        queryset = base.filter(
            Q(applicant=request.user) | Q(recipient=request.user),
        ).filter(is_hidden_by_applicant=False)

    requests = _filter_request_queryset(
        queryset,
        request.GET,
    ).prefetch_related('lines__asset', 'lines__stock_item').order_by(
        '-application_date', '-created_at')

    # 分页（2026-12-01）。此前整个 queryset 直接给模板，
    # 申请记录增长后单页会越来越慢。每页 50 与出入库记录保持一致。
    from django.core.paginator import Paginator

    try:
        page_size = int(request.GET.get('page_size', '50'))
    except (TypeError, ValueError):
        page_size = 50
    if page_size not in (20, 50, 100, 200):
        page_size = 50
    paginator = Paginator(requests, page_size)
    page_obj = paginator.get_page(request.GET.get('page', '1'))

    # 分页链接要保留当前筛选条件，否则点「下一页」会把筛选清空。
    # 用 &amp; 前缀直接拼进 href，模板里不用再判空。
    suffix_params = [
        (key, value) for key, value in request.GET.items()
        if key not in ('page',) and str(value).strip()
    ]
    request_filter_suffix = ''.join(
        '&amp;' + urlencode({key: value})
        for key, value in suffix_params
    )

    return render(request, 'request_list.html', {
        'request_filter_suffix': request_filter_suffix,
        'requests': page_obj.object_list,
        'page_obj': page_obj,
        'paginator': paginator,
        'page_size': page_size,
        'page_size_choices': (20, 50, 100, 200),
        'query': request.GET.get('q', '').strip(),
        'selected_request_type': request.GET.get('request_type', ''),
        'selected_status': request.GET.get('status', ''),
        'selected_warehouse': request.GET.get('warehouse', ''),
        'project_code': request.GET.get('project_code', ''),
        'work_order_no': request.GET.get('work_order_no', ''),
        'application_start': request.GET.get('application_start', ''),
        'application_end': request.GET.get('application_end', ''),
        'return_start': request.GET.get('return_start', ''),
        'return_end': request.GET.get('return_end', ''),
        # 管理员的全量视图开关
        'show_all_requests': show_all,
        'can_view_all_requests': is_admin,
        'request_types': [choice for choice in WorkflowRequest.RequestType.choices if choice[0] != WorkflowRequest.RequestType.PURCHASE_RECEIPT],
        'status_choices': WorkflowRequest.Status.choices,
        'warehouses': Warehouse.objects.filter(is_active=True).order_by('name'),
        'user_can_use_admin': is_system_administrator(request.user),
        'user_is_operator': is_warehouse_operator(request.user),
        'user_is_system_admin': is_system_administrator(request.user),
        'user_role_label': _user_role_label(
            request.user,
            is_warehouse_operator(request.user),
            is_system_administrator(request.user),
        ),
    })


@role_required(is_warehouse_operator, message='当前账号没有出入库记录权限，如需开通请联系系统管理员。')
def transaction_list(request):
    transactions = InventoryTransaction.objects.select_related(
        'request', 'asset', 'stock_item', 'actor', 'source_warehouse', 'target_warehouse',
    ).order_by('-business_date', '-created_at')
    query = request.GET.get('q', '').strip()
    if query:
        transactions = transactions.filter(
            Q(request__inventory_no__icontains=query)
            | Q(request__request_no__icontains=query)
            | Q(request__project_code__icontains=query)
            | Q(request__work_order_no__icontains=query)
            | Q(asset__search_index__icontains=query)
            | Q(stock_item__name__icontains=query)
            | Q(stock_item__code__icontains=query)
            | Q(holder_name__icontains=query)
            | Q(holder_company__icontains=query)
            | Q(actor__username__icontains=query)
            | Q(comment__icontains=query)
        )
    if request.GET.get('action'):
        transactions = transactions.filter(action=request.GET['action'])
    warehouse_text = request.GET.get('warehouse', '').strip()
    warehouse_id = _normalized_uuid(warehouse_text)
    if warehouse_text and not warehouse_id:
        transactions = transactions.none()
    elif warehouse_id:
        transactions = transactions.filter(
            Q(source_warehouse_id=warehouse_id) | Q(target_warehouse_id=warehouse_id)
        )
    if request.GET.get('project_code'):
        transactions = transactions.filter(project_code__icontains=request.GET['project_code'].strip())
    if request.GET.get('work_order_no'):
        transactions = transactions.filter(work_order_no__icontains=request.GET['work_order_no'].strip())
    for param, lookup in (
        ('transaction_start', 'business_date__gte'),
        ('transaction_end', 'business_date__lte'),
    ):
        parsed = _query_date(request.GET.get(param, ''))
        if parsed:
            transactions = transactions.filter(**{lookup: parsed})
    transactions = transactions.distinct()
    page_size = request.GET.get('page_size', '100')
    page_size = int(page_size) if page_size in {'50', '100', '200'} else 100
    page = Paginator(transactions, page_size).get_page(request.GET.get('page'))
    return render(request, 'transaction_list.html', {
        'transactions': page,
        'page_obj': page,
        'page_size': page_size,
        'filter_suffix': _build_filter_suffix(request),
        'query': query,
        'selected_action': request.GET.get('action', ''),
        'selected_warehouse': request.GET.get('warehouse', ''),
        'project_code': request.GET.get('project_code', ''),
        'work_order_no': request.GET.get('work_order_no', ''),
        'transaction_start': request.GET.get('transaction_start', ''),
        'transaction_end': request.GET.get('transaction_end', ''),
        'page_size': page_size,
        'action_choices': WorkflowRequest.RequestType.choices,
        'warehouses': Warehouse.objects.filter(is_active=True).order_by('name'),
        'transaction_count': transactions.count(),
        'user_can_use_admin': is_system_administrator(request.user),
        'user_is_operator': True,
        'user_is_system_admin': is_system_administrator(request.user),
        'user_role_label': _user_role_label(request.user, True, is_system_administrator(request.user)),
    })


@role_required(can_execute_inventory, message='当前账号没有快速出入库权限，如需开通请联系系统管理员。')
def quick_inventory_process(request):
    query = request.GET.get('q', request.POST.get('item_query', '')).strip()
    asset_ids, stock_item_ids, unit_ids, selected_assets, selected_stock_items, selected_units = _load_selected_items(request)
    if request.method == 'POST':
        try:
            request_type = request.POST.get('request_type', '')
            # 接收人解析（2026-12-08，R15-P1-02）：
            # 快速出入库页面有两套接收人输入——「系统内账号」下拉（name=recipient_id）
            # 和「接收人不在系统内」手填姓名（name=recipient_name）。
            # 之前视图只读 recipient_name，导致选系统账号时 recipient_name 为空，
            # 被下面的必填校验直接拦死（报「必须填写接收人」），
            # 这是仓管代借的最高频路径，等于整个分支不可用。
            # 现在按 recipient_id 反查账号，姓名优先取账号中文名，同时记录外键
            # 以便通知与追溯；未选账号时才回落到手填姓名。
            # 注意：User 主键是自增整数而不是 UUID，不能用 _get_by_uuid
            # （它只解析 UUID，整数主键会被当成非法值返回 None）。
            recipient = None
            _recipient_raw = request.POST.get('recipient_id', '').strip()
            if _recipient_raw.isdigit():
                recipient = User.objects.filter(pk=int(_recipient_raw), is_active=True).first()
            recipient_name = request.POST.get('recipient_name', '').strip()
            is_external_recipient = request.POST.get('is_external_recipient') == '1'
            if is_external_recipient:
                # 勾选「接收人不在系统内」时以手填姓名为准，不关联账号。
                recipient = None
            if recipient and not recipient_name:
                recipient_name = (
                    recipient.get_full_name().strip()
                    or recipient.get_username()
                    or ''
                )
            recipient_phone = request.POST.get('recipient_phone', '').strip()
            usage_location = request.POST.get('usage_location', '').strip()
            contact_source = request.POST.get('contact_source', '').strip()
            reason = request.POST.get('reason', '').strip()
            transaction_date_text = request.POST.get('transaction_date', '').strip()
            expected_return_text = request.POST.get('expected_return_date', '').strip()
            target_warehouse = _get_by_uuid(Warehouse, request.POST.get('target_warehouse'))
            target_location = _get_by_uuid(Location, request.POST.get('target_location'))
            customer_ref = _get_by_uuid(Customer, request.POST.get('customer_ref'))
            project_ref = _get_by_uuid(Project, request.POST.get('project_ref'))
            work_order_ref = _get_by_uuid(WorkOrder, request.POST.get('work_order_ref'))
            # 用途为「日常」时前端会禁用项目相关字段，浏览器不提交这些值。
            # 这里再兜一层：即使有人手工构造请求，也不让日常单挂上项目/工单/客户，
            # 否则按项目统计时会把普通补发算进项目。
            #
            # 出售例外：出售必然有客户，前端已隐藏用途开关并自动置为 project。
            # 若开关被隐藏导致 usage_scope 未提交，这里按出售语义强制视为 project，
            # 否则会把客户信息整体丢弃（下一步的「必须填客户单位」校验也会失去意义）。
            if request_type == WorkflowRequest.RequestType.SALE:
                _is_project_scope = True
            else:
                _is_project_scope = request.POST.get('usage_scope', 'daily') == 'project'
            if not _is_project_scope:
                customer_ref = None
                project_ref = None
                work_order_ref = None
            if request_type not in dict(WorkflowRequest.RequestType.choices):
                raise WorkflowError('请选择有效的出入库类型。')
            if request_type == WorkflowRequest.RequestType.PURCHASE_RECEIPT:
                raise WorkflowError('采购入库只能通过采购订单的到货登记办理。')
            if not reason or not contact_source:
                raise WorkflowError('请填写处理原因和沟通来源。')
            if request_type in {
                WorkflowRequest.RequestType.BORROW,
                WorkflowRequest.RequestType.ISSUE,
                WorkflowRequest.RequestType.SALE,
            } and (not recipient_name or not recipient_phone or not usage_location):
                raise WorkflowError('该出库类型必须填写接收人、联系电话和使用或交付地点。')
            # 出售必须有客户单位：出售的对象是公司/客户，不是个人。
            # 早期允许只填接收人姓名（个人），导致客户关联无从建立，
            # 「这台设备卖给了谁」只能靠自由文本。
            # 现在允许两种表达方式：选了「客户资料」下拉，或手工填「接收人单位」。
            if request_type == WorkflowRequest.RequestType.SALE:
                _has_customer_record = bool(request.POST.get('customer_ref', '').strip())
                _has_company_text = bool(request.POST.get('recipient_company', '').strip())
                if not _has_customer_record and not _has_company_text:
                    raise WorkflowError(
                        '出售必须指定客户：请选择「客户资料」，'
                        '或填写「接收人单位」（未建档客户）。'
                    )
            expected_return_date = None
            if expected_return_text:
                expected_return_date = _query_date(expected_return_text)
                if not expected_return_date:
                    raise WorkflowError('请填写正确的预计归还日期。')
            if request_type == WorkflowRequest.RequestType.BORROW and not expected_return_date:
                raise WorkflowError('借用必须填写预计归还日期。')
            if request_type in {
                WorkflowRequest.RequestType.RETURN,
                WorkflowRequest.RequestType.TRANSFER,
            } and (not target_warehouse or not target_location):
                raise WorkflowError('归还或调拨必须选择目标仓库和目标库位。')
            # 退货给供应商必须指明退给谁：这是后续对账与责任追溯的依据。
            if request_type == WorkflowRequest.RequestType.RETURN_TO_VENDOR:
                _supplier_ref = request.POST.get('supplier_ref', '').strip()
                if not _supplier_ref:
                    raise WorkflowError('退货给供应商必须选择供应商。')
                if not Supplier.objects.filter(pk=_supplier_ref, is_active=True).exists():
                    raise WorkflowError('所选供应商不存在或已停用，请重新选择。')
            if target_location and target_warehouse and target_location.warehouse_id != target_warehouse.id:
                raise WorkflowError('目标库位不属于所选目标仓库。')
            if transaction_date_text:
                transaction_date = _query_date(transaction_date_text)
                if not transaction_date:
                    raise WorkflowError('请填写正确的出入库日期。')
            else:
                transaction_date = timezone.localdate()
            if len(asset_ids) != len(selected_assets) or len(stock_item_ids) != len(selected_stock_items):
                raise WorkflowError('部分已选物品不存在，请移除后重新选择。')
            unit_line_assets, primary_unit = _expand_unit_lines(request_type, selected_units)
            if not selected_assets and not selected_stock_items and not unit_line_assets:
                raise WorkflowError('请至少选择一项物品。')
            asset_only_types = {
                WorkflowRequest.RequestType.REPAIR,
                WorkflowRequest.RequestType.DAMAGE,
                WorkflowRequest.RequestType.RETURN_TO_VENDOR,
                WorkflowRequest.RequestType.SCRAP,
            }
            if request_type in asset_only_types and (selected_stock_items or selected_units):
                raise WorkflowError('维修、报损、退货给供应商和报废只能处理单件资产。')
            if request_type in {
                WorkflowRequest.RequestType.ISSUE,
                WorkflowRequest.RequestType.TRANSFER,
            } and selected_units:
                raise WorkflowError('领用和调拨不支持成品设备，请使用借用、售出或归还。')
            _attach_request_candidate_state(selected_assets, selected_stock_items, request.user, quick=True)
            for item in [*selected_assets, *selected_stock_items]:
                if request_type not in item.allowed_request_types.split(','):
                    raise WorkflowError(_candidate_incompatibility_message(item, request_type))
            stock_quantities = {
                str(item.id): _stock_quantity_from_post(request, item.id)
                for item in selected_stock_items
            }
            with transaction.atomic():
                quick_request = WorkflowRequest.objects.create(
                    request_type=request_type, applicant=request.user,
                    department=getattr(getattr(request.user, 'profile', None), 'department', None),
                    reason=reason, recipient_name=recipient_name,
                    # 选了系统内账号时记录外键，便于站内通知与责任追溯；
                    # 外部接收人只留姓名并打标记（2026-12-08，R15-P1-02）。
                    recipient=recipient,
                    is_external_recipient=bool(recipient_name and recipient is None),
                    recipient_company=request.POST.get('recipient_company', '').strip(),
                    recipient_phone=recipient_phone, usage_location=usage_location,
                    customer_ref=customer_ref, project_ref=project_ref, work_order_ref=work_order_ref,
                # 退货给供应商时记录具体供应商；其它类型留空。
                supplier_ref=(
                    _get_by_uuid(Supplier, request.POST.get('supplier_ref'))
                    if request_type == WorkflowRequest.RequestType.RETURN_TO_VENDOR
                    else None
                ),
                    # 与上面一致：日常用途不保留手填的项目/工单编号
                    project_code=request.POST.get('project_code', '').strip() if _is_project_scope else '',
                    work_order_no=request.POST.get('work_order_no', '').strip() if _is_project_scope else '',
                    application_date=transaction_date,
                    expected_return_date=expected_return_date,
                    transaction_date=transaction_date,
                    target_warehouse=target_warehouse,
                    target_location=target_location,
                    is_quick_process=True, contact_source=contact_source,
                    composite_unit=primary_unit,
                )
                WorkflowRequestLine.objects.bulk_create([
                    *[
                        WorkflowRequestLine(request=quick_request, asset=item, quantity=1)
                        for item in selected_assets
                    ],
                    *[
                        WorkflowRequestLine(request=quick_request, asset=item, quantity=1)
                        for item in unit_line_assets
                    ],
                    *[
                        WorkflowRequestLine(
                            request=quick_request,
                            stock_item=item,
                            quantity=stock_quantities[str(item.id)],
                        )
                        for item in selected_stock_items
                    ],
                ])
                # R17-P1-06：同 submit_request，包一层写锁重试。
                retry_database_operation(
                    lambda: quick_process_request(
                        quick_request,
                        request.user,
                        request.POST.get('comment', '').strip(),
                        transaction_date=transaction_date,
                    )
                )
                # 服务层在 select_for_update() 里重新取了一次对象再写 inventory_no，
                # 调用方手里的实例不会自动同步，之前提示会显示「出入库单号：None」。
                quick_request.refresh_from_db(fields=['inventory_no'])
            messages.success(request, f'快速出入库已完成，出入库单号：{quick_request.inventory_no}。')
            return redirect('workflow_detail', request_id=quick_request.id)
        except (ValueError, WorkflowError) as exc:
            messages.error(request, str(exc))
    assets = Asset.objects.none()
    stock_items = StockItem.objects.none()
    units = []
    if query:
        assets = list(Asset.objects.select_related(
            'item_type', 'warehouse', 'location', 'current_holder'
        ).filter(asset_search_query(query)).distinct().order_by('asset_code')[:24])
        stock_items = list(StockItem.objects.select_related(
            'item_type', 'warehouse', 'location'
        ).filter(
            Q(code__icontains=query) | Q(name__icontains=query) | Q(item_type__name__icontains=query)
        ).order_by('name')[:24])
        units = _search_composite_units(query)
    else:
        assets, stock_items = [], []
    _attach_request_candidate_state(
        [*assets, *selected_assets],
        [*stock_items, *selected_stock_items],
        request.user,
        quick=True,
    )
    _attach_unit_candidate_state([*units, *selected_units], request.user, quick=True)
    return render(request, 'quick_inventory_process.html', {
        'query': query, 'assets': assets, 'stock_items': stock_items, 'units': units,
        'selected_assets': selected_assets, 'selected_stock_items': selected_stock_items,
        'selected_units': selected_units,
        'selected_request_type': request.POST.get('request_type') or request.GET.get('request_type') or WorkflowRequest.RequestType.BORROW,
        'default_transaction_date': request.POST.get('transaction_date') or timezone.localdate().isoformat(),
        'default_expected_return_date': request.POST.get('expected_return_date') or timezone.localdate().isoformat(),
        # 仓管可直办全部 9 类（2026-12-01）。
        # 采购入库走采购流程，不在本入口。
        'request_types': operator_process_types(
            WorkflowRequest.RequestType.choices),
        'warehouses': Warehouse.objects.filter(is_active=True).order_by('name'),
        'locations': Location.objects.filter(is_active=True).select_related('warehouse').order_by('warehouse__name', 'code'),
        'customers': Customer.objects.filter(is_active=True).order_by('name'),
        # 退货给供应商需要选供应商；与客户下拉同源模型族，仅用于该类型。
        'suppliers': Supplier.objects.filter(is_active=True).order_by('name'),
        'projects': Project.objects.filter(is_active=True).select_related('customer').order_by('name'),
        'work_orders': WorkOrder.objects.filter(is_active=True).select_related('project').order_by('name'),
        # 与新建申请保持一致的接收人选择：优先从系统内账号选，外部人员才手工填姓名。
        # 排除维护账号，避免把资产「发」给 admin / label_print 这类无人接收的账号。
        'recipient_choices': exclude_system_accounts(
            User.objects.filter(is_active=True)
        ).order_by('first_name', 'username'),
        # 快速出入库的处理原因快捷选项：偏向「补发/更换/临时借出」这类现场场景，
        # 与新建申请的申请类短语区分开。
        'quick_reason_presets': (
            '客户现场紧急更换', '电话确认补发', '现场临时借用',
            '测试验证', '内部调拨', '归还入库',
        ),
        'user_can_use_admin': is_system_administrator(request.user), 'user_is_operator': True,
        'user_is_system_admin': is_system_administrator(request.user),
        'user_role_label': _user_role_label(request.user, True, is_system_administrator(request.user)),
    })
@role_required(
    lambda u: (is_system_administrator(u) or is_warehouse_operator(u)
               or can_view_reports(u)),
    message='当前账号没有经营看板查看权限，如需开通请联系系统管理员。',
)
def business_dashboard(request):
    """经营看板：面向管理者的核心指标。

    权限（2026-12-02 补充）：
      允许：系统管理员 / 仓管 / 有报表权限的人
      拒绝：普通员工（经营数据含金额和部门用量，属管理层信息）

    此前本视图没有任何装饰器，所有登录用户都能访问，
    普通员工能看到全公司库存金额和部门用量排行。


    与 report_dashboard 的区别：
    - report_dashboard 是「操作明细」：按时间/类型/仓库筛选动作
    - 本页是「经营视角」：不看明细，只看趋势和比率

    为什么单独一页：
    甲方打开系统最想知道的是「仓库运转得好不好」。
    把它塞进报表中心会让报表更复杂，单独一页可以做得更聚焦。
    """
    from datetime import timedelta

    from django.db.models import Count, Q
    from django.db.models.functions import TruncMonth

    from apps.inventory.models import Asset
    from apps.workflow.models import InventoryTransaction, WorkflowRequest

    today = timezone.localdate()

    # ── 时间范围（默认近 90 天）──
    period = request.GET.get('period', '90')
    days_map = {'30': 30, '90': 90, '180': 180, '365': 365}
    days = days_map.get(period, 90)
    start_date = today - timedelta(days=days)

    # ── 1. 资产利用率 ──
    # 在用 = 借出 + 领用 + 维修中（这些都在发挥价值或等待恢复）
    total_assets = Asset.objects.count()
    in_use = Asset.objects.filter(
        status__in=[
            Asset.Status.BORROWED,
            Asset.Status.ISSUED,
            Asset.Status.MAINTENANCE,
            Asset.Status.REPAIRING,
            Asset.Status.PENDING_OUT,
        ],
    ).count()
    utilization = round(in_use / total_assets * 100) if total_assets else 0

    # ── 2. 资产周转率 ──
    # 期间「出库类」动作次数 / 资产总数
    # 含义：每件资产在这段时间被用了几次
    OUT_ACTIONS = ['borrow', 'issue', 'transfer', 'sale', 'scrap',
                   'return_to_vendor']
    out_count = InventoryTransaction.objects.filter(
        action__in=OUT_ACTIONS,
        business_date__gte=start_date,
    ).count()
    turnover = round(out_count / total_assets, 1) if total_assets else 0

    # ── 3. 按时归还率 ──
    # 分母：已到应还日期且已完成的借用
    # 分子：实际归还日期 <= 应还日期
    # 用状态近似：done 的归还单视为按时（简化，真实数据应比对日期）
    borrow_due = WorkflowRequest.objects.filter(
        request_type=WorkflowRequest.RequestType.BORROW,
        expected_return_date__gte=start_date,
        expected_return_date__lte=today,
    )
    completed_returns = WorkflowRequest.objects.filter(
        request_type=WorkflowRequest.RequestType.RETURN,
        status=WorkflowRequest.Status.DONE,
        transaction_date__gte=start_date,
    ).count()
    overdue_count = WorkflowRequest.objects.filter(
        request_type=WorkflowRequest.RequestType.BORROW,
        expected_return_date__lt=today,
        status__in=[WorkflowRequest.Status.APPROVED,
                    WorkflowRequest.Status.PENDING],
    ).count()

    due_total = borrow_due.count()
    if due_total:
        on_time_rate = max(0, round(
            (due_total - overdue_count) / due_total * 100))
    else:
        on_time_rate = 100 if not overdue_count else 0

    # ── 4. 呆滞占比 ──
    # 呆滞 = 在库 AND 建档超过 90 天 AND 近 90 天无库存动作。
    #
    # 为什么必须看建档时间（2026-12-02 修正）：
    # 最初只按「无 transaction」判断，结果刚建档的资产没有动作记录，
    # 被全部算作呆滞——实测 7 件在库都是 1 天前建档，呆滞显示 100%，
    # 明显不合理。刚建档的资产还没机会被使用，不该算呆滞。
    stale_cutoff = today - timedelta(days=90)
    stale_created_before = timezone.now() - timedelta(days=90)
    active_ids = InventoryTransaction.objects.filter(
        business_date__gte=stale_cutoff,
        asset__isnull=False,
    ).values_list('asset_id', flat=True).distinct()
    in_stock_qs = Asset.objects.filter(status=Asset.Status.IN_STOCK)
    in_stock_total = in_stock_qs.count()
    # 只把「建档超过 90 天」的在库资产纳入呆滞候选
    idle_candidates = in_stock_qs.filter(created_at__lt=stale_created_before)
    idle_count = idle_candidates.exclude(pk__in=list(active_ids)).count()
    # 分母用「建档超过 90 天的在库资产」，否则比率会被新资产稀释
    idle_base = idle_candidates.count()
    idle_rate = round(idle_count / idle_base * 100) if idle_base else 0

    # ── 4b. 金额维度（2026-12-02 新增）──
    # 甲方关心「库存占多少钱」。
    # 数据源：Asset.purchase_amount（采购金额）。
    # 用 Decimal 避免浮点误差，模板里用 floatformat 格式化。
    from decimal import Decimal

    stock_value = Asset.objects.filter(
        status=Asset.Status.IN_STOCK,
        purchase_amount__isnull=False,
    ).aggregate(total=Sum('purchase_amount'))['total'] or Decimal('0')

    in_use_value = Asset.objects.filter(
        status__in=[
            Asset.Status.BORROWED,
            Asset.Status.ISSUED,
            Asset.Status.MAINTENANCE,
            Asset.Status.REPAIRING,
            Asset.Status.PENDING_OUT,
        ],
        purchase_amount__isnull=False,
    ).aggregate(total=Sum('purchase_amount'))['total'] or Decimal('0')

    # 期间出库的金额。
    #
    # 用 SQL 的 COALESCE 一次算完，不用 Python 循环
    # （循环是 O(n)，事务量大时慢；COALESCE 在数据库内完成）。
    #
    # 为什么需要 COALESCE 兜底：
    # services.py 创建事务时已回填 cost_amount=asset.purchase_amount（5 处都是），
    # 但历史数据和手工造的数据可能为空。兜底取关联资产的采购金额，
    # 避免「有出库记录但价值显示 0」。
    from django.db.models.functions import Coalesce

    period_out_value = (
        InventoryTransaction.objects
        .filter(action__in=OUT_ACTIONS, business_date__gte=start_date)
        .aggregate(
            total=Sum(Coalesce('cost_amount', 'asset__purchase_amount')),
        )['total']
    ) or Decimal('0')

    # 总资产价值（用于算「在用价值占比」）
    total_value = Asset.objects.filter(
        purchase_amount__isnull=False,
    ).aggregate(total=Sum('purchase_amount'))['total'] or Decimal('0')

    # R17-P1-12：金额口径覆盖度。
    #
    # 500 件资产里可能只有十几件有 purchase_amount（历史导入没带采购价），
    # 此时「资产总价值 458198」实际只是这十几件的合计，
    # 不加说明会让人误以为是全部资产价值。
    # 这里统计「有金额的件数 / 总件数」，页面上标注样本范围。
    _total_asset_count = Asset.objects.count()
    _valued_asset_count = Asset.objects.filter(
        purchase_amount__isnull=False,
    ).count()
    _in_stock_count = Asset.objects.filter(status=Asset.Status.IN_STOCK).count()
    _in_stock_valued_count = Asset.objects.filter(
        status=Asset.Status.IN_STOCK,
        purchase_amount__isnull=False,
    ).count()

    # ── 5. 月度趋势（近 6 个月）──
    six_months_ago = today - timedelta(days=180)
    monthly = (InventoryTransaction.objects
               .filter(business_date__gte=six_months_ago)
               .annotate(month=TruncMonth('business_date'))
               .values('month')
               .annotate(
                   total=Count('id'),
                   outbound=Count('id', filter=Q(action__in=OUT_ACTIONS)),
                   inbound=Count('id', filter=Q(
                       action__in=['return', 'purchase_receipt'])),
               )
               .order_by('month'))

    max_monthly = max([row['total'] for row in monthly], default=1) or 1
    monthly_rows = [
        {
            'label': row['month'].strftime('%Y-%m'),
            'total': row['total'],
            'outbound': row['outbound'],
            'inbound': row['inbound'],
            # 百分比宽度，供模板画条（避免内联 style）
            'pct': round(row['total'] / max_monthly * 100),
        }
        for row in monthly
    ]

    # ── 5b. 部门维度（2026-12-02 新增）──
    # 甲方想知道「哪个部门用得多」。
    # 数据源：申请人的 UserProfile.department。
    from apps.accounts.models import Department as _Department

    dept_rows = (WorkflowRequest.objects
                 .filter(
                     request_type__in=[
                         WorkflowRequest.RequestType.BORROW,
                         WorkflowRequest.RequestType.ISSUE,
                     ],
                     application_date__gte=start_date,
                 )
                 .values('applicant__profile__department__name')
                 .annotate(n=Count('id'))
                 .order_by('-n'))
    dept_total = sum(row['n'] for row in dept_rows) or 1
    department_rows = [
        {
            'name': row['applicant__profile__department__name'] or '未分配部门',
            'count': row['n'],
            'pct': round(row['n'] / dept_total * 100),
        }
        for row in dept_rows
    ]

    # ── 6. 人员排行（借得最多的）──
    top_users = (WorkflowRequest.objects
                 .filter(
                     request_type__in=[
                         WorkflowRequest.RequestType.BORROW,
                         WorkflowRequest.RequestType.ISSUE,
                     ],
                     application_date__gte=start_date,
                 )
                 .values(
                     'applicant__first_name',
                     'applicant__username',
                     'applicant__profile__department__name',
                 )
                 .annotate(n=Count('id'))
                 .order_by('-n')[:5])
    top_user_rows = [
        {
            'name': (row['applicant__first_name']
                     or row['applicant__username']),
            'count': row['n'],
            'department': (row['applicant__profile__department__name']
                           or '未分配'),
        }
        for row in top_users
    ]

    # ── 7. 环比对比（2026-12-02 新增）──
    # 与上一个等长周期比：本期的出库次数 vs 上期
    prev_start = start_date - timedelta(days=days)
    prev_end = start_date - timedelta(days=1)

    prev_out_count = InventoryTransaction.objects.filter(
        action__in=OUT_ACTIONS,
        business_date__gte=prev_start,
        business_date__lte=prev_end,
    ).count()

    def _delta(current, previous):
        """返回 (变化百分比, 方向)。

        上期为 0 时不计算百分比（除零），只返回 None。
        方向：'up' / 'down' / 'flat'
        """
        if not previous:
            return None, 'flat' if not current else 'up'
        change = (current - previous) / previous * 100
        direction = 'up' if change > 0 else ('down' if change < 0 else 'flat')
        return round(abs(change)), direction

    out_delta, out_direction = _delta(out_count, prev_out_count)

    # ── 8. 同比（2026-12-02 新增）──
    # 与去年同期对比。环比看短期波动，同比看长期趋势，
    # 两者结合才能判断「是真的在增长，还是季节性波动」。
    def _same_period_last_year(start, end):
        """返回去年同期的 (start, end)。

        2 月 29 日会 ValueError，回退到 2 月 28 日。
        """
        try:
            return (start.replace(year=start.year - 1),
                    end.replace(year=end.year - 1))
        except ValueError:
            return (start.replace(year=start.year - 1, day=28),
                    end.replace(year=end.year - 1, day=28))

    yoy_start, yoy_end = _same_period_last_year(start_date, today)

    last_year_out_count = InventoryTransaction.objects.filter(
        action__in=OUT_ACTIONS,
        business_date__gte=yoy_start,
        business_date__lte=yoy_end,
    ).count()

    yoy_delta, yoy_direction = _delta(out_count, last_year_out_count)

    context = {
        'period': period,
        'period_days': days,
        'prev_out_count': prev_out_count,
        'out_delta': out_delta,
        'out_direction': out_direction,
        # 同比
        'yoy_start': yoy_start,
        'yoy_end': yoy_end,
        'last_year_out_count': last_year_out_count,
        'yoy_delta': yoy_delta,
        'yoy_direction': yoy_direction,
        'start_date': start_date,
        'end_date': today,
        # 指标 1
        'total_assets': total_assets,
        'in_use': in_use,
        'utilization': utilization,
        # 指标 2
        'out_count': out_count,
        'turnover': turnover,
        # 指标 3
        'due_total': due_total,
        'overdue_count': overdue_count,
        'on_time_rate': on_time_rate,
        # 指标 4
        'in_stock_total': in_stock_total,
        'idle_base': idle_base,
        # 金额维度
        'stock_value': stock_value,
        'in_use_value': in_use_value,
        'period_out_value': period_out_value,
        'total_value': total_value,

        # R17-P1-12：金额口径覆盖度说明

        'asset_total_count': _total_asset_count,

        'asset_valued_count': _valued_asset_count,

        'in_stock_count': _in_stock_count,

        'in_stock_valued_count': _in_stock_valued_count,
        'idle_count': idle_count,
        'idle_rate': idle_rate,
        # 指标 5
        'monthly_rows': monthly_rows,
        # 指标 6
        'top_user_rows': top_user_rows,
        'department_rows': department_rows,
        'dept_total': dept_total,
        'user_is_system_admin': is_system_administrator(request.user),
        # 真实判定，不要写死 True（2026-12-02）
        'user_is_operator': is_warehouse_operator(request.user),
        'user_role_label': _user_role_label(
            request.user,
            is_warehouse_operator(request.user),
            is_system_administrator(request.user),
        ),
    }
    return render(request, 'business_dashboard.html', context)




@role_required(
    lambda u: (is_system_administrator(u) or is_warehouse_operator(u)
               or can_view_reports(u)),
    message='当前账号没有经营看板导出权限，如需开通请联系系统管理员。',
)
def business_dashboard_export(request):
    """经营看板 CSV 导出（2026-12-02）。

    甲方需要把经营数据发给老板/存档，PDF 需要额外依赖，
    先提供 CSV（Excel 可直接打开）。
    """
    import csv

    from django.http import HttpResponse

    from apps.inventory.models import Asset
    from apps.workflow.models import InventoryTransaction, WorkflowRequest

    today = timezone.localdate()
    period = request.GET.get('period', '90')
    days_map = {'30': 30, '90': 90, '180': 180, '365': 365}
    days = days_map.get(period, 90)
    start_date = today - timedelta(days=days)

    # R17-P2-18：改用 StringIO 缓冲。
    #
    # 原写法 csv.writer(response) 直接写 HttpResponse，而 response 的
    # charset 是 utf-8-sig，导致 csv.writer 每写一行都被编码一次、
    # 每行前面都带一个 BOM（19 行 19 个）。Excel 打开时首列含不可见字符，
    # VLOOKUP / 筛选会出错。
    # 现在缓冲到 StringIO，最后一次性加一个 BOM 写入响应。
    import io

    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(['经营看板', f'{start_date} 至 {today}', f'共 {days} 天'])
    writer.writerow([])

    # 核心指标
    total_assets = Asset.objects.count()
    in_use = Asset.objects.filter(status__in=[
        Asset.Status.BORROWED, Asset.Status.ISSUED,
        Asset.Status.MAINTENANCE, Asset.Status.REPAIRING,
        Asset.Status.PENDING_OUT,
    ]).count()
    writer.writerow(['指标', '数值'])
    writer.writerow(['资产总数', total_assets])
    writer.writerow(['在用资产', in_use])
    writer.writerow([
        '资产利用率',
        f'{round(in_use / total_assets * 100) if total_assets else 0}%',
    ])

    # 金额
    from decimal import Decimal

    from django.db.models import Sum

    stock_value = Asset.objects.filter(
        status=Asset.Status.IN_STOCK, purchase_amount__isnull=False,
    ).aggregate(s=Sum('purchase_amount'))['s'] or Decimal('0')
    total_value = Asset.objects.filter(
        purchase_amount__isnull=False,
    ).aggregate(s=Sum('purchase_amount'))['s'] or Decimal('0')
    # 财务字段按权限裁剪（R17-P1-05）：
    # 只有 can_view_financials 的账号（管理员/财务组）能看到金额，
    # 其余角色输出「无权限查看」，与采购订单单价列、资产台账 CSV 的口径一致。
    if can_view_financials(request.user):
        writer.writerow(['库存资产价值', f'{stock_value:.2f}'])
        writer.writerow(['资产总价值', f'{total_value:.2f}'])
    else:
        writer.writerow(['库存资产价值', '（无权限查看）'])
        writer.writerow(['资产总价值', '（无权限查看）'])

    # 部门用量
    writer.writerow([])
    writer.writerow(['部门', '申请次数'])
    dept_rows = (WorkflowRequest.objects
                 .filter(
                     request_type__in=[
                         WorkflowRequest.RequestType.BORROW,
                         WorkflowRequest.RequestType.ISSUE,
                     ],
                     application_date__gte=start_date,
                 )
                 .values('applicant__profile__department__name')
                 .annotate(n=Count('id'))
                 .order_by('-n'))
    for row in dept_rows:
        writer.writerow([
            row['applicant__profile__department__name'] or '未分配部门',
            row['n'],
        ])

    # 月度趋势
    writer.writerow([])
    writer.writerow(['月份', '出入库笔数'])
    from django.db.models.functions import TruncMonth

    for row in (InventoryTransaction.objects
                .filter(business_date__gte=today - timedelta(days=180))
                .annotate(m=TruncMonth('business_date'))
                .values('m').annotate(n=Count('id')).order_by('m')):
        writer.writerow([row['m'].strftime('%Y-%m'), row['n']])

    # R17-P2-18：一次性写入，BOM 只加一次
    response = HttpResponse(
        '\ufeff' + buffer.getvalue(),
        content_type='text/csv; charset=utf-8',
    )
    response['Content-Disposition'] = (
        f'attachment; filename="business-dashboard-{today}.csv"')
    return response


@role_required(can_view_reports, message='当前账号没有报表查看权限，如需开通请联系系统管理员。')
def report_dashboard(request):
    today = timezone.localdate()
    period = request.GET.get('period', 'month')
    # 非法 period 回落到默认值（2026-12-01）：时间标签是链接，
    # 用户手改 URL 或旧书签可能带进来无效值，否则页面无激活标签。
    if period not in ('day', 'week', 'month', 'year'):
        period = 'month'
    start_text, end_text = request.GET.get('start_date', ''), request.GET.get('end_date', '')
    default_days = {'day': 0, 'week': 6, 'month': 29, 'year': 364}.get(period, 29)
    try:
        start_date = date.fromisoformat(start_text) if start_text else today - timedelta(days=default_days)
        end_date = date.fromisoformat(end_text) if end_text else today
    except ValueError:
        start_date, end_date = today - timedelta(days=29), today
    if start_date > end_date:
        start_date, end_date = end_date, start_date
    granularity = request.GET.get('granularity', 'auto')
    range_days = (end_date - start_date).days
    if granularity == 'auto':
        granularity = 'day' if range_days <= 62 else 'week' if range_days <= 366 else 'month' if range_days <= 1095 else 'year'
    truncator = {'day': TruncDay, 'week': TruncWeek, 'month': TruncMonth, 'year': TruncYear}.get(granularity, TruncDay)
    transactions = InventoryTransaction.objects.filter(business_date__range=(start_date, end_date)).select_related(
        'asset', 'stock_item', 'source_warehouse', 'target_warehouse'
    ).order_by('created_at')
    action = request.GET.get('action', '')
    warehouse_text = request.GET.get('warehouse', '').strip()
    warehouse_id = _normalized_uuid(warehouse_text)
    project_code = request.GET.get('project_code', '').strip()
    work_order_no = request.GET.get('work_order_no', '').strip()
    if action:
        transactions = transactions.filter(action=action)
    if warehouse_text and not warehouse_id:
        transactions = transactions.none()
    elif warehouse_id:
        transactions = transactions.filter(Q(source_warehouse_id=warehouse_id) | Q(target_warehouse_id=warehouse_id))
    if project_code:
        transactions = transactions.filter(project_code__icontains=project_code)
    if work_order_no:
        transactions = transactions.filter(work_order_no__icontains=work_order_no)
    chart_metric = request.GET.get('metric', 'count')
    show_financials = can_view_financials(request.user)
    if chart_metric == 'cost' and not show_financials:
        chart_metric = 'count'
    chart_rows = transactions.annotate(bucket=truncator('business_date')).values('bucket').annotate(
        count=Count('id'), cost=Sum('cost_amount')
    ).order_by('bucket')
    action_counts = {}
    for transaction in transactions:
        action_counts[transaction.action] = action_counts.get(transaction.action, 0) + 1
    action_labels = dict(WorkflowRequest.RequestType.choices)
    dimension_definitions = [
        ('location_state', '实物位置', Asset.LocationState.choices),
        ('availability_state', '可用性', Asset.AvailabilityState.choices),
        ('quality_state', '质量状态', Asset.QualityState.choices),
        ('disposition_state', '处置状态', Asset.DispositionState.choices),
    ]
    dimension_rows = []
    for field_name, dimension_label, choices in dimension_definitions:
        counts = {
            row[field_name]: row['total']
            for row in Asset.objects.values(field_name).annotate(total=Count('id'))
        }
        dimension_rows.append({
            'label': dimension_label,
            'rows': [
                {'label': label, 'count': counts.get(value, 0)}
                for value, label in choices
            ],
        })
    low_stock_items = _stock_item_availability(
        StockItem.objects.filter(safety_stock__gt=0).select_related('item_type', 'warehouse')
    ).filter(available_count__lte=F('safety_stock')).order_by('available_count', 'name')[:10]
    low_serialized_types = _serialized_type_availability(
        ItemType.objects.filter(is_serialized=True, safety_stock__gt=0)
    ).filter(available_count__lt=F('safety_stock')).order_by('available_count', 'name')[:10]
    current_inventory_cost = 0
    if show_financials:
        current_inventory_cost = sum(
            (asset.purchase_amount or Decimal('0'))
            for asset in Asset.objects.filter(in_warehouse_asset_filter()).only('purchase_amount')
        ) + sum(
            item.quantity * (item.unit_cost or Decimal('0'))
            for item in StockItem.objects.only('quantity', 'unit_cost')
        )
    return render(request, 'report_dashboard.html', {
        'days': range_days + 1,
        # 时间标签切换时要保留其他筛选条件（2026-12-01）
        'report_filter_suffix': _period_suffix(request.GET),
        'start_date': start_date, 'end_date': end_date, 'period': period,
        'granularity': granularity, 'chart_metric': chart_metric,
        'show_financials': show_financials,
        'selected_action': action, 'selected_warehouse': warehouse_id,
        'project_code': project_code, 'work_order_no': work_order_no,
        'warehouses': Warehouse.objects.filter(is_active=True).order_by('name'),
        'action_choices': WorkflowRequest.RequestType.choices,
        'transaction_total': transactions.count(),
        'action_cost_total': transactions.aggregate(total=Sum('cost_amount'))['total'] or 0,
        'current_inventory_cost': current_inventory_cost,
        # 未知 action 兜底为「其他动作」（2026-12-02）。
        # 直接回退原值会让用户看到 out/in 这类内部枚举——
        # 曾因演示数据写入非法值导致报表显示英文。
        'action_rows': [
            {
                'label': action_labels.get(action) or '其他动作',
                'count': count,
            }
            for action, count in sorted(
                action_counts.items(), key=lambda item: item[1], reverse=True)
        ],
        'dimension_rows': dimension_rows,
        'asset_total': max(Asset.objects.count(), 1),
        'chart_data': [{'label': row['bucket'].strftime('%Y-%m-%d' if granularity == 'day' else '%Y-%m'), 'value': float(row['cost'] or 0) if chart_metric == 'cost' else row['count']} for row in chart_rows],
        'low_stock_items': low_stock_items,
        'low_serialized_types': low_serialized_types,
        'low_alert_count': low_stock_items.count() + low_serialized_types.count(),
        'user_can_use_admin': is_system_administrator(request.user),
        'user_is_operator': True,
        'user_is_system_admin': is_system_administrator(request.user),
        'user_role_label': _user_role_label(request.user, True, is_system_administrator(request.user)),
    })


def _stale_inventory_rows(request):
    query = request.GET.get('q', '').strip()
    warehouse_text = request.GET.get('warehouse', '').strip()
    item_type_text = request.GET.get('item_type', '').strip()
    days_text = request.GET.get('days', '90').strip()
    try:
        days = max(1, min(int(days_text), 3650))
    except (TypeError, ValueError):
        days = 90
    cutoff = timezone.localdate() - timedelta(days=days)

    warehouse = _get_by_uuid(Warehouse, warehouse_text)
    item_type = _get_by_uuid(ItemType, item_type_text)
    assets = Asset.objects.filter(status=Asset.Status.IN_STOCK).select_related(
        'item_type', 'warehouse', 'location',
    ).annotate(last_movement=Max('transactions__business_date'))
    stock_items = StockItem.objects.filter(quantity__gt=0).select_related(
        'item_type', 'warehouse', 'location',
    ).annotate(last_movement=Max('transactions__business_date'))
    if warehouse_text and warehouse:
        assets = assets.filter(warehouse=warehouse)
        stock_items = stock_items.filter(warehouse=warehouse)
    elif warehouse_text:
        assets = assets.none()
        stock_items = stock_items.none()
    if item_type_text and item_type:
        assets = assets.filter(item_type=item_type)
        stock_items = stock_items.filter(item_type=item_type)
    elif item_type_text:
        assets = assets.none()
        stock_items = stock_items.none()
    if query:
        assets = assets.filter(
            Q(search_index__icontains=query)
            | Q(item_type__name__icontains=query)
            | Q(warehouse__name__icontains=query)
            | Q(location__name__icontains=query)
        )
        stock_items = stock_items.filter(
            Q(name__icontains=query)
            | Q(code__icontains=query)
            | Q(item_type__name__icontains=query)
            | Q(warehouse__name__icontains=query)
            | Q(location__name__icontains=query)
        )

    rows = []
    for asset in assets:
        last_activity = asset.last_movement or asset.received_date or timezone.localtime(asset.created_at).date()
        if last_activity > cutoff:
            continue
        rows.append({
            'kind': '资产',
            'name': asset.name,
            'code': asset.system_asset_no,
            'item_type': asset.item_type.name,
            'warehouse': asset.warehouse.name if asset.warehouse else '未分配',
            'location': asset.location.code if asset.location else '未分配',
            'quantity': 1,
            'unit': '件',
            'last_activity': last_activity,
            'idle_days': (timezone.localdate() - last_activity).days,
            'cost_value': asset.purchase_amount or Decimal('0'),
            'url': reverse('asset_lifecycle', kwargs={'asset_id': asset.id}),
        })
    for stock_item in stock_items:
        last_activity = stock_item.last_movement or timezone.localtime(stock_item.created_at).date()
        if last_activity > cutoff:
            continue
        rows.append({
            'kind': '耗材配件',
            'name': stock_item.name,
            'code': stock_item.code,
            'item_type': stock_item.item_type.name if stock_item.item_type else '未分类',
            'warehouse': stock_item.warehouse.name if stock_item.warehouse else '未分配',
            'location': stock_item.location.code if stock_item.location else '未分配',
            'quantity': stock_item.quantity,
            'unit': stock_item.unit,
            'last_activity': last_activity,
            'idle_days': (timezone.localdate() - last_activity).days,
            'cost_value': stock_item.quantity * (stock_item.unit_cost or Decimal('0')),
            'url': reverse('warehouse_stock_item_edit', kwargs={'stock_item_id': stock_item.id}),
        })
    rows.sort(key=lambda row: (-row['idle_days'], row['kind'], row['name'], row['code']))
    return rows, days, query, warehouse_text, item_type_text, cutoff


@role_required(can_view_reports, message='当前账号没有报表查看权限，如需开通请联系系统管理员。')
def stale_inventory_report(request):
    if request.GET.get('download') == 'csv':
        return stale_inventory_export(request)
    rows, days, query, warehouse_text, item_type_text, cutoff = _stale_inventory_rows(request)
    page = Paginator(rows, 50).get_page(request.GET.get('page'))
    show_financials = can_view_financials(request.user)
    total_cost = sum((row['cost_value'] for row in rows), Decimal('0')) if show_financials else None
    return render(request, 'stale_inventory_report.html', {
        'can_view_financials': show_financials,
        'rows': page,
        'page_obj': page,
        'page_size': page.paginator.per_page,
        'filter_suffix': _build_filter_suffix(request),
        'row_count': len(rows),
        'total_cost': total_cost,
        'days': days,
        'query': query,
        'selected_warehouse': warehouse_text,
        'selected_item_type': item_type_text,
        'cutoff': cutoff,
        'warehouses': Warehouse.objects.filter(is_active=True).order_by('name'),
        'item_types': ItemType.objects.select_related('category').order_by('name'),
        'user_can_use_admin': is_system_administrator(request.user),
        'user_is_operator': True,
        'user_is_system_admin': is_system_administrator(request.user),
        'user_role_label': _user_role_label(request.user, True, is_system_administrator(request.user)),
    })


@role_required(can_view_reports, message='当前账号没有报表导出权限，如需开通请联系系统管理员。')
def stale_inventory_export(request):
    rows, days, query, warehouse_text, item_type_text, cutoff = _stale_inventory_rows(request)
    response = HttpResponse(content_type='text/csv; charset=utf-8')
    response['Content-Disposition'] = 'attachment; filename="stale-inventory.csv"'
    response.write('\ufeff')
    writer = csv.writer(response)
    show_financials = can_view_financials(request.user)
    header = ['管理方式', '名称', '系统编号/编码', '物品类型', '仓库', '库位', '当前数量', '单位', '最后活动日期', '闲置天数']
    if show_financials:
        header.append('库存成本价值（元）')
    writer.writerow(header)
    for row in rows:
        values = [
            row['kind'], row['name'], row['code'], row['item_type'], row['warehouse'], row['location'],
            row['quantity'], row['unit'], row['last_activity'].isoformat(), row['idle_days'],
        ]
        if show_financials:
            values.append(row['cost_value'])
        writer.writerow(_csv_safe(values))
    return response


@role_required(can_view_reports, message='当前账号没有报表导出权限，如需开通请联系系统管理员。')
def transaction_export(request):
    response = HttpResponse(content_type='text/csv; charset=utf-8')
    response['Content-Disposition'] = 'attachment; filename="inventory-transactions.csv"'
    response.write('\ufeff')
    writer = csv.writer(response)
    # 成本列必须由表头和数据行共用同一个开关。
    # 历史缺陷：表头按权限分支、数据行却无条件写 item.cost_amount，
    # 导致无财务权限的账号虽然看不到「库存成本价值」表头，仍能读到每行成本值，
    # 而且列数错位（成本被下游当成「项目编号」解析）。
    show_financials = can_view_financials(request.user)
    header = ['出入库单号', '关联申请单', '申请日期', '出入库日期', '系统操作时间', '处理类型',
              '物品编码', '物品名称', '数量']
    if show_financials:
        header.append('库存成本价值（元）')
    header += ['项目编号', '工单编号', '资产状态变化', '库存数量变化', '来源仓库', '目标仓库',
               '接收人', '接收单位', '执行人', '处理说明']
    writer.writerow(header)
    transactions = InventoryTransaction.objects.select_related('request', 'asset', 'stock_item', 'source_warehouse', 'target_warehouse', 'actor').order_by('-created_at')
    query = request.GET.get('q', '').strip()
    if query:
        transactions = transactions.filter(
            Q(request__inventory_no__icontains=query)
            | Q(request__request_no__icontains=query)
            | Q(asset__search_index__icontains=query)
            | Q(stock_item__name__icontains=query)
            | Q(stock_item__code__icontains=query)
            | Q(holder_name__icontains=query)
            | Q(holder_company__icontains=query)
            | Q(project_code__icontains=query)
            | Q(work_order_no__icontains=query)
            | Q(comment__icontains=query)
        )
    start_text = request.GET.get('transaction_start') or request.GET.get('start_date', '')
    end_text = request.GET.get('transaction_end') or request.GET.get('end_date', '')
    try:
        if start_text: transactions = transactions.filter(business_date__gte=date.fromisoformat(start_text))
        if end_text: transactions = transactions.filter(business_date__lte=date.fromisoformat(end_text))
    except ValueError:
        pass
    if request.GET.get('action'): transactions = transactions.filter(action=request.GET['action'])
    warehouse_text = request.GET.get('warehouse', '').strip()
    warehouse_id = _normalized_uuid(warehouse_text)
    if warehouse_text and not warehouse_id:
        transactions = transactions.none()
    elif warehouse_id:
        transactions = transactions.filter(Q(source_warehouse_id=warehouse_id) | Q(target_warehouse_id=warehouse_id))
    if request.GET.get('project_code'): transactions = transactions.filter(project_code__icontains=request.GET['project_code'])
    if request.GET.get('work_order_no'): transactions = transactions.filter(work_order_no__icontains=request.GET['work_order_no'])
    action_labels = dict(WorkflowRequest.RequestType.choices)
    for item in transactions.iterator():
        # 物品编码/名称：资产和耗材都可能为空（2026-12-04 修复）
        #
        # 原实现：
        #   item.asset.asset_code if item.asset else item.stock_item.code
        # 假设「不是资产就一定是耗材」，但 InventoryTransaction 允许两者都为
        # None（例如资产已被硬删除、或历史脏数据），此时 item.stock_item
        # 也是 None，直接取 .code 抛 AttributeError，整个导出 500。
        if item.asset:
            item_code, item_name = item.asset.asset_code, item.asset.name
        elif item.stock_item:
            item_code, item_name = item.stock_item.code, item.stock_item.name
        else:
            item_code, item_name = '', ''
        values = [
            item.request.inventory_no or '', item.request.request_no, item.request.application_date.isoformat(), item.business_date.isoformat(),
            timezone.localtime(item.created_at).strftime('%Y-%m-%d %H:%M:%S'),
            action_labels.get(item.action, item.action), item_code,
            item_name, item.quantity,
        ]
        if show_financials:
            values.append(item.cost_amount or '')
        values += [
            item.project_code, item.work_order_no,
            f'{item.asset_status_before} -> {item.asset_status_after}' if item.asset else '',
            f'{item.stock_quantity_before} -> {item.stock_quantity_after}' if item.stock_item else '',
            item.source_warehouse.name if item.source_warehouse else '', item.target_warehouse.name if item.target_warehouse else '',
            item.holder_name, item.holder_company, item.actor.username if item.actor else '', item.comment,
        ]
        writer.writerow(_csv_safe(values))
    return response


@login_required
def request_create(request, request_id=None):
    # 员工自助可提交的类型（2026-12-03 修正）
    #
    # 与 common/permissions.py 的 EMPLOYEE_REQUEST_TYPES 必须保持一致：
    #   borrow 借用 / return 归还 / issue 领用 / repair 维修 / damage 报损
    #
    # 之前的 bug：这里少了 DAMAGE，但模板渲染了「报损」，
    # 用户点报损后报「请选择有效的申请类型」，前后端不一致。
    # R20-P1-03：允许的类型与服务层 can_request_type 共用同一判定，
    # 避免 Web 与 API 两套规则漂移。普通员工 5 类；只读角色 0 类；
    # 具备执行权限的账号 9 类。
    allowed_types = {
        value for value in OPERATOR_PROCESS_TYPES
        if can_request_type(request.user, value)
    }
    if not allowed_types:
        messages.error(request, '当前账号为只读角色，不能发起申请。如需办理业务请联系仓库管理员。')
        return redirect('request_list')
    draft = None
    if request_id:
        draft = WorkflowRequest.objects.filter(
            pk=request_id,
            applicant=request.user,
            status=WorkflowRequest.Status.DRAFT,
            is_quick_process=False,
        ).first()
        if not draft:
            raise Http404('未找到可编辑的申请草稿。')
    selected_template = None
    if request.GET.get('template'):
        selected_template = WorkflowRequestTemplate.objects.filter(
            pk=request.GET.get('template'),
            owner=request.user,
        ).first()
    query = request.GET.get('q', request.POST.get('item_query', '')).strip()
    availability = request.GET.get('availability', request.POST.get('availability', '')).strip()
    asset_ids, stock_item_ids, unit_ids, selected_assets, selected_stock_items, selected_units = _load_selected_items(request)
    if request.method == 'GET' and draft and not asset_ids and not stock_item_ids:
        selected_assets = list(Asset.objects.select_related(
            'item_type', 'warehouse', 'location', 'current_holder'
        ).filter(workflowrequestline__request=draft).order_by('asset_code'))
        selected_stock_items = list(StockItem.objects.select_related(
            'item_type', 'warehouse', 'location'
        ).filter(workflowrequestline__request=draft).order_by('name'))
        line_quantity_map = {
            str(line.stock_item_id): line.quantity
            for line in draft.lines.filter(stock_item__isnull=False)
        }
        for item in selected_stock_items:
            item.selected_quantity = line_quantity_map.get(str(item.id), 1)
        asset_ids = [str(item.id) for item in selected_assets]
        stock_item_ids = [str(item.id) for item in selected_stock_items]
    if request.method == 'POST':
        action = request.POST.get('action', 'submit')
        offline_sync = request.headers.get('X-Offline-Sync') == '1' or request.POST.get('offline_sync') == '1'
        request_type = request.POST.get('request_type', '')
        reason = request.POST.get('reason', '').strip()
        recipient_name = request.POST.get('recipient_name', '').strip()
        is_external_recipient = request.POST.get('is_external_recipient') == '1'
        # ── 接收人简化为「申请人本人」（2026-11-19 与用户确认）──────────
        # 员工自助申请只允许给自己提，接收人恒为申请人。
        # 原因：原来的「代他人申请」引入了三处不一致——
        #   1) 出库时 current_holder 记的是 applicant（services.py:767），
        #      接收人填 B 结果资产登记在 A 名下；
        #   2) 外部接收人的判定依赖 is_quick_process，普通申请填了外部姓名也走不进去；
        #   3) 申请列表只按 applicant 过滤，接收人 B 看不到别人替他提的单。
        # 转手场景改为「库管先归还再借出」，不再需要代申请。
        # 需要指定实际使用人时统一走快速出入库（库管有该权限）。
        recipient_user = request.user
        recipient_name = request.user.get_full_name().strip() or request.user.get_username()
        is_external_recipient = False
        recipient_company = ''
        # 电话优先取账号资料（UserProfile.phone）；账号没登记时允许沿用表单里填的值，
        # 这样老表单、离线队列和 API 调用仍然可用。注意 phone 在 UserProfile 上而不是 User 上。
        _profile = getattr(request.user, 'profile', None)
        recipient_phone = (
            (getattr(_profile, 'phone', '') or '').strip()
            or request.POST.get('recipient_phone', '').strip()
        )
        # 归还单不记录接收人（资产是回到仓库，不是交给某人），下方赋值处同样会清空。
        if request_type == WorkflowRequest.RequestType.RETURN:
            recipient_user = None
            recipient_name = ''
        usage_location = request.POST.get('usage_location', '').strip()
        application_date_text = request.POST.get('application_date', '').strip()
        expected_return_text = request.POST.get('expected_return_date', '').strip()
        # 审批人校验（2026-12-01）：改为调用 can_approve_workflow，
        # 与候选列表用同一判定，避免"能选到但没权限"的不一致。
        # 原先按组名硬匹配，把 warehouse_staff（历史遗留全权限组）
        # 当成了审批权限，导致无审批职责的人出现在候选里。
        designated_approver = None
        _approver_pk = request.POST.get('designated_approver') or None
        if _approver_pk:
            _candidate = User.objects.filter(pk=_approver_pk, is_active=True).first()
            if _candidate and is_approver_candidate(_candidate):
                designated_approver = _candidate
        customer_ref = _get_by_uuid(Customer, request.POST.get('customer_ref'))
        project_ref = _get_by_uuid(Project, request.POST.get('project_ref'))
        work_order_ref = _get_by_uuid(WorkOrder, request.POST.get('work_order_ref'))
        # 用途为「日常」时，前端会把项目相关字段禁用，浏览器不提交这些值。
        # 这里再兜一层：即使有人手工构造请求，也不让日常单挂上项目/工单/客户，
        # 否则报表按项目统计时会把普通借用算进项目。
        # 注意：归还/报修页面上不显示用途开关，此时 POST 里没有 usage_scope，
        # 默认按 'daily' 处理——这正是这两类单据应有的语义。
        if request.POST.get('usage_scope', 'daily') != 'project':
            customer_ref = None
            project_ref = None
            work_order_ref = None
        try:
            if action not in {'submit', 'save_draft', 'save_template'}:
                raise WorkflowError('不支持的申请操作。')
            if request.POST.get('designated_approver') and not designated_approver:
                raise WorkflowError('指定审批人不存在或没有仓库审批权限，请重新选择。')
            if request_type not in allowed_types:
                # 报错信息带上实际收到的值，便于排查前后端不一致
                _type_label = dict(
                    WorkflowRequest.RequestType.choices
                ).get(request_type, request_type or '(空)')
                raise WorkflowError(
                    f'当前账号不能提交「{_type_label}」类型的申请。'
                    '普通员工可提交借用、归还、领用、维修、报损。'
                    '如需办理其他类型，请联系仓库管理员。'
                )
            if application_date_text:
                application_date = _query_date(application_date_text)
                if not application_date:
                    raise WorkflowError('请填写正确的申请日期。')
            else:
                application_date = timezone.localdate()
            expected_return_date = None
            if expected_return_text:
                expected_return_date = date.fromisoformat(expected_return_text)
            if len(asset_ids) != len(selected_assets) or len(stock_item_ids) != len(selected_stock_items):
                raise WorkflowError('部分已选物品不存在，请移除后重新选择。')
            if request_type in {
                WorkflowRequest.RequestType.BORROW,
                WorkflowRequest.RequestType.ISSUE,
            } and action == 'submit' and not recipient_user and not recipient_name:
                # 允许直接填写姓名（视为非系统用户），但提交时二者至少要有其一。
                raise WorkflowError('请填写实际使用人或接收人。')
            _attach_request_candidate_state(selected_assets, selected_stock_items, request.user)
            stock_quantities = {
                str(item.id): _stock_quantity_from_post(request, item.id)
                for item in selected_stock_items
            }

            if action == 'save_template':
                template_name = request.POST.get('template_name', '').strip()
                if not template_name:
                    raise WorkflowError('请填写模板名称。')
                borrow_days = 7
                if expected_return_date:
                    borrow_days = max((expected_return_date - application_date).days, 1)
                template, _ = WorkflowRequestTemplate.objects.update_or_create(
                    owner=request.user,
                    name=template_name,
                    defaults={
                        'request_type': request_type,
                        'recipient_name': recipient_name,
                        'recipient_company': recipient_company,
                        'recipient_phone': recipient_phone,
                        'usage_location': usage_location,
                        'customer_ref': customer_ref,
                        'project_ref': project_ref,
                        'work_order_ref': work_order_ref,
                        'project_code': request.POST.get('project_code', '').strip(),
                        'work_order_no': request.POST.get('work_order_no', '').strip(),
                        'reason': reason,
                        'default_borrow_days': borrow_days,
                        'designated_approver': designated_approver,
                    },
                )
                messages.success(request, f'常用模板“{template.name}”已保存，物品清单不会写入模板。')
                return redirect(f'{reverse("request_create")}?template={template.id}')

            # submit 与 save_draft 都会用到成品展开结果（草稿也要持久化选中的成品行），
            # 统一在分支外计算，避免仅 submit 时定义导致 save_draft 引用未绑定变量。
            unit_line_assets, primary_unit = _expand_unit_lines(request_type, selected_units)

            if action == 'submit':
                if not reason:
                    raise WorkflowError('请填写申请原因。')
                if request_type in {
                    WorkflowRequest.RequestType.BORROW,
                    WorkflowRequest.RequestType.ISSUE,
                }:
                    if not recipient_name:
                        raise WorkflowError('请填写实际使用人或接收人。')
                    # 接收人恒为申请人本人后，联系电话优先取账号资料；
                    # 账号没登记时页面会提示去补，也允许表单临时带上（兼容旧调用）。
                    if not recipient_phone:
                        raise WorkflowError(
                            '缺少联系电话。请先在「账号资料」登记手机号，或通过快速出入库办理。'
                        )
                    if not usage_location:
                        raise WorkflowError('请填写使用地点。')
                if request_type == WorkflowRequest.RequestType.BORROW and not expected_return_date:
                    raise WorkflowError('借用申请请填写预计归还日期。')
                if request_type == WorkflowRequest.RequestType.ISSUE and selected_units:
                    raise WorkflowError('领用不支持成品设备，请使用借用或售出。')
                if not selected_assets and not selected_stock_items and not unit_line_assets:
                    raise WorkflowError('请至少选择一项物品。')
                # 归属校验前置（2026-12-01）。必须在状态校验之前：
                # 「这不是你的东西」比「当前状态不可用」更接近根因，
                # 先报归属错误，用户才知道该找谁。
                if requires_holder(request_type):
                    _type_label = dict(WorkflowRequest.RequestType.choices).get(
                        request_type, '该操作')
                    for _asset in selected_assets:
                        if _asset.current_holder_id != request.user.pk:
                            raise WorkflowError(
                                holder_violation_message(
                                    _asset.name, request_type, _type_label))
                for item in [*selected_assets, *selected_stock_items]:
                    if request_type not in item.allowed_request_types.split(','):
                        raise WorkflowError(_candidate_incompatibility_message(item, request_type))
                for stock_item in selected_stock_items:
                    quantity = stock_quantities[str(stock_item.id)]
                    if request_type in {
                        WorkflowRequest.RequestType.BORROW,
                        WorkflowRequest.RequestType.ISSUE,
                    } and stock_item.available_quantity < quantity:
                        raise WorkflowError(f'{stock_item.name} 当前可申请数量不足。')
                    if request_type == WorkflowRequest.RequestType.RETURN and stock_item.held_quantity < quantity:
                        raise WorkflowError(f'{stock_item.name} 的本人可归还数量不足。')

            with transaction.atomic():
                workflow_request = draft or WorkflowRequest(applicant=request.user)
                workflow_request.request_type = request_type
                workflow_request.department = getattr(getattr(request.user, 'profile', None), 'department', None)
                workflow_request.reason = reason
                workflow_request.designated_approver = designated_approver
                workflow_request.recipient_name = recipient_name if request_type != WorkflowRequest.RequestType.RETURN else ''
                workflow_request.recipient = recipient_user if request_type != WorkflowRequest.RequestType.RETURN else None
                workflow_request.is_external_recipient = bool(
                    is_external_recipient
                    and request_type != WorkflowRequest.RequestType.RETURN
                    and recipient_name
                )
                workflow_request.recipient_company = recipient_company if request_type != WorkflowRequest.RequestType.RETURN else ''
                workflow_request.recipient_phone = recipient_phone if request_type != WorkflowRequest.RequestType.RETURN else ''
                workflow_request.usage_location = usage_location if request_type != WorkflowRequest.RequestType.RETURN else ''
                workflow_request.customer_ref = customer_ref
                workflow_request.project_ref = project_ref
                workflow_request.work_order_ref = work_order_ref
                # 与上面 customer/project/work_order 一致：日常用途不保留手填的项目/工单编号
                _is_project_scope = request.POST.get('usage_scope', 'daily') == 'project'
                workflow_request.project_code = request.POST.get('project_code', '').strip() if _is_project_scope else ''
                workflow_request.work_order_no = request.POST.get('work_order_no', '').strip() if _is_project_scope else ''
                workflow_request.application_date = application_date
                workflow_request.expected_return_date = expected_return_date if request_type == WorkflowRequest.RequestType.BORROW else None
                workflow_request.status = WorkflowRequest.Status.DRAFT
                workflow_request.composite_unit = primary_unit if action == 'submit' else None
                workflow_request.save()
                workflow_request.lines.all().delete()
                WorkflowRequestLine.objects.bulk_create([
                    *[
                        WorkflowRequestLine(request=workflow_request, asset=item, quantity=1)
                        for item in selected_assets
                    ],
                    *[
                        WorkflowRequestLine(request=workflow_request, asset=item, quantity=1)
                        for item in unit_line_assets
                    ],
                    *[
                        WorkflowRequestLine(
                            request=workflow_request,
                            stock_item=item,
                            quantity=stock_quantities[str(item.id)],
                        )
                        for item in selected_stock_items
                    ],
                ])
                if action == 'submit':
                    # R17-P1-06：并发/双击提交时 build_daily_code 的
                    # select_for_update 会撞 SQLite 写锁，直接 500
                    # 「database is locked」。这里与审批/执行路径保持一致，
                    # 用 retry_database_operation 包一层短路重试。
                    retry_database_operation(
                        lambda: submit_request(workflow_request, request.user)
                    )
            if action == 'save_draft':
                if offline_sync:
                    return JsonResponse({'ok': True, 'message': '申请草稿已保存。', 'request_id': str(workflow_request.id)})
                messages.success(request, '申请草稿已保存，可稍后继续编辑。')
                return redirect('request_edit', request_id=workflow_request.id)
            messages.success(request, '申请已提交，物品已预占并等待仓库审核。')
            return redirect('request_list')
        except (ValueError, WorkflowError) as exc:
            if offline_sync:
                return JsonResponse({'ok': False, 'message': str(exc)}, status=400)
            messages.error(request, str(exc))

    assets, stock_items, units = [], [], []
    # 2026-12-09：「我的借用 → 发起归还」进入待选模式。
    #
    # 用户反馈：右上角「发起归还」原先把全部借用物品直接塞进「已选物品」，
    # 用户并不想全还 —— 应该像搜索一样，先列在左侧「选择物品」待选区，
    # 让用户自己挑。
    #
    # 实现：URL 带 prefill=my_loans 时，跳过关键词搜索，
    # 直接把「我名下未归还的资产 + 耗材」作为候选列表放进待选区。
    _prefill_loans = request.GET.get('prefill') == 'my_loans'
    if _prefill_loans and not query:
        # 我名下的未归还单件资产（借用中）
        assets = list(
            Asset.objects.select_related(
                'item_type', 'warehouse', 'location', 'current_holder',
            ).filter(
                current_holder=request.user,
                status=Asset.Status.BORROWED,
            ).order_by('asset_code')[:100]
        )
        # 我名下未归还的耗材（StockItemLoan 未结清）
        _loan_stock_ids = list(
            StockItemLoan.objects.filter(
                borrower=request.user,
                status=StockItemLoan.Status.ACTIVE,
                outstanding_quantity__gt=0,
            ).values_list('stock_item_id', flat=True)
        )
        stock_items = list(
            StockItem.objects.select_related(
                'item_type', 'warehouse', 'location',
            ).filter(pk__in=_loan_stock_ids).order_by('name')[:100]
        )
    elif query:
        _asset_qs = Asset.objects.select_related(
            'item_type', 'warehouse', 'location', 'current_holder'
        ).filter(asset_search_query(query)).distinct()
        # 归属绑定（2026-12-01）：归还/报损/维修只列自己名下的物品。
        # 员工不该看到别人名下的资产，从源头减少误操作。
        # 注意：此处是 GET 分支，request_type 尚未由 POST 赋值，
        # 需从查询参数取当前选择的类型。
        _current_type = (
            request.POST.get('request_type')
            or request.GET.get('request_type')
            or WorkflowRequest.RequestType.BORROW
        )
        if _current_type in HOLDER_BOUND_TYPES:
            _asset_qs = _asset_qs.filter(current_holder=request.user)
        assets = list(_asset_qs.order_by('asset_code')[:24])
        stock_items = list(StockItem.objects.select_related(
            'item_type', 'warehouse', 'location'
        ).filter(
            Q(code__iexact=query) | Q(code__icontains=query) | Q(name__icontains=query) | Q(item_type__name__icontains=query)
        ).order_by('name')[:24])
        units = _search_composite_units(query)
    _attach_request_candidate_state(
        [*assets, *selected_assets],
        [*stock_items, *selected_stock_items],
        request.user,
    )
    _attach_unit_candidate_state([*units, *selected_units], request.user)
    if availability == 'available':
        assets = [item for item in assets if item.allowed_request_types]
        stock_items = [item for item in stock_items if item.allowed_request_types]
        units = [item for item in units if item.allowed_request_types]
    initial_source = selected_template or draft
    initial_application_date = timezone.localdate()
    initial_expected_return_date = timezone.localdate()
    if selected_template:
        initial_expected_return_date = initial_application_date + timedelta(days=selected_template.default_borrow_days)
    elif draft:
        initial_application_date = draft.application_date
        initial_expected_return_date = draft.expected_return_date or timezone.localdate()
    form_values = {
        # 用途开关：只要挂了项目/工单/客户任一，就默认展开「项目/客户」，
        # 否则默认「日常」，避免普通借用手续填一堆项目字段。
        'usage_scope': (
            'project'
            if getattr(initial_source, 'project_ref_id', None)
            or getattr(initial_source, 'work_order_ref_id', None)
            or getattr(initial_source, 'customer_ref_id', None)
            else 'daily'
        ),
        # 默认把当前登录账号作为接收人，但只填外键；姓名由模型/视图从账号派生，
        # 避免把拼音账号当成人名写进 recipient_name。
        'recipient_id': str(getattr(initial_source, 'recipient_id', '') or request.user.pk),
        'is_external_recipient': bool(getattr(initial_source, 'is_external_recipient', False)),
        'recipient_name': getattr(initial_source, 'recipient_name', ''),
        'recipient_company': getattr(initial_source, 'recipient_company', '') or getattr(
            getattr(getattr(request.user, 'profile', None), 'department', None), 'name', ''
        ),
        'recipient_phone': getattr(initial_source, 'recipient_phone', ''),
        'usage_location': getattr(initial_source, 'usage_location', ''),
        'project_code': getattr(initial_source, 'project_code', ''),
        'work_order_no': getattr(initial_source, 'work_order_no', ''),
        'customer_ref': str(getattr(initial_source, 'customer_ref_id', '') or ''),
        'project_ref': str(getattr(initial_source, 'project_ref_id', '') or ''),
        'work_order_ref': str(getattr(initial_source, 'work_order_ref_id', '') or ''),
        'reason': getattr(initial_source, 'reason', ''),
        'designated_approver': str(getattr(initial_source, 'designated_approver_id', '') or ''),
    }
    if request.method == 'POST':
        for field in form_values:
            form_values[field] = request.POST.get(field, '')
    selected_request_type = (
        request.POST.get('request_type')
        or request.GET.get('request_type')
        or getattr(initial_source, 'request_type', '')
        or WorkflowRequest.RequestType.BORROW
    )
    if selected_request_type not in allowed_types:
        selected_request_type = sorted(allowed_types)[0]
    return render(request, 'request_create.html', {
        'assets': assets,
        'stock_items': stock_items,
        'units': units,
        'query': query,
        # 2026-12-09：prefill=my_loans 模式。
        # 模板据此在无关键词时也渲染候选列表（我的借用物品），
        # 并显示「从我的借用中选择要归还的物品」提示。
        'prefill_loans': _prefill_loans,
        'availability': availability,
        'selected_assets': selected_assets,
        'selected_stock_items': selected_stock_items,
        'selected_units': selected_units,
        'selected_request_type': selected_request_type,
        'default_application_date': request.POST.get('application_date') or initial_application_date.isoformat(),
        'default_expected_return_date': request.POST.get('expected_return_date') or initial_expected_return_date.isoformat(),
        # 类型按角色过滤（2026-12-01）。
        # 普通员工只能申请 5 类（借用/归还/领用/维修/报损）；
        # 仓管从本入口进入时可用全部 9 类。
        # 调拨不对员工开放：员工不应知道仓库/库位等存储信息。
        # 规则见 apps.common.permissions.EMPLOYEE_REQUEST_TYPES。
        'request_types': [
            (value, label) for value, label in WorkflowRequest.RequestType.choices
            if value in OPERATOR_PROCESS_TYPES and can_request_type(request.user, value)
        ],
    # 表单字段由 apps.common.form_schema 统一提供（2026-12-01）。
    # 两个入口共用同一份定义，避免字段与必填规则漂移。
        # 是否显示「处置类」按钮（调拨/出售/退供应商/报废）
        # 与服务层 can_request_type 同源：有执行权限或管理员才显示。
        'can_use_disposal_types': can_request_type(
            request.user, WorkflowRequest.RequestType.TRANSFER,
        ),
    **form_context(selected_request_type, 'request'),
        # 审批人候选只列真正具备审批权限的账号，并排除申请人自己：
        # 自己审批自己等于审批环节失效，除非系统里没有其他审批人（下方单独处理）。
        # 审批人候选只列真正具备审批权限的账号，并排除申请人自己与系统维护账号。
        # 自己审批自己等于审批环节失效（除非系统里没有其他审批人，下方单独处理）；
        # admin / label_print 这类维护账号绝不能出现在业务下拉里——既泄露账号存在，
        # 又可能让申请落到没人处理的地方。
        'approver_choices': [u for u in exclude_system_accounts(User.objects.filter(is_active=True).order_by('first_name', 'username')) if is_approver_candidate(u)],
        # R20-P2-01：审批人候选与「是否还有其他审批人」都走同一权限谓词，
        # 角色组（warehouse_role_approver）也计入，避免只剩角色组审批人时误判。
        'has_other_approver': any(
            u.pk != request.user.pk
            for u in exclude_system_accounts(User.objects.filter(is_active=True))
            if is_approver_candidate(u)
        ),
        'recipient_choices': exclude_system_accounts(
            User.objects.filter(is_active=True)
        ).order_by('first_name', 'username'),
        'customers': Customer.objects.filter(is_active=True).order_by('name'),
        'projects': Project.objects.filter(is_active=True).select_related('customer').order_by('name'),
        'work_orders': WorkOrder.objects.filter(is_active=True).select_related('project').order_by('name'),
        'draft': draft,
        # 申请原因的快捷选项：覆盖现场最常见的几种，减少重复手打。
        'reason_presets': (
            '现场故障排查', '项目交付', '测试验证',
            '日常借用', '客户演示', '内部培训',
        ),
        'form_values': form_values,
        'request_templates': WorkflowRequestTemplate.objects.filter(owner=request.user).order_by('name'),
        'selected_template': selected_template,
        'user_can_use_admin': is_system_administrator(request.user),
        'user_is_operator': is_warehouse_operator(request.user),
        'user_is_system_admin': is_system_administrator(request.user),
        'user_role_label': _user_role_label(
            request.user,
            is_warehouse_operator(request.user),
            is_system_administrator(request.user),
        ),
    })


@login_required
def request_template_delete(request, template_id):
    if request.method != 'POST':
        raise Http404()
    template = WorkflowRequestTemplate.objects.filter(pk=template_id, owner=request.user).first()
    if not template:
        raise Http404('未找到申请模板。')
    name = template.name
    template.delete()
    messages.success(request, f'常用模板“{name}”已删除。')
    return redirect('request_create')


@login_required
def request_candidate_scan(request):
    value = normalize_scan_value(request.GET.get('value', ''))
    request_type = request.GET.get('request_type', WorkflowRequest.RequestType.BORROW)
    # 扫码是申请页的常规操作，所有登录用户都要能用；但它也是枚举台账的
    # 入口，所以按人和 IP 双重限流，避免被批量刷。
    allowed, wait_seconds = consume_scan_quota(
        username=request.user.get_username(),
        client_ip=client_ip_from_request(request),
    )
    if not allowed:
        response = JsonResponse({
            'ok': False,
            'message': f'扫码查询过于频繁，请 {wait_seconds} 秒后再试。',
        }, status=429)
        response['Retry-After'] = str(wait_seconds)
        return response
    quick = request.GET.get('quick') == '1' and can_execute_inventory(request.user)
    if not value:
        return JsonResponse({'ok': False, 'message': '请输入扫码内容。'}, status=400)
    assets = list(Asset.objects.select_related(
        'item_type', 'warehouse', 'location', 'current_holder'
    ).filter(
        Q(system_asset_no__iexact=value)
        | Q(asset_code__iexact=value)
        | Q(serial_number__iexact=value)
        | Q(manufacturer_barcode__iexact=value)
        | Q(qr_value__iexact=value)
    )[:2])
    stock_items = list(StockItem.objects.select_related(
        'item_type', 'warehouse', 'location'
    ).filter(code__iexact=value)[:2])
    if len(assets) + len(stock_items) == 0:
        return JsonResponse({'ok': False, 'message': f'未找到编码“{value}”对应的物品。'}, status=404)
    if len(assets) + len(stock_items) > 1:
        return JsonResponse({'ok': False, 'message': '该编码匹配多个物品，请使用搜索列表确认。'}, status=409)
    _attach_request_candidate_state(assets, stock_items, request.user, quick=quick)
    # 是否可见完整台账字段（厂家、库位、保管人等）取决于是否具备查看资产权限。
    # 普通申请人只需要知道「这是什么、能不能申请」，给最小信息集即可。
    can_view_detail = request.user.has_perm('inventory.view_asset')
    if assets:
        asset = assets[0]
        payload = {
            'kind': 'asset', 'id': str(asset.id), 'name': asset.name,
            'code': asset.system_asset_no, 'system_asset_no': asset.system_asset_no,
            'asset_code': asset.asset_code, 'unit': '件',
            'meta': f'{asset.item_type.name} · {asset.request_status_label}',
            'status': asset.status,
            'status_label': asset.request_status_label,
            'allowed_types': asset.allowed_request_types,
        }
        if not can_view_detail:
            # 不具备查看权限时，不暴露系统编号与原始状态机字段，避免枚举台账。
            payload.pop('system_asset_no', None)
            payload.pop('status', None)
            payload.pop('code', None)
            payload['code'] = asset.asset_code or ''
            payload['meta'] = asset.request_status_label
    else:
        stock_item = stock_items[0]
        payload = {
            'kind': 'stock', 'id': str(stock_item.id), 'name': stock_item.name,
            'code': stock_item.code, 'unit': stock_item.unit,
            'meta': f'{stock_item.item_type.name if stock_item.item_type else "未分类"} · 可申请 {stock_item.available_quantity} {stock_item.unit}',
            'status': 'available' if stock_item.available_quantity else 'unavailable',
            'status_label': stock_item.request_status_label,
            'allowed_types': stock_item.allowed_request_types,
        }
    if request_type not in payload['allowed_types'].split(','):
        item = assets[0] if assets else stock_items[0]
        return JsonResponse({
            'ok': False,
            'eligible': False,
            'message': _candidate_incompatibility_message(item, request_type),
            'item': payload,
        }, status=409)
    return JsonResponse({'ok': True, 'eligible': True, 'item': payload})


@login_required
def my_loans(request):
    today = timezone.localdate()
    assets = list(Asset.objects.select_related('item_type', 'warehouse', 'location').filter(
        current_holder=request.user,
        status=Asset.Status.BORROWED,
    ).order_by('name', 'asset_code'))
    for asset in assets:
        # 单据可能不是本人提的：库管代借时 applicant 是库管、recipient 才是本人。
        # 早期这里硬性要求 request__applicant=request.user，导致代借的设备虽然
        # current_holder 指向本人，也找不到对应单据（还期、审批状态全看不到）。
        # 现在同时接受「本人申请」与「本人是接收人」两种来源。
        line = WorkflowRequestLine.objects.select_related('request').filter(
            asset=asset,
            request__request_type=WorkflowRequest.RequestType.BORROW,
            request__status=WorkflowRequest.Status.DONE,
        ).filter(
            Q(request__applicant=request.user) | Q(request__recipient=request.user)
        ).order_by('-request__transaction_date', '-created_at').first()
        asset.loan_request = line.request if line else None
        asset.loan_due_date = line.request.expected_return_date if line else None
        asset.loan_is_overdue = bool(asset.loan_due_date and asset.loan_due_date < today)
    stock_loans = StockItemLoan.objects.select_related(
        'stock_item', 'source_line__request'
    ).filter(
        borrower=request.user,
        status=StockItemLoan.Status.ACTIVE,
        outstanding_quantity__gt=0,
    ).order_by('expected_return_date', 'stock_item__name')
    source_request_ids = {
        asset.loan_request.id for asset in assets if asset.loan_request
    } | {
        loan.source_line.request_id for loan in stock_loans
    }
    latest_extensions = {
        extension.source_request_id: extension
        for extension in LoanExtensionRequest.objects.filter(
            source_request_id__in=source_request_ids,
        ).select_related('reviewed_by').order_by('source_request_id', '-created_at')
    }
    for asset in assets:
        asset.loan_extension = latest_extensions.get(asset.loan_request.id) if asset.loan_request else None
    for loan in stock_loans:
        loan.loan_extension = latest_extensions.get(loan.source_line.request_id)
    # 分页（2026-12-04 问题 2：全站统一分页，每页默认 50）
    from django.core.paginator import Paginator as _Paginator

    try:
        page_size = int(request.GET.get('page_size', '50'))
    except (TypeError, ValueError):
        page_size = 50
    if page_size not in (20, 50, 100):
        page_size = 50

    # 合并为统一列表（2026-12-07 问题 2：左右分栏 → 单列表）
    #
    # 原来资产和耗材分两栏，但只有耗材那侧被分页，资产侧全量，
    # 底部一个分页条只控右侧，行为混乱。改为合并成一个列表统一分页。
    merged_rows = []
    for asset in assets:
        merged_rows.append({
            'kind': 'asset',
            'kind_label': '单件资产',
            'name': asset.name or asset.asset_code,
            'code': asset.asset_code or asset.system_asset_no or '',
            'item_type': asset.item_type.name if asset.item_type else '',
            'borrowed_at': asset.loan_request.created_at if asset.loan_request else None,
            'due_date': asset.loan_request.expected_return_date if asset.loan_request else None,
            'extension': getattr(asset, 'loan_extension', None),
            'request_no': asset.loan_request.request_no if asset.loan_request else '',
            'detail_url': f'/workflow/{asset.loan_request.id}/' if asset.loan_request else '',
            # 2026-12-09 恢复：合并表格时丢失的两项能力
            #   item_url         点物品名进资产履历（只读，员工可看）
            #   quick_return_url 带 asset_ids 的快捷归还，跳过筛选/扫码
            'item_url': f'/warehouse/assets/{asset.id}/lifecycle/',
            'quick_return_url': (
                f'{reverse("request_create")}?request_type=return'
                f'&asset_ids={asset.id}'
            ),
            'raw': asset,
        })
    for loan in stock_loans:
        merged_rows.append({
            'kind': 'stock',
            'kind_label': '耗材配件',
            'name': loan.stock_item.name or loan.stock_item.code,
            'code': loan.stock_item.code,
            'item_type': loan.stock_item.item_type.name if loan.stock_item.item_type else '',
            'borrowed_at': loan.created_at,
            'due_date': loan.expected_return_date,
            'extension': getattr(loan, 'loan_extension', None),
            'request_no': loan.source_line.request.request_no if loan.source_line else '',
            'detail_url': f'/workflow/{loan.source_line.request_id}/' if loan.source_line else '',
            # 耗材没有独立详情页，物品名不进链接；快捷归还带 stock_item_ids
            'item_url': '',
            'quick_return_url': (
                f'{reverse("request_create")}?request_type=return'
                f'&stock_item_ids={loan.stock_item_id}'
            ),
            'raw': loan,
        })
    # 排序：应还日期早的在前（快逾期的先看到）
    merged_rows.sort(key=lambda r: (r['due_date'] is None, r['due_date']))

    _paginator = _Paginator(merged_rows, page_size)
    page_obj = _paginator.get_page(request.GET.get('page', '1'))
    merged_rows = list(page_obj.object_list)

    _params = request.GET.copy()
    _params.pop('page', None)
    _params.pop('page_size', None)
    filter_suffix = ('&' + _params.urlencode()) if _params else ''

    # 2026-12-09：「发起归还」按钮的两种语义（按用户反馈修正）
    #
    #   右上角「发起归还」→ 进入待选模式（prefill=my_loans），
    #     我的借用物品列在左侧「选择物品」待选区，用户自己挑要还哪件。
    #     【不要】预填 asset_ids —— 那是"全部已选"，用户并不想全还。
    #
    #   行内「快捷归还」→ 只带这一件（asset_ids / stock_item_ids 单个值），
    #     直接进「已选物品」，减少操作步骤。
    return_all_url = f'{reverse("request_create")}?request_type=return&prefill=my_loans'

    return render(request, 'my_loans.html', {
        'merged_rows': merged_rows,
        'page_obj': page_obj,
        'page_size': page_size,
        'filter_suffix': filter_suffix,
        'return_all_url': return_all_url,
        'asset_loans': assets,
        'stock_loans': stock_loans,
        'today': today,
        'user_can_use_admin': is_system_administrator(request.user),
        'user_is_operator': is_warehouse_operator(request.user),
        'user_is_system_admin': is_system_administrator(request.user),
        'user_role_label': _user_role_label(
            request.user,
            is_warehouse_operator(request.user),
            is_system_administrator(request.user),
        ),
    })

def favicon(request):
    """返回站点图标（公开，不加登录校验）。

    浏览器会无条件请求 /favicon.ico（登录页也一样），
    此前没有这个路由，每个页面都产生一条 404。
    这里重定向到已有的 PNG —— 浏览器接受该格式作为 favicon。

    注意：不能加 @login_required。favicon 是公共资源，
    未登录时被 302 到登录页会让浏览器报错、且登录页没有图标。
    """
    from django.shortcuts import redirect
    return redirect('/static/warehouse/icon-192.png', permanent=True)

# endregion


@role_required(can_execute_inventory, message='当前账号没有出入库执行权限，如需开通请联系系统管理员。')
def quick_purchase_receive_view(request):
    """快捷采购入库（2026-12-04 问题 6 新增）。

    用户痛点：
      正规采购流程 6 步（补货建议→采购申请→提交→审批→下单→登记到货），
      临时买点小东西也要走 6 步，太重。

    本页一步完成：填物品/数量/单价/供应商/仓库/库位，提交即入库。
    后台自动串联完整链路（申请→订单→到货），保证审计与成本可追溯。
    """
    if request.method == 'POST':
        stock_item = StockItem.objects.filter(
            pk=request.POST.get('stock_item')
        ).first()
        warehouse = Warehouse.objects.filter(
            pk=request.POST.get('warehouse')
        ).first()
        location = Location.objects.filter(
            pk=request.POST.get('location')
        ).first()

        try:
            if not stock_item:
                raise WorkflowError('请选择要入库的耗材配件。')
            if not warehouse:
                raise WorkflowError('请选择目标仓库。')
            if not location:
                raise WorkflowError('请选择目标库位。')

            # 2026-12-09 R19-P1-01：并发提交会撞 SQLite 写锁。
            #
            # 实测 8 个并发提交：只有 1 次成功，7 次抛
            # OperationalError: database is locked。
            # 数据本身没有重复入账（事务回滚生效），但用户提交会丢失。
            #
            # 两道防线：
            #   1. sqlite_write_lock —— 应用层文件锁串行化，
            #      让并发写排队而不是直接失败（SQLite 写锁是库级的，
            #      busy_timeout 对长事务排队无效）。
            #   2. retry_database_operation —— 兜底重试，
            #      处理极短窗口的锁竞争。
            from apps.common.database import retry_database_operation
            from apps.common.sqlite_write_lock import (
                SqliteWriteLockTimeout,
                sqlite_write_lock,
            )

            def _do_quick_purchase():
                return quick_purchase_receive(
                    actor=request.user,
                    stock_item=stock_item,
                    quantity=request.POST.get('quantity'),
                    unit_cost=request.POST.get('unit_cost'),
                    supplier_name=request.POST.get('supplier_name', ''),
                    warehouse=warehouse,
                    location=location,
                    received_date=request.POST.get('received_date') or None,
                    note=request.POST.get('note', ''),
                    # R20-P2-03：页面每次渲染生成一个键，双击/重试只入库一次。
                    client_operation_id=request.POST.get('client_operation_id') or None,
                )

            with sqlite_write_lock():
                purchase_request, order, receipt = retry_database_operation(
                    _do_quick_purchase, attempts=3,
                )
        except SqliteWriteLockTimeout:
            messages.error(
                request,
                '当前同时提交的入库请求较多，系统繁忙，请稍后重试。'
                '（本次未产生任何入库记录）',
            )
        except WorkflowError as exc:
            messages.error(request, str(exc))
        except OperationalError as exc:
            # 重试耗尽后仍锁冲突：给明确中文提示，而不是 500。
            message = str(exc).lower()
            if 'locked' in message or 'busy' in message:
                messages.error(
                    request,
                    '当前同时提交的入库请求较多，系统繁忙，请稍后重试。'
                    '（本次未产生任何入库记录）',
                )
            else:
                messages.error(request, f'快捷入库失败：{exc}')
        except Exception as exc:  # noqa: BLE001 - 兜底，避免 500
            messages.error(request, f'快捷入库失败：{exc}')
        else:
            messages.success(
                request,
                f'快捷入库完成：{stock_item.name or stock_item.code} × {request.POST.get("quantity")}，'
                f'单号 {receipt.receipt_no}，已入 {warehouse.name} / {location.code}。'
            )
            return redirect('quick_purchase_receive')

    # GET：渲染表单
    stock_items = StockItem.objects.select_related(
        'item_type', 'warehouse', 'location',
    ).order_by('name')
    warehouses = Warehouse.objects.filter(is_active=True).order_by('name')
    locations = Location.objects.filter(
        warehouse__is_active=True,
    ).select_related('warehouse').order_by('warehouse__name', 'code')

    return render(request, 'quick_purchase.html', {
        'stock_items': stock_items,
        'warehouses': warehouses,
        'locations': locations,
        'today': timezone.localdate(),
        'client_operation_id': str(uuid4()),
        'user_can_use_admin': is_system_administrator(request.user),
        'user_is_operator': True,
        'user_is_system_admin': is_system_administrator(request.user),
        'user_role_label': _user_role_label(request.user, True, is_system_administrator(request.user)),
    })
