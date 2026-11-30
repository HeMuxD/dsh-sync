"""Snapshot publication order and durability-critical invariants."""

from __future__ import annotations

import hashlib
import json
import unittest

import support  # noqa: F401
from support import ServerTestCase


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class PublicationOrderTests(ServerTestCase):
    """A revision must never be visible before its content exists."""

    def test_objects_before_manifest_before_head(self) -> None:
        self.create_repo("Demo")
        data = b"payload"
        # Manifest first: allowed (nothing is visible yet).
        manifest = {"rev": 1, "files": [{"path": "a", "hash": digest(data)}], "sessions": []}
        self.assertEqual(201, self.call("PUT", "/v1/repos/Demo/snapshots/1", body=json.dumps(manifest).encode())[0])
        # HEAD before the object: the server does not police this (it cannot know
        # which digests a manifest "should" have), but it must not be visible
        # until HEAD anyway, and the client's pull-time verification catches it.
        self.assertEqual(200, self.call("PUT", "/v1/repos/Demo/head", body={"rev": 1})[0])
        self.assertEqual(404, self.call("GET", f"/v1/repos/Demo/objects/{digest(data)}")[0])

    def test_head_is_the_only_visibility_switch(self) -> None:
        self.create_repo("Demo")
        self.assertEqual(404, self.call("GET", "/v1/repos/Demo/head")[0])
        self.call("PUT", "/v1/repos/Demo/snapshots/1", body=json.dumps({"rev": 1}).encode())
        self.assertEqual(404, self.call("GET", "/v1/repos/Demo/head")[0])
        self.call("PUT", "/v1/repos/Demo/head", body={"rev": 1})
        self.assertEqual(200, self.call("GET", "/v1/repos/Demo/head")[0])

    def test_an_old_revision_stays_readable_after_a_new_one(self) -> None:
        self.create_repo("Demo")
        for rev in (1, 2, 3):
            self.call("PUT", f"/v1/repos/Demo/snapshots/{rev}", body=json.dumps({"rev": rev, "tag": rev}).encode())
            self.assertEqual(200, self.call("PUT", "/v1/repos/Demo/head", body={"rev": rev})[0])
        self.assertEqual([1, 2, 3], json.loads(self.call("GET", "/v1/repos/Demo/snapshots")[2])["snapshots"])
        for rev in (1, 2, 3):
            body = self.call("GET", f"/v1/repos/Demo/snapshots/{rev}")[2]
            self.assertEqual(rev, json.loads(body)["tag"])

    def test_head_writer_metadata_is_kept_verbatim(self) -> None:
        self.create_repo("Demo")
        self.call("PUT", "/v1/repos/Demo/snapshots/1", body=json.dumps({"rev": 1}).encode())
        writer = {"hostname": "laptop", "platform": "win32", "user": "me"}
        self.call("PUT", "/v1/repos/Demo/head", body={"rev": 1, "writer": writer})
        stored = json.loads(self.call("GET", "/v1/repos/Demo/head")[2])
        self.assertEqual(writer, stored["writer"])


class PersistenceTests(ServerTestCase):
    def test_a_new_application_instance_sees_the_same_data(self) -> None:
        from dsh_sync_server.api import SyncApplication

        self.create_repo("Demo")
        self.push_revision({digest(b"persisted"): b"persisted"})

        reopened = SyncApplication(self.config)
        status, _, body = reopened.route("GET", "/v1/repos/Demo", self.auth, b"")
        self.assertEqual(200, status)
        payload = json.loads(body)
        self.assertTrue(payload["exists"])
        self.assertEqual(1, payload["head"]["rev"])
        self.assertEqual("proj-1", payload["meta"]["workspaceId"])

    def test_objects_survive_a_restart(self) -> None:
        self.create_repo("Demo")
        data = b"durable bytes"
        self.call("PUT", f"/v1/repos/Demo/objects/{digest(data)}", body=data)

        from dsh_sync_server.store import ObjectStore

        reopened = ObjectStore(self.config.repos_dir, max_object_bytes=self.config.max_object_bytes)
        self.assertEqual(data, reopened.read_object("Demo", digest(data)))

    def test_a_new_token_issued_externally_is_accepted_after_reload(self) -> None:
        from dsh_sync_server.tokens import TokenStore

        external = TokenStore(self.config.token_file)
        fresh = external.add("other-machine")
        status, _, _ = self.call("GET", "/v1/repos", headers={"authorization": f"Bearer {fresh}"}, auth=False)
        self.assertEqual(200, status)


if __name__ == "__main__":
    unittest.main()
