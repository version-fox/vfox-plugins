import hashlib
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
        self.git = git.start()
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

    def run_update(self, fetch):
        log = io.StringIO()
        with patch("update_plugin.requests.get", side_effect=fetch), redirect_stdout(log):
            self.updater.update_all_plugins()
        return log.getvalue()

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

        log = self.run_update(fetch)
        for name, reason in [("timeout", "manifest timed out"), ("mismatch", "Name mismatch"),
                             ("zip", "Plugin zip download failed (HTTP 503)")]:
            self.assertIn(f"::warning::Failed to update {name}: {reason}", log)
        self.assertEqual(json.loads(self.index.read_text()), [
            {"name": "fresh", "desc": "fresh", "homepage": fresh["homepage"]},
            *previous,
        ])
        for name, content in original.items():
            self.assertEqual((self.plugins / (name + ".json")).read_bytes(), content)
        self.assertEqual(json.loads((self.plugins / "fresh.json").read_text())["version"], "2")

    def test_published_entries_follow_source_order_and_use_fresh_metadata(self):
        names = ["current", "malformed", "missing", "updated"]
        for name in names:
            self.add_source(name)
        previous = [self.published(name) for name in names]
        self.index.write_text(json.dumps(previous))
        (self.plugins / "missing.json").unlink()

        def fetch(url, **kwargs):
            slug = url.rsplit("/", 1)[-1]
            if slug == "malformed":
                return Mock(status_code=200, json=lambda: [])
            if slug == "missing":
                return Mock(status_code=503)
            if slug == "updated.zip":
                return Mock(status_code=200, iter_content=lambda **kw: [b"new version"])
            self.assertIn(slug, ("current", "updated"))
            data = self.manifest(slug, "1" if slug == "current" else "2")
            data["description"] = "Fresh " + slug
            return Mock(status_code=200, json=lambda: data)

        log = self.run_update(fetch)
        self.assertIn("::warning::Failed to update malformed:", log)
        self.assertEqual(json.loads(self.index.read_text()), [
            dict(previous[0], desc="Fresh current"),
            previous[1],
            dict(previous[3], desc="Fresh updated"),
        ])
        self.assertEqual(json.loads((self.plugins / "updated.json").read_text())["version"], "2")

    def test_invalid_previous_index_is_rebuilt_from_successful_sources(self):
        self.add_source("healthy")
        self.add_source("offline")
        healthy = self.published("healthy")
        self.published("offline")

        def fetch(url, **kwargs):
            if url.endswith("/healthy"):
                return Mock(status_code=200, json=lambda: self.manifest("healthy"))
            return Mock(status_code=503)

        for old_index in (b"", b"[{", b"<<<<<<< HEAD", b'["offline"]', b"{}",
                          b'[{"name":"offline"},{}]', b'[{"name":null}]', b"\xff"):
            with self.subTest(old_index=old_index):
                self.index.write_bytes(old_index)
                log = self.run_update(fetch)
                self.assertIn("::warning::Cannot read previous plugin index", log)
                self.assertEqual(json.loads(self.index.read_text()), [healthy])

    def test_unreadable_previous_index_does_not_prevent_rebuild(self):
        self.add_source("healthy")
        self.index.write_text("[]")
        healthy = self.published("healthy")
        # Deny reading the index without relying on the test runner's permissions.
        original_open = Path.open

        def deny_index_read(path, mode="r", *args, **kwargs):
            if path == self.index and mode == "r":
                raise PermissionError("index read denied")
            return original_open(path, mode, *args, **kwargs)

        with patch.object(Path, "open", deny_index_read):
            log = self.run_update(lambda *a, **kw: Mock(
                status_code=200, json=lambda: self.manifest("healthy")))
        self.assertIn("::warning::Cannot read previous plugin index", log)
        self.assertEqual(json.loads(self.index.read_text()), [healthy])

    def test_warning_names_broken_source_file_and_escapes_manifest_error(self):
        (self.sources / "broken.json").write_text("{")
        self.add_source("mismatch")
        entries = [self.published(name) for name in ("broken", "mismatch")]
        self.index.write_text(json.dumps(entries))
        log = self.run_update(lambda *a, **kw: Mock(
            status_code=200, json=lambda: self.manifest("other%\r\nname")))
        self.assertIn("::warning::Failed to update broken:", log)
        self.assertIn("::warning::Failed to update mismatch: Name mismatch: "
                      "source=mismatch, manifest=other%25%0D%0Aname\n", log)
        self.assertEqual(json.loads(self.index.read_text()), entries)

    def test_a_missing_digest_is_added_although_the_version_is_unchanged(self):
        names = ["complete", "offline", "old"]
        for name in names:
            self.add_source(name)
        self.index.write_text(json.dumps([self.published(name) for name in names]))
        stored = {name: self.plugins / (name + ".json") for name in names}
        complete = dict(self.manifest("complete"), sha256="published before")
        stored["complete"].write_text(json.dumps(complete))
        old = dict(self.manifest("old"), downloadUrl="https://example.invalid/stored.zip", note="kept")
        stored["old"].write_text(json.dumps(old))
        offline = stored["offline"].read_bytes()

        def fetch(url, **kwargs):
            slug = url.rsplit("/", 1)[-1]
            if slug == "offline.zip":
                return Mock(status_code=503)
            if slug == "stored.zip":
                return Mock(status_code=200, iter_content=lambda **kw: [b"zip ", b"fixture"])
            if slug.endswith(".zip"):
                return Mock(status_code=200, iter_content=lambda **kw: [b"another zip"])
            self.assertIn(slug, names)
            return Mock(status_code=200, json=lambda: self.manifest(slug))

        index = json.loads(self.index.read_text())
        log = self.run_update(fetch)
        self.assertEqual(json.loads(stored["old"].read_text()),
                         dict(old, sha256=hashlib.sha256(b"zip fixture").hexdigest()))
        self.assertEqual(json.loads(stored["complete"].read_text()), complete)
        self.assertEqual(stored["offline"].read_bytes(), offline)
        self.assertIn("::warning::Failed to add the missing sha256 of offline: "
                      "Plugin zip download failed (HTTP 503)", log)
        commits = [c.args[0][3] for c in self.git.call_args_list if c.args[0][1] == "commit"]
        self.assertEqual(commits, ["old: Add missing sha256"])
        self.assertEqual(json.loads(self.index.read_text()), index)

    def test_first_build_without_an_index_does_not_invent_entries(self):
        self.add_source("new")
        log = self.run_update(requests.Timeout("unavailable"))
        self.assertNotIn("Cannot read previous plugin index", log)
        self.assertEqual(json.loads(self.index.read_text()), [])

    def test_removed_broken_plugins_are_not_offered(self):
        root = Path(__file__).resolve().parents[1]
        index = json.loads((root / "plugins" / "index.json").read_text())
        offered = {entry["name"] for entry in index}
        for name in ("moonbit", "socialmediascraper-mcp"):
            self.assertNotIn(name, offered)
            self.assertFalse((root / "sources" / f"{name}.json").exists())
            self.assertFalse((root / "plugins" / f"{name}.json").exists())


if __name__ == "__main__":
    unittest.main()
