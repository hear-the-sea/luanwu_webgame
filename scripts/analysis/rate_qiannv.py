"""在同一批种子上比较兰若寺和枉死城。运行 python -m scripts.analysis.rate_qiannv。"""

import json

from scripts.analysis.rate_mission_difficulty import (
    PROFILE_SPECS,
    bootstrap,
    calculate_difficulty_score,
    evaluate,
    read_yaml,
)


def measure(mission, *, rescue):
    measurements = []
    for index in range(len(PROFILE_SPECS)):
        results = [evaluate(mission, index, seed, rescue=rescue) for seed in range(410000, 410040)]
        measurements.append(
            {
                "profile": index + 1,
                "trials": len(results),
                "battle_wins": sum(row["win"] for row in results),
                "wins": sum(row["rescued" if rescue else "win"] for row in results),
            }
        )
    return {"value": calculate_difficulty_score(measurements), "measurements": measurements}


def main():
    rescue = read_yaml("data/qiannv_rescue.yaml")
    templates = {"orig_ning_caichen", *(entry["key"] for entry in rescue["enemy_guests"])}
    normal = next(row for row in bootstrap(templates) if row["key"] == "qiannv_youhun")
    report = {
        "seeds": [410000, 410039],
        "normal": measure(normal, rescue=False),
        "rescue": measure({**normal, **rescue}, rescue=True),
    }
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
