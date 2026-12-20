from __future__ import annotations

import json
from dataclasses import asdict

from django.core.management.base import BaseCommand

from accounts.anti_alt.enforcer import acquire_anti_alt_scan_lock, release_anti_alt_scan_lock, run_anti_alt_monitor_scan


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
        if dry_run:
            # Do not hold or collide with the production scan lock during read-only previews.
            summary = run_anti_alt_monitor_scan(dry_run=True)
            self.stdout.write(json.dumps(asdict(summary), ensure_ascii=False, indent=2))
            return
        lock_token, lock_status = acquire_anti_alt_scan_lock()
        if lock_status == "unavailable":
            self.stdout.write(json.dumps({"skipped_lock_unavailable": True}, ensure_ascii=False, indent=2))
            return
        if lock_status != "acquired":
            self.stdout.write(json.dumps({"skipped_locked": True}, ensure_ascii=False, indent=2))
            return
        try:
            summary = run_anti_alt_monitor_scan(dry_run=False)
        finally:
            release_anti_alt_scan_lock(lock_token)
        self.stdout.write(json.dumps(asdict(summary), ensure_ascii=False, indent=2))
