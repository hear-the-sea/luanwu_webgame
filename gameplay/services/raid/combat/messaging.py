"""Raid battle message formatting and delivery (split from battle.py)."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ....models import RaidRun

from ...utils.messages import create_message
from .loot import (
    _format_battle_rewards_description,
    _format_capture_description,
    _format_loot_description,
    _format_unique_guest_loss_description,
    _format_unique_guest_march_impact_notice,
)
from .troops import _normalize_mapping, _normalize_positive_int_mapping


def _send_raid_capture_messages(run: RaidRun, capture_payload: object) -> None:
    capture_desc = _format_capture_description(capture_payload)
    if not capture_desc:
        return

    loser_manor = run.defender if run.is_attacker_victory else run.attacker
    winner_manor = run.attacker if run.is_attacker_victory else run.defender
    winner_name = getattr(winner_manor, "display_name", "对手")
    loser_name = getattr(loser_manor, "display_name", "对手")
    if isinstance(capture_payload, dict) and capture_payload.get("source") == "enemy_jail":
        create_message(
            manor=loser_manor,
            kind="battle",
            title="监牢俘虏被夺通知",
            body=f"本次踢馆防守失败，{winner_name} 从你的监牢夺取了一名俘虏。\n\n{capture_desc}",
            battle_report=run.battle_report,
        )
        create_message(
            manor=winner_manor,
            kind="battle",
            title="监牢俘虏夺取通知",
            body=f"本次踢馆进攻获胜，你从 {loser_name} 的监牢夺取了一名俘虏，已将其转入己方监牢。\n\n{capture_desc}",
            battle_report=run.battle_report,
        )
        return

    create_message(
        manor=loser_manor,
        kind="battle",
        title="门客被俘通知",
        body=f"""在本次踢馆战斗中，你方门客已被 {winner_name} 俘获，并已被押入对方监牢。

{capture_desc}""",
        battle_report=run.battle_report,
    )
    create_message(
        manor=winner_manor,
        kind="battle",
        title="门客俘获通知",
        body=f"""在本次踢馆战斗中，你方俘获了 {loser_name} 的门客，并已将其押入己方监牢。

{capture_desc}""",
        battle_report=run.battle_report,
    )


def _send_raid_battle_messages(run: RaidRun) -> None:
    """发送踢馆战报消息"""
    is_victory = run.is_attacker_victory
    battle_rewards = _normalize_mapping(run.battle_rewards)
    loot_resources = _normalize_positive_int_mapping(run.loot_resources)
    loot_items = _normalize_positive_int_mapping(run.loot_items)
    battle_rewards_desc = _format_battle_rewards_description(battle_rewards)
    capture_desc = _format_capture_description(battle_rewards.get("capture"))
    unique_guest_loss_desc = _format_unique_guest_loss_description(battle_rewards.get("unique_guest_loss"))
    defense_recovery_desc = (
        "\n\n连续受攻：本场开战前防守门客与城防耐久已回满。" if battle_rewards.get("defense_recovery") else ""
    )

    # 进攻方消息
    if is_victory:
        attacker_title = "踢馆战报 - 踢馆胜利"
        loot_desc = _format_loot_description(loot_resources, loot_items)
        attacker_body = f"""对 {run.defender.display_name} 的踢馆行动取得胜利！{defense_recovery_desc}

战利品：
{loot_desc}

声望变化：+{run.attacker_prestige_change}"""
        # 胜利方获得战斗通用奖励
        if battle_rewards_desc:
            attacker_body += f"""

战斗回收：
{battle_rewards_desc}"""
        if capture_desc:
            attacker_body += f"""

俘获：
{capture_desc}"""
        if unique_guest_loss_desc:
            attacker_body += f"""

唯一门客损失：
{unique_guest_loss_desc}"""
    else:
        attacker_title = "踢馆战报 - 踢馆失败"
        attacker_body = f"""对 {run.defender.display_name} 的踢馆行动失败了。{defense_recovery_desc}

声望变化：{run.attacker_prestige_change}"""
        if capture_desc:
            attacker_body += f"""

损失：
{capture_desc}"""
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
        defender_body = f"""来自 {run.attacker.location_display} 的 {run.attacker.display_name} 踢馆成功！{defense_recovery_desc}

损失：
{loot_desc}

声望变化：{run.defender_prestige_change}"""
        if capture_desc:
            defender_body += f"""

损失：
{capture_desc}"""
        if unique_guest_loss_desc:
            defender_body += f"""

唯一门客损失：
{unique_guest_loss_desc}"""
    else:
        defender_title = "踢馆战报 - 防守成功"
        defender_body = f"""成功抵御了来自 {run.attacker.location_display} 的 {run.attacker.display_name} 的踢馆！{defense_recovery_desc}

声望变化：+{run.defender_prestige_change}"""
        # 防守方胜利时获得战斗通用奖励
        if battle_rewards_desc:
            defender_body += f"""

战斗回收：
{battle_rewards_desc}"""
        if capture_desc:
            defender_body += f"""

俘获：
{capture_desc}"""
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

    _send_raid_capture_messages(run, battle_rewards.get("capture"))
    if unique_guest_loss_desc:
        loser_manor = run.defender if run.is_attacker_victory else run.attacker
        march_impact = _format_unique_guest_march_impact_notice(battle_rewards.get("unique_guest_loss"))
        body = f"本次踢馆中，{unique_guest_loss_desc}。吕布已回归在野，其他玩家可再次使用专属召唤卷轴招募。"
        if march_impact:
            body = f"{body}\n\n{march_impact}"
        create_message(
            manor=loser_manor,
            kind="battle",
            title="唯一门客失去通知",
            body=body,
            battle_report=run.battle_report,
        )
