"""为新建的通用安装预置最小示例基础资料。

这些只是示例数据，不是业务规则：管理员可以在后台新增、编辑或停用。
每个组织应根据自己的设备类型、外部编码规则和资料来源维护基础资料。
"""

from django.db import migrations


DEVICE_TYPES = [
    ('CD', '电源设备'),
    ('DZ', '电子模块'),
    ('JGJ', '结构件'),
    ('JQR', '整机设备'),
    ('LD', '定位设备'),
    ('MIC', '音频设备'),
    ('QT', '其他'),
    ('SB', '仪器仪表'),
    ('SZ', '执行部件'),
    ('XJ', '图像设备'),
    ('YT', '转台部件'),
    ('ZJ', '计算单元'),
]

MANUFACTURERS = [
    ('DEMO-A', '示例厂商 A'),
    ('DEMO-B', '示例厂商 B'),
    ('DEMO-C', '示例厂商 C'),
]

# (设备类型代码, 厂家代码, 型号代码, 型号名称)
PRODUCT_MODELS = [
    ('JQR', 'DEMO-A', 'MODEL-A', '示例整机 A'),
    ('JQR', 'DEMO-A', 'MODEL-B', '示例整机 B'),
    ('SZ', 'DEMO-B', 'MODEL-S', '示例部件 S'),
    ('SB', 'DEMO-B', 'MODEL-P', '示例设备 P'),
    ('DZ', 'DEMO-C', 'SENSOR-4', '示例传感器 4'),
    ('DZ', 'DEMO-C', 'SENSOR-6', '示例传感器 6'),
]


def seed(apps, schema_editor):
    AssetTypeCode = apps.get_model('inventory', 'AssetTypeCode')
    ProductModelCode = apps.get_model('inventory', 'ProductModelCode')
    Manufacturer = apps.get_model('inventory', 'Manufacturer')

    type_map = {}
    for code, name in DEVICE_TYPES:
        obj, _ = AssetTypeCode.objects.get_or_create(code=code, defaults={'name': name})
        type_map[code] = obj

    mfg_map = {}
    for code, name in MANUFACTURERS:
        obj, _ = Manufacturer.objects.get_or_create(code=code, defaults={'name': name})
        mfg_map[code] = obj

    for type_code, mfg_code, model_code, model_name in PRODUCT_MODELS:
        asset_type = type_map.get(type_code)
        if asset_type is None:
            continue
        ProductModelCode.objects.get_or_create(
            asset_type_code=asset_type,
            code=model_code,
            defaults={
                'manufacturer': mfg_map.get(mfg_code),
                'name': model_name,
            },
        )


def unseed(apps, schema_editor):
    # 正向迁移使用 get_or_create，无法可靠区分“迁移创建”和“用户此前创建”的
    # 同码记录。逆向删除有误删基础资料的风险，因此有意保持为空操作。
    pass


class Migration(migrations.Migration):

    dependencies = [
        ('inventory', '0023_asset_identity_v2'),
    ]

    operations = [
        migrations.RunPython(seed, unseed),
    ]
