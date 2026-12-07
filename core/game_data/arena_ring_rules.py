"""演武台（纯阵容对战测试，无奖励发放）运行规则与配置校验共用的默认值。"""

DEFAULT_RULES: dict[str, int] = {
    "tenure_seconds": 7200,
    "cooldown_seconds": 600,
    "challenge_cooldown_seconds": 600,
    "max_tenure_challenges": 2,
    "daily_challenges": 10,
    "max_guests": 20,
}
