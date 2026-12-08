"""Frozen build wheel retrieval contracts; no network needed for unit tests."""

from __future__ import annotations

import hashlib
import importlib.util
import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

MODULE = Path(__file__).resolve().parents[2] / "ops/serena/fetch_build_wheels.py"
SPEC = importlib.util.spec_from_file_location("serena_fetch_build_wheels", MODULE)
assert SPEC is not None and SPEC.loader is not None
wheels = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(wheels)

URL = "https://files.pythonhosted.org/packages/example-1.0-py3-none-any.whl"
DATA = b"test artifact"
DIGEST = hashlib.sha256(DATA).hexdigest()


class BuildWheelContracts(unittest.TestCase):
    def test_exact_verified_artifact(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            manifest = Path(root) / "manifest"
            manifest.write_text(f"{DIGEST} {URL}\n")
            output = Path(root) / "wheels"
            with patch.object(wheels, "open_url", return_value=io.BytesIO(DATA)):
                wheels.install(manifest, output)
            self.assertEqual((output / URL.rsplit("/", 1)[1]).read_bytes(), DATA)

    def test_network_retry_and_integrity_failure(self) -> None:
        with (
            patch.object(wheels, "open_url", side_effect=[TimeoutError(), io.BytesIO(DATA)]) as request,
            patch.object(wheels.time, "sleep"),
        ):
            self.assertEqual(wheels.fetch(URL, DIGEST), DATA)
            self.assertEqual(request.call_count, 2)
        with patch.object(wheels, "open_url", return_value=io.BytesIO(b"corrupt")) as request:
            with self.assertRaisesRegex(ValueError, "SHA-256"):
                wheels.fetch(URL, DIGEST)
            self.assertEqual(request.call_count, 1)

    def test_wrong_origin_hash_and_size(self) -> None:
        with patch.object(wheels, "open_url") as request:
            for url, digest in (
                (URL.replace("https:", "http:"), DIGEST),
                (URL.replace("files.pythonhosted.org", "example.com"), DIGEST),
                (URL, "bad"),
            ):
                with self.assertRaisesRegex(ValueError, "invalid pinned"):
                    wheels.fetch(url, digest)
            request.assert_not_called()
        with (
            patch.object(wheels, "MAX_WHEEL_BYTES", 1),
            patch.object(wheels, "open_url", return_value=io.BytesIO(DATA)),
            self.assertRaisesRegex(ValueError, "size"),
        ):
            wheels.fetch(URL, DIGEST)

    def test_exhausted_network_retries(self) -> None:
        with (
            patch.object(wheels, "open_url", side_effect=TimeoutError()) as request,
            patch.object(wheels.time, "sleep"),
        ):
            with self.assertRaises(TimeoutError):
                wheels.fetch(URL, DIGEST)
            self.assertEqual(request.call_count, wheels.ATTEMPTS)


if __name__ == "__main__":
    unittest.main()
