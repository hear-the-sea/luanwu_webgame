"""
门客名册视图：列表、详情、辞退
"""

from __future__ import annotations

import logging

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.contrib.auth.mixins import LoginRequiredMixin
from django.db import DatabaseError
from django.db.models import Prefetch
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.views.decorators.http import require_POST
from django.views.generic import TemplateView

from core.config import GUEST
from core.exceptions import GameError, GuestNotFoundError
from core.utils import sanitize_error_message
from core.utils.rate_limit import rate_limit_page_get, rate_limit_redirect

from ..forms import AllocateSkillPointsForm
from ..models import GearItem, GearSlot, GuestSkill, GuestStatus, Skill
from ..query_utils import build_guest_roster_sort_options, format_guest_roster_sort_metric, normalize_guest_roster_sort
from ..services.equipment_inventory import attach_troop_device_bonus_summaries
from ..services.recruitment_queries import available_guests
from ..services.roster import dismiss_guest, switch_guest_avatar
from ..services.skills import (
    collect_non_equipment_skill_attributes,
    collect_skill_requirements,
    collect_unmet_skill_requirements,
    guest_forbids_active_skills,
    is_unforgettable_skill,
)
from ..services.vacation import get_xiaoyao_action_context
from .read_helpers import get_prepared_guest_detail_for_read, get_prepared_guest_roster_for_read

logger = logging.getLogger(__name__)
MAX_GUEST_SKILL_SLOTS = int(GUEST.MAX_SKILL_SLOTS)


def _resolve_skill_book_payload(entry) -> dict[str, str | None]:
    payload = entry.template.effect_payload
    if payload is None:
        return {"skill_key": None, "skill_name": None, "skill_description": None}
    if not isinstance(payload, dict):
        raise AssertionError(f"invalid guest roster skill_book effect_payload: {payload!r}")

    resolved: dict[str, str | None] = {}
    for field_name in ("skill_key", "skill_name", "skill_description"):
        raw_value = payload.get(field_name)
        if raw_value is None:
            resolved[field_name] = None
            continue
        if not isinstance(raw_value, str) or not raw_value.strip():
            raise AssertionError(f"invalid guest roster skill_book {field_name}: {raw_value!r}")
        resolved[field_name] = raw_value.strip()
    return resolved


def _skill_book_display_meta(entry, skill, payload: dict[str, str | None]) -> dict[str, str]:
    display_name = getattr(skill, "name", "") or payload.get("skill_name") or "未知技能"
    display_description = (
        getattr(skill, "description", "")
        or payload.get("skill_description")
        or getattr(entry.template, "description", "")
        or ""
    )
    return {
        "skill_name": display_name,
        "skill_description": display_description,
    }


def _load_guest_detail(manor, guest_pk: int):
    return get_object_or_404(
        manor.guests.select_related("template").prefetch_related(
            Prefetch(
                "gear_items",
                queryset=GearItem.objects.select_related("template").only(
                    "id",
                    "guest_id",
                    "template_id",
                    "is_bound",
                    "template__key",
                    "template__slot",
                    "template__name",
                    "template__required_level",
                    "template__base_key",
                    "template__base_name",
                    "template__rarity",
                    "template__set_key",
                    "template__set_description",
                    "template__set_bonus",
                    "template__attack_bonus",
                    "template__defense_bonus",
                    "template__extra_stats",
                ),
            ),
            Prefetch(
                "guest_skills",
                queryset=GuestSkill.objects.select_related("skill").only(
                    "id",
                    "guest_id",
                    "skill_id",
                    "learned_at",
                    "skill__key",
                    "skill__name",
                    "skill__description",
                    "skill__kind",
                    "skill__rarity",
                ),
            ),
        ),
        pk=guest_pk,
    )


def _build_gear_set_context(gear_items):
    from copy import deepcopy

    from gameplay.services.equipment_template_sync import LEGACY_EQUIPMENT_KEY_ALIASES, get_gear_set_catalog

    def base_key(key):
        return LEGACY_EQUIPMENT_KEY_ALIASES.get(key, key)

    equipped_templates = [item.template for item in gear_items]
    set_keys = {tpl.set_key for tpl in equipped_templates if getattr(tpl, "set_key", "")}
    gear_sets = []
    gear_set_map = {}
    if not set_keys:
        return gear_sets, gear_set_map

    sets_by_key, catalog_base_keys = get_gear_set_catalog()
    equipped_keys = {
        base_key(getattr(tpl, "base_key", "") or catalog_base_keys.get(tpl.key, tpl.key)) for tpl in equipped_templates
    }
    slot_labels = dict(GearSlot.choices)
    for set_key in sorted(set_keys):
        cached_set = sets_by_key.get(set_key)
        if not cached_set:
            continue
        cached_members = cached_set["members"]
        if not isinstance(cached_members, tuple) or not cached_members:
            continue
        members_payload = [
            {
                "id": member["id"],
                "key": member["key"],
                "name": member["name"],
                "slot": slot_labels.get(
                    {"jewelry": "ornament", "special": "device"}.get(
                        str(member["effect_type"]).removeprefix("equip_"),
                        str(member["effect_type"]).removeprefix("equip_"),
                    ),
                    "装备",
                ),
                "rarity": member["rarity"],
                "equipped": member["key"] in equipped_keys,
            }
            for member in cached_members
        ]
        payload = {
            "description": cached_set["description"],
            "pieces": cached_set["pieces"],
            "bonus": deepcopy(cached_set["bonus"]),
            "members": members_payload,
        }
        gear_sets.append({"key": set_key, **payload})
        gear_set_map[set_key] = payload
    return gear_sets, gear_set_map


def _build_skill_books_context(manor, guest, guest_skill_records, gear_items):
    from gameplay.models import InventoryItem, ItemTemplate
    from gameplay.utils.template_loader import get_item_template_ids_by_effect_types

    skill_books = []
    if len(guest_skill_records) >= MAX_GUEST_SKILL_SLOTS:
        return skill_books

    skill_book_template_ids = get_item_template_ids_by_effect_types((ItemTemplate.EffectType.SKILL_BOOK,))
    if not skill_book_template_ids:
        return skill_books

    skill_book_items = (
        manor.inventory_items.filter(
            template_id__in=skill_book_template_ids,
            storage_location=InventoryItem.StorageLocation.WAREHOUSE,
            quantity__gt=0,
        )
        .select_related("template")
        .only("id", "quantity", "template_id", "template__name", "template__description", "template__effect_payload")
        .order_by("template__name")
    )
    skill_key_entries = []
    for entry in skill_book_items:
        payload = _resolve_skill_book_payload(entry)
        skill_key_entries.append((entry, payload["skill_key"], payload))
    skill_keys = {skill_key for _entry, skill_key, _payload in skill_key_entries if skill_key}
    learned_skill_keys = {record.skill.key for record in guest_skill_records}
    skills = {
        skill.key: skill
        for skill in Skill.objects.filter(key__in=skill_keys).only(
            "key",
            "name",
            "description",
            "rarity",
            "kind",
            "required_level",
            "required_force",
            "required_intellect",
            "required_defense",
            "required_agility",
        )
    }
    non_equipment_attributes = collect_non_equipment_skill_attributes(guest, gear_items=gear_items) if skills else None
    for entry, key, payload in skill_key_entries:
        skill = skills.get(key)
        requirements = collect_skill_requirements(skill, guest=guest, non_equipment_attributes=non_equipment_attributes)
        unmet_requirements = collect_unmet_skill_requirements(
            guest,
            skill,
            non_equipment_attributes=non_equipment_attributes,
            learned_skill_keys=learned_skill_keys,
        )
        already_learned = bool(skill and skill.key in learned_skill_keys)
        display_meta = _skill_book_display_meta(entry, skill, payload)
        skill_books.append(
            {
                "inventory": entry,
                "skill": skill,
                "skill_key": key,
                **display_meta,
                "requirements": requirements,
                "requirements_text": "，".join(requirements),
                "unmet_requirements": unmet_requirements,
                "already_learned": already_learned,
                "can_learn": bool(skill) and not already_learned and not unmet_requirements and entry.quantity > 0,
            }
        )
    return skill_books


def _build_slot_panels(slots, equipped, slot_capacity):
    slot_panels = []
    for slot, label in slots:
        equipped_list = equipped.get(slot) or []
        capacity = slot_capacity.get(slot, 1)
        positions = [equipped_list[idx] if idx < len(equipped_list) else None for idx in range(capacity)]
        slot_panels.append(
            {
                "value": slot,
                "label": label,
                "equipped": equipped_list,
                "positions": positions,
                "options": [],
                "capacity": capacity,
            }
        )
    return slot_panels


@method_decorator(rate_limit_page_get("page_guests_roster_get"), name="get")
class RosterView(LoginRequiredMixin, TemplateView):
    template_name = "guests/roster.html"

    def get_context_data(self, **kwargs):
        from gameplay.models import InventoryItem, ItemTemplate
        from gameplay.utils.template_loader import get_item_template_ids_by_effect_types
        from guests.services.salary import bulk_check_salary_paid, get_guest_salary

        context = super().get_context_data(**kwargs)
        sort_by, sort_order = normalize_guest_roster_sort(
            self.request.GET.get("sort"),
            self.request.GET.get("order"),
        )
        manor, guests = get_prepared_guest_roster_for_read(
            self.request,
            logger=logger,
            source="guest_roster_view",
            available_guests_fn=lambda target_manor: available_guests(
                target_manor,
                sort_by=sort_by,
                sort_order=sort_order,
            ),
        )
        # 合并经验道具与药品为单次 template_id__in 精确索引点查，避免两次全仓扫描与大字段反序列化
        roster_item_template_ids = get_item_template_ids_by_effect_types(
            (ItemTemplate.EffectType.EXPERIENCE_ITEM, ItemTemplate.EffectType.MEDICINE)
        )
        exp_items: list[InventoryItem] = []
        medicine_items: list[InventoryItem] = []
        if roster_item_template_ids:
            roster_items = (
                manor.inventory_items.filter(
                    template_id__in=roster_item_template_ids,
                    storage_location=InventoryItem.StorageLocation.WAREHOUSE,
                    quantity__gt=0,
                )
                .select_related("template")
                .only("id", "quantity", "template_id", "template__name", "template__effect_type")
            )
            for item in roster_items:
                if item.template.effect_type == ItemTemplate.EffectType.EXPERIENCE_ITEM:
                    exp_items.append(item)
                elif item.template.effect_type == ItemTemplate.EffectType.MEDICINE:
                    medicine_items.append(item)

        # 合并非归闲与归闲门客 ID，单次批量查询今日工资支付状态（与 pay_all_salaries 语义一致）。
        today = timezone.localdate()
        vacation_guests = list(
            manor.guests.filter(status=GuestStatus.VACATION)
            .select_related("template")
            .only("id", "template_id", "template__rarity")
        )
        all_guest_ids = [g.id for g in guests] + [g.id for g in vacation_guests]
        paid_ids = bulk_check_salary_paid(all_guest_ids, today)

        guests_with_salary = []
        unpaid_count = 0
        total_unpaid_salary = 0
        for guest in guests:
            guest_salary = get_guest_salary(guest)
            guest_paid = guest.id in paid_ids
            if not guest_paid:
                unpaid_count += 1
                total_unpaid_salary += guest_salary
            guests_with_salary.append(
                {
                    "guest": guest,
                    "salary": guest_salary,
                    "paid_today": guest_paid,
                    "sort_metric": format_guest_roster_sort_metric(guest, sort_by),
                }
            )

        vacation_unpaid_count = 0
        for guest in vacation_guests:
            if guest.id not in paid_ids:
                unpaid_count += 1
                vacation_unpaid_count += 1
                total_unpaid_salary += get_guest_salary(guest)
        healable_count = sum(
            1
            for guest in guests
            if guest.status in {GuestStatus.IDLE, GuestStatus.INJURED} and int(guest.current_hp) < int(guest.max_hp)
        )
        medicine_quantity = sum(max(0, int(item.quantity or 0)) for item in medicine_items)

        context["manor"] = manor
        context["guests"] = guests
        context["guests_with_salary"] = guests_with_salary
        context["sort_by"] = sort_by
        context["sort_order"] = sort_order
        context["sort_options"] = build_guest_roster_sort_options(sort_by, sort_order)
        context["unpaid_count"] = unpaid_count
        context["vacation_unpaid_count"] = vacation_unpaid_count
        context["total_unpaid_salary"] = total_unpaid_salary
        context["max_guest_level"] = int(GUEST.MAX_LEVEL)
        context["healable_count"] = healable_count
        context["medicine_quantity"] = medicine_quantity
        context["exp_items"] = exp_items
        context["medicine_items"] = medicine_items
        return context


class GuestDetailView(LoginRequiredMixin, TemplateView):
    template_name = "guests/detail.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        manor, guest = get_prepared_guest_detail_for_read(
            self.request,
            self.kwargs["pk"],
            logger=logger,
            source="guest_detail_view",
            load_guest_detail_fn=_load_guest_detail,
        )
        slots = [(choice.value, choice.label) for choice in GearSlot]
        slot_capacity = {
            GearSlot.DEVICE.value: 3,
            GearSlot.ORNAMENT.value: 3,
        }
        gear_items = list(guest.gear_items.all())
        attach_troop_device_bonus_summaries(item.template for item in gear_items)
        equipped = {slot: [] for slot, _ in slots}
        for item in gear_items:
            equipped[item.template.slot].append(item)

        guest_skill_records = sorted(
            guest.guest_skills.all(),
            key=lambda record: (record.learned_at, record.id),
        )
        gear_sets, gear_set_map = _build_gear_set_context(gear_items)
        learned_skill_keys = {record.skill.key for record in guest_skill_records}
        forbids_active_skills = guest_forbids_active_skills(guest, learned_skill_keys=learned_skill_keys)
        skill_slots = []
        slot_count = max(MAX_GUEST_SKILL_SLOTS, len(guest_skill_records))
        for idx in range(slot_count):
            record = guest_skill_records[idx] if idx < len(guest_skill_records) else None
            skill_slots.append(
                {
                    "index": idx + 1,
                    "record": record,
                    "skill": record.skill if record else None,
                    "can_forget": (not is_unforgettable_skill(record.skill)) if record else False,
                    "is_suppressed": bool(
                        forbids_active_skills and record and str(record.skill.kind or "active") == "active"
                    ),
                }
            )
        from gameplay.services.qixi_magpie import get_qixi_magpie_skill_panel_context

        qixi_magpie = get_qixi_magpie_skill_panel_context(manor, guest)
        if "qn_haoran" in learned_skill_keys:
            from gameplay.services.qiannv import ENERGY_TARGET, panel

            qiannv_progress = panel(manor)
            energy = min(ENERGY_TARGET, max(0, int(qiannv_progress.energy or 0)))
            context["qiannv"] = qiannv_progress
            context["qiannv_panel"] = {
                "energy": energy,
                "target": ENERGY_TARGET,
                "percent": min(100, int(energy * 100 // ENERGY_TARGET)),
                "is_full": energy >= ENERGY_TARGET,
            }
        skill_books = _build_skill_books_context(manor, guest, guest_skill_records, gear_items)
        slot_panels = _build_slot_panels(slots, equipped, slot_capacity)
        context.update(
            {
                "guest": guest,
                "slot_panels": slot_panels,
                "slot_panels_map": {panel["value"]: panel for panel in slot_panels},
                "skill_slots": skill_slots,
                "skill_capacity": slot_count,
                "skill_count": len(guest_skill_records),
                "skill_books": skill_books,
                "qixi_magpie": qixi_magpie,
                "skill_point_form": AllocateSkillPointsForm(manor=manor, initial={"guest": guest}),
                "gear_sets": gear_sets,
                "gear_set_map": gear_set_map,
                **get_xiaoyao_action_context(manor, guest),
            }
        )
        context["skill_point_form"].fields["guest"].queryset = manor.guests.filter(pk=guest.pk)
        from .custom_guest import get_custom_guest_panel_context

        context.update(get_custom_guest_panel_context(manor, guest))
        return context


@login_required
@require_POST
@rate_limit_redirect("guest_switch_avatar", limit=20, window_seconds=60)
def switch_avatar_view(request, pk: int):
    from gameplay.services.manor.core import get_manor

    manor = get_manor(request.user)
    appearance = request.POST.get("appearance") or ""
    try:
        use_original = switch_guest_avatar(manor, pk, appearance)
    except GuestNotFoundError as exc:
        raise Http404("门客不存在") from exc
    except GameError as exc:
        messages.error(request, sanitize_error_message(exc))
    else:
        messages.success(request, "已切换为原形象" if use_original else "已切换为易容形象")
    return redirect("guests:detail", pk=pk)


@login_required
@require_POST
@rate_limit_redirect("guest_dismiss", limit=15, window_seconds=60)
def dismiss_guest_view(request, pk: int):
    from gameplay.services.manor.core import get_manor

    manor = get_manor(request.user)
    guest = get_object_or_404(manor.guests, pk=pk)

    try:
        result = dismiss_guest(guest)
    except GameError as exc:
        messages.error(request, f"辞退失败：{sanitize_error_message(exc)}")
        return redirect("guests:detail", pk=pk)
    except DatabaseError as exc:
        logger.exception(
            "Unexpected dismiss guest view database error: manor_id=%s user_id=%s guest_id=%s",
            getattr(manor, "id", None),
            getattr(request.user, "id", None),
            pk,
        )
        messages.error(request, f"辞退失败：{sanitize_error_message(exc)}")
        return redirect("guests:detail", pk=pk)

    if result.gear_summary:
        readable = "、".join(f"{name} ×{count}" if count > 1 else name for name, count in result.gear_summary.items())
        messages.success(request, f"已辞退 {result.guest_name}，装备已归还仓库（{readable}）。")
    else:
        messages.info(request, f"已辞退 {result.guest_name}。")
    return redirect("guests:roster")
