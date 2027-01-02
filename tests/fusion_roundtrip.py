"""Opt-in integration test using a new assembly, real Fusion and SolidCraft, no cloud save."""

import math
import random
import uuid

from auto_export import digest
from cloud_library import fusion
from library_model import locked
from link import new_project, read, rpc, write
from operation_links import fresh_assembly, document
from solid import run, prepare, finish, INSPECT


def exercise():
    seed = uuid.uuid4().hex
    print("Seed", seed, flush=True)
    rng = random.Random(seed)
    author = new_project()
    build = author / uuid.uuid4().hex
    build.mkdir()
    spec = dict(history=True, parts=[], features=[], joints=[], measure=[])
    n = rng.randint(3, 5)
    for i in range(1, n + 1):
        x = i * 60
        w, h, z = rng.sample(range(5, 40), 3)
        spec["parts"].append(
            dict(
                component=i,
                id=i,
                transform=None,
                grounded=i == 1,
                name="Part" + uuid.uuid4().hex[:8],
            )
        )
        spec["features"].append(
            dict(
                type="box",
                id=i,
                name="Pad",
                component=i,
                corner=[x, 0, 0],
                length=w,
                width=h,
                height=z,
                operation="new_body",
                body_names=["Body" + uuid.uuid4().hex[:8]],
            )
        )
        spec["measure"].append(
            dict(volume=w * h * z, bbox=dict(min=[x, 0, 0], max=[x + w, h, z]))
        )
        if i % 2:
            radius = 10
            spec["features"][-1].update(
                type="cylinder", base=[x, 0, 0], axis=[0, 0, 1], radius=radius
            )
            spec["measure"][-1] = dict(
                volume=math.pi * radius**2 * z,
                bbox=dict(min=[x - radius, -radius, 0], max=[x + radius, radius, z]),
            )
    # Round a vertical box edge. Its native extrusion, fillet and a moving
    # joint must survive a single edit pass in the complete assembly.
    box = spec["features"][1]
    x, y, _ = box["corner"]
    spec["features"].append(
        dict(
            type="fillet",
            id=n + 1,
            name="Corner",
            component=2,
            edges=[[x, y, box["height"] / 2]],
            radius=1,
        )
    )
    spec["measure"][1]["volume"] -= box["height"] * (1 - math.pi / 4)
    spec["joints"].append(
        dict(
            name="Travel",
            type="slider",
            a=1,
            b=2,
            point=[0, 0, 0],
            axis=[1, 0, 0],
            limits=[[-2.456789, 5.123456]],
        )
    )
    # An unconsumed sketch must also survive as editable geometry.
    origin = rng.randint(5, 20)
    spec["features"].append(
        dict(
            type="sketch",
            component=1,
            id=n + 2,
            name="Guide",
            plane=dict(name="XY"),
            sketch=dict(
                points=[dict(pos=[origin, 7]), dict(pos=[origin + 12, 7])],
                curves=[dict(type="line", id="l1", a=0, b=1)],
                constraints=[dict(type="horizontal", l=0)],
            ),
        )
    )
    write(build / "model.json", spec)
    rpc("rebuild", project=author.name, build=build.name, embed=False)
    source = build / "design.f3d"
    checksum = digest(source)
    # No assembly ID, authoring spec, prior model or parameter map is supplied.
    dest = fresh_assembly(source, "Assembly", print, lambda: False)
    target = dest / uuid.uuid4().hex
    target.mkdir()
    base = dest / "model.sc"
    model = document(base)
    operations = [v for v in model["features"] if v["type"] == "extrude"]
    assert len(operations) == n == len(model["occurrences"])
    (fillet,) = [v for v in model["features"] if v["type"] == "fillet"]
    (joint,) = model["assembly"]["joints"]
    history = read(dest / "original.json")["history"]
    # A slider can create a second one-line sketch. Use the original
    # operation's binding to ensure we never edit its joint axis.
    (guide_id,) = [
        row["id"]
        for row in read(dest / "inline.json")["bindings"]
        if row["kind"] == "sketch" and history[row["index"]][0] == "Guide"
    ]
    guide = next(x for x in model["features"] if x["id"] == guide_id)
    assert any(c["type"] == "horizontal" for c in guide["sketch"]["constraints"])
    commands = [
        (
            "sketch.move_point",
            dict(sketch=guide["id"], point="l1.end", to=[origin + 13, 7]),
        ),
        ("timeline.edit", dict(feature=fillet["id"], set=dict(radius="1.25 mm"))),
        ("joint.drive", dict(joint=joint["id"], value=1.5)),
    ]
    for op in operations:
        value = (
            float(op["extent"]["distance"].removesuffix(" mm"))
            + rng.randint(1, 500) / 100
        )
        commands.append(
            (
                "timeline.edit",
                dict(
                    feature=op["id"],
                    set=dict(extent=dict(op["extent"], distance=f"{value} mm")),
                ),
            )
        )
    circles = [
        c
        for item in model["features"]
        if item["type"] == "sketch"
        for c in item["sketch"]["constraints"]
        if c["type"] == "diameter"
    ]
    assert len(circles) == (n + 1) // 2
    for i, c in enumerate(circles):
        commands.append(
            ("parameters.change", dict(name=c["param"], expression=f"{22.1 + i} mm"))
        )
    run(commands + INSPECT, base, target / "source.sc")
    prepare(dest, "patch", target)
    assert len(read(target / "changes.json")["inline"]["extrusions"]) == n
    assert len(read(target / "changes.json")["inline"]["circles"]) == len(circles)
    changes = read(target / "changes.json")
    assert len(changes["inline"]["fillets"]) == len(changes["motion"]) == 1
    assert len(changes["inline"]["sketches"]) == 1
    result = finish(target, "patch", True)
    assert result["verified"] and result["occurrences"] == n and result["bodies"] == n
    (drive,) = read(target / "returned.json")["joints"][0]["values"]
    assert math.isclose(drive["base"], 1.5)
    assert all(
        math.isclose(x, y, abs_tol=1e-9)
        for x, y in zip(drive["limits"], spec["joints"][0]["limits"][0])
    )
    from linked_export import open_design
    from live_sync import Session
    from contextlib import ExitStack

    with ExitStack() as stack:
        opened = open_design(
            dest, target / "source.sc", Session(stack), print, lambda: False
        )
    assert (
        opened["unsaved"]
        and not opened["refs"]
        and opened["history"] == result["timeline"]
    )
    assert digest(source) == checksum
    print("Verified", n, "edited extrusions", result["timeline"], "timeline entries")


if __name__ == "__main__":
    with locked(), fusion(require_cloud=False, allow_start=True):
        exercise()
