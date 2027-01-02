"""Restore supported Fusion sketch relations using the ordered source operands."""

import math

from solid import check


def relation(sk, kind, refs):
    curves = sk["curves"]

    def operand(ref, kinds=()):
        if ref is None:
            return None
        index, slot = ref
        if type(index) is not int or not 0 <= index < len(curves):
            return None
        curve = curves[index]
        if kinds:
            return index if not slot and curve["type"] in kinds else None
        return curve.get(slot) if slot in ("a", "b", "c") else None

    line = ("line",)
    round_curve = ("arc", "circle")
    any_curve = line + round_curve
    if kind in ("Vertical", "Horizontal") and len(refs) == 1:
        index = operand(refs[0], line)
        if index is not None and not curves[index].get("fixed"):
            return dict(type=kind.lower(), l=index)
    if kind == "Symmetry" and len(refs) == 3:
        left, right, mirror = refs
        axis = operand(mirror, line)
        if axis is None:
            return
        a, b = operand(left, line), operand(right, line)
        if None not in (a, b) and len({a, b, axis}) == 3:
            return dict(type="symmetric_lines", a=a, b=b, l=axis)
        p, q = operand(left), operand(right)
        if None not in (p, q) and p != q:
            return dict(type="symmetric", p=p, q=q, l=axis)
        return
    if len(refs) != 2:
        return
    left, right = refs
    p, q = operand(left), operand(right)
    if p is not None:
        if (
            q is not None
            and p != q
            and kind in ("HorizontalPoints", "VerticalPoints", "Coincident")
        ):
            return dict(
                type={
                    "HorizontalPoints": "horizontal_points",
                    "VerticalPoints": "vertical_points",
                    "Coincident": "coincident",
                }[kind],
                p=p,
                q=q,
            )
        target = operand(right, any_curve)
        if target is None or p in [curves[target].get(k) for k in ("a", "b")]:
            return
        if kind == "Coincident":
            return dict(type="point_on_curve", p=p, c=target)
        if kind == "MidPoint" and curves[target]["type"] == "line":
            return dict(type="midpoint", p=p, l=target)
        return
    types = {
        "Parallel": line,
        "Perpendicular": line,
        "Collinear": line,
        "Equal": any_curve,
        "Concentric": round_curve,
        "Tangent": any_curve,
    }.get(kind)
    if not types:
        return
    a, b = operand(left, types), operand(right, types)
    if (
        a is None
        or b is None
        or a == b
        or curves[a].get("fixed")
        and curves[b].get("fixed")
    ):
        return
    if kind == "Equal" and (curves[a]["type"] == "line") != (
        curves[b]["type"] == "line"
    ):
        return
    if kind == "Concentric" and curves[a]["c"] == curves[b]["c"]:
        return
    if kind == "Perpendicular" and (curves[a].get("fixed") or curves[b].get("fixed")):
        free = b if curves[a].get("fixed") else a
        if any(
            c.get("l") == free and c["type"] in ("vertical", "horizontal")
            for c in sk["constraints"]
        ):
            return
    return dict(type=kind.lower(), a=a, b=b)


def check_order(sk, frame):
    geometry = frame["geometry"]
    for ref, curve in zip(geometry, sk["curves"], strict=True):
        check(
            ref["type"].lower() == "sketch" + curve["type"], "拘束先の曲線が違います。"
        )
        for k, field in (
            ("a", "startSketchPoint"),
            ("b", "endSketchPoint"),
            ("c", "centerSketchPoint"),
        ):
            if k in curve:
                check(
                    math.dist(sk["points"][curve[k]]["pos"], ref[field][:2]) < 1e-5,
                    "拘束先の点が違います。",
                )


def restore_relations(model, recipe, frames):
    features = {x["id"]: x for x in model["features"]}
    total = 0
    for row in recipe["bindings"]:
        if row["kind"] != "sketch":
            continue
        frame = frames.get(str(row["index"]), {})
        if not frame.get("relations"):
            continue
        sk = features[row["id"]]["sketch"]
        try:
            check_order(sk, frame)
        except (TypeError, KeyError, ValueError, IndexError):
            continue
        seen = [{k: v for k, v in c.items() if k != "id"} for c in sk["constraints"]]
        for r in frame["relations"]:
            c = relation(sk, r["kind"], r["refs"])
            if not c or c in seen or ("a" in c and dict(c, a=c["b"], b=c["a"]) in seen):
                continue
            seen.append(c)
            counters = sk["counters"]
            counters["k"] = counters.get("k", 0) + 1
            sk["constraints"].append(dict(c, id=f"k{counters['k']}"))
            row.setdefault("relations", []).append(r["kind"])
            total += 1
    return total


def solve_relations(path, recipe, frames, work, baseline, progress, observe):
    """Validate additions in the full assembly, isolating unsolvable sketches."""
    from assembly import document
    from assembly_timeline import pack, verify_bodies
    from solid import run, measures, INSPECT
    from copy import deepcopy
    import itertools
    import subprocess

    serial = itertools.count()
    groups = sorted(
        {
            r["index"]
            for r in recipe["bindings"]
            if r["kind"] == "sketch"
            and frames.get(str(r["index"]), {}).get("relations")
        }
    )
    if not groups:
        return path
    progress(f"組立全体でスケッチ拘束を検証中（{len(groups)} スケッチ）")

    def attempt(src, indices):
        observe()
        rows = deepcopy([x for x in recipe["bindings"] if x["index"] in indices])
        model = document(src)
        if not restore_relations(model, dict(bindings=rows), frames):
            return src
        n = next(serial)
        stage = work / f"relations-{n}.sc"
        dest = work / f"solved-{n}.sc"
        pack(src, stage, model, {})
        try:
            run(INSPECT, stage, dest, on_wait=observe)
            solved = document(dest)
            by_id = {x["id"]: x for x in solved["features"]}
            for r in rows:
                if r.get("relations"):
                    sk = by_id[r["id"]]["sketch"]
                    check_order(sk, frames[str(r["index"])])
                    original = next(x for x in model["features"] if x["id"] == r["id"])
                    check(
                        sk["constraints"] == original["sketch"]["constraints"],
                        "拘束を保持できません。",
                    )
            check(
                all(
                    solved.get(k) == model.get(k)
                    for k in ("assembly", "occurrences", "components", "params")
                ),
                "組立が変わりました。",
            )
            verify_bodies(baseline, measures(dest, on_wait=observe))
        except (ValueError, RuntimeError, subprocess.SubprocessError):
            observe()
            if len(indices) == 1:
                recipe.setdefault("unresolvedConstraints", []).append(indices[0])
                return src
            m = len(indices) // 2
            return attempt(attempt(src, indices[:m]), indices[m:])
        updates = {x["id"]: x for x in rows}
        for item in recipe["bindings"]:
            if item["id"] in updates:
                item.update(updates[item["id"]])
        return dest

    return attempt(path, groups)
