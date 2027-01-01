"""Index operands at their actual Fusion timeline marker, including retired instances."""

from collections import defaultdict, Counter
import re
import shutil
import hashlib

from link import LIB, read, write, rpc, new_project
from solid import check


def current(op):
    return bool(
        op["links"] or op["features"] or any(d.get("scParam") for d in op["dimensions"])
    )


def candidates(data):
    return [
        x["index"]
        for x in data["operations"]
        if (not current(x) or any(v["mesh"] for v in x.get("imports", [])))
        and not x["suppressed"]
        and not x.get("frame")
    ]


def collect(stage, indices, progress, cancelled, version=None):
    if not indices and not version:
        return
    last = None

    def observe():
        nonlocal last
        if cancelled():
            (stage / "receive.stop").touch(exist_ok=True)
        message = stage / "receive.json"
        if message.is_file():
            now = read(message)
            if now != last:
                progress(now)
                last = now

    progress("未保存の複製で操作時点の形状を確認中")
    count = rpc(
        "operation_frames",
        project=stage.name,
        indices=indices,
        version=version,
        watchReceive=True,
        on_wait=observe,
        timeout=2400,
    )
    if not cancelled():
        check(count == len(indices), "過去の操作の照合が途中で止まりました。")


def describe(record):
    t = record["type"]
    if record.get("error"):
        return
    if t == "Snapshot":
        if record.get("positions"):
            counts = Counter(x[0] for x in record["positions"])
            skipped = sum(n for n in counts.values() if n > 1)
            note = f"（同名 {skipped} 件を除外）" if skipped else ""
            return f"位置記録　{len(record['positions'])} 配置" + note
    elif t == "Occurrence":
        changes = record.get("changes", [])
        if changes:
            row = min(changes, key=lambda x: x["path"].count("+"))
            action = (
                "削除前"
                if row["after"] is None
                else "作成時"
                if row["before"] is None
                else "移動"
            )
            return action + "　" + row["path"]
    elif t in ("Joint", "AsBuiltJoint"):
        if record.get("a") and record.get("b"):
            return record["a"] + " ⇄ " + record["b"]
    elif t == "Sketch":
        if record.get("curves") or record.get("points"):
            return f"スケッチ　曲線 {record['curves']} 本・点 {record['points']} 個"
    elif t == "MoveFeature" and record.get("transform"):
        m = record["transform"]
        return "移動量 (mm)　" + ", ".join(f"{10 * m[k]:.6g}" for k in (3, 7, 11))
    elif record.get("bodies") and (record.get("root") or record.get("owners")):
        return (
            (record["owners"][0] if record["owners"] else "ルート")
            + "　"
            + ", ".join(record["bodies"])
        )


def bind(data, frames):
    # A component can be instanced many times. Track each lifetime by path AND
    # component identity, never just an occurrence name or a later path reuse.
    created = {}
    removed = {}
    base = defaultdict(list)
    for x in data["operations"]:
        i = x["index"]
        record = frames.get(str(i), {})
        if record.get("type") != x["type"]:
            continue
        label = describe(record)
        if not label:
            continue
        x["frame"] = dict(label=label)
        if x["type"] == "BaseFeature":
            base[record["component"]].append(i)
        for row in record.get("changes", []):
            key = row["path"], row["component"]
            if row["before"] is None:
                created[key] = i
            elif row["after"] is None and key in created:
                first = created.pop(key)
                removed[first] = i
                removed[i] = first
    for x in data["operations"]:
        i = x["index"]
        if "frame" not in x:
            continue
        frame = x["frame"]
        record = frames[str(i)]
        if i in removed:
            frame["pair"] = removed[i]
            frame["label"] += f"　↔ 操作 {removed[i] + 1}"
        typ = x["type"]
        if typ == "Occurrence":
            shapes = []
            source = i if record.get("steps") else removed.get(i)
            final = frames.get(str(source), {})
            if not final.get("geometryError"):
                for change in record["changes"]:
                    cid = change["component"]
                    if any(x["component"] == cid for x in final.get("steps", [])):
                        shapes.append([source, change])
                    elif len(base[cid]) == 1 and frames[str(base[cid][0])].get("steps"):
                        shapes.append([base[cid][0], change])
            if shapes:
                frame["placements"] = shapes
                frame["copy"] = "当時の配置"
                frame["label"] += f"　形状 {len(shapes)} 配置（削除前または基準形状）"
        elif typ == "Snapshot" and data.get("canPosition", True):
            frame["copy"] = "位置記録"
        elif (
            typ in ("Joint", "AsBuiltJoint")
            and record.get("kind") == "rigid"
            and len(record.get("ends", [])) == len(record.get("steps", [])) == 2
        ):
            frame["copy"] = "剛性ジョイント"
        elif (
            typ == "Sketch"
            and record.get("geometry")
            and all(
                c["type"] in ("SketchLine", "SketchCircle", "SketchArc")
                for c in record["geometry"]
            )
        ):
            frame["copy"] = "スケッチ形状"
        elif can_replay(record):
            frame["copy"] = "移動" if typ == "MoveFeature" else "押し出し"
            prior = frames.get(str(i - 1), {})
            if (
                record.get("component")
                and record["component"] == prior.get("component")
                and can_replay(prior)
                and record.get("bodies") == prior.get("bodies")
                and i > 0
                and "frame" in data["operations"][i - 1]
            ):
                frame["start"] = data["operations"][i - 1]["frame"].get("start", i - 1)
                frame["copy"] += f"までの {i - frame['start'] + 1} 工程"
        elif any(st["slot"] == 0 for st in record.get("steps", [])):
            frame["copy"] = "取込形状"
    return data


def store_assets(stage, *, fresh=False):
    from auto_export import digest
    import json
    from tempfile import TemporaryDirectory
    from pathlib import Path

    files = {}
    for path in stage.iterdir():
        if (
            re.fullmatch(r"frames\.json|frame-\d+-\d+\.step", path.name)
            and not path.is_symlink()
            and path.is_file()
        ):
            files[path.name] = digest(path)
    if fresh:
        # A new conversion must never open an older bundle, even for identical data.
        return dict(files=files, stage=stage)
    folder = (
        LIB
        / "operation-index"
        / hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()
    )
    if not folder.is_dir():
        folder.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with TemporaryDirectory(dir=folder.parent) as tmp:
            part = Path(tmp) / "assets"
            part.mkdir(mode=0o700)
            for name in files:
                shutil.copyfile(stage / name, part / name)
            part.rename(folder)
    return dict(id=folder.name, files=files)


def asset(data, name):
    from auto_export import digest

    from pathlib import Path

    ref = data["assets"]
    local = ref.get("stage")
    # Only in-memory Paths are accepted. A persisted index cannot redirect reads.
    check(
        (
            isinstance(local, Path)
            or (local is None and re.fullmatch("[0-9a-f]{64}", ref["id"]))
        )
        and re.fullmatch(r"frames\.json|frame-\d+-\d+\.step", name),
        "操作ファイルの名前が不正です。",
    )
    path = (local or LIB / "operation-index" / ref["id"]) / name
    check(
        not path.is_symlink()
        and path.is_file()
        and digest(path) == ref["files"].get(name),
        "操作データを再取得してください。",
    )
    return path


def sketch_commands(r, name):
    import numpy as np

    m = np.array(r["plane"]).reshape(4, 4)
    plane = dict(
        origin=(10 * m[:3, 3]).tolist(),
        x_dir=m[:3, 0].tolist(),
        y_dir=m[:3, 1].tolist(),
    )
    yield "sketch.create", dict(plane=plane, name=name)
    ids = Counter()
    fixed = []
    for c in r["geometry"]:
        prefix = {"SketchLine": "l", "SketchCircle": "c", "SketchArc": "a"}.get(
            c["type"]
        )
        ids[prefix] += 1
        if c.get("fixed") or c.get("projected"):
            fixed.append(f"{prefix}{ids[prefix]}")
        kwargs = dict(construction=c["construction"])

        def xy(k):
            xyz = c[k]
            check(abs(xyz[2]) < 1e-6, "立体スケッチは平面に変換できません。")
            return xyz[:2]

        if c["type"] == "SketchLine":
            yield (
                "sketch.line",
                dict(
                    points=[xy("startSketchPoint"), xy("endSketchPoint")],
                    infer=False,
                    **kwargs,
                ),
            )
        elif c["type"] == "SketchCircle":
            yield (
                "sketch.circle.center",
                dict(center=xy("centerSketchPoint"), radius=c["radius"], **kwargs),
            )
        elif c["type"] == "SketchArc":
            yield (
                "sketch.arc.three_point",
                dict(
                    start=xy("startSketchPoint"),
                    through=xy("mid"),
                    end=xy("endSketchPoint"),
                    **kwargs,
                ),
            )
        else:
            raise ValueError("未対応の曲線です。")
    if fixed:
        yield "sketch.constraint.fix", dict(entities=fixed, fixed=True)
    yield "sketch.finish", {}


def piece_file(rows, path):
    """Build independent SC components from historical, definition-local STEP solids."""
    from assembly import mat
    import json, zipfile

    model = dict(
        format="solidcraft/101",
        name="Operation",
        units="mm",
        components=[],
        occurrences=[],
        features=[],
        params=[],
        next_id=1,
    )
    ids = {}
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as z:
        for key, pose, src, bodies in rows:
            cid = model["next_id"]
            model["next_id"] += 3
            raw = src.read_bytes()
            blob = "blobs/" + hashlib.sha256(raw).hexdigest() + ".step"
            if blob not in z.NameToInfo:
                z.writestr(blob, raw)
            title = key.rpartition("+")[2]
            model["components"].append(dict(id=cid, name=title, parent=0))
            model["features"].append(
                dict(
                    type="import",
                    id=cid + 1,
                    component=cid,
                    name=title,
                    file=src.name,
                    step="",
                    step_blob=blob,
                    body_names=[f"{v} [{cid}.{k}]" for k, v in enumerate(bodies)],
                    suppressed=False,
                )
            )
            model["occurrences"].append(
                dict(
                    component=cid,
                    id=cid + 2,
                    grounded=False,
                    parent=0,
                    name=title + f" [{cid}]",
                    transform=mat(pose).T.tolist(),
                )
            )
            check(key not in ids, "同じ配置が重複しています。")
            ids[key] = cid + 2
        z.writestr("document.json", json.dumps(model))
        z.writestr("container.json", '{"format":"solidcraft-container/1"}')
    return ids


def snapshot(f, r, name, work, observe):
    """Project historical placements onto retained components, without current joints forcing the final pose."""
    import numpy as np
    import json, zipfile
    from assembly import mat, document, audit_at, match
    from solid import run, INSPECT
    from native import near

    src = f / "baseline.sc" if (f / "baseline.sc").is_file() else f / "model.sc"
    model = document(src)
    audit = audit_at(f)
    wrapper = read(f / "mapping.json").get("wrapper", False)
    ids = match(src, audit, wrapper)[0]
    check(len(set(ids.values())) == len(ids), "同じ配置が複数経路に含まれます。")
    by_id = {v["id"]: v for v in model["occurrences"]}
    # Duplicate display paths can denote different components. Skip every
    # ambiguous member, never let the last item silently win.
    counts = Counter(k for k, _, _ in r["positions"])
    positions = {k: mat(pose) for k, _, pose in r["positions"] if counts[k] == 1}
    moves = []
    expected = {}
    for key, oid in ids.items():
        par = key.rpartition("+")[0]
        if key not in positions or (par and par not in positions):
            continue
        local = (
            np.linalg.solve(positions[par], positions[key]) if par else positions[key]
        )
        row = by_id[oid]
        initial = np.array(row["transform"]).T
        if near(initial, local):
            continue
        transform = local @ np.linalg.inv(initial)
        rot = np.eye(4)
        rot[:3, :3] = transform[:3, :3]
        check(
            near(rot.T @ rot, np.eye(4)) and np.linalg.det(rot) > 0,
            "剛体配置ではありません。",
        )
        moves.append(
            dict(
                occurrence=oid,
                translate=transform[:3, 3].tolist(),
                rotation=rot.T.tolist(),
            )
        )
        row["grounded"] = False
        expected[oid] = local
    check(moves, "受取時と位置が異なる配置が見つかりません。")
    model.pop("assembly", None)
    with (
        zipfile.ZipFile(src) as orig,
        zipfile.ZipFile(
            work / "positions.sc", "w", compression=zipfile.ZIP_DEFLATED
        ) as z,
    ):
        for file in orig.namelist():
            if file.startswith("blobs/") or file == "container.json":
                z.writestr(file, orig.read(file))
        z.writestr("document.json", json.dumps(model))
    run(
        [("component.capture_position", dict(moves=moves, name=name))] + INSPECT,
        work / "positions.sc",
        work / "model.sc",
        on_wait=observe,
    )
    actual = document(work / "model.sc")
    result = {v["id"]: np.array(v["transform"]).T for v in actual["occurrences"]}
    check(
        actual["features"][-1]["type"] == "capture_position"
        and all(near(result[k], v) for k, v in expected.items()),
        "位置記録の再計算結果が一致しません。",
    )
    return len(moves), sum(n for n in counts.values() if n > 1)


def step_seed(source, dest, label):
    """Put the unmodified input solid at the root to make native downstream steps editable."""
    import json, zipfile

    raw = source.read_bytes()
    blob = "blobs/" + hashlib.sha256(raw).hexdigest() + ".step"
    feature = dict(
        type="import",
        id=1,
        name=label,
        file=source.name,
        step="",
        step_blob=blob,
        body_names=[label],
        suppressed=False,
    )
    model = dict(
        format="solidcraft/101",
        name=label,
        units="mm",
        features=[feature],
        params=[],
        next_id=2,
    )
    with zipfile.ZipFile(dest, "w", compression=zipfile.ZIP_DEFLATED) as z:
        z.writestr(blob, raw)
        z.writestr("document.json", json.dumps(model))
        z.writestr("container.json", '{"format":"solidcraft-container/1"}')


def move_args(transform):
    import numpy as np
    import math

    m = np.array(transform).reshape(4, 4)
    rot = m[:3, :3]
    check(
        np.allclose(rot.T @ rot, np.eye(3), atol=1e-8) and np.linalg.det(rot) > 0,
        "移動の回転軸を特定できません。",
    )
    args = dict(translate=(m[:3, 3] * 10).tolist())
    if not np.allclose(rot, np.eye(3), atol=1e-10):
        axis = np.linalg.svd(rot - np.eye(3))[2][-1]
        sine = (
            axis
            @ np.array(
                [rot[2, 1] - rot[1, 2], rot[0, 2] - rot[2, 0], rot[1, 0] - rot[0, 1]]
            )
            / 2
        )
        args.update(
            axis=axis.tolist(), angle=f"{math.atan2(sine, (np.trace(rot) - 1) / 2)} rad"
        )
    return args


def can_replay(r):
    steps = {x["slot"]: x for x in r.get("steps", [])}
    if any(k not in steps or len(steps[k]["bodies"]) != 1 for k in (0, 1)):
        return False
    if r["type"] == "MoveFeature":
        return bool(
            r.get("transform")
            and r.get("inputs") == [["adsk::fusion::BRepBody", steps[1]["bodies"][0]]]
        )
    return (
        r["type"] == "ExtrudeFeature"
        and r.get("face")
        and r.get("distance")
        and r.get("operation") in (0, 1)
    )


def replay_step(data, r, work, name, previous, observe):
    from solid import run, INSPECT, same_solids
    from assembly import document

    steps = {x["slot"]: x for x in r["steps"]}
    body = steps[1]["bodies"][0]
    src = work / "before.sc"
    check(body, "対象ボディを特定できません。")
    step_seed(asset(data, steps[1]["file"]), src, body)
    if previous:
        check(
            same_solids(previous, src, on_wait=observe),
            "前の工程と現在の入力が一致しません。",
        )
        src = previous
    step_seed(asset(data, steps[0]["file"]), work / "after.sc", body)
    if r["type"] == "MoveFeature":
        cmd = "solid.move", dict(name=name, bodies=[body], **move_args(r["transform"]))
    else:
        cmd = (
            "solid.extrude",
            dict(
                name=name,
                face=r["face"],
                face_body=body,
                distance=r["distance"] * 10,
                operation="join" if r["operation"] == 0 else "cut",
            ),
        )
    dest = work / "model.sc"
    run([cmd] + INSPECT, src, dest, on_wait=observe)
    check(
        document(dest)["features"][-1]["type"] == cmd[0].split(".")[-1]
        and same_solids(work / "after.sc", dest, on_wait=observe),
        "元の操作と SC 再計算の形状が異なります。",
    )


def branch(f, data, index, progress, cancelled):
    """Publish only a complete independent model, never an interrupted build."""
    from tempfile import TemporaryDirectory
    from pathlib import Path

    with TemporaryDirectory() as tmp:
        work = Path(tmp)
        if not build_frame(f, data, index, work, progress, cancelled) or cancelled():
            return
        out = new_project()
        for filename in ("model.sc", "fusion.json"):
            shutil.copyfile(work / filename, out / filename)
        return out


def build_frame(f, data, index, work, progress, cancelled):
    from assembly import document
    from solid import run, INSPECT, measures
    import time
    from library_model import Cancelled

    start = time.monotonic()
    last = 0

    def observe():
        nonlocal last
        if cancelled():
            raise Cancelled()
        seconds = int(time.monotonic() - start)
        if seconds != last:
            progress(f"操作 {index + 1} の形状・履歴を再計算中（{seconds} 秒）")
            last = seconds

    observe()
    op = data["operations"][index]
    frame = op["frame"]
    check(
        op["index"] == index and frame.get("copy"), "切り出せる操作を選んでください。"
    )
    frames = read(asset(data, "frames.json"))
    r = frames[str(index)]
    check(r["type"] == op["type"], "履歴の種類が変わりました。")
    name = f"{index + 1} {op['name']}"
    progress(f"操作 {index + 1} を独立した SC に再構成中")
    dest = work / "model.sc"
    warnings = ["操作時点の部分コピーです。元設計・外部参照には反映しません。"]
    if op["type"] == "Sketch":
        run(list(sketch_commands(r, name)) + INSPECT, None, dest, on_wait=observe)
        check(
            document(dest)["features"][-1]["type"] == "sketch",
            "スケッチを作成できません。",
        )
        warnings.append("スケッチの拘束と投影元は含みません。")
    elif op["type"] == "Snapshot":
        moved, skipped = snapshot(f, r, name, work, observe)
        if skipped:
            warnings.append(
                f"配置パスが重複する {skipped} 件を除き、{moved} 件の位置を変更しました。"
            )
        warnings.append(
            "受取時の形状に一致した配置を反映しました。ジョイントは含みません。"
        )
    elif "placements" in frame or op["type"] in ("Joint", "AsBuiltJoint"):
        rows = []
        commands = []
        if "placements" in frame:
            for pos, change in frame["placements"]:
                step = next(
                    x
                    for x in frames[str(pos)]["steps"]
                    if x["component"] == change["component"]
                )
                rows.append(
                    (
                        change["path"],
                        change["after"] or change["before"],
                        asset(data, step["file"]),
                        step["bodies"],
                    )
                )
        else:
            for n, end in enumerate(r["ends"], 1):
                step = next(
                    x
                    for x in r["steps"]
                    if x["slot"] == n and x["component"] == end["component"]
                )
                rows.append(
                    (
                        end["path"],
                        end["pose"],
                        asset(data, step["file"]),
                        step["bodies"],
                    )
                )
        ids = piece_file(rows, work / "parts.sc")
        if "placements" not in frame:
            commands.append(
                (
                    "joint.as_built",
                    dict(name=name, type="rigid", a=ids[r["a"]], b=ids[r["b"]]),
                )
            )
        run(commands + INSPECT, work / "parts.sc", dest, on_wait=observe)
        model = document(dest)
        from assembly import mat
        from native import near

        poses = {x["id"]: x["transform"] for x in model["occurrences"]}
        check(
            len(poses) == len(rows)
            and all(near(poses[ids[k]], mat(pose).T) for k, pose, _, _ in rows),
            "操作時点の配置と一致しません。",
        )
        if commands:
            (joint,) = model["assembly"]["joints"]
            check(
                joint["kind"] == "rigid"
                and joint["a"]["occurrence"] == ids[r["a"]]
                and joint["b"]["occurrence"] == ids[r["b"]],
                "ジョイントの再作成に失敗しました。",
            )
        check(
            len(measures(dest, on_wait=observe)) == sum(len(row[3]) for row in rows),
            "ボディ数が一致しません。",
        )
    elif can_replay(r):
        previous = None
        for number in range(frame.get("start", index), index + 1):
            if cancelled():
                return
            step = frames[str(number)]
            title = f"{number + 1} {data['operations'][number]['name']}"
            replay_step(data, step, work, title, previous, observe)
            if number != index:
                previous = work / f"part-{number}.sc"
                dest.rename(previous)
    else:
        step = next(x for x in r["steps"] if x["slot"] == 0)
        run(INSPECT, asset(data, step["file"]), dest, on_wait=observe)
        check(
            len(measures(dest, on_wait=observe)) == len(step["bodies"]),
            "ボディ数が一致しません。",
        )
    if cancelled():
        return
    write(
        work / "fusion.json",
        dict(
            name=read(f / "fusion.json")["name"] + "（" + name + "）",
            native=False,
            localSC=True,
            mapped=0,
            warnings=warnings,
            operationFrame=dict(
                index=index,
                kind=op["type"],
                source=f.name,
                replayed=bool(can_replay(r)),
            ),
        ),
    )
    return True
