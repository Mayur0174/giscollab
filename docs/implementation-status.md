# Implementation status and test report

Status as of version 1.0.0. Everything listed under "Verified" was run in the development environment
described below, and the results shown are the actual outputs. Everything under "Not verified" has **not**
been run, so please treat those items as open until you have checked them in your own environment.

## Test environment

- Linux container, Python 3.12, PostgreSQL 16 + PostGIS 3.4 (Docker image `postgis/postgis:16-3.4`).
- QGIS 3.34 Python bindings (Qt5/PyQt5), run headless with `QT_QPA_PLATFORM=offscreen`.
- Docker Engine with Compose v2 for the production stack (Caddy 2 with an internal CA, because the test
  machine has no public domain name).

## Automated test results

| Suite | Command | Result |
|-------|---------|--------|
| Full pytest (backend unit, API integration, realtime, concurrency, performance + the three plugin wrappers) | `pytest -q` | **71 passed**, 0 failed (≈2 min) |
| QGIS UI click-through: every dock action and every dialog (13 dialog types), not in a room / as member / as host; Create and Join filled in through the real dialogs; export to GeoJSON, Shapefile, Shapefile + GeoJSON and GeoPackage and import back through the dialogs; the *Use QGIS editing tools* toggle | `tests/plugin/qgis_ui_exercise.py http://127.0.0.1:8765` | **0 errors**. It also catches exceptions raised inside Qt slots |
| QGIS plugin end-to-end suite, 2 plugin instances in one QGIS process against a live server over HTTP/WS | `tests/plugin/qgis_plugin_suite.py http://127.0.0.1:8765` | **25 / 25 passed** (1.0.2, including `test_native_qgis_editing_tools`). The 24 earlier scenarios had 9 consecutive clean runs |
| Same plugin suite over **HTTPS/WSS** through Caddy, production compose stack | `COLLAB_TEST_EXTRA_CA=<caddy root> ... https://localhost` | **23 / 23 passed**. The 24th scenario, `test_edit_refused_when_lock_lost`, was added later and was only run over HTTP |
| TLS and connection diagnostics: HTTPS/WSS with a private CA and with a self-signed certificate. The live channel trusts exactly what QGIS trusts: a CA added while QGIS runs, or a self-signed certificate QGIS accepted, and not a different certificate for the same server. *Test connection* checks and explains the live connection | `tests/plugin/qgis_tls_parity.py` (run by pytest with both servers) | **13 / 13 passed** |
| Alembic migration | `alembic upgrade head`, `downgrade base`, `upgrade head` | OK |
| Plugin package | `scripts/package_plugin.py`, then the ZIP extracted and loaded with `qgis.utils.loadPlugin/startPlugin/unloadPlugin` | OK (dock opens, unloads cleanly) |
| Static check | `pyflakes backend qgis_plugin tests scripts` | Clean (one intentional `noqa` import in `migrations/env.py`) |

Measured latency, all on **loopback**, so internet latency comes on top:

| Measurement | Result |
|-------------|--------|
| Vertex event from sender to other clients, 5 users | p50 0.9 ms, p95 1.2 ms |
| Polygon commit (REST) until the broadcast is received | median 12.8 ms |
| Cursor stream at 20 Hz with 5 users | Delivered without backlog. Coalescing is verified by a test |

### Production acceptance criteria (specification §35)

| # | Criterion | Covered by | Result |
|---|-----------|-----------|--------|
| 1 | Room creation (unique 5-digit ID, persisted) | `test_room_creation_and_joining`, `test_room_ids_unique_and_treated_as_strings`, plugin `test_create_room_and_enter` | Pass |
| 2 | Room joining | `test_room_creation_and_joining`, plugin `test_lookup_and_join` | Pass |
| 3 | Live drawing seen before completion | `test_live_drawing_is_seen_before_completion_and_commit_broadcast`, plugin `test_live_drawing_with_mouse_events` (real map-tool mouse events) | Pass |
| 4 | Simultaneous drawing | `test_simultaneous_drawing`, `test_five_clients_simultaneous_creation_ordered_delivery` | Pass |
| 5 | Saving, broadcast to all clients | Realtime and concurrency tests, plugin drawing test (feature appears in B's layer) | Pass |
| 6 | Live editing with lock and preview | `test_live_editing_with_lock`, plugin `test_collaborative_edit_with_lock_and_preview` | Pass |
| 7 | Conflict prevention (one lock winner, clear notice) | `test_concurrent_lock_attempts_single_winner`, `test_lock_contention_notification`, plugin `test_version_conflict_goes_to_review`, `test_edit_refused_when_lock_lost` | Pass |
| 8 | Deletion synchronised | `test_deletion_sync`, `test_simultaneous_deletions`, plugin `test_delete_and_undo` | Pass |
| 9 | Reconnection catch-up | `test_reconnection_replays_missed_events`, `test_reconnect_with_pruned_events_requires_snapshot`, plugin `test_reconnect_catches_up_missed_events`, `test_offline_create_then_sync` | Pass |
| 10 | Persistence across restarts | `test_server_restart_recovery_and_persistence` (server process restarted), plugin `test_leave_and_rejoin_host`; compose stack `down`/`up` with the data volume kept; encrypted backup and restore round-trip | Pass. The "next day" case was simulated with restarts, not real elapsed time |
| 11 | Export (committed only, no previews) | `test_export_geojson_and_filters`, plugin `test_export_geojson_and_gpkg` | Pass |
| 12 | Security (no read, modify, join, lock or host operations without authorisation) | `test_unauthorized_clients_are_rejected`, `test_permissions_enforced_server_side`, `test_ws_auth_required_and_bad_token`, `test_bruteforce_lockout_per_ip`, `test_room_level_lockout_against_distributed_attack`, plugin `test_wrong_key_rejected` | Pass |

### Deployment checks (production compose stack, run once on the test machine)

- `docker compose up -d --build`: the db, api (production mode, read-only root file system, non-root user,
  all capabilities dropped), Caddy and backup containers all became healthy.
- `https://localhost/health/ready` returns OK. `/docs`, `/redoc` and `/openapi.json` return 404. HTTP redirects
  to HTTPS (308). HSTS, `X-Frame-Options` and `X-Content-Type-Options` are present, and the `Server` header is
  removed.
- Backup: an encrypted dump was created (GPG AES256) with a SHA-256 file. It decrypts and contains all tables.
- Restore: rows were deleted, then `restore.sh` brought back all features, history and events. The checksum was
  verified, and the API stayed healthy afterwards.
- Rate limiting: back-to-back test runs against the production limits correctly received
  `429 rate_limited` on join attempts.

## Requirement status (by specification section)

| Area | Status |
|------|--------|
| §3, §5–6 Native plugin, dockable panel, toolbar and menu, installs from ZIP | Implemented and tested headless |
| §7–8 Create and join rooms, 5-digit ID and key, availability lookup, recovery token for the host | Implemented and tested |
| §9 Host capability independent of the key; host controls, transfer, removal, lock room, close or archive, key rotation | Implemented and tested |
| §10–12 Workspace, live drawing engine (start, vertex add and remove, cursor, completed or cancelled, reset and resync, expiry, late joiners) | Implemented and tested |
| §13 Live cursors (throttled, coalesced, CRS-converted, stale cursors hidden, user can turn sharing off) | Implemented and tested |
| §14 Editing with locks (acquire, renew, expire, release), live edit preview, conflict review dialog | Implemented and tested |
| §15 Versioning, idempotent operation IDs, gap-free sequence, gap detection, replay or snapshot | Implemented and tested |
| §16 Annotation layers (read-only memory layer, styled per class), class management | Implemented and tested |
| §17 Satellite image reference metadata and fingerprint check (raster never uploaded) | Implemented. Metadata reading and the mismatch check were run once by hand under QGIS on small generated GeoTIFFs (same image → no warning; different CRS, size or extent → three clear warnings). This is not an automated test, and no real large satellite scene was tested |
| §18 CRS handling (room CRS canonical, per-canvas transforms, WGS84 export) | Implemented and tested (EPSG:3857 and EPSG:4326 canvases in the same test) |
| §19 Validation (client and server: self-intersection, rings, vertex limits, minimum area, boundary, overlap rules) | Implemented and tested |
| §20–21 Automatic saving, SQLite recovery store, offline create-only mode, pending-operation review | Implemented and tested |
| §22 History and restore | Implemented and tested |
| §23 Collaborative-safe undo and redo (refuses to overwrite a teammate's newer change; blocked while a save is in flight) | Implemented and tested |
| §24–26 Database schema, REST API, WebSocket protocol | Implemented. See [protocol.md](protocol.md) |
| §27 Performance | Measured on loopback only (see above) |
| §29 GeoJSON and GeoPackage import and export | Implemented and tested. Shapefile export (alone or together with GeoJSON) added in 1.0.2 |
| QGIS's own editing tools on the shared layer (added in 1.0.2 at the user's request) | Implemented. Tested headless through the layer editing API that the QGIS tools use (add, change geometry, `splitFeatures`, attribute change, delete, single and per-class layers, refusals). The tools themselves were not clicked on a real display |
| §31 Security (scrypt with salt and pepper, hashed tokens, lockouts, rate limits, log redaction, TLS) | Implemented and tested |
| §32 Docker Compose, HTTPS/WSS, backups | Implemented and tested on a local machine with an internal CA |
| §33 Directory structure, §38 deliverables, docs | Delivered |

### Known limitations (by design in 1.0)

- **One API worker process.** Realtime fan-out runs in process. This comfortably covers the target of 2–10
  users per room and many rooms. Scaling horizontally would need a shared broker such as Redis or Postgres
  `LISTEN/NOTIFY`, which is not implemented.
- **Polygons only.** Drawing creates single-part polygons. Multi-part polygons (for example from imports) are
  accepted by default; the host can turn this off in Room settings ("Allow multi-part polygons").
- **QGIS editing tools show no live preview.** With the panel's own Draw and Edit tools teammates see the outline while it is drawn. With QGIS's tools they see each action when it is finished. QGIS-tool edits do not take a lock, so a near-simultaneous change to the same polygon by two people is decided by version: the second save is refused and put back.
- **Offline mode is create-only.** Edits and deletes need a connection, which avoids unresolvable conflicts.
  Queued creations sync on reconnect, and any refusals are listed for review.
- **No user accounts.** Access relies on the room key and the host token, as specified. Anyone who knows a
  room's ID and key can join until the host rotates the key or locks the room.

## Not verified

The following could not be run in the build environment. Please test them before relying on the system in
production:

1. **Interactive desktop QGIS session with a human user.** All QGIS tests drove the real plugin code, map
   canvas, map tools and dialogs headless (offscreen platform). Nobody clicked through the UI on a real
   display, and visual layout or styling was not reviewed.
2. **Windows and macOS QGIS installs.** Only Linux with QGIS 3.34 was tested. QGIS 3.28 (the declared
   minimum) and 3.40 or newer were not tested.
3. **Qt6 / QGIS 4.** The code uses `qgis.PyQt` and enum shims written for Qt6, but it has not been run under
   Qt6.
4. **QtWebSockets transport.** The test QGIS build used the bundled RFC 6455 client over `QSslSocket`.
   The `QWebSocket` path is selected automatically when available, but it was not exercised.
5. **Real internet conditions:** WAN latency, packet loss, proxies, mobile networks, and network changes on
   laptops. Reconnection was tested by killing connections and restarting the server, not on a real flaky
   network.
6. **A real public domain with a Let's Encrypt certificate.** HTTPS was verified with Caddy's internal CA on
   `localhost`.
7. **Five or more separate QGIS processes or machines at once.** The plugin suite uses two plugin instances
   in one QGIS process. Five-plus concurrent clients were verified at the protocol level by the backend
   concurrency tests.
8. **Large datasets:** for example tens of thousands of features in one room, or very large rasters. Paging
   and viewport loading are implemented and tested on small sets only.
9. **Long-running operation:** days of uptime, real next-day rejoin, and backup rotation over weeks.

## Remaining deployment requirements

1. A server with Docker and a public DNS name pointing to it, with ports 80 and 443 reachable.
2. Run `deployment/secrets/generate-secrets.sh` and set `COLLAB_DOMAIN` in `deployment/.env`.
3. `docker compose up -d --build`, then confirm `https://<domain>/health/ready` returns OK.
4. Copy backups off the server, for example by syncing `deployment/backups/` to other storage, and keep
   `backup_passphrase` somewhere safe outside the server.
5. Install `dist/qgis_collab-1.0.3.zip` on each annotator's QGIS and set the server URL to
   `https://<domain>`.
6. Carry out a pilot session with real users to cover the items under "Not verified".

See [deployment.md](deployment.md) for full details.
