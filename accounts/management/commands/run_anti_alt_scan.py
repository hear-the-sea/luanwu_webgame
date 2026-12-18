from __future__ import annotations

import json
from dataclasses import asdict

from django.core.management.base import BaseCommand

from accounts.anti_alt.enforcer import run_anti_alt_monitor_scan


class Command(BaseCommand):
    help = "Run the multi-signal anti-alt detection and tiered enforcement scan."

    def add_arguments(self, parser) -> None:
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Detect clusters and preview actions without writing sanctions or banning accounts.",
        )

    def handle(self, *args, **options) -> None:
        dry_run = bool(options.get("dry_run"))
        summary = run_anti_alt_monitor_scan(dry_run=dry_run)
        self.stdout.write(json.dumps(asdict(summary), ensure_ascii=False, indent=2))
