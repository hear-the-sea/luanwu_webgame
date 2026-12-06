"""Tests for natural, player-like virtual player manor naming and batch renaming."""

from __future__ import annotations

import random
import re
from collections import Counter
from datetime import timedelta

import pytest
from django.core.management import call_command
from django.utils import timezone

from gameplay.models import BotProfile, Manor
from gameplay.services.arena.ladder_virtual import _pick_natural_manor_name
from gameplay.services.manor.core import ensure_manor
from gameplay.services.manor.naming import validate_manor_name
from gameplay.services.virtual_player_core import identity as identity_module
from gameplay.services.virtual_player_core.bootstrap import _generate_bot_manor_name
from gameplay.services.virtual_player_core.identity import (
    ManorNameDiversityTracker,
    build_manor_name_candidate,
    extract_manor_name_stem,
    fallback_manor_name_candidate,
    generate_unique_manor_name,
    is_legacy_or_robotic_manor_name,
    select_manor_name_style,
)


def test_select_manor_name_style_covers_all_natural_styles() -> None:
    assert select_manor_name_style(0.05) == "everyday"
    assert select_manor_name_style(0.25) == "latin"
    assert select_manor_name_style(0.45) == "modern"
    assert select_manor_name_style(0.70) == "nickname"
    assert select_manor_name_style(0.92) == "classical"

    low_styles = {select_manor_name_style(i / 100.0, prestige_band="newbie") for i in range(100)}
    high_styles = {select_manor_name_style(i / 100.0, prestige_band="mythic") for i in range(100)}
    assert low_styles == {"everyday", "latin", "modern", "nickname", "classical"}
    assert high_styles == {"everyday", "latin", "modern", "nickname", "classical"}


def test_all_curated_pools_are_valid_clean_and_deduplicated() -> None:
    pool_specs = (
        ("_EVERYDAY_CORE_NAMES", identity_module._EVERYDAY_CORE_NAMES, "middle"),
        ("_EVERYDAY_FEMALE_NAMES", identity_module._EVERYDAY_FEMALE_NAMES, "middle"),
        ("_EVERYDAY_FOOD_FRUIT_NAMES", identity_module._EVERYDAY_FOOD_FRUIT_NAMES, "middle"),
        ("_WORDPLAY_SURNAME_TUPLE", identity_module._WORDPLAY_SURNAME_TUPLE, "middle"),
        ("_MIXED_ZH_LATIN", identity_module._MIXED_ZH_LATIN, "middle"),
        ("_HUMAN_FIRST_NAMES", identity_module._HUMAN_FIRST_NAMES, "middle"),
        ("_LATIN_GAME_HANDLES", identity_module._LATIN_GAME_HANDLES, "middle"),
        ("_PINYIN_HANDLES", identity_module._PINYIN_HANDLES, "middle"),
        ("_MODERN_SLG_LIFE", identity_module._MODERN_SLG_LIFE, "mythic"),
        ("_MODERN_NAMING_FATIGUE", identity_module._MODERN_NAMING_FATIGUE, "mythic"),
        ("_MODERN_PETS", identity_module._MODERN_PETS, "mythic"),
        ("_MODERN_ANIME_GAME", identity_module._MODERN_ANIME_GAME, "mythic"),
        ("_MODERN_LOW_BAND_ONLY", identity_module._MODERN_LOW_BAND_ONLY, "newbie"),
        ("_HISTORY_PERSONS", identity_module._HISTORY_PERSONS, "mythic"),
        ("_HISTORY_IDIOMS_CHUNQIU", identity_module._HISTORY_IDIOMS_CHUNQIU, "mythic"),
        ("_FLORA_PLANT_NAMES", identity_module._FLORA_PLANT_NAMES, "mythic"),
        ("_POETIC_STANDALONE", identity_module._POETIC_STANDALONE, "mythic"),
        ("_WUXIA_CURATED", identity_module._WUXIA_CURATED, "mythic"),
        ("_CLASSICAL_ESTATES", identity_module._CLASSICAL_ESTATES, "mythic"),
    )
    for pool_name, pool, band in pool_specs:
        seen_lower: set[str] = set()
        for entry in pool:
            is_valid, error = validate_manor_name(entry)
            assert is_valid, f"{pool_name} has invalid entry {entry!r}: {error}"
            assert not is_legacy_or_robotic_manor_name(
                entry, prestige_band=band
            ), f"{pool_name} entry flagged as robotic: {entry!r}"
            lowered = entry.lower()
            assert lowered not in seen_lower, f"{pool_name} has duplicate entry {entry!r}"
            seen_lower.add(lowered)


def test_variant_zero_does_not_lock_submodes() -> None:
    """回归：线上首次尝试永远传 variant=0，不能把子模式锁死在 mode 0。"""
    rng = random.Random(20261206)
    everyday_samples = [build_manor_name_candidate(rng, style="everyday", variant=0) for _ in range(400)]
    latin_samples = [build_manor_name_candidate(rng, style="latin", variant=0) for _ in range(400)]
    classical_samples = [build_manor_name_candidate(rng, style="classical", variant=0) for _ in range(400)]

    assert any(name.endswith(("哥", "姐", "叔", "总", "老板", "掌柜")) for name in everyday_samples)
    assert any(not name.startswith(("老", "阿", "小", "大")) for name in everyday_samples)
    assert any(name.isascii() and name.isalpha() for name in latin_samples)
    assert any("_" in name for name in latin_samples)
    assert any(name.endswith(("家庄", "家村", "家大院", "家小院", "氏山庄")) for name in classical_samples)
    assert any(name.endswith(("小院", "别院", "草堂", "农庄", "雅居")) for name in classical_samples)


def test_generated_virtual_manor_names_pass_validation_and_avoid_robotic_templates() -> None:
    rng = random.Random(20261206)
    bands = ("newbie", "junior", "middle", "senior", "veteran", "elite", "legend", "mythic")
    samples: list[str] = []
    styles_seen: set[str] = set()
    for index in range(3000):
        band = bands[index % len(bands)]
        style = select_manor_name_style(rng.random(), prestige_band=band)
        styles_seen.add(style)
        candidate = build_manor_name_candidate(rng, style=style, variant=0, prestige_band=band)
        is_valid, error = validate_manor_name(candidate)
        assert is_valid, f"invalid candidate={candidate!r} style={style}: {error}"
        assert not is_legacy_or_robotic_manor_name(
            candidate, prestige_band=band
        ), f"generated legacy-flagged name={candidate!r} band={band}"
        samples.append(candidate)

    for _ in range(500):
        fallback = fallback_manor_name_candidate(rng)
        is_valid, error = validate_manor_name(fallback)
        assert is_valid, f"invalid fallback={fallback!r}: {error}"

    assert styles_seen == {"everyday", "latin", "modern", "nickname", "classical"}
    assert any(name.isascii() for name in samples)
    assert any(name.endswith("的庄园") for name in samples)
    assert any(any(ch.isdigit() for ch in name) for name in samples)
    forbidden_tokens = ("观察哨", "补给站", "后花园", "枕霞", "阳谷县", "并州城", "探花郎", "公孙绿萼", "白切鸡")
    for token in forbidden_tokens:
        assert all(token not in name for name in samples), f"forbidden token {token!r} appeared"
    for name in samples:
        if "_" in name:
            left, right = name.split("_", 1)
            assert left.lower() != right.lower(), f"self-duplicated latin name: {name!r}"
            assert not re.fullmatch(r"[a-z]|pro|gg|go|cn", right, re.IGNORECASE), f"mechanical tail: {name!r}"
    assert len(set(samples)) >= 1400


def test_high_prestige_band_excludes_newbie_memes_rustic_and_keyboard_spam() -> None:
    rng = random.Random(998877)
    for band in ("senior", "veteran", "elite", "legend", "mythic"):
        for _ in range(400):
            modern_name = build_manor_name_candidate(rng, style="modern", prestige_band=band)
            assert "萌新" not in modern_name
            assert "菜鸟" not in modern_name
            assert "炮灰" not in modern_name
            latin_name = build_manor_name_candidate(rng, style="latin", prestige_band=band)
            assert not latin_name.lower().startswith(("qwe", "asd", "zxc"))
            assert not latin_name.endswith("的庄园")
            classical_name = build_manor_name_candidate(rng, style="classical", prestige_band=band)
            assert not classical_name.endswith(("家屯", "家村"))


def test_stem_extraction_and_thousand_server_diversity_caps() -> None:
    assert extract_manor_name_stem("探花郎02") == "探花郎"
    assert extract_manor_name_stem("探花郎666") == "探花郎"
    assert extract_manor_name_stem("老周的庄园") == "老周"
    assert extract_manor_name_stem("老周88") == "老周"
    assert extract_manor_name_stem("Kevin_w") == "kevin"
    assert extract_manor_name_stem("kevin94") == "kevin"
    assert extract_manor_name_stem("Alex_chen") == "alex"
    assert extract_manor_name_stem("稻香居") == "稻香"
    assert extract_manor_name_stem("稻香山庄") == "稻香"
    assert extract_manor_name_stem("桃源轩") == "桃源"
    assert extract_manor_name_stem("桃源农庄") == "桃源"
    assert extract_manor_name_stem("归园田居") == "归园田居"

    rng = random.Random(20261207)
    names: list[str] = []
    names_lower: set[str] = set()
    stems: set[str] = set()
    tracker = ManorNameDiversityTracker()
    bands = ("newbie", "junior", "middle", "senior", "veteran", "elite", "legend", "mythic")
    for i in range(1000):
        name = generate_unique_manor_name(
            rng,
            existing_names_lower=names_lower,
            existing_stems=stems,
            prestige_band=bands[i % len(bands)],
            diversity_tracker=tracker,
        )
        stem = extract_manor_name_stem(name)
        assert name.lower() not in names_lower
        assert stem not in stems
        names.append(name)
        names_lower.add(name.lower())
        stems.add(stem)

    # 1) 庄园名带数字比例压低至 <= 7%，纯英文/拼音比例保持在合理范围（<= 13%）
    digit_ratio = sum(1 for name in names if any(ch.isdigit() for ch in name)) / len(names)
    assert digit_ratio <= 0.07, f"digit ratio too high for manor names: {digit_ratio:.1%}"
    ascii_ratio = sum(1 for name in names if name.isascii()) / len(names)
    assert 0.06 <= ascii_ratio <= 0.13, f"ascii ratio out of realistic range: {ascii_ratio:.1%}"

    # 2) 零大小写错乱字母串、零机械下划线尾、零四辅音乱码、零无意义三位随机数字尾
    allowed_3digit = {"520", "666", "777", "888", "168", "007", "123"}
    for name in names:
        assert not re.fullmatch(r"[A-Z]{2,3}(?:_[a-z]|[a-z])", name), f"mixed-case gibberish: {name!r}"
        assert not re.fullmatch(r"[a-zA-Z]+_(?:[a-z]|pro|gg|go|cn)", name, re.IGNORECASE), f"mechanical tail: {name!r}"
        assert not re.fullmatch(r"[bcdfghjklmnpqrstvwxz]{4,}", name, re.IGNORECASE), f"consonant soup: {name!r}"
        m3 = re.search(r"([0-9]+)$", name)
        if m3 and len(m3.group(1)) == 3:
            assert m3.group(1) in allowed_3digit, f"meaningless random 3-digit tail: {name!r}"

    # 3) Mr* 刷屏彻底根治
    mr_count = sum(1 for name in names if name.lower().startswith("mr") and len(name) >= 3 and not name[2].isascii())
    assert mr_count <= 2, f"too many Mr* names: {mr_count}"

    # 4) 小/老/大/阿 开头总占比严格 <= 8%
    colloquial_lead_ratio = sum(1 for name in names if name[0] in {"小", "老", "大", "阿"}) / len(names)
    assert colloquial_lead_ratio <= 0.08, f"too many 小/老/大/阿 names: {colloquial_lead_ratio:.1%}"

    # 5) 四字中文前后两字半词聚类封顶，且 2+2 组合词全服严格 <= 14
    zh4_names = [n for n in names if len(n) == 4 and all("\u4e00" <= ch <= "\u9fff" for ch in n)]
    pre_counts = Counter(n[:2] for n in zh4_names)
    non_estate_suf_counts = Counter(
        n[2:] for n in zh4_names if n[2:] not in identity_module._ESTATE_DIVERSITY_SUFFIX_SET
    )
    estate_suf_counts = Counter(n[2:] for n in zh4_names if n[2:] in identity_module._ESTATE_DIVERSITY_SUFFIX_SET)
    combo_count = sum(1 for n in zh4_names if identity_module._is_synthetic_combo_zh4(n))
    assert max(pre_counts.values(), default=0) <= 2, f"zh4 prefix cluster: {pre_counts.most_common(5)}"
    assert (
        max(non_estate_suf_counts.values(), default=0) <= 2
    ), f"zh4 suffix cluster: {non_estate_suf_counts.most_common(5)}"
    assert max(estate_suf_counts.values(), default=0) <= 5, f"estate suffix cluster: {estate_suf_counts.most_common(5)}"
    assert combo_count <= 14, f"too many 2+2 combo names: {combo_count}"

    # 6) 主题与作品防全员点名限额
    assert sum(1 for n in names if extract_manor_name_stem(n) in identity_module._FRUIT_FOOD_SET) <= 14
    assert sum(1 for n in names if extract_manor_name_stem(n) in identity_module._PET_SET) <= 12
    assert sum(1 for n in names if n in identity_module._WORDPLAY_SURNAMES) <= 3
    assert sum(1 for n in names if n in identity_module._HISTORY_PERSON_SET) <= 18
    assert sum(1 for n in names if n in identity_module._ANIME_GAME_SET) <= 20
    assert sum(1 for n in names if n in {"信陵君", "春申君", "孟尝君", "平原君"}) <= 1

    # 7) 姓氏称谓「X总」与家族庄园防扎堆，且同姓不重复生成多个家族庄园
    zong_count = sum(
        1 for n in names if len(n) == 2 and n[0] in identity_module._COMMON_SURNAME_SET and n.endswith("总")
    )
    assert zong_count <= 2, f"too many X总 names: {zong_count}"
    for fam_suf in ("家屯", "家寨", "家府", "家竹园"):
        cnt = sum(1 for n in names if n.endswith(fam_suf))
        assert cnt <= 3, f"too many *{fam_suf}: {cnt}"
    fam_surname_counts = Counter(
        n[0]
        for n in names
        if len(n) in {3, 4}
        and n[0] in identity_module._COMMON_SURNAME_SET
        and n[1:] in identity_module._FAMILY_SUFFIX_SET
    )
    assert max(fam_surname_counts.values(), default=0) <= 1, f"duplicate family estate surname: {fam_surname_counts}"


def test_legacy_detector_flags_known_robotic_and_awkward_names() -> None:
    assert is_legacy_or_robotic_manor_name("快乐老家补给站") is True
    assert is_legacy_or_robotic_manor_name("菜但爱玩后花园") is True
    assert is_legacy_or_robotic_manor_name("阳谷县") is True
    assert is_legacy_or_robotic_manor_name("汉中府66") is True
    assert is_legacy_or_robotic_manor_name("打不过就跑68") is True
    assert is_legacy_or_robotic_manor_name("老晨88") is True
    assert is_legacy_or_robotic_manor_name("老西") is True
    assert is_legacy_or_robotic_manor_name("大阳") is True
    assert is_legacy_or_robotic_manor_name("探花郎666") is True
    assert is_legacy_or_robotic_manor_name("白切鸡") is True
    assert is_legacy_or_robotic_manor_name("QHXy") is True
    assert is_legacy_or_robotic_manor_name("MKL_j") is True
    assert is_legacy_or_robotic_manor_name("chujian_t") is True
    assert is_legacy_or_robotic_manor_name("Luoyang_pro") is True
    assert is_legacy_or_robotic_manor_name("Pudding_gg") is True
    assert is_legacy_or_robotic_manor_name("krkj") is True
    assert is_legacy_or_robotic_manor_name("cipher的庄园") is True
    assert is_legacy_or_robotic_manor_name("别打我我是萌新", prestige_band="legend") is True
    assert is_legacy_or_robotic_manor_name("别打我我是萌新", prestige_band="newbie") is False
    assert is_legacy_or_robotic_manor_name("老K", prestige_band="veteran") is False
    assert is_legacy_or_robotic_manor_name("老农", prestige_band="veteran") is False
    assert is_legacy_or_robotic_manor_name("南风知意", prestige_band="veteran") is False
    assert is_legacy_or_robotic_manor_name("wzy0418", prestige_band="middle") is False
    assert is_legacy_or_robotic_manor_name("Alex_chen", prestige_band="middle") is False
    assert is_legacy_or_robotic_manor_name("Alex的庄园", prestige_band="junior") is False
    assert is_legacy_or_robotic_manor_name("秦时明月", prestige_band="mythic") is False
    assert is_legacy_or_robotic_manor_name("一亩三分地", prestige_band="veteran") is False


@pytest.mark.django_db
def test_bootstrap_and_ladder_generators_and_rename_command(django_user_model) -> None:
    now = timezone.now()

    def _make_user_manor(username: str, manor_name: str, *, is_bot: bool, band: str = "senior", ladder: bool = False):
        user = django_user_model.objects.create_user(username=username, password="pass12345")
        manor = ensure_manor(user)
        manor.name = manor_name
        manor.save(update_fields=["name"])
        if is_bot:
            BotProfile.objects.create(
                manor=manor,
                archetype=BotProfile.Archetype.BALANCED,
                state=BotProfile.State.ACTIVE,
                prestige_band=band,
                target_prestige_band=band,
                current_prestige_band=band,
                growth_seed=12345,
                next_growth_at=now + timedelta(hours=4),
                abandon_at=now + timedelta(days=30),
                retire_at=now + timedelta(days=60),
                engine_version=1,
                is_ladder_dedicated=ladder,
            )
        return manor

    real_manor = _make_user_manor("real_player_id_test", "南风知意", is_bot=False)
    legacy_bot = _make_user_manor("bot_legacy_id_1", "快乐老家补给站", is_bot=True, band="newbie")
    dup_stem_bot = _make_user_manor("bot_dup_id_2", "南风知意88", is_bot=True, band="senior")
    clean_bot = _make_user_manor("bot_clean_id_3", "青竹小院", is_bot=True, band="veteran", ladder=True)

    generated_boot = _generate_bot_manor_name(growth_seed=4242, salt=0, prestige_band="veteran")
    assert validate_manor_name(generated_boot)[0] is True
    assert extract_manor_name_stem(generated_boot) not in {"南风知意", "青竹"}

    generated_ladder = _pick_natural_manor_name(random.Random(4242), set(), prestige_band="legend")
    assert validate_manor_name(generated_ladder)[0] is True
    assert extract_manor_name_stem(generated_ladder) not in {"南风知意", "青竹"}

    call_command("rename_virtual_players", scope="legacy", seed=1001, preview=5)
    legacy_bot.refresh_from_db()
    dup_stem_bot.refresh_from_db()
    assert legacy_bot.name == "快乐老家补给站"
    assert dup_stem_bot.name == "南风知意88"

    call_command("rename_virtual_players", scope="legacy", apply=True, seed=1001, preview=5)
    real_manor.refresh_from_db()
    legacy_bot.refresh_from_db()
    dup_stem_bot.refresh_from_db()
    clean_bot.refresh_from_db()
    assert real_manor.name == "南风知意"
    assert legacy_bot.name != "快乐老家补给站"
    assert dup_stem_bot.name != "南风知意88"
    assert not is_legacy_or_robotic_manor_name(legacy_bot.name, prestige_band="newbie")
    assert not is_legacy_or_robotic_manor_name(dup_stem_bot.name, prestige_band="senior")
    assert clean_bot.name == "青竹小院"

    call_command("rename_virtual_players", scope="all", apply=True, seed=2026, preview=5)
    real_manor.refresh_from_db()
    clean_bot.refresh_from_db()
    assert real_manor.name == "南风知意"
    assert clean_bot.name != "青竹小院"
    all_stems = [
        extract_manor_name_stem(m.name)
        for m in Manor.objects.filter(pk__in=[real_manor.pk, legacy_bot.pk, dup_stem_bot.pk, clean_bot.pk])
    ]
    assert len(set(all_stems)) == 4
