# 兼容入口清单（2026-12 更新）

本清单只记录当前仍明确保留的兼容入口；已于 2026-12 清理退场的历史门面（`battle/simulation_core.py`、`gameplay/services/virtual_players.py`、`gameplay/services/virtual_player_population.py`、`gameplay/services/virtual_player_rules.py`、`gameplay/services/arena/virtual_reserve.py`、`gameplay/services/utils/cache_exceptions.py`、`core/utils/yaml_schema.py`、`guests/utils/attribute_growth.py`、`gameplay/views/production_helpers.py`、`gameplay/utils/loot_generator.py`、`tasks/celery.py`、`websocket/services/message_builder.py`、`gameplay/services/arena/ring_rewards.py`、`gameplay/services/pvp_runtime/protection.py`）不再保留。

原则：

- 已无仓内消费者、也无明确外部兼容需求的入口，直接删除
- 仍保留的入口必须写清责任人、内外部消费者、保留原因、退场条件和复核日期
- 新兼容层如果不能进入这份清单，就不应该合入

## 当前保留项

### `gameplay/models/__init__.py`

- 责任人：`daniel`（仓库维护者）。
- 消费者：Django app autodiscovery 与仓内大量模块（`from gameplay.models import ...`）。
- 外部消费者登记：无独立外部消费者。
- 保留原因：Django 标准模型包根导出入口。
- 退场条件：作为稳定 Django 包根入口保留；禁止继续扩展非模型聚合逻辑。
- 下次复核日期：`2027-06-30`。

### `guilds/models/__init__.py`

- 责任人：`daniel`（仓库维护者）。
- 消费者：Django app autodiscovery、帮会服务/视图/测试。
- 外部消费者登记：无独立外部消费者。
- 保留原因：Django 标准模型包根导出入口。
- 退场条件：作为稳定 Django 包根入口保留；禁止继续扩大 `__all__` 以外的聚合行为。
- 下次复核日期：`2027-06-30`。

### `gameplay/services/technology.py`

- 责任人：`daniel`（仓库维护者）。
- 消费者：视图、帮会科技联动与测试仍依赖 `gameplay.services.technology`。
- 外部消费者登记：无独立外部消费者。
- 保留原因：技术系统规则计算与运行态已拆分，后续按 Wave 2 迁移调用方后退场。
- 退场条件：将残余业务分支下沉并迁移调用方至 `technology_catalog` / `technology_runtime` / `technology_rules` 后删除。
- 下次复核日期：`2027-01-31`。

> 说明：`guests/services/recruitment.py` 经复核并非兼容壳，而是 `docs/write_model_boundaries.md` 指定的门客招募主写命令入口，已从本兼容清单移出。
