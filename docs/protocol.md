# Protocol and API reference (protocol version 1)

All REST endpoints are under `/api/v1`. They take and return JSON. Authenticated endpoints need
`Authorization: Bearer <session token>`. Errors have the form:

```json
{"error": {"code": "version_conflict", "message": "human readable", "details": {"current": {...}}}}
```

## REST endpoints

| Method & path | Auth | Purpose |
|---------------|------|---------|
| `GET /info` | – | Server name, version, protocol version, limits |
| `POST /rooms` | – | Create a room `{project_name, display_name, secret_key, max_participants, project_crs, client_id, classes[], settings}`. Returns `{room, session, host_token}` |
| `POST /rooms/lookup` | – | `{room_code}`. Returns `{project_name, status, joinable, participant_count, max_participants, availability}` |
| `POST /rooms/join` | – | `{room_code, secret_key, display_name, client_id, host_token?}`. Returns `{room, session, role}` |
| `POST /rooms/{code}/leave` | session | Leave (releases locks) |
| `POST /sessions/refresh` | session | Extend the session (sliding TTL) |
| `GET /rooms/{code}` | session | Room detail: settings, classes, participants, revision |
| `PATCH /rooms/{code}` | host | `{project_name?, max_participants?, status?: open/locked, settings?}` |
| `PUT /rooms/{code}/raster` | host | Reference raster metadata `{name, crs, extent[4], width, height, pixel_size_x, pixel_size_y, band_count, fingerprint}` |
| `POST /rooms/{code}/key` | host | `{new_secret_key, revoke_sessions}` |
| `POST /rooms/{code}/close` | host | `{archive}` |
| `POST /rooms/{code}/participants/{pid}/remove` | host | Remove a participant (closes their socket with 4403) |
| `POST /rooms/{code}/host/transfer` | host | `{participant_id}`: offer host role |
| `POST /rooms/{code}/host/accept` | session | `{transfer_id}`. Returns `{host_token, role}` |
| `GET/POST /rooms/{code}/classes`, `PATCH/DELETE /rooms/{code}/classes/{id}` | session (+ `manage_classes`) | Annotation classes |
| `GET /rooms/{code}/features?cursor=&limit=&bbox=` | session | Paged snapshot `{features[], revision, next_cursor, srid}`, consistent across pages |
| `POST /rooms/{code}/features` | session | `{operation_id, class_id, geometry, attributes, drawing_id?}` |
| `GET /rooms/{code}/features/{id}` | session | One feature (including deleted) |
| `PATCH /rooms/{code}/features/{id}` | session | `{operation_id, expected_version, lock_token?, geometry?, class_id?, attributes?, release_lock}` |
| `DELETE /rooms/{code}/features/{id}` | session | body `{operation_id, expected_version, lock_token?}` (soft delete) |
| `POST /rooms/{code}/features/{id}/restore` | session | `{operation_id, expected_version, history_id?}`: new revision from history |
| `POST /features/{id}/locks` | session | Acquire. Returns `{lock_token, expires_at, owner_*}` |
| `POST /features/{id}/locks/renew` | session | `{lock_token}` |
| `DELETE /features/{id}/locks` | session | body `{lock_token}` |
| `GET /rooms/{code}/locks` | session | Active locks |
| `GET /rooms/{code}/history?feature_id=&participant_id=&class_id=&operation_type=&before=&limit=` | session | History, newest first |
| `GET /rooms/{code}/events?after=&limit=` | session | Committed events after a revision. 410 `snapshot_required` if pruned |
| `GET /rooms/{code}/export?format=geojson&crs=EPSG:4326\|project&class_ids=&feature_ids=&bbox=` | session (+ `export`) | GeoJSON FeatureCollection |
| `POST /rooms/{code}/import` | session (+ `import_features`) | `{operation_id, source_srid, source_name, features[], dry_run, skip_duplicates, skip_invalid}`. Returns a report |
| `GET /health/live`, `GET /health/ready` | – | Health |

All mutations are **idempotent**: repeating a request with the same `operation_id` returns the original result,
with `duplicate: true`. Reusing an `operation_id` for a different request returns 409
`operation_id_conflict`.

Main error codes: `invalid_key` (403), `room_not_found` (404), `room_full`, `room_locked`, `room_closed`,
`room_temporarily_locked`, `rate_limited` (429), `session_expired`/`session_revoked` (401),
`participant_removed`, `host_required` (403), `version_conflict` (409, `details.current` holds the latest
feature), `feature_locked` (423, `details.owner_display_name`), `lock_expired` (410), `invalid_lock_token`,
`invalid_geometry` (422, `details.issues[] = {code, message, location?}` with codes `self_intersection`,
`invalid_ring`, `too_few_vertices`, `too_many_vertices`, `coordinates_out_of_range`, `area_too_small`,
`outside_boundary`, `overlap_not_allowed`, `multipolygon_not_allowed`), `room_ids_exhausted` (503).

## WebSocket

`wss://<server>/ws/v1/rooms/{room_code}`. Every message is a JSON envelope:

```json
{"v": 1, "type": "drawing.vertex_added", "id": "<uuid>", "room": "04821",
 "seq": null, "ts": "2026-12-10T06:00:00+00:00", "sender": "<participant uuid>", "data": {...}}
```

Committed events have an integer `seq`. Ephemeral messages have `seq: null`. Clients send
`{"v": 1, "type": ..., "id": ..., "data": {...}}`.

### Handshake

1. The client connects and sends, within 10 s:
   `{"type": "auth", "data": {"token": "<session token>", "last_revision": 41, "client": "qgis-collab/1.0"}}`.
2. The server answers `welcome`:
   `{protocol_version, participant_id, session_id, role, revision, replayed, snapshot_required, participants[], drawings[], locks[], server_time, heartbeat_seconds, idle_timeout_seconds, max_message_bytes}`.
   The `replayed` missed events then follow in order. If `snapshot_required` is true, the client reloads a
   snapshot over REST.
3. The client sends `ping` every 15 s. The server answers `pong {revision}`, which lets the client detect
   trailing events it missed.

### Client → server (ephemeral)

| Type | Data |
|------|------|
| `ping` | `{}` |
| `cursor.moved` | `{x, y}` in the room CRS (throttled 10–20 Hz) |
| `cursor.hidden` | `{}` |
| `presence.update` | `{activity, class_id?}` |
| `drawing.started` / `drawing.reset` | `{drawing_id, class_id?, vertices[[x,y]...]}` (`reset` re-announces the full state) |
| `drawing.vertex_added` | `{drawing_id, index, x, y}` (`index` must equal the current vertex count) |
| `drawing.vertex_removed` | `{drawing_id, index}` (last vertex) |
| `drawing.cursor_moved` | `{drawing_id, x, y}` |
| `drawing.completed` | `{drawing_id, feature_id?}` |
| `drawing.cancelled` | `{drawing_id, reason?}` |
| `feature.edit_preview` | `{feature_id, geometry}` (only the lock holder) |
| `feature.edit_preview_cleared` | `{feature_id}` |
| `sync.request` | `{after}`. Answered with `sync.events {events[], revision}` or `sync.snapshot_required` |

### Server → client (ephemeral)

`participant.joined/updated/left/removed`, `cursor.moved {participant_id, x, y}`, `cursor.hidden`,
`drawing.started/state/vertex_added/vertex_removed/cursor_moved/completed/cancelled/expired` (with
`participant_id` and `vertex_count`), `feature.locked {feature_id, participant_id, expires_at}`,
`feature.unlocked`, `feature.edit_preview`, `feature.edit_preview_cleared`, `host.transfer_offered`,
`session.revoked`, `sync.events`, `sync.snapshot_required`, `pong`, and
`error {code, message, ...}`. Error codes include `drawing_out_of_sync` and `drawing_unknown` (the client
answers with `drawing.reset`), `lock_required`, `rate_limited` and `invalid_message`.

### Server → client (committed, with `seq`)

`feature.created`, `feature.updated` (`{feature}`), `feature.deleted` (`{feature_id, version, feature}`),
`features.bulk_imported` (`{count}`; the client reloads a snapshot), `class.created/updated` (`{class}`),
`class.deleted`, `room.updated` (public settings), `room.key_rotated`, `room.host_changed`, `room.closed`.

### Rules

- Committed events are applied strictly in `seq` order. A gap triggers a REST fetch of the missing range.
  Duplicates (`seq <= revision`) are ignored.
- Upserts are version-aware. A deleted feature leaves a tombstone, so a late "updated" event cannot bring it
  back.
- Coalesced message types (`cursor.moved`, `drawing.cursor_moved`, `feature.edit_preview`) may be dropped in
  favour of newer ones when a client is slow. Committed events are never dropped: an overflowing connection is
  closed with 4008, and the client catches up after reconnecting.
- Inbound messages are limited per connection, with a maximum size of 256 KiB.
