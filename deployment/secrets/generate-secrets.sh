#!/bin/sh
# Create the deployment secrets (run once).  Existing files are kept.
set -eu
cd "$(dirname "$0")"
# Docker Compose mounts secret files into the containers as-is, and the API
# runs as an unprivileged user, so the files must be world-readable.  The
# directory itself is restricted to the owner, so other host users cannot
# reach them.
chmod 700 .
umask 022
gen() {
  if [ -s "$1" ]; then
    echo "keeping existing $1"
  else
    # URL-safe characters only (the DB password is embedded in a connection URL)
    head -c 48 /dev/urandom | base64 | tr -d '\n/+=' | cut -c1-"$2" > "$1"
    echo "created $1"
  fi
}
gen db_password 40
gen secret_pepper 64
gen backup_passphrase 48
echo "Store a copy of backup_passphrase somewhere safe: backups cannot be restored without it."
echo "Never change secret_pepper after rooms exist: existing room keys would stop working."
