"""存储于 Skill.passive_config.active 的主动技能可选参数。"""

PURE_SUPPORT_ACTIVE_EFFECTS = frozenset(
    {
        "ceyin_heji",
        "qizheng_xiangsheng",
    }
)

HYBRID_SUPPORT_ACTIVE_EFFECTS = frozenset(
    {
        "niulang_star_magpie",
        "zhinv_cloud_brocade",
        "liang_shanbo_pavilion_escort",
        "xiaomei_weak_point_assault",
        "pan_feng_kaishan_liejia",
        "xing_daorong_shengqi_lingren",
    }
)

VALID_ACTIVE_SUPPORT_EFFECTS = PURE_SUPPORT_ACTIVE_EFFECTS | HYBRID_SUPPORT_ACTIVE_EFFECTS

VALID_SUPPORT_PARAMS_BY_EFFECT: dict[str, frozenset[str]] = {
    "ceyin_heji": frozenset(
        {
            "weight_mult",
            "duration_rounds",
            "max_charges",
            "heavy_dr_threshold",
        }
    ),
    "qizheng_xiangsheng": frozenset(
        {
            "duration_actions",
            "qi_luck_base",
            "qi_luck_int_scale",
            "qi_luck_cap",
            "qi_dmg_base",
            "qi_dmg_int_div",
            "qi_dmg_cap",
            "zheng_dr_mult",
            "zheng_heal_base",
            "zheng_heal_int_mult",
            "zheng_heal_hp_cap",
        }
    ),
    "niulang_star_magpie": frozenset(
        {
            "bond_ally_dmg_bonus",
            "bond_ally_duration_actions",
        }
    ),
    "zhinv_cloud_brocade": frozenset(
        {
            "duration_rounds",
            "dr_mult",
            "bond_dr_mult",
            "heal_base",
            "heal_int_mult",
            "heal_hp_cap",
            "bond_heal_mult",
            "bond_heal_hp_cap",
        }
    ),
    "liang_shanbo_pavilion_escort": frozenset(
        {
            "duration_rounds",
            "share_ratio",
            "min_protector_hp_ratio",
        }
    ),
    "xiaomei_weak_point_assault": frozenset(
        {
            "duration_rounds",
            "weight_mult",
            "vuln_bonus",
            "bond_vuln_bonus",
        }
    ),
    "pan_feng_kaishan_liejia": frozenset(
        {
            "armor_break_rounds",
            "self_vuln_bonus",
            "self_vuln_rounds",
        }
    ),
    "xing_daorong_shengqi_lingren": frozenset(
        {
            "bully_dmg_bonus",
            "timid_dmg_penalty",
        }
    ),
}

ACTIVE_OPTION_KEYS = {
    "trigger_chance",
    "damage_multiplier",
    "target_priority",
    "target_priority_chance",
    "execute_hp_ratio",
    "execute_hp_ratio_lt",
    "execute_multiplier",
    "support_effect",
    "cooldown_rounds",
    "normal_round_only",
    "support_params",
}
