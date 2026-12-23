from __future__ import annotations

from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime
from typing import Any

from django.core.exceptions import ValidationError
from django.db import models, router, transaction
from django.db.models.deletion import ProtectedError
from django.db.models.signals import pre_delete
from django.dispatch import receiver
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from core.fields import WebPImageField
from core.game_data.troop_device_bonus_display import format_raw_troop_device_bonus
from gameplay.item_categories import (
    ITEM_CATEGORY_CHOICES,
    ITEM_SUBCATEGORY_BY_KEY,
    ITEM_SUBCATEGORY_CHOICES,
    LEGACY_MISSION_CHEST_ITEM_KEYS,
    SUBCATEGORY_TO_CATEGORY,
    get_category_label,
    get_full_category_label,
    get_subcategory_label,
    resolve_item_taxonomy,
)
from guests.utils.set_bonus_parser import (
    format_set_bonus_entry_texts,
    iter_set_bonus_stat_pairs,
    parse_set_bonus_entries,
)

from .manor import ResourceType

_PREVALIDATED_MESSAGE_DELETIONS: ContextVar[frozenset[tuple[str, int]]] = ContextVar(
    "prevalidated_message_deletions",
    default=frozenset(),
)


@contextmanager
def _allow_prevalidated_message_deletions(
    database_alias: str,
    message_ids: Iterable[int],
) -> Iterator[None]:
    allowed_deletions = _PREVALIDATED_MESSAGE_DELETIONS.get() | frozenset(
        (database_alias, message_id) for message_id in message_ids
    )
    token = _PREVALIDATED_MESSAGE_DELETIONS.set(allowed_deletions)
    try:
        yield
    finally:
        _PREVALIDATED_MESSAGE_DELETIONS.reset(token)


def _message_deletion_is_prevalidated(database_alias: str, message_id: int | None) -> bool:
    return message_id is not None and (database_alias, message_id) in _PREVALIDATED_MESSAGE_DELETIONS.get()


class ResourceEvent(models.Model):
    class Reason(models.TextChoices):
        PRODUCE = "produce", "自动产出"
        UPGRADE_COST = "upgrade_cost", "建筑/其他消耗（旧）"
        TASK_REWARD = "task_reward", "任务奖励"
        BATTLE_REWARD = "battle_reward", "战斗掉落"
        ADMIN_ADJUST = "admin_adjust", "运营调整"
        RECRUIT_COST = "recruit_cost", "门客招募"
        TRAINING_COST = "training_cost", "门客培养"
        SALARY_COST = "salary_cost", "门客工资"
        ITEM_USE = "item_use", "道具使用"
        BANK_EXCHANGE = "bank_exchange", "钱庄兑换"
        SHOP_PURCHASE = "shop_purchase", "商铺购买"
        SHOP_SELL = "shop_sell", "商铺出售"
        WORK_REWARD = "work_reward", "打工报酬"
        GUILD_DONATION = "guild_donation", "帮会捐献"
        MARKET_LISTING_FEE = "market_listing_fee", "集市挂单手续费"
        MARKET_PURCHASE = "market_purchase", "集市购买"
        MARKET_SOLD = "market_sold", "集市出售"
        ITEM_SOLD = "item_sold", "物品出售"
        BUILDING_UPGRADE = "building_upgrade", "建筑升级"
        TECH_UPGRADE = "tech_upgrade", "科技升级"
        CITY_DEFENSE_REPAIR = "city_defense_repair", "城防修复"
        RAID_LOOT_LOSS = "raid_loot_loss", "踢馆被掠夺"

    manor = models.ForeignKey("gameplay.Manor", on_delete=models.CASCADE, related_name="resource_events")
    resource_type = models.CharField(max_length=16, choices=ResourceType.choices)
    delta = models.IntegerField()
    reason = models.CharField(max_length=32, choices=Reason.choices)
    note = models.CharField(max_length=128, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "资源流水"
        verbose_name_plural = "资源流水"
        ordering = ("-created_at",)
        indexes = [
            models.Index(fields=["created_at", "id"], name="resource_event_retention_idx"),
            models.Index(fields=["manor", "-created_at"]),
            models.Index(fields=["manor", "reason", "-created_at"]),
        ]


class ItemTemplate(models.Model):
    class EffectType(models.TextChoices):
        RESOURCE_PACK = "resource_pack", "资源补给"
        RESOURCE = "resource", "资源"
        SKILL_BOOK = "skill_book", "技能书"
        EXPERIENCE_ITEM = "experience_items", "经验道具"
        MEDICINE = "medicine", "药品"
        TOOL = "tool", "道具"
        LOOT_BOX = "loot_box", "宝箱"

    key = models.SlugField(unique=True)
    name = models.CharField(max_length=64)
    description = models.TextField(blank=True)
    effect_type = models.CharField(max_length=32, choices=EffectType.choices, default=EffectType.RESOURCE_PACK)
    category = models.CharField(
        "一级分类",
        max_length=32,
        choices=ITEM_CATEGORY_CHOICES,
        default="",
        blank=True,
        db_index=True,
    )
    subcategory = models.CharField(
        "二级分类",
        max_length=32,
        choices=ITEM_SUBCATEGORY_CHOICES,
        default="",
        blank=True,
        db_index=True,
    )
    effect_payload = models.JSONField(default=dict, blank=True)
    icon = models.CharField(max_length=32, blank=True)
    image = WebPImageField(
        upload_to="items/",
        max_size=(200, 200),
        blank=True,
        null=True,
        verbose_name="物品图片",
    )
    rarity = models.CharField(max_length=16, default="gray")
    tradeable = models.BooleanField(default=False)
    default_bound = models.BooleanField("默认绑定", default=False)
    price = models.PositiveIntegerField(default=0)
    storage_space = models.PositiveIntegerField(default=1, verbose_name="占用空间")
    is_usable = models.BooleanField(default=False, verbose_name="可在仓库使用")

    class Meta:
        verbose_name = "物品模板"
        verbose_name_plural = "物品模板"
        indexes = [
            models.Index(fields=["category", "subcategory"], name="item_tpl_cat_subcat_idx"),
        ]

    def save(self, *args, **kwargs):
        update_fields = kwargs.get("update_fields")
        if update_fields is not None:
            update_fields = set(update_fields)
            kwargs["update_fields"] = update_fields
        needs_taxonomy_sync = not self.category or not self.subcategory
        if needs_taxonomy_sync and (
            update_fields is None
            or bool({"category", "subcategory", "effect_type", "effect_payload"}.intersection(update_fields))
        ):
            resolved_cat, resolved_sub = resolve_item_taxonomy(
                category=self.category,
                subcategory=self.subcategory,
                key=self.key or "",
                effect_type=self.effect_type,
                effect_payload=self.effect_payload if isinstance(self.effect_payload, dict) else None,
            )
            self.category = resolved_cat
            self.subcategory = resolved_sub
            if update_fields is not None:
                update_fields.update({"category", "subcategory"})
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return self.name

    def _resolve_taxonomy(self) -> tuple[str, str]:
        # 绝大多数持久化模板已写入合法的 (category, subcategory)，直接 O(1) 查表，
        # 避免在 defer("effect_payload") 轻量查询路径中触发对大 JSON 列的延迟回查。
        raw_cat = str(self.category or "").strip()
        raw_sub = str(self.subcategory or "").strip()
        if raw_sub in ITEM_SUBCATEGORY_BY_KEY:
            expected_cat = SUBCATEGORY_TO_CATEGORY[raw_sub]
            if not raw_cat or raw_cat == expected_cat:
                return expected_cat, raw_sub
        payload = self.effect_payload if isinstance(self.effect_payload, dict) else None
        return resolve_item_taxonomy(
            category=raw_cat,
            subcategory=raw_sub,
            key=self.key or "",
            effect_type=self.effect_type,
            effect_payload=payload,
        )

    @property
    def resolved_category(self) -> str:
        return self._resolve_taxonomy()[0]

    @property
    def resolved_subcategory(self) -> str:
        return self._resolve_taxonomy()[1]

    @property
    def category_label(self) -> str:
        return get_category_label(self.resolved_category)

    @property
    def subcategory_label(self) -> str:
        return get_subcategory_label(self.resolved_subcategory)

    @property
    def category_display(self) -> str:
        """获取面向玩家的精简种类名称（二级细分标签）。"""
        return self.subcategory_label

    @property
    def full_category_display(self) -> str:
        """获取面向玩家的完整分类名称（一级 · 二级）。"""
        return get_full_category_label(self.resolved_category, self.resolved_subcategory)

    @property
    def troop_stat_bonus_summary(self) -> str:
        if self.effect_type != "equip_device" or not isinstance(self.effect_payload, dict):
            return ""
        return format_raw_troop_device_bonus(self.effect_payload.get("troop_stat_bonus"))

    @property
    def equipment_effect_summary(self) -> str:
        if not str(self.effect_type or "").startswith("equip_") or not isinstance(self.effect_payload, dict):
            return ""
        return _equipment_summary(self.effect_payload)


MISSION_CHEST_CATEGORY_KEY = "mission_chest"
MISSION_CHEST_KEY_PREFIX = "mission_chest_"
# 宝箱化之前由任务直接发放的奖励容器，兼容玩家仓库中的历史物品。
LEGACY_MISSION_CHEST_KEYS = LEGACY_MISSION_CHEST_ITEM_KEYS

LEGACY_TOOL_EFFECT_TYPES = {
    "tool",
    "loot_box",
    "magnifying_glass",
    "peace_shield",
    "manor_rename",
    ItemTemplate.EffectType.RESOURCE_PACK,
}

ITEM_EFFECT_TYPE_LABELS = {
    MISSION_CHEST_CATEGORY_KEY: "任务宝箱",
    ItemTemplate.EffectType.RESOURCE_PACK: "资源包",
    ItemTemplate.EffectType.RESOURCE: "资源",
    ItemTemplate.EffectType.SKILL_BOOK: "技能书",
    ItemTemplate.EffectType.EXPERIENCE_ITEM: "经验",
    ItemTemplate.EffectType.MEDICINE: "药品",
    ItemTemplate.EffectType.TOOL: "道具",
    "equip_helmet": "头盔",
    "equip_armor": "衣服",
    "equip_shoes": "鞋子",
    "equip_weapon": "武器",
    "equip_mount": "坐骑",
    "equip_ornament": "饰品",
    "equip_device": "器械",
}


def normalize_item_effect_type(effect_type: str | None) -> str:
    normalized = str(effect_type or "").strip()
    if normalized in LEGACY_TOOL_EFFECT_TYPES:
        return ItemTemplate.EffectType.TOOL
    return normalized


def get_item_effect_type_label(effect_type: str | None) -> str:
    normalized = normalize_item_effect_type(effect_type)
    if normalized.startswith("equip_"):
        return ITEM_EFFECT_TYPE_LABELS.get(normalized, "装备")
    return ITEM_EFFECT_TYPE_LABELS.get(normalized, "其他")


_ITEM_EFFECT_STAT_LABELS = {
    "hp": "生命",
    "force": "武力",
    "intellect": "智力",
    "defense": "防御",
    "agility": "敏捷",
    "luck": "运势",
    "troop_capacity": "可携带护院人数",
    "attack": "攻击",
    "defense_bonus": "防御",
}


def _resource_pack_summary(payload: dict) -> str:
    labels = dict(ResourceType.choices)
    parts = [f"{labels.get(key, '未知资源')} +{amount}" for key, amount in payload.items()]
    return "、".join(parts)


def _iter_set_bonus_entries(set_bonus) -> list[tuple[int | None, dict]]:
    return iter_set_bonus_stat_pairs(set_bonus)


def _equipment_set_summary(payload: dict) -> str:
    set_desc = payload.get("set_description")
    set_bonus = payload.get("set_bonus") or {}
    if not (set_desc or set_bonus):
        return ""

    desc_text = set_desc or "套装"
    tier_summaries = []
    for entry in parse_set_bonus_entries(set_bonus):
        pieces = entry.get("pieces")
        bonus_parts = format_set_bonus_entry_texts(entry, stat_labels=_ITEM_EFFECT_STAT_LABELS)
        piece_text = f"（{pieces}件）" if pieces else ""
        if bonus_parts:
            tier_summaries.append(f"{desc_text}{piece_text}：" + "、".join(bonus_parts))
        else:
            tier_summaries.append(f"{desc_text}{piece_text}")
    if tier_summaries:
        return "；".join(tier_summaries)
    return desc_text


def _equipment_summary(payload: dict) -> str:
    parts = []
    for key, value in payload.items():
        if value is None or value == 0:
            continue
        if key in {
            "set_key",
            "set_bonus",
            "set_description",
            "troop_stat_bonus",
            "required_level",
            "equipment_base_key",
            "equipment_base_name",
            "equipment_affix",
            "equipment_attack_bonus",
            "equipment_defense_bonus",
        }:
            continue
        parts.append(f"{_ITEM_EFFECT_STAT_LABELS.get(key, '未知属性')}+{value}")

    required_level = payload.get("required_level")
    for key, label in (("equipment_attack_bonus", "攻击加成"), ("equipment_defense_bonus", "防御加成")):
        if payload.get(key):
            parts.append(f"{label}+{payload[key]}")
    if isinstance(required_level, int) and not isinstance(required_level, bool) and required_level > 1:
        parts.append(f"Lv.{required_level}")

    troop_bonus_text = format_raw_troop_device_bonus(payload.get("troop_stat_bonus"))
    if troop_bonus_text:
        parts.append(troop_bonus_text)

    set_text = _equipment_set_summary(payload)
    if set_text:
        return ("、".join(parts) + "；" if parts else "") + set_text
    return "、".join(parts) or "提升属性"


def _tool_summary(template_key: str, payload: dict) -> str:
    if template_key == "fangdajing":
        return "显现候选稀有度"
    if template_key == "junior_guest_card":
        return "随机获得灰色门客"
    if template_key == "recruitment_card":
        return "指定卡池今日招募额度 +1"
    if template_key == "recruitment_speedup_card" or payload.get("action") == "complete_recruitment":
        return "聚贤庄立即完成当前进行中的门客招募"
    if template_key == "upgrade_speedup_card" or payload.get("action") == "speedup_upgrade":
        return "减少正在升级中的建筑或科技 1 小时升级时间（每日全庄园共用限用 8 张）"
    if template_key.startswith("peace_shield_"):
        duration = payload.get("duration")
        if not duration:
            return "免战保护"
        hours = duration // 3600
        if hours % 24 == 0:
            return f"免战保护 {hours // 24} 天"
        return f"免战保护 {hours} 小时"
    if template_key == "march_order" or payload.get("action") == "march_order_boost":
        duration = payload.get("duration") or 86400
        reduction = payload.get("reduction_percent") or 20
        hours = duration // 3600
        return f"{hours}小时内个人出征时间 -{reduction}%"
    if template_key == "aladdin_magic_lamp" or payload.get("action") == "aladdin_wish_lamp":
        return "擦亮铜灯许下心愿，获得随机奖励"
    if template_key == "manor_rename_card":
        return "更换庄园名称"
    if template_key == "relocation_order":
        return "在设置页面将庄园迁移至目标地区（每次消耗 1 个，冷却 7 天）"
    if template_key == "xiaoyao_card" or payload.get("action") == "upgrade_xiaoyao_shanzhuang":
        return "逍遥山庄满10级后在建筑列表或逍遥山庄页面使用，直接提升1级并增加1处归闲居所（每次使用后下次所需数量+1）"
    if template_key == "super_guest_disguise_card":
        from guests.constants import (
            SUPER_GUEST_DISGUISE_AGILITY_BONUS,
            SUPER_GUEST_DISGUISE_FORCE_BONUS,
            SUPER_GUEST_DISGUISE_HP_BONUS,
        )

        hp_bonus = payload.get("hp_bonus") or SUPER_GUEST_DISGUISE_HP_BONUS
        force_bonus = payload.get("force_bonus") or SUPER_GUEST_DISGUISE_FORCE_BONUS
        agility_bonus = payload.get("agility_bonus") or SUPER_GUEST_DISGUISE_AGILITY_BONUS
        return (
            f"门客形象替换为吕布；生命+{hp_bonus}、武力+{force_bonus}、敏捷+{agility_bonus}"
            "（重生/被俘虏/重新招募后失效；已更换特殊形象的门客不可使用）"
        )
    if template_key == "super_guest_summon_card":
        return "随机获得一名未拥有的可招募橙色门客"
    if template_key == "guest_disguise_card":
        return "可从猴、猪、鸭头像中任选其一替换门客形象"
    if payload.get("action") == "restore_action_points":
        amount = payload.get("amount")
        return f"行动力+{amount}" if amount else "恢复行动力"
    if payload.get("action") == "synthesize_item":
        return "消耗材料合成道具"
    return "道具"


class InventoryItem(models.Model):
    class StorageLocation(models.TextChoices):
        WAREHOUSE = "warehouse", "仓库"
        TREASURY = "treasury", "藏宝阁"

    manor = models.ForeignKey("gameplay.Manor", on_delete=models.CASCADE, related_name="inventory_items")
    template = models.ForeignKey(ItemTemplate, on_delete=models.CASCADE, related_name="inventory_entries")
    quantity = models.PositiveIntegerField(default=0)
    bound_quantity = models.PositiveIntegerField("绑定数量", default=0)
    storage_location = models.CharField(
        max_length=16,
        choices=StorageLocation.choices,
        default=StorageLocation.WAREHOUSE,
        verbose_name="存储位置",
    )
    updated_at = models.DateTimeField(auto_now=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "仓库物品"
        verbose_name_plural = "仓库物品"
        unique_together = ("manor", "template", "storage_location")
        constraints = [
            models.CheckConstraint(
                condition=models.Q(bound_quantity__lte=models.F("quantity")), name="inventory_bound_lte_total"
            )
        ]
        indexes = [
            models.Index(fields=["manor", "storage_location", "quantity"], name="inventory_manor_loc_qty_idx"),
        ]

    def __str__(self) -> str:
        return f"{self.manor} - {self.template.name} x{self.quantity}"

    @property
    def unbound_quantity(self) -> int:
        return max(0, int(self.quantity) - int(self.bound_quantity))

    @property
    def effect_summary(self) -> str:
        payload = self.template.effect_payload or {}
        effect_type = self.template.effect_type
        if effect_type == ItemTemplate.EffectType.RESOURCE_PACK and payload:
            return _resource_pack_summary(payload)
        if effect_type == ItemTemplate.EffectType.SKILL_BOOK:
            skill_name = payload.get("skill_name") or "未知技能"
            return f"学习 {skill_name}"
        if effect_type and effect_type.startswith("equip_"):
            return self.template.equipment_effect_summary
        if effect_type == ItemTemplate.EffectType.MEDICINE:
            hp = payload.get("hp")
            if hp:
                return f"恢复生命 +{hp}"
            return "恢复生命"
        if effect_type == ItemTemplate.EffectType.TOOL:
            return _tool_summary(self.template.key or "", payload)
        return "无特殊效果"

    @property
    def can_use_in_warehouse(self) -> bool:
        return self.template.is_usable

    @property
    def warehouse_use_hint(self) -> str:
        if self.can_use_in_warehouse:
            return ""
        if self.template.key in {"manor_rename_card", "relocation_order"}:
            return "请在设置页面使用"
        if self.template.key == "upgrade_speedup_card":
            return "请在建筑或科技升级页面使用"
        if self.template.key == "xiaoyao_card":
            return "请在建筑列表或逍遥山庄页面使用"
        if self.template.key == "recruitment_speedup_card":
            return "请在聚贤庄招募页面使用"
        if self.template.key == "red_ruby":
            return "请在帮会页面捐献"
        return "此物品不可在仓库使用"

    @property
    def category_display(self) -> str:
        """获取物品种类显示名称"""
        return self.template.category_display

    @property
    def full_category_display(self) -> str:
        """获取物品完整分类名称（一级 · 二级）"""
        return self.template.full_category_display


AttachmentBucket = dict[str, Any]


def normalize_message_attachment_buckets(attachments: object) -> tuple[AttachmentBucket, AttachmentBucket]:
    """安全提取资源和道具附件分组，非字典分组按空处理。"""
    if not isinstance(attachments, dict):
        return {}, {}
    resources = attachments.get("resources")
    items = attachments.get("items")
    return (
        resources if isinstance(resources, dict) else {},
        items if isinstance(items, dict) else {},
    )


def normalize_bound_message_items(attachments: object) -> AttachmentBucket:
    """绑定道具使用独立分组，保留旧邮件的非绑定 items 格式。"""
    if not isinstance(attachments, dict):
        return {}
    items = attachments.get("bound_items")
    return items if isinstance(items, dict) else {}


def normalize_message_guest_return(attachments: object) -> dict[str, Any] | None:
    """提取门客归还附件数据（用于聚贤庄/逍遥山庄满员时 24 小时邮件暂存）。"""
    if not isinstance(attachments, dict):
        return None
    guest_return = attachments.get("guest_return")
    if not isinstance(guest_return, dict):
        return None
    prisoner_id = guest_return.get("prisoner_id")
    if isinstance(prisoner_id, bool) or not isinstance(prisoner_id, int) or prisoner_id <= 0:
        return None
    return guest_return


QIANNV_GUEST_ATTACHMENT_ROLES = frozenset({"xiaoqian", "yan"})


def normalize_message_qiannv_guest(attachments: object) -> dict[str, Any] | None:
    """提取倩女幽魂剧情门客待领取附件数据（聚贤庄满员时通过邮件发放）。"""
    if not isinstance(attachments, dict):
        return None
    entry = attachments.get("qiannv_guest")
    if not isinstance(entry, dict):
        return None
    role = entry.get("role")
    if not isinstance(role, str) or role not in QIANNV_GUEST_ATTACHMENT_ROLES:
        return None
    return entry


def normalize_message_hermit_guest(attachments: object) -> dict[str, Any] | None:
    """提取野外资源点奇遇隐士门客待领取附件数据。"""
    if not isinstance(attachments, dict):
        return None
    entry = attachments.get("hermit_guest")
    if not isinstance(entry, dict):
        return None
    template_key = entry.get("template_key")
    if not isinstance(template_key, str) or not template_key.strip():
        return None
    return entry


def message_hermit_guest_is_expired(attachments: object, *, now: datetime | None = None) -> bool:
    hermit_guest = normalize_message_hermit_guest(attachments)
    if not hermit_guest:
        return False
    if bool(hermit_guest.get("expired")):
        return True
    expires_at_raw = str(hermit_guest.get("expires_at") or "").strip()
    if not expires_at_raw:
        return False
    expires_at_dt = parse_datetime(expires_at_raw)
    if expires_at_dt is None or timezone.is_naive(expires_at_dt):
        return False
    current_time = now or timezone.now()
    return expires_at_dt <= current_time


def message_guest_return_is_expired(attachments: object) -> bool:
    guest_return = normalize_message_guest_return(attachments)
    return bool(guest_return and guest_return.get("expired"))


def message_has_attachments(attachments: object) -> bool:
    """仅将非空资源、道具、门客归还、剧情门客或隐士门客附件视为真实附件。"""
    resources, items = normalize_message_attachment_buckets(attachments)
    return bool(
        resources
        or items
        or normalize_bound_message_items(attachments)
        or normalize_message_guest_return(attachments)
        or normalize_message_qiannv_guest(attachments)
        or normalize_message_hermit_guest(attachments)
    )


def message_has_protected_attachments(attachments: object, *, is_claimed: bool) -> bool:
    """判断消息是否含有尚未领取、必须保护的附件资产（已过期释放的门客附件允许删除）。"""
    if is_claimed:
        return False
    resources, items = normalize_message_attachment_buckets(attachments)
    if resources or items or normalize_bound_message_items(attachments) or normalize_message_qiannv_guest(attachments):
        return True
    guest_return = normalize_message_guest_return(attachments)
    if guest_return and not guest_return.get("expired"):
        return True
    hermit_guest = normalize_message_hermit_guest(attachments)
    return bool(hermit_guest and not message_hermit_guest_is_expired(attachments))


class Message(models.Model):
    class Kind(models.TextChoices):
        BATTLE = "battle", "战报"
        SYSTEM = "system", "系统"
        REWARD = "reward", "奖励"

    manor = models.ForeignKey("gameplay.Manor", on_delete=models.CASCADE, related_name="messages")
    kind = models.CharField(max_length=16, choices=Kind.choices, default=Kind.SYSTEM)
    title = models.CharField(max_length=128)
    body = models.TextField(blank=True)
    battle_report = models.ForeignKey(
        "battle.BattleReport",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="messages",
    )
    attachments = models.JSONField("附件数据", default=dict, blank=True)
    is_claimed = models.BooleanField("已领取", default=False)
    is_deletion_protected = models.BooleanField("禁止删除", default=False, editable=False)
    is_read = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "消息"
        verbose_name_plural = "消息"
        ordering = ("-created_at",)
        indexes = [
            models.Index(fields=["manor", "is_read", "-created_at"]),
            models.Index(fields=["manor", "is_claimed"]),
            models.Index(fields=["manor", "kind", "-created_at"]),
            models.Index(
                fields=["is_deletion_protected", "created_at", "id"],
                name="message_protected_cleanup_idx",
            ),
            models.Index(
                fields=["battle_report", "manor", "-created_at"],
                name="msg_report_manor_cr_idx",
            ),
        ]

    def __str__(self) -> str:
        return f"[{self.get_kind_display()}] {self.title}"

    def save(self, *args, **kwargs):
        update_fields = kwargs.get("update_fields")
        if update_fields is not None:
            update_fields = set(update_fields)
            kwargs["update_fields"] = update_fields
        protection_inputs_are_saved = update_fields is None or bool(
            {"attachments", "is_claimed", "is_deletion_protected"}.intersection(update_fields)
        )
        if protection_inputs_are_saved:
            self.is_deletion_protected = message_has_protected_attachments(
                self.attachments,
                is_claimed=self.is_claimed,
            )
            if update_fields is not None:
                update_fields.add("is_deletion_protected")
        super().save(*args, **kwargs)

    def delete(self, using=None, keep_parents=False):
        using = using or router.db_for_write(self.__class__, instance=self)
        with transaction.atomic(using=using):
            locked_message = self.__class__._base_manager.using(using).select_for_update().filter(pk=self.pk).first()
            if locked_message is None:
                return models.Model.delete(self, using=using, keep_parents=keep_parents)
            if locked_message.has_protected_attachments:
                raise ProtectedError("未领取附件消息禁止删除", {locked_message})
            result = models.Model.delete(locked_message, using=using, keep_parents=keep_parents)

        self.pk = locked_message.pk
        return result

    @property
    def has_attachments(self) -> bool:
        """检查是否有附件"""
        return message_has_attachments(self.attachments)

    @property
    def has_protected_attachments(self) -> bool:
        """检查是否含有禁止删除的未领取附件资产。"""
        return message_has_protected_attachments(self.attachments, is_claimed=self.is_claimed)

    @property
    def has_claimable_attachments(self) -> bool:
        """检查是否含有当前仍可领取的未过期附件资产。"""
        return not self.is_claimed and self.has_protected_attachments

    @property
    def has_expired_guest_return(self) -> bool:
        """检查是否为已超 24 小时自动释放的过期门客归还附件。"""
        return not self.is_claimed and message_guest_return_is_expired(self.attachments)

    @property
    def has_expired_hermit_guest(self) -> bool:
        """检查是否为已超领取时限的过期隐士门客附件。"""
        return not self.is_claimed and message_hermit_guest_is_expired(self.attachments)

    def get_attachment_summary(self) -> str:
        """获取附件摘要，用于列表显示"""
        if not self.has_attachments:
            return ""

        parts = []
        attachments = self.attachments
        resources, items = normalize_message_attachment_buckets(attachments)
        bound_items = normalize_bound_message_items(attachments)
        guest_return = normalize_message_guest_return(attachments)
        qiannv_guest = normalize_message_qiannv_guest(attachments)
        hermit_guest = normalize_message_hermit_guest(attachments)

        if self.is_claimed and isinstance(attachments, dict):
            claimed = attachments.get("claimed")
            if isinstance(claimed, dict):
                resources, items = normalize_message_attachment_buckets(claimed)
                bound_items = normalize_bound_message_items(claimed)
                guest_return = normalize_message_guest_return(claimed) or guest_return
                qiannv_guest = normalize_message_qiannv_guest(claimed) or qiannv_guest
                hermit_guest = normalize_message_hermit_guest(claimed) or hermit_guest

        resource_labels = dict(ResourceType.choices)
        for key, amount in resources.items():
            label = resource_labels.get(key, "未知资源")
            parts.append(f"{label}×{amount}")

        # 物品数量统计
        if items:
            parts.append(f"{len(items)}种道具")
        if bound_items:
            parts.append(f"{len(bound_items)}种绑定道具")
        if guest_return:
            guest_name = str(guest_return.get("guest_name") or "门客")
            level = int(guest_return.get("level", 1) or 1)
            suffix = "（已过期释放）" if guest_return.get("expired") and not self.is_claimed else ""
            parts.append(f"门客「{guest_name}」Lv.{level}{suffix}")
        if qiannv_guest:
            guest_name = str(qiannv_guest.get("guest_name") or "门客")
            parts.append(f"门客「{guest_name}」")
        if hermit_guest:
            guest_name = str(hermit_guest.get("guest_name") or "隐士")
            if hermit_guest.get("converted_to_gift"):
                parts.append(f"高士赠礼（已拥有「{guest_name}」）")
            else:
                suffix = "（已过期）" if (bool(hermit_guest.get("expired")) or self.has_expired_hermit_guest) else ""
                parts.append(f"隐士「{guest_name}」{suffix}")

        return "、".join(parts) if parts else "附件"


@receiver(pre_delete, sender=Message, dispatch_uid="protect_unclaimed_message_attachments")
def protect_unclaimed_message_attachments(sender, instance: Message, using: str, **kwargs) -> None:
    """阻止任何 ORM 删除路径丢弃尚未领取的附件资产。"""
    if _message_deletion_is_prevalidated(using, instance.pk):
        return
    locked_message = (
        sender._base_manager.using(using)
        .select_for_update()
        .only("attachments", "is_claimed", "kind", "title")
        .filter(pk=instance.pk)
        .first()
    )
    if locked_message is not None and locked_message.has_protected_attachments:
        raise ProtectedError("未领取附件消息禁止删除", {locked_message})


def _validate_attachment_bucket(value, bucket_name: str) -> None:
    if value is None:
        return
    if not isinstance(value, dict):
        raise ValidationError({bucket_name: f"{bucket_name} 必须为对象"})

    for key, amount in value.items():
        if not isinstance(key, str) or not key.strip():
            raise ValidationError({bucket_name: f"{bucket_name} 的 key 必须为非空字符串"})
        if isinstance(amount, (bool, float)):
            raise ValidationError({bucket_name: f"{bucket_name}.{key} 必须为整数"})
        try:
            normalized_amount = int(amount)
        except (TypeError, ValueError):
            raise ValidationError({bucket_name: f"{bucket_name}.{key} 必须为整数"}) from None
        if normalized_amount <= 0:
            raise ValidationError({bucket_name: f"{bucket_name}.{key} 必须大于 0"})


class GlobalMailCampaign(models.Model):
    key = models.SlugField("活动标识", max_length=64, unique=True)
    kind = models.CharField(max_length=16, choices=Message.Kind.choices, default=Message.Kind.REWARD)
    title = models.CharField("标题", max_length=128)
    body = models.TextField("正文", blank=True)
    attachments = models.JSONField("附件数据", default=dict, blank=True)
    is_active = models.BooleanField("启用", default=True, db_index=True)
    start_at = models.DateTimeField("开始时间", null=True, blank=True, db_index=True)
    end_at = models.DateTimeField("结束时间", null=True, blank=True, db_index=True)
    created_at = models.DateTimeField("创建时间", auto_now_add=True)
    updated_at = models.DateTimeField("更新时间", auto_now=True)

    class Meta:
        verbose_name = "全服邮件活动"
        verbose_name_plural = "全服邮件活动"
        ordering = ("-created_at",)
        indexes = [
            models.Index(fields=["is_active", "start_at", "end_at"], name="global_mail_active_idx"),
        ]

    def __str__(self) -> str:
        return f"{self.key} - {self.title}"

    def clean(self) -> None:
        super().clean()

        if self.start_at and self.end_at and self.end_at < self.start_at:
            raise ValidationError({"end_at": "结束时间不能早于开始时间"})

        attachments = self.attachments or {}
        if not isinstance(attachments, dict):
            raise ValidationError({"attachments": "附件数据必须为对象"})

        resources = attachments.get("resources", {})
        items = attachments.get("items", {})
        _validate_attachment_bucket(resources, "resources")
        _validate_attachment_bucket(items, "items")
        _validate_attachment_bucket(attachments.get("bound_items", {}), "bound_items")

    def is_active_at(self, dt=None) -> bool:
        if not self.is_active:
            return False
        if dt is None:
            from django.utils import timezone

            dt = timezone.now()
        if self.start_at and dt < self.start_at:
            return False
        if self.end_at and dt > self.end_at:
            return False
        return True


class GlobalMailDelivery(models.Model):
    campaign = models.ForeignKey(
        "gameplay.GlobalMailCampaign",
        on_delete=models.CASCADE,
        related_name="deliveries",
        verbose_name="活动",
    )
    manor = models.ForeignKey(
        "gameplay.Manor",
        on_delete=models.CASCADE,
        related_name="global_mail_deliveries",
        verbose_name="庄园",
    )
    message = models.ForeignKey(
        "gameplay.Message",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="global_mail_deliveries",
        verbose_name="消息",
    )
    created_at = models.DateTimeField("投递时间", auto_now_add=True)

    class Meta:
        verbose_name = "全服邮件投递记录"
        verbose_name_plural = "全服邮件投递记录"
        constraints = [
            models.UniqueConstraint(fields=["campaign", "manor"], name="uniq_global_mail_campaign_manor"),
        ]
        indexes = [
            models.Index(fields=["campaign", "-created_at"], name="global_mail_deliver_c_idx"),
            models.Index(fields=["manor", "-created_at"], name="global_mail_deliver_m_idx"),
        ]

    def __str__(self) -> str:
        return f"{self.campaign.key} -> {self.manor.display_name}"


class LuanwuShopDailyPurchase(models.Model):
    """乱舞商城商品每日限购计数（按服务器自然日 00:00 重置）。"""

    manor = models.ForeignKey(
        "gameplay.Manor",
        on_delete=models.CASCADE,
        related_name="luanwu_shop_daily_purchases",
        verbose_name="庄园",
    )
    product_key = models.CharField("商品标识", max_length=64)
    purchase_date = models.DateField("购买日期")
    purchased_quantity = models.PositiveIntegerField("当日已购份数", default=0)
    updated_at = models.DateTimeField("更新时间", auto_now=True)

    class Meta:
        verbose_name = "乱舞商城每日限购记录"
        verbose_name_plural = "乱舞商城每日限购记录"
        constraints = [
            models.UniqueConstraint(
                fields=["manor", "product_key", "purchase_date"],
                name="luanwu_shop_daily_manor_product_date_uniq",
            ),
        ]
        indexes = [
            models.Index(fields=["manor", "purchase_date"], name="luanwu_daily_manor_date_idx"),
        ]

    def __str__(self) -> str:
        return f"{self.manor_id}:{self.product_key}@{self.purchase_date}x{self.purchased_quantity}"


class UpgradeSpeedupDailyUsage(models.Model):
    """建筑与科技加速卡每日使用计数（全庄园共用，按服务器自然日 00:00 重置）。"""

    manor = models.ForeignKey(
        "gameplay.Manor",
        on_delete=models.CASCADE,
        related_name="upgrade_speedup_daily_usages",
        verbose_name="庄园",
    )
    usage_date = models.DateField("使用日期")
    used_quantity = models.PositiveIntegerField("当日已用张数", default=0)
    updated_at = models.DateTimeField("更新时间", auto_now=True)

    class Meta:
        verbose_name = "建筑科技加速卡每日使用记录"
        verbose_name_plural = "建筑科技加速卡每日使用记录"
        constraints = [
            models.UniqueConstraint(
                fields=["manor", "usage_date"],
                name="upgrade_speedup_daily_manor_date_uniq",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.manor_id}@{self.usage_date}x{self.used_quantity}"


class ItemExchangeRecord(models.Model):
    """仓库多选兑换道具的每庄园累计兑换次数记录（如瑞雪铃铛限量兑换绑定春秋币）。"""

    manor = models.ForeignKey(
        "gameplay.Manor",
        on_delete=models.CASCADE,
        related_name="item_exchange_records",
        verbose_name="庄园",
    )
    source_item_key = models.SlugField("源道具标识", max_length=64)
    option_key = models.SlugField("兑换项标识", max_length=64)
    exchanged_count = models.PositiveIntegerField("已兑换次数", default=0)
    updated_at = models.DateTimeField("更新时间", auto_now=True)

    class Meta:
        verbose_name = "道具兑换累计记录"
        verbose_name_plural = "道具兑换累计记录"
        constraints = [
            models.UniqueConstraint(
                fields=["manor", "source_item_key", "option_key"],
                name="item_exchange_manor_src_opt_uniq",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.manor_id}:{self.source_item_key}:{self.option_key}x{self.exchanged_count}"
