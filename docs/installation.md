# Installation

## Requirements

| Component | Requirement |
|-----------|-------------|
| QGIS | 3.28 LTR or newer (3.x). Tested headless with QGIS 3.34 on Linux. |
| Server | Linux host with Docker Engine 24+ and Docker Compose v2, a DNS name, ports 80 and 443 open |
| Network | Annotators need HTTPS and WebSocket (WSS) access to the server |

The plugin uses only the Python and Qt modules bundled with QGIS. It installs nothing into your Python
environment.

## Install the plugin

1. Build the ZIP (or use the one you were given):

   ```sh
   python3 scripts/package_plugin.py      # -> dist/qgis_collab-1.0.2.zip
   ```

2. In QGIS: **Plugins → Manage and Install Plugins… → Install from ZIP**, select the file and press
   **Install Plugin**.
3. Click the **QGIS Collab** toolbar button (or **Plugins → QGIS Collab → QGIS Collab**) to open the panel.
4. Open **Server settings…**, enter your server address (for example `https://collab.example.com`) and press
   **Test connection**. The server's version and protocol are shown.

### Updating or removing

Install a newer ZIP the same way. QGIS replaces the old version. To remove the plugin, use *Manage and Install
Plugins → Installed → QGIS Collab → Uninstall*. Your settings (server URL, display name) remain in the QGIS
profile. Host capabilities remain in the QGIS authentication database
(*Settings → Options → Authentication*), where you can delete them.

### Host capability storage and the master password

When you create a room, the plugin stores the host capability in the QGIS authentication database, which is
encrypted with your QGIS master password. QGIS asks you to set a master password the first time. QGIS can keep
the master password in your operating-system keychain: see *Settings → Options → Authentication*. If you
decline, the plugin shows a one-time **recovery token** instead. Keep it in a password manager.

## Install the server

See [deployment.md](deployment.md) for the full guide. In short:

```sh
git clone <this repository> && cd giscollab/deployment
cp env.example .env               # set COLLAB_DOMAIN=collab.example.com
./secrets/generate-secrets.sh
docker compose up -d --build
```

### Development server (no Docker)

```sh
python3 -m venv .venv && . .venv/bin/activate
pip install -r backend/requirements.txt
docker run -d --name collab-db -e POSTGRES_USER=collab -e POSTGRES_PASSWORD=collab -e POSTGRES_DB=collab \
  -p 5432:5432 postgis/postgis:16-3.4
cd backend
export COLLAB_ENVIRONMENT=development
export COLLAB_DATABASE_URL=postgresql+asyncpg://collab:collab@localhost:5432/collab
export COLLAB_SECRET_PEPPER=$(python3 -c "import secrets;print(secrets.token_urlsafe(48))")
alembic upgrade head
uvicorn app.main:app --port 8000 --ws-max-size 262144
```

Then use `http://localhost:8000` as the server URL in the plugin. Plain HTTP is accepted only for
`localhost`, or when *Allow insecure HTTP* is ticked.
