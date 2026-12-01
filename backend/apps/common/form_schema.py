"""出入库表单的字段定义（唯一权威来源，2026-12-01）。

为什么集中在这里：
「新建申请」和「快速出入库」原本各自维护一套字段，导致同一业务要求不一致
（例如"申请原因"在一边必填、另一边选填）。现在两个页面都从本文件读取，
模板只负责渲染。

规则（用户 2026-12-01 确认）：
- 员工是"信息产生者"：申报发生了什么（借 / 还 / 领 / 修 / 损）
- 仓管是"操作执行者"：决定怎么处置（调拨 / 出售 / 退供应商 / 报废）
- 调拨不对员工开放：员工不应知道仓库与库位的存储信息

字段的 types 语义：
  None          → 所有类型都显示
  ('borrow',)   → 仅该类型显示

字段的 mode 语义：
  None        → 两种模式都显示
  'request'   → 仅「新建申请」显示
  'process'   → 仅「快速出入库」显示
"""

# 通用字段：所有类型、所有模式都显示
COMMON_FIELDS = [
    {
        'key': 'request_type', 'label': '业务类型', 'type': 'select',
        'required': True, 'types': None, 'mode': None,
    },
    {
        'key': 'transaction_date', 'label': '业务日期', 'type': 'date',
        'required': True, 'types': None, 'mode': None,
        # 默认填今天：99% 的情况就是当天，避免每次都点日历
        'default': 'today',
    },
]

# 按类型显示的字段
TYPE_FIELDS = {
    'borrow': [
        {'key': 'holder_name', 'label': '使用人', 'type': 'text',
         'required': True, 'mode': None},
        {'key': 'location_name', 'label': '使用地点', 'type': 'text',
         'required': False, 'mode': None},
        {'key': 'expected_return_date', 'label': '预计归还日期',
         'type': 'date', 'required': True, 'mode': None},
    ],
    'return': [
        {'key': 'warehouse', 'label': '归还到仓库', 'type': 'select',
         'required': True, 'mode': None},
        {'key': 'location', 'label': '归还到库位', 'type': 'select',
         'required': False, 'mode': None},
        {'key': 'return_condition', 'label': '物品状态', 'type': 'select',
         'required': True, 'mode': None,
         'choices': [('normal', '完好'), ('damaged', '有损坏')]},
    ],
    'issue': [
        {'key': 'holder_name', 'label': '使用人', 'type': 'text',
         'required': True, 'mode': None},
        {'key': 'location_name', 'label': '使用地点', 'type': 'text',
         'required': False, 'mode': None},
    ],
    'transfer': [
        {'key': 'warehouse', 'label': '调出仓库', 'type': 'select',
         'required': True, 'mode': None},
        {'key': 'location', 'label': '调入库位', 'type': 'select',
         'required': True, 'mode': None},
    ],
    'repair': [
        {'key': 'supplier', 'label': '维修服务商', 'type': 'select',
         'required': False, 'mode': None},
        {'key': 'fault_description', 'label': '故障描述', 'type': 'textarea',
         'required': True, 'mode': None},
        {'key': 'expected_return_date', 'label': '预计完成日期',
         'type': 'date', 'required': False, 'mode': None},
    ],
    'damage': [
        {'key': 'damage_reason', 'label': '损坏原因', 'type': 'textarea',
         'required': True, 'mode': None},
        {'key': 'responsible_party', 'label': '责任方', 'type': 'text',
         'required': False, 'mode': None},
    ],
    'sale': [
        {'key': 'customer', 'label': '客户', 'type': 'select',
         'required': True, 'mode': None},
        {'key': 'sale_price', 'label': '售价（元）', 'type': 'number',
         'required': False, 'mode': None},
        {'key': 'contract_no', 'label': '合同号', 'type': 'text',
         'required': False, 'mode': None},
    ],
    'return_to_vendor': [
        {'key': 'supplier', 'label': '供应商', 'type': 'select',
         'required': True, 'mode': None},
        {'key': 'return_reason', 'label': '退货原因', 'type': 'textarea',
         'required': True, 'mode': None},
        {'key': 'original_po', 'label': '原采购单号', 'type': 'text',
         'required': False, 'mode': None},
    ],
    'scrap': [
        {'key': 'scrap_reason', 'label': '报废原因', 'type': 'textarea',
         'required': True, 'mode': None},
        {'key': 'approval_reference', 'label': '审批依据', 'type': 'text',
         'required': False, 'mode': None},
    ],
}

# 模式差异字段
MODE_FIELDS = {
    'request': [
        {'key': 'reason', 'label': '申请原因', 'type': 'textarea',
         'required': True, 'types': None},
        {'key': 'designated_approver', 'label': '指定审批人', 'type': 'select',
         'required': False, 'types': None},
    ],
    'process': [
        {'key': 'reason', 'label': '办理说明', 'type': 'textarea',
         'required': False, 'types': None},
        {'key': 'operator', 'label': '经办人', 'type': 'text',
         'required': False, 'types': None},
    ],
}


def fields_for(request_type, mode='request'):
    """返回指定类型与模式下应显示的字段列表。

    顺序：通用字段 → 类型专属字段 → 模式字段。
    最常填的字段永远在上面，类型相关的在中间，审批相关在最后。
    """
    result = list(COMMON_FIELDS)

    for field in TYPE_FIELDS.get(request_type, []):
        item = dict(field)
        item.setdefault('types', (request_type,))
        result.append(item)

    for field in MODE_FIELDS.get(mode, []):
        if field.get('types') is None or request_type in field['types']:
            result.append(dict(field))

    return result


def required_keys(request_type, mode='request'):
    """返回该类型该模式下的必填字段 key 集合。

    用于服务端校验与前端标记，避免两边各写一份。
    """
    return {
        field['key'] for field in fields_for(request_type, mode)
        if field.get('required')
    }
