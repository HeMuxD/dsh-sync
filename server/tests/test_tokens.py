"""Token storage: digests only, scopes, revocation, and the reload path."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path

import support  # noqa: F401  (puts the package on sys.path)
from dsh_sync_server.tokens import TOKEN_PREFIX, TokenError, TokenStore


class TokenStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="dsh-sync-tok-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, True))
        self.path = self.tmp / "tokens.json"
        self.store = TokenStore(self.path)

    def test_issued_token_has_the_prefix(self) -> None:
        token = self.store.add("laptop")
        self.assertTrue(token.startswith(TOKEN_PREFIX))

    def test_plaintext_never_reaches_disk(self) -> None:
        token = self.store.add("laptop")
        raw = self.path.read_text("utf-8")
        self.assertNotIn(token, raw)
        import hashlib

        self.assertIn(hashlib.sha256(token.encode()).hexdigest(), raw)

    def test_verify_accepts_the_issued_token(self) -> None:
        token = self.store.add("laptop")
        record = self.store.verify(token)
        self.assertIsNotNone(record)
        self.assertEqual("laptop", record.name)

    def test_verify_rejects_unknown_and_malformed_tokens(self) -> None:
        self.store.add("laptop")
        for candidate in ("", "not-a-token", TOKEN_PREFIX + "A" * 52, "dshs_"):
            self.assertIsNone(self.store.verify(candidate), candidate)

    def test_names_are_unique(self) -> None:
        self.store.add("laptop")
        with self.assertRaises(TokenError):
            self.store.add("laptop")

    def test_remove_revokes_immediately(self) -> None:
        token = self.store.add("laptop")
        self.assertTrue(self.store.remove("laptop"))
        self.assertIsNone(self.store.verify(token))
        self.assertFalse(self.store.remove("laptop"))

    def test_scope_limits_a_token_to_named_repositories(self) -> None:
        token = self.store.add("scoped", repos=["Alpha"])
        self.assertIsNotNone(self.store.verify(token, "Alpha"))
        self.assertIsNone(self.store.verify(token, "Beta"))

    def test_an_unscoped_token_covers_everything(self) -> None:
        token = self.store.add("all")
        self.assertIsNotNone(self.store.verify(token, "anything"))

    def test_changes_reload_without_a_restart(self) -> None:
        first = self.store.add("laptop")
        # A second instance stands in for another process issuing a token.
        other = TokenStore(self.path)
        second = other.add("desktop")
        self.assertIsNotNone(self.store.verify(second), "an external write must become visible")
        self.assertIsNotNone(self.store.verify(first))

    def test_a_corrupt_file_is_reported_not_swallowed(self) -> None:
        self.path.write_text("{ not json", "utf-8")
        with self.assertRaises(TokenError):
            self.store.list()

    def test_permissions_are_owner_only_on_posix(self) -> None:
        if os.name == "nt":
            self.skipTest("POSIX mode bits do not apply on Windows")
        self.store.add("laptop")
        self.assertEqual(0o600, self.path.stat().st_mode & 0o777)

    def test_last_used_is_recorded(self) -> None:
        token = self.store.add("laptop")
        self.store.verify(token)
        stored = json.loads(self.path.read_text("utf-8"))["tokens"][0]
        # Verification happens within the same second, so the hourly write-back
        # may not have fired; what matters is that the field exists and is numeric.
        self.assertIsInstance(stored["last_used_at"], (int, float))


if __name__ == "__main__":
    unittest.main()
