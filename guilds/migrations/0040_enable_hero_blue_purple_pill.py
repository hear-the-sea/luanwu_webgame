from django.db import migrations

BLUE_PURPLE_PILL_CONTRIBUTION_COST = 10000


def enable_hero_blue_purple_pill(apps, schema_editor):
    guild_model = apps.get_model("guilds", "Guild")
    technology = apps.get_model("guilds", "GuildTechnology")
    warehouse = apps.get_model("guilds", "GuildWarehouse")
    database = schema_editor.connection.alias
    for guild in guild_model.objects.using(database).all().iterator():
        tech, _created = technology.objects.using(database).get_or_create(
            guild_id=guild.pk,
            tech_key="hero_blue_purple_pill",
            defaults={"category": "hero", "level": 0, "max_level": 1},
        )
        updates = {}
        if tech.category != "hero":
            updates["category"] = "hero"
        if tech.max_level != 1:
            updates["max_level"] = 1
        effective_level = min(max(0, int(tech.level or 0)), 1)
        if tech.level != effective_level:
            updates["level"] = effective_level
        if updates:
            technology.objects.using(database).filter(pk=tech.pk).update(**updates)
        # 保留已有等级和当前研究路线，已完成英雄系的帮会可在当前路线完成后补研蓝转紫天赋。
        completed = list(guild.completed_technology_routes or [])
        if effective_level < 1 and "hero" in completed:
            guild_model.objects.using(database).filter(pk=guild.pk).update(
                completed_technology_routes=[key for key in completed if key != "hero"]
            )
    warehouse.objects.using(database).filter(item_key="blue_to_purple_pill").update(
        contribution_cost=BLUE_PURPLE_PILL_CONTRIBUTION_COST
    )


class Migration(migrations.Migration):
    dependencies = [("guilds", "0039_personal_guild_mission_participation")]

    operations = [migrations.RunPython(enable_hero_blue_purple_pill, migrations.RunPython.noop)]
