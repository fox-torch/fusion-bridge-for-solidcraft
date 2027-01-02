"""Replay a chain on the owning component in the complete SolidCraft assembly."""

from collections import Counter
import hashlib
import re
import subprocess

import numpy as np

from assembly import document, mat
from operation_frames import asset, sketch_commands, move_args, can_replay
from solid import INSPECT, check, measures, run


def commands(group, cid, body, pose, *, witnesses=False):
    """Resolve profile operands from Fusion's outer loop, not sketch/face order."""
    recorded = dict(group)
    sketches = {}
    result = []
    bindings = []
    initial = None

    def world(pt):
        return (pose @ [*pt, 1])[:3].tolist()

    for i, ft in group:
        typ = ft["type"]
        if typ not in ("ExtrudeFeature", "FilletFeature", "MoveFeature"):
            continue
        steps = {r["slot"]: r for r in ft.get("steps", [])}
        check(len(ft.get("bodies", [])) == 1, "加工後のボディが複数あります。")
        name = f"Fusion {i + 1} @ {cid}"
        new = typ == "ExtrudeFeature" and ft.get("operation") == 3
        if not bindings and not new:
            initial = steps[1]
            check(len(initial["bodies"]) == 1, "加工前のボディを特定できません。")
        if typ == "MoveFeature":
            check(can_replay(ft), "移動の対象を確認できません。")
            args = move_args(ft["transform"])
            args["translate"] = (pose[:3, :3] @ args["translate"]).tolist()
            if "axis" in args:
                args["axis"] = (pose[:3, :3] @ args["axis"]).tolist()
            result.append(
                (
                    "solid.move",
                    dict(name=name, bodies=[body], **args),
                )
            )
            bindings.append((i, name, "move"))
            continue
        if typ == "FilletFeature":
            for slot, edge_set in enumerate(ft.get("edgeGroups") or [ft]):
                check(
                    edge_set.get("edges") and edge_set.get("radius"),
                    "丸めるエッジがありません。",
                )
                title = f"{name} / {slot + 1}" if ft.get("edgeGroups") else name
                result.append(
                    (
                        "solid.fillet",
                        dict(
                            name=title,
                            body=body,
                            radius=edge_set["radius"],
                            tangent_chain=edge_set["tangent"],
                            edges=[world(pt) for pt in edge_set["edges"]],
                        ),
                    )
                )
                bindings.append((i, title, "fillet"))
            continue
        check(
            not ft.get("taper")
            and not ft.get("twoSides")
            and ft.get("distance")
            and (not new or not bindings),
            "押し出し範囲を確認できません。",
        )
        op = {0: "join", 1: "cut", 2: "intersect", 3: "new_body"}[ft["operation"]]
        args = dict(operation=op, distance=ft["distance"] * 10, name=name)
        if new:
            args.update(body_name=body)
        else:
            args.update(targets=[body])
        if ft.get("face"):
            args.update(face=world(ft["face"]), face_body=body)
        else:
            sk = ft["sketchIndex"]
            sketch = recorded[sk]
            if sk not in sketches:
                title = f"Fusion {sk + 1} @ {cid}"
                steps = list(sketch_commands(sketch, title))
                steps[0][1]["frame"] = "component"
                result.extend(steps)
                bindings.append((sk, title, "sketch"))
                kinds = Counter()
                curves = []
                for item in sketch["geometry"]:
                    prefix = {"SketchLine": "l", "SketchCircle": "c", "SketchArc": "a"}[
                        item["type"]
                    ]
                    kinds[prefix] += 1
                    curves.append(prefix + str(kinds[prefix]))
                sketches[sk] = title, curves
            title, curves = sketches[sk]
            args.update(sketch=title)
            loops = ft.get("loops", [])
            picks = ft.get("regionPoints")
            ambiguous = any(len(set(loop)) < len(loop) for loop in loops) or len(
                {tuple(sorted(loop)) for loop in loops}
            ) != len(loops)
            if picks and (witnesses or not loops or ambiguous):
                check(
                    len(picks) == len({tuple(x) for x in picks})
                    and (not loops or len(picks) == len(loops)),
                    "領域の数を確認できません。",
                )
                args["profiles"] = [dict(point=point) for point in picks]
            elif loops:
                check(not ambiguous, "重複する輪郭の内点を特定できません。")
                args["profiles"] = [
                    dict(curves=list(dict.fromkeys(curves[k] for k in loop)))
                    for loop in ft["loops"]
                ]
            else:
                check(ft.get("profileCount") == 1, "輪郭を特定できません。")
        result.append(("solid.extrude", args))
        bindings.append((i, name, "extrude"))
    check(bindings, "再現する加工がありません。")
    return initial, result, bindings


def retry_groups(batch, error):
    """Use a failing CLI step only to schedule retries. Never infer a binding
    or discard a definition from error text. Both groups are solved again.
    """
    keys = list(dict.fromkeys(tuple(plan[1]) for plan in batch))
    if len(keys) < 2:
        return None
    match = re.search(r"error: step (\d+) \(", str(error))
    if match:
        position = int(match[1])
        for plan in batch:
            count = 1 + len(
                plan[5]
            )  # activate the component, then execute its operations
            if 0 < position < count:
                return {tuple(plan[1])}
            position -= count
    return set(keys[: len(keys) // 2])


def extend(src, data, recipe, work, baseline, progress, observe):
    from assembly_timeline import source_groups, verify_bodies, pack, number, transform
    from native import poses, near
    from link import read

    model = document(src)
    positions = poses(model, False)
    by_parent = {}
    for occ in model["occurrences"]:
        by_parent.setdefault(occ["parent"], []).append(occ)
    paths = {}

    def visit(parent, prefix):
        for item in by_parent.get(parent, []):
            path = prefix + item["name"]
            paths[path] = item["component"]
            visit(item["component"], path + "+")

    visit(0, "")
    from assembly_history import bridge_operands, restore_auxiliary

    frames = bridge_operands(
        read(asset(data, "frames.json")), data.get("operations", [])
    )
    groups = list(source_groups(frames, paths))
    counts = Counter(c for c, _ in groups)
    plans = []
    bad = []
    # A definition may be placed hundreds of times. Validate its command
    # sequence once without creating a file. Never install this dry run into
    # the model: replay and measure every occurrence in the full assembly.
    strategies = {}

    def strategy(group):
        for witnesses in (False, True):
            try:
                seed, dry, _ = commands(
                    group, 0, "Body", np.eye(4), witnesses=witnesses
                )
                if seed:
                    return False
                for _, params in dry:
                    params.pop("frame", None)
                run(dry + INSPECT, on_wait=observe)
                return witnesses
            except (ValueError, RuntimeError, subprocess.SubprocessError):
                observe()
        return None

    for cid, group in groups:
        active = [(i, r) for i, r in group if r["type"].endswith("Feature")]
        if (
            not active
            or all(r["type"] == "MoveFeature" for i, r in active)
            or counts[cid] != 1
            or any(
                r["type"] not in ("ExtrudeFeature", "FilletFeature", "MoveFeature")
                for i, r in active
            )
        ):
            continue
        old = [x for x in model["features"] if x.get("component", 0) == cid]
        if (
            not old
            or any(x["type"] != "move" for x in old[1:])
            or old[0]["type"] != "import"
            or len(old[0]["body_names"]) != 1
        ):
            continue
        targets = [k for k in paths if paths[k] == cid]
        pose = mat(positions[targets[0]]) if targets else np.eye(4)
        body = old[0]["body_names"][0]
        try:
            witnesses = False
            if any(row.get("document") for _, row in group):
                key = tuple(i for i, _ in group)
                if key not in strategies:
                    progress(
                        f"参照部品の加工条件を確認中（{len(strategies) + 1} 部品目）"
                    )
                    strategies[key] = strategy(group)
                witnesses = strategies[key]
                if witnesses is None:
                    bad.append(cid)
                    continue
            seed, steps, expected = commands(
                group, cid, body, pose, witnesses=witnesses
            )
            plans.append((cid, dict(group), targets, body, seed, steps, expected))
        except (KeyError, IndexError, ValueError, RuntimeError, TypeError):
            bad.append(cid)

    import itertools

    serial = itertools.count()

    def attempt(path, batch):
        observe()
        model = document(path)
        blobs = {}
        todo = []
        added = []
        for cid, group, targets, body, seed, steps, expected in batch:
            old, *tail = [x for x in model["features"] if x.get("component", 0) == cid]
            for x in tail:
                model["features"].remove(x)
            if seed:
                raw = asset(data, seed["file"]).read_bytes()
                blob = "blobs/" + hashlib.sha256(raw).hexdigest() + ".step"
                blobs[blob] = raw
                old.update(file=seed["file"], step_blob=blob, step="")
            else:
                model["features"].remove(old)
            todo.append(("component.activate", dict(component=cid)))
            todo.extend(steps)
        tmp = work / "chain.sc"
        tmp.unlink(missing_ok=True)
        pack(path, tmp, model, blobs)
        dest = work / ("assembled-" + str(next(serial)) + ".sc")
        run(
            todo + [("component.activate", dict(component=0))] + INSPECT,
            tmp,
            dest,
            on_wait=observe,
        )
        out = document(dest)
        check(
            all(
                model.get(k) == out.get(k)
                for k in ("components", "occurrences", "assembly", "params")
            ),
            "組立・拘束が変化しました。",
        )
        for cid, group, targets, body, seed, steps, expected in batch:
            slots = Counter()
            for i, name, kind in expected:
                (row,) = [
                    x
                    for x in out["features"]
                    if x.get("component", 0) == cid
                    and x["name"] == name
                    and x["type"] == kind
                ]
                record = dict(index=i, id=row["id"], component=cid)
                added.append(("bindings", dict(record, kind=kind)))
                if kind == "sketch":
                    continue
                record.update(owners=targets, body=body)
                if kind == "move":
                    base = group[i]["transform"]
                    check(
                        near(transform(row).ravel(), base),
                        "移動の座標系が一致しません。",
                    )
                    added.append(
                        (
                            "moves",
                            dict(
                                record,
                                base=base,
                                order=sum(
                                    1
                                    for k, x in group.items()
                                    if k < i and x["type"] == "MoveFeature"
                                ),
                            ),
                        )
                    )
                elif kind == "extrude":
                    val = number(row["extent"]["distance"], "mm")[0]
                    check(
                        near(val, group[i]["distance"] * 10),
                        "押し出しの距離が一致しません。",
                    )
                    added.append(
                        (
                            "extrusions",
                            dict(record, base=val, operation=group[i]["operation"]),
                        )
                    )
                else:
                    val = number(row["radius"], "mm")[0]
                    sets = group[i].get("edgeGroups") or [group[i]]
                    slot = slots[i]
                    slots[i] += 1
                    if len(sets) > 1:
                        record.update(edgeSet=slot, edgeSetCount=len(sets))
                    check(
                        near(val, sets[slot]["radius"]),
                        "フィレット半径が一致しません。",
                    )
                    added.append(("fillets", dict(record, base=val)))
        measured = measures(dest, on_wait=observe)
        try:
            verify_bodies(baseline, measured)
        except ValueError:
            # Identify all diverging placements in a single pass. A retry must
            # start from the last accepted assembly, never the divergent one.
            before = {x["name"]: x for x in baseline}
            after = {x["name"]: x for x in measured}
            if (
                len(before) != len(baseline)
                or len(after) != len(measured)
                or before.keys() != after.keys()
            ):
                raise
            rejected = set()
            for cid, group, targets, body, *_ in batch:
                if body not in before:
                    raise
                try:
                    verify_bodies([before[body]], [after[body]])
                except ValueError:
                    rejected.add(tuple(group))
            if not rejected:
                raise
            bad.extend(plan[0] for plan in batch if tuple(plan[1]) in rejected)
            return solve(
                path, [plan for plan in batch if tuple(plan[1]) not in rejected]
            )
        # A previously confirmed move-only suffix may now be part of a
        # longer chain. Retire it only after the entire assembly has solved.
        replaced = {cid for cid, *_ in batch}
        for key in ("moves", "bindings"):
            recipe[key] = [r for r in recipe[key] if r["component"] not in replaced]
        for key, row in added:
            recipe.setdefault(key, []).append(row)
        return dest

    def solve(path, batch):
        if not batch:
            return path
        progress(f"組立内で加工のつながりを検証中（{len(batch)} 部品）")
        try:
            return attempt(path, batch)
        except (RuntimeError, ValueError, subprocess.SubprocessError) as error:
            observe()
            first = retry_groups(batch, error)
            if not first:
                bad.extend(plan[0] for plan in batch)
                return path
            return solve(
                solve(path, [plan for plan in batch if tuple(plan[1]) in first]),
                [plan for plan in batch if tuple(plan[1]) not in first],
            )

    result = solve(src, plans)
    result = restore_sketches(result, groups, recipe, work, baseline, progress, observe)
    result = restore_auxiliary(
        result, frames, groups, data, recipe, work, baseline, progress, observe
    )
    if bad:
        recipe["deferredComponents"] = sorted(set(bad))
    return result


def restore_sketches(src, groups, recipe, work, baseline, progress, observe):
    """Retain planar curves on their actual component even without a solved solid."""
    from native import near
    from assembly_timeline import verify_bodies

    bound = {(x["component"], x["index"]) for x in recipe["bindings"]}
    jobs = []
    for cid, group in groups:
        for i, sk in group:
            if (
                sk["type"] != "Sketch"
                or (cid, i) in bound
                or not sk.get("geometry")
                or sk.get("geometryError")
            ):
                continue
            name = f"Fusion {i + 1} @ {cid} (sketch)"
            try:
                batch = list(sketch_commands(sk, name))
                if cid:
                    batch[0][1]["frame"] = "component"
                jobs.append((cid, i, name, batch))
            except (ValueError, IndexError, KeyError, TypeError):
                continue
    if not jobs:
        return src
    progress(f"組立内にスケッチの曲線を復元中（{len(jobs)} 件）")
    import itertools

    serial = itertools.count()

    def solve(src, jobs):
        observe()
        commands = []
        for cid, i, name, batch in jobs:
            commands.append(("component.activate", dict(component=cid)))
            commands.extend(batch)
        dest = work / f"sketches-{next(serial)}.sc"
        try:
            run(
                commands + [("component.activate", dict(component=0))] + INSPECT,
                src,
                dest,
                on_wait=observe,
            )
            old, out = document(src), document(dest)
            check(
                all(
                    old.get(k) == out.get(k)
                    for k in ("components", "occurrences", "assembly", "params")
                )
                and out["features"][: len(old["features"])] == old["features"],
                "既存の加工が変化しました。",
            )
            extra = out["features"][len(old["features"]) :]
            check(len(extra) == len(jobs), "スケッチ件数を確認できません。")
            confirmed = []
            for cid, i, name, batch in jobs:
                (row,) = [
                    x
                    for x in extra
                    if x["type"] == "sketch"
                    and x["name"] == name
                    and x.get("component", 0) == cid
                ]
                plane = row["plane"]["plane"]
                check(
                    all(near(plane[k], v) for k, v in batch[0][1]["plane"].items())
                    and len(row["sketch"]["curves"])
                    == sum(
                        cmd
                        in (
                            "sketch.line",
                            "sketch.circle.center",
                            "sketch.arc.three_point",
                        )
                        for cmd, _ in batch
                    ),
                    "スケッチの平面・曲線数が異なります。",
                )
                confirmed.append(
                    dict(
                        kind="sketch",
                        index=i,
                        component=cid,
                        id=row["id"],
                        geometryOnly=True,
                    )
                )
            verify_bodies(baseline, measures(dest, on_wait=observe))
        except (RuntimeError, ValueError, KeyError, subprocess.SubprocessError):
            observe()
            if len(jobs) == 1:
                return src
            m = len(jobs) // 2
            return solve(solve(src, jobs[:m]), jobs[m:])
        recipe["bindings"].extend(confirmed)
        return dest

    return solve(src, jobs)
