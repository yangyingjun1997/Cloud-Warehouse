from django.db import migrations, models


def seed_source_prefixes(apps, schema_editor):
    """不预置任何型号前缀；由管理员按组织实际编码规则维护。"""
    return


class Migration(migrations.Migration):

    dependencies = [
        ('inventory', '0026_asset_state_correction_and_label_leases'),
    ]

    operations = [
        migrations.AlterModelOptions(
            name='assettypecode',
            options={
                'ordering': ['code'],
                'verbose_name': '设备类型代码',
                'verbose_name_plural': '设备类型代码',
            },
        ),
        migrations.AddField(
            model_name='productmodelcode',
            name='sc_prefix',
            field=models.CharField(
                blank=True,
                default='',
                help_text='填写组织实际使用的前缀，例如 SC-A-001；系统只在末尾续流水号。',
                max_length=80,
                verbose_name='自编号前缀',
            ),
        ),
        migrations.AddField(
            model_name='productmodelcode',
            name='sc_serial_width',
            field=models.PositiveSmallIntegerField(
                default=4,
                help_text='流水号位数，例如 4 代表 0001。',
                verbose_name='自编号流水位数',
            ),
        ),
        migrations.AlterField(
            model_name='asset',
            name='code_source',
            field=models.CharField(
                choices=[
                    ('warehouse_assigned', '源表既有资产编码'),
                    ('market_generated', '系统生成组织自编号'),
                    ('admin_assigned', '外部/行政编码'),
                    ('pending_admin', '已确认资产，暂未赋码'),
                ],
                default='pending_admin',
                max_length=24,
                verbose_name='主资产编码来源',
            ),
        ),
        migrations.AlterField(
            model_name='assetcodesequence',
            name='scheme',
            field=models.CharField(
                choices=[
                    ('system', '系统永久编号'),
                    ('market', '组织自编资产编码'),
                ],
                max_length=16,
                verbose_name='编码体系',
            ),
        ),
        migrations.RunPython(seed_source_prefixes, migrations.RunPython.noop),
    ]
