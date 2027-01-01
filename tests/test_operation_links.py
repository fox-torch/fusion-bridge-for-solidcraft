"""The same timeline index must survive omitted, split and nested operations."""

from copy import deepcopy
from unittest import TestCase, main

from history_engine import binding_commands, trace
from operation_links import operation_map


class Operations(TestCase):
    def test_duplicate_placement_aliases_are_not_guessed(self):
        from operation_links import reconcile_placements

        old = {"a+left": [1, [1, 0]], "a+right": [1, [2, 0]]}
        new = {"a+one": [1, [2, 0]], "a+two": [1, [1, 0]]}
        ids = {"a+left": 1, "a+right": 2}
        self.assertEqual(reconcile_placements(old, new, ids), {"a+one": 2, "a+two": 1})
        new["a+two"] = new["a+one"]
        self.assertEqual(reconcile_placements(old, new, ids), {})

    def test_source_parameter_alias_requires_both_index_and_name(self):
        audit = dict(history=[["feature", "ExtrudeFeature", False, 0]])
        dim = dict(index=0, type="ExtrudeFeature", name="d1")
        model = dict(
            features=[], params=[dict(name="F1_Extrude_d1"), dict(name="F2_Extrude_d1")]
        )
        op = operation_map(audit, [dim], {}, model, {}, {})["operations"][0]
        self.assertEqual(op["dimensions"][0]["scParam"], "F1_Extrude_d1")
        model["params"].append(dict(name="F1_Other_d1"))
        op = operation_map(audit, [dim], {}, model, {}, {})["operations"][0]
        self.assertNotIn("scParam", op["dimensions"][0])

    def test_sparse_and_component_grouped(self):
        history = [
            ["sketch", "Sketch", False, 0],
            ["shell", "ShellFeature", False, 0],
            ["later", "MoveFeature", False, 0],
        ]
        model = {"features": [dict(id=7, type="sketch"), dict(id=9, type="move")]}
        report = dict(
            ok=True,
            verification=dict(status="verified"),
            history=dict(
                total=2,
                features=[
                    dict(
                        ordinal=2,
                        source_id="move",
                        kind="move_body",
                        status="mapped",
                        output_ids=[9],
                    ),
                    dict(
                        ordinal=0,
                        source_id="sk",
                        kind="sketch",
                        status="mapped",
                        output_ids=[7],
                    ),
                ],
            ),
        )
        audit = dict(history=history)
        graph = trace(report, model, audit)
        self.assertFalse(graph["eligible"])
        rows = operation_map(audit, [], {}, model, graph, {})["operations"]
        self.assertEqual([x["features"] for x in rows], [[7], [], [9]])
        report["history"]["features"][1]["ordinal"] = 2
        self.assertEqual(trace(report, model, audit)["summary"]["matched"], 0)

    def test_constraint_and_split_outputs(self):
        model = dict(
            params=[dict(name="d1"), dict(name="d3")],
            features=[
                dict(
                    id=1,
                    type="sketch",
                    sketch=dict(constraints=[dict(id="k1", param="d1")]),
                ),
                dict(id=2, type="fillet", radius="d3"),
                dict(id=3, type="fillet", radius="d3"),
            ],
        )
        audit = dict(
            history=[["s", "Sketch", False, 0], ["same", "FilletFeature", False, 0]]
        )
        dims = [
            dict(index=0, type="Sketch", name="d1"),
            dict(index=1, type="FilletFeature", name="d3"),
            dict(index=0, type="ShellFeature", name="d9"),
        ]
        graph = dict(
            nodes=[
                dict(index=0, kind="sketch", matched=True, ids=[1]),
                dict(index=1, kind="fillet", matched=True, ids=[2, 3]),
            ]
        )
        targets = {"0": dict(constraints=[dict(name="d1", driven=True)])}
        data = operation_map(audit, dims, targets, model, graph, {})
        a, b = data["operations"]
        self.assertTrue(a["dimensions"][0]["driven"])
        self.assertEqual(
            a["dimensions"][0]["paths"][0]["path"],
            ["sketch", "constraints", 0, "param"],
        )
        self.assertEqual([p["feature"] for p in b["dimensions"][0]["paths"]], [2, 3])
        self.assertEqual([x["name"] for x in data["unassigned"]], ["d9"])

    def test_nested_reverse_binding_without_guessing(self):
        feature = dict(
            id=3, type="extrude", extent=dict(distance="2 mm", direction="negative")
        )
        model = dict(features=[feature], params=[dict(name="d1", unit="mm")])
        graph = dict(nodes=[dict(index=6, kind="extrude", matched=True, ids=[3])])
        dims = [dict(index=6, name="d1", type="ExtrudeFeature", unit="mm", value=0.2)]
        original = deepcopy(model)
        cmd = binding_commands(model, graph, dims)
        self.assertEqual(
            cmd[0][1]["set"]["extent"], dict(distance="d1", direction="negative")
        )
        self.assertEqual(original, model)
        feature["offset"] = "2 mm"
        self.assertEqual(binding_commands(model, graph, dims), [])

    def test_duplicate_joint_names_and_reordered_endpoints(self):
        audit = dict(
            history=[
                ["same", "Joint", False, 0],
                ["same", "Joint", False, 0],
                ["inner", "Occurrence", False, 0],
                ["base", "BaseFeature", False, 0],
            ],
            joints=[
                dict(name="same", type="rigid", group="joints", a="B", b="C"),
                dict(name="same", type="rigid", group="joints", a="B", b="A+C"),
            ],
        )
        mapping = dict(
            mapping={"9": 0, "10": 1}, occurrences={"B": 1, "A+C": 2, "C": 3}
        )
        targets = {
            "0": dict(name="same", a="B", b="A+C"),
            "1": dict(name="same", a="B", b="C"),
            "2": dict(path="C"),
            "3": dict(owners=["A+C"]),
        }
        model = dict(
            features=[dict(type="import", component=12, id=16)],
            occurrences=[dict(id=i, component=i + 10) for i in range(1, 4)],
            assembly=dict(
                joints=[
                    dict(
                        id=i,
                        kind="rigid",
                        a=dict(occurrence=1),
                        b=dict(occurrence=i - 7),
                    )
                    for i in (9, 10)
                ]
            ),
        )
        data = operation_map(audit, [], targets, model, {}, mapping)
        self.assertEqual(
            [x["links"] for x in data["operations"]],
            [["ジョイント #9"], [], [], ["取込形状 #16"]],
        )
        self.assertFalse(data["operations"][3]["features"])

    def test_mesh_owner_is_a_link_but_not_a_native_feature(self):
        from operation_frames import candidates, current

        base = ["base", "BaseFeature", False, 0]
        targets = {"0": dict(owners=["A"]), "1": dict(owners=["A"])}
        model = dict(
            features=[dict(id=7, component=3, type="mesh_import")],
            occurrences=[dict(id=4, component=3)],
        )
        mapping = dict(occurrences={"A": 4})

        def index(rows):
            return operation_map(dict(history=rows), [], targets, model, {}, mapping)

        data = index([base])
        first = data["operations"][0]
        self.assertTrue(current(first))
        self.assertEqual(first["links"], ["メッシュ #7"])
        self.assertFalse(first["features"])
        self.assertEqual(candidates(data), [0])
        self.assertFalse(any(map(current, index([base, base])["operations"])))
        model["features"].append(dict(id=9, component=3, type="import"))
        self.assertFalse(current(index([base])["operations"][0]))

    def test_same_path_distinct_lifetimes(self):
        from operation_frames import bind, candidates

        ops = operation_map(
            dict(history=[["a", "Occurrence", False, 0]] * 5), [], {}, {}, {}, {}
        )
        positions = [1, 0, 0, 3, 0, 1, 0, 4, 0, 0, 1, 5]

        def event(component, create):
            return dict(
                type="Occurrence",
                changes=[
                    dict(
                        path="same",
                        component=component,
                        before=None if create else positions,
                        after=positions if create else None,
                    )
                ],
            )

        rows = bind(
            ops,
            {
                "0": event("old", True),
                "1": event("old", False),
                "2": event("new", True),
                "3": event("other", False),
                "4": dict(type="Sketch", curves=4, points=4),
            },
        )["operations"]
        self.assertEqual(rows[0]["frame"]["pair"], 1)
        self.assertEqual(rows[1]["frame"]["pair"], 0)
        self.assertNotIn("pair", rows[2]["frame"])
        self.assertNotIn("pair", rows[3]["frame"])
        self.assertEqual(candidates(ops), [4])

    def test_translation_rotation_and_operand_checks(self):
        from operation_frames import move_args, can_replay, bind
        import math

        matrix = [0, -1, 0, 2, 1, 0, 0, -3, 0, 0, 1, 1, 0, 0, 0, 1]
        args = move_args(matrix)
        self.assertEqual(args["translate"], [20, -30, 10])
        self.assertAlmostEqual(
            float(args["angle"].split()[0]) * args["axis"][2], math.pi / 2
        )
        matrix[0] = 2
        with self.assertRaises((ValueError, RuntimeError)):
            move_args(matrix)
        move = dict(
            type="MoveFeature",
            component="a",
            bodies=["Body"],
            transform=matrix,
            inputs=[["adsk::fusion::BRepBody", "Body"]],
            steps=[dict(slot=k, bodies=["Body"]) for k in (0, 1)],
        )
        self.assertTrue(can_replay(move))
        self.assertFalse(
            can_replay(dict(move, inputs=[["adsk::fusion::BRepFace", "Body"]]))
        )
        data = operation_map(
            dict(history=[["move", "MoveFeature", False, 0]] * 3), [], {}, {}, {}, {}
        )
        ops = bind(data, {"0": move, "1": move, "2": dict(move, component="b")})[
            "operations"
        ]
        self.assertEqual(ops[1]["frame"]["start"], 0)
        self.assertNotIn("start", ops[2]["frame"])

    def test_asset_integrity_and_source_isolation(self):
        import tempfile
        from pathlib import Path
        from unittest.mock import patch
        import operation_frames as frames

        with (
            tempfile.TemporaryDirectory() as name,
            patch.object(frames, "LIB", Path(name)),
        ):
            stage = Path(name) / "scan"
            stage.mkdir()
            path = stage / "frames.json"
            path.write_text("{}")
            (stage / "unrelated.step").write_text("secret")
            ref = frames.store_assets(stage)
            self.assertEqual(ref, frames.store_assets(stage))
            self.assertEqual(list(ref["files"]), ["frames.json"])
            data = dict(assets=ref)
            copy = frames.asset(data, path.name)
            self.assertNotEqual(copy, path)
            copy.write_text("[]")
            self.assertEqual(path.read_text(), "{}")
            with self.assertRaises((RuntimeError, ValueError)):
                frames.asset(data, path.name)
            with self.assertRaises((RuntimeError, ValueError)):
                frames.asset(data, "../frames.json")

    def test_interrupt_private_process_and_retry(self):
        import sys
        from solid import cli_process

        def stop():
            raise InterruptedError

        with self.assertRaises(InterruptedError):
            cli_process(
                [sys.executable, "-c", "import time;time.sleep(5)"],
                timeout=8,
                on_wait=stop,
            )
        result = cli_process(
            [sys.executable, "-c", "print(input())"],
            payload="done",
            timeout=3,
            on_wait=lambda: None,
        )
        self.assertEqual(result.stdout, "done\n")

    def test_large_payload_survives_slow_assembly_open(self):
        import sys
        from solid import cli_process

        polls = []
        payload = "加工" * 120000
        result = cli_process(
            [
                sys.executable,
                "-c",
                "import time,sys; time.sleep(0.65); print(len(sys.stdin.buffer.read()))",
            ],
            payload=payload,
            timeout=5,
            on_wait=lambda: polls.append(True),
        )
        self.assertTrue(polls)
        self.assertEqual(int(result.stdout), len(payload.encode()))

    def test_ambiguous_snapshot_and_unmapped_history(self):
        from operation_frames import describe

        self.assertIn(
            "同名 2 件を除外",
            describe(
                dict(type="Snapshot", positions=[["a", "one", []], ["a", "two", []]])
            ),
        )
        self.assertIsNone(describe(dict(type="Snapshot", positions=[])))
        self.assertIsNone(describe(dict(type="Joint", a="one", b="")))
        self.assertIsNone(describe(dict(type="MoveFeature", error="failed")))


if __name__ == "__main__":
    main()
