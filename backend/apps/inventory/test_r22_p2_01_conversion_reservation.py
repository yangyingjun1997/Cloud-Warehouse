"""R22-P2-01：库存转换服务必须直接检查活动预占（纵深防御）回归。

覆盖：
  - 正向：无活动预占的在库资产 convert_assets_to_stock 仍成功：资产转终态、
    生成/增加耗材、单位成本与操作审计正常（转换本身不写库存流水）；
  - 反向：资产存在 active 预占时，即使其 availability_state 被写坏为
    available（可用性派生值不可信），转换仍拒绝、给出中文业务提示、零副作用；
  - 历史预占（released/consumed）不阻止合法转换；
  - 耗材转资产：活动耗材预占会占用库存，转换导致剩余库存低于活动预占量时拒绝，
    有足够未预占余量时仍允许（同原则直接检查库存数量语义）；
  - 不退化：无执行权限被拒、非法 ID、跨范围校验等既有反向行为。
"""

from decimal import Decimal

from django.test import TestCase

from apps.common.models import OperationAuditLog
from apps.common.testing.fixtures import WarehouseTestFixture
from apps.notifications.models import DingTalkOutbox, Notification
from apps.workflow.models import (
    ApprovalLog,
    ApprovalTask,
    InventoryReservation,
    InventoryTransaction,
    StockItemLoan,
    WorkflowRequest,
    WorkflowRequestLine,
)
from apps.workflow.services import (
    approve_request,
    process_request,
    reject_request,
    submit_request,
)

from .conversion_services import (
    InventoryConversionError,
    convert_assets_to_stock,
    convert_stock_to_assets,
)
from .models import (
    Asset,
    AssetDomainChange,
    AssetLifecycleEvent,
    AssetStateCorrection,
    InventoryConversion,
    Location,
    StockItem,
    StockItemHolding,
)


class ConversionReservationTests(WarehouseTestFixture, TestCase):
    def setUp(self):
        self.operator = self.make_user('r22-conv-operator', groups=('warehouse_outbound',))
        self.approver = self.make_user('r22-conv-approver', groups=('warehouse_approval',))
        self.employee = self.make_user('r22-conv-employee')
        self.viewer = self.make_user('r22-conv-viewer', groups=('warehouse_role_viewer',))

        category = self.make_category(name='R22 转换回归分类', code='R22-CONV-CAT')
        self.item_type = self.make_item_type(
            name='R22 转换回归类型', code='R22-CONV-TYPE', category=category,
        )
        self.warehouse = self.make_warehouse(name='R22 转换回归仓', code='R22-CONV-WH')
        self.location = Location.objects.create(
            warehouse=self.warehouse, code='R22-CONV-LOC', name='转换A位',
        )

    # ── 夹具 ────────────────────────────────────────────────
    def new_asset(self, code, **overrides):
        overrides.setdefault('status', Asset.Status.IN_STOCK)
        overrides.setdefault('location', self.location)
        overrides.setdefault(
            'purchase_amount', Decimal('10.00'),
        )
        return self.make_asset(
            name=f'R22 转换资产 {code}',
            asset_code=code,
            item_type=self.item_type,
            warehouse=self.warehouse,
            **overrides,
        )

    def make_stock(self, code, **overrides):
        defaults = {
            'name': f'R22 转换耗材 {code}',
            'code': code,
            'unit': 'pcs',
            'quantity': 0,
            'unit_cost': Decimal('5.00'),
            'item_type': self.item_type,
            'warehouse': self.warehouse,
            'location': self.location,
        }
        defaults.update(overrides)
        return StockItem.objects.create(**defaults)

    def snapshot(self):
        models = (
            Asset, InventoryConversion, StockItem, InventoryReservation,
            WorkflowRequest, WorkflowRequestLine, ApprovalTask, ApprovalLog,
            InventoryTransaction, AssetLifecycleEvent, AssetDomainChange,
            AssetStateCorrection, OperationAuditLog, Notification,
            StockItemHolding, StockItemLoan, DingTalkOutbox,
        )
        return {
            model.__name__: list(model.objects.order_by('pk').values())
            for model in models
        }

    def make_asset_reservation(self, asset, request_type='borrow'):
        request = WorkflowRequest.objects.create(
            applicant=self.employee,
            request_type=request_type,
            reason='R22 转换回归：活动预占夹具',
            usage_location='R22 回归工位',
        )
        WorkflowRequestLine.objects.create(request=request, asset=asset, quantity=1)
        submit_request(request, self.employee)
        return WorkflowRequest.objects.get(pk=request.pk)

    def make_stock_reservation(self, stock_item, quantity=2):
        request = WorkflowRequest.objects.create(
            applicant=self.employee,
            request_type=WorkflowRequest.RequestType.BORROW,
            reason='R22 转换回归：耗材活动预占夹具',
            usage_location='R22 回归工位',
        )
        WorkflowRequestLine.objects.create(
            request=request, stock_item=stock_item, quantity=quantity,
        )
        submit_request(request, self.employee)
        return WorkflowRequest.objects.get(pk=request.pk)

    # ── 资产→耗材 正向 ──────────────────────────────────────
    def test_available_asset_without_reservation_still_converts(self):
        asset = self.new_asset('R22-CONV-POS-1', purchase_amount=Decimal('12.50'))
        before_audit = OperationAuditLog.objects.count()
        before_conversion = InventoryConversion.objects.count()
        before_stock = StockItem.objects.count()

        conversion, stock_item = convert_assets_to_stock(
            actor=self.operator, asset_ids=[asset.id], note='R22 正向回归',
        )

        asset.refresh_from_db()
        self.assertEqual(asset.status, Asset.Status.CONVERTED_TO_STOCK)
        self.assertEqual(asset.disposition_state, Asset.DispositionState.CONVERTED_TO_STOCK)
        self.assertEqual(stock_item.quantity, 1)
        self.assertEqual(stock_item.unit_cost, Decimal('12.50'))
        self.assertEqual(StockItem.objects.count(), before_stock + 1)
        self.assertEqual(InventoryConversion.objects.count(), before_conversion + 1)
        self.assertEqual(conversion.direction, InventoryConversion.Direction.ASSET_TO_STOCK)
        self.assertEqual(conversion.quantity, 1)
        self.assertEqual(list(conversion.assets.all()), [asset])
        self.assertEqual(conversion.created_by, self.operator)
        audit = OperationAuditLog.objects.get(action='assets_converted_to_stock')
        self.assertEqual(audit.target_model, 'inventory.inventoryconversion')
        self.assertEqual(str(audit.target_id), str(conversion.id))
        self.assertEqual(audit.actor, self.operator)
        self.assertEqual(
            OperationAuditLog.objects.count(), before_audit + 1,
        )

    def test_available_asset_merges_into_existing_target_stock(self):
        stock = self.make_stock('R22-CONV-TARGET', quantity=3, unit_cost=Decimal('6.00'))
        asset = self.new_asset('R22-CONV-POS-2', purchase_amount=Decimal('18.00'))

        _, result = convert_assets_to_stock(
            actor=self.operator, asset_ids=[asset.id], target_stock_item_id=stock.id,
        )

        stock.refresh_from_db()
        self.assertEqual(result.pk, stock.pk)
        self.assertEqual(stock.quantity, 4)
        self.assertEqual(stock.unit_cost, Decimal('9.00'))  # (3*6 + 18) / 4

    # ── 资产→耗材 反向：活动预占 + 被写坏的 available ─────────
    def test_active_reservation_blocks_conversion_even_if_availability_written_available(self):
        asset = self.new_asset('R22-CONV-NEG-1')
        request = self.make_asset_reservation(asset)
        reservation = InventoryReservation.objects.get(
            asset=asset, status=InventoryReservation.Status.ACTIVE,
        )

        # 模拟纵深防御场景：ORM 直接把派生值写坏为 available，活动预占仍在。
        # 当前正常业务路径在 R21-P1-03 封堵后不会产生该组合；这是防御性构造。
        Asset.objects.filter(pk=asset.pk).update(
            availability_state=Asset.AvailabilityState.AVAILABLE,
        )
        asset.refresh_from_db()
        self.assertEqual(asset.status, Asset.Status.IN_STOCK)
        self.assertEqual(asset.availability_state, Asset.AvailabilityState.AVAILABLE)
        self.assertTrue(InventoryReservation.objects.filter(
            pk=reservation.pk, status=InventoryReservation.Status.ACTIVE,
        ).exists())

        before = self.snapshot()
        with self.assertRaises(InventoryConversionError) as caught:
            convert_assets_to_stock(actor=self.operator, asset_ids=[asset.id])

        self.assertIn('存在有效预占', str(caught.exception))
        self.assertIn('不能转为耗材配件', str(caught.exception))
        self.assertEqual(before, self.snapshot())
        reservation.refresh_from_db()
        self.assertEqual(reservation.status, InventoryReservation.Status.ACTIVE)
        self.assertEqual(reservation.asset_id, asset.id)
        self.assertEqual(reservation.quantity, 1)
        asset.refresh_from_db()
        self.assertEqual(asset.status, Asset.Status.IN_STOCK)
        self.assertEqual(asset.availability_state, Asset.AvailabilityState.AVAILABLE)
        asset_request = WorkflowRequest.objects.get(pk=request.pk)
        self.assertEqual(asset_request.status, WorkflowRequest.Status.PENDING)

    def test_active_reservation_on_one_of_multiple_assets_rejects_all(self):
        clean = self.new_asset('R22-CONV-NEG-2A')
        reserved = self.new_asset('R22-CONV-NEG-2B')
        self.make_asset_reservation(reserved)
        Asset.objects.filter(pk=reserved.pk).update(
            availability_state=Asset.AvailabilityState.AVAILABLE,
        )

        before = self.snapshot()
        with self.assertRaises(InventoryConversionError) as caught:
            convert_assets_to_stock(
                actor=self.operator, asset_ids=[clean.id, reserved.id],
            )
        self.assertIn('存在有效预占', str(caught.exception))
        self.assertEqual(before, self.snapshot())
        clean.refresh_from_db()
        reserved.refresh_from_db()
        self.assertEqual(clean.status, Asset.Status.IN_STOCK)
        self.assertEqual(reserved.status, Asset.Status.IN_STOCK)

    # ── 历史预占不阻止 ──────────────────────────────────────
    def test_released_reservation_does_not_block_conversion(self):
        asset = self.new_asset('R22-CONV-HIST-1')
        request = self.make_asset_reservation(asset)
        reject_request(request, self.approver, 'R22 回归：释放预占')
        reservation = InventoryReservation.objects.get(asset=asset)
        self.assertEqual(reservation.status, InventoryReservation.Status.RELEASED)

        asset.refresh_from_db()
        self.assertEqual(asset.status, Asset.Status.IN_STOCK)
        self.assertEqual(asset.availability_state, Asset.AvailabilityState.AVAILABLE)

        conversion, stock_item = convert_assets_to_stock(
            actor=self.operator, asset_ids=[asset.id],
        )
        asset.refresh_from_db()
        self.assertEqual(asset.status, Asset.Status.CONVERTED_TO_STOCK)
        self.assertEqual(stock_item.quantity, 1)
        self.assertEqual(conversion.direction, InventoryConversion.Direction.ASSET_TO_STOCK)

    def test_consumed_reservation_does_not_block_conversion_after_return(self):
        asset = self.new_asset('R22-CONV-HIST-2')
        borrow = self.make_asset_reservation(asset)
        approve_request(borrow, self.approver)
        process_request(borrow, self.operator)
        reservation = InventoryReservation.objects.get(asset=asset)
        self.assertEqual(reservation.status, InventoryReservation.Status.CONSUMED)

        asset.refresh_from_db()
        self.assertEqual(asset.status, Asset.Status.BORROWED)
        # 归还申请：真实走完 submit→approve→process，资产回在库。
        pending_return = WorkflowRequest.objects.create(
            applicant=self.employee,
            request_type=WorkflowRequest.RequestType.RETURN,
            reason='R22 回归：归还',
            target_warehouse=self.warehouse,
            target_location=self.location,
        )
        WorkflowRequestLine.objects.create(
            request=pending_return, asset=asset, quantity=1,
        )
        submit_request(pending_return, self.employee)
        approve_request(pending_return, self.approver)
        process_request(pending_return, self.operator)
        asset.refresh_from_db()
        self.assertEqual(asset.status, Asset.Status.IN_STOCK)
        self.assertEqual(asset.availability_state, Asset.AvailabilityState.AVAILABLE)

        conversion, stock_item = convert_assets_to_stock(
            actor=self.operator, asset_ids=[asset.id],
        )
        asset.refresh_from_db()
        self.assertEqual(asset.status, Asset.Status.CONVERTED_TO_STOCK)
        self.assertEqual(stock_item.quantity, 1)
        self.assertEqual(conversion.direction, InventoryConversion.Direction.ASSET_TO_STOCK)

    # ── 耗材→资产：活动耗材预占的数量约束 ────────────────────
    def test_stock_to_assets_rejected_when_conversion_breaks_active_stock_reservation(self):
        stock = self.make_stock('R22-CONV-STK-NEG', quantity=5)
        self.make_stock_reservation(stock, quantity=2)
        reservation = InventoryReservation.objects.get(stock_item=stock)
        self.assertEqual(reservation.status, InventoryReservation.Status.ACTIVE)

        before = self.snapshot()
        with self.assertRaises(InventoryConversionError) as caught:
            convert_stock_to_assets(
                actor=self.operator, stock_item_id=stock.id, quantity=4,
            )
        self.assertIn('有效预占', str(caught.exception))
        self.assertIn('不能转为单件资产', str(caught.exception))
        self.assertEqual(before, self.snapshot())
        stock.refresh_from_db()
        self.assertEqual(stock.quantity, 5)
        reservation.refresh_from_db()
        self.assertEqual(reservation.status, InventoryReservation.Status.ACTIVE)

    def test_stock_to_assets_allowed_when_remaining_stock_still_covers_reservation(self):
        stock = self.make_stock('R22-CONV-STK-POS', quantity=5)
        self.make_stock_reservation(stock, quantity=2)

        conversion, assets = convert_stock_to_assets(
            actor=self.operator, stock_item_id=stock.id, quantity=3,
            serial_numbers='R22-CONV-SN-1\nR22-CONV-SN-2\nR22-CONV-SN-3',
        )

        stock.refresh_from_db()
        self.assertEqual(stock.quantity, 2)  # 剩余恰好覆盖活动预占 2
        self.assertEqual(len(assets), 3)
        self.assertEqual(conversion.direction, InventoryConversion.Direction.STOCK_TO_ASSET)
        self.assertTrue(InventoryReservation.objects.filter(
            stock_item=stock, status=InventoryReservation.Status.ACTIVE, quantity=2,
        ).exists())
        for asset in assets:
            self.assertEqual(asset.status, Asset.Status.IN_STOCK)

    def test_stock_to_assets_without_reservation_still_converts(self):
        # 无预占的耗材转换不受新增检查影响（对照）。
        stock = self.make_stock('R22-CONV-STK-POS-2', quantity=2)
        conversion, assets = convert_stock_to_assets(
            actor=self.operator, stock_item_id=stock.id, quantity=2,
        )
        stock.refresh_from_db()
        self.assertEqual(stock.quantity, 0)
        self.assertEqual(len(assets), 2)

    # ── 不退化：权限与既有业务反向 ──────────────────────────
    def test_operator_without_execute_permission_is_rejected(self):
        asset = self.new_asset('R22-CONV-PERM')
        before = self.snapshot()
        for actor in (self.employee, self.viewer):
            with self.subTest(actor=actor.username):
                with self.assertRaises(InventoryConversionError) as caught:
                    convert_assets_to_stock(actor=actor, asset_ids=[asset.id])
                self.assertIn('出入库执行权限', str(caught.exception))
                self.assertEqual(before, self.snapshot())

    def test_invalid_and_cross_scope_inputs_remain_rejected(self):
        asset_a = self.new_asset('R22-CONV-SCOPE-A')
        asset_b = self.new_asset('R22-CONV-SCOPE-B')
        # 改到另一库位，构造跨范围
        other_location = Location.objects.create(
            warehouse=self.warehouse, code='R22-CONV-LOC-B', name='转换B位',
        )
        asset_b.location = other_location
        asset_b.save(update_fields=['location', 'updated_at'])

        with self.assertRaises(InventoryConversionError):
            convert_assets_to_stock(actor=self.operator, asset_ids=[])
        with self.assertRaises(InventoryConversionError):
            convert_assets_to_stock(actor=self.operator, asset_ids=['not-a-uuid'])
        with self.assertRaises(InventoryConversionError):
            convert_assets_to_stock(
                actor=self.operator, asset_ids=['00000000-0000-0000-0000-000000000000'],
            )
        with self.assertRaises(InventoryConversionError) as caught:
            convert_assets_to_stock(
                actor=self.operator, asset_ids=[asset_a.id, asset_b.id],
            )
        self.assertIn('同一物品类型、仓库和库位', str(caught.exception))

        asset_a.refresh_from_db()
        asset_b.refresh_from_db()
        self.assertEqual(asset_a.status, Asset.Status.IN_STOCK)
        self.assertEqual(asset_b.status, Asset.Status.IN_STOCK)

    def test_non_in_stock_asset_is_still_rejected(self):
        asset = self.new_asset('R22-CONV-SOLD', status=Asset.Status.SOLD)
        with self.assertRaises(InventoryConversionError) as caught:
            convert_assets_to_stock(actor=self.operator, asset_ids=[asset.id])
        self.assertIn('只有“在库”状态的资产可以转为耗材配件', str(caught.exception))
