"""Exercise real SC in-process assembly compilation without Fusion or stored projects."""

from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, main
from unittest.mock import patch

from assembly import document
from assembly_series import extend
from assembly_timeline import edits, pack, machining_indices
from link import write
from operation_frames import store_assets, asset
from solid import run, INSPECT, measures


class AssemblySeries(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.w = Path(temp.name)

    def test_independent_copy_checks_absolute_poses_and_relative_travel(self):
        from linked_export import verify

        folder = self.w
        build = self.w / "copy"
        build.mkdir()
        axis = [1, 0, 0]
        identity = [1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0]
        original = dict(
            stats=dict(bodies=2), occ={k: [1, identity] for k in ("A", "B")}
        )
        write(folder / "original.json", original)

        def joint(a, b, value, limits):
            return dict(
                a=a,
                b=b,
                type="slider",
                axis=axis,
                values=[dict(prop="slide", base=value, limits=limits)],
            )

        write(
            build / "assembly.json",
            dict(root=[], groups=[], joints=[joint("A", "B", 3, [1, 6])]),
        )
        write(build / "remap.json", dict(A="C", B="D"))
        write(build / "changes.json", dict(poses=dict(A=identity, B=identity)))
        write(build / "returned-dimensions.json", [])
        for name in ("embedded.sc", "source.sc", "design.f3d"):
            (build / name).write_bytes(b"example")

        def simulate(x, limits):
            shifted = identity.copy()
            shifted[3] = x
            payload = dict(
                stats=dict(bodies=2),
                occ={"C": [1, identity], "D": [1, shifted]},
                groups=[],
                joints=[joint("C", "D", 0, limits)],
            )
            write(build / "applied.json", payload)
            write(build / "returned.json", payload)

        simulate(0, [-2, 3])
        self.assertTrue(verify(folder, build)["partial"])
        simulate(1, [-2, 3])
        with self.assertRaisesRegex(ValueError, "配置"):
            verify(folder, build)
        simulate(0, [1, 6])
        with self.assertRaisesRegex(ValueError, "可動範囲"):
            verify(folder, build)

    def test_no_cache_read(self):
        with patch("operation_frames.LIB", self.w / "unused"):
            write(self.w / "frames.json", {})
            data = dict(assets=store_assets(self.w, fresh=True))
            self.assertEqual(asset(data, "frames.json"), self.w / "frames.json")
            self.assertFalse((self.w / "unused").exists())
            write(self.w / "frames.json", dict(invalid=True))
            with self.assertRaises(ValueError):
                asset(data, "frames.json")

    def test_first_seen_assembly_needs_no_received_project(self):
        from types import SimpleNamespace
        from unittest.mock import Mock
        from operation_links import fresh_cloud

        folder = self.w / "empty"
        folder.mkdir()
        calls = []

        def remote(action, **params):
            calls.append(action)
            if action == "hubs":
                return dict(active="hub")
            self.assertEqual(params["version"], "pin")
            self.assertEqual(params["project"], folder.name)
            if action == "snapshot":
                self.assertTrue(params["operationsOnly"])
                write(folder / "original.json", dict(occ={"instance": [1, []]}))
                return dict(version="pin", parent="parent", linked=2)
            self.assertEqual(action, "standalone_source")
            (folder / "input.f3d").write_bytes(b"new")
            return True

        def compile_new(path, name, progress, cancelled, *, expected):
            self.assertEqual(path.read_bytes(), b"new")
            self.assertEqual(list(expected["occ"]), ["instance"])
            return "done"

        with (
            patch("operation_links.new_project", return_value=folder),
            patch("operation_links.rpc", side_effect=remote),
            patch("operation_links.fresh_assembly", side_effect=compile_new),
            patch("operation_links.library_map", side_effect=AssertionError),
            patch("cloud_library.fusion_running", return_value=False),
        ):
            result = fresh_cloud(
                SimpleNamespace(version="pin", name="test"),
                dict(hub="hub", id="parent"),
                Mock(),
                lambda msg: None,
                lambda: False,
            )
        self.assertEqual(result, "done")
        self.assertEqual(calls, ["hubs", "snapshot", "standalone_source"])
        self.assertFalse(folder.exists())

    def test_split_regions_require_a_point_for_each_profile(self):
        import numpy as np
        from assembly_series import commands

        sketch = dict(
            type="Sketch",
            plane=np.eye(4).ravel().tolist(),
            geometry=[
                dict(
                    type="SketchCircle",
                    construction=False,
                    centerSketchPoint=[x, 0, 0],
                    radius=3,
                )
                for x in (0, 2)
            ],
        )
        feature = dict(
            type="ExtrudeFeature",
            bodies=["shape"],
            operation=3,
            distance=1,
            sketchIndex=0,
            loops=[[0, 1], [1, 0]],
        )
        group = [(0, sketch), (1, feature)]
        with self.assertRaises(ValueError):
            commands(group, 1, "shape", np.eye(4))
        feature["regionPoints"] = [[-2, 0], [4, 0]]
        _, steps, _ = commands(group, 1, "shape", np.eye(4))
        self.assertEqual(
            steps[-1][1]["profiles"], [{"point": [-2, 0]}, {"point": [4, 0]}]
        )

    def test_managed_export_restores_hub_after_error(self):
        from linked_export import source_session
        from unittest.mock import Mock

        session = Mock()
        with (
            patch("cloud_library.fusion_running", side_effect=[False, True]),
            patch("linked_export.read", return_value={"owner": "job"}),
            patch("linked_export.rpc", return_value={"active": "start"}) as api,
        ):
            with self.assertRaisesRegex(RuntimeError, "cancel"):
                with source_session(session, {"sourceHub": "target"}):
                    raise RuntimeError("cancel")
        self.assertEqual(
            [c.kwargs["toHub"] for c in api.call_args_list[1:]], ["target", "start"]
        )
        with (
            patch("cloud_library.fusion_running", return_value=True),
            patch("linked_export.rpc", return_value={"active": "start"}) as api,
        ):
            with self.assertRaisesRegex(ValueError, "ハブ"):
                with source_session(session, {"sourceHub": "target"}):
                    self.fail("must not switch an interactive session")
            api.assert_called_once_with("hubs", timeout=60)

    def test_nested_import_uses_live_version_without_breaking_links(self):
        from types import SimpleNamespace
        from unittest.mock import Mock
        from operation_links import fresh_cloud

        source = self.w / "fresh"
        source.mkdir()
        write(source / "original.json", dict(occ={"x": [1, []]}))
        with (
            patch("operation_links.new_project", return_value=source),
            patch(
                "operation_links.rpc",
                side_effect=[
                    dict(active="hub"),
                    dict(parent="folder", version="pin", nested=True, linked=1),
                ],
            ) as api,
            patch(
                "operation_links.linked_assembly", return_value="result"
            ) as compile_linked,
            patch("cloud_library.fusion_running", return_value=False),
        ):
            out = fresh_cloud(
                SimpleNamespace(version="pin", name="model"),
                dict(hub="hub", id="folder"),
                Mock(),
                lambda msg: None,
                lambda: False,
            )
        self.assertEqual(out, "result")
        self.assertEqual(compile_linked.call_args.args[:3], (source, "pin", "model"))
        self.assertEqual([x.args[0] for x in api.call_args_list], ["hubs", "snapshot"])

    def test_roll_features_only(self):
        operations = [
            dict(index=i, type=t, suppressed=i == 4)
            for i, t in enumerate(
                (
                    "Occurrence",
                    "Sketch",
                    "NewFeature",
                    "BaseFeature",
                    "SweepFeature",
                    "ConstructionPlane",
                    "RigidGroup",
                )
            )
        ]
        self.assertEqual(machining_indices(dict(operations=operations)), [1, 2, 5])

    def test_inner_loop_and_fillet_survive_in_place(self):
        w = self.w

        def record(typ, **kw):
            return dict(type=typ, component="owner", owners=["Alpha:1"], **kw)

        frames = {
            "0": record(
                "Sketch",
                plane=[1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1],
                geometry=[
                    dict(
                        type="SketchCircle",
                        construction=False,
                        centerSketchPoint=[0, 0, 0],
                        radius=x,
                    )
                    for x in [8, 2]
                ],
            ),
            "1": record(
                "ExtrudeFeature",
                operation=3,
                sketchIndex=0,
                distance=1,
                loops=[[0]],
                profileCount=2,
                bodies=["X"],
            ),
            "2": record(
                "FilletFeature",
                edges=[[8, 0, 10]],
                tangent=False,
                radius=1,
                bodies=["X"],
            ),
        }
        frames["3"] = dict(frames["0"], owners=["Beta:1"], component="sibling")
        write(w / "frames.json", frames)
        commands = [
            ("component.create", dict(name="Alpha")),
            ("sketch.create", dict(plane="XY", name="S")),
            ("sketch.circle.center", dict(center=[0, 0], radius=8)),
            ("sketch.circle.center", dict(center=[0, 0], radius=2)),
            ("sketch.finish", {}),
            (
                "solid.extrude",
                dict(
                    sketch="S",
                    profiles=[dict(curves=["c1"])],
                    operation="new_body",
                    distance=10,
                    body_name="X",
                ),
            ),
            (
                "solid.fillet",
                dict(body="X", edges=[[8, 0, 10]], radius=1, tangent_chain=False),
            ),
            ("component.activate", dict(component=0)),
            ("component.create", dict(name="Beta")),
            (
                "solid.box",
                dict(corner=[40, 0, 0], length=4, width=5, height=6, body_name="Y"),
            ),
            ("component.activate", dict(component=0)),
        ]
        run(commands + INSPECT, None, w / "solved.sc")
        m = document(w / "solved.sc")
        m["features"] = [
            dict(
                type="import",
                component=1,
                id=3,
                name="source",
                body_names=["X"],
                suppressed=False,
            )
        ] + m["features"][3:]
        inp = w / "scaffold.sc"
        pack(w / "solved.sc", inp, m, {})
        recipe = dict(bindings=[], moves=[], root=[])
        data = dict(assets=store_assets(w, fresh=True))
        result = extend(
            inp,
            data,
            recipe,
            w,
            measures(w / "solved.sc"),
            lambda msg: None,
            lambda: None,
        )
        self.assertEqual([x["index"] for x in recipe["bindings"]], [0, 1, 2, 3])
        self.assertTrue(recipe["bindings"][-1]["geometryOnly"])
        write(w / "inline.json", recipe)
        run(
            [
                (
                    "timeline.edit",
                    dict(feature=recipe["fillets"][0]["id"], set=dict(radius="0.9 mm")),
                ),
                (
                    "timeline.edit",
                    dict(
                        feature=recipe["extrusions"][0]["id"],
                        set={"extent.distance": "11 mm"},
                    ),
                ),
            ]
            + INSPECT,
            result,
            w / "changed.sc",
        )
        a, b = document(result), document(w / "changed.sc")
        changes = edits(w, a, b)
        self.assertEqual(changes["extrusions"][0]["target"], 11)
        self.assertEqual(changes["fillets"][0]["target"], 0.9)
        self.assertEqual(len(b["occurrences"]), 2)
        for doc in a, b:
            doc.pop("name", None)
        self.assertEqual(a, b)


if __name__ == "__main__":
    main()
