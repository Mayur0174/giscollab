# Deployment and administration guide

This guide is for the person who runs the QGIS Collab server.

## 1. Requirements

- A Linux server with Docker Engine 24+ and Docker Compose v2.
- Size: 2 vCPU and 2 GB RAM handle many concurrent rooms of 2–10 people. Annotation data is small:
  polygons, not imagery.
- A DNS name (for example `collab.example.com`) pointing to the server. Ports **80** and **443** must be
  reachable from the internet. Caddy uses them to obtain and renew Let's Encrypt certificates automatically.

## 2. First deployment

```sh
git clone <repository> giscollab && cd giscollab/deployment
cp env.example .env
$EDITOR .env                      # COLLAB_DOMAIN=collab.example.com
./secrets/generate-secrets.sh     # db_password, secret_pepper, backup_passphrase
docker compose up -d --build
docker compose ps                 # db healthy, api healthy, proxy and backup up
curl https://collab.example.com/health/ready
```

`/health/ready` returns `{"status":"ok","database":"up","schema_revision":"0001_initial",...}`.

Give annotators the address `https://collab.example.com`. They enter it in the plugin under
*Server settings*.

### What runs

| Service | Image | Exposure | Notes |
|---------|-------|----------|-------|
| `db` | `postgis/postgis:16-3.4` | internal network only | data in volume `db-data` |
| `api` | built from `backend/` | internal only (port 8000) | runs migrations on start; non-root; read-only filesystem; all capabilities dropped |
| `proxy` | `caddy:2` | 80, 443 (TCP+UDP) | TLS, HSTS, HTTP→HTTPS redirect, WebSocket proxy, `/docs` blocked |
| `backup` | `postgis/postgis:16-3.4` | internal only | encrypted `pg_dump` every `BACKUP_INTERVAL_HOURS` |

> **Single worker.** The API keeps live collaboration state (connections, in-progress drawings, lock cache) in
> memory, so it runs as **one** uvicorn worker. Scale up with a bigger machine. Do not run more API replicas
> behind a load balancer.

### Behind a corporate TLS-inspecting proxy

If `pip` cannot verify certificates while building the image, pass the proxy's CA bundle as a build secret.
The bundle is not stored in the image:

```sh
docker build --secret id=extra_ca,src=/path/to/ca-bundle.crt -t qgis-collab-server:1.0.0 ../backend
docker compose up -d --no-build
```

### Running without Caddy

If you already have a reverse proxy (nginx, Traefik, a cloud load balancer), remove the `proxy` service and
proxy to `api:8000`. Your proxy must:

- terminate TLS and redirect HTTP to HTTPS;
- support WebSocket upgrades on `/ws/` with long timeouts (at least 60 s idle; the client sends a ping every
  15 s);
- set `X-Forwarded-For` to the real client IP (used for rate limiting and lockouts), without trusting the
  value sent by clients;
- allow request bodies up to about 64 MB (large imports).

If your proxy is on another host, set `COLLAB_FORWARDED_ALLOW_IPS` to its address instead of `*`, and do not
publish port 8000.

## 3. Configuration

All settings are environment variables with the `COLLAB_` prefix. Any variable can be read from a file with
`COLLAB_<NAME>_FILE` (Docker secrets). Important settings:

| Variable | Default | Meaning |
|----------|---------|---------|
| `COLLAB_SECRET_PEPPER(_FILE)` | – | **Required in production.** At least 32 characters. Mixed into every room-key hash. Never change it once rooms exist. |
| `COLLAB_DB_HOST/PORT/NAME/USER/PASSWORD(_FILE)` or `COLLAB_DATABASE_URL` | `db`/5432/`collab`/`collab` | Database connection |
| `COLLAB_ENVIRONMENT` | `production` | `development` enables `/docs` and relaxes the pepper check |
| `COLLAB_SESSION_TTL_SECONDS` | 43200 | Session idle lifetime (refreshed while in use) |
| `COLLAB_SESSION_MAX_LIFETIME_SECONDS` | 604800 | Hard session limit |
| `COLLAB_LOCK_TTL_SECONDS` | 60 | Edit lock lifetime (renewed every 20 s by the plugin) |
| `COLLAB_FAILED_ATTEMPTS_PER_IP` / `_WINDOW_SECONDS` | 5 / 900 | Wrong-key attempts before an IP is refused |
| `COLLAB_FAILED_ATTEMPTS_PER_ROOM` / `COLLAB_ROOM_LOCKOUT_WINDOW_SECONDS` | 20 / 3600 | Wrong-key attempts before a room refuses new joins (the host's token still works) |
| `COLLAB_LOCKOUT_SECONDS` | 900 | Duration of a refusal period |
| `COLLAB_RATE_CREATE/LOOKUP/JOIN/API_PER_MINUTE` | 5 / 20 / 10 / 600 | Per-IP rate limits |
| `COLLAB_MAX_PARTICIPANTS_LIMIT` | 10 | Upper bound for any room |
| `COLLAB_DRAWING_EXPIRY_SECONDS` | 120 | An abandoned live drawing disappears for others after this |
| `COLLAB_EVENT_RETENTION_DAYS` / `_MAX_PER_ROOM` | 30 / 50000 | Event log pruning (clients that fall behind further reload a snapshot) |
| `COLLAB_MAX_IMPORT_FEATURES` | 20000 | Features per import request |
| `COLLAB_LOG_LEVEL` | `INFO` | JSON logs on stdout; secrets are redacted |

Rate limits are per client IP. If a whole team works from one office behind NAT, it shares one IP. The
defaults allow 10 joins per minute from one IP. Raise `COLLAB_RATE_JOIN_PER_MINUTE` if a large team joins
at exactly the same time.

## 4. Security checklist

- Serve only over HTTPS (Caddy does this). The plugin refuses plain HTTP except for `localhost`, unless the
  user explicitly allows it.
- Keep `deployment/secrets/` restricted (`0700`). The files are `0644` because Compose bind-mounts them into
  containers that run as an unprivileged user. Store `backup_passphrase` offline as well.
- Room keys are 5 digits by design. Their safety comes from the server-side attempt limits and lockouts.
  Keep those enabled, and keep the room locked (*Room settings → Lock*) once everyone has joined.
- What is never stored or logged: plain room keys, session tokens and host tokens. Only salted, peppered
  hashes or HMACs of these are stored. Logs redact them.
- Imagery is never uploaded. Only geometry, attributes and raster metadata reach the server.
- Update the images regularly (section 7).

## 5. Backups and restore

The `backup` service writes `collab-<UTC timestamp>.dump.gpg` to `BACKUP_DIR` (default
`deployment/backups/`) every `BACKUP_INTERVAL_HOURS`. The dump is a PostgreSQL custom-format dump, encrypted
with AES-256 (GnuPG, symmetric), with a `.sha256` checksum next to it. Backups older than
`BACKUP_RETENTION_DAYS` are removed. Copy the backup directory off the server, for example with a nightly
`rsync` or object storage sync.

Take a backup now:

```sh
docker compose exec backup sh /backup/backup.sh
```

Restore. This **replaces** the current database contents:

```sh
docker compose stop api
docker compose run --rm --entrypoint /bin/sh backup /backup/restore.sh /backups/collab-20261210T063046Z.dump.gpg
docker compose start api
```

The restore verifies the checksum and runs in a single transaction. Clients reconnect automatically.
Clients ahead of the restored state reload a full snapshot.

Inspect a backup without restoring it:

```sh
docker compose exec backup sh -c 'gpg --batch -d --passphrase-file /run/secrets/backup_passphrase \
  --pinentry-mode loopback /backups/<file>.dump.gpg | pg_restore --list | head'
```

## 6. Monitoring

- `GET /health/live`: the process is up. Used by the container healthcheck.
- `GET /health/ready`: database reachable, schema revision, and live counters
  (`rooms`, `connections`, `drawings`). Use it for uptime monitoring.
- Logs are JSON lines on stdout: `docker compose logs -f api`. Useful messages include `room created`,
  `participant joined`, `ws connected/disconnected`, `auth failure` (without the key) and lockouts.
- Statistics: `docker compose exec api python -m app.cli stats`.

## 7. Updates

```sh
git pull
docker compose build api
docker compose up -d          # migrations run automatically at API start
```

Before updating, take a backup (section 5). Connected plugins reconnect within seconds and replay anything they
had not yet saved. To update PostGIS within the same major version, run `docker compose pull db backup` and
then `up -d`. A PostgreSQL major-version upgrade needs a dump and restore.

## 8. Administration tasks

All commands run inside the API container:

```sh
docker compose exec api python -m app.cli list-rooms
docker compose exec api python -m app.cli stats
docker compose exec api python -m app.cli close-room 04821 [--archive]
docker compose exec api python -m app.cli purge-room 04821 --yes      # permanent deletion
```

### Host recovery

If the host lost their computer and has no recovery token:

```sh
docker compose exec api python -m app.cli reset-host 04821
```

This revokes the old host capability and prints a new recovery token, shown only once. Give it to the
legitimate host over a secure channel. Verify their identity first. In the plugin, the host chooses *Join Room*,
enters the room key and their name, ticks **"I am the host on a new computer (use a recovery token)"** and
pastes the token. The plugin then stores it securely.

### Lost room key

Keys cannot be recovered because they are only stored hashed. The host can set a new key under
*Room settings → Security*, optionally disconnecting everyone else. If no host is available, use
`reset-host` first.

## 9. Data retention

Annotations, their full history and participants stay until a room is purged. The event log used for
reconnection catch-up is pruned after `COLLAB_EVENT_RETENTION_DAYS`. Closed and archived rooms cannot be
joined, but they keep their data. Export the data before running `purge-room`.
