"""无数据库渲染真实仓库模板，验证绑定分组显示与操作。"""

import os
from types import SimpleNamespace as Obj

import django
import pytest  # noqa: F401 - 采用隔离测试配置。
from django.template.loader import render_to_string

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
django.setup()


def row(item_id, name, mode, quantity, action=None, effect_type=None):
    resolved_effect_type = effect_type or ("tool" if action else "loot_box")
    supports_batch_use = resolved_effect_type in {"loot_box", "resource_pack"} and quantity >= 1
    template = Obj(
        name=name,
        rarity="blue",
        image=None,
        description="测试道具说明",
        effect_type=resolved_effect_type,
        effect_payload={"action": action} if action else {},
    )
    return Obj(
        id=item_id,
        template=template,
        binding_mode=mode,
        display_is_bound=mode == "bound",
        display_quantity=quantity,
        quantity=quantity,
        transferable_quantity=quantity if mode == "unbound" else 0,
        treasury_deposit_blocked=False,
        category_display="资源包" if resolved_effect_type == "resource_pack" else "道具",
        can_use_in_warehouse=True,
        supports_batch_use=supports_batch_use,
        loot_box_batch_max=min(quantity, 10) if supports_batch_use else 1,
    )


context = {
    "user": Obj(is_authenticated=False),
    "current_tab": "warehouse",
    "categories": [
        {"key": "all", "label": "全部", "count": 4, "url": "?tab=warehouse"},
        {"key": "chest_supply", "label": "宝箱补给", "count": 2, "url": "?tab=warehouse&category=chest_supply"},
        {"key": "equipment", "label": "装备", "count": 0, "url": "?tab=warehouse&category=equipment"},
        {"key": "guest_growth", "label": "门客养成", "count": 2, "url": "?tab=warehouse&category=guest_growth"},
        {
            "key": "blueprint_fragment",
            "label": "图纸碎片",
            "count": 0,
            "url": "?tab=warehouse&category=blueprint_fragment",
        },
        {"key": "utility_item", "label": "功能道具", "count": 0, "url": "?tab=warehouse&category=utility_item"},
        {"key": "material_token", "label": "材料凭证", "count": 0, "url": "?tab=warehouse&category=material_token"},
    ],
    "subcategories": [
        {"key": "all", "label": "全部门客养成", "count": 2, "url": "?tab=warehouse&category=guest_growth"},
        {
            "key": "guest_cultivation",
            "label": "升阶洗炼",
            "count": 2,
            "url": "?tab=warehouse&category=guest_growth&subcategory=guest_cultivation",
        },
    ],
    "selected_category": "guest_growth",
    "selected_subcategory": "all",
    "search_query": "",
    "selected_rarity": "all",
    "rarity_options": [
        {"key": "all", "label": "全部品质"},
        {"key": "orange", "label": "橙色"},
        {"key": "purple", "label": "紫色"},
        {"key": "blue", "label": "蓝色"},
        {"key": "green", "label": "绿色"},
        {"key": "common", "label": "普通"},
    ],
    "binding_filter": "all",
    "binding_options": [
        {"key": "all", "label": "全部状态"},
        {"key": "unbound", "label": "仅看未绑定"},
        {"key": "bound", "label": "仅看已绑定"},
    ],
    "sort_by": "default",
    "sort_options": [
        {"key": "default", "label": "默认（分类与品质）"},
        {"key": "recent", "label": "最近变动"},
        {"key": "rarity", "label": "品质从高到低"},
        {"key": "quantity", "label": "数量从多到少"},
        {"key": "price", "label": "参考价从高到低"},
    ],
    "usable_only": False,
    "has_active_filters": True,
    "reset_filters_url": "?tab=warehouse",
    "inventory_items": [
        row(101, "洗髓丹", "bound", 10, "reroll_growth"),
        row(101, "洗髓丹", "unbound", 3, "reroll_growth"),
        row(102, "宝箱", "bound", 2),
        row(102, "宝箱", "unbound", 4),
        row(103, "中袋银两", "unbound", 1, effect_type="resource_pack"),
    ],
    "guests_for_xisuidan": [
        Obj(
            id=201,
            display_name="孙武",
            level=100,
            xisuidan_used=0,
            force=30,
            intellect=80,
            defense_stat=30,
            template=Obj(rarity="orange"),
        )
    ],
    "pagination": {"total_pages": 1},
    "csrf_token": "browser-test-token",
}
print(render_to_string("gameplay/warehouse.html", context))
