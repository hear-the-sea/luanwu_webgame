"""Raid battle message formatting and delivery (split from battle.py)."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ....models import RaidRun

from core.utils import safe_positive_int

from ....constants import PVPConstants
from ...utils.messages import create_message
from .loot import (
    _format_battle_rewards_description,
    _format_capture_description,
    _format_loot_description,
    _format_rescue_description,
    _format_unique_guest_loss_description,
    _format_unique_guest_march_impact_notice,
)
from .loot_protection import format_repeat_loot_protection_notice
from .troops import _normalize_mapping, _normalize_positive_int_mapping


def _send_raid_rescue_messages(run: RaidRun, rescue_payload: object) -> None:
    if not isinstance(rescue_payload, dict):
        return
    guest_name = str(rescue_payload.get("guest_name") or "").strip()
    if not guest_name:
        return

    attacker_name = getattr(run.attacker, "display_name", "对手")
    defender_name = getattr(run.defender, "display_name", "对手")
    level = safe_positive_int(rescue_payload.get("level", 0), 0)
    level_suffix = f"（{level}级）" if level > 0 else ""
    destination = str(rescue_payload.get("destination") or "").strip()

    # 满员时已发送带门客附件的「门客营救归还（待领取）」邮件，不再给进攻方发重复纯文本提醒。
    if destination in {"manor", "xiaoyao"}:
        place = "聚贤庄" if destination == "manor" else "逍遥山庄"
        create_message(
            manor=run.attacker,
            kind="system",
            title="门客营救成功通知",
            body=f"你方已从庄园「{defender_name}」的监牢中成功解救门客「{guest_name}」{level_suffix}，原等级与技能已完整保留并归入你的{place}。",
        )

    create_message(
        manor=run.defender,
        kind="system",
        title="监牢俘虏被救通知",
        body=f"你方监牢中关押的俘虏「{guest_name}」已被原属庄园「{attacker_name}」成功解救归队。",
    )


def _send_raid_capture_messages(run: RaidRun, capture_payload: object) -> None:
    if not isinstance(capture_payload, dict):
        return
    guest_name = str(capture_payload.get("guest_name") or "").strip()
    if not guest_name:
        return
    if capture_payload.get("source") == "rescue_own":
        _send_raid_rescue_messages(run, capture_payload)
        return

    loser_manor = run.defender if run.is_attacker_victory else run.attacker
    winner_manor = run.attacker if run.is_attacker_victory else run.defender
    winner_name = getattr(winner_manor, "display_name", "对手")
    loser_name = getattr(loser_manor, "display_name", "对手")
    if capture_payload.get("source") == "enemy_jail":
        create_message(
            manor=loser_manor,
            kind="system",
            title="监牢俘虏被夺通知",
            body=f"你方监牢中的俘虏「{guest_name}」已被庄园「{winner_name}」夺走并转入对方监牢。",
        )
        create_message(
            manor=winner_manor,
            kind="system",
            title="监牢俘虏夺取通知",
            body=f"你方从庄园「{loser_name}」的监牢中夺取了俘虏「{guest_name}」，已将其转入己方监牢。",
        )
        return

    returned_gear_count = safe_positive_int(capture_payload.get("returned_gear_count", 0), 0)
    gear_note = f"原穿戴 {returned_gear_count} 件装备已归还仓库" if returned_gear_count > 0 else "该门客未穿戴装备"
    create_message(
        manor=loser_manor,
        kind="system",
        title="门客被俘通知",
        body=f"你的门客「{guest_name}」已被庄园「{winner_name}」俘虏，并已被押入对方监牢（{gear_note}）。",
    )
    create_message(
        manor=winner_manor,
        kind="system",
        title="门客俘获通知",
        body=f"你方俘获了庄园「{loser_name}」的门客「{guest_name}」，已将其押入己方监牢。",
    )


def _send_raid_battle_messages(run: RaidRun) -> None:
    """发送踢馆战报消息"""
    is_victory = run.is_attacker_victory
    battle_rewards = _normalize_mapping(run.battle_rewards)
    loot_resources = _normalize_positive_int_mapping(run.loot_resources)
    loot_items = _normalize_positive_int_mapping(run.loot_items)
    battle_rewards_desc = _format_battle_rewards_description(battle_rewards)
    rescue_desc = _format_rescue_description(battle_rewards.get("rescue"))
    capture_desc = _format_capture_description(battle_rewards.get("capture"))
    third_party_capture_desc = _format_capture_description(battle_rewards.get("third_party_capture"))
    unique_guest_loss_desc = _format_unique_guest_loss_description(battle_rewards.get("unique_guest_loss"))
    defense_recovery_desc = (
        "\n\n连续受攻：本场开战前防守门客与城防耐久已回满。" if battle_rewards.get("defense_recovery") else ""
    )
    anti_farm = _normalize_mapping(battle_rewards.get("anti_farm"))
    prestige_block_reason = str(anti_farm.get("prestige_block_reason") or "")
    capture_block_reason = str(anti_farm.get("capture_block_reason") or "")

    loot_protection = _normalize_mapping(battle_rewards.get("loot_protection"))
    loot_protection_mode = str(loot_protection.get("mode") or "")
    cooldown_remaining = safe_positive_int(loot_protection.get("cooldown_remaining_seconds", 0), 0)
    # 若反小号/软隔离已将本场掠夺清零，不得同时透出“收益减半”的矛盾提示。
    if loot_protection_mode == "decay" and anti_farm.get("allow_loot") is False:
        loot_protection_desc = ""
    else:
        loot_protection_desc = format_repeat_loot_protection_notice(
            loot_protection_mode,
            cooldown_remaining_seconds=cooldown_remaining,
        )

    anti_farm_lines: list[str] = []
    emitted_repeat_loot_notice = bool(loot_protection_desc)
    emitted_soft_lock_notice = False
    shared_guild_days = int(PVPConstants.RAID_CAPTURE_SHARED_GUILD_COOLDOWN_DAYS)
    same_origin_days = int(PVPConstants.RAID_CAPTURE_SAME_ORIGIN_COOLDOWN_DAYS)
    if prestige_block_reason == "pair_daily_limit":
        if anti_farm.get("allow_loot") is True:
            anti_farm_lines.append(
                "防互刷提示：双方24小时内交手已达声望上限，本场不计声望、战斗回收、剧情进度与胜利忠诚度（掠夺与俘虏不受影响）。"
            )
        else:
            anti_farm_lines.append("防互刷提示：双方24小时内交手已达收益上限，本场不计声望、掠夺与战斗回收。")
    elif prestige_block_reason == "repeat_loot_cooldown" and not emitted_repeat_loot_notice:
        anti_farm_lines.append(
            "掠夺保护提示：目标处于战败免掠冷却中，本场未掠夺资源与物品、不计声望与战斗回收，也未新增俘获门客。"
        )
        emitted_repeat_loot_notice = True
    elif prestige_block_reason == "repeat_loot_daily_limit" and not emitted_repeat_loot_notice:
        anti_farm_lines.append(
            "掠夺保护提示：目标24小时内已达被掠上限，本场未掠夺资源与物品、不计声望与战斗回收，也未新增俘获门客。"
        )
        emitted_repeat_loot_notice = True
    elif prestige_block_reason == "soft_restriction_raid_loot_lock":
        anti_farm_lines.append("公平竞技保护提示：双方账号处于踢馆收益保护期，本场不计掠夺、声望、战斗回收与门客俘获。")
        emitted_soft_lock_notice = True

    if capture_block_reason == "shared_guild_cooldown":
        anti_farm_lines.append(
            f"门客保护提示：双方当前同处一帮或近{shared_guild_days}日内曾同帮，本场未新增俘获门客或夺取敌牢俘虏。"
        )
    elif capture_block_reason == "same_origin_cooldown":
        anti_farm_lines.append(
            f"门客保护提示：近{same_origin_days}日内已俘获或夺得过来自该庄园的门客，本场未新增俘获门客。"
        )
    elif capture_block_reason == "repeat_loot_cooldown" and not emitted_repeat_loot_notice:
        anti_farm_lines.append("门客保护提示：目标处于战败免掠冷却中，本场未新增俘获门客。")
    elif capture_block_reason == "repeat_loot_daily_limit" and not emitted_repeat_loot_notice:
        anti_farm_lines.append("门客保护提示：目标24小时内已达被掠上限，本场未新增俘获门客。")
    elif capture_block_reason == "soft_restriction_raid_loot_lock" and not emitted_soft_lock_notice:
        anti_farm_lines.append("公平竞技保护提示：双方账号处于踢馆收益保护期，本场未新增俘获门客或夺取敌牢俘虏。")

    anti_farm_desc = ("\n\n" + "\n".join(anti_farm_lines)) if anti_farm_lines else ""

    combined_capture_lines = [line for line in (capture_desc, third_party_capture_desc) if line]
    combined_capture_desc = "\n".join(combined_capture_lines)

    # 进攻方消息
    if is_victory:
        attacker_title = "踢馆战报 - 踢馆胜利"
        loot_desc = _format_loot_description(loot_resources, loot_items)
        atk_prestige_text = (
            f"+{run.attacker_prestige_change}"
            if int(run.attacker_prestige_change) > 0
            else f"{run.attacker_prestige_change}"
        )
        attacker_body = f"""对 {run.defender.display_name} 的踢馆行动取得胜利！{defense_recovery_desc}{loot_protection_desc}{anti_farm_desc}

战利品：
{loot_desc}

声望变化：{atk_prestige_text}"""
        if battle_rewards_desc:
            attacker_body += f"""

战斗回收：
{battle_rewards_desc}"""
        if rescue_desc:
            attacker_body += f"""

营救归队：
{rescue_desc}"""
        if combined_capture_desc:
            attacker_body += f"""

俘获：
{combined_capture_desc}"""
        if unique_guest_loss_desc:
            attacker_body += f"""

唯一门客损失：
{unique_guest_loss_desc}"""
    else:
        attacker_title = "踢馆战报 - 踢馆失败"
        attacker_body = f"""对 {run.defender.display_name} 的踢馆行动失败了。{defense_recovery_desc}{anti_farm_desc}

声望变化：{run.attacker_prestige_change}"""
        if combined_capture_desc:
            attacker_body += f"""

门客损失：
{combined_capture_desc}"""
        if unique_guest_loss_desc:
            attacker_body += f"""

唯一门客损失：
{unique_guest_loss_desc}"""

    create_message(
        manor=run.attacker,
        kind="battle",
        title=attacker_title,
        body=attacker_body,
        battle_report=run.battle_report,
    )

    # 防守方消息
    if is_victory:
        defender_title = "踢馆战报 - 防守失败"
        loot_desc = _format_loot_description(loot_resources, loot_items)
        defender_body = f"""来自 {run.attacker.location_display} 的 {run.attacker.display_name} 踢馆成功！{defense_recovery_desc}{loot_protection_desc}{anti_farm_desc}

掠夺损失：
{loot_desc}

声望变化：{run.defender_prestige_change}"""
        if rescue_desc:
            defender_body += f"""

监牢被救：
{rescue_desc}"""
        if combined_capture_desc:
            defender_body += f"""

门客损失：
{combined_capture_desc}"""
        if unique_guest_loss_desc:
            defender_body += f"""

唯一门客损失：
{unique_guest_loss_desc}"""
    else:
        defender_title = "踢馆战报 - 防守成功"
        def_prestige_text = (
            f"+{run.defender_prestige_change}"
            if int(run.defender_prestige_change) > 0
            else f"{run.defender_prestige_change}"
        )
        defender_body = f"""成功抵御了 {run.attacker.location_display}·{run.attacker.display_name} 的踢馆！{defense_recovery_desc}{anti_farm_desc}

声望变化：{def_prestige_text}"""
        if battle_rewards_desc:
            defender_body += f"""

战斗回收：
{battle_rewards_desc}"""
        if combined_capture_desc:
            defender_body += f"""

俘获：
{combined_capture_desc}"""
        if unique_guest_loss_desc:
            defender_body += f"""

唯一门客损失：
{unique_guest_loss_desc}"""

    create_message(
        manor=run.defender,
        kind="battle",
        title=defender_title,
        body=defender_body,
        battle_report=run.battle_report,
    )

    _send_raid_rescue_messages(run, battle_rewards.get("rescue"))
    _send_raid_capture_messages(run, battle_rewards.get("capture"))
    _send_raid_capture_messages(run, battle_rewards.get("third_party_capture"))
    if unique_guest_loss_desc:
        loser_manor = run.defender if run.is_attacker_victory else run.attacker
        unique_loss_payload = _normalize_mapping(battle_rewards.get("unique_guest_loss"))
        unique_guest_name = str(unique_loss_payload.get("guest_name") or "").strip() or "该门客"
        march_impact = _format_unique_guest_march_impact_notice(unique_loss_payload)
        body = (
            f"本次踢馆中，{unique_guest_loss_desc}。{unique_guest_name}已回归在野，其他玩家可再次使用专属招募卷轴招募。"
        )
        if march_impact:
            body = f"{body}\n\n{march_impact}"
        create_message(
            manor=loser_manor,
            kind="battle",
            title="唯一门客失去通知",
            body=body,
            battle_report=run.battle_report,
        )
