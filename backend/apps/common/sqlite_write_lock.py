"""SQLite 写操作串行化（2026-12-09 R19-P1-01）。

问题：
  8 个并发快捷采购，SQLite 只允许一个写者。
  busy_timeout 从 30s 也没用 —— 因为事务太长，
  多个进程排队等待时，排在后面的会超时。

  实测：
    线程并发：1 成功 / 7 失败
    WAL 后进程并发：3 成功 / 5 失败
    数据一致性始终 OK（事务回滚正确），但用户提交会丢。

方案：
  应用层写锁串行化 —— 用文件锁（fcntl / msvcrt）在进入写事务前排队。
  这是 SQLite 多进程场景的标准做法：
    - 同一时刻只有一个进程能进入写事务
    - 后来的进程阻塞等待，而不是直接失败
    - 事务本身很短（毫秒级），等待时间可控

  为什么不用数据库行锁：SQLite 没有真正的行级锁，写锁是库级的。
  为什么不用 signal/queue：跨进程无效，且引入额外依赖。

实现：
  - Linux/macOS 用 fcntl.flock
  - Windows 用 msvcrt.locking
  - 锁文件放在数据库同目录（.write.lock）
  - 超时 60 秒，超时抛明确的中文错误
  - 只在 SQLite 下启用；PostgreSQL 有真正的并发控制，不需要

用法：
    from apps.common.sqlite_write_lock import sqlite_write_lock

    with sqlite_write_lock():
        with transaction.atomic():
            ...
"""

import os
import sys
import time
from contextlib import contextmanager
from pathlib import Path

from django.conf import settings
from django.db import connection

LOCK_FILENAME = '.write.lock'
DEFAULT_TIMEOUT = 60.0
POLL_INTERVAL = 0.02


class SqliteWriteLockTimeout(Exception):
    """等待写锁超时。"""


def _lock_path() -> Path:
    db_name = settings.DATABASES['default']['NAME']
    return Path(str(db_name)).parent / LOCK_FILENAME


def _try_acquire(fp):
    """尝试获取排他锁，成功返回 True。"""
    if sys.platform == 'win32':
        import msvcrt
        try:
            # 锁 1 个字节；非阻塞模式
            msvcrt.locking(fp.fileno(), msvcrt.LK_NBLCK, 1)
            return True
        except OSError:
            return False
    else:
        import fcntl
        try:
            fcntl.flock(fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError:
            return False


def _release(fp):
    if sys.platform == 'win32':
        import msvcrt
        try:
            fp.seek(0)
            msvcrt.locking(fp.fileno(), msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
    else:
        import fcntl
        try:
            fcntl.flock(fp.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass


@contextmanager
def sqlite_write_lock(timeout: float = DEFAULT_TIMEOUT):
    """串行化 SQLite 写操作。

    非 SQLite 数据库下是空操作（PostgreSQL 有自己的并发控制）。
    超时抛 SqliteWriteLockTimeout（调用方应转成中文提示）。
    """
    if connection.vendor != 'sqlite':
        yield
        return

    path = _lock_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    fp = open(path, 'a+b')
    acquired = False
    try:
        deadline = time.monotonic() + timeout
        while True:
            if _try_acquire(fp):
                acquired = True
                break
            if time.monotonic() >= deadline:
                raise SqliteWriteLockTimeout(
                    f'等待数据库写锁超时（{timeout:.0f} 秒），请稍后重试。'
                )
            time.sleep(POLL_INTERVAL)
        yield
    finally:
        if acquired:
            _release(fp)
        fp.close()
