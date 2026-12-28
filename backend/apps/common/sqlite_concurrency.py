"""SQLite 并发优化（2026-12-09 R19-P1-01）。

问题：
  8 个并发快捷采购提交，7 次立即抛 `database is locked`。
  实测 4 线程 0.03 秒就失败 —— 不是 busy_timeout 超时，是立即返回 SQLITE_BUSY。

根因：
  SQLite 默认 `journal_mode=delete`（回滚日志模式）。
  该模式下写事务需要独占锁，且读事务持有共享锁时写事务无法升级，
  会立即返回 SQLITE_BUSY，**busy_timeout 对它无效**。

修复：
  改用 WAL（Write-Ahead Logging）模式，这是 SQLite 官方推荐的多写场景方案：
    - 读不阻塞写、写不阻塞读
    - 写者之间串行，但会正常等待（busy_timeout 生效）
    - 崩溃恢复更安全

  同时设置：
    - busy_timeout：显式设 30s（与应用 settings 一致）
    - synchronous=NORMAL：WAL 下的推荐值，兼顾安全与性能
    - wal_autocheckpoint：控制 WAL 文件增长

实现方式：
  用 `connection_created` 信号，对每个新建立的 SQLite 连接执行 PRAGMA。
  只在 SQLite 下生效，PostgreSQL 完全不受影响。

注意：
  WAL 模式是持久化设置（写入数据库文件头），只需设置一次；
  其余 PRAGMA 是连接级的，每次连接都要设。
  这里统一在连接创建时执行，幂等且安全。
"""

from django.db.backends.signals import connection_created
from django.dispatch import receiver


@receiver(connection_created)
def configure_sqlite_for_concurrency(sender, connection, **kwargs):
    """在 SQLite 连接建立时配置并发友好参数。"""
    if connection.vendor != 'sqlite':
        return

    with connection.cursor() as cursor:
        # WAL：读不阻塞写、写不阻塞读。持久化设置，重复执行无副作用。
        cursor.execute('PRAGMA journal_mode=WAL;')
        # 写锁等待时间（毫秒）。与 settings 的 OPTIONS.timeout 保持一致。
        cursor.execute('PRAGMA busy_timeout=30000;')
        # WAL 模式下 NORMAL 是官方推荐值：断电最多丢失最后一个事务，
        # 不会损坏数据库；比 FULL 快很多。
        cursor.execute('PRAGMA synchronous=NORMAL;')
        # WAL 自动检查点阈值（页数）。1000 页约 4MB，避免 WAL 无限增长。
        cursor.execute('PRAGMA wal_autocheckpoint=1000;')
