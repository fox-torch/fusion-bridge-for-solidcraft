"""Foreign document indices and constraint operands must never alias the parent."""

from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

import numpy as np
from assembly import document
from assembly_timeline import pack
from external_history import addresses, merge_scope, append_operations
from link import write
from operation_frames import sketch_commands
from sketch_relations import restore_relations
from solid import run, INSPECT


class ForeignHistory(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.stage = Path(tmp.name)
        self.child = self.stage / "child"
        self.child.mkdir()

    def test_same_index_two_documents_and_repeated_placement(self):
        nodes = [
            dict(key="A", reference="a2"),
            dict(key="B", reference="b3"),
            dict(key="C", reference="a2"),
        ]
        paths = addresses(dict(nodes=nodes))
        self.assertEqual(paths["a2"], ["A", "C"])
        hist = [["s", "Sketch", False, 0], ["e", "ExtrudeFeature", False, 0]]
        write(self.child / "original.json", dict(history=hist))
        write(
            self.child / "frames.json",
            {
                "0": dict(type="Sketch", component="1", root=True),
                "1": dict(
                    type="ExtrudeFeature",
                    component="1",
                    root=True,
                    sketchIndex=0,
                    steps=[dict(slot=0, file="frame-1-0.step")],
                ),
            },
        )
        (self.child / "frame-1-0.step").write_bytes(b"fixture")
        frames = {"0": {"type": "Occurrence"}}
        tree = []
        for offset, (v, roots) in zip((1, 3), paths.items()):
            tree.append(
                merge_scope(
                    self.stage,
                    self.child,
                    v,
                    "same",
                    roots,
                    offset,
                    frames,
                    {"A", "B", "C"},
                )
            )
        self.assertEqual(frames["2"]["sketchIndex"], 1)
        self.assertEqual(frames["4"]["sketchIndex"], 3)
        self.assertNotEqual(frames["2"]["component"], frames["4"]["component"])
        self.assertEqual(frames["1"]["owners"], ["A", "C"])
        self.assertFalse(frames["1"]["root"])
        self.assertEqual((self.stage / "frame-4-0.step").read_bytes(), b"fixture")
        write(self.stage / "children.json", tree)
        ops = append_operations(self.stage, dict(operations=[dict(index=0)]))[
            "operations"
        ]
        self.assertEqual([r["index"] for r in ops], list(range(5)))
        self.assertEqual(ops[4]["localIndex"], 1)
        self.assertEqual(ops[4]["document"], "b3")
        with self.assertRaises(ValueError):
            merge_scope(
                self.stage, self.child, "b3", "same", ["D"], 5, frames, {"A", "C"}
            )

    def test_relations_remain_native_on_mixed_curves(self):
        frame = dict(
            plane=np.eye(4).ravel().tolist(),
            geometry=[
                dict(
                    type="SketchCircle",
                    construction=False,
                    centerSketchPoint=[5, 5, 0],
                    radius=2,
                ),
                *[
                    dict(
                        type="SketchLine",
                        construction=False,
                        startSketchPoint=[*a, 0],
                        endSketchPoint=[*b, 0],
                    )
                    for a, b in [((1, 0), (9, 0)), ((2, 3), (10, 3)), ((5, 0), (5, 2))]
                ],
            ],
            relations=[
                dict(kind=k, refs=refs)
                for k, refs in [
                    ("Parallel", [[1, ""], [2, ""]]),
                    ("Equal", [[1, ""], [2, ""]]),
                    ("Perpendicular", [[1, ""], [3, ""]]),
                    ("MidPoint", [[3, "a"], [1, ""]]),
                    ("Unknown", []),
                    ("Parallel", [None, [1, ""]]),
                ]
            ],
        )
        first = self.stage / "first.sc"
        run(list(sketch_commands(frame, "Sketch")) + INSPECT, None, first)
        model = document(first)
        fid = model["features"][0]["id"]
        recipe = dict(bindings=[dict(id=fid, kind="sketch", index=2)])
        self.assertEqual(restore_relations(model, recipe, {"2": frame}), 4)
        self.assertEqual(restore_relations(model, recipe, {"2": frame}), 0)
        restored = self.stage / "restored.sc"
        saved = self.stage / "saved.sc"
        pack(first, restored, model, {})
        run(INSPECT, restored, saved)
        sk = document(saved)["features"][0]["sketch"]
        self.assertEqual(
            sk["constraints"], model["features"][0]["sketch"]["constraints"]
        )
        self.assertEqual(sk["constraints"][0]["a"], 1)
        self.assertEqual(sk["constraints"][3]["p"], sk["curves"][3]["a"])

    def test_shared_nested_pin_uses_own_document_paths(self):
        from unittest.mock import patch
        from external_history import capture
        from link import read

        stage = self.stage
        nodes = [
            dict(key="A", reference="A2"),
            dict(key="B", reference="A2"),
            dict(key="C", reference="C1"),
            dict(key="D", reference="D7"),
        ]
        for row in nodes:
            row["type"] = row["reference"]
        known = ["A", "B", "C", "D", "A+same", "B+same", "D+same"]
        write(stage / "mesh-index.json", dict(nodes=nodes))
        write(
            stage / "references.json",
            [dict(version=v, name="identical") for v in ("A2", "C1", "D7")],
        )
        write(stage / "original.json", dict(occ=known, history=[]))
        write(stage / "frames.json", {})
        fetched = []

        def reader(child, ref, progress, cancelled):
            v = ref["version"]
            fetched.append(v)
            nested = (
                []
                if v == "C1"
                else [dict(version="C1", name="identical", paths=["same"])]
            )
            write(child / "references.json", nested)
            write(child / "original.json", dict(history=[["p", "Sketch", False, 0]]))
            write(
                child / "frames.json",
                {"0": dict(type="Sketch", root=True, component="root")},
            )
            return dict(version=v, linked=len(nested))

        def new():
            dest = stage / str(len(fetched))
            dest.mkdir()
            return dest

        with patch("external_history.new_project", side_effect=new):
            tree = capture(stage, lambda *_: None, lambda: False, reader=reader)
        self.assertEqual(fetched, ["A2", "C1", "D7"])
        self.assertEqual(tree[1]["paths"], ["C", "A+same", "B+same", "D+same"])
        self.assertEqual(read(stage / "frames.json")["1"]["owners"], tree[1]["paths"])

    def test_constant_radius_sets_keep_their_own_parameters(self):
        from assembly_series import commands

        frame = dict(
            type="FilletFeature",
            bodies=["part"],
            steps=[dict(slot=1, bodies=["part"])],
            edgeGroups=[
                dict(edges=[[1, 0, 0]], radius=1, tangent=False),
                dict(edges=[[2, 0, 0]], radius=3, tangent=True),
            ],
        )
        _, ops, bindings = commands([(7, frame)], 1, "part", np.eye(4))
        self.assertEqual([args["radius"] for _, args in ops], [1, 3])
        self.assertEqual([b[0] for b in bindings], [7, 7])
        self.assertNotEqual(bindings[0][1], bindings[1][1])

    def test_symmetry_axis_and_points_are_distinct_operands(self):
        from sketch_relations import relation

        sk = dict(curves=[dict(type="line", a=i * 2, b=i * 2 + 1) for i in range(3)])
        self.assertEqual(
            relation(sk, "Symmetry", [[0, "a"], [1, "b"], [2, ""]]),
            dict(type="symmetric", p=0, q=3, l=2),
        )
        self.assertEqual(
            relation(sk, "Symmetry", [[0, ""], [1, ""], [2, ""]]),
            dict(type="symmetric_lines", a=0, b=1, l=2),
        )
        self.assertIsNone(relation(sk, "Symmetry", [[0, ""], [1, ""], None]))

    def test_copied_guids_require_the_final_state_of_each_document(self):
        from external_history import split_definitions
        from link import read

        index = dict(
            nodes=[dict(key=k, type="shared") for k in ("a", "b", "c")],
            precise={"shared": dict(file="definition-3.step")},
            items={"shared": [dict(name="part", blob="original")]},
        )
        write(self.stage / "mesh-index.json", index)
        tree = []
        frames = {}
        for i, keys in enumerate((["a", "b"], ["c"])):
            tree.append(
                dict(
                    version=str(i),
                    start=i,
                    paths=keys,
                    history=[["op", "ExtrudeFeature", False, 0]],
                )
            )
            file = f"frame-{i}-0.step"
            (self.stage / file).write_bytes(bytes([i]))
            frames[str(i)] = dict(
                document=str(i),
                owners=keys,
                steps=[dict(slot=0, file=file, bodies=["part"], volumes=[10])],
            )
        with self.assertRaises(ValueError):
            split_definitions(self.stage, tree, {})
        split_definitions(self.stage, tree, frames)
        result = read(self.stage / "mesh-index.json")
        a, b, c = [x["type"] for x in result["nodes"]]
        self.assertEqual(a, b)
        self.assertNotEqual(a, c)
        for i, key in enumerate([a, c]):
            self.assertEqual(
                (self.stage / result["precise"][key]["file"]).read_bytes(), bytes([i])
            )

    def test_archive_only_accepts_a_whole_bound_child(self):
        from linked_export import child_replays

        sketch = dict(
            type="sketch",
            id=1,
            component=5,
            plane=dict(type="custom"),
            sketch=dict(curves=[dict(type="circle")]),
        )
        ex = dict(
            type="extrude",
            id=2,
            component=5,
            sketch=1,
            operation="new_body",
            body_names=["pin"],
            profiles=dict(type="curves"),
        )
        edit = dict(id=2, component=5, operation=3, owners=["x+y"], target=3)
        model = dict(features=[sketch, ex])
        result = child_replays(model, dict(extrusions=[edit]), {"x+y": 5})
        self.assertEqual(result["x+y"]["distance"], 3)
        self.assertEqual(ex["profiles"]["type"], "curves")
        with self.assertRaises(ValueError):
            child_replays(model, dict(extrusions=[edit]), {})
        model["features"].append(dict(type="fillet", component=5))
        with self.assertRaises(ValueError):
            child_replays(model, dict(extrusions=[edit]), {"x+y": 5})

    def test_external_edit_never_reaches_pinned_parent(self):
        from unittest.mock import Mock, patch
        from linked_export import linked_copy
        from operation_frames import current
        from operation_catalog import status

        f = self.stage
        source = f / "test.sc"
        source.write_bytes(b"source")
        write(f / "fusion.json", dict(linkedTimeline=True))
        write(f / "pinned-links.json", {})
        write(f / "original.json", dict(history=[["a", "Sketch", False, 0]]))
        write(
            f / "children.json",
            [
                dict(
                    version="b",
                    name="test",
                    start=1,
                    history=[["b", "Sketch", False, 0]],
                    paths=["x"],
                    dimensions=[],
                )
            ],
        )
        child = append_operations(f, dict(operations=[{}]))["operations"][1]
        self.assertFalse(current(child))
        self.assertEqual(status(child), "未変換")
        with (
            patch(
                "linked_export.changes_for",
                return_value=(dict(inline=dict(sketches=[dict(index=1)])), ""),
            ),
            patch("linked_export.rpc") as api,
        ):
            with self.assertRaisesRegex(ValueError, "参照版"):
                linked_copy(f, source, Mock(), Mock(), lambda: False)
            api.assert_not_called()
        self.assertEqual(source.read_bytes(), b"source")

    def test_failed_step_only_prioritizes_a_whole_document_group_for_retry(self):
        from assembly_series import retry_groups

        batch = [
            (cid, {index: {}}, [], None, None, [1, 2, 3], [])
            for cid, index in enumerate((1, 2, 3, 2))
        ]
        self.assertEqual(
            retry_groups(batch, "error: step 14 (solid.fillet): failed"), {(2,)}
        )
        self.assertEqual(retry_groups(batch, "unknown"), {(1,)})
        self.assertIsNone(retry_groups(batch[1::2], "error: step 2 (solid.fillet)"))
