from django.apps import AppConfig


class CommonConfig(AppConfig):
    name = 'apps.common'
    verbose_name = '公共设置'

    def ready(self):
        # 2026-12-09 R19-P1-01：SQLite 并发优化。
        # 在连接建立时设置 WAL 模式，解决多并发写入时立即
        # 抛 database is locked 的问题（详见 sqlite_concurrency.py）。
        # 只在 SQLite 下生效，PostgreSQL 不受影响。
        from . import sqlite_concurrency  # noqa: F401
