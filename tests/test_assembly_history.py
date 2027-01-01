"""Generic history fixtures with no project names, cached shapes or pinned IDs."""

from unittest import TestCase
from tempfile import TemporaryDirectory
from pathlib import Path
import numpy as np
from assembly_history import bridge_operands, plane_command
from assembly_series import commands
from assembly import document
from solid import run, INSPECT, measures


class LifetimeTests(TestCase):
    def test_rolled_back_participant_needs_matching_adjacent_state(self):
        frames = {
            "0": dict(type="Sketch", component="local", owners=["placed"]),
            "1": dict(
                type="ExtrudeFeature",
                sketchIndex=0,
                component="local",
                steps=[dict(slot=0, volumes=[17], bodies=["x"])],
            ),
            "2": dict(
                type="ExtrudeFeature", sketchIndex=0, component="parent", loops=[[0]]
            ),
            "3": dict(
                type="FilletFeature",
                component="local",
                steps=[dict(slot=1, volumes=[12], bodies=["x"])],
            ),
        }
        op = dict(
            health=4, dimensions=[dict(role="AlongDistance", unit="mm", value=-1)]
        )
        ops = [{}, {}, op, {}]
        got = bridge_operands(frames, ops)["2"]
        self.assertEqual(
            (got["operation"], got["distance"], got["component"]), (1, -1, "local")
        )
        self.assertEqual(frames["2"]["component"], "parent")
        op["dimensions"].append(dict(role="AlongDistance", unit="mm", value=4))
        self.assertEqual(bridge_operands(frames, ops), frames)
        op["dimensions"].pop()
        frames["3"]["component"] = "different"
        self.assertEqual(bridge_operands(frames, ops), frames)

    def test_reversed_frame_transforms_translation_and_axis(self):
        m = np.diag([-1.0, -1, 1, 1])
        m[1, 3] = 5
        pose = np.diag([1.0, -1, -1, 1])
        pose[:3, 3] = [11, 2, 3]
        row = dict(
            type="MoveFeature",
            transform=m.ravel().tolist(),
            bodies=["a"],
            inputs=[["adsk::fusion::BRepBody", "a"]],
            steps=[dict(slot=i, bodies=["a"]) for i in [1, 0]],
        )
        _, steps, _ = commands([(4, row)], 2, "a", pose)
        self.assertTrue(np.allclose(steps[0][1]["translate"], [0, -50, 0]))
        self.assertTrue(
            np.allclose(steps[0][1]["axis"], [0, 0, -1])
            or np.allclose(steps[0][1]["axis"], [0, 0, 1])
        )

    def test_plane_and_remove_work_in_same_document(self):
        with TemporaryDirectory() as tmp:
            model = Path(tmp) / "model.sc"
            frame = np.eye(4)
            frame[:3, 3] = [1, 2, 3]
            step = plane_command(dict(plane=frame.ravel(), offset=-0.25), "P")
            self.assertEqual(step[1]["base"]["origin"], [10, 20, 32.5])
            result = run(
                [
                    step,
                    ("solid.box", dict(length=4, width=5, height=6, body_name="gone")),
                    ("inspect.measure", dict(bodies=["gone"])),
                    ("solid.remove", dict(bodies=["gone"])),
                    ("solid.box", dict(length=1, width=2, height=3, body_name="left")),
                ]
                + INSPECT,
                None,
                model,
            )
            self.assertAlmostEqual(result[2]["bodies"][0]["volume_mm3"], 120)
            self.assertEqual([b["name"] for b in measures(model)], ["left"])
            self.assertEqual(
                document(model)["features"][0]["type"], "construction_plane"
            )

    def test_imported_surfaces_and_mismatched_solids_are_distinct(self):
        from assembly_timeline import check_definitions

        index = dict(
            root="definition",
            nodes=[],
            precise={
                "definition": dict(
                    file="p.step",
                    bodies=[
                        dict(solid=False, volume=0),
                        dict(solid=True, volume=11),
                        dict(solid=True, volume=10),
                    ],
                )
            },
        )
        model = dict(
            features=[
                dict(
                    type="import",
                    file="p.step",
                    body_names=["surface [0.0]", "body [0.1]", "body [0.2]"],
                )
            ]
        )
        actual = [
            dict(
                name=name,
                closed=volume is not None,
                volume_mm3=volume,
                measured_by="smlib",
            )
            for name, volume in [
                ("surface [0.0]", None),
                ("body [0.1] (copy:1)", None),
                ("body [0.2]", 9),
            ]
        ]
        info = dict(warnings=[])
        check_definitions(index, model, actual, info)
        result = info["geometryCheck"]
        self.assertEqual((result["expectedSolids"], result["closed"]), (2, 1))
        self.assertEqual(
            [x[0] for x in result["issues"]], ["body [0.1] (copy:1)", "body [0.2]"]
        )

    def test_plane_offset_edit_does_not_allow_base_changes(self):
        import copy
        from assembly_history import linked_parameters
        from assembly_timeline import edits
        from link import write

        with TemporaryDirectory() as tmp:
            d = Path(tmp)
            recipe = dict(
                root=[],
                moves=[],
                bindings=[dict(kind="construction_plane", component=0, id=12, index=2)],
            )
            linked_parameters(recipe, {"2": dict(offset=-0.25)})
            write(d / "inline.json", recipe)
            before = dict(
                features=[
                    dict(
                        id=12,
                        type="construction_plane",
                        plane=dict(type="offset", base="xy", distance="-2.5 mm"),
                    )
                ]
            )
            after = copy.deepcopy(before)
            after["features"][0]["plane"]["distance"] = "1 mm"
            plan = edits(d, copy.deepcopy(before), after)
            self.assertEqual(plan["planes"][0]["target"], 1)
            after["features"][0]["plane"]["base"] = "yz"
            with self.assertRaises(ValueError):
                edits(d, before, after)

    def test_open_copy_keeps_source_hub_only_after_success(self):
        from linked_export import source_session
        from unittest.mock import Mock, patch

        for fail in (False, True):
            with (
                patch("cloud_library.fusion_running", side_effect=[False, True]),
                patch("linked_export.read", return_value={"owner": "job"}),
                patch("linked_export.rpc", return_value={"active": "start"}) as api,
            ):
                try:
                    with source_session(
                        Mock(), {"sourceHub": "target"}, leave_open=True
                    ):
                        if fail:
                            raise RuntimeError("cancel")
                except RuntimeError:
                    self.assertTrue(fail)
                self.assertEqual(
                    [c.kwargs["toHub"] for c in api.call_args_list[1:]],
                    ["target", "start"] if fail else ["target"],
                )
