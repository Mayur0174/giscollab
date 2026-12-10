#!/bin/sh
# One encrypted backup: pg_dump (custom format) piped through GnuPG
# symmetric AES-256 encryption.  Plain-text dumps never touch the disk.
#
# Environment: PGHOST, PGUSER, PGDATABASE, PGPASSFILE_SOURCE (password file),
# BACKUP_PASSPHRASE_FILE, BACKUP_RETENTION_DAYS, BACKUP_TARGET (default /backups)
set -eu
umask 077
TARGET="${BACKUP_TARGET:-/backups}"
RETENTION="${BACKUP_RETENTION_DAYS:-14}"
STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
OUT="$TARGET/collab-$STAMP.dump.gpg"
TMP="$OUT.partial"

PGPASSWORD="$(cat "$PGPASSFILE_SOURCE")"
export PGPASSWORD

pg_dump --format=custom --no-owner --compress=6 \
  | gpg --batch --yes --quiet --symmetric --cipher-algo AES256 \
        --passphrase-file "$BACKUP_PASSPHRASE_FILE" --pinentry-mode loopback \
        --output "$TMP"
mv "$TMP" "$OUT"
sha256sum "$OUT" > "$OUT.sha256"
echo "$(date -u +%FT%TZ) backup written: $OUT ($(du -h "$OUT" | cut -f1))"

# retention
find "$TARGET" -maxdepth 1 -name 'collab-*.dump.gpg*' -type f -mtime +"$RETENTION" -print -delete
