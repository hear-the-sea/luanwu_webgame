"""为存量处于待领取状态的倩女幽魂剧情门客补发可领取奖励邮件。"""

from django.db import migrations
from django.db.models import Q

from gameplay.services.qiannv_rewards import _ROLE_TEMPLATES, build_pending_guest_mail_payload


def backfill_qiannv_pending_claim_mails(apps, schema_editor):
    database = schema_editor.connection.alias
    progress_model = apps.get_model("gameplay", "QiannvProgress")
    message_model = apps.get_model("gameplay", "Message")
    template_model = apps.get_model("guests", "GuestTemplate")

    pending_rows = list(
        progress_model.objects.using(database)
        .filter(Q(xiaoqian_pending=True) | Q(yan_pending=True))
        .values("manor_id", "xiaoqian_pending", "yan_pending")
    )
    if not pending_rows:
        return

    templates = {
        tpl.key: tpl for tpl in template_model.objects.using(database).filter(key__in=tuple(_ROLE_TEMPLATES.values()))
    }
    manor_ids = [row["manor_id"] for row in pending_rows]
    existing_roles: set[tuple[int, str]] = set()
    for manor_id, attachments in (
        message_model.objects.using(database)
        .filter(manor_id__in=manor_ids, is_claimed=False)
        .values_list("manor_id", "attachments")
    ):
        if isinstance(attachments, dict):
            entry = attachments.get("qiannv_guest")
            if isinstance(entry, dict) and isinstance(entry.get("role"), str):
                existing_roles.add((manor_id, entry["role"]))

    to_create = []
    for row in pending_rows:
        manor_id = row["manor_id"]
        for role, template_key in _ROLE_TEMPLATES.items():
            if not row[f"{role}_pending"] or (manor_id, role) in existing_roles:
                continue
            template = templates.get(template_key)
            if template is None:
                continue
            title, body, attachments = build_pending_guest_mail_payload(role, template)
            to_create.append(
                message_model(
                    manor_id=manor_id,
                    kind="reward",
                    title=title,
                    body=body,
                    attachments=attachments,
                    is_claimed=False,
                    is_deletion_protected=True,
                    is_read=False,
                )
            )
            existing_roles.add((manor_id, role))

    if to_create:
        message_model.objects.using(database).bulk_create(to_create, batch_size=200)


class Migration(migrations.Migration):
    dependencies = [("gameplay", "0358_qiannv_optimizations")]
    operations = [migrations.RunPython(backfill_qiannv_pending_claim_mails, migrations.RunPython.noop)]
