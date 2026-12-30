"""Real CLI round-trip of a synthetic root-only model. No existing files."""

from pathlib import Path
import struct
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import assembly
import migrate
from link import write, read


class Regression(unittest.TestCase):
    def test_root_mesh_without_placements(self):
        with TemporaryDirectory() as tmp:
            f = Path(tmp)
            (f / "meshes").mkdir()
            mesh = struct.pack(
                "<8sQQ12d12I",
                b"SCMESH01",
                12,
                12,
                0,
                0,
                0,
                1,
                0,
                0,
                0,
                1,
                0,
                0,
                0,
                1,
                0,
                2,
                1,
                0,
                1,
                3,
                0,
                3,
                2,
                1,
                2,
                3,
            )
            (f / "meshes/shape.mesh").write_bytes(mesh)
            src = dict(name="Bodies", linked=1, native=False)
            audit = dict(
                occ={}, joints=[dict(a="", b="")], groups=[], stats={"bodies": 2}
            )
            write(f / "source.json", src)
            write(f / "original.json", audit)
            write(
                f / "mesh-index.json",
                dict(
                    root="r",
                    nodes=[],
                    items={"r": [dict(name=i, blob="shape.mesh") for i in ["A", "B"]]},
                ),
            )
            assembly.import_assembly(f, src, None)
            result = read(f / "mapping.json")
            self.assertEqual(result["missing"], [0])
            self.assertEqual(result["placements"], 0)
            doc = assembly.document(f / "model.sc")
            self.assertEqual(len(doc["features"][0]["meshes"]), 2)
            doc.pop("occurrences", None)
            with patch.object(assembly, "document", return_value=doc):
                self.assertEqual(assembly.match(None, audit, False), ({}, 0))
                with self.assertRaisesRegex(ValueError, "配置数"):
                    assembly.match(None, dict(occ={"missing": [0, []]}), False)
            audit["stats"]["bodies"] = 3
            write(f / "original.json", audit)
            with self.assertRaisesRegex(ValueError, "総ボディ数"):
                assembly.repair(f, f / "light.sc", f / "bad.sc", False)

    def test_only_managed_empty_folders_removed(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp) / "Fusion Cloud"
            sub = root / "upload"
            (sub / next(iter(migrate.MARKERS))).mkdir(parents=True)
            (root / "custom").mkdir()
            (root / "custom/local.sc").write_bytes(b"untouched")
            (root / "unmanaged").mkdir()
            (root / "sym").symlink_to(root / "unmanaged")
            outside = root.parent / "outside"
            outside.mkdir()
            index = dict(
                actions={
                    k: dict(pushHere={})
                    for k in ["upload", "custom", "sym", "../outside"]
                }
            )
            self.assertEqual(migrate.retire_folders(index, root), 1)
            self.assertFalse(sub.exists())
            self.assertTrue(outside.is_dir() and (root / "sym").is_dir())
            self.assertEqual((root / "custom/local.sc").read_bytes(), b"untouched")


if __name__ == "__main__":
    unittest.main()
