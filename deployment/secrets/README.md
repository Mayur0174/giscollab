# Deployment secrets

This directory holds the secret files used by `docker-compose.yml` as Docker
secrets. They are **not** committed (see the repository `.gitignore`).

| File | Purpose |
|------|---------|
| `db_password` | PostgreSQL password for the `collab` user |
| `secret_pepper` | Server-side pepper mixed into every room-key hash (≥ 32 chars). **Never change it** once rooms exist, or all room keys stop working. |
| `backup_passphrase` | Passphrase for the AES-256 encrypted backups. Keep an offline copy: without it backups cannot be restored. |

Create them with:

```sh
./generate-secrets.sh
```

The script restricts this directory to its owner (`0700`). The files inside
are `0644` because Docker Compose bind-mounts them unchanged and the API runs
as an unprivileged user; the directory permission is what keeps other host
users out. Only administrators should have access to this server account.
