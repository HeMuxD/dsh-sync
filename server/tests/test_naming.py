"""Path-name validation: the boundary that keeps a request inside the data dir."""

from __future__ import annotations

import unittest

import support  # noqa: F401
from dsh_sync_server.naming import (
    MAX_REPO_NAME,
    NamingError,
    check_object_name,
    check_repo_name,
    object_relpath,
)


class RepoNameTests(unittest.TestCase):
    def test_ordinary_names_pass(self) -> None:
        for name in ("Demo", "WorkSpace", "a", "proj-1", "A.b_c-d", "x" * MAX_REPO_NAME):
            self.assertEqual(name, check_repo_name(name))

    def test_traversal_and_separators_are_refused(self) -> None:
        for name in ("..", ".", "a/b", "a\\b", "../etc", "a..b", ".hidden", "/abs", "C:\\x"):
            with self.assertRaises(NamingError, msg=name):
                check_repo_name(name)

    def test_empty_and_leading_character_rules(self) -> None:
        for name in ("", "-dash", "_underscore", ".dot"):
            with self.assertRaises(NamingError, msg=name):
                check_repo_name(name)

    def test_overlong_names_are_refused(self) -> None:
        with self.assertRaises(NamingError):
            check_repo_name("x" * (MAX_REPO_NAME + 1))

    def test_whitespace_and_control_characters_are_refused(self) -> None:
        for name in ("a b", "a\tb", "a\nb", "名字"):
            with self.assertRaises(NamingError, msg=repr(name)):
                check_repo_name(name)


class ObjectNameTests(unittest.TestCase):
    def test_a_sha256_digest_is_accepted(self) -> None:
        name = "a" * 64
        self.assertEqual(name, check_object_name(name))

    def test_uppercase_is_refused(self) -> None:
        # The client always sends lowercase; accepting both would create two
        # paths for the same bytes.
        with self.assertRaises(NamingError):
            check_object_name("A" * 64)

    def test_wrong_length_and_alphabet_are_refused(self) -> None:
        for name in ("a" * 63, "a" * 65, "g" * 64, "", "../" + "a" * 61, "a" * 63 + "/"):
            with self.assertRaises(NamingError, msg=name):
                check_object_name(name)

    def test_relpath_fans_out_by_two_characters(self) -> None:
        self.assertEqual("objects/ab/" + "c" * 62, object_relpath("ab" + "c" * 62))


if __name__ == "__main__":
    unittest.main()
