"""R17-P1-02 / P1-13：扩展 AssetLifecycleEvent.EventType。

新增 9 个业务动作类型（borrow/return/issue/scrap/damage/transfer/
purchase_in/lost），以及历史遗留的 created，
让借出/归还/领用/报废/报损/调拨/采购入库/丢失都能正确显示中文。

此前这些动作完全不产生生命周期事件，资产履历里看不到关键节点。
"""

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('inventory', '0033_asset_source'),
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
                    ('created', '建档'),
                ],
                max_length=24,
            ),
        ),
    ]
