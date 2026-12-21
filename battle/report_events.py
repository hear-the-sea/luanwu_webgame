from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping
from copy import deepcopy
from typing import Any


def _iter_nested_damage_events(events: Iterable[object]) -> Iterator[Mapping[str, Any]]:
    for event in events:
        if not isinstance(event, Mapping):
            continue
        yield event
        additional_targets = event.get("additional_targets")
        if isinstance(additional_targets, list):
            yield from _iter_nested_damage_events(additional_targets)
        additional_attacks = event.get("additional_attacks")
        if isinstance(additional_attacks, list):
            yield from _iter_nested_damage_events(additional_attacks)


def iter_damage_events(rounds: Iterable[object] | None) -> Iterator[Mapping[str, Any]]:
    """Yield all attack hits, including secondary targets and troop attacks."""

    for battle_round in rounds or []:
        if not isinstance(battle_round, Mapping):
            continue
        events = battle_round.get("events")
        if isinstance(events, list):
            yield from _iter_nested_damage_events(events)


def troop_phase_skill(attack: object, action: object = None, round_priority: object = None) -> str:
    """Identify troop technology attacks; follow-up hits inherit the action phase."""
    if not isinstance(attack, Mapping) or attack.get("current_target_bonus"):
        return ""
    action = action if isinstance(action, Mapping) else attack
    if attack.get("kind", action.get("kind")) != "troop":
        return ""
    from battle.troops import load_troop_templates_from_yaml
    from core.game_data.technology import get_troop_class_for_key

    actor_key = attack.get("actor_template_key", action.get("actor_template_key"))
    actor_name = attack.get("actor", action.get("actor"))
    # 旧战报没有模板键，按配置中的名称恢复兵种；不因自带先攻误判科技。
    if not actor_key:
        actor_key = next(
            (key for key, template in load_troop_templates_from_yaml().items() if template["label"] == actor_name),
            "",
        )
    troop_class = get_troop_class_for_key(actor_key)
    phase = attack.get("priority_phase", action.get("priority_phase", round_priority))
    priority = attack.get("priority", action.get("priority"))
    # 弓系额外远程回合显示凤舞九天，普通先攻回合（全额伤害）显示先攻齐射。
    if troop_class == "gong":
        if priority == -2 and phase == -2:
            return "凤舞九天"
        if priority in (-2, -1) and phase == -1:
            return "先攻齐射"
    if troop_class == "jian" and priority == -1 and phase == -1:
        return "驭剑之术"
    return ""


def report_event_side(event: object, action: object = None, *, target: bool = False) -> str:
    """Resolve battle sides from immutable event snapshots, including older logs."""
    event = event if isinstance(event, Mapping) else {}
    action = action if isinstance(action, Mapping) else {}
    if target:
        state = event.get("target_state")
        if isinstance(state, Mapping) and state.get("side") in ("attacker", "defender"):
            return str(state["side"])
    for source in (event, action):
        side = source.get("side")
        for state_key in ("actor_state", "unit_state"):
            state = source.get(state_key)
            if side not in ("attacker", "defender") and isinstance(state, Mapping):
                side = state.get("side")
        if side in ("attacker", "defender"):
            if target:
                return "defender" if side == "attacker" else "attacker"
            return str(side)
    return ""


def _merge_bloodthirsty_recovery(row: dict[str, Any]) -> dict[str, Any]:
    """将同次出手的扣血与追加目标说明合并，只修改展示副本。"""
    recoveries = row.get("action_recovery_events_before") or []
    if not any(recovery.get("effect") == "嗜血狂怒" and recovery.get("lost") for recovery in recoveries):
        return row
    row = deepcopy(row)
    recoveries = row["action_recovery_events_before"]
    for recovery in list(recoveries):
        if recovery.get("effect") != "嗜血狂怒" or not recovery.get("lost"):
            continue
        groups = [(recoveries, row)] + [
            (attack.get("passive_events_before") or [], attack) for attack in _iter_nested_damage_events([row])
        ]
        for passives, attack in groups:
            match = next(
                (
                    passive
                    for passive in passives
                    if (
                        passive.get("effect") == "嗜血狂怒"
                        and passive.get("unit") == recovery.get("unit")
                        and passive is not recovery
                        and passive.get("message")
                        in {
                            "随机追加目标",
                            "当前目标追加伤害",
                            "本次攻击追加真实伤害",
                            "对当前目标追加真实伤害",
                            "随机追加一名目标造成真实伤害",
                        }
                        and (report_event_side(passive, attack) or report_event_side(row))
                        == report_event_side(recovery, row)
                    )
                ),
                None,
            )
            if match is not None:
                lost = recovery["lost"]
                recovery.update(match)
                recovery["lost"] = lost
                if passives is not recoveries and isinstance(attack, dict):
                    attack["passive_damage_source"] = "嗜血狂怒"
                passives.remove(match)
                break
    return row


def secondary_attack_kind(attack: object, parent: object = None, round_priority: object = None) -> str:
    """按所属攻击段识别技能波及与被动追加目标，避免将普通攻击写成波及。"""
    if not isinstance(attack, Mapping):
        return "normal"
    parent = parent if isinstance(parent, Mapping) else {}
    if attack.get("current_target_bonus") or attack.get("passive_damage_source") == "嗜血狂怒":
        return "passive"
    if any(passive.get("effect") == "嗜血狂怒" for passive in (attack.get("passive_events_before") or [])):
        return "passive"
    phase = attack.get("attack_phase", parent.get("attack_phase"))
    if phase == "normal":
        return "normal"
    if (
        phase == "burst"
        or attack.get("skills")
        or parent.get("skills")
        or troop_phase_skill(attack, parent, round_priority)
    ):
        return "skill"
    return "normal"


def _is_liangzhu_hit_reaction_event(event: Mapping[str, Any]) -> bool:
    if event.get("type") != "passive":
        return False
    if event.get("skill_label") == "主动技能":
        return False
    effect = str(event.get("effect") or "")
    if effect in {"梁祝·化蝶", "闭月"}:
        return True
    if effect == "长亭相护":
        return event.get("skill_label") == "护持效果" or bool(event.get("lost"))
    if effect == "化蝶·情切" and "分担伤害" in str(event.get("message") or event.get("detail_message") or ""):
        return True
    return False


def _find_preceding_attack_for_reaction(result: list[dict[str, Any]]) -> dict[str, Any] | None:
    """回溯寻找触发受击反应的最近一条攻击事件（跳过同次攻击弹出的 hit_taken/attack_after 被动）。"""
    for candidate in reversed(result):
        if candidate.get("type") == "passive" and candidate.get("skill_label") != "主动技能":
            continue
        if candidate.get("type") in (None, "attack") and not candidate.get("status"):
            return candidate
        return None
    return None


def _resolve_biyue_reaction_attach_target(previous: dict[str, Any], row: Mapping[str, Any]) -> dict[str, Any]:
    """为「闭月」受击反应精确匹配触发它的命中项，避免多目标 AOE 错挂到其他目标下方。"""
    unit_name = str(row.get("unit") or "")
    is_alone_invalidation = "立即失效" in str(row.get("message") or row.get("detail_message") or "")
    additional_attacks = previous.get("additional_attacks")
    additional_targets = previous.get("additional_targets")

    if not is_alone_invalidation and unit_name:
        if isinstance(additional_attacks, list):
            for sub in reversed(additional_attacks):
                if isinstance(sub, dict) and unit_name in (sub.get("target"), sub.get("actor")):
                    return sub
        if unit_name in (previous.get("target"), previous.get("actor")):
            return previous
        if isinstance(additional_targets, list):
            for sub in reversed(additional_targets):
                if isinstance(sub, dict) and unit_name in (sub.get("target"), sub.get("actor")):
                    return sub

    if isinstance(additional_attacks, list) and additional_attacks and isinstance(additional_attacks[-1], dict):
        return additional_attacks[-1]
    if isinstance(additional_targets, list) and additional_targets and isinstance(additional_targets[-1], dict):
        return additional_targets[-1]
    return previous


def prepare_passive_display_events(
    events: Iterable[dict[str, Any]],
    *,
    copy_events: bool = True,
) -> list[dict[str, Any]]:
    """将受击被动留在对应攻击下方，区分生效提示与实际反震结算。"""
    result: list[dict[str, Any]] = []
    merged_any = False
    for event in events:
        if not isinstance(event, dict):
            continue
        row = dict(event) if copy_events else event
        if row.get("type") == "passive" and row.get("effect") == "乾坤大挪移":
            state = row.get("unit_state") or {}
            if state.get("current") == 0 or state.get("status") == "empty":
                merged_any = True
                continue
            legacy_hit_notice = row.get("message") == "卸力反震"
            if legacy_hit_notice:
                row["message"] = "卸力蓄势，后续受击时反震"
            previous = result[-1] if result else None
            if (
                legacy_hit_notice
                and previous
                and previous.get("target") == row.get("unit")
                and previous.get("type") in (None, "attack")
                and report_event_side(previous, target=True) == report_event_side(row)
            ):
                previous["passive_events_after"] = [*previous.get("passive_events_after", []), row]
                merged_any = True
                continue
        if _is_liangzhu_hit_reaction_event(row):
            previous = _find_preceding_attack_for_reaction(result)
            if previous is not None:
                if row.get("effect") == "闭月":
                    attach_target = _resolve_biyue_reaction_attach_target(previous, row)
                else:
                    additional_attacks = previous.get("additional_attacks")
                    additional_targets = previous.get("additional_targets")
                    if (
                        isinstance(additional_attacks, list)
                        and additional_attacks
                        and isinstance(additional_attacks[-1], dict)
                    ):
                        attach_target = additional_attacks[-1]
                    elif (
                        row.get("effect") == "梁祝·化蝶"
                        and isinstance(additional_targets, list)
                        and additional_targets
                        and isinstance(additional_targets[-1], dict)
                    ):
                        attach_target = additional_targets[-1]
                    else:
                        attach_target = previous
                attach_target["passive_events_after"] = [*attach_target.get("passive_events_after", []), row]
                merged_any = True
                continue
        for key in ("additional_targets", "additional_attacks", "passive_events_before", "passive_events_after"):
            if isinstance(row.get(key), list):
                row[key] = prepare_passive_display_events(row[key], copy_events=copy_events)
        result.append(row)
    if merged_any:
        for order_no, row in enumerate(result, start=1):
            if "order" in row:
                row["order"] = order_no
    return result


_QIZHENG_SUPPORT_EFFECTS = frozenset({"奇正相生·出奇", "奇正相生·守正"})


def _is_inline_support_event(event: Mapping[str, Any]) -> bool:
    return event.get("type") == "passive" and event.get("skill_label") == "主动技能"


def _support_event_caster(event: Mapping[str, Any]) -> tuple[Any, str]:
    source_guest_id = event.get("source_guest_id")
    source_actor = str(event.get("source_actor") or "").strip()
    if not source_actor:
        message = str(event.get("message") or "")
        if message.startswith("由 ") and " 施展：" in message:
            source_actor = message[2 : message.index(" 施展：")].strip()
        elif event.get("effect") not in _QIZHENG_SUPPORT_EFFECTS:
            source_actor = str(event.get("unit") or "").strip()
    return source_guest_id, source_actor


def _normalize_support_active_entry(event: Mapping[str, Any]) -> dict[str, Any]:
    row = dict(event)
    message = str(row.get("message") or "")
    if not row.get("detail_message"):
        if message.startswith("由 ") and " 施展：" in message:
            row["detail_message"] = message.split(" 施展：", 1)[1]
        elif message.startswith("标记 ") and "（" in message:
            target_part, rest = message[3:].split("（", 1)
            row.setdefault("target_name", target_part.strip())
            row["detail_message"] = f"施加策印（{rest}"
        elif message.startswith("刷新 ") and " 的策印并保留更强印记（" in message:
            target_part, rest = message[3:].split(" 的策印并保留更强印记（", 1)
            row.setdefault("target_name", target_part.strip())
            row["detail_message"] = f"刷新策印并保留更强印记（{rest}"
        elif message.startswith("刷新 ") and " 的策印（" in message:
            target_part, rest = message[3:].split(" 的策印（", 1)
            row.setdefault("target_name", target_part.strip())
            row["detail_message"] = f"刷新策印（{rest}"
    return row


def _matches_support_caster(attack: Mapping[str, Any], source_guest_id: Any, source_actor: str) -> bool:
    attack_guest_id = attack.get("actor_guest_id")
    if source_guest_id is not None and attack_guest_id is not None:
        return source_guest_id == attack_guest_id
    return bool(source_actor and attack.get("actor") == source_actor)


def group_inline_support_events(
    events: Iterable[dict[str, Any]],
    *,
    copy_events: bool = True,
) -> list[dict[str, Any]]:
    """将旧战报中独立的辅助主动技能（策印合击、奇正相生）归并到施法者行动条内，并规范化内联展示字段。"""
    rows = list(events)
    attached: dict[int, list[dict[str, Any]]] = {}
    removed: set[int] = set()
    has_existing_inline = False
    for index, event in enumerate(rows):
        if not has_existing_inline and isinstance(event.get("support_active_events_before"), list):
            has_existing_inline = True
        if index in removed or not _is_inline_support_event(event):
            continue
        source_guest_id, source_actor = _support_event_caster(event)
        side = report_event_side(event)
        if source_guest_id is None and not source_actor:
            continue
        batch_indices = [index]
        scan = index + 1
        while scan < len(rows):
            candidate = rows[scan]
            candidate_side = report_event_side(candidate)
            if side and candidate_side and side != candidate_side:
                break
            if _is_inline_support_event(candidate):
                cand_guest_id, cand_actor = _support_event_caster(candidate)
                if (source_guest_id is not None and cand_guest_id == source_guest_id) or (
                    source_actor and cand_actor == source_actor
                ):
                    batch_indices.append(scan)
                    scan += 1
                    continue
                break
            if (
                candidate.get("type") == "passive"
                and candidate.get("skill_label") != "主动技能"
                and source_actor
                and candidate.get("unit") == source_actor
            ):
                scan += 1
                continue
            if (
                candidate.get("type") in (None, "attack")
                and not candidate.get("status")
                and _matches_support_caster(candidate, source_guest_id, source_actor)
            ):
                attached.setdefault(scan, []).extend(_normalize_support_active_entry(rows[i]) for i in batch_indices)
                removed.update(batch_indices)
            break

    if not removed and not has_existing_inline:
        return [dict(event) for event in rows] if copy_events else rows

    grouped: list[dict[str, Any]] = []
    for index, event in enumerate(rows):
        if index in removed:
            continue
        if copy_events:
            row = {**event, "order": len(grouped) + 1} if removed else dict(event)
        else:
            row = event
            if removed:
                row["order"] = len(grouped) + 1
        existing_inline = row.get("support_active_events_before")
        normalized_existing = (
            [_normalize_support_active_entry(item) for item in existing_inline if isinstance(item, Mapping)]
            if isinstance(existing_inline, list)
            else []
        )
        merged_inline = [*attached.get(index, ()), *normalized_existing]
        if merged_inline:
            row["support_active_events_before"] = merged_inline
        grouped.append(row)
    return grouped


def group_action_recovery_events(events: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """将行动前恢复和嗜血狂怒并入本次出手；只处理展示副本，保留原始战斗日志。"""
    rows = list(events)
    attached: dict[int, list[dict[str, Any]]] = {}
    removed: set[int] = set()
    for index, event in enumerate(rows):
        if index in removed:
            continue
        if not (
            (event.get("type") == "heal" and event.get("effect") == "五气朝元")
            or (event.get("type") == "passive" and event.get("effect") in {"绝处逢生", "嗜血狂怒"})
        ):
            continue
        unit = event.get("unit")
        side = report_event_side(event)
        if not unit:
            continue
        for action_index in range(index + 1, len(rows)):
            following = rows[action_index]
            following_side = report_event_side(following)
            if side and following_side and side != following_side:
                break
            if (
                following.get("type") in ("heal", "passive")
                and following.get("unit") == unit
                and following.get("skill_label") != "主动技能"
            ):
                continue
            if (
                following.get("type") in (None, "attack")
                and not following.get("status")
                and following.get("actor") == unit
            ):
                attached.setdefault(action_index, []).extend(dict(row) for row in rows[index:action_index])
                removed.update(range(index, action_index))
            break
    if not removed:
        return rows

    grouped: list[dict[str, Any]] = []
    for index, event in enumerate(rows):
        if index in removed:
            continue
        row = {**event, "order": len(grouped) + 1}
        if index in attached:
            recoveries: list[dict[str, Any]] = []
            for recovery in attached[index]:
                if recoveries and recovery.get("effect") == recoveries[-1].get("effect") == "绝处逢生":
                    previous = recoveries[-1]
                    healed = previous.get("healed", 0) + recovery.get("healed", 0)
                    previous.update(recovery)
                    previous["healed"] = healed
                else:
                    recoveries.append(recovery)
            row["action_recovery_events_before"] = recoveries
        grouped.append(_merge_bloodthirsty_recovery(row))
    return grouped


def reflect_effect_name(attack: Mapping[str, Any]) -> str:
    """优先显示结算时记录的反伤来源；旧门客战报使用通用反震名称。"""
    name = str(attack.get("reflect_effect") or "").strip()
    if name:
        return name
    target_state = attack.get("target_state") or {}
    if isinstance(target_state, Mapping) and target_state.get("kind") == "troop":
        return "护身剑罡"
    if (
        attack.get("target_template_key")
        or attack.get("target_guest_id")
        or attack.get("target_is_boss")
        or (isinstance(target_state, Mapping) and target_state.get("kind") == "guest")
    ):
        return "反震"
    return "护身剑罡"


def counter_effect_name(attack: Mapping[str, Any]) -> str:
    """优先显示结算时记录的反击来源；未指定时沿用通用反戈一击。"""
    name = str(attack.get("counter_effect") or "").strip()
    return name or "反戈一击"
