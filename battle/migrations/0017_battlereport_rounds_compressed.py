from __future__ import annotations

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("battle", "0016_alter_trooptemplate_avatar"),
    ]

    operations = [
        migrations.AddField(
            model_name="battlereport",
            name="rounds_compressed",
            field=models.BinaryField(blank=True, editable=False, null=True),
        ),
    ]
