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


if __name__ == "__main__":
    main()
