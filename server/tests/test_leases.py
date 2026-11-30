"""Lease semantics: the rules that stop two machines writing the same revision."""

from __future__ import annotations

import hashlib
import json
import threading
import time
import unittest

from support import ServerTestCase


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class LeaseTests(ServerTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.create_repo("Demo")

    def acquire(self) -> str:
        status, _, body = self.call("POST", "/v1/repos/Demo/lock", body={"holder": "machine-a"})
        self.assertEqual(201, status, body)
        return json.loads(body)["leaseId"]

    def test_acquire_returns_a_lease(self) -> None:
        status, _, body = self.call("POST", "/v1/repos/Demo/lock", body={"holder": "machine-a"})
        self.assertEqual(201, status)
        payload = json.loads(body)
        self.assertEqual(32, len(payload["leaseId"]))
        self.assertEqual("machine-a", payload["holder"])
        self.assertGreater(payload["expiresAt"], time.time())

    def test_second_acquirer_is_refused(self) -> None:
        self.acquire()
        status, headers, body = self.call("POST", "/v1/repos/Demo/lock", body={"holder": "machine-b"})
        self.assertEqual(409, status)
        self.assertEqual("lease-busy", json.loads(body)["error"])
        self.assertEqual("machine-a", json.loads(body)["holder"])
        self.assertIn("retry-after", headers)

    def test_renew_extends_the_expiry(self) -> None:
        lease = self.acquire()
        _, _, first = self.call("POST", f"/v1/repos/Demo/lock/{lease}/renew", body={})
        before = json.loads(first)["expiresAt"]
        time.sleep(0.05)
        _, _, second = self.call("POST", f"/v1/repos/Demo/lock/{lease}/renew", body={})
        self.assertGreater(json.loads(second)["expiresAt"], before)

    def test_renew_with_a_wrong_id_is_410(self) -> None:
        self.acquire()
        status, _, body = self.call("POST", f"/v1/repos/Demo/lock/{'0' * 32}/renew", body={})
        self.assertEqual(410, status)
        self.assertEqual("lease-lost", json.loads(body)["error"])

    def test_release_frees_the_lease(self) -> None:
        lease = self.acquire()
        status, _, body = self.call("DELETE", f"/v1/repos/Demo/lock/{lease}")
        self.assertEqual(200, status)
        self.assertTrue(json.loads(body)["released"])
        status, _, _ = self.call("POST", "/v1/repos/Demo/lock", body={"holder": "machine-b"})
        self.assertEqual(201, status)

    def test_release_is_idempotent(self) -> None:
        lease = self.acquire()
        self.call("DELETE", f"/v1/repos/Demo/lock/{lease}")
        status, _, body = self.call("DELETE", f"/v1/repos/Demo/lock/{lease}")
        self.assertEqual(200, status)
        self.assertFalse(json.loads(body)["released"])

    def test_releasing_someone_elses_lease_does_nothing(self) -> None:
        self.acquire()
        status, _, body = self.call("DELETE", f"/v1/repos/Demo/lock/{'0' * 32}")
        self.assertEqual(200, status)
        self.assertFalse(json.loads(body)["released"])

    def test_expired_lease_can_be_taken_over(self) -> None:
        # Shrink the TTL rather than sleep for the real one.
        self.app.leases.ttl = 10
        lease = self.acquire()
        stored = self.app.leases._leases["Demo"]
        from dsh_sync_server.leases import Lease

        self.app.leases._leases["Demo"] = Lease(
            lease_id=stored.lease_id,
            holder=stored.holder,
            acquired_at=stored.acquired_at,
            expires_at=time.time() - 3600,
        )
        status, _, _ = self.call("POST", "/v1/repos/Demo/lock", body={"holder": "machine-b"})
        self.assertEqual(201, status)

    def test_head_requires_the_lease_when_one_is_held(self) -> None:
        lease = self.acquire()
        data = b"x"
        self.call("PUT", f"/v1/repos/Demo/objects/{digest(data)}", body=data)
        self.call("PUT", "/v1/repos/Demo/snapshots/1", body=json.dumps({"rev": 1}).encode())
        status, _, body = self.call("PUT", "/v1/repos/Demo/head", body={"rev": 1})
        self.assertEqual(409, status)
        self.assertEqual("lease-required", json.loads(body)["error"])
        status, _, _ = self.call("PUT", "/v1/repos/Demo/head", body={"rev": 1, "leaseId": lease})
        self.assertEqual(200, status)

    def test_head_succeeds_without_a_lease_when_none_is_held(self) -> None:
        self.call("PUT", "/v1/repos/Demo/snapshots/1", body=json.dumps({"rev": 1}).encode())
        self.assertEqual(200, self.call("PUT", "/v1/repos/Demo/head", body={"rev": 1})[0])

    def test_inspect_reports_the_live_lease(self) -> None:
        self.acquire()
        _, _, body = self.call("GET", "/v1/repos/Demo")
        lease = json.loads(body)["lease"]
        self.assertIsNotNone(lease)
        self.assertEqual("machine-a", lease["holder"])

    def test_concurrent_acquires_have_exactly_one_winner(self) -> None:
        results: list[int] = []
        lock = threading.Lock()

        def attempt() -> None:
            status, _, _ = self.call("POST", "/v1/repos/Demo/lock", body={"holder": "racer"})
            with lock:
                results.append(status)

        threads = [threading.Thread(target=attempt) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        self.assertEqual(1, results.count(201), "exactly one acquirer must win")
        self.assertEqual(7, results.count(409), "every loser must be told the lease is busy")


if __name__ == "__main__":
    unittest.main()
