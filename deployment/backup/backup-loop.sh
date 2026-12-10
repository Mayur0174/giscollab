#!/bin/sh
# Periodic encrypted PostgreSQL backups (runs inside the "backup" service).
set -eu
INTERVAL_HOURS="${BACKUP_INTERVAL_HOURS:-24}"
while true; do
  /bin/sh /backup/backup.sh || echo "$(date -u +%FT%TZ) backup FAILED" >&2
  sleep "$((INTERVAL_HOURS * 3600))"
done
