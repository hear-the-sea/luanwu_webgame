"""倩女幽魂的出征、正气与剧情结算。"""

from __future__ import annotations

import random
from copy import copy, deepcopy
from functools import lru_cache

import yaml
from django.conf import settings
from django.db import transaction

from core.exceptions import MissionGuestSelectionError
from gameplay.models import QiannvEnergyLog, QiannvProgress
from guests.constants import NING_KEY, XIAOQIAN_KEY

MISSION_KEY = "qiannv_youhun"
ENERGY_TARGET = 200


@lru_cache(maxsize=1)
def _rescue_enemy():
    with (settings.BASE_DIR / "data/qiannv_rescue.yaml").open(encoding="utf-8") as stream:
        return yaml.safe_load(stream)


def clear_qiannv_rescue_cache() -> None:
    """清理倩女幽魂抢亲敌阵配置缓存。"""
    _rescue_enemy.cache_clear()


def rescue_mission(mission):
    """只替换本次出征的敌阵，模板主键、次数、宝箱和行军时间不变。"""
    if mission.key != MISSION_KEY:
        raise MissionGuestSelectionError("仅倩女幽魂可发起抢亲")
    variant = copy(mission)
    variant.name = "倩女幽魂·枉死城抢亲"
    for field in ("enemy_guests", "enemy_troops", "enemy_technology"):
        setattr(variant, field, deepcopy(_rescue_enemy()[field]))
    return variant


def panel(manor):
    return QiannvProgress.objects.filter(manor=manor).first() or QiannvProgress(manor=manor)


def _locked_progress(manor_id):
    return QiannvProgress.objects.select_for_update().get_or_create(manor_id=manor_id)[0]


def start_rescue(run):
    """由出征事务持有庄园锁，任何校验失败均回滚本次扣费和出征。"""
    if not any(g["template_key"] == NING_KEY for g in run.guest_snapshots):
        raise MissionGuestSelectionError("抢亲必须派宁采臣出征")
    progress = _locked_progress(run.manor_id)
    if progress.xiaoqian_obtained or progress.xiaoqian_pending:
        raise MissionGuestSelectionError("已救出聂小倩，无需再次抢亲")
    if progress.rescue_run_id:
        raise MissionGuestSelectionError("已有队伍正在抢亲")
    if progress.energy < ENERGY_TARGET:
        raise MissionGuestSelectionError(
            f"浩然正气不足 {ENERGY_TARGET}（当前 {progress.energy}/{ENERGY_TARGET}），派宁采臣出战发动「浩然正气」可积攒"
        )
    progress.energy = 0
    progress.rescue_run = run
    progress.save(update_fields=["energy", "rescue_run"])


def record_energy(counts, source_key, multiplier):
    if not counts or not source_key:
        return
    with transaction.atomic():
        for manor_id in sorted(counts):
            progress = _locked_progress(manor_id)
            # 满值或抢亲期间也登记战报，防止延迟重放计入下一轮。
            if progress.xiaoqian_obtained or progress.xiaoqian_pending:
                continue
            _, created = QiannvEnergyLog.objects.get_or_create(progress=progress, source_key=source_key)
            if created and not progress.rescue_run_id and progress.energy < ENERGY_TARGET:
                progress.energy = min(ENERGY_TARGET, progress.energy + min(3, counts[manor_id]) * multiplier)
                progress.save(update_fields=["energy"])


def prepare_settlement(run):
    if getattr(run.mission, "key", None) != MISSION_KEY:
        return None
    progress = _locked_progress(run.manor_id)
    if progress.rescue_run_id == run.pk:
        # 返程时若异步战报缺失，补算也必须使用抢亲阵容。
        run.mission = rescue_mission(run.mission)
    return progress


def settle_story(run, report, progress, survivors):
    """在原任务返程事务内仅结算一次，资格按出发时的技能快照判定。"""
    from .qiannv_rewards import TIANDI_KEY, grant_or_reserve

    won = not run.is_retreating and report and report.winner == "attacker"
    events = []

    def award(role, name):
        granted = grant_or_reserve(run.manor, progress, role)
        if granted:
            events.append(f"{name}已入庄")
        elif getattr(progress, f"{role}_pending"):
            events.append(f"聚贤庄已满，已发送消息，请前往消息中心领取{name}")
        else:
            events.append(f"{name}已在庄园中")

    fields = []
    if progress.rescue_run_id == run.pk:
        fields.extend(["energy", "rescue_run"])
        progress.rescue_run = None
        if run.is_retreating:
            events.append("主动撤退，抢亲失败，正气归零")
        elif not report:
            progress.energy = ENERGY_TARGET
            events.append(f"战报异常，已返还 {ENERGY_TARGET} 正气及本次挑战次数")
        elif not won:
            events.append("抢亲失败，正气归零")
        elif any(g["template_key"] == NING_KEY and g["guest_id"] in survivors for g in run.guest_snapshots):
            events.append("抢亲成功")
            award("xiaoqian", "聂小倩")
        else:
            events.append("战斗胜利，但宁采臣阵亡，抢亲失败，正气归零")

    if won and not (progress.yan_obtained or progress.yan_pending):
        learners = {
            g["template_key"]
            for g in run.guest_snapshots
            if g["template_key"] in (NING_KEY, XIAOQIAN_KEY) and TIANDI_KEY in g["skill_keys"]
        }
        if learners and random.random() < (0.05 if len(learners) == 2 else 0.02):
            events.append("林间传来一声「乾坤借法！」")
            award("yan", "燕赤霞")

    if events:
        fields.append("last_event")
        joined_parts = [
            part if part.endswith(("。", "！", "？", "！」", "。」", "？」")) else f"{part}。" for part in events
        ]
        progress.last_event = "".join(joined_parts)
        run.story_result = progress.last_event
    if fields:
        progress.save(update_fields=fields)
