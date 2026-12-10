# Architecture

```
┌──────────────── QGIS desktop (each annotator) ─────────────────┐
│  QGIS Collab plugin                                             │
│   ui/ (dock, dialogs) ──► controller.py                         │
│                           │                                     │
│   tools/  drawing, editing, cursors, previews (canvas items)    │
│   services/ sync_manager ─ api_client (QgsNetworkAccessManager) │
│             │            └ websocket_client (QtWebSockets or    │
│             │              built-in RFC 6455 over QSslSocket)    │
│             ├ lock_manager, layer_manager (memory layers)       │
│             └ recovery_manager (SQLite)  session_manager        │
└───────────────┬──────────────────────────────▲──────────────────┘
                │ HTTPS (REST)   WSS (events)  │
        ┌───────▼──────────────────────────────┴───────┐
        │ Caddy: TLS, HSTS, HTTP→HTTPS, WebSocket proxy│
        └───────┬──────────────────────────────────────┘
        ┌───────▼──────────────────────────────────────┐
        │ FastAPI server (single uvicorn worker)        │
        │  api/routes ─ services (rooms, features,      │
        │  locks, classes, history, transfer) ─ events  │
        │  websocket/hub: rooms, connections, live       │
        │  drawings, coalescing queues, lock cache       │
        │  security: scrypt keys, HMAC tokens, limits    │
        └───────┬──────────────────────────────────────┘
        ┌───────▼──────────────────────────────────────┐
        │ PostgreSQL 16 + PostGIS 3.4 (Alembic schema)  │
        └──────────────────────────────────────────────┘
```

## Principles

1. **The server is authoritative.** Every committed change (create, update, delete, restore, class and room
   changes) is validated on the server, written in one transaction, and given a gap-free room sequence number
   (`rooms.last_sequence`). The change is stored in `room_events` and broadcast only after the commit. Clients
   apply events in sequence order.
2. **Ephemeral data never touches the database.** Cursors, in-progress drawings and edit previews are relayed
   through the in-memory hub only. Abandoned drawings expire on the server (`drawing.expired`).
3. **No lost or duplicated work.**
   - Each mutation carries a client-generated `operation_id`. The `operations` ledger returns the original
     result for a retried ID (idempotency).
   - The plugin writes every operation to its SQLite recovery store *before* sending it, and removes it only
     after the server confirms. Transient failures are retried automatically. Rejections are kept for the
     user to review.
   - Updates and deletes carry `expected_version` (optimistic concurrency). Geometry edits also require the
     feature lock.
4. **Imagery stays local.** Only annotation geometry, attributes and raster *metadata* are transmitted.

## Room lifecycle and security

- **Room ID**: a 5-digit string (leading zeros allowed), allocated by the server from random candidates. Any
  collision is retried under a unique constraint, so allocation is race-safe. When the code space is exhausted,
  the server returns a clear error.
- **Room key**: 5 digits, stored as `scrypt(key, salt=per-room random, + server pepper)`. It is compared in
  constant time and never logged.
- **Brute-force protection**: failed attempts are recorded in the database per client IP (5 per 15 minutes)
  and per room (20 per hour). Further attempts are then refused for a while. In-memory sliding-window rate
  limits also cover create, lookup, join and general API use.
- **Sessions**: a successful join returns a random bearer token. Only its HMAC-SHA256 hash is stored. It has a
  sliding TTL (12 h) and a hard maximum lifetime (7 days). The WebSocket authenticates with the token as its
  first message, never in the URL.
- **Host capability** is independent of the key. A separate random host token is returned when the room is
  created. The plugin stores it in the encrypted QGIS authentication database, or, if that is unavailable,
  shows it once as a recovery token. Host role can be transferred (offer and accept). Administrators can issue
  a new token with `app.cli reset-host`.

## Real-time pipeline

```
client A ── drawing.vertex_added ─► hub (validate index, store in-memory drawing) ─► other clients
client A ── POST /features ───────► service: lock room row FOR UPDATE, validate geometry (PostGIS),
                                    insert feature + history + room_event(seq=n), commit
                                    └─► hub.publish(event seq=n) ─► all clients (in order)
```

- **Per-connection bounded queues.** Cursor moves, drawing cursor moves and edit previews are *coalesced*
  (only the latest is kept), so a slow client never makes the server buffer without limit. A connection
  whose queue overflows is closed with code 4008 and recovers by reconnecting.
- **Ordering and gaps.** The hub re-orders events that arrive out of order and fills gaps from the database.
  The client also detects gaps (`seq > revision + 1`) and fetches the missing range over REST
  (`GET /events?after=`). If the range was pruned (HTTP 410), it reloads a snapshot.
- **Reconnection.** The client reconnects with exponential backoff (1, 2, 4, 8, 15, 30 s) and sends
  `last_revision` in `auth`. The welcome message replays the missed events, or sets `snapshot_required`. The
  client then replays its pending operations. These are safe to repeat because of the `operation_id`s.
- **Locks.** A lock lasts 60 s. The holder renews it every 20 s, and renewal is capped at 4 h. Expired locks
  are swept by a maintenance loop that announces `feature.unlocked`. Edit previews are only relayed for the
  lock holder.

## Data model (PostGIS)

| Table | Purpose |
|-------|---------|
| `rooms` | code, name, status (open/locked/closed/archived), key hash and salt, host token hash, CRS/SRID, settings JSON, `last_sequence` |
| `participants` | display name, colour, role (host/participant), `client_id`, removal flag |
| `sessions` | token hash, expiry, revocation |
| `annotation_classes` | name, colours, validation rules (vertex limits, min area, overlap rules) |
| `features` | `geometry(Geometry, srid)` with GIST index, class, attributes JSONB, version, soft delete |
| `feature_locks` | one row per locked feature: owner session, token hash, expiry |
| `annotation_history` | every change with previous and new geometry, attributes and class |
| `room_events` | ordered committed events (pruned by age/count) |
| `operations` | idempotency ledger (room, operation_id → result) |
| `auth_failures` | failed key attempts for lockouts |
| `host_transfers` | pending host transfer offers |

Geometries are stored in the room's CRS (chosen at creation). Clients transform between the canvas CRS and the
room CRS (`utils/crs.py: CrsBridge`). Import and export can reproject on the server (`ST_Transform`).

## Plugin internals

- **Networking never blocks the GUI.** REST uses `QgsNetworkAccessManager`, which respects the QGIS proxy and
  SSL settings and is fully asynchronous with timeouts. The WebSocket uses `QtWebSockets` when the QGIS build
  provides it. Otherwise it uses a small built-in RFC 6455 client on `QSslSocket`, with TLS, masking,
  fragmentation, ping/pong and close handshake. The `QGIS_COLLAB_FORCE_RFC6455` environment variable forces
  the built-in client.
- **Layers** are read-only memory layers in a dedicated layer-tree group. Users cannot edit them directly. All
  changes go through the server and come back as events. A spatial index supports hit-testing. A separate
  "Unsaved annotations (pending sync)" layer shows queued work.
- **Undo/redo** keeps a per-user stack of (before, after, version) entries. Undo is a new compensating
  operation, sent only if the feature is still at the version the user produced. A teammate's newer work is
  never overwritten.
- **Settings**: server URL, display name and an install-specific client ID live in `QgsSettings`. Room keys
  and session tokens are never written to disk.
