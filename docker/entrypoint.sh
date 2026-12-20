#!/usr/bin/env bash
set -euo pipefail

export DJANGO_SETTINGS_MODULE="${DJANGO_SETTINGS_MODULE:-config.settings}"

python - <<'PY'
import os
import time

import django
from django.db import connections
from django.db.utils import OperationalError

os.environ.setdefault("DJANGO_SETTINGS_MODULE", os.environ.get("DJANGO_SETTINGS_MODULE", "config.settings"))
django.setup()

deadline = time.time() + int(os.environ.get("DJANGO_WAIT_FOR_DB_SECONDS", "60"))
while True:
    try:
        connections["default"].ensure_connection()
        break
    except OperationalError as exc:
        if time.time() > deadline:
            raise
        print(f"[entrypoint] waiting for db... ({exc})")
        time.sleep(1)
PY

python - <<'PY'
import os
import time

import django
from django.conf import settings
from django.core.cache import cache

os.environ.setdefault("DJANGO_SETTINGS_MODULE", os.environ.get("DJANGO_SETTINGS_MODULE", "config.settings"))
django.setup()

deadline = time.time() + int(os.environ.get("DJANGO_WAIT_FOR_REDIS_SECONDS", "60"))
allow_degraded = os.environ.get("DJANGO_ALLOW_CACHE_STARTUP_DEGRADED")
if allow_degraded is None:
    allow_degraded = "1" if settings.DEBUG or getattr(settings, "RUNNING_TESTS", False) else "0"
key = "startup:cache:ping"
while True:
    try:
        cache.set(key, "1", timeout=5)
        cached_value = cache.get(key)
        if cached_value == "1":
            break
        reason = f"unexpected ping value: {cached_value!r}"
    except Exception as exc:
        reason = str(exc)
    if time.time() > deadline:
        message = f"[entrypoint] cache/redis not ready after timeout ({reason})"
        if allow_degraded == "1":
            print(message + ", continuing...")
            break
        raise RuntimeError(message)
    print(f"[entrypoint] waiting for cache/redis... ({reason})")
    time.sleep(1)
PY

if [[ "${DJANGO_RUN_MIGRATIONS:-0}" == "1" && "${1:-}" != "celery" ]]; then
  python manage.py migrate --noinput
fi

if [[ "${DJANGO_REPAIR_ITEM_IMAGES:-${DJANGO_RUN_MIGRATIONS:-0}}" == "1" && "${1:-}" != "celery" ]]; then
  python manage.py repair_item_images
fi

if [[ "${DJANGO_SYNC_GUEST_TEMPLATES:-0}" == "1" && "${1:-}" != "celery" ]]; then
  guest_templates_file="${DJANGO_GUEST_TEMPLATES_FILE:-data/guest_templates.yaml}"
  load_args=(python manage.py load_guest_templates --file "$guest_templates_file")

  if [[ -n "${DJANGO_GUEST_SKILLS_FILE:-}" ]]; then
    load_args+=(--skills-file "$DJANGO_GUEST_SKILLS_FILE")
  fi

  if [[ -n "${DJANGO_GUEST_HEROES_DIR:-}" ]]; then
    load_args+=(--heroes-dir "$DJANGO_GUEST_HEROES_DIR")
  fi

  if [[ "${DJANGO_GUEST_TEMPLATES_SKIP_IMAGES:-0}" == "1" ]]; then
    load_args+=(--skip-images)
  fi

  "${load_args[@]}"
fi

# Run collectstatic for ASGI server startup, release_init's `true`, and dev `manage.py runserver`,
# skipping celery workers and one-off python management commands.
should_collectstatic=0
if [[ "${DJANGO_COLLECTSTATIC:-0}" == "1" ]]; then
  case "${1:-}" in
    uvicorn | daphne | true)
      should_collectstatic=1
      ;;
    python)
      if [[ "${2:-}" == "manage.py" && "${3:-}" == "runserver" ]]; then
        should_collectstatic=1
      fi
      ;;
  esac
fi
if [[ "${should_collectstatic}" == "1" ]]; then
  python manage.py collectstatic --noinput
  python -m scripts.prepare_webp_images --root staticfiles --apply --auto-resize
  if [[ -d media && -w media ]]; then
    python -m scripts.prepare_webp_images --root media --apply --auto-resize
  fi
fi

exec "$@"
