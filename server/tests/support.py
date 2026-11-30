"""Shared helpers for the stdlib `unittest` suite.

The suite deliberately uses only `unittest`: the server has no third-party
dependencies, and its tests should not need any either. That also means
`python -m unittest` works on a machine with no network and no venv.
"""

from __future__ import annotations

import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

SERVER_ROOT = Path(__file__).resolve().parent.parent
if str(SERVER_ROOT) not in sys.path:
    sys.path.insert(0, str(SERVER_ROOT))

from dsh_sync_server.api import SyncApplication  # noqa: E402
from dsh_sync_server.config import Config  # noqa: E402


class ServerTestCase(unittest.TestCase):
    """A fresh data directory and a fresh application for every test."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="dsh-sync-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.config = Config(data_dir=self.tmp / "data", listen_port=0)
        self.config.data_dir.mkdir(parents=True, exist_ok=True)
        self.app = SyncApplication(self.config)
        self.token = self.app.tokens.add("test-client")
        self.auth = {"authorization": f"Bearer {self.token}"}

    # -------------------------------------------------------------- helpers

    def call(
        self,
        method: str,
        path: str,
        *,
        body: bytes | dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        auth: bool = True,
    ) -> tuple[int, dict[str, str], bytes]:
        """Issue one request through the transport-independent router."""
        if isinstance(body, dict):
            payload = json.dumps(body).encode("utf-8")
        else:
            payload = body or b""
        merged = dict(headers or {})
        if auth:
            merged.update(self.auth)
        return self.app.route(method, path, merged, payload)

    def json_of(self, response: tuple[int, dict[str, str], bytes]) -> Any:
        return json.loads(response[2].decode("utf-8"))

    def create_repo(self, name: str = "Demo", project: dict[str, Any] | None = None) -> None:
        status, _, _ = self.call("PUT", f"/v1/repos/{name}", body=project or {"id": "proj-1", "name": "WorkSpace"})
        self.assertIn(status, (200, 201))

    def push_revision(
        self,
        objects: dict[str, bytes],
        *,
        repo: str = "Demo",
        rev: int = 1,
        lease_id: str | None = None,
    ) -> None:
        """Upload objects, write the manifest, then publish HEAD."""
        for digest, data in objects.items():
            status, _, _ = self.call("PUT", f"/v1/repos/{repo}/objects/{digest}", body=data)
            self.assertIn(status, (201, 204))
        manifest = {
            "schema": 1,
            "repo": repo,
            "rev": rev,
            "files": [{"path": name, "size": len(data), "hash": digest} for name, data in [
                (f"file-{index}", data) for index, (digest, data) in enumerate(objects.items())
            ]],
            "sessions": [],
        }
        status, _, _ = self.call("PUT", f"/v1/repos/{repo}/snapshots/{rev}", body=json.dumps(manifest).encode())
        self.assertEqual(201, status)
        payload: dict[str, Any] = {"rev": rev, "writer": {"hostname": "test"}}
        if lease_id:
            payload["leaseId"] = lease_id
        status, _, body = self.call("PUT", f"/v1/repos/{repo}/head", body=payload)
        self.assertEqual(200, status, body)
