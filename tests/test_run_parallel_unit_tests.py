from __future__ import annotations

import pytest

from scripts.run_parallel_unit_tests import extract_collected_nodeids, partition_nodeids


def test_extract_collected_nodeids_filters_summary_and_non_test_lines():
    sample = """
tests/test_alpha.py::test_one
tests/test_alpha.py::TestGroup::test_two[param-1]
guests/tests/test_beta.py::test_three

3 tests collected, 2 deselected in 0.42s
warnings summary:
  foo::bar ignored
"""
    assert extract_collected_nodeids(sample) == [
        "tests/test_alpha.py::test_one",
        "tests/test_alpha.py::TestGroup::test_two[param-1]",
        "guests/tests/test_beta.py::test_three",
    ]


def test_partition_nodeids_round_robin_covers_every_test_exactly_once():
    nodeids = [f"tests/test_mod.py::test_{index}" for index in range(10)]
    shards = partition_nodeids(nodeids, workers=4)

    assert len(shards) == 4
    assert [len(shard) for shard in shards] == [3, 3, 2, 2]
    flattened = [item for shard in shards for item in shard]
    assert len(flattened) == len(nodeids)
    assert set(flattened) == set(nodeids)
    assert shards[0] == [
        "tests/test_mod.py::test_0",
        "tests/test_mod.py::test_4",
        "tests/test_mod.py::test_8",
    ]


def test_partition_nodeids_caps_shard_count_and_rejects_non_positive_workers():
    assert partition_nodeids(["tests/a.py::test_1", "tests/b.py::test_2"], workers=4) == [
        ["tests/a.py::test_1"],
        ["tests/b.py::test_2"],
    ]
    assert partition_nodeids([], workers=4) == []
    with pytest.raises(ValueError, match="workers must be >= 1"):
        partition_nodeids(["tests/a.py::test_1"], workers=0)
