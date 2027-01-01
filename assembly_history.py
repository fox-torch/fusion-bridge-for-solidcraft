"""Component lifetimes, construction geometry and cross-component operands."""

from collections import defaultdict
import math
import hashlib
import subprocess
import numpy as np

from assembly import document
from operation_frames import asset
from solid import INSPECT, check, run, measures


def bridge_operands(frames, operations):
    """A rolled-back participant may report the assembly as its parent.
    Only use a unique sketch owner between two consecutive states of one body.
    The entire group's output must still pass the assembly geometry comparison.
    """
    result = dict(frames)
    for key, row in frames.items():
        i = int(key)
        if (
            row["type"] != "ExtrudeFeature"
            or row.get("distance")
            or i >= len(operations)
        ):
            continue
        op = operations[i]
        if (
            op.get("health") != 4
            or op.get("suppressed")
            or row.get("twoSides")
            or row.get("taper")
        ):
            continue
        sketch = frames.get(str(row.get("sketchIndex")), {})
        left, right = frames.get(str(i - 1), {}), frames.get(str(i + 1), {})
        cid = sketch.get("component")
        if (
            not cid
            or not sketch.get("owners")
            or left.get("component") != cid
            or right.get("component") != cid
        ):
            continue
        if left.get("sketchIndex") != row.get("sketchIndex") or not row.get("loops"):
            continue
        source = [s for s in left.get("steps", []) if s["slot"] == 0]
        target = [s for s in right.get("steps", []) if s["slot"] == 1]
        if (
            len(source) != 1
            or len(target) != 1
            or source[0]["bodies"] != target[0]["bodies"]
            or len(source[0]["bodies"]) != 1
        ):
            continue
        v0, v1 = source[0]["volumes"][0], target[0]["volumes"][0]
        if not v0 or not v1 or math.isclose(v0, v1, abs_tol=1e-4):
            continue
        distances = {
            round(d["value"], 10)
            for d in op.get("dimensions", [])
            if d.get("role") == "AlongDistance"
            and d.get("unit") == "mm"
            and d.get("value") is not None
        }
        if len(distances) != 1:
            continue
        distance = distances.pop()
        if not distance or any(
            d.get("value") for d in op["dimensions"] if d.get("role") == "TaperAngle"
        ):
            continue
        result[key] = dict(
            row,
            component=cid,
            owners=sketch["owners"],
            root=False,
            operation=int(v1 < v0),
            distance=distance,
            bodies=source[0]["bodies"],
            recoveredParticipant=True,
        )
    return result


def plane_command(frame, name):
    p = np.array(frame["plane"]).reshape(4, 4)
    check(
        np.isfinite(p).all()
        and np.allclose(np.eye(3), p[:3, :3].T @ p[:3, :3])
        and np.linalg.det(p[:3, :3]) > 0,
        "平面の基底が無効です。",
    )
    offset = 10 * (frame.get("offset") or 0)
    base = dict(
        origin=(10 * p[:3, 3] - offset * p[:3, 2]).tolist(),
        x_dir=p[:3, 0].tolist(),
        y_dir=p[:3, 1].tolist(),
    )
    return "construct.plane.offset", dict(name=name, base=base, offset=offset)


def restore_auxiliary(
    src, frames, groups, data, recipe, work, baseline, progress, observe
):
    """Restore construction planes and the lifetime of bodies removed before the final pose."""
    from assembly_series import commands
    from assembly_timeline import verify_bodies, pack, number, transform
    from native import near

    retired = defaultdict(list)
    for key, r in frames.items():
        if (
            r.get("atMarker")
            and not r.get("owners")
            and not r.get("root")
            and r.get("component")
        ):
            retired[r["component"]].append((int(key), r))
    jobs = []
    for cid, group in groups:
        for i, row in group:
            if row["type"] == "ConstructionPlane" and row.get("plane"):
                jobs.append((cid, [(i, row)]))
    for group in retired.values():
        group.sort(key=lambda x: x[0])
        if all(
            len(r["atMarker"]) == 1 and r["atMarker"] == group[0][1]["atMarker"]
            for _, r in group
        ):
            jobs.append((0, group))
    for n, (cid, group) in enumerate(jobs):
        observe()
        i, first = group[0]
        plane = first["type"] == "ConstructionPlane"
        label = f"Fusion {i + 1} @ {cid}"
        title = "作業平面" if plane else "削除前の加工"
        progress(f"{title}を組立内で再計算中（{n + 1} / {len(jobs)}）")
        try:
            initial = document(src)
            path = src
            omitted = set()
            if plane:
                steps = [plane_command(first, label)]
                expect = [(i, label, "construction_plane")]
            else:
                body = f"Fusion history {i + 1}"
                seed, steps, expect = commands(group, cid, body, np.eye(4))
                check(
                    len(expect) == len(group) and seed, "加工開始の形状がありません。"
                )
                raw = asset(data, seed["file"]).read_bytes()
                blob = "blobs/" + hashlib.sha256(raw).hexdigest() + ".step"
                fid = initial["next_id"]
                initial["next_id"] += 1
                initial["features"].append(
                    dict(
                        type="import",
                        step="",
                        file=seed["file"],
                        step_blob=blob,
                        id=fid,
                        body_names=[body],
                        name=label + " input",
                        suppressed=False,
                    )
                )
                path = work / f"start-{n}.sc"
                pack(src, path, initial, {blob: raw})
                checked = []
                volumes = {}
                for cmd, args in steps:
                    checked.append((cmd, args))
                    if cmd.startswith("solid."):
                        (idx,) = [
                            idx for idx, title, _ in expect if title == args["name"]
                        ]
                        (post,) = [
                            s for s in dict(group)[idx]["steps"] if s["slot"] == 0
                        ]
                        (volume,) = post["volumes"]
                        if volume:
                            volumes[len(checked) + 1] = volume
                            checked.append(("inspect.measure", dict(bodies=[body])))
                steps = checked + [
                    ("solid.remove", dict(name=label + " remove", bodies=[body]))
                ]
                omitted.add(fid)
            dst = work / f"aux-{n}.sc"
            result = run(
                [
                    ("component.activate", dict(component=cid)),
                    *steps,
                    ("component.activate", dict(component=0)),
                    *INSPECT,
                ],
                path,
                dst,
                on_wait=observe,
            )
            if not plane:
                for k, expected in volumes.items():
                    (actual,) = result[k]["bodies"]
                    check(
                        actual["name"] == body
                        and actual["closed"]
                        and math.isclose(
                            actual["volume_mm3"], expected, rel_tol=1e-5, abs_tol=0.001
                        ),
                        "削除前の形状に差があります。",
                    )
            out = document(dst)
            check(
                all(
                    initial.get(k) == out.get(k)
                    for k in ("components", "occurrences", "params", "assembly")
                ),
                "組立構成が変わりました。",
            )
            prior = {v["id"] for v in initial["features"]}
            extra = [v for v in out["features"] if v["id"] not in prior]
            bindings = []
            for index, name, kind in expect:
                (item,) = [
                    v
                    for v in extra
                    if v["type"] == kind
                    and v["name"] == name
                    and v.get("component", 0) == cid
                ]
                row = dict(group)[index]
                if kind == "construction_plane":
                    check(
                        near(
                            number(item["plane"]["distance"], "mm")[0],
                            steps[0][1]["offset"],
                        ),
                        "平面位置が異なります。",
                    )
                elif kind == "move":
                    check(
                        near(transform(item).ravel(), row["transform"]),
                        "移動量が異なります。",
                    )
                elif kind == "extrude":
                    check(
                        near(
                            number(item["extent"]["distance"], "mm")[0],
                            10 * row["distance"],
                        ),
                        "押し出し量が異なります。",
                    )
                bindings.append(
                    dict(
                        index=index,
                        kind=kind,
                        component=cid,
                        id=item["id"],
                        historical=not plane,
                    )
                )
            verify_bodies(baseline, measures(dst, on_wait=observe))
            recipe["bindings"].extend(bindings)
            omitted.update(x["id"] for x in extra)
            recipe.setdefault("auxiliary", []).extend(sorted(omitted))
            src = dst
        except (
            ValueError,
            KeyError,
            IndexError,
            TypeError,
            RuntimeError,
            subprocess.SubprocessError,
        ):
            observe()
    return src


def linked_parameters(recipe, frames):
    """Retain source values for extra dimensions on a pinned parent only."""
    for row in recipe["bindings"]:
        f = frames.get(str(row["index"]), {})
        args = {key: row[key] for key in ("id", "component", "index")}
        if row["kind"] == "construction_plane" and f.get("offset") is not None:
            recipe.setdefault("planes", []).append(dict(args, base=10 * f["offset"]))
        elif (
            row.get("historical")
            and row["kind"] == "extrude"
            and f.get("distance")
            and f.get("operation") is not None
        ):
            recipe.setdefault("extrusions", []).append(
                dict(
                    args,
                    base=10 * f["distance"],
                    historical=True,
                    operation=f["operation"],
                    owners=[],
                )
            )
