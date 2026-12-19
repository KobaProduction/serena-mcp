"""Hermetic release-bundle parity checks; no Docker or runtime network needed."""
from __future__ import annotations

import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import serena_bundle as bundle


class ReleaseBundle(unittest.TestCase):
    def setUp(self) -> None:
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.here = self.root / "deploy" / "briareus"
        bindings = patch.multiple(bundle, ROOT=self.root, HERE=self.here, PACKAGE=self.here / "package")
        bindings.start()
        self.addCleanup(bindings.stop)
        (self.root / "LICENSES").mkdir()
        (self.root / "LICENSES" / "test.txt").write_text("licence text\n")
        for name in bundle.METADATA:
            (self.root / name).write_text(f"{name} fixture\n")
        (self.root / "Dockerfile.briareus").write_text("FROM fixture\nCOPY . /opt/serena/\n")
        (self.root / "Dockerfile.briareus.dockerignore").write_text("\n".join(bundle.SOURCE_ALLOW) + "\n")
        (self.root / "docker-compose.coolify.yaml").write_text(
            'services:\n  serena-engine:\n    build:\n      context: "."\n      dockerfile: Dockerfile.briareus\n'
        )

    def test_root_only_change_does_not_pass_release_parity(self) -> None:
        bundle.render_or_check(sync=True)
        bundle.render_or_check(sync=False)
        (self.root / "uv.lock").write_text("changed developer lock\n")
        with self.assertRaisesRegex(ValueError, "Stale bundle"):
            bundle.render_or_check(sync=False)
        bundle.render_or_check(sync=True)
        bundle.render_or_check(sync=False)
        self.assertEqual((self.here / "package/uv.lock").read_text(), "changed developer lock\n")

    def test_bundle_does_not_copy_an_extra_or_symlink_file(self) -> None:
        bundle.render_or_check(sync=True)
        (self.here / "package" / "extra.txt").write_text("extra\n")
        with self.assertRaisesRegex(ValueError, "Unmanaged package bundle"):
            bundle.render_or_check(sync=False)
        (self.here / "package" / "extra.txt").unlink()
        license_file = self.root / "LICENSES/test.txt"
        license_file.unlink()
        license_file.symlink_to(self.root / "README.md")
        with self.assertRaisesRegex(ValueError, "checked-in regular file"):
            bundle.render_or_check(sync=False)

    def test_watcher_covers_only_real_dependency_folders(self) -> None:
        self.assertEqual(bundle.WATCH_FOLDERS, ("deploy/briareus/**", "ops/serena/**", "src/**"))
        bundle.render_or_check(sync=True)
        docker = (self.here / "Dockerfile").read_text()
        self.assertNotIn("COPY . ", docker)
        self.assertIn("COPY deploy/briareus/package/ /opt/serena/", docker)
        self.assertEqual((self.here / "Dockerfile.dockerignore").read_text().splitlines()[0], "**")

    def test_compose_allows_only_the_recipe_path_to_change(self) -> None:
        root_config = self.root / "root.json"
        bundle_config = self.root / "bundle.json"
        data = {
            "services": {
                "serena-engine": {
                    "user": "1000:1000",
                    "volumes": [{"source": "state", "target": "/var/lib/briareus/serena"}],
                    "build": {"context": "/fixture", "dockerfile": "Dockerfile.briareus"},
                }
            },
            "volumes": {"state": {"external": True}},
        }
        root_config.write_text(json.dumps(data))
        data["services"]["serena-engine"]["build"]["dockerfile"] = "deploy/briareus/Dockerfile"
        bundle_config.write_text(json.dumps(data))
        bundle.compare_compose(root_config, bundle_config)
        data["volumes"]["state"]["external"] = False
        bundle_config.write_text(json.dumps(data))
        with self.assertRaisesRegex(ValueError, "Resolved Compose changed"):
            bundle.compare_compose(root_config, bundle_config)
