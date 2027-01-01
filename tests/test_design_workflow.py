"""Ordinary receive, branch, and open must preserve the source automatically."""

from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch
import zipfile
from link import read, write
from assembly_history import sketch_edits
from assembly import document, fetch_cloud
from solid import run, INSPECT
from linked_export import open_design
from auto_export import duplicate


class DesignWorkflow(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.d = Path(temp.name)
        self.model = self.d / "sample.sc"
        with zipfile.ZipFile(self.model, "w") as z:
            z.writestr("document.json", "{}")

    def test_branch_preserves_version_pin_and_auto_opens(self):
        data = dict(
            linkedTimeline=True, linked=2, sourceVersion="version", sourceHub="hub"
        )
        write(self.d / "fusion.json", data)
        pins = dict(source=["a", "b"], references=["a", "b"])
        write(self.d / "pinned-links.json", pins)
        child = self.d / "branch"
        child.mkdir()
        with (
            patch("auto_export.ROOT", self.d),
            patch("auto_export.new_project", return_value=child),
        ):
            f, path = duplicate(self.model, self.d)
        self.assertEqual(read(f / "pinned-links.json"), pins)
        with (
            patch("linked_export.linked_copy", return_value="copy") as linked,
            patch("auto_export.export", side_effect=AssertionError),
        ):
            self.assertEqual(open_design(f, path, Mock(), print, lambda: False), "copy")
            linked.assert_called_once()
            (f / "pinned-links.json").unlink()
            with self.assertRaises(ValueError):
                open_design(f, path, Mock(), print, lambda: False)

    def test_standalone_auto_opens_original_only_when_unchanged(self):
        write(self.d / "fusion.json", dict(linked=False))
        (self.d / "base.f3d").write_bytes(b"original")
        baseline = self.d / "baseline.sc"
        baseline.write_bytes(self.model.read_bytes())
        with (
            patch("linked_export.rpc", return_value={"unsaved": True}) as api,
            patch(
                "auto_export.export", side_effect=ValueError("unsupported")
            ) as export,
        ):
            self.assertTrue(
                open_design(self.d, self.model, Mock(), Mock(), lambda: False)[
                    "unsaved"
                ]
            )
            export.assert_not_called()
            self.assertEqual(api.call_args.args[0], "open_design")
            baseline.write_bytes(b"different")
            with self.assertRaisesRegex(ValueError, "unsupported"):
                open_design(self.d, self.model, Mock(), Mock(), lambda: False)
            self.assertEqual(api.call_count, 1)

    def test_regular_receive_uses_history_for_single_and_nested_links(self):
        for n in (1, 4):
            stage = self.d / str(n)
            out = stage / "ready"
            out.mkdir(parents=True)
            src = dict(
                name="Part",
                revision=2,
                parent="folder",
                version="v2",
                linked=n,
                native=False,
            )
            write(
                stage / "original.json",
                dict(occ={"part": [1, []]}, history=[], groups=[]),
            )
            write(stage / "references.json", [dict(version=str(i)) for i in range(n)])
            write(
                out / "fusion.json",
                dict(
                    name="stage", linkedTimeline=True, sourceVersion="v2", branch=True
                ),
            )
            with (
                patch("assembly.new_project", return_value=stage),
                patch("assembly.rpc", return_value=src) as api,
                patch("library.place") as placed,
                patch("library.preview", return_value=self.d / "no.png"),
                patch("source_bundle.capture"),
                patch("operation_links.linked_assembly", return_value=out) as replay,
                patch("assembly.import_assembly", side_effect=AssertionError),
            ):
                self.assertEqual(fetch_cloud("v2", ["folder"]), out)
                self.assertTrue(api.call_args.kwargs["allDefinitions"])
                self.assertTrue(replay.call_args.kwargs["captured"])
                placed.assert_called_once_with(out, ["folder"])
                self.assertEqual(len(read(out / "references.json")), n)
                meta = read(out / "fusion.json")
                self.assertFalse(meta["branch"])
                self.assertEqual(meta["linked"], n)
                self.assertEqual(meta["version"], "v2")

    def test_native_sketch_move_preserves_link_and_controls(self):
        first = self.d / "input.sc"
        run(
            [
                ("sketch.create", dict(plane="XY", name="A")),
                ("sketch.line", dict(points=[[2, 3], [12, 8]], infer=False)),
                ("sketch.finish", {}),
            ]
            + INSPECT,
            None,
            first,
        )
        item = document(first)["features"][0]
        i = item["id"]
        recipe = {"bindings": [dict(id=i, index=0, kind="sketch", component=0)]}
        run(
            [("sketch.move_point", dict(sketch=i, point="l1.end", to=[14, 9]))]
            + INSPECT,
            first,
            self.model,
        )
        after = document(self.model)["features"][0]
        (change,) = sketch_edits(recipe, {i: item}, {i: after})
        self.assertEqual(change["target"][0]["b"], [14, 9])
        self.assertEqual(change["base"][0]["b"], [12, 8])
        after["sketch"]["curves"][0]["id"] = "l99"
        with self.assertRaises(ValueError):
            sketch_edits(recipe, {i: document(first)["features"][0]}, {i: after})

    def test_pins_must_match_both_receipt_and_parent(self):
        from operation_links import verify_reference_versions

        write(
            self.d / "pinned-links.json", dict(source=["a", "b"], references=["a", "b"])
        )
        write(self.d / "references.json", [dict(version="b"), dict(version="a")])
        verify_reference_versions(self.d)
        write(self.d / "references.json", [dict(version="b"), dict(version="c")])
        with self.assertRaises(ValueError):
            verify_reference_versions(self.d)
        write(
            self.d / "pinned-links.json", dict(source=["b", "c"], references=["a", "b"])
        )
        with self.assertRaises(ValueError):
            verify_reference_versions(self.d)

    def test_projected_geometry_and_fixed_points_survive_save(self):
        from operation_frames import sketch_commands
        from assembly_history import protect_sketch_links
        from assembly_timeline import pack
        import numpy as np

        frame = dict(
            plane=np.eye(4).ravel().tolist(),
            geometry=[
                dict(
                    type="SketchLine",
                    construction=False,
                    startSketchPoint=[2, 1, 0],
                    endSketchPoint=[3, 2, 0],
                    projected=True,
                ),
                dict(
                    type="SketchCircle",
                    construction=False,
                    centerSketchPoint=[8, 3, 0],
                    radius=2,
                    lockedPoints=["centerSketchPoint"],
                ),
            ],
        )
        source = self.d / "seed.sc"
        run(list(sketch_commands(frame, "Guide")) + INSPECT, None, source)
        model = document(source)
        row = model["features"][0]
        recipe = {"bindings": [dict(kind="sketch", id=row["id"], component=0, index=3)]}
        self.assertTrue(protect_sketch_links(model, recipe, {"3": frame}))
        result = self.d / "locked.sc"
        pack(source, result, model, {})
        saved = self.d / "roundtrip.sc"
        run(INSPECT, result, saved)
        sk = document(saved)["features"][0]["sketch"]
        self.assertTrue(sk["curves"][0]["fixed"])
        self.assertTrue(sk["points"][sk["curves"][1]["c"]]["fixed"])
        self.assertFalse(sk["curves"][1].get("fixed"))
        self.assertEqual(recipe["bindings"][0]["fixedCurves"], ["l1"])

    def test_length_parameter_drives_the_bound_line(self):
        import numpy as np
        from assembly_timeline import edits, pack
        from assembly_history import protect_sketch_links
        from operation_frames import sketch_commands

        frame = dict(
            plane=np.eye(4).ravel().tolist(),
            geometry=[
                dict(
                    type="SketchCircle",
                    construction=False,
                    centerSketchPoint=[8, 4, 0],
                    radius=1,
                ),
                dict(
                    type="SketchLine",
                    construction=False,
                    startSketchPoint=[2, 1, 0],
                    endSketchPoint=[2, 11, 0],
                    direction="vertical",
                    lineDimension=dict(value=10, orientation=2),
                ),
            ],
        )
        source = self.d / "seed.sc"
        run(list(sketch_commands(frame, "Length")) + INSPECT, None, source)
        model = document(source)
        row = model["features"][0]
        recipe = dict(
            root=[],
            moves=[],
            bindings=[
                dict(
                    kind="sketch", id=row["id"], component=0, index=2, geometryOnly=True
                )
            ],
        )
        self.assertTrue(protect_sketch_links(model, recipe, {"2": frame}))
        (param,) = recipe["bindings"][0]["lengths"]
        write(self.d / "inline.json", recipe)
        self.model = self.d / "constrained.sc"
        pack(source, self.model, model, {})
        saved = self.d / "changed.sc"
        run(
            [("parameters.change", dict(name=param, expression="10.2 mm"))] + INSPECT,
            self.model,
            saved,
        )
        before, after = document(self.model), document(saved)
        diff = edits(self.d, before, after)
        (change,) = diff["sketches"]
        self.assertEqual(change["index"], 2)
        self.assertAlmostEqual(change["target"][1]["b"][1], 11.2)
        self.assertEqual(before["params"], after["params"])
        self.assertEqual(before["features"], after["features"])
        before = document(self.model)
        after["params"][0]["expr"] = "11 mm"
        with self.assertRaises(ValueError):
            edits(self.d, before, after)

    def test_owned_session_shutdown_waits_for_the_launcher(self):
        import cloud_library

        owner = "a" * 32
        with (
            patch("cloud_library.rpc", return_value=True),
            patch("cloud_library.optional", return_value=dict(owner=owner)),
            patch("cloud_library.BASE", self.d),
            patch("cloud_library.subprocess.run") as stop,
        ):
            cloud_library.finish_owned(owner, grace=0)
            stop.assert_called_once()
            self.assertNotIn("--no-block", stop.call_args.args[0])
            self.assertIn(owner, stop.call_args.args[0][-1])

    def test_joint_proxy_context_and_ambiguous_connections(self):
        from types import SimpleNamespace as Record
        import runpy

        sdk = Mock()
        with patch.dict(
            "sys.modules",
            {"adsk": sdk, "adsk.core": sdk.core, "adsk.fusion": sdk.fusion},
        ):
            ops = runpy.run_path(
                str(
                    Path(__file__).resolve().parents[1]
                    / "addin/SolidCraftLink/fusion_ops.py"
                )
            )
        occurrence = Record(fullPathName="A+B+C")
        proxy = Record(
            name="Rigid",
            assemblyContext=Record(fullPathName="A+B"),
            nativeObject=Record(occurrenceOne=occurrence),
        )
        self.assertEqual(ops["endpoint"](proxy, "occurrenceOne"), "A+B+C")
        occurrence.fullPathName = "C"
        self.assertEqual(ops["endpoint"](proxy, "occurrenceOne"), "A+B+C")
        row = dict(
            group="joints", type="rigid", path="A+B", name="Rigid", a="", b="A+B+C"
        )
        root = Record(
            allOccurrences=[
                Record(fullPathName=k, joints=[proxy])
                for k in ("A+B+C", "A+B+D", "A+B+E")
            ]
        )
        ops["recover_rigid_ends"](root, [row], {})
        self.assertFalse(row["a"])
        root.allOccurrences.pop()
        ops["recover_rigid_ends"](root, [row], {})
        self.assertEqual(row["a"], "A+B+D")

    def test_summary_separates_source_joints_from_solver_constraints(self):
        from design_history import summary

        write(
            self.d / "fusion.json",
            dict(
                linked=True, linkedTimeline=True, inAssembly=dict(confirmed=2, total=3)
            ),
        )
        write(
            self.d / "references.json",
            [dict(name=k, version=k) for k in ("one", "two")],
        )
        write(self.d / "mapping.json", dict(mapping={"1": 0}, missing=[1], groups=1))
        with patch(
            "design_history.document",
            return_value=dict(assembly=dict(joints=[dict(id=x) for x in (1, 2, 3, 4)])),
        ):
            rows = summary(self.model, self.d, dict(detached=True))
        self.assertIn("元のジョイント 1 / 2", rows[0])
        self.assertIn("外部参照 2", rows[0])
        self.assertNotIn("記録のみ", "".join(rows))
