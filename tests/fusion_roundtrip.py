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
                grounded=False,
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
    commands = []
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
    result = finish(target, "patch", True)
    assert result["verified"] and result["occurrences"] == n and result["bodies"] == n
    assert digest(source) == checksum
    print("Verified", n, "edited extrusions", result["timeline"], "timeline entries")


if __name__ == "__main__":
    with locked(), fusion(require_cloud=False, allow_start=True):
        exercise()
