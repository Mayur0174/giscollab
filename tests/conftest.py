"""Shared fixtures: run the real backend against a real PostGIS database.

Required environment variable::

    COLLAB_TEST_DATABASE_URL=postgresql+asyncpg://user:pass@host:port/dbname

The database is reset (Alembic downgrade/upgrade) at the start of the test
session.  A uvicorn server is started as a subprocess on a free port.
"""
from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / "backend"
sys.path.insert(0, str(BACKEND))
sys.path.insert(0, str(ROOT / "tests"))

TEST_PEPPER = "test-pepper-0123456789abcdef0123456789abcdef"


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def _db_url() -> str:
    url = os.environ.get("COLLAB_TEST_DATABASE_URL")
    if not url:
        pytest.skip("COLLAB_TEST_DATABASE_URL is not set; database-backed tests skipped")
    return url


def server_env(extra=None):
    env = dict(os.environ)
    env.update(
        {
            "COLLAB_DATABASE_URL": _db_url(),
            "COLLAB_ENVIRONMENT": "test",
            "COLLAB_SECRET_PEPPER": TEST_PEPPER,
            "COLLAB_RATE_API_PER_MINUTE": "100000",
            "COLLAB_RATE_CREATE_PER_MINUTE": "1000",
            "COLLAB_RATE_LOOKUP_PER_MINUTE": "1000",
            "COLLAB_RATE_JOIN_PER_MINUTE": "1000",
            "COLLAB_DRAWING_EXPIRY_SECONDS": "4",
            "COLLAB_MAINTENANCE_INTERVAL_SECONDS": "1",
            "COLLAB_LOCK_TTL_SECONDS": "60",
            "COLLAB_LOG_LEVEL": "WARNING",
            "PYTHONPATH": str(BACKEND),
        }
    )
    if extra:
        env.update(extra)
    return env


class ServerProcess:
    def __init__(self, env_extra=None, tls=None):
        self.port = _free_port()
        self.env_extra = env_extra or {}
        self.tls = tls  # optional (certfile, keyfile, cafile): serve HTTPS/WSS on https://localhost
        self.proc = None
        self.log_path = Path(os.environ.get("COLLAB_TEST_LOG_DIR", "/tmp")) / f"collab-test-server-{self.port}.log"

    @property
    def url(self) -> str:
        if self.tls:
            return f"https://localhost:{self.port}"
        return f"http://127.0.0.1:{self.port}"

    def start(self) -> None:
        import httpx

        log = open(self.log_path, "ab")
        self.proc = subprocess.Popen(
            [
                sys.executable, "-m", "uvicorn", "app.main:app",
                "--host", "127.0.0.1", "--port", str(self.port),
                "--proxy-headers", "--forwarded-allow-ips", "127.0.0.1",
                "--ws-max-size", "262144",
            ] + (["--ssl-certfile", self.tls[0], "--ssl-keyfile", self.tls[1]] if self.tls else []),
            cwd=str(BACKEND),
            env=server_env(self.env_extra),
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        deadline = time.time() + 30
        while time.time() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError(f"server exited early; see {self.log_path}")
            try:
                verify = self.tls[2] if self.tls else True
                if httpx.get(self.url + "/health/ready", timeout=1, verify=verify).status_code == 200:
                    return
            except Exception:
                pass
            time.sleep(0.2)
        raise RuntimeError("server did not become ready")

    def stop(self) -> None:
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()

    def kill(self) -> None:
        if self.proc and self.proc.poll() is None:
            self.proc.kill()
            self.proc.wait(timeout=10)


@pytest.fixture(scope="session")
def migrated_db():
    url = _db_url()
    env = server_env()
    subprocess.run([sys.executable, "-m", "alembic", "downgrade", "base"], cwd=str(BACKEND), env=env, check=True,
                   capture_output=True)
    subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"], cwd=str(BACKEND), env=env, check=True,
                   capture_output=True)
    return url


@pytest.fixture(scope="session")
def server(migrated_db):
    srv = ServerProcess()
    srv.start()
    yield srv
    srv.stop()


@pytest.fixture
def make_client(server):
    from helpers import CollabClient

    created = []

    def factory(name="user", base_url=None):
        c = CollabClient(base_url or server.url, name)
        created.append(c)
        return c

    yield factory
    for c in created:
        c.close()


@pytest.fixture
def db_exec(migrated_db):
    """Run raw SQL against the test database (for test setup only)."""
    import asyncio

    import asyncpg

    dsn = migrated_db.replace("postgresql+asyncpg://", "postgresql://")

    def run(sql, *args, fetch=False):
        async def go():
            conn = await asyncpg.connect(dsn)
            try:
                if fetch:
                    return await conn.fetch(sql, *args)
                return await conn.execute(sql, *args)
            finally:
                await conn.close()

        return asyncio.run(go())

    return run
