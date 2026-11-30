"""Configuration parsing, including the awkward inputs a real deployment hits."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import support  # noqa: F401  (puts the package on sys.path)
from dsh_sync_server.config import ConfigError, load_config


class ConfigTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="dsh-sync-cfg-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, True))

    def write(self, name: str, text: str, *, bom: bool = False) -> Path:
        path = self.tmp / name
        data = text.encode("utf-8")
        if bom:
            data = b"\xef\xbb\xbf" + data
        path.write_bytes(data)
        return path

    def test_defaults_without_a_file(self) -> None:
        config = load_config(None)
        self.assertEqual("127.0.0.1", config.listen_host)
        self.assertEqual(8787, config.listen_port)
        self.assertEqual("http", config.scheme)

    def test_values_are_read_from_the_file(self) -> None:
        path = self.write(
            "ok.toml",
            '[server]\nhost = "0.0.0.0"\nport = 9000\nlease_seconds = 90\n'
            '[storage]\nmax_object_bytes = 262144\ndata_dir = "./store"\n',
        )
        config = load_config(path)
        self.assertEqual("0.0.0.0", config.listen_host)
        self.assertEqual(9000, config.listen_port)
        self.assertEqual(90, config.lease_seconds)
        self.assertEqual(262144, config.max_object_bytes)
        # A relative data_dir resolves against the config file, so a deployment
        # directory can be moved as a unit.
        self.assertEqual((self.tmp / "store").resolve(), config.data_dir)

    def test_a_utf8_bom_is_tolerated(self) -> None:
        # Windows editors add one silently; TOML does not allow it.
        path = self.write("bom.toml", '[server]\nport = 8080\n', bom=True)
        self.assertEqual(8080, load_config(path).listen_port)

    def test_command_line_overrides_the_file(self) -> None:
        path = self.write("ok.toml", "[server]\nport = 9000\n")
        config = load_config(path, {"listen_port": 9100})
        self.assertEqual(9100, config.listen_port)

    def test_missing_file_is_an_error(self) -> None:
        with self.assertRaises(ConfigError):
            load_config(self.tmp / "absent.toml")

    def test_malformed_toml_is_an_error_with_the_path(self) -> None:
        path = self.write("bad.toml", "this is not toml [[[")
        with self.assertRaises(ConfigError) as raised:
            load_config(path)
        self.assertIn(str(path), str(raised.exception))

    def test_tls_material_must_be_paired(self) -> None:
        path = self.write("one.toml", '[server]\ntls_cert = "cert.pem"\n')
        with self.assertRaises(ConfigError) as raised:
            load_config(path)
        self.assertIn("tls_key", str(raised.exception))

    def test_tls_material_must_exist(self) -> None:
        path = self.write("two.toml", '[server]\ntls_cert = "a.pem"\ntls_key = "b.pem"\n')
        with self.assertRaises(ConfigError):
            load_config(path)

    def test_negative_port_is_rejected(self) -> None:
        path = self.write("neg.toml", "[server]\nport = -1\n")
        with self.assertRaises(ConfigError):
            load_config(path)

    def test_a_quoted_integer_is_accepted(self) -> None:
        # `port = "8080"` is a common slip and unambiguous, so it is coerced.
        path = self.write("quoted.toml", '[server]\nport = "8080"\n')
        self.assertEqual(8080, load_config(path).listen_port)

    def test_a_non_numeric_value_is_rejected(self) -> None:
        path = self.write("str.toml", '[server]\nport = "eight thousand"\n')
        with self.assertRaises(ConfigError):
            load_config(path)

    def test_a_boolean_port_is_rejected(self) -> None:
        path = self.write("bool.toml", "[server]\nport = true\n")
        with self.assertRaises(ConfigError):
            load_config(path)

    def test_advertised_url_prefers_public_url(self) -> None:
        path = self.write("pub.toml", '[server]\npublic_url = "https://sync.example.com/"\n')
        self.assertEqual("https://sync.example.com", load_config(path).advertised_url())

    def test_advertised_url_falls_back_to_the_listener(self) -> None:
        config = load_config(None, {"listen_host": "127.0.0.1", "listen_port": 8787})
        self.assertEqual("http://127.0.0.1:8787", config.advertised_url())


if __name__ == "__main__":
    unittest.main()
