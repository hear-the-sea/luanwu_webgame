from __future__ import annotations

from typing import Any

from .passive_conditions import conditions_match
from .passive_effects import apply_effect


def _trigger_chance_matches(trigger: dict[str, Any], rng: Any) -> bool:
    raw_chance = trigger.get("chance", 1.0)
    if raw_chance is None or isinstance(raw_chance, bool):
        raise AssertionError(f"invalid passive trigger chance: {raw_chance!r}")
    try:
        chance = float(raw_chance)
    except (TypeError, ValueError) as exc:
        raise AssertionError(f"invalid passive trigger chance: {raw_chance!r}") from exc

    if chance <= 0:
        return False
    if chance >= 1:
        return True
    return bool(rng.random() < chance)


def run_passives_for_timing(
    timing: str,
    *,
    actor: Any,
    target: Any,
    attacker_team: list[Any],
    defender_team: list[Any],
    round_no: int,
    event_sink: list[dict[str, Any]],
    rng: Any,
    battle_engine_version: str | None = None,
) -> None:
    skills = getattr(actor, "skills", None)
    if not skills:
        return

    context: dict[str, Any] | None = None
    for skill in skills:
        # 主动技能也可附带自身的条件转换规则，无需额外占用一个被动技能。
        kind = skill.get("kind")
        if kind != "passive" and kind != "active":
            continue
        config = skill.get("passive_config")
        if not config:
            continue
        triggers = config.get("triggers")
        if not triggers:
            continue
        skill_key: str | None = None
        skill_name: str | None = None
        for trigger in triggers:
            if trigger.get("timing") != timing:
                continue
            if context is None:
                context = {
                    "timing": timing,
                    "actor": actor,
                    "target": target,
                    "attacker_team": attacker_team,
                    "defender_team": defender_team,
                    "round_no": round_no,
                    "event_sink": event_sink,
                    "rng": rng,
                    "battle_engine_version": battle_engine_version,
                }
            if skill_key is None:
                skill_key = str(skill.get("key") or "").strip() or "__direct__"
                skill_name = str(skill.get("name") or "").strip()
            context["skill_key"] = skill_key
            context["skill_name"] = skill_name
            if not conditions_match(trigger.get("conditions") or {}, context):
                continue
            if not _trigger_chance_matches(trigger, rng):
                continue
            for effect in trigger.get("effects") or []:
                apply_effect(effect, context)
