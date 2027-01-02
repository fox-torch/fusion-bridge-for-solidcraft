"""Compile confirmed source operations into the owning components of one SC design."""

from collections import defaultdict, Counter
import copy
import hashlib
import json
import math
import re
import shutil
import zipfile

import numpy as np

from assembly import audit_at, document, match
from link import read, write, new_project
from solid import check, run, INSPECT, measures
from operation_frames import asset, move_args, sketch_commands, can_replay
from native import near


def pack(src, dest, model, blobs):
    with (
        zipfile.ZipFile(src) as old,
        zipfile.ZipFile(
            dest, "x", compression=zipfile.ZIP_DEFLATED, compresslevel=2
        ) as new,
    ):
        meshes = {
            m["mesh_blob"]
            for row in model["features"]
            for m in row.get("meshes", [])
            if "mesh_blob" in m
        }
        for path in old.namelist():
            if (
                path.startswith("blobs/")
                and path.endswith(".mesh")
                and path not in meshes
            ):
                continue
            if path == "container.json" or path.startswith("blobs/"):
                new.writestr(path, old.read(path))
        for name, buf in blobs.items():
            if name not in new.NameToInfo:
                new.writestr(name, buf)
        new.writestr(
            "document.json", json.dumps(model, ensure_ascii=False, allow_nan=False)
        )


def number(text, unit):
    match = re.fullmatch(
        r"\s*([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)\s*(" + unit + r")?\s*",
        str(text),
    )
    check(
        match and math.isfinite(float(match[1])), "単位付きの数値を指定してください。"
    )
    return float(match[1]), match[2]


def transform(feature):
    """SC translation is mm, Fusion's free-move matrix is row-major in cm."""
    m = np.eye(4)
    if feature.get("rotate_axis"):
        n = np.asarray(feature["rotate_axis"], dtype=float)
        check(np.linalg.norm(n) > 1e-10, "回転軸を確認してください。")
        x, y, z = n / np.linalg.norm(n)
        cross = np.array([[0, -z, y], [z, 0, -x], [-y, x, 0]])
        v, unit = number(feature["angle"], "deg|rad")
        angle = v if unit == "rad" else math.radians(v)
        m[:3, :3] += math.sin(angle) * cross + (1 - math.cos(angle)) * (cross @ cross)
    check(
        not feature.get("rotate_origin") and not feature.get("matrix"),
        "原点以外での回転を照合できません。",
    )
    m[:3, 3] = [number(v, "mm")[0] / 10 for v in feature.get("translate", [0, 0, 0])]
    return m


def move_record(i, record, body, cid, fid):
    args = move_args(record["transform"])
    row = dict(
        id=fid,
        name=f"Fusion {i + 1} 移動",
        type="move",
        bodies=[body],
        suppressed=False,
        translate=[f"{v:.15g} mm" for v in args["translate"]],
    )
    if cid:
        row["component"] = cid
    if "axis" in args:
        row.update(rotate_axis=args["axis"], angle=args["angle"])
    return row


def source_groups(frames, paths):
    by_component = defaultdict(list)
    for n, record in frames.items():
        if (
            record.get("error")
            or not record.get("component")
            or record["type"]
            in ("Occurrence", "BaseFeature", "Joint", "Snapshot", "RigidGroup")
        ):
            continue
        by_component[record["component"]].append((int(n), record))
    for group in by_component.values():
        group.sort(key=lambda pair: pair[0])
        if all(r.get("root") for _, r in group):
            yield 0, group
            continue
        owners = {path for _, r in group for path in r.get("owners", [])}
        if not owners or not owners <= paths.keys():
            continue
        for cid in sorted({paths[path] for path in owners}):
            if {k for k, v in paths.items() if v == cid} <= owners:
                yield cid, group


def profile_chain(group, original, ops, work):
    """Only promote a complete, single-profile body with known source dimensions."""
    candidates = [
        (i, r)
        for i, r in group
        if r["type"] == "ExtrudeFeature"
        and r.get("operation") == 3
        and r.get("sketchIndex") is not None
    ]
    if len(candidates) != 1 or original["type"] not in ("box", "import"):
        return
    index, ex = candidates[0]
    sk = ex["sketchIndex"]
    sketch = dict(group).get(sk)
    if not (
        sketch
        and sketch.get("geometry")
        and ex.get("profileCount") == 1
        and not ex.get("twoSides")
        and not ex.get("taper")
        and ex.get("distance")
        and len(ex.get("bodies", [])) == 1
    ):
        return
    if any(
        c["type"] not in ("SketchLine", "SketchCircle", "SketchArc")
        for c in sketch["geometry"]
    ):
        return
    names = original.get("body_names", [])
    if len(names) != 1 or names[0] not in (
        ex["bodies"][0],
        ex["bodies"][0] + f" [{original.get('component', 0)}.0]",
    ):
        return
    body = names[0]
    tail = [
        (i, r)
        for i, r in group
        if i > index and r["type"].endswith("Feature") and r.get("bodies")
    ]
    if any(r["type"] != "MoveFeature" or not can_replay(r) for _, r in tail):
        return
    steps = list(sketch_commands(sketch, f"Fusion {sk + 1} {ops[sk]['name']}"))
    steps.append(
        (
            "solid.extrude",
            dict(
                operation="new_body",
                distance=ex["distance"] * 10,
                body_name=body,
                name=f"Fusion {index + 1} {ops[index]['name']}",
            ),
        )
    )
    for i, r in tail:
        steps.append(
            (
                "solid.move",
                dict(
                    name=f"Fusion {i + 1} {ops[i]['name']}",
                    bodies=[body],
                    **move_args(r["transform"]),
                ),
            )
        )
    # Let the installed SC kernel generate and solve its own topology and sketch IDs.
    result = work / ("profile-" + str(original["id"]) + ".sc")
    run(steps + INSPECT, None, result)
    features = document(result)["features"]
    indices = [sk, index] + [i for i, _ in tail]
    check(len(features) == len(indices), "スケッチからの加工順序が一致しません。")
    return indices, features


def has_timeline(f):
    return (f / "base.f3d").is_file() or (
        (f / "fusion.json").is_file()
        and read(f / "fusion.json").get("linkedTimeline", False)
    )


def compile_model(f, data, work, progress):
    src = f / "baseline.sc"
    model = document(src)
    original = audit_at(f)
    mapping = read(f / "mapping.json")
    occ_ids = match(src, original, mapping.get("wrapper", False))[0]
    components = {v["id"]: v["component"] for v in model["occurrences"]}
    paths = {k: components[v] for k, v in occ_ids.items()}
    frames = read(asset(data, "frames.json"))
    ops = data["operations"]
    check(
        len(ops) >= len(original["history"])
        and all(
            x.get("document") and x["index"] == i
            for i, x in enumerate(ops)
            if i >= len(original["history"])
        )
        and all(
            x["index"] == i and x["type"] == original["history"][i][1].split("::")[-1]
            for i, x in enumerate(ops[: len(original["history"])])
        ),
        "操作の順序が一致しません。",
    )
    current = defaultdict(list)
    for feature in model["features"]:
        if not feature.get("suppressed"):
            current[feature.get("component", 0)].append(feature)
    recipe = dict(bindings=[], moves=[], root=[], extrusions=[])
    rebuild = not has_timeline(f)
    blobs = {}
    replacements = {}
    generated = set()

    def fresh():
        value = model["next_id"]
        model["next_id"] += 1
        return value

    def bind(i, feature):
        recipe["bindings"].append(
            dict(
                index=i,
                id=feature["id"],
                kind=feature["type"],
                component=feature.get("component", 0),
            )
        )

    def replace(old, steps):
        replacements[old["id"]] = steps
        generated.update(row["id"] for row in steps if row is not old)

    groups = list(source_groups(frames, paths))
    owners = Counter(cid for cid, _ in groups)
    for cid, group in groups:
        existing = current[cid]
        if owners[cid] != 1 or not existing:
            continue
        # Use component.activate and the placement-local frame for external
        # definitions, including repeated occurrences. Never promote them in
        # world coordinates in the root-only fast path.
        if any(r.get("document") for _, r in group):
            continue
        if len(existing) == 1 and (not rebuild or not cid):
            old = existing[0]
            try:
                chain = profile_chain(group, old, ops, work)
            except (ValueError, RuntimeError, KeyError):
                # A rejected profile must not discard independent components.
                chain = None
            if chain:
                indices, features = chain
                for i, row in zip(indices, features):
                    row["id"] = old["id"] if row["type"] == "extrude" else fresh()
                    if cid:
                        row["component"] = cid
                    if rebuild:
                        recipe["root"].append(row["id"])
                    bind(i, row)
                features[1]["sketch"] = features[0]["id"]
                if not rebuild:
                    targets = [k for k, v in paths.items() if v == cid]
                    curves = features[0]["sketch"]["curves"]
                    if (
                        len(curves) == 1
                        and curves[0]["type"] == "circle"
                        and not curves[0].get("construction")
                        and not curves[0].get("fixed")
                    ):
                        recipe.setdefault("circles", []).append(
                            dict(
                                index=indices[0],
                                id=features[0]["id"],
                                component=cid,
                                owners=targets,
                                base=curves[0]["r"] * 2,
                                curve=curves[0]["id"],
                            )
                        )
                    e = dict(group)[indices[1]]
                    recipe["extrusions"].append(
                        dict(
                            index=indices[1],
                            id=features[1]["id"],
                            component=cid,
                            owners=targets,
                            base=e["distance"] * 10,
                        )
                    )
                    for order, (i, row) in enumerate(zip(indices[2:], features[2:])):
                        recipe["moves"].append(
                            dict(
                                index=i,
                                id=row["id"],
                                component=cid,
                                owners=targets,
                                base=dict(group)[i]["transform"],
                                order=order,
                            )
                        )
                    replace(old, features)
                    continue
                height = old.get("height")
                if height and any(
                    p["name"] == height and p["unit"] == "mm" for p in model["params"]
                ):
                    recipe["height"] = height
                    features[1]["extent"]["distance"] = (
                        "-" if float(features[1]["extent"]["distance"]) < 0 else ""
                    ) + height
                recipe["original"] = old
                replace(old, features)
                continue
        moves = [
            (i, r) for i, r in group if r["type"] == "MoveFeature" and can_replay(r)
        ]
        if not moves or len({r["inputs"][0][1] for i, r in moves}) != 1:
            continue
        if any(
            i > moves[0][0]
            and r["type"].endswith("Feature")
            and r["type"] != "MoveFeature"
            for i, r in group
        ):
            # Later material edits must be replayed in the same chain.
            continue
        active = [x for x in existing if x["type"] == "move"]
        if len(active) == 1 and len(active[0].get("bodies", [])) == 1:
            old = active[0]
            combined = np.eye(4)
            for i, r in moves:
                combined = np.array(r["transform"]).reshape(4, 4) @ combined
            if not near(transform(old), combined, 1e-6):
                continue
            body = old["bodies"][0]
            steps = []
        elif (
            len(existing) == 1
            and existing[0]["type"] == "import"
            and len(existing[0].get("body_names", [])) == 1
        ):
            old = existing[0]
            body = old["body_names"][0]
            before = next(x for x in moves[0][1]["steps"] if x["slot"] == 1)
            raw = asset(data, before["file"]).read_bytes()
            blob = "blobs/" + hashlib.sha256(raw).hexdigest() + ".step"
            blobs[blob] = raw
            old.update(step_blob=blob, file=before["file"], step="")
            steps = [old]
        else:
            continue
        for order, (i, r) in enumerate(moves):
            fid = old["id"] if not steps else fresh()
            row = move_record(i, r, body, cid, fid)
            steps.append(row)
            bind(i, row)
            recipe["moves"].append(
                dict(
                    index=i,
                    id=fid,
                    component=cid,
                    owners=[k for k, v in paths.items() if v == cid],
                    base=r["transform"],
                    order=order,
                )
            )
        replace(old, steps)

    model["features"] = [
        row for x in model["features"] for row in replacements.get(x["id"], [x])
    ]
    names = {n for x in model["features"] for n in x.get("param_names", [])} | {
        v["name"] for v in model.get("params", [])
    }
    last = max([int(n[1:]) for n in names if re.fullmatch(r"d\d+", n)] + [0])
    for feature in model["features"]:
        if feature["id"] in generated:
            count = {"move": 4 if feature.get("angle") else 3, "extrude": 1}.get(
                feature["type"], 0
            )
            if count:
                feature["param_names"] = [f"d{last + i + 1}" for i in range(count)]
                last += count
    pack(src, work / "input.sc", model, blobs)
    write(work / "inline.json", recipe)
    return recipe


def edits(folder, before, after, parameters=None):
    """Consume only validated field edits; leave every other difference to the normal guards."""
    if not (folder / "inline.json").is_file():
        return {}
    recipe = read(folder / "inline.json")
    old = {x["id"]: x for x in before["features"]}
    new = {x["id"]: x for x in after["features"]}
    check(
        len(new) == len(after["features"]) == len(old) and list(old) == list(new),
        "加工の削除または順序変更を確認してください。",
    )
    changes = []
    for item in recipe["moves"]:
        x, y = old[item["id"]], new[item["id"]]
        check(
            x["type"] == y["type"] == "move"
            and x.get("component", 0) == item["component"]
            and near(transform(x).ravel(), item["base"]),
            "移動の参照先が異なります。",
        )
        if x != y:
            target = transform(y).ravel().tolist()
            for key in ("translate", "angle", "rotate_axis"):
                if key in y:
                    x[key] = y[key]
            check(x == y, "対象ボディまたは移動形式が異なります。")
            changes.append(dict(item, target=target))
    for change in changes:
        siblings = [r for r in recipe["moves"] if r["index"] == change["index"]]
        check(
            all(
                near(transform(new[r["id"]]).ravel(), change["target"])
                for r in siblings
            ),
            "同じ部品の全インスタンスで移動量をそろえてください。",
        )
    extrusions = []
    for item in recipe.get("extrusions", []):
        x, y = old[item["id"]], new[item["id"]]
        if x == y:
            continue
        check(
            x["type"] == "extrude"
            and x.get("component", 0) == item["component"]
            and near(number(x["extent"]["distance"], "mm")[0], item["base"]),
            "押し出しの参照元が異なります。",
        )
        x["extent"]["distance"] = y["extent"]["distance"]
        value = number(x["extent"]["distance"], "mm")[0]
        check(
            x == y and value * item["base"] > 0 and abs(value) < 1e5,
            "元の押し出し方向・範囲を確認してください。",
        )
        extrusions.append(dict(item, target=value))
    result = dict(moves=changes, extrusions=extrusions)
    for item in recipe.get("planes", []):
        x, y = old[item["id"]], new[item["id"]]
        if x == y:
            continue
        check(
            x["type"] == "construction_plane"
            and x["plane"]["type"] == "offset"
            and x.get("component", 0) == item["component"]
            and near(number(x["plane"]["distance"], "mm")[0], item["base"]),
            "作業平面の対応が異なります。",
        )
        x["plane"]["distance"] = y["plane"]["distance"]
        value = number(x["plane"]["distance"], "mm")[0]
        check(
            x == y and abs(value) < 1e5,
            "作業平面の基準やオフセットを確認してください。",
        )
        result.setdefault("planes", []).append(dict(item, target=value))
    for item in recipe.get("fillets", []):
        x, y = old[item["id"]], new[item["id"]]
        if x == y:
            continue
        check(
            x["type"] == "fillet"
            and x.get("component", 0) == item["component"]
            and near(number(x["radius"], "mm")[0], item["base"]),
            "フィレットの対応が異なります。",
        )
        x["radius"] = y["radius"]
        val = number(x["radius"], "mm")[0]
        check(x == y and 0 < val < 1e5, "フィレットの半径を確認してください。")
        result.setdefault("fillets", []).append(dict(item, target=val))
    for key in ("extrusions", "fillets", "planes"):
        for change in result.get(key, []):

            def same_operand(row):
                return row["index"] == change["index"] and row.get(
                    "edgeSet"
                ) == change.get("edgeSet")

            siblings = [r for r in recipe[key] if same_operand(r)]
            changed = [r for r in result[key] if same_operand(r)]
            check(
                len(changed) == len(siblings)
                and all(near(x["target"], change["target"]) for x in changed),
                "共有部品の全配置で同じ寸法を指定してください。",
            )
    for item in recipe.get("circles", []):
        x, y = old[item["id"]], new[item["id"]]
        if x == y:
            continue
        sk = x["sketch"]
        other = y["sketch"]
        (constraint,) = [c for c in sk["constraints"] if c["type"] == "diameter"]
        (updated,) = [c for c in other["constraints"] if c["type"] == "diameter"]
        (curve,) = sk["curves"]
        (edited,) = other["curves"]
        value = edited["r"] * 2
        check(
            constraint["type"] == "diameter"
            and curve["id"] == item["curve"]
            and near(curve["r"] * 2, item["base"])
            and 0 < value < 1e5
            and near(updated["value"], value),
            "円の直径を確認してください。",
        )
        param = constraint["param"]
        initial = next(v for v in before["params"] if v["name"] == param)
        final = next(v for v in after["params"] if v["name"] == param)
        check(
            initial.get("model") and near(number(final["expr"], "mm")[0], value),
            "直径には mm の値を入力してください。",
        )
        initial["expr"] = final["expr"]
        constraint["value"] = value
        curve["r"] = value / 2
        check(x == y, "中心・拘束または参照先が異なります。")
        result.setdefault("circles", []).append(dict(item, target=value))
    if not recipe["root"]:
        from assembly_history import sketch_edits, consume_lengths

        consume_lengths(recipe, before, after)

        sketches = sketch_edits(recipe, old, new)
        if sketches:
            result["sketches"] = sketches
    if recipe["root"]:
        ids = recipe["root"]
        rows = [copy.deepcopy(new[i]) for i in ids]
        for i in ids:
            check(
                old[i]["type"] == new[i]["type"]
                and not new[i].get("component")
                and not new[i].get("suppressed"),
                "ルートの加工形式が変わりました。",
            )
        for offset, i in enumerate(ids):
            allowed = (
                {"sketch", "name"}
                if offset == 0
                else {"extent", "name"}
                if offset == 1
                else {"translate", "rotate_axis", "angle", "name"}
            )
            check(
                all(
                    old[i].get(k) == new[i].get(k)
                    for k in old[i].keys() | new[i].keys()
                    if k not in allowed
                ),
                "元の加工の対象が変わりました。",
            )
        check(
            parameters is not None and recipe.get("height") in parameters,
            "元の押し出し寸法に対応できません。",
        )
        height = recipe["height"]
        ex = rows[1]
        expr = ex["extent"]["distance"]
        check(
            dict(old[ids[1]]["extent"], distance=expr) == ex["extent"],
            "押し出しの範囲を変更できません。",
        )
        if expr != old[ids[1]]["extent"]["distance"]:
            value = number(expr, "mm")[0]
            check(value < 0, "元の押し出し方向で入力してください。")
            parameters[height] = -value
        else:
            value = -parameters[height]
        ex["extent"]["distance"] = str(value)
        result["rootMatrices"] = [transform(row).ravel().tolist() for row in rows[2:]]
        for model in (before, after):
            check(
                [v["id"] for v in model["features"][: len(ids)]] == ids,
                "ルートの操作順が変わりました。",
            )
            model["features"][: len(ids)] = [recipe["original"]]
        result["root"] = rows
    return result


def machining_indices(data):
    """Structural links already come from the final assembly and operation_targets.
    Avoid rolling through thousands of unchanged placements during a fresh import.
    """
    return [
        op["index"]
        for op in data["operations"]
        if not op["suppressed"]
        and (
            op["type"] in ("Sketch", "ConstructionPlane")
            or (op["type"].endswith("Feature") and op["type"] != "BaseFeature")
        )
    ]


def indices(data):
    from operation_frames import candidates

    # A Fusion timeline marker belongs to a single document.
    data = dict(
        data, operations=[x for x in data["operations"] if not x.get("document")]
    )
    return sorted(
        set(candidates(data))
        | {
            x["index"]
            for x in data["operations"]
            if not x["suppressed"]
            and (
                x["type"] == "Sketch"
                or x["type"].endswith("Feature")
                and x["type"] != "BaseFeature"
            )
        }
    )


def wholly_mesh(op):
    return any(row["mesh"] for row in op.get("imports", [])) and bool(op.get("frame"))


def eligible(f, data):
    info = read(f / "fusion.json")
    if not (
        info.get("assembly")
        and (f / "baseline.sc").is_file()
        and (f / "mapping.json").is_file()
        and not (f / "inline.json").exists()
        and (has_timeline(f) or (f / "local-cache.json").is_file())
        and data.get("assets")
    ):
        return False
    frames = read(asset(data, "frames.json"))
    if (f / "deferred.json").is_file() and (f / "pinned-links.json").is_file():
        return True
    return any(wholly_mesh(op) for op in data["operations"]) or any(
        can_replay(row)
        or row.get("edges")
        and row.get("radius")
        or (row.get("sketchIndex") is not None and (has_timeline(f) or row.get("root")))
        for row in frames.values()
    )


def verify_bodies(before, after, *, unchanged=()):
    check(len(before) == len(after), "ボディ数が変わりました。")
    # New bodies can be emitted later in the solve. Preserve identity and reject
    # ambiguous duplicates instead of pairing solids by their shape.
    if len(set(x["name"] for x in before)) == len(before):
        before, after = (
            sorted(rows, key=lambda x: x["name"]) for rows in (before, after)
        )
    for x, y in zip(before, after):
        valid = all(
            x[key] == y[key] for key in ("name", "closed", "faces", "edges", "vertices")
        )
        for key in ("area_mm2", "volume_mm3"):
            tolerance = 1e-5 if key == "area_mm2" and x["name"] in unchanged else 1e-6
            a, b = x[key], y[key]
            valid &= a == b or (
                a is not None
                and b is not None
                and math.isclose(a, b, abs_tol=0.001, rel_tol=tolerance)
            )
        check(
            valid
            and all(near(x["bbox"][k], y["bbox"][k], 0.001) for k in ("min", "max")),
            "変換後の形状を照合できません。 " + x["name"],
        )


def bind(data, recipe, model):
    for op in data["operations"]:
        for ref in op.get("imports", []):
            if ref["feature"] in recipe.get("shapes", []):
                ref["mesh"] = False
                op["links"] = [
                    x.replace(
                        "メッシュ #" + str(ref["feature"]),
                        "取込形状 #" + str(ref["feature"]),
                    )
                    for x in op["links"]
                ]
    index = {x["id"]: x for x in model["features"]}
    for row in recipe["bindings"]:
        item = index[row["id"]]
        check(
            item["type"] == row["kind"]
            and item.get("component", 0) == row["component"],
            "組立内の加工が変わりました。",
        )
        op = data["operations"][row["index"]]
        if item["id"] not in op["features"]:
            op["features"].append(item["id"])
        if row.get("relations"):
            op["links"].append(f"幾何拘束 {len(row['relations'])} 件")
        if row.get("historical"):
            op["links"].append("削除前の加工（最終形状には残りません）")
        if row.get("geometryOnly"):
            op["links"].append("スケッチの曲線のみ（加工との連動なし）")
        op["inline"] = True


def check_definitions(index, model, after, info):
    """Identify imported bodies by generated placement labels, never by geometry."""
    types = [index["root"]] + [n["type"] for n in index["nodes"]]
    solids = sum(
        int(body["solid"])
        for typ in types
        for body in index["precise"].get(typ, {}).get("bodies", [])
    )
    actual = sum(bool(row["closed"]) for row in after if row["measured_by"] == "smlib")
    info["geometryCheck"] = dict(
        bodies=len(after), expectedSolids=solids, closed=actual
    )
    by_file = {x["file"]: x["bodies"] for x in index["precise"].values()}
    labels = {}
    for row in model["features"]:
        if row["type"] == "import" and row.get("file") in by_file:
            for name, item in zip(row["body_names"], by_file[row["file"]], strict=True):
                labels[name] = item
    issues = []
    for row in after:
        label = re.sub(r"(\[\d+\.\d+\]) \(.*\)$", r"\1", row["name"])
        body = labels.get(label)
        if not body:
            continue
        if body["solid"] != row["closed"]:
            reason = "開いた面" if body["solid"] else "閉じた立体に変化"
        elif body["solid"] and (
            row["volume_mm3"] is None
            or not math.isclose(
                row["volume_mm3"], body["volume"], rel_tol=1e-4, abs_tol=0.001
            )
        ):
            reason = "体積の差"
        else:
            continue
        issues.append([row["name"], reason, body.get("volume"), row["volume_mm3"]])
    if solids != actual:
        info["warnings"].append(
            f"精密形状の閉じた立体数が異なります。Fusion {solids} 件、SolidCraft {actual} 件。開いた面や欠落がないか確認してください。"
        )
    if issues:
        info["geometryCheck"]["issues"] = issues
        info["warnings"].append(
            f"形状の要確認箇所が {len(issues)} 件あります。同じフォルダの履歴表で対象ボディを確認できます。"
        )


def precise_assembly(f, base, path, work, info, progress, observe):
    """Expand untouched occurrences once after solving all local features."""
    from assembly import mesh_source

    progress("全配置の精密形状を展開中")
    observe()
    full = work / "definitions.sc"
    mesh_source(f, full, precise="available")
    expected = {x["id"]: x for x in document(full)["features"]}
    blobs = {}

    def expand(src, dest):
        model = document(src)
        promoted = []
        with zipfile.ZipFile(full) as z:
            for i, old in enumerate(model["features"]):
                if old["type"] != "mesh_import":
                    continue
                row = expected[old["id"]]
                check(
                    old.get("component", 0) == row.get("component", 0)
                    and old["body_names"] == row["body_names"],
                    "取込形状の所属が一致しません。",
                )
                if row["type"] != "import":
                    continue
                model["features"][i] = row
                promoted.append(row["id"])
                blob = row["step_blob"]
                if blob not in blobs:
                    blobs[blob] = z.read(blob)
        pack(src, dest, model, blobs)
        return promoted

    old, new = work / "before.sc", work / "after.sc"
    expand(base, old)
    promoted = expand(path, new)
    observe()
    total = audit_at(f)["stats"]["bodies"]
    progress(f"SolidCraft で取込形状を検査中（1 / 2、{total:,} ボディ）")
    before = measures(old, on_wait=observe)
    observe()
    progress(f"SolidCraft で加工後の形状を照合中（2 / 2、{total:,} ボディ）")
    after = measures(new, on_wait=observe)
    check(
        len(before) == audit_at(f)["stats"]["bodies"],
        "精密形状のボディ数が異なります。",
    )
    # The kernel's integration of curved surface area varies with evaluation
    # order even for byte-identical STEP operands. Only tolerate this for
    # untouched imports. Volume, bounds and topology must still agree.
    lhs = {r["id"]: r for r in document(old)["features"]}
    unchanged = {
        n
        for r in document(new)["features"]
        if r["type"] == "import" and lhs.get(r["id"]) == r
        for n in r["body_names"]
    }
    verify_bodies(before, after, unchanged=unchanged)
    idx = read(f / "mesh-index.json")
    check_definitions(idx, document(old), after, info)
    return new, promoted


def upgrade(f, data, progress, cancelled, *, shapes=False, context=None):
    from pathlib import Path
    from tempfile import TemporaryDirectory
    from operation_links import save_index

    def observe():
        check(not cancelled(), "操作を中止しました。")

    info = read(f / "fusion.json")
    check(eligible(f, data), "組立内で編集できる操作を再照合してください。")
    base = f / "baseline.sc"
    with TemporaryDirectory() as tmp:
        work = Path(tmp)
        observe()
        progress("受取時のアセンブリに加工を復元中")
        recipe = compile_model(f, data, work, progress)
        observe()
        path = work / "model.sc"
        dimensions = [
            (
                "sketch.dimension",
                dict(
                    sketch=row["id"],
                    entities=[row["curve"]],
                    type="diameter",
                    value=str(row["base"]) + " mm",
                ),
            )
            for row in recipe.get("circles", [])
        ]
        run(dimensions + INSPECT, work / "input.sc", path, on_wait=observe)
        a, b = document(base), document(path)
        if dimensions:
            features = {x["id"]: x for x in b["features"]}
            added = set()
            for item in recipe["circles"]:
                (c,) = [
                    v
                    for v in features[item["id"]]["sketch"]["constraints"]
                    if v["type"] == "diameter"
                ]
                check(
                    c["type"] == "diameter" and near(item["base"], c["value"]),
                    "直径拘束が一致しません。",
                )
                added.add(c["param"])
            check(len(added) == len(dimensions), "直径のパラメータが重複しました。")
            b["params"] = [
                v for v in b["params"] if not (v.get("model") and v["name"] in added)
            ]
            if not b["params"] and "params" not in a:
                b.pop("params")
        check(
            all(
                a.get(k) == b.get(k)
                for k in ("components", "assembly", "occurrences", "params")
            ),
            "部品・ジョイント・寸法が変化しました。",
        )
        progress("全ボディの形状・配置とジョイントを照合中")
        baseline = measures(base, on_wait=observe)
        verify_bodies(baseline, measures(path, on_wait=observe))
        if has_timeline(f) and not read(f / "mapping.json").get("wrapper"):
            from assembly_series import extend

            path = extend(path, data, recipe, work, baseline, progress, observe)
            b = document(path)
            from assembly_history import protect_sketch_links

            from sketch_relations import solve_relations

            frames = read(asset(data, "frames.json"))
            if protect_sketch_links(b, recipe, frames):
                protected = work / "protected.sc"
                pack(path, protected, b, {})
                verify_bodies(baseline, measures(protected, on_wait=observe))
                path = protected
            path = solve_relations(
                path, recipe, frames, work, baseline, progress, observe
            )
            b = document(path)
        if info.get("linkedTimeline") and (f / "deferred.json").exists():
            path, recipe["shapes"] = precise_assembly(
                f, base, path, work, info, progress, observe
            )
            b = document(path)
        if shapes:
            from assembly_shapes import convert

            path, recipe["shapes"] = convert(
                f, data, path, work, baseline, progress, observe
            )
        check(
            recipe["bindings"]
            or recipe.get("shapes")
            or info.get("linkedTimeline")
            and (f / "pinned-links.json").is_file(),
            "この構成で置き換えを確認できる加工や形状がありません。",
        )
        observe()
        check(context or has_timeline(f), "独立した F3D を用意してください。")
        new = context(f) if context else new_project()
        try:
            for name in (
                "original.json",
                "targets.json",
                "source.json",
                "mapping.json",
                "pinned-links.json",
                "dimensions.json",
                "references.json",
                "children.json",
                "dutchman.json",
                "history.json",
                "mesh-index.json",
                "base.f3d",
                "input.f3d",
                "solids.json",
            ):
                if (f / name).is_file() and not (new / name).exists():
                    shutil.copyfile(f / name, new / name)
            for name in ("baseline.sc", "model.sc"):
                shutil.copyfile(path, new / name)
            write(new / "inline.json", recipe)
            info.update(
                name=info["name"] + "（組立履歴編集）",
                primary=False,
                branch=True,
                origin=f.name,
                featureCount=len(b["features"]),
            )
            write(new / "fusion.json", info)
            saved = copy.deepcopy(
                {
                    k: data[k]
                    for k in ("operations", "assets", "unassigned", "canPosition")
                    if k in data
                }
            )
            if "stage" in saved.get("assets", {}):
                saved.pop("assets")
                for op in saved["operations"]:
                    if op.get("frame"):
                        op["frame"].pop("copy", None)
            bind(saved, recipe, b)
            observe()
            save_index(new, saved)
            return new
        except Exception:
            shutil.rmtree(new, ignore_errors=True)
            raise
