"""Compare a Dutchman SC edit to an independent replay before changing a native copy."""

import hashlib
import math
import re
from assembly import document
from link import read, write
from solid import INSPECT, check, measures, run, signature


def shape(path):
    rows = measures(path)
    check(
        rows and all(b.get("closed") and b.get("volume_mm3") is not None for b in rows),
        "閉じたソリッドを確認してください。",
    )
    return [dict(volume=b["volume_mm3"], bbox=b["bbox"]) for b in rows]


def numbers(path):
    result = run(
        [
            ("parameters.list", dict(filter="model")),
            ("parameters.list", dict(filter="user")),
        ],
        path,
    )
    return {x["name"]: x for group in result for x in group["parameters"]}


def compare(a, b):
    if a == b:
        return True
    if isinstance(a, (float, int)) and isinstance(b, (float, int)):
        return math.isclose(a, b, abs_tol=1e-8, rel_tol=1e-10)
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(compare(x, y) for x, y in zip(a, b))
    if isinstance(a, dict) and isinstance(b, dict):
        return a.keys() == b.keys() and all(compare(v, b[k]) for k, v in a.items())
    return False


def plan_part(f, b):
    original = f / "input.f3d"
    check(
        hashlib.sha256(original.read_bytes()).hexdigest()
        == read(f / "fusion.json")["sourceSHA256"],
        "取得時の F3D が変わっています。",
    )
    base = b / "normalized.sc"
    src = b / "source.sc"
    neutral = f / "baseline.sc"
    run(INSPECT, neutral if neutral.is_file() else f / "model.sc", base)
    old, now = document(base), document(src)
    check(
        not old.get("occurrences") and not now.get("occurrences"),
        "部品の構成が変わりました。",
    )
    from solid import prepare_features

    count = len(old["features"])
    check(count <= len(now["features"]), "元の履歴が削除されました。")
    additions = now["features"][count:]
    prepare_features(additions, now)
    check(not any(x.get("component") for x in additions), "別部品の追加加工です。")
    before = numbers(base)
    after = numbers(src)
    params = {x["name"]: x for x in old.get("params", [])}
    commands = []
    changes = {}

    def put(name, target):
        v = before[name]
        unit = v["unit"]
        check(
            unit in ("mm", "deg", "unitless", "")
            and math.isfinite(target)
            and name not in changes,
            "複数の寸法に影響する編集です。",
        )
        scale = {"mm": 10, "deg": 180 / math.pi, "unitless": 1, "": 1}[unit]
        changes[name] = dict(
            unit=unit or "unitless", base=v["value"] / scale, target=target / scale
        )

    for p in now.get("params", []):
        name = p["name"]
        if name not in params or p["expr"] == params[name]["expr"]:
            continue
        check(
            name in after and name in before and params[name]["unit"] == p["unit"],
            "寸法の単位を確認してください。",
        )
        put(name, after[name]["value"])
        commands.append(("parameters.change", dict(name=name, expression=p["expr"])))
    for x, y in zip(old["features"], now["features"]):
        check(x["type"] == y["type"] and x["id"] == y["id"], "加工の順序が異なります。")
        for key in ("distance", "taper", "radius", "height", "diameter"):
            k = "extent" if "extent" in x and key in ("distance", "taper") else None
            u, v = (x.get(k, {}), y.get(k, {})) if k else (x, y)
            if key not in u or u[key] == v.get(key):
                continue
            match = re.fullmatch(r"(?:abs\((d\d+)\)|(d\d+))", str(u[key]))
            val = re.fullmatch(
                r"\s*([+-]?(?:\d+\.?\d*|\.\d+))\s*(mm|deg)?\s*", str(v.get(key))
            )
            if (
                not match
                and val
                and val[2] in (None, "mm")
                and (x["type"], key) in {("fillet", "radius"), ("chamfer", "distance")}
            ):
                literal = re.fullmatch(r"([0-9.]+)\s*mm", str(u[key]))
                check(literal and float(val[1]) > 0, "加工寸法を確認してください。")
                selector = dict(
                    name=re.sub(r" \(\d+\)$", "", x["name"]),
                    type=x["type"].capitalize() + "Feature",
                )
                changes["feature-" + str(x["id"])] = dict(
                    unit="mm",
                    base=float(literal[1]) / 10,
                    target=float(val[1]) / 10,
                    feature=selector,
                )
                commands.append(
                    ("timeline.edit", dict(feature=x["id"], set={key: v[key]}))
                )
                continue
            check(match and val, "この寸法は式で制御されています。")
            name = match[1] or match[2]
            check(
                name in before and val[2] in (None, before[name]["unit"]),
                "元寸法を特定できません。",
            )
            value = float(val[1])
            if match[1]:
                check(value > 0, "長さは正の値にしてください。")
                value = math.copysign(value, before[name]["value"])
            put(name, value)
            commands.append(
                (
                    "timeline.edit",
                    dict(feature=x["id"], set={k: v} if k else {key: v[key]}),
                )
            )
    check(changes or additions, "元の寸法に対応する変更がありません。")
    replay = b / "replayed.sc"
    run(commands + INSPECT, base, replay)
    expected = document(replay)
    new_params = []
    if additions:
        now["features"] = now["features"][:count]
        extras = [p for p in now.get("params", []) if p["name"] not in params]
        for p in extras:
            if p.get("model"):
                continue
            value = after[p["name"]]
            check(
                value["unit"] in ("mm", "deg", "unitless", ""), "未対応のパラメータ単位"
            )
            new_params.append(
                dict(name=p["name"], value=value["value"], unit=value["unit"])
            )
        if "params" in now:
            now["params"] = [p for p in now["params"] if p["name"] in params]
            if not now["params"] and "params" not in expected:
                now.pop("params")
        for item in (now, expected):
            for k in ("next_id", "next_component_color_index"):
                item.pop(k, None)
    for item in (now, expected):
        for key in (
            "name",
            "view",
            "camera",
            "selection",
            "active_component",
            "visibility",
            "thumbnail",
        ):
            item.pop(key, None)
    check(
        compare(expected, now) and signature(replay)[1] == signature(src)[1],
        "寸法変更以外の編集があります。",
    )
    write(
        b / "part.json",
        dict(
            changes=changes,
            before=shape(base),
            after=shape(src),
            additions=additions,
            newParams=new_params,
        ),
    )
    return changes


def tree_spec(b):
    """Export one unplaced STEP per definition and keep the occurrence graph."""
    import json, zipfile
    from solid import inspect

    src = b / "source.sc"
    d = document(src)
    check(
        not any(
            f.get("type") == "mesh_import" and not f.get("suppressed")
            for f in d.get("features", [])
        ),
        "メッシュを含むため正確な F3D を生成できません。SC は保存済みです。",
    )
    comps, joints, params = inspect(src)
    check(not joints["links"], "モーションリンクを含む設計は SC のまま保持しました。")
    measure = shape(src)
    nodes = d.get("occurrences", [])
    ids = {o["id"] for o in nodes}
    defs = {}
    for c in comps:
        defs[str(c["id"])] = dict(name=c["name"], count=len(c["bodies"]))
    unique = {}
    for o in nodes:
        unique.setdefault(o["component"], o)
    check(set(unique) == {c["id"] for c in comps if c["id"]}, "未配置部品があります。")
    model = dict(parts=defs, nodes=nodes, joints=[], measure=measure, params=[])
    for v in params:
        check(
            v["unit"] in ("mm", "deg", "unitless", ""),
            "未対応の変数単位 " + str(v["unit"]),
        )
        model["params"].append(
            dict(
                name=v["name"],
                value=v["value"],
                unit="" if v["unit"] == "unitless" else v["unit"],
            )
        )
    for j in joints["joints"]:
        check(
            not j["suppressed"]
            and j["type"] in ("rigid", "revolute", "slider", "cylindrical"),
            "未対応のジョイント " + j["name"],
        )
        check(
            all(j[k] in ids | {0} for k in ("a", "b")),
            "ジョイント接続先を確認してください。",
        )
        model["joints"].append(
            dict(
                a=j["a"],
                b=j["b"],
                name=j["name"],
                type=j["type"],
                point=j["frame_a"]["origin"],
                axis=j["frame_a"]["z"],
                limits=[
                    [n - v["value"] if n is not None else None for n in v["limits"]]
                    if v["limits"]
                    else None
                    for v in j["values"]
                ],
            )
        )
    for key in ("links", "assembly", "selection"):
        d.pop(key, None)
    if nodes:
        d["occurrences"] = [
            dict(
                o,
                transform=[[float(a == c) for a in range(4)] for c in range(4)],
                grounded=True,
            )
            for o in unique.values()
        ]
    local = b / "unplaced.sc"
    with (
        zipfile.ZipFile(src) as z,
        zipfile.ZipFile(local, "x", zipfile.ZIP_DEFLATED, compresslevel=2) as out,
    ):
        for n in z.namelist():
            if n.startswith("blobs/") or n == "container.json":
                out.writestr(n, z.read(n))
        out.writestr("document.json", json.dumps(d, ensure_ascii=False))
    commands = []
    for c in comps:
        if not c["bodies"]:
            continue
        key = c["id"]
        check(type(key) == int and key >= 0, "部品番号を確認してください。")
        commands.append(
            (
                "file.export_step",
                dict(path=str(b / (str(key) + ".step")), bodies=c["bodies"]),
            )
        )
    check(commands, "ソリッドがありません。")
    run(commands, local)
    write(b / "model.json", model)
    return model
