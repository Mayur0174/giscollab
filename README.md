# GISCollab – QGIS Collab

**One Map. One Team. Real-Time Collaboration.**

QGIS Collab is a QGIS plugin plus a collaboration server that lets a small team
(2–5 annotators, up to 10) draw and edit polygon annotations on the same
satellite image **at the same time**. Teammates see each other's polygons form
vertex by vertex, see each other's cursors, edit safely with server-side locks,
and never lose work across disconnections or crashes.

- **Rooms without accounts.** The server issues a 5-digit Room ID. The host picks a 5-digit secret key.
  Keys are salted and hashed, attempts are rate-limited, and repeated failures lock attempts out for a while.
- **Live collaboration.** Live drawing (10–20 updates/s), live cursors in map coordinates, live edit previews.
  Everything is relayed over a WebSocket.
- **Safe concurrent editing.** Server-side feature locks with expiry and renewal, optimistic versioning,
  idempotent operations, server-ordered events with gap detection and snapshot recovery.
- **Resilient.** Automatic reconnection and catch-up. A local SQLite recovery store keeps unsent changes and
  unfinished drawings. Offline mode lets you keep creating annotations.
- **Annotation management.** Multiple custom classes (one layer with a class field, or one layer per class),
  geometry validation, configurable overlap rules, history with non-destructive restore, and
  collaborative-safe undo/redo.
- **Interoperable.** GeoJSON/GeoPackage export and import with CRS confirmation and a dry-run preview.
  A raster metadata check confirms that everyone uses the same image. **Imagery is never uploaded.**
- **Deployable.** FastAPI + PostgreSQL/PostGIS + Alembic, Docker Compose with Caddy (automatic HTTPS/WSS)
  and encrypted backups.

## Repository layout

| Path | Contents |
|------|----------|
| `qgis_plugin/qgis_collab/` | The QGIS plugin (Python, Qt via `qgis.PyQt`, no third-party packages) |
| `backend/` | Collaboration server (FastAPI, SQLAlchemy async, PostGIS, Alembic migrations, admin CLI, Dockerfile) |
| `deployment/` | Docker Compose stack, Caddy reverse proxy, backup/restore scripts, secret generation |
| `tests/` | Unit, integration, multi-user, performance and headless QGIS end-to-end tests |
| `scripts/` | `package_plugin.py` (plugin ZIP), `make_project_zip.py` (project ZIP) |
| `docs/` | Architecture, installation, deployment/admin guide, user guide, troubleshooting, protocol, status |

## Quick start

**Server** (on a host with Docker and a DNS name):

```sh
cd deployment
cp env.example .env              # set COLLAB_DOMAIN
./secrets/generate-secrets.sh    # creates DB password, key pepper, backup passphrase
docker compose up -d --build
curl https://$COLLAB_DOMAIN/health/ready
```

**Plugin:**

```sh
python3 scripts/package_plugin.py    # -> dist/qgis_collab-1.0.0.zip
```

In QGIS, open *Plugins → Manage and Install Plugins → Install from ZIP*. Then open the **QGIS Collab** panel,
go to *Server settings* and enter `https://<your domain>`. Then use *Create Room* or *Join Room*.

## Documentation

- [Architecture](docs/architecture.md)
- [Installation](docs/installation.md)
- [Deployment & administration](docs/deployment.md) (HTTPS, backups/restore, monitoring, updates, host recovery)
- [User guide](docs/user-guide.md)
- [Free self-hosting guide (PDF)](docs/self-hosting-guide.pdf)
- [Troubleshooting](docs/troubleshooting.md)
- [Protocol & API reference](docs/protocol.md)
- [Implementation status & test report](docs/implementation-status.md)

## Running the tests

```sh
python3 -m venv .venv && . .venv/bin/activate
pip install -r backend/requirements-dev.txt
docker run -d --name collab-testdb -e POSTGRES_USER=collab -e POSTGRES_PASSWORD=collab \
  -e POSTGRES_DB=collab_test -p 55432:5432 postgis/postgis:16-3.4
export COLLAB_TEST_DATABASE_URL=postgresql+asyncpg://collab:collab@localhost:55432/collab_test
pytest                      # backend, integration, multi-user, performance, QGIS plugin suite
```

The QGIS plugin suite needs a Python interpreter with the QGIS bindings. It is detected automatically, or you can
set `QGIS_PYTHON`. If no such interpreter is found, the suite is skipped.
