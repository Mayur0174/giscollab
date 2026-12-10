"""Test helpers: a real HTTP + WebSocket client for the QGIS Collab server.

These helpers talk to an actual running uvicorn server (started by
``tests/conftest.py``) backed by a real PostgreSQL/PostGIS database.
Nothing is mocked.
"""
from __future__ import annotations

import json
import queue
import random
import threading
import time
import uuid
from typing import Any, Callable, Dict, List, Optional

import httpx
from websockets.sync.client import connect as ws_connect


def random_ip() -> str:
    return f"10.{random.randint(0, 255)}.{random.randint(0, 255)}.{random.randint(1, 254)}"


def square(x: float, y: float, size: float = 10.0) -> Dict[str, Any]:
    return {
        "type": "Polygon",
        "coordinates": [[[x, y], [x + size, y], [x + size, y + size], [x, y + size], [x, y]]],
    }


class ApiError(Exception):
    def __init__(self, response: httpx.Response):
        self.status = response.status_code
        try:
            self.body = response.json()
        except Exception:
            self.body = {"raw": response.text}
        self.code = (self.body.get("error") or {}).get("code") if isinstance(self.body, dict) else None
        super().__init__(f"HTTP {self.status}: {self.body}")


class CollabClient:
    """One simulated annotator (own IP, own session, own WebSocket)."""

    def __init__(self, base_url: str, name: str = "user", ip: Optional[str] = None):
        self.base_url = base_url.rstrip("/")
        self.name = name
        self.ip = ip or random_ip()
        self.client_id = str(uuid.uuid4())
        self.http = httpx.Client(base_url=self.base_url, timeout=20.0)
        self.token: Optional[str] = None
        self.room_code: Optional[str] = None
        self.participant_id: Optional[str] = None
        self.host_token: Optional[str] = None
        self.room: Dict[str, Any] = {}
        self.ws = None
        self.events: "queue.Queue[Dict[str, Any]]" = queue.Queue()
        self.all_events: List[Dict[str, Any]] = []
        self.revision = 0
        self._reader: Optional[threading.Thread] = None
        self.closed_code: Optional[int] = None

    # ------------------------------------------------------------------ http
    def headers(self) -> Dict[str, str]:
        h = {"X-Forwarded-For": self.ip}
        if self.token:
            h["Authorization"] = f"Bearer {self.token}"
        return h

    def request(self, method: str, path: str, expect: Optional[int] = None, **kw) -> Any:
        r = self.http.request(method, path, headers=self.headers(), **kw)
        if r.status_code >= 400:
            raise ApiError(r)
        if expect is not None:
            assert r.status_code == expect, (r.status_code, r.text)
        if r.status_code == 204 or not r.content:
            return None
        return r.json()

    def create_room(self, key: str = "74829", crs: str = "EPSG:32643", classes=None, **extra) -> Dict[str, Any]:
        body = {
            "project_name": extra.pop("project_name", "Pune Satellite Annotation"),
            "display_name": self.name,
            "secret_key": key,
            "project_crs": crs,
            "client_id": self.client_id,
            "classes": classes
            if classes is not None
            else [
                {"name": "Buildings", "color": "#e31a1c", "validation_rules": {"allow_self_overlap": False}},
                {"name": "Vegetation", "color": "#33a02c"},
            ],
        }
        body.update(extra)
        data = self.request("POST", "/api/v1/rooms", json=body)
        self._adopt(data)
        self.host_token = data["host_token"]
        return data

    def join(self, room_code: str, key: str, host_token: Optional[str] = None) -> Dict[str, Any]:
        body = {"room_code": room_code, "secret_key": key, "display_name": self.name, "client_id": self.client_id}
        if host_token:
            body["host_token"] = host_token
        data = self.request("POST", "/api/v1/rooms/join", json=body)
        self._adopt(data)
        return data

    def _adopt(self, data: Dict[str, Any]) -> None:
        self.token = data["session"]["token"]
        self.room = data["room"]
        self.room_code = data["room"]["room_code"]
        self.participant_id = data["session"]["participant_id"]
        self.revision = data["room"]["revision"]

    def class_id(self, name: str) -> str:
        for c in self.room["classes"]:
            if c["name"] == name:
                return c["id"]
        raise KeyError(name)

    def create_feature(self, geometry, class_name="Vegetation", op_id=None, attributes=None) -> Dict[str, Any]:
        return self.request(
            "POST",
            f"/api/v1/rooms/{self.room_code}/features",
            json={
                "operation_id": op_id or str(uuid.uuid4()),
                "class_id": self.class_id(class_name),
                "geometry": geometry,
                "attributes": attributes or {},
            },
        )

    def update_feature(self, fid: str, version: int, op_id=None, **fields) -> Dict[str, Any]:
        body = {"operation_id": op_id or str(uuid.uuid4()), "expected_version": version}
        body.update(fields)
        return self.request("PATCH", f"/api/v1/rooms/{self.room_code}/features/{fid}", json=body)

    def delete_feature(self, fid: str, version: int, op_id=None, lock_token=None) -> Dict[str, Any]:
        body = {"operation_id": op_id or str(uuid.uuid4()), "expected_version": version}
        if lock_token:
            body["lock_token"] = lock_token
        return self.request("DELETE", f"/api/v1/rooms/{self.room_code}/features/{fid}", json=body)

    def lock(self, fid: str) -> Dict[str, Any]:
        return self.request("POST", f"/api/v1/features/{fid}/locks")

    def unlock(self, fid: str, token: str) -> None:
        self.request("DELETE", f"/api/v1/features/{fid}/locks", json={"lock_token": token})

    def features(self, **params) -> Dict[str, Any]:
        return self.request("GET", f"/api/v1/rooms/{self.room_code}/features", params=params)

    # ------------------------------------------------------------- websocket
    def connect(self, last_revision: Optional[int] = None, wait_welcome: bool = True) -> Dict[str, Any]:
        url = self.base_url.replace("http://", "ws://").replace("https://", "wss://")
        self.ws = ws_connect(f"{url}/ws/v1/rooms/{self.room_code}", additional_headers={"X-Forwarded-For": self.ip},
                             open_timeout=10, max_size=2 ** 22)
        auth = {"v": 1, "type": "auth", "data": {"token": self.token}}
        if last_revision is not None:
            auth["data"]["last_revision"] = last_revision
        self.ws.send(json.dumps(auth))
        self.closed_code = None
        self.events = queue.Queue()
        self._reader = threading.Thread(target=self._read_loop, args=(self.ws, self.events), daemon=True)
        self._reader.start()
        if wait_welcome:
            return self.wait_for("welcome", timeout=10)
        return {}

    def _read_loop(self, ws, q) -> None:
        try:
            for raw in ws:
                msg = json.loads(raw)
                msg["_recv"] = time.perf_counter()
                if msg.get("seq") is not None:
                    self.revision = max(self.revision, msg["seq"])
                self.all_events.append(msg)
                q.put(msg)
        except Exception:
            pass
        finally:
            try:
                self.closed_code = ws.close_code
            except Exception:
                self.closed_code = -1
            q.put({"type": "_closed", "code": self.closed_code})

    def send(self, mtype: str, data: Dict[str, Any]) -> None:
        self.ws.send(json.dumps({"v": 1, "type": mtype, "id": str(uuid.uuid4()), "data": data}))

    def wait_for(self, mtype: str, timeout: float = 5.0, predicate: Optional[Callable[[Dict[str, Any]], bool]] = None) -> Dict[str, Any]:
        deadline = time.time() + timeout
        skipped = []
        while True:
            remaining = deadline - time.time()
            if remaining <= 0:
                raise TimeoutError(f"{self.name}: no '{mtype}' within {timeout}s; saw {[m.get('type') for m in skipped][-15:]}")
            try:
                msg = self.events.get(timeout=remaining)
            except queue.Empty:
                continue
            if msg.get("type") == mtype and (predicate is None or predicate(msg)):
                return msg
            if msg.get("type") == "_closed" and mtype != "_closed":
                raise ConnectionError(f"{self.name}: socket closed ({msg.get('code')}) while waiting for {mtype}")
            skipped.append(msg)

    def drain(self) -> List[Dict[str, Any]]:
        out = []
        while True:
            try:
                out.append(self.events.get_nowait())
            except queue.Empty:
                return out

    def disconnect(self) -> None:
        if self.ws is not None:
            try:
                self.ws.close()
            except Exception:
                pass
            if self._reader:
                self._reader.join(timeout=5)
            self.ws = None

    def close(self) -> None:
        self.disconnect()
        self.http.close()
