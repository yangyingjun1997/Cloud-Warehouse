"""R17-P3-11：OperationAuditLog 增加 IP / User-Agent 快照。

背景：审计留痕此前只有操作人、动作、目标、变更前后数据，
没有请求来源，出了纠纷无法回答「是谁从哪台机器上做的」。

新增两个字段：
  ip_address  客户端 IP（优先 X-Forwarded-For，内网部署无隐私顾虑）
  user_agent  User-Agent（截断 255 字符）

审计表是 append-only（ImmutableAuditMixin），加字段不影响该约束。
"""

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('common', '0016_domain_expiry_reminder'),
    ]

    operations = [
        migrations.AddField(
            model_name='operationauditlog',
            name='ip_address',
            field=models.CharField(blank=True, default='', max_length=64),
        ),
        migrations.AddField(
            model_name='operationauditlog',
            name='user_agent',
            field=models.CharField(blank=True, default='', max_length=255),
        ),
    ]
