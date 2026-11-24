from __future__ import annotations

import random

from guests.utils.name_generator import BLACK_GIVEN, BLACK_SURNAMES, SURNAME_WEIGHTS, generate_random_name


def test_surname_catalog_is_deduplicated_and_aligned_with_weights():
    assert len(BLACK_SURNAMES) == len(SURNAME_WEIGHTS)
    assert len(BLACK_SURNAMES) == len(set(BLACK_SURNAMES))
    assert len(BLACK_GIVEN) == len(set(BLACK_GIVEN))
    assert all(weight > 0 for weight in SURNAME_WEIGHTS)


def test_generated_names_avoid_repeating_surname_chars_and_triple_repeats():
    rng = random.Random(20261123)
    names = [generate_random_name(rng) for _ in range(5000)]

    # 生成多样性高（5000次抽样去重后远超 4000 个唯一名字）
    assert len(set(names)) > 4000

    surnames_sorted = sorted(BLACK_SURNAMES, key=len, reverse=True)
    reduplicated_count = 0
    for name in names:
        assert 2 <= len(name) <= 4
        # 绝不出现三字全相同（如 李李李）或任意三连相同字
        assert len(set(name)) >= 2
        for idx in range(len(name) - 2):
            assert not (name[idx] == name[idx + 1] == name[idx + 2])

        matched_surname = next(s for s in surnames_sorted if name.startswith(s))
        given = name[len(matched_surname) :]
        assert given
        # 名字中不应包含姓氏里的字（避免 李李、王王明、林青林）
        assert not (set(matched_surname) & set(given)), f"重字姓名: {name}"
        if len(given) == 2 and given[0] == given[1]:
            reduplicated_count += 1

    # 叠字名仅作为极少量点缀（约 1%~4%）
    assert 0.005 <= reduplicated_count / len(names) <= 0.06
