"""基础资料导入专项测试。"""

from io import BytesIO

from django.contrib.auth import get_user_model
from django.test import TestCase
from openpyxl import load_workbook

from .basedata_import_services import (
    BasedataImportError, create_basedata, parse_basedata_workbook, preview_basedata,
)
from .models import (
    AssetTypeCode, Category, Customer, ItemType, Location, Manufacturer,
    ProductModelCode, Project, ServiceProvider, Supplier, Warehouse, WorkOrder,
)
from .v3_import_services import build_inventory_v3_template

User = get_user_model()


def _new_workbook():
    """打开现有模板，清空所有基础资料 sheet 的数据行（保留表头）。"""
    wb = load_workbook(BytesIO(build_inventory_v3_template().getvalue()))
    for name in ['物品分类', '物品类型', '仓库库位', '客户资料', '供应商',
                 '生产厂家', '设备类型', '产品型号', '维修服务商', '项目工单']:
        if name in wb.sheetnames:
            ws = wb[name]
            if ws.max_row > 1:
                ws.delete_rows(2, ws.max_row - 1)
    return wb


def _save(wb) -> bytes:
    out = BytesIO()
    wb.save(out)
    return out.getvalue()


class BasedataImportTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_superuser('bd-admin', '', 'password123')

    # ── 1. 模板包含全部基础资料 sheet ──
    def test_template_has_all_basedata_sheets(self):
        wb = load_workbook(BytesIO(build_inventory_v3_template().getvalue()))
        required = ['物品分类', '物品类型', '仓库库位', '客户资料', '供应商',
                    '生产厂家', '设备类型', '产品型号', '维修服务商', '项目工单']
        for name in required:
            self.assertIn(name, wb.sheetnames, f'模板缺少 {name} sheet')

    # ── 2. 物品类型有分类列 ──
    def test_item_type_has_category_column(self):
        wb = load_workbook(BytesIO(build_inventory_v3_template().getvalue()))
        headers = [c.value for c in wb['物品类型'][1]]
        self.assertIn('所属物品分类', headers)

    # ── 3. 解析基础资料 ──
    def test_parse_basedata(self):
        wb = _new_workbook()
        wb['物品分类'].append(['SENSOR', '传感器', ''])
        wb['物品类型'].append(['GEM335', '深度相机', '单件资产', 'SENSOR'])
        wb['仓库库位'].append(['WH1', '主仓', 'A-01', 'A 区一排'])
        wb['客户资料'].append(['C001', '测试客户', '张三', '13800000000'])
        wb['维修服务商'].append(['SP1', '测试维修商', '李四', '13900000000'])

        content = _save(wb)
        parsed = parse_basedata_workbook(content)

        self.assertFalse(parsed['errors'], f'解析错误: {parsed["errors"]}')
        self.assertEqual(len(parsed['rows']['category']), 1)
        self.assertEqual(len(parsed['rows']['item_type']), 1)
        self.assertEqual(len(parsed['rows']['warehouse']), 1)
        self.assertEqual(len(parsed['rows']['location']), 1)
        self.assertEqual(len(parsed['rows']['customer']), 1)
        self.assertEqual(len(parsed['rows']['service_provider']), 1)

    # ── 4. 预检：算出缺失 ──
    def test_preview_finds_missing(self):
        wb = _new_workbook()
        wb['物品分类'].append(['NEWCAT', '新分类', ''])
        wb['物品类型'].append(['NEWTYPE', '新类型', '单件资产', 'NEWCAT'])

        parsed = parse_basedata_workbook(_save(wb))
        preview = preview_basedata(parsed)

        self.assertTrue(preview['has_missing'])
        self.assertEqual(preview['total_missing'], 2)
        labels = {i['label']: i for i in preview['items']}
        self.assertEqual(labels['物品分类']['missing'], 1)
        self.assertEqual(labels['物品类型']['missing'], 1)

    # ── 5. 已存在的跳过 ──
    def test_preview_skips_existing(self):
        Category.objects.create(code='EXIST', name='已存在分类')
        wb = _new_workbook()
        wb['物品分类'].append(['EXIST', '已存在分类', ''])

        parsed = parse_basedata_workbook(_save(wb))
        preview = preview_basedata(parsed)
        labels = {i['label']: i for i in preview['items']}
        self.assertEqual(labels['物品分类']['missing'], 0)
        self.assertEqual(labels['物品分类']['existing'], 1)

    # ── 6. 批量创建（含依赖顺序）──
    def test_create_basedata_with_dependencies(self):
        wb = _new_workbook()
        # 故意把类型写在分类前面，验证依赖顺序处理
        wb['物品分类'].append(['SENSOR', '传感器', ''])
        wb['物品类型'].append(['GEM335', '深度相机', '单件资产', 'SENSOR'])
        wb['仓库库位'].append(['WH1', '主仓', 'A-01', 'A 区一排'])
        wb['客户资料'].append(['C001', '测试客户', '', ''])
        # 项目工单 5 列：项目代码 | 项目名称 | 工单编号 | 工单名称 | 客户代码
        wb['项目工单'].append(['P001', '测试项目', 'WO001', '测试工单', 'C001'])

        parsed = parse_basedata_workbook(_save(wb))
        result = create_basedata(parsed, self.admin)

        self.assertEqual(result['errors'], [], f'创建错误: {result["errors"]}')
        # 分类
        cat = Category.objects.get(code='SENSOR')
        self.assertEqual(cat.name, '传感器')
        # 类型关联到分类
        it = ItemType.objects.get(code='GEM335')
        self.assertEqual(it.category_id, cat.id)
        self.assertTrue(it.is_serialized)
        # 仓库 + 库位关联
        wh = Warehouse.objects.get(code='WH1')
        loc = Location.objects.get(code='A-01')
        self.assertEqual(loc.warehouse_id, wh.id)
        # 客户 + 项目 + 工单
        cust = Customer.objects.get(code='C001')
        proj = Project.objects.get(code='P001')
        self.assertEqual(proj.customer_id, cust.id)
        wo = WorkOrder.objects.get(code='WO001')
        self.assertEqual(wo.project_id, proj.id)

    # ── 7. 重复创建不产生重复数据 ──
    def test_create_is_idempotent(self):
        wb = _new_workbook()
        wb['物品分类'].append(['SENSOR', '传感器', ''])
        content = _save(wb)

        parsed = parse_basedata_workbook(content)
        r1 = create_basedata(parsed, self.admin)
        self.assertEqual(r1['total_created'], 1)

        # 再执行一次
        parsed2 = parse_basedata_workbook(content)
        r2 = create_basedata(parsed2, self.admin)
        self.assertEqual(r2['total_created'], 0)
        self.assertEqual(Category.objects.filter(code='SENSOR').count(), 1)

    # ── 8. 依赖缺失时跳过并报错 ──
    def test_missing_dependency_reported(self):
        wb = _new_workbook()
        # 只填类型，指向不存在的分类
        wb['物品类型'].append(['GEM335', '深度相机', '单件资产', 'NOSUCHCAT'])
        # 不填分类 sheet

        parsed = parse_basedata_workbook(_save(wb))
        result = create_basedata(parsed, self.admin)

        self.assertTrue(result['errors'], '应报告依赖缺失')
        self.assertIn('NOSUCHCAT', result['errors'][0]['message'])
        self.assertFalse(ItemType.objects.filter(code='GEM335').exists())

    # ── 9. 管理方式正确解析 ──
    def test_management_mode_parsing(self):
        wb = _new_workbook()
        wb['物品分类'].append(['CAT', '分类', ''])
        wb['物品类型'].append(['T1', '单件类型', '单件资产', 'CAT'])
        wb['物品类型'].append(['T2', '耗材类型', '耗材配件', 'CAT'])

        parsed = parse_basedata_workbook(_save(wb))
        create_basedata(parsed, self.admin)

        self.assertTrue(ItemType.objects.get(code='T1').is_serialized)
        self.assertFalse(ItemType.objects.get(code='T2').is_serialized)

    # ── 10. 状态列解析 ──
    def test_status_column_parsing(self):
        wb = _new_workbook()
        wb['供应商'].append(['S1', '启用供应商', '启用'])
        wb['供应商'].append(['S2', '停用供应商', '停用'])

        parsed = parse_basedata_workbook(_save(wb))
        create_basedata(parsed, self.admin)

        self.assertTrue(Supplier.objects.get(code='S1').is_active)
        self.assertFalse(Supplier.objects.get(code='S2').is_active)

    # ── 11. 空模板不报错 ──
    def test_empty_template_no_error(self):
        wb = _new_workbook()
        parsed = parse_basedata_workbook(_save(wb))
        self.assertEqual(parsed['errors'], [])
        preview = preview_basedata(parsed)
        self.assertFalse(preview['has_missing'])
