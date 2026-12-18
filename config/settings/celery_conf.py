"""
Celery configuration - queues, routes, and beat schedule.
"""

from __future__ import annotations

import os
from datetime import timedelta

from celery.schedules import crontab
from kombu import Queue

from .base import ARENA_LOW_POPULATION_MODE, TIME_ZONE, env
from .database import (
    REDIS_BROKER_URL,
    REDIS_PASSWORD,
    REDIS_RESULT_URL,
    REDIS_SOCKET_CONNECT_TIMEOUT,
    REDIS_SOCKET_TIMEOUT,
    _redis_url_with_password,
)

# Cron schedules are expressed in the player-facing business timezone. Celery
# still stores/serializes instants in UTC when UTC support is enabled.
CELERY_TIMEZONE = TIME_ZONE

CELERY_BROKER_URL = _redis_url_with_password(env("CELERY_BROKER_URL", REDIS_BROKER_URL), REDIS_PASSWORD)
CELERY_RESULT_BACKEND = env(
    "CELERY_RESULT_BACKEND",
    CELERY_BROKER_URL if "CELERY_BROKER_URL" in os.environ else REDIS_RESULT_URL,
)
CELERY_RESULT_BACKEND = _redis_url_with_password(CELERY_RESULT_BACKEND, REDIS_PASSWORD)
CELERY_RESULT_EXPIRES = int(env("CELERY_RESULT_EXPIRES", "3600"))
CELERY_TASK_IGNORE_RESULT = True
CELERY_TASK_STORE_EAGER_RESULT = False
CELERY_TASK_SOFT_TIME_LIMIT = max(1, int(env("CELERY_TASK_SOFT_TIME_LIMIT", "300")))
CELERY_TASK_TIME_LIMIT = max(
    CELERY_TASK_SOFT_TIME_LIMIT,
    int(env("CELERY_TASK_TIME_LIMIT", "360")),
)
# Persistent state transitions are settled by indexed timer scans instead of
# staying reserved in a worker's ETA heap for hours or days. Keep the old
# guest-specific variable as a backwards-compatible fallback for deployments
# that already defined it.
CELERY_PERSISTENT_ETA_MAX_SECONDS = max(
    0,
    int(
        env(
            "CELERY_PERSISTENT_ETA_MAX_SECONDS",
            env("CELERY_GUEST_TRAINING_ETA_MAX_SECONDS", "300"),
        )
    ),
)
CELERY_GUEST_TRAINING_ETA_MAX_SECONDS = CELERY_PERSISTENT_ETA_MAX_SECONDS

# Keep broker/result-backend waits finite. A stalled Redis must fail a task or
# health check promptly instead of consuming a worker thread indefinitely.
CELERY_BROKER_TRANSPORT_OPTIONS = {
    "socket_connect_timeout": REDIS_SOCKET_CONNECT_TIMEOUT,
    "socket_timeout": REDIS_SOCKET_TIMEOUT,
}
# Redis result backends read these top-level settings, not transport options.
CELERY_REDIS_SOCKET_CONNECT_TIMEOUT = REDIS_SOCKET_CONNECT_TIMEOUT
CELERY_REDIS_SOCKET_TIMEOUT = REDIS_SOCKET_TIMEOUT

CELERY_DEFAULT_QUEUE = env("CELERY_DEFAULT_QUEUE", "default")
CELERY_BATTLE_QUEUE = env("CELERY_BATTLE_QUEUE", "battle")
CELERY_TIMER_QUEUE = env("CELERY_TIMER_QUEUE", "timer")
CELERY_TIMER_SCAN_QUEUE = env("CELERY_TIMER_SCAN_QUEUE", "timer_scan")
CELERY_TIMER_MAINTENANCE_QUEUE = env("CELERY_TIMER_MAINTENANCE_QUEUE", "timer_maintenance")
CELERY_TIMER_SAFETY_QUEUE = env("CELERY_TIMER_SAFETY_QUEUE", "timer_safety")
CELERY_TASK_DEFAULT_QUEUE = CELERY_DEFAULT_QUEUE


def _validate_celery_queue_names(queue_names: tuple[str, ...]) -> None:
    if any(not isinstance(queue_name, str) or not queue_name.strip() for queue_name in queue_names):
        raise RuntimeError("Celery queue names must be non-empty")
    if len(queue_names) != len(set(queue_names)):
        raise RuntimeError("Celery queue names must be unique")


_CELERY_QUEUE_NAMES = (
    CELERY_DEFAULT_QUEUE,
    CELERY_BATTLE_QUEUE,
    CELERY_TIMER_QUEUE,
    CELERY_TIMER_SCAN_QUEUE,
    CELERY_TIMER_MAINTENANCE_QUEUE,
    CELERY_TIMER_SAFETY_QUEUE,
)
_validate_celery_queue_names(_CELERY_QUEUE_NAMES)

HEALTH_CHECK_CELERY_WORKERS = (
    env(
        "DJANGO_HEALTH_CHECK_CELERY_WORKERS",
        "0",
    )
    == "1"
)
# Celery broadcast inspect.ping() blocks for the full timeout window (~1s) on every
# readiness probe. Keep it opt-in now that per-queue Redis execution heartbeats and
# celery_roundtrip already verify live worker consumption without stalling web workers.
HEALTH_CHECK_CELERY_INSPECT_PING = (
    env(
        "DJANGO_HEALTH_CHECK_CELERY_INSPECT_PING",
        "0",
    )
    == "1"
)
HEALTH_CHECK_CELERY_BEAT = (
    env(
        "DJANGO_HEALTH_CHECK_CELERY_BEAT",
        "0",
    )
    == "1"
)
HEALTH_CHECK_CELERY_ROUNDTRIP = (
    env(
        "DJANGO_HEALTH_CHECK_CELERY_ROUNDTRIP",
        "0",
    )
    == "1"
)
HEALTH_CHECK_CELERY_BEAT_MAX_AGE_SECONDS = int(env("DJANGO_HEALTH_CHECK_CELERY_BEAT_MAX_AGE_SECONDS", "180"))
HEALTH_CHECK_CELERY_ROUNDTRIP_TIMEOUT_SECONDS = float(env("DJANGO_HEALTH_CHECK_CELERY_ROUNDTRIP_TIMEOUT_SECONDS", "3"))

CELERY_TASK_QUEUES = tuple(Queue(queue_name) for queue_name in _CELERY_QUEUE_NAMES)
CELERY_WORKER_HEALTH_QUEUES = _CELERY_QUEUE_NAMES
HEALTH_CHECK_WORKER_QUEUE_MAX_AGE_SECONDS = max(60, int(env("DJANGO_HEALTH_CHECK_WORKER_QUEUE_MAX_AGE_SECONDS", "180")))
CELERY_WORKER_STALL_WATCHDOG_ENABLED = env("CELERY_WORKER_STALL_WATCHDOG_ENABLED", "1") == "1"
CELERY_WORKER_STALL_WATCHDOG_QUEUES = (
    CELERY_TIMER_QUEUE,
    CELERY_TIMER_SCAN_QUEUE,
    CELERY_TIMER_MAINTENANCE_QUEUE,
    CELERY_TIMER_SAFETY_QUEUE,
)
CELERY_WORKER_STALL_WATCHDOG_STARTUP_GRACE = max(30, int(env("CELERY_WORKER_STALL_WATCHDOG_STARTUP_GRACE", "120")))
CELERY_WORKER_STALL_WATCHDOG_TIMEOUT = max(60, int(env("CELERY_WORKER_STALL_WATCHDOG_TIMEOUT", "600")))
CELERY_WORKER_STALL_WATCHDOG_FAILURES = max(2, int(env("CELERY_WORKER_STALL_WATCHDOG_FAILURES", "3")))
CELERY_WORKER_STALL_WATCHDOG_INTERVAL = max(10, int(env("CELERY_WORKER_STALL_WATCHDOG_INTERVAL", "30")))
CELERY_WORKER_STALL_WATCHDOG_SHUTDOWN_GRACE = max(30, int(env("CELERY_WORKER_STALL_WATCHDOG_SHUTDOWN_GRACE", "60")))

# 批量扫描/维护任务与单记录完成任务分开消费，避免一个慢扫描阻塞到期状态推进。
CELERY_TIMER_SCAN_TASKS = frozenset(
    {
        "accounts.scan_email_verification_deliveries",
        "gameplay.scan_arena_virtual_reserves",
        "gameplay.grow_arena_virtual_reserves",
        "gameplay.collect_arena_fill_service_outcomes",
        "gameplay.scan_world_chat_attempts",
        "trade.process_expired_listings",
        "trade.process_pending_auction_deliveries",
        "gameplay.scan_due_missions",
        "gameplay.scan_building_upgrades",
        "gameplay.scan_technology_upgrades",
        "gameplay.scan_troop_recruitments",
        "gameplay.scan_horse_productions",
        "gameplay.scan_livestock_productions",
        "gameplay.scan_smelting_productions",
        "gameplay.scan_equipment_forgings",
        "gameplay.complete_work_assignments",
        "gameplay.sync_resource_production",
        "guests.scan_training",
        "guests.scan_recruitments",
        "guests.cleanup_expired_recruitment_candidates",
        "guests.scan_passive_hp_recovery",
        "guests.scan_injury_loyalty_decay",
        "gameplay.scan_scout_records",
        "gameplay.scan_arena_tournaments",
        "gameplay.scan_arena_coop_events",
        "gameplay.scan_arena_wheel_events",
        "gameplay.scan_arena_rings",
        "gameplay.settle_seasons",
        "gameplay.scan_raid_runs",
        "gameplay.scan_resource_node_activities",
        "gameplay.sync_map_resource_nodes",
        "guilds.scan_due_raids",
        "guilds.scan_due_missions",
        "guilds.scan_cavalry_trainings",
        "guilds.process_single_guild_production",
        "guilds.tech_daily_production",
    }
)

# Low-priority or potentially long-running maintenance is isolated so it cannot
# consume the small timer-scan worker pool needed for user-facing state scans.
CELERY_TIMER_MAINTENANCE_TASKS = frozenset(
    {
        "accounts.scan_anti_alt_clusters",
        "gameplay.plan_virtual_players",
        "gameplay.roll_virtual_players",
        "gameplay.scan_virtual_player_maintenance",
        "gameplay.scan_external_strength_reconciliations",
        "gameplay.scan_virtual_player_population_demands",
        "gameplay.scan_virtual_player_growth_control",
        "gameplay.cleanup_virtual_player_safety_metrics",
        "gameplay.probe_virtual_player_quarantines",
        "gameplay.process_virtual_player_raids",
        "gameplay.execute_due_virtual_player_prisoners",
        "gameplay.cleanup_virtual_player_jail",
        "gameplay.cleanup_expired_jail_prisoners",
        "gameplay.backfill_global_mail_campaign",
        "gameplay.cleanup_old_data",
        "gameplay.decay_prisoner_loyalty",
        "guilds.cleanup_invalid_hero_pool",
        "guilds.reset_weekly_stats",
        "guilds.cleanup_old_logs",
        "guilds.settle_weekly_boss_cycles",
        "trade.refresh_shop_stock",
        "trade.settle_auction_round",
        "trade.create_auction_round",
        "gameplay.cleanup_arena_wheel_events",
        "gameplay.settle_arena_trial_cycles",
        "gameplay.settle_arena_ladder_daily",
        "gameplay.settle_arena_ladder_seasons",
        "gameplay.sync_arena_ladder_virtual_players",
    }
)

# Keep every timer task in exactly one queue group. The route map is generated
# below so adding a task cannot silently leave a stale second definition behind.
CELERY_TIMER_DEFAULT_TASKS = frozenset(
    {
        "accounts.send_email_verification_delivery",
        "gameplay.complete_mission",
        "gameplay.advance_season_expedition",
        "gameplay.complete_building_upgrade",
        "gameplay.complete_technology_upgrade",
        "gameplay.complete_troop_recruitment",
        "gameplay.complete_horse_production",
        "gameplay.complete_livestock_production",
        "gameplay.complete_smelting_production",
        "gameplay.complete_equipment_forging",
        "guests.complete_training",
        "guests.complete_recruitment",
        "guests.process_daily_loyalty",
        "gameplay.complete_scout",
        "gameplay.complete_scout_return",
        "gameplay.reconcile_arena_virtual_reserve",
        "gameplay.wake_active_arena_demands_for_population_region",
        "gameplay.retry_arena_shortage_metric",
        "gameplay.process_raid_battle",
        "gameplay.complete_raid",
        "gameplay.process_resource_node_arrival",
        "gameplay.complete_resource_node_occupation",
        "gameplay.recalculate_resource_node_occupation",
        "gameplay.finalize_resource_node_return",
        "gameplay.reconcile_external_strength_reconciliation",
        "gameplay.reconcile_virtual_player_maintenance_completion",
        "gameplay.reconcile_virtual_player_population_cell",
        "gameplay.publish_world_chat_attempt",
        "gameplay.refund_world_chat_attempt",
        "guilds.complete_guild_mission",
        "guilds.complete_guild_raid",
        "guilds.complete_cavalry_training",
    }
)

# Safety liveness and decisions have a strict one-minute cadence. Keep every
# required heartbeat and its two consumers off both ordinary timer work and
# long-running maintenance so queue delay cannot manufacture a safety gap.
CELERY_TIMER_SAFETY_TASKS = frozenset(
    {
        "core.record_celery_beat_heartbeat",
        "core.record_worker_queue_heartbeat",
        "gameplay.heartbeat_virtual_player_maintenance_attempt_emitter",
        "gameplay.heartbeat_virtual_player_h01_callback_attempt_emitter",
        "gameplay.heartbeat_virtual_player_arena_shortage_emitter",
        "gameplay.aggregate_virtual_player_safety",
        "gameplay.monitor_virtual_player_safety",
    }
)

CELERY_TASK_QUEUE_GROUPS = (
    (CELERY_BATTLE_QUEUE, frozenset({"battle.generate_report"})),
    (CELERY_TIMER_QUEUE, CELERY_TIMER_DEFAULT_TASKS),
    (CELERY_TIMER_SCAN_QUEUE, CELERY_TIMER_SCAN_TASKS),
    (CELERY_TIMER_MAINTENANCE_QUEUE, CELERY_TIMER_MAINTENANCE_TASKS),
    (CELERY_TIMER_SAFETY_QUEUE, CELERY_TIMER_SAFETY_TASKS),
)
_CELERY_TASK_NAMES = [task_name for _queue_name, task_names in CELERY_TASK_QUEUE_GROUPS for task_name in task_names]
if len(_CELERY_TASK_NAMES) != len(set(_CELERY_TASK_NAMES)):
    raise RuntimeError("Celery task queue groups must be disjoint")

CELERY_TASK_ROUTES = {
    task_name: {"queue": queue_name} for queue_name, task_names in CELERY_TASK_QUEUE_GROUPS for task_name in task_names
}

CELERY_BEAT_SCHEDULE = {
    "scan-building-upgrades": {
        "task": "gameplay.scan_building_upgrades",
        "schedule": crontab(minute="*/10"),
        "options": {"expires": 480},
    },
    "scan-due-missions": {
        "task": "gameplay.scan_due_missions",
        "schedule": crontab(minute="*/1"),
        "options": {"expires": 50},
    },
    "scan-technology-upgrades": {
        "task": "gameplay.scan_technology_upgrades",
        "schedule": crontab(minute="*/5"),
        "options": {"expires": 240},
    },
    "scan-guest-training": {
        "task": "guests.scan_training",
        # 缩短兜底扫描间隔提升到期结训与漏定时器补挂吞吐，expires=90 防止队列积压重复扫描任务。
        "schedule": crontab(minute="*/2"),
        "options": {"expires": 90},
    },
    "scan-guest-recruitments": {
        "task": "guests.scan_recruitments",
        "schedule": crontab(minute="*/5"),
        "options": {"expires": 240},
    },
    "cleanup-expired-recruitment-candidates": {
        "task": "guests.cleanup_expired_recruitment_candidates",
        "schedule": crontab(minute="*/5"),
        "options": {"expires": 240},
    },
    "scan-passive-guest-hp-recovery": {
        "task": "guests.scan_passive_hp_recovery",
        "schedule": crontab(minute="*/5"),
        "options": {"expires": 240},
    },
    "scan-injury-loyalty-decay": {
        "task": "guests.scan_injury_loyalty_decay",
        "schedule": crontab(minute="*/1"),
        "options": {"expires": 50},
    },
    "process-daily-guest-loyalty": {
        "task": "guests.process_daily_loyalty",
        "schedule": crontab(hour=0, minute=0),
    },
    "scan-troop-recruitments": {
        "task": "gameplay.scan_troop_recruitments",
        "schedule": crontab(minute="*/5"),
        "options": {"expires": 240},
    },
    "scan-horse-productions": {
        "task": "gameplay.scan_horse_productions",
        "schedule": crontab(minute="*/5"),
        "options": {"expires": 240},
    },
    "scan-livestock-productions": {
        "task": "gameplay.scan_livestock_productions",
        "schedule": crontab(minute="*/5"),
        "options": {"expires": 240},
    },
    "scan-smelting-productions": {
        "task": "gameplay.scan_smelting_productions",
        "schedule": crontab(minute="*/5"),
        "options": {"expires": 240},
    },
    "scan-equipment-forgings": {
        "task": "gameplay.scan_equipment_forgings",
        "schedule": crontab(minute="*/5"),
        "options": {"expires": 240},
    },
    "complete-work-assignments": {
        "task": "gameplay.complete_work_assignments",
        "schedule": crontab(minute="*/1"),
        "options": {"expires": 50},
    },
    "sync-resource-production": {
        "task": "gameplay.sync_resource_production",
        "schedule": crontab(minute="*/1"),
        "options": {"expires": 50},
    },
    "refresh-shop-stock": {
        "task": "trade.refresh_shop_stock",
        "schedule": crontab(hour=0, minute=0),
    },
    "guild-tech-daily-production": {
        "task": "guilds.tech_daily_production",
        "schedule": crontab(hour=0, minute=0),
    },
    "scan-guild-cavalry-trainings": {
        "task": "guilds.scan_cavalry_trainings",
        "schedule": crontab(minute="*/1"),
        "options": {"expires": 50},
    },
    "reset-guild-weekly-stats": {
        "task": "guilds.reset_weekly_stats",
        "schedule": crontab(hour=0, minute=0, day_of_week=1),
    },
    "cleanup-old-guild-logs": {
        "task": "guilds.cleanup_old_logs",
        "schedule": crontab(minute=20),
    },
    "cleanup-invalid-guild-hero-pool": {
        "task": "guilds.cleanup_invalid_hero_pool",
        "schedule": crontab(minute="*/5"),
        "options": {"expires": 240},
    },
    "scan-due-guild-missions": {
        "task": "guilds.scan_due_missions",
        "schedule": crontab(minute="*/1"),
        "options": {"expires": 50},
    },
    "scan-due-guild-raids": {
        "task": "guilds.scan_due_raids",
        "schedule": crontab(minute="*/1"),
        "options": {"expires": 50},
    },
    "scan-scout-records": {
        "task": "gameplay.scan_scout_records",
        "schedule": crontab(minute="*/5"),
        "options": {"expires": 240},
    },
    "scan-raid-runs": {
        "task": "gameplay.scan_raid_runs",
        "schedule": crontab(minute="*/5"),
        "options": {"expires": 240},
    },
    "scan-resource-node-activities": {
        "task": "gameplay.scan_resource_node_activities",
        "schedule": crontab(minute="*/1"),
        "options": {"expires": 50},
    },
    "sync-map-resource-nodes": {
        "task": "gameplay.sync_map_resource_nodes",
        "schedule": crontab(minute="*/30"),
        "options": {"expires": 1200},
    },
    "scan-arena-tournaments": {
        "task": "gameplay.scan_arena_tournaments",
        "schedule": crontab(minute="*/1"),
        "options": {"expires": 50},
    },
    "scan-arena-coop-events": {
        "task": "gameplay.scan_arena_coop_events",
        "schedule": crontab(minute="*/1"),
        "options": {"expires": 50},
    },
    "scan-arena-wheel-events": {
        "task": "gameplay.scan_arena_wheel_events",
        "schedule": timedelta(seconds=10),
        "options": {"expires": 9},
    },
    "cleanup-arena-wheel-events": {
        "task": "gameplay.cleanup_arena_wheel_events",
        "schedule": crontab(minute="*/1"),
        "options": {"expires": 50},
    },
    "scan-arena-rings": {
        "task": "gameplay.scan_arena_rings",
        "schedule": crontab(minute="*/1"),
        "options": {"expires": 50},
    },
    "settle-arena-trial-cycles": {
        "task": "gameplay.settle_arena_trial_cycles",
        "schedule": crontab(minute="*/5"),
        "options": {"expires": 240},
    },
    "settle-arena-ladder-daily": {
        "task": "gameplay.settle_arena_ladder_daily",
        "schedule": crontab(minute="*/5"),
        "options": {"expires": 240},
    },
    "settle-arena-ladder-seasons": {
        "task": "gameplay.settle_arena_ladder_seasons",
        "schedule": crontab(minute="*/10"),
        "options": {"expires": 480},
    },
    "sync-arena-ladder-virtual-players": {
        "task": "gameplay.sync_arena_ladder_virtual_players",
        "schedule": crontab(minute=15, hour="*/2"),
    },
    "settle-guild-weekly-boss-cycles": {
        "task": "guilds.settle_weekly_boss_cycles",
        "schedule": crontab(minute="*/5"),
        "options": {"expires": 240},
    },
    "settle-seasons": {
        "task": "gameplay.settle_seasons",
        "schedule": crontab(minute="*/1"),
        "options": {"expires": 50},
    },
    "scan-arena-virtual-reserves": {
        "task": "gameplay.scan_arena_virtual_reserves",
        "schedule": crontab(minute="*" if ARENA_LOW_POPULATION_MODE else "*/5"),
        "options": {"expires": 50 if ARENA_LOW_POPULATION_MODE else 240},
    },
    "grow-arena-virtual-reserves": {
        "task": "gameplay.grow_arena_virtual_reserves",
        "schedule": crontab(minute="*" if ARENA_LOW_POPULATION_MODE else "1-59/5"),
        "options": {"expires": 50 if ARENA_LOW_POPULATION_MODE else 240},
    },
    "collect-arena-fill-service-outcomes": {
        "task": "gameplay.collect_arena_fill_service_outcomes",
        "schedule": crontab(minute="*"),
        "options": {"expires": 50},
    },
    "process-expired-market-listings": {
        "task": "trade.process_expired_listings",
        "schedule": crontab(minute="*/2"),
        "options": {"expires": 90},
    },
    "process-pending-auction-deliveries": {
        "task": "trade.process_pending_auction_deliveries",
        "schedule": crontab(minute="*/1"),
        "options": {"expires": 50},
    },
    "cleanup-old-resource-events": {
        "task": "gameplay.cleanup_old_data",
        "schedule": crontab(minute=0),
    },
    "decay-prisoner-loyalty": {
        "task": "gameplay.decay_prisoner_loyalty",
        "schedule": crontab(hour=0, minute=0),
    },
    "scan-world-chat-attempts": {
        "task": "gameplay.scan_world_chat_attempts",
        "schedule": crontab(minute="*"),
        "options": {"expires": 50},
    },
    "scan-email-verification-deliveries": {
        "task": "accounts.scan_email_verification_deliveries",
        "schedule": crontab(minute="*"),
        "options": {"expires": 50},
    },
    "scan-anti-alt-clusters": {
        "task": "accounts.scan_anti_alt_clusters",
        "schedule": crontab(minute="12,42"),
        "options": {"expires": 1200},
    },
    "settle-auction-round": {
        "task": "trade.settle_auction_round",
        # 更及时地结算到期轮次，避免“拍卖已结束但长时间未到账”的体验问题。
        "schedule": crontab(minute="*/5"),
        "options": {"expires": 240},
    },
    "check-create-auction-round": {
        "task": "trade.create_auction_round",
        "schedule": crontab(hour=0, minute=10),
    },
    "record-celery-beat-heartbeat": {
        "task": "core.record_celery_beat_heartbeat",
        "schedule": crontab(minute="*"),
        "options": {"expires": 120},
    },
    "plan-virtual-players": {
        "task": "gameplay.plan_virtual_players",
        "schedule": crontab(hour=4, minute=17),
    },
    "scan-virtual-player-growth-control": {
        "task": "gameplay.scan_virtual_player_growth_control",
        "schedule": crontab(hour=4, minute=5),
    },
    "roll-virtual-players": {
        "task": "gameplay.roll_virtual_players",
        "schedule": crontab(hour="*", minute=7),
    },
    "scan-virtual-player-maintenance": {
        "task": "gameplay.scan_virtual_player_maintenance",
        "schedule": crontab(minute="*"),
        "options": {"expires": 50},
    },
    "scan-virtual-player-population-demands": {
        "task": "gameplay.scan_virtual_player_population_demands",
        "schedule": crontab(minute="*/5"),
        "options": {"expires": 240},
    },
    "scan-external-strength-reconciliations": {
        "task": "gameplay.scan_external_strength_reconciliations",
        "schedule": crontab(minute="*/5"),
        "options": {"expires": 240},
    },
    "heartbeat-virtual-player-maintenance-attempt-emitter": {
        "task": "gameplay.heartbeat_virtual_player_maintenance_attempt_emitter",
        "schedule": crontab(minute="*"),
        "options": {"expires": 50},
    },
    "heartbeat-virtual-player-h01-callback-attempt-emitter": {
        "task": "gameplay.heartbeat_virtual_player_h01_callback_attempt_emitter",
        "schedule": crontab(minute="*"),
        "options": {"expires": 50},
    },
    "heartbeat-virtual-player-arena-shortage-emitter": {
        "task": "gameplay.heartbeat_virtual_player_arena_shortage_emitter",
        "schedule": crontab(minute="*"),
        "options": {"expires": 50},
    },
    "aggregate-virtual-player-safety": {
        "task": "gameplay.aggregate_virtual_player_safety",
        "schedule": crontab(minute="*"),
        "options": {"expires": 50},
    },
    "monitor-virtual-player-safety": {
        "task": "gameplay.monitor_virtual_player_safety",
        "schedule": crontab(minute="*"),
        "options": {"expires": 50},
    },
    "cleanup-virtual-player-safety-metrics": {
        "task": "gameplay.cleanup_virtual_player_safety_metrics",
        "schedule": crontab(minute=40),
    },
    "probe-virtual-player-quarantines": {
        "task": "gameplay.probe_virtual_player_quarantines",
        "schedule": crontab(minute=45),
    },
    "cleanup-virtual-player-jail": {
        "task": "gameplay.cleanup_virtual_player_jail",
        "schedule": crontab(hour=0, minute=20),
    },
    "process-virtual-player-raids": {
        "task": "gameplay.process_virtual_player_raids",
        "schedule": crontab(minute="*/5"),
        "options": {"expires": 240},
    },
    "execute-due-virtual-player-prisoners": {
        "task": "gameplay.execute_due_virtual_player_prisoners",
        "schedule": crontab(minute="*/10"),
        "options": {"expires": 540},
    },
    "cleanup-expired-jail-prisoners": {
        "task": "gameplay.cleanup_expired_jail_prisoners",
        "schedule": crontab(minute="*/5"),
        "options": {"expires": 240},
    },
}

for _health_queue in CELERY_WORKER_HEALTH_QUEUES:
    CELERY_BEAT_SCHEDULE[f"record-worker-queue-heartbeat-{_health_queue}"] = {
        "task": "core.record_worker_queue_heartbeat",
        "schedule": crontab(minute="*"),
        "args": (_health_queue,),
        "options": {"queue": _health_queue, "expires": 120},
    }
