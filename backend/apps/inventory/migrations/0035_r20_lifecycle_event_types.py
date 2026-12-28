"""R20-P2-05：为资产履历补充售出与退货给供应商事件类型。

此前售出被记成调拨、退货给供应商根本不写履历，资产流转追溯不完整。
"""

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('inventory', '0034_alter_assetlifecycleevent_event_type'),
    ]

    operations = [
        migrations.AlterField(
            model_name='assetlifecycleevent',
            name='event_type',
            field=models.CharField(
                choices=[
                    ('maintenance', '维修'),
                    ('handover', '交接'),
                    ('attachment', '附件归档'),
                    ('scrap_request', '报废申请'),
                    ('note', '其他记录'),
                    ('correction', '台账校正'),
                    ('borrow', '借出'),
                    ('return', '归还'),
                    ('issue', '领用'),
                    ('scrap', '报废'),
                    ('damage', '报损'),
                    ('transfer', '调拨'),
                    ('purchase_in', '采购入库'),
                    ('lost', '丢失'),
                    ('sale', '售出'),
                    ('return_to_vendor', '退货给供应商'),
                    ('created', '建档'),
                ],
                max_length=24,
            ),
        ),
    ]
