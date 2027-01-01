"""Validate SolidCraft edits and compare the solved model to a reopened Fusion archive."""

import copy
import hashlib
import math

import numpy as np
from assembly import audit_at, document, mat
from link import read, write
from solid import check, inspect, measures, signature


def near(a, b, tol=1e-5):
    return np.allclose(a, b, rtol=0, atol=tol)


def poses(doc, wrapper):
    result = {}

    def walk(parent, prefix, base):
        for v in doc["occurrences"]:
            if v["parent"] != parent:
                continue
            name = (
                (prefix + "+" if prefix else "") + v["name"]
                if parent or not wrapper
                else ""
            )
            m = base @ np.array(v["transform"]).T
            if name:
                check(name not in result, "部品名が重複しています。")
                result[name] = m[:3].flatten().tolist()
            walk(v["component"], name, m)

    walk(0, "", np.eye(4))
    return result


def changes_for(f, path, *, allow_unchanged=False):
    source = audit_at(f)
    mapping = read(f / "mapping.json")
    base = f / "baseline.sc"
    old, now = document(base), document(path)
    check(signature(base)[1] == signature(path)[1], "読み込み形状が変更されました。")
    for d in (old, now):
        for k in ("name", "camera", "view", "selection"):
            d.pop(k, None)
    targets = poses(now, mapping["wrapper"])
    check(targets.keys() == source["occ"].keys(), "配置の構成が変わりました。")
    for x, y in zip(old["occurrences"], now["occurrences"]):
        x["transform"] = y["transform"]
    edits = dict(cuts=[], motion=[], names=[], offsets=[], poses=targets)
    lines = []
    from assembly_timeline import edits as inline_edits

    inline = inline_edits(f, old, now)
    if any(
        inline.get(k)
        for k in ("moves", "extrusions", "circles", "fillets", "planes", "sketches")
    ):
        edits["inline"] = inline
        if inline.get("sketches"):
            lines.append(f"スケッチ {len(inline['sketches'])} 件")
        if inline.get("planes"):
            lines.append(f"作業平面 {len(inline['planes'])} 件")
        if inline.get("fillets"):
            lines.append(f"フィレット半径 {len(inline['fillets'])} 件")
        if inline.get("circles"):
            lines.append(f"スケッチの直径 {len(inline['circles'])} 件")
        if inline.get("moves"):
            lines.append(
                "取付面が移動する場合は、剛性ジョイントのオフセットを補正して部品配置を維持します。"
            )
        lines.append(
            f"組立内の移動 {len(inline['moves'])} 件、押し出し {len(inline['extrusions'])} 件"
        )
    _, joints, parameters = inspect(path)
    typed = {p["name"]: p for p in parameters}
    lookup = {x["id"]: x for x in joints["joints"]}
    for x, y in zip(
        old.get("assembly", {}).get("joints", []),
        now.get("assembly", {}).get("joints", []),
    ):
        ix = mapping["mapping"].get(str(x["id"]))
        if ix is None:
            continue
        j = source["joints"][ix]
        if x["name"] != y["name"]:
            check(not j["path"] and y["name"].strip(), "改名はルート直下に対応します。")
            edits["names"].append(dict(group=j["group"], old=j["name"], new=y["name"]))
            lines.append(j["name"] + " → " + y["name"])
            x["name"] = y["name"]
        if x.get("offset") != y.get("offset"):
            check(
                not j["path"] and j["group"] == "joints" and j["type"] == "rigid",
                "ルートの剛性ジョイントのみオフセットに対応します。",
            )
            delta = float(y["offset"]) - float(x["offset"])
            edits["offsets"].append(dict(name=j["name"], delta=delta))
            lines.append(f"{j['name']}  オフセット {delta:+g} mm")
            x["offset"] = y["offset"]
        if x["values"] != y["values"] or x["limits"] != y["limits"]:
            check(
                j["type"] in ("revolute", "slider", "cylindrical") and not j["path"],
                "ルートの回転・スライド・円筒に対応します。",
            )
            v = lookup[x["id"]]["values"]
            check(len(v) == len(j["values"]), "自由度が異なります。")
            j["limits"] = []
            for i, (s, u) in enumerate(zip(v, j["values"])):
                u["target"] = u["base"] + s["value"]
                bounds = (
                    [z + u["base"] for z in s["limits"]]
                    if s["limits"]
                    else ([None, None] if x["limits"] != y["limits"] else u["limits"])
                )
                lo, hi = bounds
                check(
                    (lo is None or u["target"] >= lo - 1e-6)
                    and (hi is None or u["target"] <= hi + 1e-6),
                    "可動範囲外です。",
                )
                j["limits"].append(bounds)
                lines.append(f"{j['name']}  {u['target']:g} {s['unit']}   {lo} ～ {hi}")
            edits["motion"].append(j)
            x.update(values=y["values"], limits=y["limits"])
    features = {x["id"]: x for x in old["features"]}
    modified = {x["id"]: x for x in now["features"]}
    allow = set()
    for spec in mapping.get("cuts", []):
        cut = copy.deepcopy(spec)
        sk = features[cut["sketch"]]["sketch"]
        sk2 = modified[cut["sketch"]]["sketch"]
        ex = features[cut["feature"]]
        expr = modified[cut["feature"]]["extent"]["distance"]
        if expr in typed:
            check(typed[expr]["unit"] == "mm", "切り取りには mm を使用してください。")
            depth = typed[expr]["value"]
        else:
            depth = float(str(expr).removesuffix("mm").strip())
        check(0 < depth < 1e5, "切り取り深さの範囲外です。")
        ex["extent"]["distance"] = expr
        allow.update(cut.pop("params"))
        cut["depth"] = None
        if abs(depth - abs(cut["old"])) > 1e-7:
            cut["depth"] = math.copysign(depth, cut["old"])
            lines.append(f"{ex['name']}  深さ {abs(cut['old']):g} → {depth:g} mm")
        cut["circles"] = []
        for i, (c, c2) in enumerate(zip(sk["curves"], sk2["curves"])):
            check(c2["type"] == "circle" and 0 < c2["r"] < 1e5, "円の寸法が無効です。")
            if abs(c["r"] - c2["r"]) > 1e-7:
                cut["circles"].append(dict(profile=i, old=c["r"], radius=c2["r"]))
                lines.append(
                    f"{features[cut['sketch']]['name']}  ø{2 * c['r']:g} → ø{2 * c2['r']:g} mm"
                )
            c["r"] = c2["r"]
        for c, c2 in zip(sk["constraints"], sk2["constraints"]):
            if c["type"] == "diameter":
                c["value"] = c2["value"]
        if cut["circles"] or cut["depth"] is not None:
            edits["cuts"].append(cut)
    for x, y in zip(old.get("params", []), now.get("params", [])):
        if x["name"] in allow:
            x["expr"] = y["expr"]
    check(
        old == now,
        "未対応の変更が含まれています。部品構成、拘束、加工の追加・削除は反映できません。",
    )
    if not lines:
        check(
            allow_unchanged
            and all(near(targets[k], v[1]) for k, v in source["occ"].items()),
            "対応する寸法またはジョイントの変更を検出できませんでした。",
        )
    series = [
        x
        for key in ("extrusions", "fillets")
        for x in inline.get(key, [])
        if x.get("body")
    ]
    if inline.get("sketches"):
        # A profile edit can change the swept area without changing the height.
        # Compare the actual final solid for every affected definition.
        indices = {change["index"] for change in inline["sketches"]}
        recipe = read(f / "inline.json")
        profiles = {
            row["id"]
            for row in recipe["bindings"]
            if row["kind"] == "sketch" and row["index"] in indices
        }
        for row in recipe.get("extrusions", []):
            feature = modified[row["id"]]
            if feature.get("sketch") not in profiles:
                continue
            names = feature.get("body_names") or feature.get("targets") or []
            check(
                row.get("body") or len(names) == 1,
                "編集した輪郭の加工先を特定できません。",
            )
            series.append(dict(row, body=row.get("body") or names[0]))
    if series:
        actual = measures(path)
        for row in series:
            match = [b for b in actual if b["name"] == row["body"]]
            check(
                len(match) == 1 and match[0]["closed"],
                "編集後のボディを識別できません。",
            )
            for owner in row["owners"] or [""]:
                edits.setdefault("seriesVolumes", {})[owner] = match[0]["volume_mm3"]
    if mapping.get("solids"):
        solids = {v["name"]: v for v in measures(path)}
        check(
            set(solids) == set(mapping["solids"])
            and all(x["closed"] for x in solids.values()),
            "ソリッドの構成または閉じ方が異なります。",
        )
        edits["volumes"] = {
            key: solids[name]["volume_mm3"] for name, key in mapping["solids"].items()
        }
    return edits, "\n".join(lines)


def confirm_edit(b, embed):
    changes = read(b / "changes.json")
    source = audit_at(b.parent)
    before, applied, after = [
        read(b / (v + ".json")) for v in ("before", "applied", "returned")
    ]
    check(
        all(before[k] == v for k, v in source.items()),
        "コピー元の履歴または配置が異なります。",
    )
    check(applied == after, "F3D 再読込後に変化しました。")
    for k in ("groups", "params", "components", "sketchCount"):
        check(before[k] == after[k], k + " の不一致")
    names = {(v["group"], v["old"]): v["new"] for v in changes["names"]}
    check(len(after["joints"]) == len(before["joints"]), "ジョイント数の不一致")
    hist = copy.deepcopy(before["history"])
    for v in changes["names"]:
        matches = [
            row for row in hist if row[0] == v["old"] and row[1].endswith("Joint")
        ]
        check(len(matches) == 1, "同名ジョイントの改名は単独で実施してください。")
        matches[0][0] = v["new"]
    extra = after["history"][len(hist) :]
    check(
        after["history"][: len(hist)] == hist
        and all(x[1] == "adsk::fusion::Snapshot" and x[3] == 0 for x in extra),
        "履歴の順序または状態が変わりました。",
    )
    adjustments = []
    if (b / "attachment-offsets.json").exists():
        adjustments = read(b / "attachment-offsets.json")
        touched = {
            k
            for move in changes.get("inline", {}).get("moves", [])
            for k in move["owners"]
        }
        allowed = {
            j["name"]
            for j in before["joints"]
            if not j["path"]
            and j["type"] == "rigid"
            and not j["suppressed"]
            and (j["a"] in touched or j["b"] in touched)
        }
        check(
            not changes["offsets"] and all(x["name"] in allowed for x in adjustments),
            "対象外のジョイント補正があります。",
        )
        changes["offsets"].extend(adjustments)
    expected = dict(before["lengths"])
    lines = b / "inline-sketch-lengths.json"
    if lines.is_file():
        check(
            changes.get("inline", {}).get("sketches"), "長さ寸法の編集先がありません。"
        )
        for key, (base, target) in read(lines).items():
            check(near(expected[key], base), "元の線分の長さが異なります。")
            expected[key] = target
    diameters = changes.get("inline", {}).get("circles", [])
    if diameters:
        dims = read(b / "inline-circles.json")
        for item in diameters:
            record = dims[str(item["index"])]
            if record:
                key, factor = record
                check(
                    near(expected[key] * factor, item["base"]),
                    "直径の元寸法が異なります。",
                )
                expected[key] = item["target"] / factor
    extrusions = changes.get("inline", {}).get("extrusions", [])
    if extrusions:
        lengths = read(b / "inline-lengths.json")
        check(
            len(lengths) == len({x["index"] for x in extrusions}),
            "押し出しの対応が重複しています。",
        )
        for row in extrusions:
            key = lengths[str(row["index"])]
            check(
                near(before["lengths"][key], row["base"]),
                "押し出しの元寸法が異なります。",
            )
            expected[key] = row["target"]
    for row in changes.get("inline", {}).get("fillets", []):
        key = read(b / "inline-radii.json")[str(row["index"])]
        check(near(expected[key], row["base"]), "元の半径が一致しません。")
        expected[key] = row["target"]
    for item in changes["offsets"]:
        expected[before["offsetNames"][item["name"]]] += item["delta"]
    for v in changes["cuts"]:
        if v["depth"] is not None:
            expected[v["distance"]] = v["depth"]
    # A new position snapshot can introduce new translation parameters.
    # Only allow parameters actually owned by an appended snapshot. Placement
    # matrices and the joint drive itself are independently checked below.
    if extra and changes["motion"]:
        for name, i in after.get("snapshotLengths", {}).items():
            if (
                name not in expected
                and i is not None
                and len(hist) <= i < len(after["history"])
            ):
                expected[name] = after["lengths"][name]
    check(
        expected.keys() == after["lengths"].keys()
        and all(near(value, after["lengths"][k]) for k, value in expected.items()),
        "寸法の再読込に失敗しました。",
    )
    offset = dict(before["offsets"])
    for v in changes["offsets"]:
        offset[v["name"]] += v["delta"]
    for k, v in offset.items():
        check(
            near(v, after["offsets"][names.get(("joints", k), k)]), "オフセットの不一致"
        )
    drives = {(v["group"], v["name"]): v for v in changes["motion"]}
    for x, y in zip(before["joints"], after["joints"]):
        key = x["group"], x["name"]
        check(
            names.get(key, x["name"]) == y["name"]
            and all(
                x[k] == y[k]
                for k in (
                    "group",
                    "type",
                    "path",
                    "a",
                    "b",
                    "suppressed",
                    "locked",
                    "health",
                )
            ),
            "ジョイントの対応が異なります。",
        )
        if x["axis"]:
            check(near(x["axis"], y["axis"]), "軸方向の不一致")
        change = drives.get(key) if not x["path"] else None
        check(len(x["values"]) == len(y["values"]), "可動自由度の不一致")
        for i, (u, v) in enumerate(zip(x["values"], y["values"])):
            target = change["values"][i]["target"] if change else u["base"]
            limits = change["limits"][i] if change else u["limits"]
            check(
                near(v["base"], target)
                and all(
                    a == b or (a is not None and b is not None and near(a, b))
                    for a, b in zip(v["limits"], limits)
                ),
                "駆動値・可動範囲の不一致",
            )
    for cut in changes["cuts"]:
        index = cut["occurrence"]
        old = list(before["circles"][index])
        new = list(after["circles"][index])
        for c in cut["circles"]:
            pair = next(
                (
                    (x, y)
                    for x in old
                    for y in new
                    if near(x[3], c["old"])
                    and near(y[3], c["radius"])
                    and near(x[:2], y[:2])
                ),
                None,
            )
            check(pair is not None, "穴径または中心の不一致")
            old.remove(pair[0])
            new.remove(pair[1])
    if not changes["cuts"]:
        scales = {
            owner: ex["target"] / ex["base"]
            for ex in extrusions
            for owner in ex["owners"] or [""]
        }
        for item in diameters:
            for owner in item["owners"] or [""]:
                scales[owner] = (
                    scales.get(owner, 1) * (item["target"] / item["base"]) ** 2
                )
        shifts = {}
        for move in changes.get("inline", {}).get("moves", []):
            start_matrix, end_matrix = (
                np.asarray(move[k]).reshape(4, 4) for k in ("base", "target")
            )
            for owner in move["owners"] or [""]:
                if not near(start_matrix[:3, :3], end_matrix[:3, :3]):
                    shifts[owner] = None
                elif shifts.get(owner, 0) is not None:
                    shifts[owner] = shifts.get(owner, 0) + 10 * (
                        end_matrix[:3, 3] - start_matrix[:3, 3]
                    )
        check(
            before["bodies"].keys() == after["bodies"].keys(),
            "ボディの構成が異なります。",
        )
        for owner, rows in before["bodies"].items():
            current = after["bodies"][owner]
            if owner in changes.get("seriesVolumes", {}):
                check(
                    len(rows) == len(current) == 1
                    and math.isclose(
                        current[0]["volume"],
                        changes["seriesVolumes"][owner],
                        rel_tol=1e-4,
                        abs_tol=0.001,
                    ),
                    "変更後の形状の体積が一致しません。",
                )
                continue
            if owner in scales:
                check(
                    len(rows) == len(current) == 1
                    and math.isclose(
                        rows[0]["volume"] * scales[owner],
                        current[0]["volume"],
                        rel_tol=1e-5,
                        abs_tol=0.001,
                    ),
                    "押し出し後の体積が異なります。",
                )
                continue
            if owner not in shifts:
                check(
                    len(rows) == len(current)
                    and all(
                        near(a["box"], b["box"])
                        and near(a["volume"], b["volume"], 1e-5)
                        for a, b in zip(rows, current)
                    ),
                    "対象外のボディが変化しました。",
                )
                continue
            check(
                len(rows) == len(current) == 1
                and near(rows[0]["volume"], current[0]["volume"], 0.001),
                "移動したボディの体積が異なります。",
            )
            if shifts[owner] is not None:
                check(
                    near(
                        np.asarray(rows[0]["box"]) + shifts[owner],
                        current[0]["box"],
                        0.001,
                    ),
                    "移動後の外形が異なります。",
                )
    check(
        before["occ"].keys() == after["occ"].keys() == changes["poses"].keys(),
        "部品の構成が異なります。",
    )
    for k, (count, matrix) in after["occ"].items():
        check(
            count == before["occ"][k][0] and near(matrix, changes["poses"][k]),
            "SolidCraft と Fusion の部品配置が異なります " + k,
        )
    for k, vol in changes.get("volumes", {}).items():
        check(
            abs(after["bodies"][k][0]["volume"] - vol) < max(0.001, vol * 1e-4),
            "加工後の体積が異なります " + k,
        )
    digest = lambda p: hashlib.sha256(p.read_bytes()).hexdigest()
    if embed:
        check(digest(b / "source.sc") == digest(b / "embedded.sc"), "SC復元不一致")
    return dict(
        **after["stats"],
        sourceSHA256=digest(b / "source.sc"),
        designSHA256=digest(b / "design.f3d"),
        snapshotCount=len(extra),
        attachmentOffsets=adjustments,
        verified=True,
    )


def make_editor(f, title):
    import json
    import zipfile

    from assembly import match, register
    from solid import INSPECT, rel_limits, run

    parts = read(f / "parts.json")
    data = read(f / "expanded.json")
    write(f / "original.json", data)
    write(
        f / "source.json",
        dict(name=title, stats=data["stats"], native=True, linked=0, editable=True),
    )
    draft = f / "raw.sc"
    d = dict(
        format="solidcraft/101",
        units="mm",
        components=[],
        occurrences=[],
        features=[],
        params=[],
        next_id=1000,
        name=title,
    )
    commands = []
    ids = {}
    cuts = []
    solids = {}
    with zipfile.ZipFile(draft, "w", zipfile.ZIP_DEFLATED) as z:
        for n, row in enumerate(parts["rows"]):
            key = row["key"]
            cid = 10 * n + 1
            occ = cid + 1
            ids[key] = occ
            d["components"].append(dict(id=cid, name=row["name"], parent=0))
            d["occurrences"].append(
                dict(
                    id=occ,
                    component=cid,
                    parent=0,
                    name=key,
                    grounded=row["grounded"],
                    transform=mat(data["occ"][key][1]).T.tolist(),
                )
            )
            buf = (f / ("part%d.step" % n)).read_bytes()
            blob = "blobs/" + hashlib.sha256(buf).hexdigest() + ".step"
            if blob not in z.NameToInfo:
                z.writestr(blob, buf)
            name = "Part_" + str(n + 1)
            solids[name] = key
            d["features"].append(
                dict(
                    type="import",
                    component=cid,
                    id=cid + 2,
                    name=row["name"],
                    file=name + ".step",
                    step="",
                    step_blob=blob,
                    body_names=[name],
                    suppressed=False,
                )
            )
            if not row.get("cut"):
                continue
            cut = row["cut"]
            sk = cid + 3
            prefix = "Cut_" + str(cut["index"] + 1)
            depth = prefix + "_depth"
            cut.update(sketch=sk, feature=sk + 1, params=[depth])
            d["params"].append(
                dict(
                    name=depth,
                    expr=f"{abs(cut['old']):.12g} mm",
                    model=False,
                    unit="mm",
                )
            )
            points = [dict(id="origin", pos=[0.0, 0.0], fixed=True)]
            curves = []
            for i, (pt, radius) in enumerate(row["circles"], 1):
                points.append(dict(id="p" + str(i), pos=pt[:2], fixed=True))
                curves.append(
                    dict(
                        type="circle",
                        id="c" + str(i),
                        construction=False,
                        c=i,
                        r=radius,
                    )
                )
                dia = prefix + "_D" + str(i)
                cut["params"].append(dia)
                commands.extend(
                    [
                        (
                            "parameters.add",
                            dict(
                                name=dia, expression=f"{radius * 2:.12g} mm", unit="mm"
                            ),
                        ),
                        (
                            "sketch.dimension",
                            dict(
                                sketch=sk,
                                entities=["c" + str(i)],
                                type="diameter",
                                value=dia,
                            ),
                        ),
                    ]
                )
            plane = dict(
                type="custom",
                plane=dict(
                    origin=[0.0, 0.0, row["circles"][0][0][2]],
                    x_dir=[1.0, 0.0, 0.0],
                    y_dir=[0.0, 1.0, 0.0],
                ),
            )
            d["features"].append(
                dict(
                    type="sketch",
                    component=cid,
                    id=sk,
                    name=prefix + " 穴径",
                    suppressed=False,
                    plane=plane,
                    sketch=dict(points=points, curves=curves, constraints=[]),
                )
            )
            d["features"].append(
                dict(
                    type="extrude",
                    component=cid,
                    id=sk + 1,
                    name=prefix + " 切り取り",
                    suppressed=False,
                    sketch=sk,
                    operation="cut",
                    profiles=dict(type="all"),
                    extent=dict(direction="negative", distance=depth),
                )
            )
            cuts.append(cut)
        z.writestr("document.json", json.dumps(d, ensure_ascii=False))
        z.writestr("container.json", '{"format":"solidcraft-container/1"}')
    check(cuts or parts["joints"], "対応する加工やジョイントが見つかりません。")
    for j in parts["joints"]:
        check(
            not j["suppressed"]
            and not j["locked"]
            and not j["health"]
            and j["a"] in ids
            and j["b"] in ids
            and j["type"] in ("rigid", "revolute", "slider", "cylindrical"),
            "対応外のジョイントがあります。",
        )
        args = dict(type=j["type"], name=j["name"], a=ids[j["a"]], b=ids[j["b"]])
        if j["values"]:
            args.update(
                at=dict(occurrence=args["a"], point=j["point"], z=j["axis"]),
                limits=[rel_limits(x) for x in j["values"]],
            )
        commands.append(("joint.as_built", args))
    out = f / "parametric.sc"
    values = run(commands + INSPECT, draft, out)[-2]["joints"]
    check(len(values) == len(parts["joints"]), "ジョイントの不足")
    for v, j in zip(values, parts["joints"]):
        check(
            (v["a"], v["b"], v["type"]) == (ids[j["a"]], ids[j["b"]], j["type"]),
            "接続先の不一致",
        )
        if j["values"]:
            check(
                near(v["frame_a"]["origin"], j["point"])
                and near(v["frame_a"]["z"], j["axis"]),
                "回転中心または軸の不一致",
            )
    match(out, data, False)
    volumes = {r["key"]: r["volume"] for r in parts["rows"]}
    result = measures(out)
    check(len(result) == len(solids), "ボディ数が異なります。")
    for b in result:
        vol = volumes[solids[b["name"]]]
        check(
            b["closed"] and abs(b["volume_mm3"] - vol) < max(0.001, vol * 1e-4),
            "加工前後の形状を再現できません。",
        )
    write(
        f / "mapping.json",
        dict(
            mapping={str(x["id"]): i for i, x in enumerate(values)},
            cuts=cuts,
            groups=0,
            missing=[],
            wrapper=False,
            placements=len(ids),
            features=len(d["features"]),
            solids=solids,
        ),
    )
    return register(f, out)


def from_archive(path):
    import shutil

    from library import place
    from link import new_project, rpc

    f = new_project()
    shutil.copyfile(path, f / "base.f3d")
    rpc("discover", project=f.name)
    make_editor(f, path.stem + " • 編集")
    place(f, ["編集用"])
    return f
