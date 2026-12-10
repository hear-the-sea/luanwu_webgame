from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from django.db import models
from django.db.models.query_utils import DeferredAttribute
from django.utils import timezone

from core.fields import WebPImageField

from .report_compaction import compact_rounds_for_storage, compress_rounds_payload, decompress_rounds_payload

_UNSET = object()


class _CompressedRoundsDescriptor(DeferredAttribute):
    """透明读写 BattleReport.rounds：新战报以 zlib 二进制落库，兼容旧 JSON 战报。"""

    def __get__(self, instance: Any, cls: type | None = None) -> Any:
        if instance is None:
            return self
        if getattr(instance, "_raw_rounds_access", False):
            return super().__get__(instance, cls)
        raw_rounds = super().__get__(instance, cls)
        if raw_rounds:
            return raw_rounds
        if "rounds_compressed" in instance.__dict__:
            compressed = instance.__dict__.get("rounds_compressed")
        elif instance.pk is not None:
            compressed = getattr(instance, "rounds_compressed")
        else:
            compressed = None
        if not compressed:
            return raw_rounds if raw_rounds is not None else []
        cache_entry = instance.__dict__.get("_rounds_decompressed_cache")
        if cache_entry is not None and (cache_entry[0] is compressed or cache_entry[0] == compressed):
            # 外部取得可变 list 后可能执行就地 append/clear，失效锁外预编码快路径以确保下次 save() 同步改动。
            instance.__dict__.pop("_rounds_storage_prepared", None)
            return cache_entry[1]
        decompressed = decompress_rounds_payload(compressed)
        instance.__dict__["_rounds_decompressed_cache"] = (compressed, decompressed)
        instance.__dict__.pop("_rounds_storage_prepared", None)
        return decompressed

    def __set__(self, instance: Any, value: Any) -> None:
        instance.__dict__["rounds"] = value
        instance.__dict__.pop("_rounds_decompressed_cache", None)
        instance.__dict__.pop("_rounds_storage_prepared", None)
        instance.__dict__.pop("_rounds_compacted", None)
        if not getattr(instance, "_initializing_rounds", False):
            # 业务显式覆盖 rounds 时失效旧压缩载荷，待 save() 重新编码。
            instance.__dict__["rounds_compressed"] = None


class TroopTemplate(models.Model):
    """兵种模板"""

    key = models.SlugField(unique=True, verbose_name="兵种标识")
    name = models.CharField(max_length=64, verbose_name="兵种名称")
    description = models.TextField(blank=True, verbose_name="描述")
    base_attack = models.PositiveIntegerField(default=30, verbose_name="基础攻击")
    base_defense = models.PositiveIntegerField(default=20, verbose_name="基础防御")
    base_hp = models.PositiveIntegerField(default=80, verbose_name="基础生命")
    speed_bonus = models.PositiveIntegerField(default=10, verbose_name="速度加成")
    priority = models.IntegerField(default=0, verbose_name="显示优先级")
    default_count = models.PositiveIntegerField(default=120, verbose_name="默认数量")
    avatar = WebPImageField(
        upload_to="troops/",
        max_size=(300, 300),
        blank=True,
        null=True,
        verbose_name="兵种形象",
    )

    class Meta:
        verbose_name = "兵种模板"
        verbose_name_plural = "兵种模板"
        ordering = ["priority", "key"]

    def __str__(self) -> str:
        return self.name


class BattleReport(models.Model):
    RESULT_CHOICES = [
        ("attacker", "进攻方胜利"),
        ("defender", "防守方胜利"),
        ("draw", "平局"),
    ]

    manor = models.ForeignKey("gameplay.Manor", on_delete=models.CASCADE, related_name="battle_reports")
    opponent_name = models.CharField(max_length=64)
    battle_type = models.CharField(max_length=32, default="skirmish")
    attacker_team = models.JSONField(default=list)
    attacker_troops = models.JSONField(default=dict)
    attacker_city_defenses = models.JSONField(default=list)
    attacker_equipment_bonuses = models.JSONField(default=list)
    defender_team = models.JSONField(default=list)
    defender_troops = models.JSONField(default=dict)
    defender_city_defenses = models.JSONField(default=list)
    defender_equipment_bonuses = models.JSONField(default=list)
    rounds = models.JSONField(default=list)
    rounds_compressed = models.BinaryField(null=True, blank=True, editable=False)
    losses = models.JSONField(default=dict)
    drops = models.JSONField(default=dict)
    winner = models.CharField(max_length=16, choices=RESULT_CHOICES)
    starts_at = models.DateTimeField()
    completed_at = models.DateTimeField()
    created_at = models.DateTimeField(auto_now_add=True)
    seed = models.PositiveIntegerField(default=0)
    rng_version = models.PositiveSmallIntegerField(default=0)
    battle_engine_version = models.CharField(max_length=16, default="legacy")

    class Meta:
        verbose_name = "战报"
        verbose_name_plural = "战报"
        ordering = ("-created_at",)
        indexes = [
            models.Index(fields=["created_at", "id"], name="battle_report_retention_idx"),
            models.Index(fields=["manor", "-created_at"], name="battlereport_manor_cr_idx"),
        ]

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self.__dict__["_initializing_rounds"] = True
        try:
            super().__init__(*args, **kwargs)
        finally:
            self.__dict__.pop("_initializing_rounds", None)

    def refresh_from_db(
        self,
        using: str | None = None,
        fields: Iterable[str] | None = None,
        from_queryset: Any = None,
    ) -> None:
        normalized_fields = list(fields) if fields is not None else None
        refreshing_rounds = normalized_fields is None or (
            "rounds" in normalized_fields or "rounds_compressed" in normalized_fields
        )
        if normalized_fields is not None and refreshing_rounds:
            if "rounds" not in normalized_fields:
                normalized_fields.append("rounds")
            if "rounds_compressed" not in normalized_fields:
                normalized_fields.append("rounds_compressed")

        if refreshing_rounds:
            self.__dict__.pop("_rounds_decompressed_cache", None)
            self.__dict__.pop("_rounds_storage_prepared", None)
            self.__dict__.pop("_rounds_compacted", None)
        self.__dict__["_initializing_rounds"] = True
        self.__dict__["_raw_rounds_access"] = True
        try:
            if from_queryset is not None:
                super().refresh_from_db(using=using, fields=normalized_fields, from_queryset=from_queryset)
            else:
                super().refresh_from_db(using=using, fields=normalized_fields)
            if refreshing_rounds:
                compressed = self.__dict__.get("rounds_compressed")
                loaded_rounds = self.__dict__.get("rounds")
                if compressed and loaded_rounds:
                    # refresh_from_db 从临时实例复制字段时会触发解压；回归紧凑内存布局。
                    self.__dict__["_rounds_decompressed_cache"] = (compressed, loaded_rounds)
                    self.__dict__["rounds"] = []
        finally:
            self.__dict__.pop("_raw_rounds_access", None)
            self.__dict__.pop("_initializing_rounds", None)

    def prepare_rounds_for_storage(self) -> None:
        """在进入数据库行锁前完成战报回合裁剪与 zlib 压缩，减少事务持锁时间。"""
        if self.__dict__.get("_rounds_storage_prepared"):
            return
        has_in_memory_rounds = bool(self.__dict__.get("rounds")) or ("_rounds_decompressed_cache" in self.__dict__)
        if not has_in_memory_rounds:
            if "rounds" in self.__dict__ and not self.__dict__.get("rounds_compressed"):
                self.__dict__["rounds"] = []
                self.__dict__["rounds_compressed"] = None
            self.__dict__["_rounds_storage_prepared"] = True
            return
        effective_rounds = self.rounds
        if isinstance(effective_rounds, list) and not self.__dict__.get("_rounds_compacted"):
            effective_rounds = compact_rounds_for_storage(effective_rounds)
        compressed = compress_rounds_payload(effective_rounds)
        self.__dict__["rounds_compressed"] = compressed
        self.__dict__["rounds"] = []
        self.__dict__["_rounds_compacted"] = True
        self.__dict__["_rounds_storage_prepared"] = True
        if compressed is not None:
            self.__dict__["_rounds_decompressed_cache"] = (compressed, effective_rounds)
        else:
            self.__dict__.pop("_rounds_decompressed_cache", None)

    def save(self, *args: Any, **kwargs: Any) -> None:
        raw_update_fields = kwargs.get("update_fields")
        update_fields = list(raw_update_fields) if raw_update_fields is not None else None
        sync_rounds = update_fields is None or ("rounds" in update_fields)
        if not sync_rounds:
            if update_fields is not None:
                kwargs["update_fields"] = update_fields
            self.__dict__["_raw_rounds_access"] = True
            try:
                super().save(*args, **kwargs)
            finally:
                self.__dict__.pop("_raw_rounds_access", None)
            return

        if update_fields is not None:
            if "rounds_compressed" not in update_fields:
                update_fields.append("rounds_compressed")
            kwargs["update_fields"] = update_fields

        prev_raw_rounds = self.__dict__.get("rounds", _UNSET)
        prev_compressed = self.__dict__.get("rounds_compressed", _UNSET)
        prev_cache = self.__dict__.get("_rounds_decompressed_cache", _UNSET)
        prev_prepared = self.__dict__.get("_rounds_storage_prepared", _UNSET)
        prev_compacted = self.__dict__.get("_rounds_compacted", _UNSET)
        restore_cache: tuple[bytes, Any] | None = None

        already_prepared = bool(
            self.__dict__.get("_rounds_storage_prepared")
            and not self.__dict__.get("rounds")
            and (
                self.__dict__.get("rounds_compressed") is not None or "_rounds_decompressed_cache" not in self.__dict__
            )
        )
        if already_prepared:
            existing_cache = self.__dict__.get("_rounds_decompressed_cache")
            if isinstance(existing_cache, tuple) and len(existing_cache) == 2:
                restore_cache = existing_cache
        else:
            has_in_memory_rounds = bool(self.__dict__.get("rounds")) or ("_rounds_decompressed_cache" in self.__dict__)
            if has_in_memory_rounds:
                effective_rounds = self.rounds
                if isinstance(effective_rounds, list) and not self.__dict__.get("_rounds_compacted"):
                    effective_rounds = compact_rounds_for_storage(effective_rounds)
                compressed = compress_rounds_payload(effective_rounds)
                self.__dict__["rounds_compressed"] = compressed
                self.__dict__["rounds"] = []
                self.__dict__["_rounds_compacted"] = True
                if compressed is not None:
                    restore_cache = (compressed, effective_rounds)
            elif (
                "rounds" in self.__dict__
                and "rounds_compressed" in self.__dict__
                and not self.__dict__.get("rounds_compressed")
            ):
                self.__dict__["rounds"] = []
                self.__dict__["rounds_compressed"] = None

        self.__dict__["_raw_rounds_access"] = True
        try:
            super().save(*args, **kwargs)
        except Exception:
            if prev_raw_rounds is _UNSET:
                self.__dict__.pop("rounds", None)
            else:
                self.__dict__["rounds"] = prev_raw_rounds
            if prev_compressed is _UNSET:
                self.__dict__.pop("rounds_compressed", None)
            else:
                self.__dict__["rounds_compressed"] = prev_compressed
            if prev_cache is _UNSET:
                self.__dict__.pop("_rounds_decompressed_cache", None)
            else:
                self.__dict__["_rounds_decompressed_cache"] = prev_cache
            if prev_prepared is _UNSET:
                self.__dict__.pop("_rounds_storage_prepared", None)
            else:
                self.__dict__["_rounds_storage_prepared"] = prev_prepared
            if prev_compacted is _UNSET:
                self.__dict__.pop("_rounds_compacted", None)
            else:
                self.__dict__["_rounds_compacted"] = prev_compacted
            raise
        finally:
            self.__dict__.pop("_raw_rounds_access", None)

        self.__dict__.pop("_rounds_storage_prepared", None)
        if restore_cache is not None:
            self.__dict__["_rounds_decompressed_cache"] = restore_cache
        else:
            self.__dict__.pop("_rounds_decompressed_cache", None)

    @property
    def countdown_seconds(self) -> int:
        return max(0, int((self.starts_at - timezone.now()).total_seconds()))


_battle_report_rounds_field: Any = BattleReport._meta.get_field("rounds")
setattr(BattleReport, "rounds", _CompressedRoundsDescriptor(_battle_report_rounds_field))
