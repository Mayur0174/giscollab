# Troubleshooting

Diagnostic messages from the plugin are in **View → Panels → Log Messages → "QGIS Collab"**. Secrets are always
redacted. Enable *Verbose diagnostic logging* in *Server settings* for more detail. Server logs:
`docker compose logs api`.

## Connecting

| Symptom | Cause and fix |
|---------|---------------|
| *Test connection*: "Cannot reach the collaboration server" | Wrong address, server down, or a firewall. Open `https://<server>/health/ready` in a browser. If QGIS uses a proxy, check *Settings → Options → Network*. |
| "Plain HTTP is insecure…" | Use `https://`. For a local test server, tick *Allow insecure HTTP*. |
| SSL/certificate errors, or *Reconnecting – The certificate is self-signed, and untrusted* | The server's certificate is not trusted. With Caddy and a public DNS name this is automatic. With a **self-signed** certificate, run *Server settings → Test connection* and accept the certificate when QGIS asks. Tick *Save SSL server exception* so QGIS does not ask again after a restart. From 1.0.3 the live connection uses the certificate QGIS accepted (that exact certificate only). For a private CA, import it into *Settings → Options → Authentication → Certificate Manager*. |
| Plain HTTP (no certificate) | Tick *Allow insecure HTTP* in *Server settings*. Room keys and annotations are then sent unencrypted, so use it only on a network you trust. |
| Status stays *Reconnecting*, or teammates show as offline | The room was created or joined (that uses HTTPS), but the live connection (WebSocket) fails. Since 1.0.2 the panel shows the reason after "attempt N –", and *Server settings → Test connection* checks the live connection too and explains a failure. Common causes: the reverse proxy or tunnel does not pass WebSocket upgrades on `/ws/` (see deployment.md §2); a proxy configured in *QGIS → Settings → Options → Network* that blocks WebSockets; a certificate QGIS does not trust; or an antivirus or firewall doing HTTPS inspection. The *QGIS Collab* tab in *Log Messages* has `WebSocket:` lines with the details. |
| "The server uses a different collaboration protocol version" | Plugin and server are incompatible. Update the plugin (Install from ZIP) or ask the administrator to update the server. |

## Joining

| Message | Meaning |
|---------|---------|
| "Room not found" | Check the 5 digits, including leading zeros (`04821` is not `4821`). |
| "Invalid room key" (`invalid_key`) | Wrong key. After 5 wrong attempts from your connection within 15 minutes, attempts are refused for 15 minutes. |
| "Too many attempts…" (`room_temporarily_locked`, `rate_limited`) | Brute-force protection. Wait, then try again with the correct key. |
| "The room is full" (`room_full`) | The participant limit is reached. The host can raise it. |
| "The room is locked" (`room_locked`) | The host locked the room. Only people who already joined can rejoin. |
| "The room is closed" (`room_closed`) | The host or administrator closed it. |
| "Your session has expired" | Sessions end after 12 h idle, or 7 days at most. Join again. |

## Working

| Symptom | Cause and fix |
|---------|---------------|
| A change made with a QGIS editing tool snaps back | The server refused it, and the panel says why: a teammate is editing that polygon with the panel's Edit tool, changed it a moment before you, or the shape is invalid. Repeat the edit when possible. |
| QGIS's Undo does nothing after an edit on the shared layer | Each finished edit is saved at once, which clears QGIS's undo history. Use the panel's **Undo**. |
| Nothing happens when I click with Draw | No class is selected, or the map tool was changed. Press Draw again. Check that the panel shows *Connected* (or that offline drawing is allowed). |
| "Invalid geometry: Self-intersection" | The outline crosses itself. Press Backspace to remove the last vertices and redraw. The red marker shows the location. |
| "Outside the project boundary" | The host set a boundary. Keep the polygon inside it. |
| "overlaps …" (`overlap_not_allowed`) | Class rules forbid overlapping certain classes. Adjust the outline. |
| "<name> is editing this annotation" | Someone holds the lock. Wait. Locks expire 60 s after the holder's QGIS stops renewing them. |
| "Your editing lock expired" | Press Enter again. The plugin re-acquires the lock and saves. Your vertices are kept. |
| Conflict dialog | A teammate saved first. Choose *Keep their version* or *Apply my change*. Both versions remain in History. |
| "Cannot undo: the annotation was changed by …" | Undo never overwrites a teammate's newer work. Edit the annotation directly instead. |
| Undo is greyed out right after a change | It becomes available as soon as the server confirms your change, normally within a fraction of a second. |
| *Save failed – will retry automatically* | The server could not be reached when saving. Your change is kept locally and retried every 10 s. |
| Items under *Unsynchronised changes* "needs review" | The server refused the change, for example because the annotation was deleted. Use Retry or Discard. |
| Teammates' cursors or drawings don't appear | Check *View → Show teammates' cursors / drawing previews*. The host may have disabled them (Room settings → Collaboration). |
| Annotations are offset from the image | Wrong image or georeferencing. Use **Image check…** to compare with the room's reference image. |
| The image check reports a different fingerprint | The metadata matches but the file differs (for example a re-export). Use the same file as your team. |
| My layers disappeared | You left the room or closed the project. Annotations are safe on the server. Join again. |

## Server

| Symptom | Fix |
|---------|-----|
| `api` keeps restarting with "COLLAB_SECRET_PEPPER … must be set" | Run `deployment/secrets/generate-secrets.sh`. |
| "Cannot read secret file … Permission denied" | Make the secret files readable (`chmod 644 secrets/*` with `chmod 700 secrets`). See secrets/README.md. |
| `/health/ready` reports `database: down` | Check `docker compose logs db`, disk space, and that `db_password` hasn't changed since the volume was created. |
| Caddy cannot get a certificate | DNS must point to the server, and ports 80/443 must be open from the internet. See `docker compose logs proxy`. |
| Everyone was disconnected at once | The API restarted (update, crash, restart). Clients reconnect and catch up automatically. Check `docker compose logs api`. |
| Host lost access | `docker compose exec api python -m app.cli reset-host <Room ID>`. See deployment.md §8. |

## WebSocket close codes (for log readers)

| Code | Meaning | Client behaviour |
|------|---------|------------------|
| 1000 | normal close | – |
| 1012 | server restarting | reconnect |
| 4002 | heartbeat timeout (no traffic for too long) | reconnect |
| 4008 | too slow: outbound queue overflow | reconnect and catch up |
| 4400 | unsupported protocol version | stops; update the plugin |
| 4401 | not authenticated: session expired, revoked (for example after a key change) or bad first message | rejoin required |
| 4403 | removed by the host | leaves the room |
| 4409 | same session connected elsewhere | this window stops |
| 4410 | room closed | leaves the room |
