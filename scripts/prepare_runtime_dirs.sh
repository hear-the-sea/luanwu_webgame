#!/usr/bin/env bash
set -euo pipefail

BASE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
RUNTIME_DIR="${BASE_DIR}/runtime"
CURRENT_UID="$(id -u)"

if [[ "${CURRENT_UID}" != "0" && "${CURRENT_UID}" != "10001" ]]; then
  echo "Error: run scripts/prepare_runtime_dirs.sh as root (sudo) or UID 10001 so runtime/celerybeat is owned by appuser (10001:10001)." >&2
  exit 1
fi

mkdir -p \
  "${RUNTIME_DIR}/media/guests" \
  "${RUNTIME_DIR}/media/items" \
  "${RUNTIME_DIR}/media/troops" \
  "${RUNTIME_DIR}/staticfiles" \
  "${RUNTIME_DIR}/celerybeat"

# Restrict write access to appuser (10001:10001) while keeping static/media
# readable by the read-only Caddy container; avoid world-writable permissions.
if [[ "${CURRENT_UID}" == "0" ]]; then
  chown -R 10001:10001 "${RUNTIME_DIR}/media" "${RUNTIME_DIR}/staticfiles" "${RUNTIME_DIR}/celerybeat"
fi
find "${RUNTIME_DIR}/media" "${RUNTIME_DIR}/staticfiles" -type d -exec chmod 0755 {} +
find "${RUNTIME_DIR}/media" "${RUNTIME_DIR}/staticfiles" -type f -exec chmod 0644 {} +
find "${RUNTIME_DIR}/celerybeat" -type d -exec chmod 0700 {} +
find "${RUNTIME_DIR}/celerybeat" -type f -exec chmod 0600 {} +

echo "Prepared runtime directories under ${RUNTIME_DIR}"
