"""Synthetic version graphs, including missing versions and corrupt local copies."""

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import zipfile

import source_bundle as sources
from library_model import Cancelled, Design


class Bundle(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.data = self.base / "cache/account/W.login/F"
        self.data.mkdir(parents=True)
        self.enterContext(patch.object(sources, "STORE", self.base / "store"))
        self.enterContext(patch.object(sources, "CACHE", self.base / "cache"))

    def file(self, name, version, refs=(), manifest=(), state=0):
        path = self.data / (name + ".f3d")
        with zipfile.ZipFile(path, "w") as z:
            z.writestr(
                "Manifest.dat", ("design " + " ".join(manifest)).encode("utf-16-le")
            )
        edges = "".join(f"<id>{x}</id>" for x in refs)
        path.with_suffix(".f3d._xx").write_text(f"""<root>
<VersionUri>{version}</VersionUri><parentFolderUrn>folder</parentFolderUrn>
<CreationState>{state}</CreationState><OfflineNew>0</OfflineNew>
<copiedDesignPendingUpload>false</copiedDesignPendingUpload>
<relatedFileVersionUrns>{edges}</relatedFileVersionUrns></root>""")
        return path

    def test_recursive_exact_versions_and_export(self):
        self.file("A", "a", ["b?version=2"])
        self.file("B-latest", "b?version=3")
        self.file("pending", "b?version=2", state=1)
        first = sources.capture("a", "folder")
        dest = self.base / "archive.zip"
        self.assertFalse(first["complete"])
        self.assertEqual(
            Design("f", "n", version="a", state="取得済み").display_state, "原本不足"
        )
        with self.assertRaises(ValueError):
            sources.export_bundle(first, dest)
        self.assertFalse(dest.exists())
        child = "urn:adsk:test.example?version=5"

        def fetch(version):
            self.assertEqual(version, "b?version=2")
            self.file("B", version, manifest=[child])
            self.file("C", child, ["a"])
            return dict(version=version, refs=[], linked=0)

        report = sources.capture("a", "folder", fetch=fetch)
        self.assertEqual(set(report["files"]), {"a", "b?version=2", child})
        self.assertTrue(report["complete"])
        sources.export_bundle(report, dest)
        with zipfile.ZipFile(dest) as z:
            self.assertEqual(z.testzip(), None)
            self.assertEqual(len(json.loads(z.read("versions.json"))["files"]), 3)
        with self.assertRaises(FileExistsError):
            sources.export_bundle(report, dest)
        sha = report["files"]["a"]["sha256"]
        cached = sources.object_file(sha)
        cached.chmod(0o600)
        cached.write_bytes(b"corrupted")
        with self.assertRaises(ValueError):
            sources.export_bundle(report, self.base / "invalid.zip")

    def test_parent_unknown_and_cancel(self):
        self.file("A", "a")
        self.assertFalse(sources.capture("a", "different")["complete"])
        self.assertFalse(sources.capture("a", "folder", count=1)["complete"])
        self.assertFalse(sources.capture("a", "folder")["complete"])
        with self.assertRaises(Cancelled):
            sources.capture("a", "folder", cancelled=lambda: True)


if __name__ == "__main__":
    unittest.main()
