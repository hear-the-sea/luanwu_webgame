from __future__ import annotations


def test_runtime_loot_normalizes_positive_mapping():
    from gameplay.services.pvp_runtime import loot as runtime_loot

    assert runtime_loot.normalize_positive_int_mapping({"grain": 3, "bad": -1}) == {"grain": 3}
