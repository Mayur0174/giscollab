#!/bin/sh
# Restore an encrypted backup into the running database.
#
#   docker compose stop api
#   docker compose run --rm --entrypoint /bin/sh backup /backup/restore.sh /backups/collab-YYYYmmddTHHMMSSZ.dump.gpg
#   docker compose start api
#
# The restore replaces the current contents (pg_restore --clean).
set -eu
FILE="${1:?usage: restore.sh /backups/<file>.dump.gpg}"
if [ -f "$FILE.sha256" ]; then
  sha256sum -c "$FILE.sha256"
fi
PGPASSWORD="$(cat "$PGPASSFILE_SOURCE")"
export PGPASSWORD
gpg --batch --quiet --decrypt --passphrase-file "$BACKUP_PASSPHRASE_FILE" --pinentry-mode loopback "$FILE" \
  | pg_restore --clean --if-exists --no-owner --single-transaction --dbname "$PGDATABASE"
echo "Restore of $FILE completed."
