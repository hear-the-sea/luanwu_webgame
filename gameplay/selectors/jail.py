from __future__ import annotations

from collections import defaultdict
from typing import Any

from django.utils import timezone

from gameplay.constants import PVPConstants, get_raid_capture_guest_rate
from gameplay.models import JailInteractionLog
from gameplay.services.jail import list_held_prisoners, list_oath_bonds
from gameplay.services.jail_expiration import prisoner_expires_at
from gameplay.services.jail_persuasion.effects import normalize_speaker_ratio
from gameplay.services.jail_persuasion.eligibility import (
    RECRUITMENT_MODES,
    recruitment_confidence_tier,
    recruitment_offer,
)
from gameplay.services.jail_persuasion.interactions import daily_action_limit
from gameplay.services.jail_persuasion.milestones import pending_milestone
from gameplay.services.jail_persuasion.profiles import (
    METHOD_MIGHT,
    METHOD_ORDER,
    METHOD_REASON,
    get_clue_keys,
    load_jail_persuasion_profiles,
    render_copy,
)
from guests.constants import QIANNV_GUEST_KEYS
from guests.models import Guest, GuestStatus
from guests.query_utils import guest_template_rarity_rank_case

RESOURCE_COST_LABELS = {
    "silver": "银两",
    "grain": "粮食",
    "gold_bar": "根金条",
}
RESOURCE_COST_ORDER = ("silver", "grain", "gold_bar")
ARCHETYPE_LABELS = {
    "civil": "文",
    "military": "武",
}
METHOD_NOTE_LABELS = {
    "matched": "已验证·契合",
    "taboo": "已踩雷·忌讳",
    "neutral": "已试探·平淡",
    "backfire": "曾遭反噬",
    "failed": "曾未奏效",
    "untested": "尚未试探",
}
OUTCOME_LABELS = {
    "matched": "投其所好",
    "neutral": "态度松动",
    "taboo": "触犯忌讳",
    "failed": "未能奏效",
    "backfire": "反遭挫败",
    "event": "归心抉择",
    "recruited": "归附成功",
}
HISTORY_LIMIT = 8


def _format_method_cost(cost: dict[str, Any]) -> str:
    parts: list[str] = []
    for resource in RESOURCE_COST_ORDER:
        amount = int(cost.get(resource, 0) or 0)
        if amount <= 0:
            continue
        parts.append(f"{amount:,} {RESOURCE_COST_LABELS[resource]}")
    return " · ".join(parts) if parts else "无额外消耗"


def _speaker_assessment(method: str, speaker: Any, prisoner: Any) -> tuple[str, str, int]:
    if method == METHOD_REASON:
        speaker_value = int(speaker.template.base_intellect)
        prisoner_value = max(1, int(prisoner.guest_template.base_intellect))
    else:
        speaker_value = int(speaker.template.base_attack)
        prisoner_value = max(1, int(prisoner.guest_template.base_attack))
    ratio = normalize_speaker_ratio(speaker_value / prisoner_value)
    if ratio >= 1.50:
        return "dominant", "气势压制", 5
    if ratio >= 1.15:
        return "favorable", "略占上风", 4
    if ratio >= 0.85:
        return "even", "势均力敌", 3
    if ratio >= 0.70:
        return "weak", "难以奏效", 2
    return "danger", "恐遭反噬", 1


def _resolve_method_note(outcomes: set[str]) -> tuple[str, str]:
    for status in ("matched", "taboo", "neutral", "backfire", "failed"):
        if status in outcomes:
            return status, METHOD_NOTE_LABELS[status]
    return "untested", METHOD_NOTE_LABELS["untested"]


def _speaker_options(
    manor: Any,
    prisoner: Any,
    *,
    today: Any,
    idle_speakers: list[Any] | None = None,
    used_speaker_ids: set[int] | None = None,
    used_methods: set[str] | None = None,
) -> dict[str, list[dict[str, Any]]]:
    speakers = (
        idle_speakers
        if idle_speakers is not None
        else list(Guest.objects.filter(manor=manor, status=GuestStatus.IDLE).select_related("template").order_by("id"))
    )
    resolved_used_speaker_ids = (
        used_speaker_ids
        if used_speaker_ids is not None
        else set(
            JailInteractionLog.objects.filter(captor=manor, usage_date=today, speaker__isnull=False).values_list(
                "speaker_id", flat=True
            )
        )
    )
    resolved_used_methods = (
        used_methods
        if used_methods is not None
        else set(
            JailInteractionLog.objects.filter(
                prisoner=prisoner,
                captor=manor,
                usage_date=today,
                method__in=[METHOD_REASON, METHOD_MIGHT],
            ).values_list("method", flat=True)
        )
    )
    result: dict[str, list[dict[str, Any]]] = {METHOD_REASON: [], METHOD_MIGHT: []}
    for method in (METHOD_REASON, METHOD_MIGHT):
        ranked_entries: list[tuple[tuple[bool, int, int], dict[str, Any]]] = []
        for speaker in speakers:
            if method == METHOD_REASON:
                speaker_value = int(speaker.template.base_intellect)
            else:
                speaker_value = int(speaker.template.base_attack)
            tier, assessment, rank = _speaker_assessment(method, speaker, prisoner)
            available = speaker.id not in resolved_used_speaker_ids and method not in resolved_used_methods
            archetype = str(speaker.template.archetype)
            entry = {
                "id": int(speaker.id),
                "name": speaker.display_name,
                "archetype": archetype,
                "archetype_label": ARCHETYPE_LABELS.get(archetype, archetype),
                "speaker_base_value": speaker_value,
                "assessment": assessment,
                "assessment_tier": tier,
                "used_today": speaker.id in resolved_used_speaker_ids,
                "method_used_today": method in resolved_used_methods,
                "available": available,
            }
            ranked_entries.append(((not available, -rank, int(speaker.id)), entry))
        ranked_entries.sort(key=lambda item: item[0])
        result[method] = [entry for _, entry in ranked_entries]
    return result


def _serialize_pending_milestone(prisoner: Any) -> dict[str, Any] | None:
    event = pending_milestone(prisoner)
    if event is None:
        return None
    return {
        "key": event.key,
        "title": event.title,
        "prompt": event.prompt,
        "method": event.method,
        "stage": event.stage,
        "threshold": event.threshold,
        "choices": [
            {
                "key": choice.key,
                "label": choice.label,
                "hint": choice.hint,
            }
            for choice in event.choices
        ],
    }


def _method_label(profile: dict[str, Any], method: str) -> str:
    if method in profile["methods"]:
        return str(profile["methods"][method]["label"])
    if method == "milestone":
        return "归心事件"
    if method == "recruitment":
        return "归附决断"
    return method


def build_prisoner_state(
    manor: Any,
    prisoner: Any,
    *,
    today: Any | None = None,
    known_recruitment_attempted_today: bool | None = None,
    idle_speakers: list[Any] | None = None,
    used_speaker_ids: set[int] | None = None,
    known_method_outcomes: dict[str, set[str]] | None = None,
    known_used_speaker_methods_today: set[str] | None = None,
    known_recent_logs: list[Any] | None = None,
) -> dict[str, Any]:
    local_date = today or timezone.localdate()
    profile = load_jail_persuasion_profiles()
    observed = prisoner.observed_at is not None
    expires_at = prisoner_expires_at(prisoner.captured_at)
    remaining_seconds = max(0, int((expires_at - timezone.now()).total_seconds())) if expires_at else 0
    remaining_days = (remaining_seconds + 86_399) // 86_400 if remaining_seconds else 0
    interactions_today = int(prisoner.interactions_today or 0) if prisoner.interaction_date == local_date else 0
    action_limit = daily_action_limit(manor)
    clue_keys = (
        get_clue_keys(
            stance_method=str(prisoner.stance_method or ""),
            revealed_level=int(prisoner.revealed_level or 0),
            prisoner_id=int(prisoner.id),
            template_key=str(prisoner.guest_template.key),
            captured_at=prisoner.captured_at,
        )
        if observed
        else []
    )
    copy_params = {"prisoner_name": prisoner.display_name}

    method_outcomes = known_method_outcomes
    used_speaker_methods_today = known_used_speaker_methods_today
    if method_outcomes is None or used_speaker_methods_today is None:
        method_outcomes = defaultdict(set)
        used_speaker_methods_today = set()
        for log_method, log_outcome, log_date in JailInteractionLog.objects.filter(
            prisoner=prisoner,
            captor=manor,
            method__in=METHOD_ORDER,
        ).values_list("method", "outcome", "usage_date"):
            method_outcomes[str(log_method)].add(str(log_outcome))
            if log_date == local_date and log_method in {METHOD_REASON, METHOD_MIGHT}:
                used_speaker_methods_today.add(str(log_method))

    recent_logs = (
        known_recent_logs
        if known_recent_logs is not None
        else list(
            JailInteractionLog.objects.filter(prisoner=prisoner, captor=manor).order_by("-created_at", "-id")[
                :HISTORY_LIMIT
            ]
        )
    )
    history = [
        {
            "id": int(log.id),
            "method": log.method,
            "method_label": _method_label(profile, str(log.method)),
            "outcome": log.outcome,
            "outcome_label": (
                "归附未成"
                if log.method == "recruitment" and log.outcome == JailInteractionLog.Outcome.FAILED
                else OUTCOME_LABELS.get(str(log.outcome), str(log.outcome))
            ),
            "text": render_copy(log.copy_key, dict(log.copy_params or {})),
            "heart_delta": int(log.heart_after) - int(log.heart_before),
            "affinity_delta": int(log.affinity_after) - int(log.affinity_before),
            "speaker_name": log.speaker_name_snapshot,
            "speaker_loyalty_delta": (
                int(log.speaker_loyalty_after) - int(log.speaker_loyalty_before)
                if log.speaker_loyalty_before is not None and log.speaker_loyalty_after is not None
                else 0
            ),
            "created_at": log.created_at.isoformat() if log.created_at else "",
        }
        for log in recent_logs
    ]
    return_only = prisoner.guest_template.key in QIANNV_GUEST_KEYS
    offers: dict[str, dict[str, Any]] = {}
    for mode in RECRUITMENT_MODES:
        offer = recruitment_offer(prisoner, mode)
        confidence_tier, confidence_label = recruitment_confidence_tier(prisoner, mode)
        offers[mode] = {
            "mode": mode,
            "eligible": offer.eligible and not return_only,
            "gold_cost": offer.gold_cost,
            "initial_loyalty": offer.initial_loyalty,
            "starting_level": offer.starting_level,
            "reward_summary": offer.reward_summary,
            "confidence_tier": confidence_tier,
            "confidence_label": confidence_label,
            "heart_max": offer.heart_max,
            "affinity_min": offer.affinity_min,
            "label": {
                "standard": "普通收编",
                "negotiated": "权宜归附",
                "heartfelt": "心悦诚服",
            }[mode],
        }
    pending = _serialize_pending_milestone(prisoner)
    recruitment_attempted_today = known_recruitment_attempted_today
    if recruitment_attempted_today is None:
        recruitment_attempted_today = JailInteractionLog.objects.filter(
            prisoner=prisoner,
            captor=manor,
            usage_date=local_date,
            attempt_scope="recruitment",
        ).exists()

    methods_payload: dict[str, dict[str, Any]] = {}
    last_method = str(prisoner.last_method or "")
    last_streak = int(prisoner.same_method_streak or 0)
    for method in METHOD_ORDER:
        note_status, note_label = _resolve_method_note(set(method_outcomes.get(method, set())))
        streak = last_streak if last_method == method else 0
        methods_payload[method] = {
            "key": method,
            "label": profile["methods"][method]["label"],
            "cost": dict(profile["methods"][method]["cost"]),
            "cost_text": _format_method_cost(dict(profile["methods"][method]["cost"])),
            "note_status": note_status,
            "note_label": note_label,
            "streak": streak,
            "diminishing_next": streak >= 2,
            "used_today": method in used_speaker_methods_today,
        }

    return {
        "id": int(prisoner.id),
        "name": prisoner.display_name,
        "template_key": str(prisoner.guest_template.key),
        "rarity": str(prisoner.guest_template.rarity),
        "rarity_label": str(prisoner.guest_template.get_rarity_display()),
        "archetype": str(prisoner.guest_template.archetype),
        "morality": int(prisoner.guest_template.default_morality),
        "original_level": int(prisoner.original_level),
        "captured_loyalty": int(prisoner.captured_loyalty),
        "heart": int(prisoner.loyalty),
        "affinity": int(prisoner.affinity),
        "captured_at": prisoner.captured_at.isoformat() if prisoner.captured_at else "",
        "expires_at": expires_at.isoformat() if expires_at else "",
        "expires_at_display": timezone.localtime(expires_at).strftime("%Y-%m-%d %H:%M") if expires_at else "",
        "remaining_seconds": remaining_seconds,
        "remaining_days": remaining_days,
        "original_manor": getattr(getattr(prisoner, "original_manor", None), "display_name", ""),
        "observed": observed,
        "revealed_level": int(prisoner.revealed_level or 0),
        "clues": [{"key": key, "text": render_copy(key, copy_params)} for key in clue_keys],
        "daily_limit": action_limit,
        "interactions_today": interactions_today,
        "remaining_actions": max(0, action_limit - interactions_today),
        "methods": methods_payload,
        "speaker_options": _speaker_options(
            manor,
            prisoner,
            today=local_date,
            idle_speakers=idle_speakers,
            used_speaker_ids=used_speaker_ids,
            used_methods=used_speaker_methods_today,
        ),
        "pending_milestone": pending,
        "recruitment_offers": offers,
        "recruitment_attempted_today": recruitment_attempted_today,
        "history": history,
        "return_only": return_only,
        "can_interact": not return_only and observed and pending is None and interactions_today < action_limit,
    }


def build_prisoner_states(
    manor: Any,
    prisoners: list[Any],
    *,
    today: Any | None = None,
) -> list[dict[str, Any]]:
    local_date = today or timezone.localdate()
    prisoner_ids = [int(prisoner.id) for prisoner in prisoners]
    if not prisoner_ids:
        return []
    attempted_prisoner_ids = set(
        JailInteractionLog.objects.filter(
            prisoner_id__in=prisoner_ids,
            captor=manor,
            usage_date=local_date,
            attempt_scope="recruitment",
        ).values_list("prisoner_id", flat=True)
    )
    idle_speakers = list(
        Guest.objects.filter(manor=manor, status=GuestStatus.IDLE).select_related("template").order_by("id")
    )
    used_speaker_ids = set(
        JailInteractionLog.objects.filter(captor=manor, usage_date=local_date, speaker__isnull=False).values_list(
            "speaker_id", flat=True
        )
    )
    outcomes_by_prisoner: dict[int, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
    used_methods_by_prisoner: dict[int, set[str]] = defaultdict(set)
    for p_id, log_method, log_outcome, log_date in JailInteractionLog.objects.filter(
        prisoner_id__in=prisoner_ids,
        captor=manor,
        method__in=METHOD_ORDER,
    ).values_list("prisoner_id", "method", "outcome", "usage_date"):
        pid = int(p_id)
        outcomes_by_prisoner[pid][str(log_method)].add(str(log_outcome))
        if log_date == local_date and log_method in {METHOD_REASON, METHOD_MIGHT}:
            used_methods_by_prisoner[pid].add(str(log_method))
    recent_logs_by_prisoner: dict[int, list[JailInteractionLog]] = defaultdict(list)
    for log in JailInteractionLog.objects.filter(
        prisoner_id__in=prisoner_ids,
        captor=manor,
    ).order_by("-created_at", "-id"):
        bucket = recent_logs_by_prisoner[int(log.prisoner_id)]
        if len(bucket) < HISTORY_LIMIT:
            bucket.append(log)
    return [
        build_prisoner_state(
            manor,
            prisoner,
            today=local_date,
            known_recruitment_attempted_today=int(prisoner.id) in attempted_prisoner_ids,
            idle_speakers=idle_speakers,
            used_speaker_ids=used_speaker_ids,
            known_method_outcomes=outcomes_by_prisoner.get(int(prisoner.id), {}),
            known_used_speaker_methods_today=used_methods_by_prisoner.get(int(prisoner.id), set()),
            known_recent_logs=recent_logs_by_prisoner.get(int(prisoner.id), []),
        )
        for prisoner in prisoners
    ]


def get_jail_page_context(manor: Any) -> dict[str, Any]:
    prisoners = list_held_prisoners(manor)
    prisoner_states = build_prisoner_states(manor, prisoners)
    return {
        "jail_capacity": int(getattr(manor, "jail_capacity", 0) or 0),
        "prisoners": prisoners,
        "prisoner_states": prisoner_states,
        "capture_rate_percent": int(round(get_raid_capture_guest_rate() * 100)),
        "recruit_loyalty_threshold": int(PVPConstants.JAIL_RECRUIT_LOYALTY_THRESHOLD),
        "recruit_cost_gold_bar": int(PVPConstants.JAIL_RECRUIT_GOLD_BAR_COST),
    }


def get_oath_grove_page_context(manor: Any) -> dict[str, Any]:
    bonds = list_oath_bonds(manor)
    oathed_ids = {bond.guest_id for bond in bonds}
    available_guests = (
        manor.guests.select_related("template")
        .exclude(id__in=oathed_ids)
        .exclude(template__is_world_unique=True)
        .annotate(_template_rarity_rank=guest_template_rarity_rank_case("template__rarity"))
        .order_by("-_template_rarity_rank", "-level", "id")
    )
    return {
        "oath_capacity": int(getattr(manor, "oath_capacity", 0) or 0),
        "bonds": bonds,
        "available_guests": list(available_guests)[:50],
    }
