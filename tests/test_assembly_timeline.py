"""Synthetic fixtures for in-place history and exact operation accounting."""

from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, main

import assembly_timeline as timeline
import operation_catalog as catalog
from operation_links import operation_map
from link import write


class Timeline(TestCase):
    def test_inventory_includes_unknown_and_indirect_features(self):
        kinds = catalog.api_types(
            "class Parent(Feature):\n    pass\nclass Child(Parent):\n    pass\nclass Owner(Base):\n    def timelineObject(self):\n        pass"
        )
        self.assertEqual(kinds, {"Parent", "Child", "Owner"})
        data = operation_map(
            dict(history=[["X", "adsk::fusion::Custom", False, 0]]), [], {}, {}, {}, {}
        )
        report = catalog.audit(data, kinds, {"solid.custom"})
        row = next(x for x in report if x["type"] == "Custom")
        self.assertFalse(row["api"])
        self.assertEqual(row["states"], {"未変換": 1})
        self.assertEqual(sum(x["count"] for x in report), 1)

    def test_parameter_needs_a_real_reference(self):
        name = "F1_Extrude_d13"
        model = dict(
            params=[dict(name=name)], features=[dict(id=8, type="extrude", name=name)]
        )

        def mapped():
            op = operation_map(
                dict(history=[["A", "ExtrudeFeature", False, 0]]),
                [dict(index=0, name="d13", type="ExtrudeFeature")],
                {},
                model,
                {},
                {},
            )["operations"][0]
            return catalog.status(op)

        self.assertEqual(mapped(), "パラメータのみ")
        model["features"][0]["extent"] = dict(distance="-" + name)
        self.assertEqual(mapped(), "加工の式に接続")

    def test_shared_owners_and_ambiguous_placements(self):
        frames = {
            "2": dict(component="X", type="MoveFeature", owners=["left", "right"])
        }
        self.assertEqual(
            [c for c, _ in timeline.source_groups(frames, {"left": 3, "right": 3})], [3]
        )
        self.assertFalse(
            list(timeline.source_groups(frames, {"left": 3, "right": 3, "stranger": 3}))
        )
        self.assertFalse(list(timeline.source_groups(frames, {"left": 3})))

    def test_move_uses_local_frame_and_units(self):
        m = timeline.transform(
            dict(rotate_axis=[0, 0, 1], angle="90 deg", translate=[0, "-2.3 mm", 5])
        )
        self.assertTrue(timeline.near(m @ [1, 0, 0, 1], [0, 0.77, 0.5, 1]))
        with self.assertRaises(ValueError):
            timeline.transform(dict(translate=["1 cm", 0, 0]))

    def test_owned_operand_only(self):
        move = dict(
            id=12, type="move", component=7, translate=[1, 2, 3], bodies=["pad"]
        )
        ext = dict(id=15, type="extrude", component=7, extent=dict(distance="2 mm"))
        model = dict(features=[move, ext])
        recipe = dict(
            root=[],
            moves=[
                dict(
                    index=4,
                    component=7,
                    id=12,
                    base=timeline.transform(move).ravel().tolist(),
                )
            ],
            extrusions=[dict(index=3, id=15, component=7, base=2)],
        )
        with TemporaryDirectory() as d:
            f = Path(d)
            write(f / "inline.json", recipe)
            changed = deepcopy(model)
            changed["features"][0]["translate"][2] = "5 mm"
            changed["features"][1]["extent"]["distance"] = "3.125 mm"
            result = timeline.edits(f, deepcopy(model), changed)
            self.assertEqual(result["moves"][0]["target"][11], 0.5)
            self.assertEqual(result["extrusions"][0]["target"], 3.125)
            for key, value in [
                ("bodies", ["other"]),
                ("component", 15),
                ("suppressed", True),
            ]:
                altered = deepcopy(changed)
                altered["features"][0][key] = value
                with self.assertRaises(ValueError):
                    timeline.edits(f, deepcopy(model), altered)
            changed["features"].reverse()
            with self.assertRaises(ValueError):
                timeline.edits(f, deepcopy(model), changed)

    def test_attachment_shift_and_archive_verification(self):
        from native import confirm_edit

        with TemporaryDirectory() as d:
            folder = Path(d)
            build = folder / "test"
            build.mkdir()
            poses = {"child": [1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0]}
            start = timeline.transform({})
            end = timeline.transform({"translate": [0, 0, 1]})
            move = dict(
                owners=["child"],
                base=start.ravel().tolist(),
                target=end.ravel().tolist(),
            )
            write(folder / "original.json", dict(history=[]))
            write(
                build / "changes.json",
                dict(
                    inline=dict(moves=[move]),
                    names=[],
                    cuts=[],
                    offsets=[],
                    motion=[],
                    poses=poses,
                ),
            )
            rec = dict(
                history=[],
                groups=[],
                params=[],
                components=[],
                sketchCount=0,
                joints=[],
                lengths={},
                offsets={},
                stats={},
                occ={"child": [1, poses["child"]]},
                bodies={"child": [dict(volume=1, box=[[0, 0, 0], [1, 1, 1]])]},
            )
            write(build / "before.json", rec)
            rec["bodies"]["child"][0]["box"] = [[0, 0, 1], [1, 1, 2]]
            for f in ("applied", "returned"):
                write(build / (f + ".json"), rec)
            for f in ("source.sc", "embedded.sc", "design.f3d"):
                (build / f).write_bytes(b"fixture")
            self.assertTrue(confirm_edit(build, True)["verified"])
            rec["occ"]["child"][1][-1] = 1
            for f in ("applied", "returned"):
                write(build / (f + ".json"), rec)
            with self.assertRaises(ValueError):
                confirm_edit(build, True)

    def test_sketch_diameter_cannot_move_center(self):
        sk = dict(
            id=4,
            type="sketch",
            component=9,
            sketch=dict(
                points=[dict(pos=[0, 0])],
                curves=[dict(type="circle", id="c1", r=10)],
                constraints=[dict(type="diameter", param="d3", value=20)],
            ),
        )
        model = dict(
            features=[sk], params=[dict(name="d3", expr="20 mm", model=True, unit="mm")]
        )
        updated = deepcopy(model)
        updated["features"][0]["sketch"]["constraints"][0]["value"] = 26
        updated["features"][0]["sketch"]["curves"][0]["r"] = 13
        updated["params"][0]["expr"] = "26 mm"
        with TemporaryDirectory() as d:
            f = Path(d)
            write(
                f / "inline.json",
                dict(
                    root=[],
                    moves=[],
                    circles=[dict(index=2, id=4, curve="c1", base=20, component=9)],
                ),
            )
            result = timeline.edits(f, deepcopy(model), updated)
            self.assertEqual(result["circles"][0]["target"], 26)
            updated["features"][0]["sketch"]["points"][0]["pos"] = [0, 3]
            with self.assertRaises(ValueError):
                timeline.edits(f, deepcopy(model), updated)

    def test_shifted_body_same_volume_is_rejected(self):
        row = dict(
            name="body",
            closed=True,
            faces=6,
            edges=12,
            vertices=8,
            area_mm2=6,
            volume_mm3=1,
            bbox=dict(min=[0, 0, 0], max=[1, 1, 1]),
        )
        timeline.verify_bodies([row], [row])
        with self.assertRaises(ValueError):
            timeline.verify_bodies(
                [row], [dict(row, bbox=dict(min=[0, 0, 1], max=[1, 1, 2]))]
            )


if __name__ == "__main__":
    main()
