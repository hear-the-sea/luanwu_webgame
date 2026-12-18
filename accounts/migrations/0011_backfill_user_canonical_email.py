from __future__ import annotations

from django.db import migrations

from accounts.anti_alt.email_policy import canonicalize_email


def backfill_canonical_emails(apps, schema_editor) -> None:
    User = apps.get_model("accounts", "User")
    db_alias = schema_editor.connection.alias
    batch = []
    queryset = (
        User.objects.using(db_alias)
        .exclude(email__isnull=True)
        .exclude(email="")
        .filter(canonical_email="")
        .only("id", "email", "canonical_email")
    )
    for user in queryset.iterator(chunk_size=500):
        canonical = canonicalize_email(user.email)
        if canonical:
            user.canonical_email = canonical
            batch.append(user)
        if len(batch) >= 500:
            User.objects.using(db_alias).bulk_update(batch, ["canonical_email"], batch_size=500)
            batch.clear()
    if batch:
        User.objects.using(db_alias).bulk_update(batch, ["canonical_email"], batch_size=500)


class Migration(migrations.Migration):
    dependencies = [
        ("accounts", "0010_anti_alt_monitoring_and_sanctions"),
    ]

    operations = [
        migrations.RunPython(backfill_canonical_emails, migrations.RunPython.noop),
    ]
