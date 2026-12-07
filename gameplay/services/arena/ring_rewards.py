"""演武台（青龙擂/白虎擂）已改为纯阵容对战测试，不再发放角斗币或春秋币奖励。

保留 `credit_coins` 兼容导出，实际实现已迁移至 `gameplay.services.arena.helpers`。
"""

from .helpers import credit_coins

__all__ = ["credit_coins"]
