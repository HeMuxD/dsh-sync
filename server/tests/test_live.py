"""End-to-end over a real socket, plus the gc command.

The router tests prove the protocol logic; these prove that the pieces are
actually wired together: a real `ThreadingHTTPServer`, a real HTTP client,
keep-alive reuse, and the on-disk layout the rest of the system depends on.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import threading
import unittest
from http.server import ThreadingHTTPServer

from support import ServerTestCase  # noqa: F401  (imports the package under test)
from dsh_sync_server.api import SyncApplication, SyncRequestHandler


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class LiveServer(unittest.TestCase):
    """Boot one server on an ephemeral port for the whole class."""

    @classmethod
    def setUpClass(cls) -> None:
        import shutil
        import tempfile
        from pathlib import Path

        from dsh_sync_server.config import Config

        cls.tmp = Path(tempfile.mkdtemp(prefix="dsh-sync-live-"))
        cls.config = Config(data_dir=cls.tmp / "data", listen_port=0, request_log=False)
        cls.config.data_dir.mkdir(parents=True, exist_ok=True)
        cls.app = SyncApplication(cls.config)
        cls.token = cls.app.tokens.add("live-client")
        handler = type("_H", (SyncRequestHandler,), {"app": cls.app})
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        cls.server.daemon_threads = True
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)
        import shutil

        shutil.rmtree(cls.tmp, ignore_errors=True)

    def connection(self) -> http.client.HTTPConnection:
        return http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)

    def request(
        self,
        conn: http.client.HTTPConnection,
        method: str,
        path: str,
        body: bytes | None = None,
        *,
        auth: bool = True,
    ) -> tuple[int, dict[str, str], bytes]:
        headers = {"connection": "keep-alive"}
        if auth:
            headers["authorization"] = f"Bearer {self.token}"
        if body is not None:
            headers["content-length"] = str(len(body))
        conn.request(method, path, body=body, headers=headers)
        response = conn.getresponse()
        payload = response.read()
        return response.status, {k.lower(): v for k, v in response.getheaders()}, payload

    def test_full_push_cycle_over_a_socket(self) -> None:
        conn = self.connection()
        try:
            status, _, _ = self.request(conn, "GET", "/v1/health", auth=False)
            self.assertEqual(200, status)

            repo = "LiveDemo"
            status, _, _ = self.request(
                conn, "PUT", f"/v1/repos/{repo}", json.dumps({"id": "p-live", "name": "L"}).encode()
            )
            self.assertIn(status, (200, 201))

            # Ten chunks, uploaded over one keep-alive connection.
            payloads = [f"chunk-{index}".encode() * 100 for index in range(10)]
            for data in payloads:
                status, _, _ = self.request(conn, "PUT", f"/v1/repos/{repo}/objects/{digest(data)}", data)
                self.assertEqual(201, status)

            names = sorted(digest(data) for data in payloads)
            status, headers, body = self.request(conn, "GET", f"/v1/repos/{repo}/objects")
            self.assertEqual(200, status)
            self.assertEqual(names, body.decode().splitlines())

            for data in payloads:
                status, _, fetched = self.request(conn, "GET", f"/v1/repos/{repo}/objects/{digest(data)}")
                self.assertEqual(200, status)
                self.assertEqual(data, fetched)

            manifest = json.dumps({"rev": 1, "files": [], "sessions": []}).encode()
            self.assertEqual(201, self.request(conn, "PUT", f"/v1/repos/{repo}/snapshots/1", manifest)[0])
            self.assertEqual(200, self.request(conn, "PUT", f"/v1/repos/{repo}/head", json.dumps({"rev": 1}).encode())[0])

            status, _, body = self.request(conn, "GET", f"/v1/repos/{repo}")
            self.assertEqual(200, status)
            self.assertEqual(1, json.loads(body)["head"]["rev"])
        finally:
            conn.close()

    def test_protocol_header_is_advertised(self) -> None:
        conn = self.connection()
        try:
            _, headers, _ = self.request(conn, "GET", "/v1/health", auth=False)
            self.assertIn("x-dsh-sync-protocol", headers)
        finally:
            conn.close()

    def test_unknown_route_is_a_clean_404(self) -> None:
        conn = self.connection()
        try:
            status, _, body = self.request(conn, "GET", "/v1/nope")
            self.assertEqual(404, status)
            self.assertEqual("not-found", json.loads(body)["error"])
        finally:
            conn.close()

    def test_wrong_method_is_405(self) -> None:
        conn = self.connection()
        try:
            status, _, body = self.request(conn, "DELETE", "/v1/repos/LiveDemo/objects")
            self.assertEqual(405, status)
            self.assertEqual("method-not-allowed", json.loads(body)["error"])
        finally:
            conn.close()

    def test_head_request_returns_no_body(self) -> None:
        conn = self.connection()
        try:
            data = b"head-test"
            self.request(conn, "PUT", f"/v1/repos/LiveDemo/objects/{digest(data)}", data)
            status, headers, body = self.request(conn, "HEAD", f"/v1/repos/LiveDemo/objects/{digest(data)}")
            self.assertEqual(200, status)
            self.assertEqual(b"", body)
            self.assertEqual(str(len(data)), headers["content-length"])
        finally:
            conn.close()


class GcTests(ServerTestCase):
    def test_gc_keeps_referenced_and_reports_orphans(self) -> None:
        from dsh_sync_server.cli import _gc
        from argparse import Namespace

        self.create_repo("Demo")
        kept = b"referenced"
        orphan = b"orphan"
        self.call("PUT", f"/v1/repos/Demo/objects/{digest(kept)}", body=kept)
        self.call("PUT", f"/v1/repos/Demo/objects/{digest(orphan)}", body=orphan)
        manifest = {"rev": 1, "files": [{"path": "a", "hash": digest(kept)}], "sessions": []}
        self.call("PUT", "/v1/repos/Demo/snapshots/1", body=json.dumps(manifest).encode())
        self.call("PUT", "/v1/repos/Demo/head", body={"rev": 1})

        dry = _gc(Namespace(repo="Demo", apply=False), self.config)
        self.assertEqual(0, dry)
        self.assertTrue(self.app.store.has_object("Demo", digest(orphan)), "dry run must not delete")

        self.assertEqual(0, _gc(Namespace(repo="Demo", apply=True), self.config))
        self.assertTrue(self.app.store.has_object("Demo", digest(kept)))
        self.assertFalse(self.app.store.has_object("Demo", digest(orphan)))

    def test_gc_refuses_when_a_manifest_is_unreadable(self) -> None:
        from argparse import Namespace

        from dsh_sync_server.cli import _gc

        self.create_repo("Demo")
        data = b"only-copy"
        self.call("PUT", f"/v1/repos/Demo/objects/{digest(data)}", body=data)
        # Corrupt a stored manifest: gc must not treat "unparseable" as "no refs".
        path = self.config.repos_dir / "Demo" / "snapshots" / "000001" / "manifest.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"{ this is not json")
        self.assertEqual(0, _gc(Namespace(repo="Demo", apply=True), self.config))
        self.assertTrue(self.app.store.has_object("Demo", digest(data)), "an unreadable manifest must block deletion")


class HttpLayerTests(unittest.TestCase):
    """Wire-level rules that a router unit test cannot see."""

    @classmethod
    def setUpClass(cls) -> None:
        import shutil
        import tempfile
        from pathlib import Path
        from http.server import ThreadingHTTPServer

        from dsh_sync_server.api import SyncApplication, SyncRequestHandler
        from dsh_sync_server.config import Config

        cls.tmp = Path(tempfile.mkdtemp(prefix="dsh-sync-http-"))
        cls.config = Config(data_dir=cls.tmp / "data", listen_port=0, request_log=False)
        cls.config.data_dir.mkdir(parents=True, exist_ok=True)
        cls.app = SyncApplication(cls.config)
        cls.token = cls.app.tokens.add("http-client")
        handler = type("_H2", (SyncRequestHandler,), {"app": cls.app})
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        cls.server.daemon_threads = True
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        import shutil

        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def raw(self, method: str, path: str, body: bytes | None = None, headers: dict[str, str] | None = None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        try:
            merged = {"authorization": f"Bearer {self.token}"}
            merged.update(headers or {})
            conn.putrequest(method, path)
            for key, value in merged.items():
                conn.putheader(key, value)
            if body is not None:
                conn.putheader("content-length", str(len(body)))
            conn.endheaders(body)
            response = conn.getresponse()
            payload = response.read()
            return response.status, {k.lower(): v for k, v in response.getheaders()}, payload
        finally:
            conn.close()

    def test_204_has_no_content_length(self) -> None:
        # RFC 7230 3.3.2 forbids it; a strict proxy rejects a 204 that carries one.
        data = b"duplicate-me"
        name = hashlib.sha256(data).hexdigest()
        self.raw("PUT", "/v1/repos/H204", json.dumps({"id": "p"}).encode())
        self.assertEqual(201, self.raw("PUT", f"/v1/repos/H204/objects/{name}", data)[0])
        status, headers, body = self.raw("PUT", f"/v1/repos/H204/objects/{name}", data)
        self.assertEqual(204, status)
        self.assertNotIn("content-length", headers)
        self.assertEqual(b"", body)

    def test_chunked_request_is_refused_with_411(self) -> None:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        try:
            payload = b"chunky"
            conn.putrequest("PUT", "/v1/repos/H204/objects/" + hashlib.sha256(payload).hexdigest())
            conn.putheader("authorization", f"Bearer {self.token}")
            conn.putheader("transfer-encoding", "chunked")
            conn.endheaders()
            conn.send(b"6\r\nchunky\r\n0\r\n\r\n")
            response = conn.getresponse()
            body = response.read()
            self.assertEqual(411, response.status)
            self.assertEqual("length-required", json.loads(body)["error"])
        finally:
            conn.close()

    def test_an_overlong_repository_name_is_a_clean_400(self) -> None:
        status, _, body = self.raw("GET", "/v1/repos/" + "a" * 400)
        self.assertEqual(400, status)
        self.assertEqual("bad-name", json.loads(body)["error"])


if __name__ == "__main__":
    unittest.main()
