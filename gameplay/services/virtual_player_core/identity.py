"""Player-like manor name generation for virtual players.

Generates natural Chinese web strategy / historical manor player names across
five calibrated styles (everyday, latin, modern, nickname, classical) loaded
from `data/virtual_player_names.yaml`.
"""

from __future__ import annotations

import random
import re
from collections.abc import Callable, Iterable, Mapping
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml

HIGH_PRESTIGE_BANDS = frozenset({"senior", "veteran", "elite", "legend", "mythic"})
LOW_PRESTIGE_BANDS = frozenset({"newbie", "junior"})

_NAME_CORPUS_PATH = Path(__file__).resolve().parents[3] / "data" / "virtual_player_names.yaml"


@lru_cache(maxsize=1)
def _load_name_corpus() -> dict[str, Any]:
    with _NAME_CORPUS_PATH.open("r", encoding="utf-8") as handle:
        data = yaml.safe_load(handle)
    if not isinstance(data, dict):
        raise RuntimeError(f"Invalid virtual player name corpus: {_NAME_CORPUS_PATH}")
    return data


def _corpus_tuple(key: str) -> tuple[str, ...]:
    return tuple(str(item) for item in _load_name_corpus()[key])


def _corpus_frozenset(key: str) -> frozenset[str]:
    return frozenset(str(item) for item in _load_name_corpus()[key])


_COMMON_SURNAMES = _corpus_tuple("common_surnames")
_A_PREFIX_CHARS = _corpus_tuple("a_prefix_chars")
_DA_PREFIX_CHARS = _corpus_tuple("da_prefix_chars")
_XIAO_PREFIX_CHARS = _corpus_tuple("xiao_prefix_chars")
_EVERYDAY_CORE_NAMES = _corpus_tuple("everyday_core_names")
_EVERYDAY_FEMALE_NAMES = _corpus_tuple("everyday_female_names")
_EVERYDAY_FOOD_FRUIT_NAMES = _corpus_tuple("everyday_food_fruit_names")
_WORDPLAY_SURNAME_TUPLE = _corpus_tuple("wordplay_surname_tuple")
_EVERYDAY_NAMES = _EVERYDAY_CORE_NAMES + _EVERYDAY_FEMALE_NAMES + _EVERYDAY_FOOD_FRUIT_NAMES + _WORDPLAY_SURNAME_TUPLE
_NATURAL_DE_MANOR_OWNERS = _corpus_tuple("natural_de_manor_owners")
_EVERYDAY_DIGIT_OK_BASES = _corpus_tuple("everyday_digit_ok_bases")
_SURNAME_HONORIFICS = _corpus_tuple("surname_honorifics")
_WORDPLAY_SURNAMES = frozenset(_WORDPLAY_SURNAME_TUPLE)
_MIXED_ZH_LATIN = _corpus_tuple("mixed_zh_latin")
_HUMAN_FIRST_NAMES = _corpus_tuple("human_first_names")
_LATIN_GAME_HANDLES = _corpus_tuple("latin_game_handles")
_LATIN_HANDLES = _HUMAN_FIRST_NAMES + _LATIN_GAME_HANDLES
_HUMAN_FIRST_NAME_LOWER_SET = frozenset(name.lower() for name in _HUMAN_FIRST_NAMES)
_COMMON_PINYIN_SURNAMES = _corpus_tuple("common_pinyin_surnames")
_PINYIN_HANDLES = _corpus_tuple("pinyin_handles")
_PINYIN_SURNAME_INITIALS = _corpus_tuple("pinyin_surname_initials")
_PINYIN_GIVEN_INITIALS = _corpus_tuple("pinyin_given_initials")
_FORBIDDEN_INITIAL_SUBSTRINGS = _corpus_tuple("forbidden_initial_substrings")
_KEYBOARD_PREFIXES = _corpus_tuple("keyboard_prefixes")
_MODERN_SLG_LIFE = _corpus_tuple("modern_slg_life")
_MODERN_NAMING_FATIGUE = _corpus_tuple("modern_naming_fatigue")
_MODERN_PETS = _corpus_tuple("modern_pets")
_MODERN_ANIME_GAME = _corpus_tuple("modern_anime_game")
_MODERN_GENERAL = _MODERN_SLG_LIFE + _MODERN_NAMING_FATIGUE + _MODERN_PETS + _MODERN_ANIME_GAME
_MODERN_LOW_BAND_ONLY = _corpus_tuple("modern_low_band_only")
_MODERN_SHORT_NUM_OK = _corpus_frozenset("modern_short_num_ok")
_HISTORY_PERSONS = _corpus_tuple("history_persons")
_HISTORY_IDIOMS_CHUNQIU = _corpus_tuple("history_idioms_chunqiu")
_FLORA_PLANT_NAMES = _corpus_tuple("flora_plant_names")
_POETIC_STANDALONE = _corpus_tuple("poetic_standalone")
_POETIC_LEFT = _corpus_tuple("poetic_left")
_POETIC_RIGHT = _corpus_tuple("poetic_right")
_WUXIA_CURATED = _corpus_tuple("wuxia_curated")
_WUXIA_CITY_VERBS = _corpus_tuple("wuxia_city_verbs")
_WUXIA_CITY_REALMS = _corpus_tuple("wuxia_city_realms")
_WUXIA_SEA_VERBS = _corpus_tuple("wuxia_sea_verbs")
_WUXIA_SEA_REALMS = _corpus_tuple("wuxia_sea_realms")
_CLASSICAL_ESTATES = _corpus_tuple("classical_estates")
_SCENIC_ESTATE_PREFIXES = _corpus_tuple("scenic_estate_prefixes")
_SCENIC_ESTATE_PREFIX_SET = frozenset(_SCENIC_ESTATE_PREFIXES)
_SCENIC_ESTATE_SUFFIXES = _corpus_tuple("scenic_estate_suffixes")
_FAMILY_ESTATE_SUFFIXES_HIGH_OK = _corpus_tuple("family_estate_suffixes_high_ok")
_FAMILY_ESTATE_SUFFIXES_ALL = _FAMILY_ESTATE_SUFFIXES_HIGH_OK + ("家村", "家屯")
_STEM_TRAILING_MANOR_SUFFIXES = _corpus_tuple("stem_trailing_manor_suffixes")
_SCENIC_SINGLE_CHAR_SUFFIXES = _corpus_frozenset("scenic_single_char_suffixes")

_TRAILING_ASCII_TAIL_RE = re.compile(r"(?:_[a-z0-9]{1,5}|[0-9]+)$", re.IGNORECASE)
_LONG_ZH_WITH_DIGITS_RE = re.compile(r"^[\u4e00-\u9fff]{4,}[0-9]+$")
_MIXED_CASE_GIBBERISH_RE = re.compile(r"^[A-Z]{2,3}(?:_[a-z]|[a-z])$")
_MECHANICAL_UNDERSCORE_TAIL_RE = re.compile(r"^[a-zA-Z]+_(?:[a-z]|pro|gg|go|cn)$", re.IGNORECASE)
_CONSONANT_SOUP_RE = re.compile(r"^[bcdfghjklmnpqrstvwxz]{4,}$", re.IGNORECASE)
_LATIN_DE_MANOR_RE = re.compile(r"^([a-zA-Z]+)的庄园$")
_INITIALS_WITH_DIGITS_RE = re.compile(r"^[bcdfghjklmnpqrstvwxyz]{2,3}[0-9]+$", re.IGNORECASE)

_LEGACY_ROBOTIC_MARKERS = _corpus_tuple("legacy_robotic_markers")
_LEGACY_ENCYCLOPEDIA_EXACT = _corpus_frozenset("legacy_encyclopedia_exact")
_HIGH_BAND_DISALLOWED_NAMES = frozenset(_MODERN_LOW_BAND_ONLY)
_COMMON_SURNAME_SET = frozenset(_COMMON_SURNAMES)
_VALID_LAO_WORDS = _corpus_frozenset("valid_lao_words")
_DA_PREFIX_CHAR_SET = frozenset(_DA_PREFIX_CHARS)
_SURNAME_HONORIFIC_SET = frozenset(_SURNAME_HONORIFICS)
_FAMILY_SUFFIX_SET = frozenset(_FAMILY_ESTATE_SUFFIXES_ALL)
_ESTATE_DIVERSITY_SUFFIXES = _corpus_tuple("estate_diversity_suffixes")
_ESTATE_DIVERSITY_SUFFIX_SET = frozenset(_ESTATE_DIVERSITY_SUFFIXES)
_COLLOQUIAL_LEAD_CHARS = _corpus_frozenset("colloquial_lead_chars")

_FRUIT_FOOD_SET = frozenset(_EVERYDAY_FOOD_FRUIT_NAMES)
_FEMALE_NAME_SET = frozenset(_EVERYDAY_FEMALE_NAMES)
_PET_SET = frozenset(_MODERN_PETS)
_NAMING_FATIGUE_SET = frozenset(_MODERN_NAMING_FATIGUE)
_ANIME_GAME_SET = frozenset(_MODERN_ANIME_GAME)
_HISTORY_PERSON_SET = frozenset(_HISTORY_PERSONS)
_FLORA_SET = frozenset(_FLORA_PLANT_NAMES)
_POETIC_LEFT_SET = frozenset(_POETIC_LEFT)
_POETIC_RIGHT_SET = frozenset(_POETIC_RIGHT)
_WUXIA_CITY_VERB_SET = frozenset(_WUXIA_CITY_VERBS)
_WUXIA_CITY_REALM_SET = frozenset(_WUXIA_CITY_REALMS)
_WUXIA_SEA_VERB_SET = frozenset(_WUXIA_SEA_VERBS)
_WUXIA_SEA_REALM_SET = frozenset(_WUXIA_SEA_REALMS)
_CURATED_ZH4_SET = frozenset(
    name
    for pool in (_POETIC_STANDALONE, _WUXIA_CURATED, _HISTORY_IDIOMS_CHUNQIU, _CLASSICAL_ESTATES)
    for name in pool
    if len(name) == 4
)
_FRANCHISE_BY_NAME: dict[str, str] = {str(k): str(v) for k, v in _load_name_corpus()["franchise_by_name"].items()}
_BASE_DIVERSITY_CAPS: dict[str, int] = {str(k): int(v) for k, v in _load_name_corpus()["base_diversity_caps"].items()}


def _is_pure_cjk(text: str) -> bool:
    return bool(text) and all("\u4e00" <= ch <= "\u9fff" for ch in text)


def _is_synthetic_combo_zh4(cleaned: str) -> bool:
    if len(cleaned) != 4 or not _is_pure_cjk(cleaned) or cleaned in _CURATED_ZH4_SET:
        return False
    left, right = cleaned[:2], cleaned[2:]
    return (
        (left in _POETIC_LEFT_SET and right in _POETIC_RIGHT_SET)
        or (left in _WUXIA_CITY_VERB_SET and right in _WUXIA_CITY_REALM_SET)
        or (left in _WUXIA_SEA_VERB_SET and right in _WUXIA_SEA_REALM_SET)
    )


def _extract_diversity_buckets(name: str) -> tuple[str, ...]:
    """为庄园名提取用于全服去聚类与主题限额的轻量特征桶（兼容原名与全小写名）。"""
    cleaned = str(name or "").strip()
    if not cleaned:
        return ()
    lowered = cleaned.lower()
    buckets: list[str] = []

    if any(ch.isdigit() for ch in cleaned):
        buckets.append("shape:digit")
    if cleaned.isascii():
        buckets.append("shape:ascii")
        if lowered.startswith(_KEYBOARD_PREFIXES) and any(ch.isdigit() for ch in cleaned):
            buckets.append("shape:keyboard")
        elif _INITIALS_WITH_DIGITS_RE.match(cleaned):
            buckets.append("shape:initials_num")
    if "_" in cleaned:
        buckets.append("shape:underscore")

    if lowered.startswith("mr") and len(cleaned) >= 3 and (not cleaned[2].isascii() or cleaned[2] == "_"):
        buckets.append("prefix:mr")

    if cleaned.isascii() and cleaned.isalpha() and len(cleaned) <= 3 and not any(v in lowered for v in "aeiou"):
        buckets.append("shape:bare_initials")

    first = cleaned[0]
    if first in _COLLOQUIAL_LEAD_CHARS:
        buckets.append(f"lead:{first}")
        if len(cleaned) <= 3:
            buckets.append(f"lead_short:{first}")

    if first in _COMMON_SURNAME_SET and len(cleaned) in {2, 3}:
        rest = cleaned[1:]
        if rest in _SURNAME_HONORIFIC_SET:
            buckets.append("hon:any")
            buckets.append(f"hon:{rest}")

    if first in _COMMON_SURNAME_SET and len(cleaned) in {3, 4}:
        rest = cleaned[1:]
        if rest in _FAMILY_SUFFIX_SET:
            buckets.append("fam:any")
            buckets.append(f"fam:{rest}")
            buckets.append(f"fam_surname:{first}")

    for suffix in _ESTATE_DIVERSITY_SUFFIXES:
        if cleaned.endswith(suffix) and len(cleaned) > len(suffix):
            if suffix in {"的庄园", "的小院", "的山庄"}:
                buckets.append("est:的庄园")
            else:
                buckets.append(f"est:{suffix}")
            break

    if len(cleaned) == 3 and cleaned[-1] in _SCENIC_SINGLE_CHAR_SUFFIXES and cleaned[:2] in _SCENIC_ESTATE_PREFIX_SET:
        buckets.append("theme:scenic_3char")

    if len(cleaned) == 4 and _is_pure_cjk(cleaned):
        buckets.append(f"zh4_pre:{cleaned[:2]}")
        if cleaned[2:] not in _ESTATE_DIVERSITY_SUFFIX_SET:
            buckets.append(f"zh4_suf:{cleaned[2:]}")
        if _is_synthetic_combo_zh4(cleaned):
            buckets.append("theme:combo_2x2")

    # 主题与作品限额桶（按去尾词根也匹配一次，防止挂了数字逃逸限额）
    stem_for_theme = extract_manor_name_stem(cleaned)
    for probe in (cleaned, stem_for_theme):
        if not probe:
            continue
        if probe in _FRUIT_FOOD_SET:
            buckets.append("theme:fruit_food")
            break
        if probe in _FEMALE_NAME_SET:
            buckets.append("theme:female_name")
            break
        if probe in _WORDPLAY_SURNAMES:
            buckets.append("theme:wordplay")
            break
        if probe in _PET_SET:
            buckets.append("theme:pet")
            break
        if probe in _NAMING_FATIGUE_SET:
            buckets.append("theme:naming_fatigue")
            break
        if probe in _ANIME_GAME_SET:
            buckets.append("theme:anime_game")
            break
        if probe in _HISTORY_PERSON_SET:
            buckets.append("theme:history_person")
            break
        if probe in _FLORA_SET:
            buckets.append("theme:flora")
            break

    franchise = _FRANCHISE_BY_NAME.get(cleaned) or _FRANCHISE_BY_NAME.get(stem_for_theme)
    if franchise:
        buckets.append(franchise)

    return tuple(buckets)


def _bucket_cap(bucket: str, *, scale: int) -> int:
    if bucket in _BASE_DIVERSITY_CAPS:
        return _BASE_DIVERSITY_CAPS[bucket] * scale
    if bucket.startswith("fam_surname:"):
        return 1 * scale
    if bucket.startswith("zh4_pre:") or bucket.startswith("zh4_suf:"):
        return 2 * scale
    if bucket.startswith("fam:"):
        return (3 if bucket == "fam:家庄" else 2) * scale
    if bucket.startswith("est:"):
        return 5 * scale
    return 10 * scale


class ManorNameDiversityTracker:
    """全服庄园名分布计数器：防止同前缀、同后缀、2+2 组合矩阵或单一主题全员点名扎堆。"""

    def __init__(self, *, total_count: int = 0, bucket_counts: dict[str, int] | None = None) -> None:
        self.total_count = total_count
        self._counts: dict[str, int] = dict(bucket_counts) if bucket_counts else {}

    @classmethod
    def from_names(cls, names: Iterable[str]) -> ManorNameDiversityTracker:
        tracker = cls()
        for name in names:
            tracker.add(name)
        return tracker

    def add(self, name: str) -> None:
        cleaned = str(name or "").strip()
        if not cleaned:
            return
        self.total_count += 1
        for bucket in _extract_diversity_buckets(cleaned):
            self._counts[bucket] = self._counts.get(bucket, 0) + 1

    def allows(self, candidate: str) -> bool:
        scale = max(1, (self.total_count // 1100) + 1)
        for bucket in _extract_diversity_buckets(candidate):
            if self._counts.get(bucket, 0) >= _bucket_cap(bucket, scale=scale):
                return False
        return True


def _pick_natural_number_tail(rng: random.Random, *, allow_four_digit: bool = True) -> str:
    """生成真实玩家会用的数字尾缀（出生年份、MMDD 生日、吉利短数字，杜绝无意义随机三位数）。"""
    roll = rng.random()
    if roll < 0.44:
        year_two = rng.choice((*range(82, 100), *range(0, 6)))
        return f"{year_two:02d}"
    if roll < 0.72 and allow_four_digit:
        if rng.random() < 0.62:
            month = rng.randint(1, 12)
            day = rng.randint(1, 28)
            return f"{month:02d}{day:02d}"
        return str(rng.randint(1984, 2003))
    if roll < 0.94:
        return rng.choice(
            ("66", "88", "99", "77", "07", "08", "09", "13", "23", "24", "520", "666", "777", "888", "168", "007")
        )
    return rng.choice(("6", "7", "8", "9"))


def _append_natural_number(base: str, rng: random.Random, *, max_len: int = 12) -> str:
    allow_four = len(base) + 4 <= max_len
    tail = _pick_natural_number_tail(rng, allow_four_digit=allow_four)
    if len(base) + len(tail) <= max_len:
        return f"{base}{tail}"
    short_tail = f"{rng.choice((*range(85, 100), *range(0, 5))):02d}"
    if len(base) + len(short_tail) <= max_len:
        return f"{base}{short_tail}"
    return base[: max_len - 2] + short_tail


def _combine_without_overlap(
    left_pool: tuple[str, ...],
    right_pool: tuple[str, ...],
    rng: random.Random,
) -> str:
    for _ in range(12):
        left = rng.choice(left_pool)
        right = rng.choice(right_pool)
        if not (set(left) & set(right)):
            return f"{left}{right}"
    return f"{rng.choice(left_pool)}{rng.choice(right_pool)}"


def _generate_pinyin_initials(rng: random.Random) -> str:
    for _ in range(16):
        length = 3 if rng.random() < 0.85 else 2
        chars = [rng.choice(_PINYIN_SURNAME_INITIALS)]
        chars.extend(rng.choice(_PINYIN_GIVEN_INITIALS) for _ in range(length - 1))
        initials = "".join(chars)
        if any(bad in initials for bad in _FORBIDDEN_INITIAL_SUBSTRINGS):
            continue
        return initials
    return "wzy"


def _is_high_band(prestige_band: str | None) -> bool:
    return bool(prestige_band and str(prestige_band).strip().lower() in HIGH_PRESTIGE_BANDS)


def _is_low_band(prestige_band: str | None) -> bool:
    return bool(prestige_band and str(prestige_band).strip().lower() in LOW_PRESTIGE_BANDS)


def select_manor_name_style(roll: float, *, prestige_band: str | None = None) -> str:
    """按声望段校准风格权重；庄园名以中文自然网名、历史江湖雅号与田园山庄为主，少量英文/拼音。"""
    if _is_low_band(prestige_band):
        if roll < 0.20:
            return "everyday"
        if roll < 0.35:
            return "latin"
        if roll < 0.60:
            return "modern"
        if roll < 0.82:
            return "nickname"
        return "classical"

    if _is_high_band(prestige_band):
        if roll < 0.14:
            return "everyday"
        if roll < 0.24:
            return "latin"
        if roll < 0.43:
            return "modern"
        if roll < 0.78:
            return "nickname"
        return "classical"

    if roll < 0.18:
        return "everyday"
    if roll < 0.30:
        return "latin"
    if roll < 0.53:
        return "modern"
    if roll < 0.80:
        return "nickname"
    return "classical"


def _build_everyday_candidate(rng: random.Random, *, prestige_band: str | None = None) -> str:
    high_band = _is_high_band(prestige_band)
    roll = rng.random()
    if roll < 0.46:
        base = rng.choice(_EVERYDAY_CORE_NAMES)
    elif roll < 0.55:
        base = rng.choice(_EVERYDAY_FEMALE_NAMES if not high_band or rng.random() < 0.55 else _EVERYDAY_CORE_NAMES)
    elif roll < 0.61:
        base = rng.choice(_EVERYDAY_FOOD_FRUIT_NAMES if not high_band or rng.random() < 0.35 else _EVERYDAY_CORE_NAMES)
    elif roll < 0.64:
        return rng.choice(_WORDPLAY_SURNAME_TUPLE)
    elif roll < 0.75:
        prefix = "老" if rng.random() < 0.55 else "小"
        base = f"{prefix}{rng.choice(_COMMON_SURNAMES)}"
    elif roll < 0.85:
        sub = rng.random()
        if sub < 0.36:
            base = f"阿{rng.choice(_A_PREFIX_CHARS)}"
        elif sub < 0.66:
            base = f"大{rng.choice(_DA_PREFIX_CHARS)}"
        else:
            base = f"小{rng.choice(_XIAO_PREFIX_CHARS)}"
    elif roll < 0.93:
        base = f"{rng.choice(_COMMON_SURNAMES)}{rng.choice(_SURNAME_HONORIFICS)}"
    else:
        return rng.choice(_MIXED_ZH_LATIN)

    tail_roll = rng.random()
    manor_suffix_prob = 0.08 if _is_low_band(prestige_band) else 0.03
    if tail_roll < manor_suffix_prob and (
        base in _NATURAL_DE_MANOR_OWNERS
        or (len(base) == 2 and base[0] in {"老", "小"} and base[1] in _COMMON_SURNAME_SET)
    ):
        return f"{base}的庄园"
    # 仅给接地气称呼极低概率附带出生年/吉利短数字，绝不给文艺名/女名乱挂随机数字
    if tail_roll < manor_suffix_prob + 0.04 and (
        base in _EVERYDAY_DIGIT_OK_BASES or (len(base) == 2 and base[0] in {"老", "小", "大", "阿"})
    ):
        short_num = _pick_natural_number_tail(rng, allow_four_digit=False)
        return f"{base}{short_num}"
    return base


def _build_latin_candidate(rng: random.Random, *, prestige_band: str | None = None) -> str:
    roll = rng.random()
    keyboard_cutoff = 0.02 if _is_low_band(prestige_band) else (0.0 if _is_high_band(prestige_band) else 0.008)

    if roll < keyboard_cutoff:
        prefix = rng.choice(_KEYBOARD_PREFIXES)
        return f"{prefix}{rng.choice(('123', '1234', '666', '888', '520', '9527'))}"

    if roll < keyboard_cutoff + 0.08:
        initials = _generate_pinyin_initials(rng)
        if rng.random() < 0.14 and len(initials) == 3:
            return initials.upper() if rng.random() < 0.45 else initials
        return _append_natural_number(initials, rng)

    if roll < keyboard_cutoff + 0.50:
        handle = rng.choice(_PINYIN_HANDLES)
        if rng.random() < 0.24:
            handle = handle.capitalize()
        if rng.random() < 0.85:
            return handle
        return _append_natural_number(handle, rng)

    sub = rng.random()
    if sub < 0.13:
        first_name = rng.choice(_HUMAN_FIRST_NAMES)
        if rng.random() < 0.35:
            first_name = first_name.lower()
        surname = rng.choice(_COMMON_PINYIN_SURNAMES)
        candidate = f"{first_name}_{surname}"
        if len(candidate) <= 12:
            return candidate
        return first_name
    if sub < 0.19 and not _is_high_band(prestige_band):
        first_name = rng.choice(_HUMAN_FIRST_NAMES)
        if len(first_name) <= 6:
            return f"{first_name}的庄园"
    handle = rng.choice(_LATIN_HANDLES)
    if rng.random() < 0.32:
        handle = handle.lower()
    if sub < 0.90:
        return handle
    return _append_natural_number(handle, rng)


def _build_modern_candidate(rng: random.Random, *, prestige_band: str | None = None) -> str:
    if _is_low_band(prestige_band) and rng.random() < 0.22:
        return rng.choice(_MODERN_LOW_BAND_ONLY)
    high_band = _is_high_band(prestige_band)
    roll = rng.random()
    if roll < 0.72:
        base = rng.choice(_MODERN_SLG_LIFE)
    elif roll < 0.84:
        base = rng.choice(_MODERN_ANIME_GAME)
    elif roll < 0.93:
        base = rng.choice(_MODERN_PETS if not high_band or rng.random() < 0.45 else _MODERN_SLG_LIFE)
    else:
        base = rng.choice(_MODERN_NAMING_FATIGUE)

    if base in _MODERN_SHORT_NUM_OK and rng.random() < 0.03:
        short_num = _pick_natural_number_tail(rng, allow_four_digit=False)
        return f"{base}{short_num}"
    return base


def _build_nickname_candidate(rng: random.Random, *, prestige_band: str | None = None) -> str:
    high_band = _is_high_band(prestige_band)
    roll = rng.random()
    if roll < 0.44:
        return rng.choice(_POETIC_STANDALONE)
    if roll < 0.62:
        return rng.choice(_HISTORY_IDIOMS_CHUNQIU)
    if roll < 0.71:
        return rng.choice(_HISTORY_PERSONS)
    if roll < 0.90:
        return rng.choice(_WUXIA_CURATED)
    if roll < 0.94:
        return rng.choice(_FLORA_PLANT_NAMES if not high_band or rng.random() < 0.30 else _POETIC_STANDALONE)
    if roll < 0.97:
        return _combine_without_overlap(_POETIC_LEFT, _POETIC_RIGHT, rng)
    if roll < 0.985:
        return _combine_without_overlap(_WUXIA_CITY_VERBS, _WUXIA_CITY_REALMS, rng)
    return _combine_without_overlap(_WUXIA_SEA_VERBS, _WUXIA_SEA_REALMS, rng)


def _build_classical_candidate(rng: random.Random, *, prestige_band: str | None = None) -> str:
    roll = rng.random()
    if roll < 0.60:
        return rng.choice(_CLASSICAL_ESTATES)
    if roll < 0.80:
        return _combine_without_overlap(_SCENIC_ESTATE_PREFIXES, _SCENIC_ESTATE_SUFFIXES, rng)
    if roll < 0.92:
        suffix_pool = _FAMILY_ESTATE_SUFFIXES_HIGH_OK if _is_high_band(prestige_band) else _FAMILY_ESTATE_SUFFIXES_ALL
        return f"{rng.choice(_COMMON_SURNAMES)}{rng.choice(suffix_pool)}"
    if rng.random() < 0.40:
        owner = f"{rng.choice(('老', '小'))}{rng.choice(_COMMON_SURNAMES)}"
    else:
        owner = rng.choice(_NATURAL_DE_MANOR_OWNERS)
    suffix = "的庄园" if _is_low_band(prestige_band) or rng.random() < 0.70 else "小院"
    return f"{owner}{suffix}"


def build_manor_name_candidate(
    rng: random.Random,
    *,
    style: str,
    variant: int = 0,
    prestige_band: str | None = None,
) -> str:
    """按指定风格生成单条高拟真庄园名。`variant` 保留用于兼容旧调用签名。"""
    del variant
    if style == "everyday":
        return _build_everyday_candidate(rng, prestige_band=prestige_band)
    if style == "latin":
        return _build_latin_candidate(rng, prestige_band=prestige_band)
    if style == "modern":
        return _build_modern_candidate(rng, prestige_band=prestige_band)
    if style == "nickname":
        return _build_nickname_candidate(rng, prestige_band=prestige_band)
    if style == "classical":
        return _build_classical_candidate(rng, prestige_band=prestige_band)
    raise ValueError(f"Unsupported bot manor name style: {style}")


def fallback_manor_name_candidate(rng: random.Random, *, prestige_band: str | None = None) -> str:
    """极端高占用时的自然兜底候选，仍避免出现明显系统标记。"""
    del prestige_band
    pick = rng.random()
    if pick < 0.35:
        base = _generate_pinyin_initials(rng)
    elif pick < 0.70:
        base = rng.choice(_LATIN_HANDLES).lower() if rng.random() < 0.5 else rng.choice(_PINYIN_HANDLES)
    else:
        base = rng.choice(_EVERYDAY_CORE_NAMES)
    suffix_num = _pick_natural_number_tail(rng, allow_four_digit=True)
    trimmed = base[: max(2, 12 - len(suffix_num))]
    return f"{trimmed}{suffix_num}"


def extract_manor_name_stem(name: str) -> str:
    """提取庄园名核心词根，防止同服出现「探花郎02 / 探花郎666」「稻香居 / 稻香山庄」「Alex / Alex_chen」等双胞胎。"""
    normalized = str(name or "").strip().lower()
    if not normalized:
        return ""

    stem = normalized
    for _ in range(2):
        stripped_ascii = _TRAILING_ASCII_TAIL_RE.sub("", stem)
        if len(stripped_ascii) >= 2:
            stem = stripped_ascii
        for suffix in _STEM_TRAILING_MANOR_SUFFIXES:
            if stem.endswith(suffix) and len(stem) - len(suffix) >= 2:
                stem = stem[: -len(suffix)]
                break
        if len(stem) == 3 and stem[-1] in _SCENIC_SINGLE_CHAR_SUFFIXES and stem[:2] in _SCENIC_ESTATE_PREFIX_SET:
            stem = stem[:2]
    return stem


def generate_unique_manor_name(
    rng: random.Random,
    *,
    existing_names_lower: set[str],
    existing_stems: set[str],
    prestige_band: str | None = None,
    max_attempts: int = 400,
    validator: Callable[[str], tuple[bool, str]] | None = None,
    diversity_tracker: ManorNameDiversityTracker | None = None,
) -> str:
    """在内存占用集合内生成合法、全服唯一、不撞词根且无模板/主题扎堆的高拟真庄园名。"""
    if validator is None:
        from gameplay.services.manor.naming import validate_manor_name

        validator = validate_manor_name

    tracker = (
        diversity_tracker
        if diversity_tracker is not None
        else ManorNameDiversityTracker.from_names(existing_names_lower)
    )
    strict_diversity_attempts = max(1, int(max_attempts * 0.80))

    for attempt in range(max_attempts):
        style = select_manor_name_style(rng.random(), prestige_band=prestige_band)
        candidate = build_manor_name_candidate(
            rng,
            style=style,
            variant=attempt,
            prestige_band=prestige_band,
        )
        is_valid, _error = validator(candidate)
        if not is_valid:
            continue
        lowered = candidate.lower()
        stem = extract_manor_name_stem(candidate)
        if lowered in existing_names_lower or (stem and stem in existing_stems):
            continue
        if attempt < strict_diversity_attempts and not tracker.allows(candidate):
            continue
        if diversity_tracker is not None:
            diversity_tracker.add(candidate)
        return candidate

    # 词根池极端饱和时放宽词根去重，仍严格保证全名唯一
    for _ in range(max_attempts):
        candidate = fallback_manor_name_candidate(rng, prestige_band=prestige_band)
        is_valid, _error = validator(candidate)
        if not is_valid:
            continue
        if candidate.lower() not in existing_names_lower:
            if diversity_tracker is not None:
                diversity_tracker.add(candidate)
            return candidate

    raise RuntimeError("Failed to generate a unique bot manor name")


def is_legacy_or_robotic_manor_name(
    name: str,
    *,
    prestige_band: str | None = None,
    existing_stem_counts: Mapping[str, int] | None = None,
) -> bool:
    """识别明显旧模板、百科词库味、不自然拼接、段位违和或同词根撞车的虚拟庄园名。"""
    cleaned = str(name or "").strip()
    if not cleaned:
        return True
    lowered = cleaned.lower()
    if any(marker in lowered for marker in _LEGACY_ROBOTIC_MARKERS):
        return True
    if _LONG_ZH_WITH_DIGITS_RE.match(cleaned):
        return True
    if _MIXED_CASE_GIBBERISH_RE.match(cleaned):
        return True
    if _MECHANICAL_UNDERSCORE_TAIL_RE.match(cleaned):
        return True
    if _CONSONANT_SOUP_RE.match(cleaned):
        return True

    latin_de_match = _LATIN_DE_MANOR_RE.match(cleaned)
    if latin_de_match and latin_de_match.group(1).lower() not in _HUMAN_FIRST_NAME_LOWER_SET:
        return True

    stem = extract_manor_name_stem(cleaned)
    if cleaned in _LEGACY_ENCYCLOPEDIA_EXACT or stem in _LEGACY_ENCYCLOPEDIA_EXACT:
        return True

    # 检查旧版「老/大 + 非自然汉字」拼接（如 老西、老晨88、大阳、老鑫33；保留 老K / 老A / 大D / 老农）
    if len(stem) == 2 and "\u4e00" <= stem[1] <= "\u9fff":
        if stem[0] == "老" and stem[1] not in _COMMON_SURNAME_SET and stem not in _VALID_LAO_WORDS:
            return True
        if stem[0] == "大" and stem[1] not in _DA_PREFIX_CHAR_SET:
            return True

    # 高段位违和萌新梗
    if _is_high_band(prestige_band) and (cleaned in _HIGH_BAND_DISALLOWED_NAMES or stem in _HIGH_BAND_DISALLOWED_NAMES):
        return True

    # 同服重复词根（如 探花郎02 / 探花郎666、稻香居 / 稻香山庄）
    if existing_stem_counts is not None and stem and existing_stem_counts.get(stem, 0) > 1:
        return True

    return False


__all__ = [
    "HIGH_PRESTIGE_BANDS",
    "LOW_PRESTIGE_BANDS",
    "ManorNameDiversityTracker",
    "build_manor_name_candidate",
    "extract_manor_name_stem",
    "fallback_manor_name_candidate",
    "generate_unique_manor_name",
    "is_legacy_or_robotic_manor_name",
    "select_manor_name_style",
]
