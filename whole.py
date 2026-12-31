"""Replay the versioned floor, pattern and assembly edits on an unsaved insertion."""

import math
import shutil
import uuid
from assembly import audit_at, document
from link import read, write, rpc
from library import working
from native import poses, near
from solid import run, inspect, signature, measures, check


def controls(f, extended=None):
    if extended is None:
        extended = (f / "extended.json").is_file()
    names = {
        "ExtrudeFeature": "Extrude",
        "FilletFeature": "Fillet",
        "Sketch": "Sketch",
        "ConstructionPlane": "Plane",
    }
    for p in sorted(read(f / "dimensions.json"), key=lambda p: p["index"]):
        kind = names.get(p["type"].split("::")[-1])
        if extended and kind and p["role"] in ("TaperAngle", "TangencyWeight"):
            kind = "Taper" if p["role"] == "TaperAngle" else "Weight"
            yield "F%d_%s_%s" % (p["index"] + 1, kind, p["name"]), p
            continue
        if (
            not kind
            or p["name"] == "d102"
            or (p["unit"] != "mm" and "Count" not in p["role"])
        ):
            continue
        if "Pattern" in p["role"]:
            kind = "Grid"
        yield "F%d_%s_%s" % (p["index"] + 1, kind, p["name"]), p


def add_controls(f, src, dst):
    steps = [
        ("parameters.add", dict(name=k, unit=p["unit"], expression=p["expr"]))
        for k, p in controls(f)
    ]
    run(steps, src, dst)


def cover_info(f):
    a = audit_at(f)
    candidates = [
        j
        for j in a["joints"]
        if not j["path"]
        and j["type"] == "rigid"
        and j["b"] == "カバー２:1"
        and j["a"].endswith("+SK-HFSP5-2020-500 v1:1")
    ]
    check(len(candidates) == 1, "カバー２の拘束が一意ではありません。")
    name = candidates[0]["name"]
    index = next(
        i + 1
        for i, t in reversed(list(enumerate(a["history"])))
        if t[0] == name and t[1].endswith("::Joint")
    )
    return name, index


def comparison_document(base, current):
    """Read the baseline in the writer's schema without ignoring any feature fields."""
    from tempfile import TemporaryDirectory
    from pathlib import Path
    import hashlib
    from link import LIB
    from solid import INSPECT, cli

    old = document(base)
    if old.get("format") == current.get("format"):
        return old
    if (
        old.get("format") == "solidcraft/101"
        and current.get("format") == "solidcraft/105"
    ):
        # Preserve the original 0.76 compatibility path and full field comparison.
        old["format"] = current["format"]
        return old
    binary = cli()
    stamp = binary.stat()
    with base.open("rb") as stream:
        key = hashlib.file_digest(stream, "sha256")
    key.update(
        str(
            (str(binary), stamp.st_size, stamp.st_mtime_ns, current.get("format"))
        ).encode()
    )
    folder = LIB / "comparison"
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    cache = folder / (key.hexdigest() + ".json")
    if cache.is_file():
        try:
            converted = read(cache)
            if converted.get("format") == current.get("format"):
                return converted
        except (OSError, ValueError, AttributeError):
            pass
    with TemporaryDirectory(dir=folder) as tmp:
        path = Path(tmp) / "normalized.sc"
        run(INSPECT, base, path)
        converted = document(path)
        check(
            converted["format"] == current.get("format"),
            "現在の SolidCraft で開き直して保存してください。",
        )
        check(
            [x["id"] for x in converted["features"]]
            == [x["id"] for x in old["features"]]
            and signature(base)[1] == signature(path)[1],
            "保存形式の更新で加工の対応が変わりました。",
        )
        temp = Path(tmp) / "comparison.json"
        write(temp, converted)
        temp.replace(cache)
    return converted


def edits(f, src):
    a = audit_at(f)
    base = f / "baseline.sc"
    now = document(src)
    old = comparison_document(base, now)
    check(
        signature(base)[1] == signature(src)[1], "参照形状の変更には対応していません。"
    )
    _, joints, params = inspect(src)
    check(
        not joints["conflicts"] and not joints["errors"],
        "ジョイントを確認してください。",
    )
    vals = {p["name"]: float(p["value"]) for p in params}
    from assembly_timeline import edits as inline_edits

    inline = inline_edits(f, old, now, vals)
    extra = dict(controls(f))
    catalog = native_catalog(f)
    keys = {
        "DeckThickness",
        "SweepDiameter",
        "SweepLength",
        "PitchRadius",
        "PatternCount",
    }
    check(
        set(vals) == keys | extra.keys() | catalog.get("parameters", {}).keys()
        and all(math.isfinite(x) for x in vals.values()),
        "パラメータの構成が異なります。",
    )
    for before, after in zip(old["features"][1:5], now["features"][1:5], strict=True):
        before["suppressed"] = after["suppressed"]
    profile, path, sweep, pattern = [not x["suppressed"] for x in now["features"][1:5]]
    check(
        (not sweep or profile and path) and (not pattern or sweep),
        "パターン、スイープの順に抑制してください。",
    )
    count = vals["PatternCount"] if pattern else float(sweep)
    radius = vals["SweepDiameter"] / 2
    pitch = vals["PitchRadius"]
    check(
        count.is_integer()
        and count <= 360
        and (not pattern or count >= 2 and radius < pitch * math.sin(math.pi / count))
        and (not sweep or 0 < radius and 0 < pitch and pitch + radius < 322),
        "パターンの穴が重なるか、床板の外に出ます。",
    )
    check(
        vals["DeckThickness"] > 0 and (not sweep or vals["SweepLength"] > 1),
        "床板の厚さ、またはスイープ長が不足しています。",
    )
    validate_part_sketches(base, old, now, vals)
    if catalog.get("parameters"):
        vals.update(direct_dimensions(old, now, vals))
    changes = {}
    for k, p in extra.items():
        if p["role"] == "TangencyWeight":
            check(vals[k] > 0, "フィレットの重みは正の数にしてください。")
        elif p["unit"] == "":
            check(
                vals[k].is_integer() and 1 <= vals[k] <= 500,
                "配列数は1～500の整数です。",
            )
        v = (
            math.radians(vals[k])
            if p["unit"] == "deg"
            else vals[k] / (10 if p["unit"] == "mm" else 1)
        )
        if not math.isclose(v, p["value"], abs_tol=1e-8):
            changes[p["name"]] = v
    for d in (old, now):
        d["params"].sort(key=lambda p: p["name"])
    for x, y in zip(old["params"], now["params"]):
        if not x["model"] and x["name"] in vals:
            x["expr"] = y["expr"]
    sk = old["features"][1]["sketch"]
    sk["constraints"][0]["value"] = radius * 2
    sk["curves"][0]["r"] = radius
    mapping = read(f / "mapping.json")["mapping"]
    cover, _ = cover_info(f)
    target = next(
        int(k)
        for k, i in mapping.items()
        if not a["joints"][i]["path"] and a["joints"][i]["name"] == cover
    )
    off = next(j["offset"] for j in joints["joints"] if j["id"] == target)
    next(j for j in old["assembly"]["joints"] if j["id"] == target)["offset"] = off
    slides = {}
    saved = {x["id"]: x for x in now["assembly"]["joints"]}
    for x in old["assembly"]["joints"]:
        i = mapping.get(str(x["id"]))
        if i is None or a["joints"][i]["type"] != "slider":
            continue
        current = saved.get(x["id"])
        check(current is not None, "スライダの削除には対応していません。")
        if x["values"] == current["values"]:
            continue
        source = a["joints"][i]
        delta = float(current["values"][0])
        motion = source["values"][0]
        low, high = motion["limits"]
        check(
            low - 1e-6 <= motion["base"] + delta <= high + 1e-6,
            "スライダの可動範囲外です。",
        )
        x["values"] = current["values"]
        slides[str(i)] = delta
    slider_motion = slider_vectors(a, slides) if slides else {}
    carriers = (f / "carrier.json").is_file()
    if carriers:
        for i in (6, 50):
            rail = a["joints"][i]["a"]
            if rail in slider_motion:
                slider_motion[rail.rpartition("+")[0]] = slider_motion[rail]
    fixed_poses = {}
    positions = poses(now, False)
    check(positions.keys() == a["occ"].keys(), "配置の構成が異なります。")
    for key, t in positions.items():
        expected = a["occ"][key][1].copy()
        if key == "カバー２:1":
            expected[3] -= off
        if key in slider_motion:
            fixed_poses[key] = expected.copy()
            for c, step in enumerate(slider_motion[key]):
                expected[4 * c + 3] += step
        check(near(t, expected), "未対応の移動があります。" + key)
    for x, y in zip(old["occurrences"], now["occurrences"]):
        x["transform"] = y["transform"]
    for d in (old, now):
        for k in (
            "name",
            "view",
            "camera",
            "selection",
            "active_component",
            "thumbnail",
        ):
            d.pop(k, None)
    check(
        old == now,
        "未対応の変更があります。寸法、配列数、カバー２のオフセット、スライダの駆動値を確認してください。",
    )
    bodies = measures(src)
    plate = next(b for b in bodies if b["name"] == "yuka")
    if inline.get("root"):
        inline["bbox"] = plate["bbox"]
    check(
        plate["closed"] and plate["face_types"].get("cylinder", 0) == count,
        "SC の床板を確認してください。",
    )
    return dict(
        **(
            dict(
                local=child_edits(catalog, vals),
                solidVolumes=native_volumes(catalog, bodies),
            )
            if catalog.get("parameters")
            else {}
        ),
        inline=inline,
        carriers=carriers,
        slides=slides,
        fixed_poses=fixed_poses,
        holes=int(count),
        version=read(f / "source.json")["version"],
        poses=positions,
        offset=off,
        values={k: vals[k] for k in keys},
        dimensions=changes,
        volume=plate["volume_mm3"],
    )


def prepare_four(f):
    b = f / uuid.uuid4().hex
    b.mkdir(mode=0o700)
    shutil.copyfile(working(f), b / "source.sc")
    job = edits(f, b / "source.sc")
    write(b / "edit.json", job)
    return b, job


def controls_table(f):
    cover, idx = cover_info(f)
    return (
        [
            ("DeckThickness", "1526", "床板の厚さ（d102 の絶対値）", "10 mm"),
            ("SweepDiameter", "追加", "穴径", "8 mm"),
            ("SweepLength", "追加", "スイープ長。床板上面の 1 mm 上から開始", "22 mm"),
            ("PatternCount", "追加", "円形パターン数", "6"),
            ("PitchRadius", "追加", "配列半径", "80 mm"),
            (cover, str(idx), "カバー２のオフセット", "0 mm"),
        ]
        + [
            (k, p["index"] + 1, p["feature"] + " / " + p["role"], p["expr"])
            for k, p in controls(f)
        ]
        + [
            (
                k,
                "部品 " + p["part"],
                p["label"] + " / " + p["feature"] + " / " + p["role"],
                p["expr"],
            )
            for k, p in native_catalog(f).get("parameters", {}).items()
        ]
    )


def verify_four(b):
    from collections import Counter

    a = audit_at(b.parent)
    job = read(b / "edit.json")
    q = read(b / "linked.json")
    refs = read(b.parent / "ref.json")
    v = job["values"]
    n = len(a["history"])
    check(job["version"] == refs["version"], "版が異なります。")
    check(
        q["references"] == sorted(x[2] for x in refs["children"]),
        "外部参照の版が異なります。",
    )
    (root,) = [k for k in q["occ"] if "+" not in k]

    def trim(key):
        return key.replace(root + "+", "") if key != root else ""

    table = {trim(k): x for k, x in q["occ"].items() if k != root}
    check(
        q["history"][1 : n + 1] == a["history"],
        "元の履歴の順序または状態が変わりました。",
    )
    check(
        all(x[3] in (0, 4) for x in q["history"][n + 1 :]),
        "追加履歴に警告があります。",
    )
    check(table.keys() == job["poses"].keys(), "配置の名前が変わりました。")
    # Previous releases only positioned driven parts during standalone rebuild.
    driven = q.get("driven", False)
    if driven:
        by_path = {trim(j["b"]): j for j in q["joints"] if j["type"] == "slider"}
        for i, j in enumerate(a["joints"]):
            if j["type"] != "slider":
                continue
            current = by_path[j["b"]]
            old = j["values"][0]["base"]
            value = current["values"][0]["base"]
            check(
                near(value, old + job["slides"].get(str(i), 0))
                and near(current["axis"], j["axis"]),
                "参照付きスライダの軸または駆動値が異なります。",
            )
            current["values"][0]["base"] = old
    expected_poses = dict(job["poses"])
    if not driven:
        expected_poses.update(job.get("fixed_poses", {}))
    error = max(
        abs(u - t) for k, m in expected_poses.items() for u, t in zip(table[k][1], m)
    )
    check(
        error < 1e-5
        and all(table[k][0] == x[0] for k, x in a["occ"].items())
        and a["stats"]["bodies"] == q["stats"]["bodies"],
        "部品の位置または形状数が異なります。",
    )

    def constraints(data):
        return Counter(
            (
                j["group"],
                j["name"],
                trim(j["path"]),
                trim(j["a"]),
                trim(j["b"]),
                j["type"],
                j["health"],
                j["locked"],
                j["suppressed"],
                str(j["values"]),
            )
            for j in data["joints"]
        )

    def groups(data):
        return Counter(
            (j["name"], tuple(sorted(trim(z) for z in j["members"])), j["suppressed"])
            for j in data["groups"]
        )

    check(
        constraints(a) == constraints(q) and groups(a) == groups(q),
        "ジョイントまたは剛性グループが変わりました。",
    )
    plate = q["plate"]
    count = job.get("holes", int(v["PatternCount"]))
    check(
        plate["pattern"] == int(count > 1)
        and plate["sweep"] == int(count > 0)
        and len(plate["holes"]) == count
        and near(plate["holes"], v["SweepDiameter"])
        and near(plate["offset"], job["offset"])
        and near(plate["thickness"], -v["DeckThickness"])
        and (not count or near(plate["length"], v["SweepLength"]))
        and abs(plate["volume"] - job["volume"]) < 0.01,
        "床板の形状、体積またはジョイント値が異なります。",
    )
    for i in range(count):
        angle = i * math.tau / count
        xy = [
            -100 + v["PitchRadius"] * math.cos(angle),
            200 + v["PitchRadius"] * math.sin(angle),
        ]
        check(
            any(near([10 * x, 10 * y], xy) for x, y in plate["centers"]),
            "穴の位置が異なります。",
        )
    current = {p["name"]: p["value"] for p in q["dimensions"]}
    for name, value in job["dimensions"].items():
        check(
            name in current and near(current[name], value),
            "再計算後に値が異なります。" + name,
        )
    return dict(
        build=b.name,
        driven=len(job["slides"]) if driven else 0,
        history=n,
        positions=len(table),
        maxError=error,
        groups=len(q["groups"]),
        joints=len(q["joints"]),
        references=len(q["references"]),
        plate=plate,
    )


def refreshed(b, src, dst):
    """Create a separate SC file with the recomputed child meshes and fresh caches."""
    import hashlib
    import json
    import zipfile
    from assembly import compact
    from solid import INSPECT
    from library import ensure_thumbnail

    doc = document(src)
    index = read(b.parent / "mesh-index.json")
    updated = read(b / "updated.json")
    by_path = {x["key"]: x["type"] for x in index["nodes"]}
    branches = {0: ""}
    changed = {}
    for o in doc["occurrences"]:
        prefix = branches[o["parent"]]
        key = (prefix + "+" if prefix else "") + o["name"]
        cid = o["component"]
        branches[cid] = key
        uid = by_path[key]
        if uid in updated:
            check(changed.setdefault(cid, uid) == uid, "部品の対応が変わりました。")
    fresh = {}
    for feature in doc["features"]:
        uid = changed.get(feature.get("component"))
        if not uid or feature["type"] != "mesh_import":
            continue
        for item, row in zip(feature["meshes"], updated[uid], strict=True):
            raw = compact(b / "meshes" / row["blob"])
            name = "blobs/" + hashlib.sha256(raw).hexdigest() + ".mesh"
            item["mesh_blob"] = name
            fresh[name] = raw
    used = {m["mesh_blob"] for x in doc["features"] for m in x.get("meshes", [])}
    used.update(x["step_blob"] for x in doc["features"] if x.get("step_blob"))
    temp = b / (dst.stem + "-raw.sc")
    with (
        zipfile.ZipFile(src) as old,
        zipfile.ZipFile(temp, "x", zipfile.ZIP_DEFLATED, compresslevel=2) as new,
    ):
        for key in sorted(used):
            new.writestr(key, fresh[key] if key in fresh else old.read(key))
        new.writestr("container.json", '{"format":"solidcraft-container/1"}')
        new.writestr("document.json", json.dumps(doc, ensure_ascii=False))
    check(not dst.exists(), "既存ファイルには書き込みません。")
    run(INSPECT, temp, dst)
    check(
        all(
            near(t, poses_after)
            for t, poses_after in zip(
                poses(document(src), False).values(),
                poses(document(dst), False).values(),
                strict=True,
            )
        ),
        "配置が変化しました。",
    )
    ensure_thumbnail(dst)
    temp.unlink()
    return dst


def finish_four(b, preview=False, capture=False):
    check(
        not read(b / "edit.json").get("local"),
        "参照部品内の寸法を変更しています。変更を保持するには「全体 F3D を作成」を選択してください。",
    )
    rpc(
        "replay_four",
        project=b.parent.name,
        build=b.name,
        preview=preview,
        capture=capture,
        timeout=3600,
    )
    report = verify_four(b)
    if capture:
        refreshed(b, b / "source.sc", b / "recomputed.sc")
    write(b / "verified.json", report)
    return report


def register_four(
    f, model, trail, clean=False, baseline=None, primary=False, label=None
):
    from assembly import register
    from library import place

    check(
        not (f / "model.sc").exists() and not (f / "library.json").exists(),
        "登録済みの設計です。",
    )
    register(f, model)
    if baseline:
        shutil.copyfile(baseline, f / "baseline.sc")
    info = read(f / "fusion.json")
    info.update(
        four=True,
        featureCount=len(document(model)["features"]),
        primary=primary,
        name=info["name"]
        + (
            "（" + label + "）"
            if label
            else "（作業用・拡張）"
            if clean and primary and (f / "extended.json").is_file()
            else "（全体往復）"
            if (f / "extended.json").is_file()
            else "（作業用）"
            if clean
            else "（編集テスト）"
        ),
        warnings=[
            "テスト用のスイープと円形パターンは抑制中です。"
            if clean
            else "床板にテスト用スイープと円形パターンを追加。元設計にはありません。",
            "ガイドの親子固定2組を追加。旧モーターのジョイントは履歴のみです。"
            if (f / "carrier.json").exists()
            else "旧モーターのジョイントは履歴のみです。ほかの部品の軽量表示は「SC 形状を更新」で再計算できます。",
        ],
    )
    if native_catalog(f).get("parameters"):
        info["warnings"].append(
            "L で始まる部品寸法の変更は独立版 F3D に反映します。外部参照付きコピーでは変更できません。"
        )
    write(f / "fusion.json", info)
    return place(f, trail)


def copy_context(old):
    from link import new_project

    new = new_project()
    for k in [
        "ref",
        "mapping",
        "source",
        "cloud-audit",
        "dimensions",
        "mesh-index",
        "rootBodies",
        "links",
    ]:
        shutil.copyfile(old / (k + ".json"), new / (k + ".json"))
    for key in ("structure", "joint", "references", "aliases", "solids", "local-cache"):
        if (old / (key + ".json")).is_file():
            shutil.copyfile(old / (key + ".json"), new / (key + ".json"))
    if (old / "inline.json").is_file():
        shutil.copyfile(old / "inline.json", new / "inline.json")
    if (old / "live.json").is_file():
        shutil.copyfile(old / "live.json", new / "live.json")
    if (old / "carrier.json").is_file():
        shutil.copyfile(old / "carrier.json", new / "carrier.json")
    if (old / "historical.json").is_file():
        shutil.copyfile(old / "historical.json", new / "historical.json")
    if (old / "extended.json").is_file():
        shutil.copyfile(old / "extended.json", new / "extended.json")
    return new


def updated_project(b, trail=None):
    old = b.parent
    base = refreshed(b, old / "baseline.sc", b / "neutral.sc")
    new = copy_context(old)
    register_four(
        new,
        b / "recomputed.sc",
        trail or read(old / "library.json")["trail"],
        clean=not read(b / "edit.json")["holes"],
        baseline=base,
    )
    return new


def verify_standalone(b, out):
    """Check the reopened independent assembly against both SC and the source hierarchy."""
    import hashlib

    job = read(b / "edit.json")
    source = audit_at(b.parent)
    model = read(b / "wheel.json")
    names = read(out / "map.json")
    opened = read(out / "reopened.json")
    old = read(out / "wheels.json")
    check(
        old["stats"] == opened["stats"]
        and len(names) == len(set(names.values())) == opened["stats"]["occurrences"],
        "書き出し前後で構成が変わりました。",
    )
    check(
        not opened["refs"] and opened["stats"]["bodies"] == source["stats"]["bodies"],
        "ボディ数または外部参照が異なります。",
    )
    check(
        names.keys() == job["poses"].keys() == source["occ"].keys()
        and set(names.values()) == opened["occ"].keys(),
        "部品構成が異なります。",
    )
    maxerror = 0
    for key, full in names.items():
        count, pose = opened["occ"][full]
        check(
            count == source["occ"][key][0] and near(pose, job["poses"][key]),
            "配置が異なります。" + key,
        )
        maxerror = max(
            maxerror, max(abs(a - z) for a, z in zip(pose, job["poses"][key]))
        )
    check(
        not [h for h in opened["history"] if h[3] not in (0, 4)],
        "再読込後の履歴にエラーがあります。",
    )
    check(
        old["history"] == opened["history"]
        and len(opened["history"]) == opened["stats"]["timeline"],
        "履歴に差異があります。",
    )
    joints = {j["name"]: j for j in opened["joints"]}
    missing = []
    for i, j in enumerate(source["joints"]):
        if j["a"] not in names or j["b"] not in names:
            missing.append(i)
            continue
        current = joints.get("SC%03d " % i + j["name"])
        check(
            current
            and current["type"] == j["type"]
            and not current["suppressed"]
            and current["a"] == names[j["a"]]
            and current["b"] == names[j["b"]],
            "ジョイントの接続が一致しません。" + str(i),
        )
        if j["type"] == "slider":
            check(near(current["axis"], j["axis"]), "スライダ軸が異なります。")
            u = j["values"][0]
            v = current["values"][0]
            offset = job.get("slides", {}).get(str(i), 0)
            check(
                near(v["base"], 0)
                and near(
                    v["limits"], [x - u["base"] - offset for x in u["limits"]], 0.00051
                ),
                "スライダの可動域が異なります。",
            )
    check(
        missing == [3] and len(joints) == len(opened["joints"]) == 93,
        "ジョイント数が異なります。",
    )
    groups = {g["name"]: g for g in opened["groups"]}
    check(len(groups) == len(source["groups"]), "剛性グループ数が異なります。")
    for i, g in enumerate(source["groups"]):
        actual = groups["SC%03d " % i + g["name"]]
        check(
            not actual["suppressed"]
            and sorted(names[k] for k in g["members"]) == sorted(actual["members"]),
            "剛性グループの構成が異なります。",
        )
    plate = opened["floor"]
    count = job["holes"]
    check(
        abs(plate["volume"] - job["volume"]) < 0.01
        and near(plate["depth"], -job["values"]["DeckThickness"])
        and plate["pattern"] == int(count > 1)
        and plate["sweep"] == int(count > 0)
        and len(plate["holes"]) == count
        and near(plate["holes"], job["values"]["SweepDiameter"]),
        "床板の加工が異なります。",
    )
    if "shapes" in opened:
        check(
            not count or near(plate["length"], job["values"]["SweepLength"]),
            "再読込後のスイープ長が異なります。",
        )
        for i in range(count):
            angle = i * math.tau / count
            xy = [
                -100 + job["values"]["PitchRadius"] * math.cos(angle),
                200 + job["values"]["PitchRadius"] * math.sin(angle),
            ]
            check(
                any(near(pt, xy) for pt in plate["centers"]),
                "再読込後の穴の配置が異なります。",
            )
        local = job.get("local", {})
        custom = {model["tree"][change["path"]] for change in local.values()}
        if local or (out / "changes.json").exists():
            targets = (
                read(out / "changes.json") if (out / "changes.json").exists() else local
            )
            actual = read(out / "native-values.json")
            check(
                local.items() <= targets.items()
                and targets.keys() == actual.keys()
                and all(near(actual[k], v["target"], 1e-7) for k, v in targets.items()),
                "参照部品の寸法が異なります。",
            )
        for key, full in names.items():
            bodies = model["parts"][model["tree"][key]]["bodies"]
            for body, metrics in zip(bodies, opened["shapes"][full], strict=True):
                volume, faces, edges = metrics
                check(
                    [faces, edges] == body[3:5],
                    "再読込後に面数かエッジ数が変わりました。" + key,
                )
                if key in job.get("solidVolumes", {}):
                    target = job["solidVolumes"][key]
                    check(
                        len(bodies) == 1
                        and volume is not None
                        and math.isclose(volume, target, rel_tol=1e-5, abs_tol=0.01),
                        "SC と F3D の部品体積が異なります。" + key,
                    )
                if model["tree"][key] in custom:
                    check(key in job["solidVolumes"], "SC の形状照合がありません。")
                elif body[1] is not None:
                    check(
                        volume is not None
                        and abs(volume - body[1]) < max(0.01, abs(body[1]) * 1e-5),
                        "再読込後に体積が変わりました。" + key,
                    )

    def digest(path):
        with path.open("rb") as s:
            return hashlib.file_digest(s, "sha256").hexdigest()

    check(
        digest(out / "source.sc") == digest(out / "embedded.sc"), "埋め込み SC の不一致"
    )
    topology = sum(
        body[1] is None
        for uid in model["tree"].values()
        for body in model["parts"][uid]["bodies"]
    )
    return dict(
        stats=opened["stats"],
        recheckedShapes="shapes" in opened,
        native=check_native_parts(model, names, opened, job, source),
        groups=len(groups),
        references=opened["refs"],
        maxError=maxerror,
        topologyOnly=topology,
        comparedSolidCraft=len(job.get("solidVolumes", {})),
        localDimensions=len(job.get("local", {})),
        missing=missing,
        designSHA256=digest(out / "wheels.f3d"),
        sourceSHA256=digest(out / "source.sc"),
    )


def local_parts(f, b):
    """Stage only immutable solids matching this version and dimension set."""
    from link import PROJECTS
    import hashlib
    import re

    if not (f / "local-cache.json").is_file():
        return False
    job = read(b / "edit.json")
    for item in read(f / "local-cache.json"):
        if item["version"] != job["version"] or item["dimensions"] != job["dimensions"]:
            continue
        ids = [item["project"], item["build"]]
        check(
            all(re.fullmatch("[a-f0-9]{32}", i) for i in ids),
            "部品キャッシュの ID が不正です。",
        )
        cached = PROJECTS.joinpath(*ids)
        if not cached.is_dir():
            continue
        verify_four(cached)
        earlier = read(cached / "edit.json")
        check(
            all(job[k] == earlier[k] for k in ("version", "dimensions")),
            "部品寸法が異なります。",
        )
        check(
            read(f / "ref.json") == read(cached.parent / "ref.json"),
            "外部参照が異なります。",
        )
        for name, checksum in item["files"].items():
            check(
                re.fullmatch(
                    r"wheel[.]json|solid[0-9]+-[0-9]+[.]smt|leaf[0-9]+[.]f3d", name
                ),
                "部品名が不正です。",
            )
            path = cached / name
            check(
                not path.is_symlink() and not (b / name).exists(),
                "部品ファイルを確認してください。",
            )
            shutil.copyfile(path, b / name)
            with (b / name).open("rb") as stream:
                check(
                    hashlib.file_digest(stream, "sha256").hexdigest() == checksum,
                    "部品キャッシュが変わりました。",
                )
        check(
            read(b / "wheel.json")["tree"].keys() == job["poses"].keys(),
            "配置数が異なります。",
        )
        write(b / "cache-source.json", dict(project=ids[0], build=ids[1]))
        return True
    return False


def export_and_reopen(f, b, out, reuse):
    args = dict(
        project=f.name,
        build=b.name,
        run=out.name,
        embed=True,
        checkpoint=(f / "local-cache.json").is_file() and not reuse,
        timeout=2400,
    )
    try:
        rpc("revise_assembly" if reuse else "build_wheels", **args)
    except RuntimeError as exc:
        if (
            "isSuccessfullyOpened" not in str(exc)
            or not (out / "expected-history.json").is_file()
            or not (out / "wheels.f3d").is_file()
        ):
            raise
        from archive_index import repair_candidate

        if not repair_candidate(out / "wheels.f3d", out / "candidate.f3d"):
            raise
        rpc("reopen_candidate", **args)
        (out / "wheels.f3d").rename(out / "unreadable.f3d")
        (out / "candidate.f3d").rename(out / "wheels.f3d")


def standalone(f, b, *, cached=False):
    """Solve changes on the unsaved linked version and build an independent archive."""
    from library import unique_copy

    if cached:
        check((b / "cache-source.json").is_file(), "部品キャッシュの検証が必要です。")
    else:
        rpc("replay_four", project=f.name, build=b.name, collect=True, timeout=1800)
        linked = verify_four(b)
        check(
            linked["driven"] == len(read(b / "edit.json").get("slides", {})),
            "参照付きジョイントの再計算が必要です。",
        )
        write(b / "verified.json", linked)
    out = b / uuid.uuid4().hex
    out.mkdir(mode=0o700)
    shutil.copyfile(b / "source.sc", out / "source.sc")
    reuse = prepare_template(f, b, out)
    export_and_reopen(f, b, out, reuse)
    report = verify_standalone(b, out)
    check(
        report["recheckedShapes"],
        "再読込後の形状検証がありません。Fusion アドインを更新してください。",
    )
    write(out / "verified.json", report)
    dest = working(f)
    from library import archive_path

    result = unique_copy(
        out / "wheels.f3d",
        archive_path(dest.with_name(dest.stem + "（全体・独立版）.f3d")),
    )
    remember_archive(f, b, out, report, result)
    return result


def historical_joint(f, source):
    if not (f / "historical.json").is_file():
        return False
    ended = read(f / "historical.json")
    j = source["joints"][ended["position"]]
    check(
        j["name"] == ended["name"] and j["path"] == ended["path"] and not j["a"],
        "旧ジョイントが異なります。",
    )
    j.update(a=ended["a"], b=ended["b"], previous=True)
    return True


def remember_archive(f, b, out, report, result):
    record = dict(
        **report,
        path=str(result),
        build=b.name,
        run=out.name,
        sourceProject=b.parent.name,
    )
    write(f / ("archive-" + report["designSHA256"] + ".json"), record)
    write(f / "whole-latest.json", record)


def restore_archive(f, record):
    """Restore the SC validated by Fusion during reimport, without altering the working SC."""
    import hashlib
    import re
    from link import PROJECTS

    ids = [record["sourceProject"], record["build"], record["run"]]
    check(
        all(re.fullmatch("[0-9a-f]{32}", x) for x in ids),
        "保存履歴の識別子が無効です。",
    )
    src = PROJECTS.joinpath(*ids) / "embedded.sc"
    with src.open("rb") as stream:
        check(
            hashlib.file_digest(stream, "sha256").hexdigest() == record["sourceSHA256"],
            "保存した SC の内容が変わっています。",
        )
    job = edits(f, src)
    new = copy_context(f)
    # Thumbnail generation must never change the verified snapshot.
    model = new / "restored.sc"
    shutil.copyfile(src, model)
    register_four(
        new,
        model,
        read(f / "library.json")["trail"],
        clean=not job["holes"],
        baseline=f / "baseline.sc",
        label="保存時の復元",
    )
    return new


def edit_fields(f):
    """Map SC names and joint IDs to the saved expressions, without starting Fusion."""
    model = document(working(f))
    params = {p["name"]: p["expr"] for p in model["params"] if not p["model"]}
    if native_catalog(f).get("parameters"):
        direct = direct_dimensions(document(f / "baseline.sc"), model, params)
        for key, value in direct.items():
            params[key] = str(value) + (
                " deg"
                if "_Taper_" in key
                or native_catalog(f).get("parameters", {}).get(key, {}).get("unit")
                == "deg"
                else " mm"
            )
    cover, idx = cover_info(f)
    rows = [
        (k, num, title, params[k])
        for k, num, title, _ in controls_table(f)
        if k != cover
    ]
    data = audit_at(f)
    mapping = read(f / "mapping.json")["mapping"]
    for j in model["assembly"]["joints"]:
        i = mapping.get(str(j["id"]))
        if i is None:
            continue
        src = data["joints"][i]
        if not src["path"] and src["name"] == cover:
            rows.append((cover, idx, "カバー２のオフセット (mm)", str(j["offset"])))
        elif src["type"] == "slider":
            rows.append(
                (
                    "SC%03d " % i + src["name"],
                    "参照内",
                    src["b"] + "　駆動量 (mm)",
                    str(j["values"][0]),
                )
            )
    if (f / "live.json").is_file():
        import re

        manual = direct if native_catalog(f).get("parameters") else {}
        expressions = str(model["features"])
        direct = set(re.findall(r"F[0-9]+_[A-Za-z]+_d[0-9]+", expressions))
        rows = [
            (
                k,
                num,
                (
                    "SC 内　"
                    if k in direct or k.startswith("L") or k in manual
                    else "Fusion 再計算　"
                    if k.startswith("F")
                    else ""
                )
                + desc,
                value,
            )
            for k, num, desc, value in rows
        ]
    return rows


def edit_copy(f, changes, enable=False):
    """Apply timeline edits through SolidCraft, then register only a validated copy."""
    from solid import INSPECT
    from tempfile import TemporaryDirectory

    with TemporaryDirectory() as temp:
        from pathlib import Path

        src = Path(temp) / "input.sc"
        dst = Path(temp) / "edited.sc"
        shutil.copyfile(working(f), src)
        data = audit_at(f)
        cover, _ = cover_info(f)
        joint_ids = {v: int(k) for k, v in read(f / "mapping.json")["mapping"].items()}
        model = document(src)
        allowed = {p["name"] for p in model["params"] if not p["model"]}
        if native_catalog(f).get("parameters"):
            direct = direct_dimensions(document(f / "baseline.sc"), model, allowed)
            check(
                not direct.keys() & changes.keys(),
                "直接編集した寸法は SolidCraft の対象フィーチャーから再編集してください。",
            )
        steps = []
        targets = {}
        if enable:
            steps.append(
                (
                    "timeline.suppress",
                    dict(
                        features=["SC_Profile", "SC_Path", "SC_Sweep", "SC_Circular"],
                        suppressed=False,
                    ),
                )
            )
        for name, value in changes.items():
            if name in allowed:
                steps.append(("parameters.change", dict(name=name, expression=value)))
            elif name == cover:
                idx = next(
                    i
                    for i, j in enumerate(data["joints"])
                    if not j["path"] and j["name"] == name
                )
                steps.append(
                    ("joint.edit", dict(joint=joint_ids[idx], offset=float(value)))
                )
            else:
                idx = next(
                    i
                    for i, j in enumerate(data["joints"])
                    if j["type"] == "slider" and name == "SC%03d " % i + j["name"]
                )
                targets[str(idx)] = float(value)
                steps.append(
                    ("joint.drive", dict(joint=joint_ids[idx], value=float(value)))
                )
        check(steps, "変更する項目を選択してください。")
        run(steps + INSPECT, src, dst)
        job = edits(f, dst)
        for idx, delta in targets.items():
            check(
                near(job["slides"].get(idx, 0), delta),
                "固定部品との拘束によりスライダが指定位置に移動しませんでした。",
            )
        if cover in changes:
            check(
                near(job["offset"], float(changes[cover])),
                "オフセットを反映できませんでした。",
            )
        new = copy_context(f)
        register_four(
            new,
            dst,
            read(f / "library.json")["trail"],
            clean=not job["holes"],
            baseline=f / "baseline.sc",
            label="個別編集 " + new.name[:5],
        )
        return new


def slider_vectors(a, slides):
    # Solve rigid chains and guide motion in assembly coordinates. A rail can
    # itself be carried by another moving carriage.
    from collections import defaultdict, deque

    graph = defaultdict(list)
    for group in a["groups"]:
        if not group["suppressed"]:
            members = group["members"]
            for key in members[1:]:
                graph[members[0]].append((key, (0, 0, 0)))
                graph[key].append((members[0], (0, 0, 0)))
    roots = set()
    for i, j in enumerate(a["joints"]):
        x, y = j["a"], j["b"]
        if x not in a["occ"] or y not in a["occ"] or j["suppressed"]:
            continue
        if j["type"] == "slider":
            roots.add(x)
            shift = [c * slides.get(str(i), 0) for c in j["axis"]]
        elif j["type"] == "rigid":
            shift = [0, 0, 0]
        else:
            continue
        graph[x].append((y, shift))
        graph[y].append((x, [-c for c in shift]))
    # The short guides carry two of the long rails on v35.
    for i in (6, 50):
        roots.discard(a["joints"][i]["a"])
    vectors = {k: [0, 0, 0] for k in roots}
    todo = deque(roots)
    while todo:
        key = todo.popleft()
        for dest, shift in graph[key]:
            expected = [u + v for u, v in zip(vectors[key], shift)]
            if dest in vectors:
                check(
                    near(vectors[dest], expected),
                    "剛性グループとスライダの移動量が一致しません。",
                )
            else:
                vectors[dest] = expected
                todo.append(dest)
    return {k: v for k, v in vectors.items() if any(abs(i) > 1e-10 for i in v)}


def check_native_parts(model, names, opened, job, source):
    from collections import Counter

    defs = {}
    placements = 0
    for key, uid in model["tree"].items():
        info = model["parts"][uid].get("leaf")
        if not info:
            continue
        part = opened.get("native", {}).get(names[key])
        check(
            part
            and info["sketches"] == part["sketches"]
            and not (Counter(info["features"]) - Counter(part["features"])),
            "元の部品の加工履歴が不足しています。" + key,
        )
        check(
            defs.setdefault(uid, part) == part,
            "同じ部品の配置間で加工履歴が異なります。" + key,
        )
        placements += 1
    if job.get("carriers"):
        for i in [6, 50]:
            check(
                names[source["joints"][i]["a"]] in opened.get("anchored", []),
                "ガイドの親子固定が不足しています。",
            )
    return dict(
        definitions=len(defs),
        placements=placements,
        sketches=sum(r["sketches"] for r in defs.values()),
        features=dict(Counter(kind for r in defs.values() for kind in r["features"])),
    )


def validate_part_sketches(base, old, now, vals):
    """Compare stored solved sketches against a fresh SC solve, including constraint changes."""
    from pathlib import Path
    from tempfile import TemporaryDirectory
    from solid import INSPECT

    keys = [
        i
        for i, x in enumerate(old["features"])
        if x["type"] == "sketch" and x.get("component")
    ]
    if not keys or all(old["features"][i] == now["features"][i] for i in keys):
        return
    params = {p["name"]: p["expr"] for p in old["params"] if not p["model"]}
    stored = {p["name"]: p["expr"] for p in now["params"] if not p["model"]}
    steps = [
        ("parameters.change", dict(name=k, expression=expr))
        for k, expr in stored.items()
        if k in vals and params.get(k) != expr
    ]
    if not steps:
        steps = [
            (
                "parameters.change",
                dict(name="DeckThickness", expression=stored["DeckThickness"]),
            )
        ]
    with TemporaryDirectory() as tmp:
        dst = Path(tmp) / "result.sc"
        if len(keys) > 20 and all(
            old["features"][i]["plane"]["type"] in ("custom", "origin") for i in keys
        ):
            # Re-solve self-contained sketches without rebuilding 1,811 bodies for each
            # parameter. The complete edited document is still evaluated separately.
            import zipfile, json

            subset = Path(tmp) / "sketches.sc"
            model = document(base)
            sketches = [model["features"][i] for i in keys]
            for sk in sketches:
                sk.pop("component", None)
                sk.pop("made_component", None)
            model.update(
                features=sketches,
                assembly={"joints": []},
                components=[],
                occurrences=[],
            )
            with (
                zipfile.ZipFile(base) as z,
                zipfile.ZipFile(subset, "x", zipfile.ZIP_DEFLATED) as out,
            ):
                out.writestr("container.json", z.read("container.json"))
                out.writestr("document.json", json.dumps(model, ensure_ascii=False))
            run(steps + INSPECT, subset, dst)
            computed = {}
            for i, sk in zip(keys, document(dst)["features"], strict=True):
                for attr in ("component", "made_component"):
                    if attr in old["features"][i]:
                        sk[attr] = old["features"][i][attr]
                computed[i] = sk
        else:
            run(steps + INSPECT, base, dst)
            computed = document(dst)["features"]

    def same(a, b):
        if a == b:
            return True
        if isinstance(a, float) and isinstance(b, float):
            return math.isclose(a, b, abs_tol=1e-8, rel_tol=1e-10)
        if isinstance(a, dict) and isinstance(b, dict):
            return a.keys() == b.keys() and all(same(a[k], b[k]) for k in a)
        if isinstance(a, list) and isinstance(b, list):
            return len(a) == len(b) and all(same(x, y) for x, y in zip(a, b))
        return False

    for i in keys:
        check(
            same(computed[i], now["features"][i]),
            "スケッチの直接変更は未対応です。対応する F または L パラメータを変更してください。",
        )
        old["features"][i] = now["features"][i]


def cached_whole(f):
    """Only reuse a previously reopened full archive when both files still match."""
    from link import PROJECTS
    import hashlib
    import re

    def checksum(path):
        with path.open("rb") as stream:
            return hashlib.file_digest(stream, "sha256").hexdigest()

    latest = f / "whole-latest.json"
    if not latest.is_file():
        return None
    info = read(latest)
    expected = 28 if read(f / "source.json")["revision"] == 41 else 27
    if info.get("native", {}).get("definitions") != expected:
        return None
    if checksum(working(f)) not in (
        info["sourceSHA256"],
        info.get("previewCopySHA256"),
    ):
        return None
    ids = [info.get("sourceProject", f.name), info["build"], info["run"]]
    if not all(re.fullmatch("[0-9a-f]{32}", x) for x in ids):
        return None
    saved = PROJECTS.joinpath(*ids) / "wheels.f3d"
    if saved.is_file() and checksum(saved) == info["designSHA256"]:
        return saved
    return None


def native_catalog(f):
    path = f / "live.json"
    return read(path) if path.is_file() else {}


def child_edits(catalog, vals):
    changed = {}
    for name, item in catalog.get("parameters", {}).items():
        value = math.radians(vals[name]) if item["unit"] == "deg" else vals[name] / 10
        if not math.isclose(value, item["base"], abs_tol=1e-8):
            changed[name] = dict(item, target=value)
    return changed


def native_volumes(catalog, bodies):
    if not catalog.get("bodies"):
        return {}
    # Shared definitions may have several evaluated instances in assembly context.
    table = {}
    for row in bodies:
        table.setdefault(row["name"].split(" (")[0], []).append(row)
    result = {}
    for part, names in catalog["bodies"].items():
        keys = catalog["keys"][part]
        rows = [row for name in names for row in table.get(name, [])]
        check(
            len(rows) == len(keys)
            and all(r["closed"] and r["volume_mm3"] is not None for r in rows),
            "部品の形状または配置が不足しています " + part,
        )
        volume = rows[0]["volume_mm3"]
        check(
            all(
                math.isclose(r["volume_mm3"], volume, rel_tol=1e-7, abs_tol=0.0001)
                for r in rows
            ),
            "共有部品の形状が一致しません " + part,
        )
        result.update(dict.fromkeys(keys, volume))
    return result


def prepare_template(f, b, out):
    """Reuse an independently verified assembly only for dimension-only changes."""
    from link import PROJECTS
    from pathlib import Path
    import hashlib
    import re

    catalog = native_catalog(f)
    job = read(b / "edit.json")
    candidates = []
    if (f / "local-cache.json").is_file():
        # A new working copy has no builds yet. Only consider verified copies
        # with the same source revision, referenced versions and assembly pose.
        candidates = [f / "whole-latest.json", *PROJECTS.glob("*/whole-latest.json")]
    if catalog.get("template"):
        candidates.append(None)
    for record in candidates:
        if record and not record.is_file():
            continue
        try:
            template = read(record) if record else catalog["template"]
            keys = [template[k] for k in ("sourceProject", "build", "run")]
            if not all(re.fullmatch("[0-9a-f]{32}", t) for t in keys):
                continue
            run = Path(PROJECTS).joinpath(*keys)
            src = run / "wheels.f3d"
            if not src.is_file() or src.resolve() != src:
                continue
            if record:
                proof = read(run / "verified.json")
                if (
                    not proof.get("recheckedShapes")
                    or proof["designSHA256"] != template["designSHA256"]
                    or read(run.parent.parent / "ref.json") != read(f / "ref.json")
                ):
                    continue
            earlier = read(run.parent / "edit.json")
            if any(
                job[k] != earlier.get(k)
                for k in (
                    "version",
                    "values",
                    "holes",
                    "slides",
                    "offset",
                    "carriers",
                    "poses",
                )
            ):
                continue
            if record and job["dimensions"] != earlier.get("dimensions"):
                continue
            break
        except (KeyError, OSError, ValueError, TypeError):
            continue
    else:
        return False
    if (job.get("inline") or {}) != (earlier.get("inline") or {}):
        return False
    changes = job.get("local", {}).copy()
    previous = earlier.get("local", {})
    for name, item in previous.items():
        if name not in changes:
            changes[name] = dict(item, target=item["base"])
    if previous:
        write(
            out / "prior-values.json",
            {name: item["target"] for name, item in previous.items()},
        )
    for key in set(job["dimensions"]) | set(earlier["dimensions"]):
        if job["dimensions"].get(key) == earlier["dimensions"].get(key):
            continue
        if (f / "local-cache.json").is_file():
            return False
        info = catalog["root"].get(key)
        if not info or key not in job["dimensions"]:
            return False
        changes[key] = dict(info, target=job["dimensions"][key])
    with src.open("rb") as stream:
        check(
            hashlib.file_digest(stream, "sha256").hexdigest()
            == template["designSHA256"],
            "検証済み F3D が変更されています。",
        )
    shutil.copyfile(src, out / "template.f3d")
    shutil.copyfile(run / "map.json", out / "map.json")
    write(out / "changes.json", changes)
    write(out / "progress.json", len(job["poses"]))
    write(out / "stage.json", "独立版の部品寸法を再計算中…")
    return True


def direct_dimensions(old, now, vals):
    """Accept numeric timeline edits only on a known, uniquely mapped field."""
    import re

    bindings = {}
    changes = {}
    check(
        len(old["features"]) == len(now["features"]),
        "加工の追加・削除には対応していません。",
    )
    for a, b in zip(old["features"], now["features"]):
        if a["type"] not in ("extrude", "fillet") or a["type"] != b["type"]:
            continue
        x, y = (a, b) if a["type"] == "fillet" else (a["extent"], b.get("extent", {}))
        for key in ("distance", "taper", "radius"):
            original = x.get(key)
            if not isinstance(original, str):
                continue
            negative = original.startswith("abs(") and original.endswith(")")
            name = original[4:-1] if negative else original
            if name not in vals or not re.fullmatch(
                r"(?:F\d+_[A-Za-z]+|L\d+)_d\d+", name
            ):
                continue
            bindings[name] = bindings.get(name, 0) + 1
            if original == y.get(key):
                continue
            match = re.fullmatch(
                r"\s*([+-]?(?:\d+(?:\.\d*)?|\.\d+))\s*(mm|deg)?\s*", str(y.get(key))
            )
            check(
                match and match[2] in (None, "deg" if key == "taper" else "mm"),
                "直接編集には mm または deg の数値を指定してください。" + name,
            )
            value = float(match[1])
            check(
                math.isfinite(value) and (key == "taper" or value > 0),
                "寸法の方向と値を確認してください。" + name,
            )
            if negative:
                value = -value
            changes.setdefault(name, []).append(value)
            x[key] = y[key]
    direct = {}
    for name, values in changes.items():
        check(
            len(values) == bindings[name] and all(x == values[0] for x in values),
            "同じ部品の寸法を統一してください。パラメータ "
            + name
            + " で一括変更できます。",
        )
        direct[name] = values[0]
    return direct
