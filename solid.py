"""SolidCraft Link desktop-side conversion and validation."""

import functools
import json
import math
import os
import re
import shutil
import subprocess
import uuid
import zipfile
from pathlib import Path

from library import working
from link import LIB, new_project, read, rpc, write


def check(test, msg):
    if not test:
        raise ValueError(msg)


@functools.lru_cache
def cli():
    if os.getenv("SOLIDCRAFT_CLI"):
        return Path(os.environ["SOLIDCRAFT_CLI"])
    # Prefer the user's installed CLI. A mounted AppImage is also usable without FUSE privileges.
    paths = [LIB / "runtime/usr/bin/solidcraft-cli", shutil.which("solidcraft-cli")]
    saved = LIB / "cli-path"
    if saved.is_file():
        paths.insert(0, saved.read_text().strip())
    paths += sorted(
        Path("/tmp").glob(".mount_solidc*/usr/bin/solidcraft-cli"),
        key=lambda x: x.stat().st_mtime,
        reverse=True,
    )
    for path in paths:
        if not path or not Path(path).is_file():
            continue
        path = Path(path)
        if (
            str(path).startswith("/tmp/")
            and not path.is_relative_to(LIB)
            and (path.stat().st_uid != 0 or not os.path.ismount(path.parents[2]))
        ):
            continue
        p = subprocess.run([path, "--version"], capture_output=True, text=True)
        if p.returncode == 0:
            return path
    raise RuntimeError(
        "solidcraft-cli が起動できません。SolidCraft を開いてから再試行してください。"
    )


def cli_process(args, *, timeout, payload=None, on_wait=None):
    """Monitor only the CLI instance we own. The interactive editor stays open."""
    if on_wait is None:
        return subprocess.run(
            args, input=payload, capture_output=True, text=True, timeout=timeout
        )
    import time
    import signal
    from tempfile import TemporaryFile

    end = time.monotonic() + timeout
    # Retrying communicate after a timeout can leave a partially written
    # stdin pipe open. Large sketch batches must reach EOF even if the CLI
    # spends the first poll interval opening the assembly.
    with TemporaryFile() as stream:
        if payload is not None:
            stream.write(payload.encode("utf-8"))
            stream.seek(0)
        with subprocess.Popen(
            args,
            stdin=stream if payload is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        ) as child:
            try:
                while True:
                    try:
                        stdout, stderr = child.communicate(timeout=0.4)
                        return subprocess.CompletedProcess(
                            args, child.returncode, stdout, stderr
                        )
                    except subprocess.TimeoutExpired:
                        on_wait()
                        if time.monotonic() >= end:
                            raise
            except BaseException:
                if child.poll() is None:
                    try:
                        os.killpg(child.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                child.communicate()
                raise


def run(commands, src=None, dst=None, *, on_wait=None):
    cmd = [cli(), "run", "-", "--quiet", "--results"]
    if src:
        cmd.extend(["--in", src])
    if dst:
        cmd.extend(["--save", dst])
    data = dict(commands=[dict(command=c, params=p) for c, p in commands])
    proc = cli_process(cmd, payload=json.dumps(data), timeout=900, on_wait=on_wait)
    if proc.returncode:
        raise RuntimeError((proc.stderr + " " + proc.stdout[-650:]).strip()[-1250:])
    result = json.loads(proc.stdout)
    for obj in result:
        if isinstance(obj, dict):
            check(
                not obj.get("errors") and not obj.get("conflicts"),
                str(obj.get("errors") or obj.get("conflicts")),
            )
    return result


INSPECT = [
    ("component.list", {}),
    ("joint.list", {}),
    ("parameters.list", {"filter": "user"}),
]


def inspect(src):
    components, joints, params = run(INSPECT, src)
    check(
        not any(v.get("error") for v in params["parameters"]),
        "パラメータのエラーを解決してください。",
    )
    return components["components"], joints, params["parameters"]


def rel_limits(v):
    lo, hi = v["limits"]
    if lo is None or hi is None:
        return None
    return [lo - v["base"], hi - v["base"]]


def convert(folder, data):
    warnings = data["warnings"]
    steps = []
    names = {"": 0}
    for i, part in enumerate(data["parts"]):
        name = (
            re.sub(r"[:/\\\x00-\x1f]", "_", part["name"])[:90].strip()
            + "_"
            + str(i + 1)
        )
        part["sc"] = name
        if part["key"]:
            names[part["key"]] = name + ":1"
        args = dict(
            name=name, path=str(folder / part["step"]), flatten=True, link=False
        )
        if "matrix" in part:
            args["matrix"] = part["matrix"]
        steps.append(("file.insert_step", args))
        steps.append(
            (
                "occurrence.ground",
                dict(occurrence=name + ":1", grounded=part["grounded"]),
            )
        )
    for i, j in enumerate(data["joints"]):
        j["sc"] = j["name"][:86] + "_" + str(i + 1)
        args = dict(type=j["type"], a=names[j["a"]], b=names[j["b"]], name=j["sc"])
        if j["values"]:
            args["at"] = dict(
                occurrence=args["a"] or args["b"], point=j["point"], z=j["axis"]
            )
            args["limits"] = [rel_limits(v) for v in j["values"]]
            if any(v["limits"].count(None) == 1 for v in j["values"]):
                warnings.append(j["name"] + " の片側制限は Fusion 側のみ有効")
        steps.append(("joint.as_built", args))
    for v in data["params"]:
        steps.append(
            (
                "parameters.add",
                dict(name=v["name"], expression=str(v["value"]), unit=v["unit"]),
            )
        )
    baseline = folder / "baseline.sc"
    try:
        result = run(steps + INSPECT, dst=baseline)
    except Exception:
        # Preserve a usable copy when only a joint or parameter cannot map.
        if not (data["joints"] or data["params"]):
            raise
        n = 2 * len(data["parts"])
        good = steps[:n]
        for op, item in zip(steps[n:], data["joints"] + data["params"]):
            try:
                run(good + [op] + INSPECT)
                good.append(op)
            except Exception as err:
                item["skip"] = True
                warnings.append(item["name"] + " を除外 " + str(err)[:150])
        result = run(good + INSPECT, dst=baseline)
    for obj in result:
        warnings.extend(str(s)[:180] for s in obj.get("warnings", []))
    count = sum(len(c["bodies"]) for c in result[-3]["components"])
    data["importedBodies"] = count
    check(count > 0, "ボディが読み込めません。")
    if count != data["stats"]["bodies"]:
        warnings.append(
            "ボディ数が異なります。Fusion %d / SC %d" % (data["stats"]["bodies"], count)
        )
    data["mapped"] = len(result[-2]["joints"])
    expected = data["stats"]["joints"] + data["stats"]["asBuilt"]
    if expected != data["mapped"]:
        warnings.append(
            "ジョイント数が異なります。Fusion %d / SC %d" % (expected, data["mapped"])
        )
    write(folder / "fusion.json", data)
    shutil.copyfile(baseline, folder / "model.sc")
    return folder


def pull(version=None, local=None):
    folder = new_project()
    if local:
        shutil.copyfile(local, folder / "input.f3d")
    data = rpc("pull", project=folder.name, version=version, local=bool(local))
    if local:
        data["name"] = Path(local).stem
    write(folder / "fusion.json", data)
    return convert(folder, data)


def independent(path):
    folder = new_project()
    if path.suffix.lower() in (".f3d", ".f3z"):
        binary = LIB / "dutchman"
        source = folder / ("input" + path.suffix.lower())
        shutil.copyfile(path, source)
        env = dict(os.environ, SOLIDCRAFT_CLI=str(cli()))
        p = subprocess.run(
            [
                binary,
                "convert",
                source,
                folder / "model.sc",
                "--preset",
                "standard",
                "--json",
            ],
            capture_output=True,
            text=True,
            env=env,
            timeout=1800,
        )
        (folder / "dutchman.json").write_text(p.stdout, encoding="utf8")
        check((folder / "model.sc").exists(), p.stderr[-650:] or p.stdout[-500:])
        notes = [
            "Dutchman 変換。履歴やジョイントが欠ける場合があります。dutchman.json を確認してください。"
        ]
    else:
        shutil.copyfile(path, folder / "model.sc")
        notes = []
    _, j, _ = inspect(folder / "model.sc")
    write(
        folder / "fusion.json",
        dict(name=path.stem, native=False, warnings=notes, mapped=len(j["joints"])),
    )
    return folder


def signature(path):
    with zipfile.ZipFile(path) as z:
        doc = json.loads(z.read("document.json"))
        blobs = {
            f.filename: f.CRC for f in z.infolist() if f.filename.startswith("blobs/")
        }
    for k in (
        "name",
        "next_id",
        "camera",
        "view",
        "thumbnail",
        "active_component",
        "selection",
    ):
        doc.pop(k, None)
    doc["explicit_dimensions"] = [v for v in doc.pop("params", []) if v.get("model")]
    for o in doc.get("occurrences", []):
        o.pop("transform", None)
    for j in doc.get("assembly", {}).get("joints", []):
        for k in ("values", "limits", "visible"):
            j.pop(k, None)
    return doc, blobs


def plan_changes(folder, source, info):
    baseline = folder / "baseline.sc"
    check(
        info.get("native") and baseline.exists(),
        "元の F3D を利用できません。新規作成を選んでください。",
    )
    check(
        signature(baseline) == signature(source),
        "形状・構成または対応外の設定が変わっています。「形状から新規 F3D」を使用してください。",
    )
    components, joints, params = inspect(source)
    lookup = {j["name"]: j for j in joints["joints"]}
    changes = dict(joints=[], params=[])
    replay = []
    for j in info["joints"]:
        if j.get("skip") or not j["values"]:
            continue
        sc = lookup[j["sc"]]
        limits = []
        changed = False
        check(len(sc["values"]) == len(j["values"]), "自由度が異なります。")
        for v, s in zip(j["values"], sc["values"]):
            v["target"] = v["base"] + s["value"]
            bounds = v["limits"]
            original = rel_limits(v)
            if (s["limits"] is None) != (original is None) or (
                original
                and s["limits"]
                and any(abs(x - y) > 1e-6 for x, y in zip(s["limits"], original))
            ):
                bounds = (
                    [v["base"] + x for x in s["limits"]]
                    if s["limits"]
                    else [None, None]
                )
                changed = True
            lo, hi = bounds
            check(
                (lo is None or lo - 1e-6 <= v["target"])
                and (hi is None or v["target"] <= hi + 1e-6),
                "Fusion の可動範囲外 " + j["name"],
            )
            limits.append(bounds)
            changed |= abs(s["value"]) > 1e-7
        if changed:
            j["limits"] = limits
            changes["joints"].append(j)
            replay.extend(
                [
                    (
                        "joint.edit",
                        dict(joint=j["sc"], limits=[s["limits"] for s in sc["values"]]),
                    ),
                    (
                        "joint.drive",
                        dict(joint=j["sc"], values=[s["value"] for s in sc["values"]]),
                    ),
                ]
            )
    vs = {v["name"]: v for v in info["params"] if not v.get("skip")}
    extras = info.get("importedParams", {})
    check(
        set(vs) | set(extras) == {s["name"] for s in params},
        "追加・削除した変数は新規 F3D で出力してください。",
    )
    for s in params:
        if s["name"] in extras:
            check(
                s["expression"] == extras[s["name"]],
                "変換で追加した寸法は元の F3D へ反映できません。",
            )
            continue
        v = vs[s["name"]]
        check(v["unit"] == s["unit"], "変数の単位が変わっています。")
        if abs(s["value"] - v["value"]) > 1e-7:
            v["value"] = s["value"]
            changes["params"].append(v)
    expected = run(replay + INSPECT, baseline)[-3]["components"]
    for e, c in zip(expected, components):
        for a, b in zip(e["occurrences"], c["occurrences"]):
            check(
                all(
                    abs(x - y) < 1e-5
                    for u, v in zip(a["transform"], b["transform"])
                    for x, y in zip(u, v)
                ),
                "ジョイントの駆動で再現できない配置変更があります。",
            )
    return changes


def prepare_rebuild(build, src, export_step=True):
    components, joints, params = inspect(src)
    containers = [
        c["id"] for c in components if c["id"] and not c["bodies"] and c["children"]
    ]
    if (
        export_step
        and len(containers) == 1
        and len(next(c for c in components if c["id"] == containers[0])["occurrences"])
        == 1
    ):
        components = [c for c in components if c["id"] != containers[0]]
        for c in components:
            if c["parent"] in containers:
                c["parent"] = 0
    check(not joints["links"], "モーションリンクは再構築できません。")
    model = dict(parts=[], joints=[], params=[])
    exports = []
    for c in components:
        if not c["id"] and not c["bodies"]:
            continue
        check(
            c["bodies"]
            and (not c["id"] or len(c["occurrences"]) == 1 and c["parent"] == 0),
            "部品ごとに独立した単一階層の設計に対応します。空部品・多重配置・入れ子を確認してください。",
        )
        o = c["occurrences"][0] if c["id"] else dict(id=0, grounded=True)
        model["parts"].append(
            dict(
                id=o["id"],
                name=c["name"] if c["id"] else "Root",
                count=len(c["bodies"]),
                grounded=o["grounded"],
            )
        )
        exports.append(
            (
                "file.export_step",
                dict(
                    path=str(build / (str(len(exports)) + ".step")), bodies=c["bodies"]
                ),
            )
        )
    check(exports, "出力できる部品がありません。")
    ids = {x["id"] for x in model["parts"]}
    for j in joints["joints"]:
        check(
            not j["suppressed"]
            and j["type"] in ("rigid", "revolute", "slider", "cylindrical"),
            "未対応または抑制中のジョイント " + j["name"],
        )
        for key in ("a", "b"):
            if j[key] == 0 and 0 not in ids:
                # A root reference requires an actual grounded occurrence in Fusion.
                model["anchor"] = True
            else:
                check(j[key] in ids, "部品参照を解決できません。")
        limits = [
            [n - v["value"] for n in v["limits"]] if v["limits"] else None
            for v in j["values"]
        ]
        model["joints"].append(
            dict(
                a=j["a"],
                b=j["b"],
                name=j["name"],
                type=j["type"],
                point=j["frame_a"]["origin"],
                axis=j["frame_a"]["z"],
                limits=limits,
            )
        )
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
    if export_step:
        run(exports, src)
    write(build / "model.json", model)
    return model


def prepare(folder, mode, build=None):
    if build is None:
        build = folder / uuid.uuid4().hex
        build.mkdir()
        shutil.copyfile(working(folder), build / "source.sc")
    src = build / "source.sc"
    if read(folder / "fusion.json").get("assembly"):
        from assembly import check_sc

        check(
            mode == "patch",
            "複雑なアセンブリは「編集を F3D に反映」を使用してください。",
        )
        try:
            changes = check_sc(folder, src)
        except ValueError:
            from native import changes_for

            check(
                (folder / "base.f3d").is_file(),
                "外部参照設計を単独 F3D に反映できません。",
            )
            changes, detail = changes_for(folder, src)
            write(build / "changes.json", changes)
            return build, detail
        write(build / "changes.json", changes)
        return build, "元の履歴と拘束をコピーに保持します。\n" + (
            "\n".join(x["old"] + " → " + x["new"] for x in changes)
            or "変更はありません。"
        )
    if mode == "patch":
        changes = plan_changes(folder, src, read(folder / "fusion.json"))
        write(build / "changes.json", changes)
        detail = [
            "%s → %s %s" % (v["name"], v["value"], v["unit"]) for v in changes["params"]
        ]
        detail += [
            "%s → %s"
            % (j["name"], ", ".join("%.5g" % v["target"] for v in j["values"]))
            for j in changes["joints"]
        ]
        return (
            build,
            "元の F3D のコピーに適用します。変更した変数は数値になり、元の式を置き換えます。\n"
            + ("\n".join(detail) or "変更はありません。"),
        )
    model = prepare_rebuild(build, src, mode != "history")
    if mode == "history":
        history_spec(build, src, model)
        return (
            build,
            "履歴 %d 件を Fusion のフィーチャーに変換します。寸法式や拘束は対応範囲のみ再構築します。"
            % (len(model["features"])),
        )
    return (
        build,
        "部品 %d 件、ジョイント %d 件を再構築します。\nFusion の元履歴・外部リンクは引き継ぎません。現在の姿勢が新しいゼロ点です。"
        % (len(model["parts"]), len(model["joints"])),
    )


def finish(build, mode, embed):
    if mode == "patch" and read(build.parent / "fusion.json").get("assembly"):
        mode = (
            "native_edit"
            if isinstance(read(build / "changes.json"), dict)
            else "archive"
        )
    result = rpc(
        "rebuild" if mode == "history" else mode,
        project=build.parent.name,
        build=build.name,
        embed=embed,
    )
    if mode == "archive":
        from assembly import verify

        result = verify(build, embed)
    if mode == "native_edit":
        from native import confirm_edit

        result = confirm_edit(build, embed)
    result.update(mode=mode, build=build.name, embed=embed)
    write(build / "verified.json", result)
    write(build.parent / "latest.json", result)
    return result


def prepare_features(features, d):
    for f in features:
        check(
            f["type"]
            in (
                "box",
                "cylinder",
                "hole",
                "fillet",
                "sketch",
                "extrude",
                "chamfer",
                "loft",
                "revolve",
                "sweep",
                "pattern",
                "shell",
                "move",
                "mirror",
                "remove",
            )
            and not f.get("suppressed"),
            "未対応の履歴 "
            + f["name"]
            + " ("
            + f["type"]
            + ")。形状で出力し、SC を埋め込めます。",
        )
    for feat in features:
        if feat["type"] == "sketch":
            used = {c.get("param") for c in feat["sketch"].get("constraints", [])}
            feat["expressions"] = {
                p["name"]: p["expr"]
                for p in d.get("params", [])
                if p["name"] in used and not re.search(r"\bd[0-9]+\b", p["expr"])
            }


def history_spec(build, src, model):
    with zipfile.ZipFile(src) as z:
        d = json.loads(z.read("document.json"))
    check(d.get("units", "mm") == "mm", "履歴再構築は mm の設計で使用できます。")
    features = d["features"]
    check(features, "履歴がありません。")
    # Dutchman keeps an inactive imported body as an emergency reference.
    features = [
        f
        for f in features
        if not (
            f["type"] == "import"
            and f.get("suppressed")
            and f.get("name") == "Original geometry (imported)"
        )
    ]
    check(features, "有効な加工がありません。")
    if features[0]["type"] == "import" and not features[0].get("suppressed"):
        base = features[0]
        blob = base.get("step_blob", "")
        names = base.get("body_names", [])
        check(
            len(features) > 1
            and len(names) == 1
            and not base.get("component")
            and not d.get("occurrences")
            and re.fullmatch(r"blobs/[0-9a-f]{64}\.step", blob)
            and not base.get("components"),
            "単一の基準ソリッドを確認できません。",
        )
        import hashlib

        with zipfile.ZipFile(src) as z:
            raw = z.read(blob)
        check(
            blob == "blobs/" + hashlib.sha256(raw).hexdigest() + ".step",
            "基準ソリッドが一致しません。",
        )
        (build / "seed.step").write_bytes(raw)
        model["seed"] = names[0]
        features = features[1:]
        # SC stores extrusion of a face as an auto-projected sketch and its
        # only linked region. Fusion accepts the actual planar face directly.
        for sketch, extrude in zip(features, features[1:]):
            if not (
                sketch["type"] == "sketch"
                and extrude["type"] == "extrude"
                and extrude.get("sketch") == sketch["id"]
                and extrude.get("profiles", {}).get("type") == "linked_faces"
            ):
                continue
            plane = sketch["plane"]
            links = sketch["sketch"].get("links", [])
            regions = extrude["profiles"].get("links", [])
            check(
                plane.get("type") == "face"
                and plane.get("at")
                and len(links) == len(regions) == 1
                and links[0].get("auto_face")
                and not sketch["sketch"].get("constraints")
                and all(
                    c.get("link") == regions[0] for c in sketch["sketch"]["curves"]
                ),
                "押し出し元の投影面を確認してください。",
            )
            sketch["importFace"] = plane["at"]
            extrude["importProfile"] = True
    prepare_features(features, d)
    occs = {o["id"]: o for o in d.get("occurrences", [])}
    for part in model["parts"]:
        o = occs.get(part["id"])
        part.update(
            component=o["component"] if o else 0,
            transform=o["transform"] if o else None,
        )
    model.update(features=features, history=True)
    proc = subprocess.run(
        [cli(), "eval", src], capture_output=True, text=True, check=True
    )
    bodies = json.loads(proc.stdout)["bodies"]
    check(all(b["closed"] for b in bodies), "閉じていないボディが含まれています。")
    model["measure"] = [dict(volume=b["volume_mm3"], bbox=b["bbox"]) for b in bodies]
    write(build / "model.json", model)


def measures(src, *, on_wait=None):
    p = cli_process([cli(), "eval", src], timeout=600, on_wait=on_wait)
    p.check_returncode()
    return json.loads(p.stdout)["bodies"]


def same_solids(first, second, *, on_wait=None):
    remaining = measures(second, on_wait=on_wait)
    for a in measures(first, on_wait=on_wait):

        def match(b):
            return (
                a["closed"] == b["closed"]
                and math.isclose(
                    a["volume_mm3"], b["volume_mm3"], rel_tol=1e-4, abs_tol=0.001
                )
                and all(
                    abs(x - y) < 0.01
                    for key in ("min", "max")
                    for x, y in zip(a["bbox"][key], b["bbox"][key])
                )
            )

        idx = next((i for i, b in enumerate(remaining) if match(b)), None)
        if idx is None:
            return False
        remaining.pop(idx)
    return not remaining


def history_import(folder, embedded=False):
    info = read(folder / "fusion.json")
    out = independent(folder / ("embedded.sc" if embedded else "base.f3d"))
    meta = read(out / "fusion.json")
    meta["name"] = info["name"] + (" • SC 原本" if embedded else " • 履歴")
    notes = meta["warnings"]
    if embedded:
        notes.append(
            "F3D に保存した時点の SC 原本です。Fusion での後続編集は含みません。"
        )
    else:
        report = read(out / "dutchman.json")
        mapped = sum(
            f.get("status") == "mapped"
            for f in (report.get("history") or {}).get("features", [])
        )
        reason = (report.get("verification") or {}).get("reason")
        meta["featureCount"] = mapped
        if reason:
            notes.append(str(reason)[:700])
    try:
        check(
            same_solids(folder / "baseline.sc", out / "model.sc"),
            "元の設計と外形・体積が異なります。",
        )
        if not embedded and info["joints"]:
            components, joints, _ = inspect(out / "model.sc")
            occ = {o["name"]: o for c in components for o in c["occurrences"]}
            check(
                not joints["links"]
                and len(info["joints"])
                == info["stats"]["joints"] + info["stats"]["asBuilt"],
                "対応外のジョイントまたはリンクがあります。",
            )
            refs = {"": 0}
            steps = [("joint.delete", dict(joint=j["id"])) for j in joints["joints"]]
            for part in info["parts"]:
                if not part["key"]:
                    continue
                name = part["key"]
                check(name in occ, "部品名の照合失敗 " + name)
                o = occ[name]
                refs[name] = o["id"]
                if o["grounded"] != part["grounded"]:
                    steps.append(
                        (
                            "occurrence.ground",
                            dict(occurrence=o["id"], grounded=part["grounded"]),
                        )
                    )
            for j in info["joints"]:
                a, b = refs[j["a"]], refs[j["b"]]
                args = dict(name=j["sc"], type=j["type"], a=a, b=b)
                if j["values"]:
                    args.update(
                        at=dict(occurrence=a or b, point=j["point"], z=j["axis"]),
                        limits=[rel_limits(v) for v in j["values"]],
                    )
                steps.append(("joint.as_built", args))
            test = out / "combined.sc"
            run(steps + INSPECT, out / "model.sc", test)
            check(
                same_solids(folder / "baseline.sc", test),
                "ジョイント復元で配置が変わりました。",
            )
            _, joints, _ = inspect(test)
            check(
                len(joints["joints"]) == len(info["joints"]),
                "ジョイント数が一致しません。",
            )
            (out / "model.sc").rename(out / "dutchman.sc")
            test.rename(out / "model.sc")
            meta["mapped"] = len(joints["joints"])
            meta["combined"] = True
        meta["measured"] = True
        if (
            not embedded
            and info["native"]
            and (
                meta.get("combined")
                or not info["stats"]["joints"] + info["stats"]["asBuilt"]
            )
        ):
            # Keep the original Fusion timeline available for edits after the history import.
            _, _, converted = inspect(out / "model.sc")
            scparams = {v["name"]: v for v in converted}
            supported = [
                v
                for v in info["params"]
                if v["name"] in scparams
                and scparams[v["name"]]["unit"] == v["unit"]
                and abs(scparams[v["name"]]["value"] - v["value"]) < 1e-7
            ]
            for v in supported:
                v.pop("skip", None)
            for j in info["joints"]:
                j.pop("skip", None)
            meta.update(
                native=True,
                combined=True,
                joints=info["joints"],
                parts=info["parts"],
                stats=info["stats"],
                params=supported,
                importedParams={
                    v["name"]: v["expression"]
                    for v in converted
                    if v["name"] not in {k["name"] for k in supported}
                },
            )
            shutil.copyfile(folder / "base.f3d", out / "base.f3d")
            shutil.copyfile(out / "model.sc", out / "baseline.sc")
    except Exception as exc:
        notes.insert(0, "照合未完了。元の変換結果を保持しました。" + str(exc)[:200])
    write(out / "fusion.json", meta)
    return out
