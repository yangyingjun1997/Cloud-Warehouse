from rest_framework.permissions import BasePermission

# ── 细粒度能力组（保留）────────────────────────────────────────────
# 这些组是「能力标签」，谓词函数按它们判断。历史账号直接持有这些组。
PERMISSION_GROUPS = {
    'warehouse_entry': '录入与基础资料',
    'warehouse_outbound': '出入库执行',
    'warehouse_approval': '审批处理',
    'warehouse_reports': '报表与导出',
    'warehouse_code_master': '资产编码基础资料',
    'warehouse_admin_code': '行政资产编码维护',
    'warehouse_domain_change': '资产归属调整',
    'warehouse_import': '批量导入',
    'warehouse_label_print': '资产标签打印',
    'warehouse_state_correction': '资产台账校正',
    'warehouse_finance': '采购金额等财务信息',
    # 账号治理：让库管不必等管理员上线就能处理开通申请与建号。
    # 拥有此权限即可进入账号与权限页、审批开通申请、创建账号、重置密码；
    # 但「删除账号」和「修改他人权限」仍只对系统管理员开放（见视图内二次判断）。
    'warehouse_account_review': '账号开通与建号',
}

# ── 角色组（2026-11-23 新增，13 组归并为 5 个）──────────────────────
#
# 为什么这样做：13 个细粒度组对「4 个账号」的系统是纯负担——给一个仓库员
# 分配权限要勾 5-8 个组，容易漏勾导致功能不可用。
#
# 但直接把 13 个组从代码里删掉风险很高：它们分散在 10 个谓词函数、
# 若干视图和模板条件里，删完必然遗漏。
#
# 采用「角色组聚合」而不是「重命名」：
#   1. 新增 5 个角色组，每组代表一类工作职责；
#   2. 谓词函数改为「角色组 或 原细粒度组」任一命中即通过；
#   3. 老账号持有的细粒度组继续有效（零数据迁移），
#      新账号只分配角色组即可。
#
# 这样权限语义完全不变，只是多了一个更好用的入口。
ROLE_GROUPS = {
    # 只读：能看台账、报表、财务金额，不能改任何数据
    'warehouse_role_viewer': '角色·只读',
    # 录入：建档、导入、打标签，不能执行出入库
    'warehouse_role_editor': '角色·录入',
    # 执行：出入库、台账校正
    'warehouse_role_operator': '角色·执行',
    # 审批：审批单据、处理账号开通申请
    'warehouse_role_approver': '角色·审批',
}

# 纯只读角色组（R17-P1-04）：
# 只持有这些组的账号不应被视为「仓库运营角色」，
# 否则 is_warehouse_operator() 会把只读访客当成可执行出入库的人。
READONLY_ONLY_GROUPS = frozenset({'warehouse_role_viewer'})

# 角色组 -> 它聚合的细粒度能力组
ROLE_GROUP_CAPABILITIES = {
    'warehouse_role_viewer': frozenset({
        'warehouse_reports', 'warehouse_finance',
    }),
    'warehouse_role_editor': frozenset({
        'warehouse_entry', 'warehouse_import', 'warehouse_label_print',
        'warehouse_code_master', 'warehouse_admin_code',
        'warehouse_domain_change',
    }),
    'warehouse_role_operator': frozenset({
        'warehouse_outbound', 'warehouse_state_correction',
    }),
    'warehouse_role_approver': frozenset({
        'warehouse_approval', 'warehouse_account_review',
    }),
}

ADMIN_GROUP = 'warehouse_admin'
# 历史遗留的全权限组，线上已无人使用（2026-11-23 实测 0 人）。
# 保留常量是为了让仍在代码里的引用不报错，但不再对外宣传。
LEGACY_GROUP = 'warehouse_staff'


def _has_group(user, *names) -> bool:
    return bool(user and user.is_authenticated and (user.is_superuser or user.groups.filter(name__in=names).exists()))


def _role_covers(user, capability: str) -> bool:
    """角色组是否覆盖某个细粒度能力。

    例如用户属于 warehouse_role_operator，则该函数对
    warehouse_outbound 与 warehouse_state_correction 都返回 True。
    """
    if not user or not user.is_authenticated:
        return False
    if user.is_superuser:
        return True
    held = set(user.groups.values_list('name', flat=True))
    for role, capabilities in ROLE_GROUP_CAPABILITIES.items():
        if role in held and capability in capabilities:
            return True
    return False


def is_system_administrator(user) -> bool:
    return _has_group(user, ADMIN_GROUP)


def has_warehouse_permission(user, permission_name: str) -> bool:
    """细粒度权限判定：管理员 / 遗留全权限组 / 该能力组 / 覆盖它的角色组。"""
    if _has_group(user, ADMIN_GROUP, LEGACY_GROUP, permission_name):
        return True
    return _role_covers(user, permission_name)


def is_warehouse_operator(user) -> bool:
    if not user or not user.is_authenticated:
        return False
    if user.is_superuser:
        return True
    held = set(user.groups.values_list('name', flat=True))
    # R17-P1-04：只读角色不是运营角色。
    # 只持有 warehouse_role_viewer（且没有其他权限组/角色组）时，
    # 不能视为可执行出入库的「仓库运营角色」，否则只读访客能提交借用并预占库存。
    if held and held <= READONLY_ONLY_GROUPS:
        return False
    return bool(held & ({ADMIN_GROUP, LEGACY_GROUP, *PERMISSION_GROUPS,
                         *(set(ROLE_GROUPS) - READONLY_ONLY_GROUPS)}))


def can_manage_inventory(user) -> bool:
    return has_warehouse_permission(user, 'warehouse_entry')


def can_execute_inventory(user) -> bool:
    return has_warehouse_permission(user, 'warehouse_outbound')


def can_approve_workflow(user) -> bool:
    """是否具备审批权（权限判定）。

    注意与 is_designated_approver_candidate 的区别：
    本函数回答"能不能审批"，包含 warehouse_staff 这类粗粒度仓管角色；
    候选下拉用另一个函数，只列"明确承担审批职责的人"。
    """
    return has_warehouse_permission(user, 'warehouse_approval')


def is_approver_candidate(user) -> bool:
    """是否应出现在「指定审批人」下拉里。

    为什么与 can_approve_workflow 分开：
    warehouse_staff（粗粒度仓管角色）确实能审批 —— 权限判定为真。
    但把该组下所有人（含仅做录入/执行的 m1/m2）都列进"审批人"下拉，
    会让申请人误以为找谁批都行，实际上他们并不承担审批职责。

    所以候选列表只列：
    - 系统管理员
    - 明确属于 warehouse_approval 或 warehouse_role_approver 的人
    """
    if not user or not user.is_authenticated:
        return False
    if user.is_superuser:
        return True
    return user.groups.filter(
        name__in=(ADMIN_GROUP, 'warehouse_approval',
                  'warehouse_role_approver'),
    ).exists()


def can_view_reports(user) -> bool:
    return has_warehouse_permission(user, 'warehouse_reports')


def can_manage_code_master(user) -> bool:
    return has_warehouse_permission(user, 'warehouse_code_master')


def can_manage_admin_code(user) -> bool:
    return has_warehouse_permission(user, 'warehouse_admin_code')


def can_change_asset_domain(user) -> bool:
    return has_warehouse_permission(user, 'warehouse_domain_change')


def can_import_inventory(user) -> bool:
    return has_warehouse_permission(user, 'warehouse_import')


def can_print_asset_labels(user) -> bool:
    return has_warehouse_permission(user, 'warehouse_label_print')


def can_correct_asset_state(user) -> bool:
    """资产台账校正入口权限：必须显式持有 warehouse_state_correction。

    刻意不继承 has_warehouse_permission 的宽泛兜底：该函数会把 warehouse_admin
    与 warehouse_staff 也放行，等于「有仓库权限就能改台账」，与
    warehouse_state_correction 这个细粒度组的存在意义相矛盾。

    台账校正直接改资产状态、不产生业务单据，属于敏感操作。
    因此这里只认 warehouse_state_correction 或覆盖它的角色组
    （warehouse_role_operator），不因拥有 warehouse_admin 而自动获得入口。
    """
    if not user or not user.is_authenticated:
        return False
    if user.is_superuser:
        return True
    if user.groups.filter(name='warehouse_state_correction').exists():
        return True
    return _role_covers(user, 'warehouse_state_correction')


def can_review_accounts(user) -> bool:
    """账号开通与建号：可处理开通申请、创建账号、重置密码。

    刻意**不**继承 warehouse_staff 的宽泛兜底：账号治理是敏感操作，
    必须显式授权，避免历史遗留的全权限组自动获得建号能力。
    """
    if not user or not user.is_authenticated:
        return False
    if user.is_superuser:
        return True
    if user.groups.filter(name__in=[ADMIN_GROUP, 'warehouse_account_review']).exists():
        return True
    return _role_covers(user, 'warehouse_account_review')


def can_view_financials(user) -> bool:
    # 财务字段不继承 warehouse_staff 的全权限兼容口径，
    # 必须显式加入财务组；管理员与超管默认可见。
    # 角色侧：warehouse_role_viewer 聚合了 warehouse_finance。
    if not user or not user.is_authenticated:
        return False
    if user.is_superuser:
        return True
    if user.groups.filter(name__in=[ADMIN_GROUP, 'warehouse_finance']).exists():
        return True
    return _role_covers(user, 'warehouse_finance')


class IsAssetLabelPrinter(BasePermission):
    message = '当前账号没有资产标签打印权限。'

    def has_permission(self, request, view):
        return can_print_asset_labels(request.user)


class IsWarehouseOperator(BasePermission):
    message = '当前账号没有仓库业务权限。'
    def has_permission(self, request, view): return is_warehouse_operator(request.user)


class IsInventoryEditor(BasePermission):
    message = '当前账号没有录入与基础资料权限。'
    def has_permission(self, request, view): return can_manage_inventory(request.user)


class IsInventoryExecutor(BasePermission):
    message = '当前账号没有出入库执行权限。'
    def has_permission(self, request, view): return can_execute_inventory(request.user)


class IsWorkflowApprover(BasePermission):
    message = '当前账号没有审批权限。'
    def has_permission(self, request, view): return can_approve_workflow(request.user)


class IsReportViewer(BasePermission):
    message = '当前账号没有报表与导出权限。'
    def has_permission(self, request, view): return can_view_reports(request.user)


class IsSystemAdministrator(BasePermission):
    message = '只有仓库管理员或超级管理员可以维护系统设置。'
    def has_permission(self, request, view): return is_system_administrator(request.user)

# ── 出入库类型权限（2026-12-01）────────────────────────────────────
#
# 为什么按「申报 vs 决策」划分，而不是按"表单性质"：
# 员工是信息的产生者（我要借、这个坏了），仓管是操作的执行者
# （卖出、报废、调拨）。用这一条规则判断，以后新增类型也能直接套：
#   "这件东西发生了什么" → 员工可申报
#   "这件东西该怎么处置" → 只有仓管可决策
#
# 特别注意「调拨」：即使它看起来像"申报需求"，
# 员工也不应看到仓库存储信息（哪些仓、哪个库位），
# 所以调拨只对仓管开放。
#
# 注意区分「报损」与「报废」：
#   报损 = 员工申报"东西坏了"（需要审批确认）
#   报废 = 核销资产（经营决策，只有仓管能做）
#
# 采购入库不在这两个入口，走采购流程。

# 普通员工可在「新建申请」发起的类型
EMPLOYEE_REQUEST_TYPES = frozenset({
    'borrow',       # 借用
    'return',       # 归还
    'issue',        # 领用
    'repair',       # 维修（申报故障）
    'damage',       # 报损（申报损坏，不是核销）
})

# 仓管可在「快速出入库」直接办理的类型（全部）
OPERATOR_PROCESS_TYPES = frozenset({
    'borrow', 'return', 'issue', 'transfer', 'repair',
    'damage', 'sale', 'return_to_vendor', 'scrap',
})


def employee_request_types(choices):
    """过滤出普通员工可申请的类型，保持原有顺序。"""
    return [(value, label) for value, label in choices
            if value in EMPLOYEE_REQUEST_TYPES]


def operator_process_types(choices):
    """过滤出仓管可直办的类型，保持原有顺序。"""
    return [(value, label) for value, label in choices
            if value in OPERATOR_PROCESS_TYPES]


def is_readonly_only(user) -> bool:
    """账号是否只持有只读角色组（没有其他任何权限组）。

    R20-P1-03：此前 can_request_type 对所有角色组（含只读访客）放行，
    导致「角色·只读」仍能提交借用申请。只读访客的语义是不可写入任何业务数据。
    """
    if not user or not user.is_authenticated or user.is_superuser:
        return False
    held = set(user.groups.values_list('name', flat=True))
    return bool(held) and held <= READONLY_ONLY_GROUPS


def can_request_type(user, request_type) -> bool:
    """判断当前用户能否为该类型发起申请。

    规则（R20-P1-03 服务层与 Web 统一）：
    - 只读访客不可发起任何申请；
    - 借用/归还/领用/维修/报损：非只读的启用账号均可；
    - 调拨/出售/退供应商/报废：需要实际仓库执行权限
      （warehouse_outbound / 角色·执行）、系统管理员或遗留全权限组。
    """
    if request_type not in OPERATOR_PROCESS_TYPES:
        return False
    if not user or not user.is_authenticated or not user.is_active:
        return False
    if is_readonly_only(user):
        return False
    if request_type in EMPLOYEE_REQUEST_TYPES:
        return True
    return (
        user.is_superuser
        or can_execute_inventory(user)
        or is_system_administrator(user)
        or _has_group(user, LEGACY_GROUP)
    )

# ── 归属绑定规则（2026-12-01）──────────────────────────────────────
#
# 为什么需要：物品的「处置权」应跟随「持有权」。
# 不是你的东西，你无权说它坏了、要修、或者要还。
#
# 用户确认的边界：
#   归还 / 报损 / 维修 → 必须是自己名下
#   借用 / 领用       → 物品在库、无持有人，可替他人借
#   代他人办归/损/修   → 走仓管的「快速出入库」
#   在库物品报损       → 仓管才能做（员工没持有就无从判断）
#
# 这解决了一个真实漏洞：此前员工能搜到并归还任何人名下的资产。

HOLDER_BOUND_TYPES = frozenset({
    'return',   # 归还：只有持有者能还
    'damage',   # 报损：只有持有者知道东西坏了
    # R17-P1-07：repair 不再要求「在当前用户名下」。
    #
    # 原先 return / damage / repair 三个类型都要求 holder：
    #   归还会清空 holder，资产状态变回 in_stock；
    #   而 submit_request 又要求维修申请时资产必须在 in_stock。
    #   两条前置条件互斥 —— 员工永远无法提交维修申请，
    #   只能由仓管代报修，员工侧入口等于摆设。
    #
    # 去掉 repair 的归属要求后：任何员工都能对「已归还入库」的设备报修，
    # 状态校验（必须 in_stock）仍然保证不会对在借设备直接报修。
    # 归还和报损保留归属要求是合理的：只有持有者本人知道东西要还 / 坏了。
})


def requires_holder(request_type) -> bool:
    """该类型是否要求「物品必须在当前用户名下」。"""
    return request_type in HOLDER_BOUND_TYPES


def holder_violation_message(asset_name, request_type, type_label):
    """统一的拒绝文案。

    刻意说明「怎么办」，而不只是「不行」——
    用户被拒绝时最需要知道下一步找谁。
    """
    return (
        f'{asset_name} 不在你名下，无法办理{type_label}。'
        f'如需代他人办理，请联系仓库管理员在「快速出入库」操作。'
    )
