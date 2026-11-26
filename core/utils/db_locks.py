"""数据库行锁目标辅助函数。"""

from __future__ import annotations

from django.db import connection


def self_lock_targets(*extra_relations: str) -> tuple[str, ...]:
    """返回传给 ``select_for_update(of=...)`` 的锁目标。

    在支持 ``FOR UPDATE OF`` 的数据库（如 MySQL 8 / PostgreSQL）上仅锁定主表
    ``"self"``（及显式指定的关联表），避免 ``select_related()`` 附带锁定共享
    模板表或全局轮次/周期表引发跨庄园串行阻塞与死锁；在 SQLite 等不支持 ``OF``
    的数据库上返回空元组保持兼容。
    """
    if not connection.features.has_select_for_update_of:
        return ()
    return ("self", *extra_relations)
