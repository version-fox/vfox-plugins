import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

import requests
from update_plugin import PluginUpdater


class RegistryUpdateTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.sources = root / "sources"
        self.sources.mkdir()
        self.plugins = root / "plugins"
        self.updater = PluginUpdater(self.sources, self.plugins)
        self.updater.tmp_zip_file = root / "plugin.zip"
        self.index = self.plugins / "index.json"
        git = patch("update_plugin.subprocess.run", return_value=Mock(stdout=""))
        git.start()
        self.addCleanup(git.stop)

    def add_source(self, name):
        (self.sources / (name + ".json")).write_text(json.dumps({
            "name": name, "manifestUrl": "https://example.invalid/" + name,
        }))

    def manifest(self, name, version="1"):
        return {"name": name, "version": version, "description": name,
                "homepage": "https://example.invalid/" + name,
                "downloadUrl": "https://example.invalid/" + name + ".zip"}

    def published(self, name):
        data = self.manifest(name)
        (self.plugins / (name + ".json")).write_text(json.dumps(data))
        return {"name": name, "desc": name, "homepage": data["homepage"]}

    def test_failed_updates_preserve_only_still_configured_published_entries(self):
        failed = ["mismatch", "timeout", "zip"]
        for name in failed + ["fresh", "never-published"]:
            self.add_source(name)
        previous = [self.published(name) for name in failed]
        original = {n: (self.plugins / (n + ".json")).read_bytes() for n in failed}
        # An old manifest on disk isn't enough to re-list a plugin.
        self.published("never-published")
        self.index.write_text(json.dumps(previous + [self.published("removed")]))
        fresh = self.manifest("fresh")

        def fetch(url, **kwargs):
            slug = url.rsplit("/", 1)[-1]
            if slug in ("timeout", "never-published"):
                raise requests.Timeout("manifest timed out")
            if slug == "zip.zip":
                return Mock(status_code=503)
            if slug == "fresh.zip":
                return Mock(status_code=200, iter_content=lambda **kw: [b"zip fixture"])
            data = self.manifest("different" if slug == "mismatch" else slug, "2")
            return Mock(status_code=200, json=lambda: data)

        log = io.StringIO()
        with patch("update_plugin.requests.get", side_effect=fetch), redirect_stdout(log):
            self.updater.update_all_plugins()
        for name, reason in [("timeout", "manifest timed out"), ("mismatch", "Name mismatch"),
                             ("zip", "Plugin zip download failed (HTTP 503)")]:
            self.assertIn(f"::warning::Failed to update {name}: {reason}", log.getvalue())
        self.assertEqual(json.loads(self.index.read_text()), [
            {"name": "fresh", "desc": "fresh", "homepage": fresh["homepage"]},
            *previous,
        ])
        for name, content in original.items():
            self.assertEqual((self.plugins / (name + ".json")).read_bytes(), content)
        self.assertEqual(json.loads((self.plugins / "fresh.json").read_text())["version"], "2")

    def test_first_build_without_an_index_does_not_invent_entries(self):
        self.add_source("new")
        with patch("update_plugin.requests.get", side_effect=requests.Timeout("unavailable")):
            self.updater.update_all_plugins()
        self.assertEqual(json.loads(self.index.read_text()), [])


if __name__ == "__main__":
    unittest.main()
