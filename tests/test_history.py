"""History contracts use synthetic IDs and no Fusion installation."""

from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import auto_export
from history_engine import binding_commands, trace
from link import write


class History(unittest.TestCase):
    def setUp(self):
        self.model = dict(
            features=[
                dict(id=7, type="sketch"),
                dict(id=8, type="extrude", sketch=7),
                dict(id=9, type="fillet", radius="1 mm"),
                dict(id=10, type="import", suppressed=True),
            ],
            params=[dict(name="d20", unit="mm", expr="1 mm")],
        )
        features = [
            dict(
                kind=x["type"],
                source_id=str(i),
                ordinal=i,
                status="mapped",
                output_ids=[x["id"]],
            )
            for i, x in enumerate(self.model["features"][:-1])
        ]
        self.report = dict(
            ok=True,
            history=dict(total=3, features=features),
            verification=dict(status="verified"),
        )
        self.audit = dict(
            history=[
                ["different name", "adsk::fusion::" + t, False, 0]
                for t in ["Sketch", "ExtrudeFeature", "FilletFeature"]
            ]
        )

    def test_split_is_one_operation(self):
        self.model["features"].insert(3, dict(id=12, type="fillet"))
        self.report["history"]["features"][2]["output_ids"].append(12)
        g = trace(self.report, self.model, self.audit)
        self.assertTrue(g["eligible"])
        self.assertEqual(g["summary"]["matched"], 3)

    def test_do_not_infer_from_converter_success(self):
        for mutation in (
            "active_import",
            "alias",
            "lost",
            "reorder",
            "bad_type",
            "unhealthy",
            "unreported",
            "unchecked",
        ):
            model, report, audit = deepcopy((self.model, self.report, self.audit))
            feat = report["history"]["features"]
            if mutation == "active_import":
                model["features"][-1]["suppressed"] = False
            if mutation == "alias":
                feat[2]["output_ids"] = [8]
            if mutation == "lost":
                feat[1]["output_ids"] = []
            if mutation == "reorder":
                model["features"].reverse()
            if mutation == "bad_type":
                audit["history"][1][1] = "ShellFeature"
            if mutation == "unhealthy":
                audit["history"][0][3] = 1
            if mutation == "unreported":
                audit["history"].append(["extra", "Sketch", False, 0])
            if mutation == "unchecked":
                feat[1]["body_unchecked"] = True
            self.assertFalse(trace(report, model, audit)["eligible"], mutation)

    def test_bind_only_unambiguous_owner(self):
        graph = trace(self.report, self.model, self.audit)
        dim = dict(name="d20", unit="mm", value=0.1, index=2, type="FilletFeature")
        self.assertEqual(
            binding_commands(self.model, graph, [dim]),
            [("timeline.edit", {"feature": 9, "set": {"radius": "d20"}})],
        )
        for bad in (
            [dim, dict(dim, name="d21")],
            [dict(dim, index=1)],
            [dict(dim, unit="deg")],
        ):
            self.assertEqual(binding_commands(self.model, graph, bad), [])

    def test_occurrences_do_not_shift_dimension_index(self):
        self.audit["occ"] = {str(i): [] for i in range(30)}
        self.audit["history"][:0] = [["", "Occurrence", False, 0]] * 30
        self.model["occurrences"] = [dict(id=i) for i in range(30)]
        g = trace(self.report, self.model, self.audit)
        self.assertTrue(g["eligible"])
        self.assertEqual(g["nodes"][-1]["index"], 32)

    def test_nested_parameter_fields(self):
        from part_edit import dimension_fields

        before = dict(
            body="d4",
            steps=[dict(depth="abs(d12)", mode="all")],
            rotation="d5",
            offset="3 mm",
        )
        after = dict(
            body="d9",
            steps=[dict(depth="9 mm", mode="other")],
            rotation="30 deg",
            offset="5 mm",
        )
        self.assertEqual(
            list(dimension_fields(before, after)),
            [
                (("steps", 0, "depth"), "abs(d12)", "9 mm"),
                (("rotation",), "d5", "30 deg"),
                (("offset",), "3 mm", "5 mm"),
            ],
        )

    def test_no_silent_downgrade(self):
        with TemporaryDirectory() as temp:
            f = Path(temp)
            write(
                f / "fusion.json", dict(offlinePart=True, timeline=dict(replayed=True))
            )
            with (
                patch.object(
                    auto_export, "plan_part", side_effect=ValueError("not mapped")
                ),
                patch.object(auto_export, "tree_spec") as tree,
            ):
                with self.assertRaisesRegex(ValueError, "送信を停止"):
                    auto_export.export(f, f, lambda _: None, lambda _: None)
                tree.assert_not_called()
            with (
                patch.object(auto_export, "plan_part"),
                patch.object(
                    auto_export, "finish", side_effect=RuntimeError("mismatch")
                ),
                patch.object(auto_export, "tree_spec") as tree,
            ):
                with self.assertRaisesRegex(RuntimeError, "mismatch"):
                    auto_export.export(f, f, lambda _: None, lambda _: None)
                tree.assert_not_called()


if __name__ == "__main__":
    unittest.main()
