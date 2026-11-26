"""同步专属门客吞噬道具「漆黑之剑（武/智/防/敏）」模板与图标。"""

import hashlib
from copy import deepcopy
from pathlib import Path

from django.conf import settings
from django.core.files.storage import default_storage
from django.db import migrations, transaction

from core.utils.image_utils import compress_and_resize_image

ITEM_DEFAULTS = {
    "dark_sword_force": {
        "name": "漆黑之剑（武）",
        "description": "通体漆黑的古朴长剑，剑意凌厉。在专属门客吞噬修行中使用，吞噬后可为专属门客增加200点武力成长权重，不消耗每日吞噬装备次数。",
        "rarity": "orange",
        "tradeable": True,
        "default_bound": False,
        "effect_payload": {"action": "custom_guest_devour", "weight_stat": "force", "weight_gain": 200},
    },
    "dark_sword_intellect": {
        "name": "漆黑之剑（智）",
        "description": "通体漆黑的清雅文剑，剑气澄明。在专属门客吞噬修行中使用，吞噬后可为专属门客增加200点智力成长权重，不消耗每日吞噬装备次数。",
        "rarity": "orange",
        "tradeable": True,
        "default_bound": False,
        "effect_payload": {"action": "custom_guest_devour", "weight_stat": "intellect", "weight_gain": 200},
    },
    "dark_sword_defense": {
        "name": "漆黑之剑（防）",
        "description": "通体漆黑的厚重古剑，剑势沉稳。在专属门客吞噬修行中使用，吞噬后可为专属门客增加200点防御成长权重，不消耗每日吞噬装备次数。",
        "rarity": "orange",
        "tradeable": True,
        "default_bound": False,
        "effect_payload": {"action": "custom_guest_devour", "weight_stat": "defense", "weight_gain": 200},
    },
    "dark_sword_agility": {
        "name": "漆黑之剑（敏）",
        "description": "通体漆黑的轻灵细剑，剑影如风。在专属门客吞噬修行中使用，吞噬后可为专属门客增加200点敏捷成长权重，不消耗每日吞噬装备次数。",
        "rarity": "orange",
        "tradeable": True,
        "default_bound": False,
        "effect_payload": {"action": "custom_guest_devour", "weight_stat": "agility", "weight_gain": 200},
    },
}


def sync_dark_swords(apps, schema_editor):
    database = schema_editor.connection.alias
    ItemTemplate = apps.get_model("gameplay", "ItemTemplate")
    stored_images = {}
    for key in ITEM_DEFAULTS:
        source = Path(settings.BASE_DIR) / "data/images/items" / f"{key}.png"
        if source.exists():
            digest = hashlib.sha256(b"dark-sword-v1:webp:200:85:" + source.read_bytes()).hexdigest()[:24]
            target = f"items/custom_guest/{key}_{digest}.webp"
            if not default_storage.exists(target):
                content, _ = compress_and_resize_image(source, max_size=(200, 200), quality=85, convert_to_webp=True)
                target = default_storage.save(target, content)
            stored_images[key] = target
        else:
            stored_images[key] = f"items/{key}.png"

    with transaction.atomic(using=database):
        for key, data in ITEM_DEFAULTS.items():
            defaults = deepcopy(data)
            defaults.update(
                effect_type="tool",
                image=stored_images[key],
                price=0,
                storage_space=1,
                is_usable=False,
            )
            ItemTemplate.objects.using(database).update_or_create(key=key, defaults=defaults)


class Migration(migrations.Migration):
    dependencies = [("gameplay", "0292_arena_trial_floor_latest_idx")]
    operations = [migrations.RunPython(sync_dark_swords, migrations.RunPython.noop, atomic=True)]
