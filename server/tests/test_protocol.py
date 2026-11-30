"""Protocol behaviour: the rules a client may rely on."""

from __future__ import annotations

import hashlib
import json
import unittest

from support import ServerTestCase


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class HealthTests(ServerTestCase):
    def test_health_needs_no_token(self) -> None:
        status, _, body = self.call("GET", "/v1/health", auth=False)
        self.assertEqual(200, status)
        payload = json.loads(body)
        self.assertTrue(payload["ok"])
        self.assertEqual("dsh-sync-server", payload["service"])
        self.assertIn("protocol", payload)

    def test_health_leaks_no_configuration(self) -> None:
        _, _, body = self.call("GET", "/v1/health", auth=False)
        text = body.decode("utf-8")
        self.assertNotIn(str(self.config.data_dir), text)
        self.assertNotIn(self.token, text)


class AuthTests(ServerTestCase):
    def test_missing_token_is_401(self) -> None:
        status, _, _ = self.call("GET", "/v1/repos", auth=False)
        self.assertEqual(401, status)

    def test_wrong_token_is_401(self) -> None:
        status, _, _ = self.call("GET", "/v1/repos", headers={"authorization": "Bearer dshs_wrong"}, auth=False)
        self.assertEqual(401, status)

    def test_token_must_use_bearer_scheme(self) -> None:
        status, _, _ = self.call("GET", "/v1/repos", headers={"authorization": self.token}, auth=False)
        self.assertEqual(401, status)

    def test_scoped_token_sees_only_its_repositories(self) -> None:
        self.create_repo("Alpha")
        self.create_repo("Beta")
        scoped = self.app.tokens.add("only-alpha", repos=["Alpha"])
        status, _, body = self.call("GET", "/v1/repos", headers={"authorization": f"Bearer {scoped}"}, auth=False)
        self.assertEqual(200, status)
        names = [item["name"] for item in json.loads(body)["repos"]]
        self.assertEqual(["Alpha"], names)

    def test_scoped_token_is_403_on_another_repository(self) -> None:
        self.create_repo("Alpha")
        self.create_repo("Beta")
        scoped = self.app.tokens.add("only-alpha", repos=["Alpha"])
        status, _, _ = self.call(
            "PUT",
            "/v1/repos/Beta",
            body={"id": "x"},
            headers={"authorization": f"Bearer {scoped}"},
            auth=False,
        )
        self.assertEqual(403, status)

    def test_revoked_token_stops_working_immediately(self) -> None:
        self.assertEqual(200, self.call("GET", "/v1/repos")[0])
        self.app.tokens.remove("test-client")
        self.assertEqual(401, self.call("GET", "/v1/repos")[0])

    def test_token_file_is_owner_only(self) -> None:
        import os

        if os.name == "nt":
            self.skipTest("POSIX permission bits do not apply on Windows")
        mode = self.config.token_file.stat().st_mode & 0o777
        self.assertEqual(0o600, mode)


class RepoTests(ServerTestCase):
    def test_create_then_inspect(self) -> None:
        self.create_repo("Demo")
        status, _, body = self.call("GET", "/v1/repos/Demo")
        self.assertEqual(200, status)
        payload = json.loads(body)
        self.assertTrue(payload["exists"])
        self.assertIsNone(payload["head"])
        self.assertEqual("proj-1", payload["meta"]["workspaceId"])

    def test_create_is_idempotent_and_keeps_identity(self) -> None:
        self.create_repo("Demo", {"id": "first", "name": "A"})
        status, _, body = self.call("PUT", "/v1/repos/Demo", body={"id": "second", "name": "B"})
        self.assertEqual(200, status)
        self.assertFalse(json.loads(body)["created"])
        status, _, body = self.call("GET", "/v1/repos/Demo")
        self.assertEqual("first", json.loads(body)["meta"]["workspaceId"])

    def test_listing_reports_revision_and_writer(self) -> None:
        self.create_repo("Demo")
        self.push_revision({digest(b"hello"): b"hello"})
        status, _, body = self.call("GET", "/v1/repos")
        self.assertEqual(200, status)
        repos = json.loads(body)["repos"]
        self.assertEqual(1, len(repos))
        self.assertEqual(1, repos[0]["rev"])
        self.assertEqual("test", repos[0]["writer"])

    def test_unknown_repository_is_404(self) -> None:
        status, _, _ = self.call("GET", "/v1/repos/Nope")
        self.assertEqual(200, status)  # inspect answers "exists": false
        self.assertFalse(json.loads(self.call("GET", "/v1/repos/Nope")[2])["exists"])
        self.assertEqual(404, self.call("GET", "/v1/repos/Nope/head")[0])

    def test_adopt_rewrites_identity(self) -> None:
        self.create_repo("Demo", {"id": "original"})
        status, _, body = self.call("POST", "/v1/repos/Demo/adopt", body={"id": "adopter", "name": "B"})
        self.assertEqual(200, status)
        self.assertEqual("adopter", json.loads(body)["meta"]["workspaceId"])

    def test_adopt_requires_an_id(self) -> None:
        self.create_repo("Demo")
        self.assertEqual(400, self.call("POST", "/v1/repos/Demo/adopt", body={})[0])

    def test_hostile_repository_names_are_rejected(self) -> None:
        for name in ("..", ".", "a/b", "a..b", ".hidden", "", "a b"):
            status, _, _ = self.call("PUT", f"/v1/repos/{name}", body={"id": "x"})
            self.assertIn(status, (400, 404), f"{name!r} should be rejected, got {status}")

    def test_traversal_attempt_does_not_create_a_directory(self) -> None:
        self.call("PUT", "/v1/repos/..%2Fescape", body={"id": "x"})
        self.assertFalse((self.config.data_dir / "escape").exists())


class ObjectTests(ServerTestCase):
    def test_put_then_get_round_trips(self) -> None:
        self.create_repo("Demo")
        data = b"chunk payload" * 100
        name = digest(data)
        status, _, body = self.call("PUT", f"/v1/repos/Demo/objects/{name}", body=data)
        self.assertEqual(201, status)
        self.assertTrue(json.loads(body)["created"])
        status, _, fetched = self.call("GET", f"/v1/repos/Demo/objects/{name}")
        self.assertEqual(200, status)
        self.assertEqual(data, fetched)

    def test_put_is_idempotent(self) -> None:
        self.create_repo("Demo")
        data = b"same bytes"
        name = digest(data)
        self.assertEqual(201, self.call("PUT", f"/v1/repos/Demo/objects/{name}", body=data)[0])
        status, _, body = self.call("PUT", f"/v1/repos/Demo/objects/{name}", body=data)
        self.assertEqual(204, status)
        self.assertEqual(b"", body)

    def test_body_must_match_the_announced_hash(self) -> None:
        self.create_repo("Demo")
        announced = digest(b"the real content")
        status, _, _ = self.call("PUT", f"/v1/repos/Demo/objects/{announced}", body=b"something else")
        self.assertEqual(400, status)
        self.assertFalse(self.app.store.has_object("Demo", announced))

    def test_oversized_object_is_rejected(self) -> None:
        self.create_repo("Demo")
        data = b"x" * (self.config.max_object_bytes + 1)
        status, _, _ = self.call("PUT", f"/v1/repos/Demo/objects/{digest(data)}", body=data)
        self.assertEqual(413, status)

    def test_missing_object_is_404(self) -> None:
        self.create_repo("Demo")
        self.assertEqual(404, self.call("GET", f"/v1/repos/Demo/objects/{digest(b'absent')}")[0])

    def test_head_object_reports_size_without_a_body(self) -> None:
        self.create_repo("Demo")
        data = b"12345"
        name = digest(data)
        self.call("PUT", f"/v1/repos/Demo/objects/{name}", body=data)
        status, headers, body = self.call("HEAD", f"/v1/repos/Demo/objects/{name}")
        self.assertEqual(200, status)
        self.assertEqual(b"", body)
        self.assertEqual("5", headers["content-length"])

    def test_object_listing_is_newline_delimited_and_sorted(self) -> None:
        self.create_repo("Demo")
        payloads = [b"alpha", b"bravo", b"charlie"]
        for data in payloads:
            self.call("PUT", f"/v1/repos/Demo/objects/{digest(data)}", body=data)
        names = sorted(digest(data) for data in payloads)
        status, headers, body = self.call("GET", "/v1/repos/Demo/objects")
        self.assertEqual(200, status)
        self.assertTrue(headers["content-type"].startswith("text/plain"))
        self.assertEqual(names, body.decode().splitlines())

    def test_objects_are_shared_between_identical_uploads(self) -> None:
        self.create_repo("Demo")
        data = b"deduplicated"
        name = digest(data)
        self.call("PUT", f"/v1/repos/Demo/objects/{name}", body=data)
        on_disk = self.app.store.object_path("Demo", name)
        first_mtime = on_disk.stat().st_mtime_ns
        self.call("PUT", f"/v1/repos/Demo/objects/{name}", body=data)
        self.assertEqual(first_mtime, on_disk.stat().st_mtime_ns, "identical bytes must not be rewritten")


class SnapshotTests(ServerTestCase):
    def test_revision_becomes_visible_only_after_head(self) -> None:
        self.create_repo("Demo")
        data = b"payload"
        self.call("PUT", f"/v1/repos/Demo/objects/{digest(data)}", body=data)
        manifest = {"rev": 1, "files": [{"path": "a", "hash": digest(data)}], "sessions": []}
        self.assertEqual(201, self.call("PUT", "/v1/repos/Demo/snapshots/1", body=json.dumps(manifest).encode())[0])
        self.assertEqual(404, self.call("GET", "/v1/repos/Demo/head")[0])
        self.assertEqual(200, self.call("PUT", "/v1/repos/Demo/head", body={"rev": 1})[0])
        self.assertEqual(200, self.call("GET", "/v1/repos/Demo/head")[0])

    def test_head_cannot_name_a_missing_snapshot(self) -> None:
        self.create_repo("Demo")
        status, _, body = self.call("PUT", "/v1/repos/Demo/head", body={"rev": 1})
        self.assertEqual(409, status)
        self.assertEqual("missing-snapshot", json.loads(body)["error"])

    def test_revision_must_advance_by_exactly_one(self) -> None:
        self.create_repo("Demo")
        self.push_revision({digest(b"one"): b"one"}, rev=1)
        self.assertEqual(201, self.call("PUT", "/v1/repos/Demo/snapshots/3", body=json.dumps({"rev": 3}).encode())[0])
        status, _, body = self.call("PUT", "/v1/repos/Demo/head", body={"rev": 3})
        self.assertEqual(409, status)
        self.assertEqual("rev-conflict", json.loads(body)["error"])

    def test_manifest_must_be_json(self) -> None:
        self.create_repo("Demo")
        status, _, body = self.call("PUT", "/v1/repos/Demo/snapshots/1", body=b"not json")
        self.assertEqual(400, status)
        self.assertEqual("bad-manifest", json.loads(body)["error"])

    def test_manifest_bytes_are_stored_verbatim(self) -> None:
        self.create_repo("Demo")
        raw = json.dumps({"rev": 1, "z": 1, "a": 2}, separators=(",", ":")).encode()
        self.call("PUT", "/v1/repos/Demo/snapshots/1", body=raw)
        _, _, fetched = self.call("GET", "/v1/repos/Demo/snapshots/1")
        self.assertEqual(raw, fetched, "the server must not re-serialise a manifest")

    def test_snapshot_listing_is_numeric_and_sorted(self) -> None:
        self.create_repo("Demo")
        for rev in (1, 2, 10):
            self.call("PUT", f"/v1/repos/Demo/snapshots/{rev}", body=json.dumps({"rev": rev}).encode())
        self.assertEqual([1, 2, 10], json.loads(self.call("GET", "/v1/repos/Demo/snapshots")[2])["snapshots"])

    def test_missing_snapshot_is_404(self) -> None:
        self.create_repo("Demo")
        self.assertEqual(404, self.call("GET", "/v1/repos/Demo/snapshots/99")[0])


if __name__ == "__main__":
    unittest.main()
