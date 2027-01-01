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


def planar_geometry(sketch):
    """Encode SC endpoints by curve position, including shared point references."""
    result = []
    fields = {"line": "ab", "circle": "c", "arc": "abc"}
    for c in sketch["curves"]:
        kind = c["type"]
        check(kind in fields, "平面の線分、円、円弧のみ対応しています。")
        row = dict(kind=kind, construction=bool(c.get("construction")))
        for field in fields[kind]:
            point = sketch["points"][c[field]]["pos"]
            check(
                len(point) == 2
                and all(math.isfinite(v) and abs(v) < 1e7 for v in point),
                "スケッチ点の座標を確認してください。",
            )
            row[field] = point
        if kind == "circle":
            check(0 < c["r"] < 1e7, "円の半径を確認してください。")
            row["radius"] = c["r"]
        result.append(row)
    return result


def sketch_edits(recipe, old, new):
    """Permit coordinate changes only. Preserve curve identity, topology and constraints."""
    from copy import deepcopy
    from collections import Counter

    bindings = [r for r in recipe.get("bindings", []) if r["kind"] == "sketch"]
    expected = Counter(r["index"] for r in bindings)
    result = {}
    for row in bindings:
        i, fid = row["index"], row["id"]
        x, y = old[fid], new[fid]
        if x == y:
            continue
        check(
            x["type"] == "sketch" and x.get("component", 0) == row["component"],
            "スケッチの所属が異なります。",
        )
        a, b = x["sketch"], y["sketch"]
        base, target = planar_geometry(a), planar_geometry(b)
        check(
            all(
                not c.get("fixed") or base[n] == target[n]
                for n, c in enumerate(a["curves"])
            ),
            "投影または固定された曲線は変更できません。",
        )
        check(len(base) == len(target), "曲線の追加・削除は反映できません。")
        test = deepcopy(a)
        used = {c[k] for c in a["curves"] for k in ("a", "b", "c") if k in c}
        for n, (left, right) in enumerate(
            zip(test["points"], b["points"], strict=True)
        ):
            if n in used and not left.get("fixed"):
                left["pos"] = right["pos"]
        for left, right in zip(test["curves"], b["curves"], strict=True):
            if left["type"] == "circle":
                left["r"] = right.get("r")
        check(
            test == b and base != target and dict(x, sketch=b) == y,
            "曲線の追加・削除や拘束・基準平面の変更は反映できません。",
        )
        change = dict(index=i, base=base, target=target, component=row["component"])
        if i in result:
            other = result[i]
            check(
                other["target"] == target and other["base"] == base,
                "共有スケッチの全配置で形状をそろえてください。",
            )
        else:
            result[i] = change
        expected[i] -= 1
        x["sketch"] = b
    check(
        all(expected[i] == 0 for i in result),
        "共有スケッチの全配置で形状をそろえてください。",
    )
    return list(result.values())


def restore_line_constraints(model, recipe, frames):
    """Add only dimensions attached to an identified line in an independent sketch."""
    from native import near

    features = {x["id"]: x for x in model["features"]}
    used = {p["name"] for p in model.get("params", [])}
    changed = False
    for item in recipe["bindings"]:
        if not item.get("geometryOnly"):
            continue
        sketch = features[item["id"]]["sketch"]
        curves = frames.get(str(item["index"]), {}).get("geometry", [])
        if not curves or sketch.get("constraints"):
            continue

        def append_constraint(kind, **fields):
            counter = sketch["counters"]
            counter["k"] = counter.get("k", 0) + 1
            sketch["constraints"].append(
                dict(id="k" + str(counter["k"]), type=kind, **fields)
            )

        for line, (source, c) in enumerate(zip(curves, sketch["curves"], strict=True)):
            if c["type"] != "line":
                continue
            direction = source.get("direction")
            dim = source.get("lineDimension")
            if c.get("fixed") or not (direction or dim):
                continue
            a, b = [sketch["points"][c[k]]["pos"] for k in ("a", "b")]
            check(
                near(a, source["startSketchPoint"][:2])
                and near(b, source["endSketchPoint"][:2]),
                "線分の端点が異なります。",
            )
            axis = 1 if direction == "horizontal" else 0
            if direction in ("vertical", "horizontal") and near(a[axis], b[axis]):
                append_constraint(direction, l=line)
                changed = True
            if (
                not dim
                or not near(math.dist(a, b), dim["value"])
                or not 0 < dim["value"] < 1e5
            ):
                continue
            if dim["orientation"] and direction != {1: "horizontal", 2: "vertical"}.get(
                dim["orientation"]
            ):
                continue
            param = "Fusion_Length_" + str(item["id"]) + "_" + str(line + 1)
            if param in used:
                continue
            used.add(param)
            model.setdefault("params", []).append(
                dict(name=param, model=True, expr=str(dim["value"]), unit="mm")
            )
            append_constraint("length", l=line, param=param, value=dim["value"])
            item.setdefault("lengths", []).append(param)
            changed = True
    return changed


def consume_lengths(recipe, before, after):
    from assembly_timeline import number
    from native import near

    left, right = [{x["id"]: x for x in d["features"]} for d in (before, after)]
    initial, final = [
        {p["name"]: p for p in d.get("params", [])} for d in (before, after)
    ]
    for item in recipe.get("bindings", []):
        if not item.get("lengths"):
            continue
        a, b = [table[item["id"]]["sketch"] for table in (left, right)]
        lines = b["curves"]
        for param in item["lengths"]:
            (old,) = [c for c in a["constraints"] if c.get("param") == param]
            (new,) = [c for c in b["constraints"] if c.get("param") == param]
            value = new["value"]
            line = lines[old["l"]]
            check(
                line["type"] == "line"
                and old["type"] == "length"
                and dict(old, value=value) == new
                and 0 < value < 1e5
                and near(
                    math.dist(*(b["points"][line[k]]["pos"] for k in ("a", "b"))), value
                )
                and initial[param].get("model")
                and near(number(final[param]["expr"], "mm")[0], value),
                "スケッチの長さ寸法、端点または単位が一致しません。",
            )
            old["value"] = value
            initial[param]["expr"] = final[param]["expr"]


def protect_sketch_links(model, recipe, frames):
    """Keep projected curves and explicitly fixed points stationary in SC."""
    from native import near

    features = {x["id"]: x for x in model["features"]}
    fields = {"startSketchPoint": "a", "endSketchPoint": "b", "centerSketchPoint": "c"}
    kinds = {"SketchLine": "line", "SketchArc": "arc", "SketchCircle": "circle"}
    changed = False
    for item in recipe["bindings"]:
        if item["kind"] != "sketch":
            continue
        curves = frames.get(str(item["index"]), {}).get("geometry", [])
        if not any(
            c.get("lockedPoints") or c.get("fixed") or c.get("projected")
            for c in curves
        ):
            continue
        sketch = features[item["id"]]["sketch"]
        protected = []
        points = set()
        for source, target in zip(curves, sketch["curves"], strict=True):
            check(
                kinds.get(source["type"]) == target["type"],
                "曲線の対応を確認できません。",
            )
            if source.get("projected") or source.get("fixed"):
                protected.append(target["id"])
                if not target.get("fixed"):
                    target["fixed"] = True
                    changed = True
            for name in source.get("lockedPoints", []):
                if fields[name] not in target:
                    continue
                idx = target[fields[name]]
                point = sketch["points"][idx]
                check(
                    near(source[name][:2], point["pos"]), "固定点の参照元が異なります。"
                )
                points.add(idx)
                if not point.get("fixed"):
                    point["fixed"] = True
                    changed = True
        if protected:
            item["fixedCurves"] = protected
        if points:
            item["fixedPoints"] = sorted(points)
    return restore_line_constraints(model, recipe, frames) or changed
