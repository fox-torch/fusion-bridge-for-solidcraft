"""Offline SC assembly creation and guarded native archive round trips."""

import hashlib
import json
import os
import re
import shutil
import struct
import subprocess
import zipfile
from collections import defaultdict

import numpy as np
from link import LIB, new_project, read, rpc, write
from solid import INSPECT, check, cli, rel_limits, run


def audit_at(f):
    return read(
        f / "cloud-audit.json"
        if (f / "cloud-audit.json").exists()
        else f / "original.json"
    )


def compact(file):
    buf = file.read_bytes()
    sig, n, m = struct.unpack("<8sQQ", buf[:24])
    check(
        sig == b"SCMESH01" and n % 3 == m % 3 == 0 and len(buf) == 24 + 8 * n + 4 * m,
        "メッシュ形式が異なります。",
    )
    v = np.frombuffer(buf, "<f8", count=n, offset=24).reshape(-1, 3)
    t = np.frombuffer(buf, "<u4", offset=24 + n * 8).reshape(-1, 3)
    check(t.max() < len(v), "頂点番号が範囲外です。")
    if len(v) < 180:
        return buf
    # Cluster only the display mesh. Keep Fusion's BRep and native features intact.
    step = min(0.35, max(0.015, float(np.ptp(v, axis=0).min()) / 10))
    grid = np.rint((v - v.min(axis=0)) / step).astype("int64")
    stride = grid.max(axis=0) + 1
    _, ix, inv = np.unique(
        (grid[:, 0] * stride[1] + grid[:, 1]) * stride[2] + grid[:, 2],
        return_index=True,
        return_inverse=True,
    )
    q = inv.reshape(-1)[t].astype("<u4")
    a, b, c = q.T
    q = q[(a != b) & (a != c) & (b != c)]
    if len(q) < 4:
        return buf
    return (
        struct.pack("<8sQQ", sig, len(ix) * 3, q.size) + v[ix].tobytes() + q.tobytes()
    )


def mat(t):
    return np.vstack([np.array(t).reshape(3, 4), [0, 0, 0, 1]])


def mesh_source(f, out, root_model=None, *, precise=False):
    index = read(f / "mesh-index.json")
    audit = audit_at(f)
    model = dict(
        format="solidcraft/101",
        units="mm",
        name=read(f / "source.json")["name"],
        components=[],
        occurrences=[],
        features=[],
        params=[],
        next_id=1,
    )

    def new():
        model["next_id"] += 1
        return model["next_id"] - 1

    comps = {"": 0}
    refs = {}
    blobs = {}
    parents = {n["parent"] for n in index["nodes"]}
    with zipfile.ZipFile(
        out, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=2
    ) as z:

        def feature(cid, typ, name):
            if index["items"][typ] and (
                any("blob" not in x for x in index["items"][typ])
                or (
                    precise
                    and (not isinstance(precise, set) or typ in precise)
                    and (precise != "available" or typ in index.get("precise", {}))
                )
            ):
                definition = index.get("precise", {}).get(typ)
                check(definition is not None, "一部の部品で精密形状を取得できません。")
                file = definition["file"]
                check(
                    re.fullmatch(r"definition-\d+\.step", file),
                    "形状ファイル名が異なります。",
                )
                if file not in blobs:
                    buf = (f / file).read_bytes()
                    dest = "blobs/" + hashlib.sha256(buf).hexdigest() + ".step"
                    if dest not in z.NameToInfo:
                        z.writestr(dest, buf)
                    blobs[file] = dest
                model["features"].append(
                    dict(
                        type="import",
                        component=cid,
                        id=new(),
                        name=name,
                        file=file,
                        step="",
                        step_blob=blobs[file],
                        body_names=[
                            f"{row['name']} [{cid}.{k}]"
                            for k, row in enumerate(index["items"][typ])
                        ],
                        suppressed=False,
                    )
                )
                return
            meshes = []
            for k, row in enumerate(index["items"][typ]):
                path = row["blob"]
                if path not in blobs:
                    raw = compact(f / "meshes" / path)
                    dest = "blobs/" + hashlib.sha256(raw).hexdigest() + ".mesh"
                    if dest not in z.NameToInfo:
                        z.writestr(dest, raw)
                    blobs[path] = dest
                meshes.append(
                    dict(
                        name=f"{row['name']} [{cid}.{k}]",
                        mesh_blob=blobs[path],
                        positions=[],
                        triangles=[],
                    )
                )
            if meshes:
                model["features"].append(
                    dict(
                        id=new(),
                        type="mesh_import",
                        component=cid,
                        made_component=cid,
                        file=name + ".stl",
                        name=name,
                        body_names=[x["name"] for x in meshes],
                        meshes=meshes,
                        suppressed=False,
                    )
                )

        if root_model:
            for field in ("features", "params", "next_id"):
                model[field] = root_model[field]
        else:
            feature(0, index["root"], "Root")
        for n in index["nodes"]:
            key = n["key"]
            par = n["parent"]
            pid = comps[par]
            group = (pid, n["type"], key if key in parents else None)
            if group not in refs:
                cid = new()
                refs[group] = cid
                model["components"].append(dict(id=cid, parent=pid, name=n["name"]))
                feature(cid, n["type"], n["name"])
            cid = comps[key] = refs[group]
            local = mat(audit["occ"][key][1])
            if par:
                local = np.linalg.solve(mat(audit["occ"][par][1]), local)
            model["occurrences"].append(
                dict(
                    id=new(),
                    parent=pid,
                    component=cid,
                    name=key[len(par) + 1 :] if par else key,
                    grounded=n["grounded"],
                    transform=local.T.tolist(),
                )
            )
        z.writestr("document.json", json.dumps(model, ensure_ascii=False))
        z.writestr("container.json", '{"format":"solidcraft-container/1"}')


def document(file):
    with zipfile.ZipFile(file) as z:
        return json.loads(z.read("document.json"))


def match(file, original, wrapper):
    model = document(file)
    found = {}
    children = defaultdict(list)
    # The SC writer omits empty collections on root-only designs. The exact
    # audit comparison below still rejects missing non-empty placements.
    for v in model.get("occurrences", []):
        children[v["parent"]].append(v)
    errors = []

    # Dutchman trims component-name whitespace before appending the instance suffix.
    # Keep original keys for the audit/joints. Never choose an ambiguous alias.
    def trimmed(key):
        return re.sub(r"\s+(:[0-9]+)(?=\+|$)", r"\1", key)

    aliases = defaultdict(list)
    for actual in original["occ"]:
        aliases[trimmed(actual)].append(actual)

    def walk(c, k, pose):
        for v in children[c]:
            key = (k + "+" if k else "") + v["name"] if c or not wrapper else ""
            t = pose @ np.array(v["transform"]).T
            if key:
                if key not in original["occ"]:
                    candidates = aliases[trimmed(key)]
                    if len(candidates) == 1:
                        key = candidates[0]
                check(
                    key in original["occ"] and key not in found,
                    "配置を特定できません " + key,
                )
                errors.append(float(np.max(np.abs(t - mat(original["occ"][key][1])))))
                found[key] = v["id"]
            walk(v["component"], key, t)

    walk(0, "", np.eye(4))
    check(found.keys() == original["occ"].keys(), "配置数が異なります。")
    error = max(errors, default=0)
    check(error < 1e-5, "配置が異なります " + str(error))
    return found, error


def repair(f, src, out, wrapper):
    a = audit_at(f)
    ids, _ = match(src, a, wrapper)
    d = document(src)
    steps = [
        ("joint.delete", dict(joint=x["id"]))
        for x in d.get("assembly", {}).get("joints", [])
    ]
    mapping = []
    missing = []
    for i, x in enumerate(a["joints"]):
        if (
            x["a"] not in ids
            or x["b"] not in ids
            or x["suppressed"]
            or x["health"]
            or x["locked"]
            or x["type"] not in ("rigid", "revolute", "slider", "cylindrical")
            or (x["type"] != "rigid" and not (x.get("axis") and x.get("point")))
        ):
            missing.append(i)
            continue
        args = dict(name=x["name"], type=x["type"], a=ids[x["a"]], b=ids[x["b"]])
        if x["type"] == "rigid" and x.get("axis") and x.get("point"):
            args["at"] = dict(occurrence=args["a"], point=x["point"], z=x["axis"])
        if x["values"]:
            args.update(
                at=dict(occurrence=args["a"], point=x["point"], z=x["axis"]),
                limits=[rel_limits(v) for v in x["values"]],
            )
        steps.append(("joint.as_built", args))
        mapping.append(i)
    groups = 0
    for g in a.get("groups", []):
        if (
            not g["suppressed"]
            and len(g["members"]) >= 2
            and all(x in ids for x in g["members"])
        ):
            steps.append(
                ("joint.rigid_group", dict(occurrences=[ids[x] for x in g["members"]]))
            )
            groups += 1
    c, j, p = run(steps + INSPECT, src, out)[-3:]
    result = document(out)
    after, error = match(out, a, wrapper)
    check(ids == after, "部品 ID が変わりました。")
    joints = j["joints"]
    c = c["components"]
    body_counts = {
        o["id"]: len(comp["bodies"]) for comp in c for o in comp["occurrences"]
    }
    check(
        all(body_counts.get(occ) == a["occ"][path][0] for path, occ in ids.items()),
        "配置先のボディ数の不一致",
    )
    check(
        sum(a["occ"][path][0] for path in ids)
        + len(next(comp for comp in c if comp["id"] == 0)["bodies"])
        == a["stats"]["bodies"],
        "総ボディ数の不一致",
    )
    pos = len(mapping)
    rigid_groups = {}
    for group in a.get("groups", []):
        members = group["members"]
        if (
            group["suppressed"]
            or len(members) < 2
            or not all(x in ids for x in members)
        ):
            continue
        segment = joints[pos : pos + len(members) - 1]
        check(
            all(v["type"] == "rigid" for v in segment)
            and {v[end] for v in segment for end in ("a", "b")}
            == {ids[name] for name in members},
            "剛性グループの構成が異なります。",
        )
        rigid_groups[group["name"]] = [x["id"] for x in segment]
        pos += len(segment)
    check(pos == len(joints), "拘束数が異なります。")
    check(len(joints) >= len(mapping), "ジョイントの不足")
    byid = {}
    for ix, item in zip(mapping, joints):
        orig = a["joints"][ix]
        check(
            (item["a"], item["b"], item["type"])
            == (ids[orig["a"]], ids[orig["b"]], orig["type"]),
            "接続の不一致",
        )
        if orig["type"] != "rigid":
            check(
                np.allclose(item["frame_a"]["origin"], orig["point"], rtol=0, atol=1e-5)
                and np.allclose(item["frame_a"]["z"], orig["axis"], rtol=0, atol=1e-6),
                "ジョイント軸または原点の不一致",
            )
        byid[str(item["id"])] = ix
    report = dict(
        mapping=byid,
        missing=missing,
        groups=groups,
        placements=len(ids),
        occurrences=ids,
        rigidGroups=rigid_groups,
        error=error,
        features=len(result["features"]),
        wrapper=wrapper,
    )
    write(f / "mapping.json", report)
    return report


def register(f, model):
    from library import ensure_thumbnail

    try:
        ensure_thumbnail(model)
    except (OSError, subprocess.SubprocessError) as e:
        (f / "preview.log").write_text(str(e))
    src = read(f / "source.json")
    a = audit_at(f)
    r = read(f / "mapping.json")
    warnings = []
    if r.get("solidBodies"):
        warnings.append(
            "精密形状で取り込みました。元の加工履歴は SC では個別に編集できません。"
        )
    elif not r["wrapper"] and not src.get("editable"):
        warnings.append(
            "軽量メッシュで表示。加工用の精密形状には元の Fusion 設計を使用してください。"
        )
    if src["linked"]:
        warnings.append("外部参照を含みます。単独 F3D への書き戻しは無効です。")
    if r["missing"]:
        warnings.append(
            f"未変換のジョイント {len(r['missing'])} 件。Fusion で接続先を確認してください。"
        )
    if len(a["groups"]) != r["groups"]:
        warnings.append("未変換の剛性グループがあります。")
    if model != f / "model.sc":
        if (f / "model.sc").exists():
            (f / "model.sc").rename(f / "dutchman-original.sc")
        shutil.copyfile(model, f / "model.sc")
    shutil.copyfile(f / "model.sc", f / "baseline.sc")
    write(
        f / "fusion.json",
        dict(
            **src,
            warnings=warnings,
            assembly=True,
            mapped=len(r["mapping"]),
            featureCount=r["features"],
            groupCount=r["groups"],
            geometryMode="solid"
            if r.get("solidBodies")
            else "converted"
            if r["wrapper"]
            else "mesh",
        ),
    )
    return f


class DownloadProgress:
    """Optional telemetry for the synchronous documents.open call.

    Only follow new log lines for this version. Never forward log text, paths
    or unrelated downloads to the UI. No estimate of overall completion.
    """

    def __init__(self, version, root=None):
        from offline_parts import CACHE

        self.log = None
        self.file = None
        self.version = version.encode("utf8")
        self.parts = set()
        self.message = None
        try:
            logs = (root or CACHE).glob("*/logs/AppLogFile*.log")
            latest = max(
                (p for p in logs if p.is_file() and not p.is_symlink()),
                key=lambda p: p.stat().st_mtime_ns,
                default=None,
            )
            if latest:
                self.offset = latest.stat().st_size
                self.log = latest
        except OSError:
            pass

    def poll(self):
        if self.log is None:
            return self.message
        try:
            with self.log.open("rb") as stream:
                stream.seek(self.offset)
                chunk = stream.read(262144)
            if not chunk:
                return self.message
            complete, _, tail = chunk.rpartition(b"\n")
            if not complete and len(chunk) == 262144:
                self.log = None
                return self.message
            self.offset += len(chunk) - len(tail)
            for line in complete.splitlines():
                if (
                    b"Begin:" in line
                    and b"Download Version : URI - "
                    + self.version
                    + b", local file name - "
                    in line
                ):
                    self.file = line.rsplit(b", local file name - ", 1)[1].strip()
                    self.parts.clear()
                    self.message = "クラウドから設計本体を取得中"
                elif (
                    self.file
                    and b"[OS3] DOWNLOAD 206 file:" + self.file + b" part=" in line
                ):
                    match = re.search(rb" part=(\d{1,8})/(\d{1,8})\b", line)
                    if match:
                        part, total = map(int, match.groups())
                        if 0 < part <= total:
                            self.parts.add(part)
                            self.message = f"クラウドから設計本体を取得中（{len(self.parts)} / {total} ブロック）"
                elif (
                    self.file
                    and b"[OS3] END downloadFile file:" + self.file + b" " in line
                    and b"status=200" in line
                ):
                    self.message = "本体の取得完了・参照先と形状を読み込み中"
                    self.log = None
                    break
        except OSError:
            self.log = None
        return self.message


def fetch_cloud(version, trail, *, progress=lambda _: None, cancelled=lambda: False):
    from library import place, preview
    from solid import pull, convert

    progress("Fusion で指定した版を照合中")
    f = new_project()
    last = None
    download = DownloadProgress(version)

    signalled = False

    def observe():
        nonlocal last, signalled
        try:
            if not signalled and cancelled():
                (f / "receive.stop").touch(exist_ok=True)
                signalled = True
            stage = read(f / "receive.json")
            if stage == "Fusion で設計と参照先を読み込み中":
                stage = download.poll() or stage
        except (ValueError, OSError):
            return
        if stage != last and isinstance(stage, str):
            progress(stage)
            last = stage

    try:
        src = rpc(
            "snapshot",
            project=f.name,
            version=version,
            part=True,
            precise=True,
            allDefinitions=True,
            timeout=3600,
            watchReceive=True,
            on_wait=observe,
        )
    except RuntimeError:
        # A failed mesh conversion should not also lose an already fetched source.
        if (f / "source-stage.json").is_file() and not cancelled():
            from source_bundle import capture

            stage = read(f / "source-stage.json")
            if stage["version"] == version:
                refs = read(f / "references.json")
                capture(
                    version,
                    stage["parent"],
                    expected=[r["version"] for r in refs],
                    count=stage["linked"],
                    progress=progress,
                    cancelled=cancelled,
                )
        raise
    finally:
        if (f / "receive-close.json").is_file():
            progress("Fusion で開いた参照部品を閉じています")
            for _ in range(10):
                if rpc("release_receive", project=f.name, timeout=30):
                    (f / "receive-close.json").unlink(missing_ok=True)
                    break
            else:
                raise RuntimeError(
                    "Fusion で参照部品を閉じられません。開いている設計を確認してください。"
                )
    if src.get("cancelled") or cancelled():
        # Only remove this unpublished, uniquely allocated staging directory
        # after Fusion has closed the document and acknowledged the request.
        shutil.rmtree(f, ignore_errors=True)
        return
    part = src.pop("part", None)
    write(f / "source.json", src)
    if cancelled():
        return
    from source_bundle import capture, cloud_file

    refs = read(f / "references.json") if (f / "references.json").exists() else []
    capture(
        version,
        src["parent"],
        expected=[v["version"] for v in refs],
        count=src["linked"],
        fetch=cloud_file,
        progress=progress,
        cancelled=cancelled,
    )
    if cancelled():
        return
    progress("履歴とジョイントを確認中")
    a = audit_at(f)
    large = (
        src["linked"]
        or a["groups"]
        or len(a["occ"]) >= 20
        or any("+" in path for path in a["occ"])
    )
    progress("SolidCraft 用に設計を変換中")
    source_folder = f

    def checked_step():
        candidate = pull(version=version)
        result = read(candidate / "fusion.json")
        check(
            result.get("version") == version
            and result.get("importedBodies") == a["stats"]["bodies"],
            "取得した版またはボディ数が異なります。",
        )
        return candidate

    candidate = None
    if a["occ"] and src["linked"]:
        from operation_links import linked_assembly

        # read_snapshot already exported each definition from the selected
        # revision. Keep the same ids, including duplicate placement aliases.
        candidate = linked_assembly(
            f, version, src["name"], progress, cancelled, observe, captured=True
        )
        if not candidate or cancelled():
            return
    elif not part and src.get("native") and a["history"]:
        from offline_parts import replay_assembly
        from operation_links import fresh_assembly

        # Prefer a complete, checked timeline over a partial set of bindings.
        # Never fall through to another RPC after an unknown or timed-out request.
        if a["occ"]:
            try:
                candidate = fresh_assembly(
                    f / "base.f3d", src["name"], progress, cancelled, expected=a
                )
            except (ValueError, KeyError, subprocess.SubprocessError) as exc:
                (f / "timeline-error.txt").write_text(str(exc)[:600])
            if cancelled():
                return
        coverage = (
            read(candidate / "fusion.json").get("inAssembly", {}) if candidate else {}
        )
        if (
            not coverage
            or coverage["confirmed"] < coverage["total"]
            or coverage.get("sketchOnly")
        ):
            progress("全加工を SolidCraft で再計算中")
            try:
                candidate = replay_assembly(f, src)
            except (
                ValueError,
                RuntimeError,
                KeyError,
                OSError,
                subprocess.SubprocessError,
            ) as exc:
                (f / "history-fallback.txt").write_text(str(exc)[:600])
    if candidate:
        metadata = read(candidate / "fusion.json")
        metadata.update(
            name=src["name"],
            revision=src["revision"],
            parent=src["parent"],
            version=version,
            branch=False,
            primary=True,
            linked=src["linked"],
        )
        write(candidate / "fusion.json", metadata)
    if cancelled():
        return
    try:
        if candidate:
            f = candidate
            large = False
        elif part:
            convert(f, part)
            check(
                part.get("importedBodies") == a["stats"]["bodies"],
                "非表示を含むボディを再取得します。",
            )
            if (f / "base.f3d").is_file() and not part.get("joints"):
                from offline_parts import editable_download

                try:
                    f = editable_download(f, src)
                except (
                    OSError,
                    ValueError,
                    KeyError,
                    RuntimeError,
                    subprocess.SubprocessError,
                ) as exc:
                    (f / "history-fallback.txt").write_text(str(exc)[:600])
        elif (
            not large
            and 1 < len(a["occ"]) <= 16
            and any(v[1].endswith("ExtrudeFeature") for v in a["history"])
        ):
            import subprocess as proc

            from native import make_editor

            candidate = new_project()
            shutil.copyfile(f / "base.f3d", candidate / "base.f3d")
            try:
                rpc("discover", project=candidate.name)
                make_editor(candidate, src["name"])
                meta = read(candidate / "fusion.json")
                meta.update(
                    version=version, revision=src["revision"], parent=src["parent"]
                )
                write(candidate / "fusion.json", meta)
                f = candidate
            except (ValueError, RuntimeError, proc.SubprocessError, KeyError) as exc:
                (candidate / "fallback.log").write_text(str(exc))
                f = checked_step()
        elif not large:
            f = checked_step()
    except (RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        f = source_folder
        if not a["stats"]["bodies"] or not (f / "source.json").is_file():
            raise
        (f / "step-fallback.log").write_text(str(exc))
        large = True
    if cancelled():
        return
    if large:
        progress(
            f"アセンブリを変換中（配置 {len(a['occ']):,} 件）"
            if a["occ"]
            else f"ルート直下のボディを変換中（{a['stats']['bodies']:,} 件）"
        )
        import_assembly(f, src, version, progress=progress, cancelled=cancelled)
    if cancelled():
        return
    if f != source_folder and (source_folder / "original.json").exists():
        for name in (
            "original.json",
            "dimensions.json",
            "targets.json",
            "references.json",
            "aliases.json",
        ):
            if (source_folder / name).exists() and not (f / name).exists():
                shutil.copyfile(source_folder / name, f / name)
    progress("プレビューを取得中")
    try:
        from cloud_library import fusion_running

        im = preview(version, fusion_running())
        if im.exists():
            shutil.copyfile(im, f / "preview.png")
    except Exception:
        pass
    if cancelled():
        return
    progress("設計をライブラリに保存中")
    place(f, trail)
    if f != source_folder and src["linked"] and (f / "pinned-links.json").exists():
        # This unpublished, per-receive directory can occupy gigabytes.
        # All imported STEP data lives inside the verified SC container.
        shutil.rmtree(source_folder, ignore_errors=True)
    return f


def verify_solids(f, out):
    """Compare closed solids in mm³, counting every placement exactly once."""
    from solid import measures
    import math

    index = read(f / "mesh-index.json")
    definitions = index["precise"]
    types = [index["root"]] + [node["type"] for node in index["nodes"]]
    rows = [
        body
        for typ in types
        if index["items"][typ]
        for body in definitions[typ]["bodies"]
    ]
    actual = measures(out)
    check(
        rows and len(rows) == len(actual) == audit_at(f)["stats"]["bodies"],
        "精密形状のボディ数が異なります。",
    )
    check(
        all(b["solid"] for b in rows) and all(b["closed"] for b in actual),
        "閉じていない形状を含みます。",
    )
    want = sorted(b["volume"] for b in rows)
    got = sorted(b["volume_mm3"] for b in actual)
    check(
        all(
            x > 0 and math.isclose(x, y, rel_tol=1e-4, abs_tol=0.001)
            for x, y in zip(want, got)
        ),
        "精密形状の体積が異なります。",
    )
    return len(rows)


def import_assembly(
    f, src, version, *, progress=lambda _: None, cancelled=lambda: False
):
    out = f / "repaired.sc"
    ok = False
    if src["native"] and (LIB / "dutchman").exists():
        try:
            subprocess.run(
                [
                    LIB / "dutchman",
                    "convert",
                    "base.f3d",
                    "dutch.sc",
                    "--preset",
                    "full",
                    "--threads",
                    "1",
                    "--yes",
                    "--keep-axes",
                    "--json",
                ],
                cwd=f,
                env=dict(os.environ, SOLIDCRAFT_CLI=str(cli())),
                stdout=(f / "dutchman.json").open("w"),
                stderr=(f / "dutchman.log").open("w"),
                timeout=600,
                check=True,
            )
            repair(f, f / "dutch.sc", out, True)
            ok = True
        except Exception as exc:
            (f / "fallback.log").write_text(str(exc))
    if not ok:
        if not (f / "mesh-index.json").exists():
            rpc("geometry", project=f.name, version=version, precise=True)
        if cancelled():
            return
        if read(f / "mesh-index.json").get("precise"):
            progress("精密形状と配置を変換中")
            try:
                mesh_source(f, f / "precise.sc", precise=True)
                mapping = repair(f, f / "precise.sc", out, False)
                if cancelled():
                    return
                progress("ボディごとの体積と閉じた形状を照合中")
                mapping["solidBodies"] = verify_solids(f, out)
                write(f / "mapping.json", mapping)
                ok = True
            except (
                ValueError,
                KeyError,
                OSError,
                RuntimeError,
                subprocess.SubprocessError,
            ) as exc:
                (f / "solid-fallback.log").write_text(str(exc)[:800])
        if not ok:
            if cancelled():
                return
            progress("精密形状を照合できません。軽量プレビューを作成中")
            mesh_source(f, f / "light.sc")
            if cancelled():
                return
            progress("配置とジョイントを変換中")
            repair(f, f / "light.sc", out, False)
    if cancelled():
        return
    progress("SolidCraft 用のファイルを検証中")
    register(f, out)


def check_sc(f, path):
    a = audit_at(f)
    r = read(f / "mapping.json")
    check((f / "base.f3d").is_file(), "外部参照を含むため単独 F3D には戻せません。")
    old = f / "baseline.sc"
    match(path, a, r["wrapper"])
    x, y = document(old), document(path)
    x.pop("name", None)
    y.pop("name", None)
    changes = []
    for v, w in zip(
        x.get("assembly", {}).get("joints", []), y.get("assembly", {}).get("joints", [])
    ):
        if v["name"] == w["name"]:
            continue
        ix = r["mapping"].get(str(v["id"]))
        j = a["joints"][ix] if ix is not None else None
        check(
            j and not j["path"] and j["group"] == "joints" and w["name"].strip(),
            "ルート直下の通常ジョイントだけ改名できます。",
        )
        changes.append(dict(old=j["name"], new=w["name"]))
        v["name"] = w["name"]
    check(
        x == y,
        "このアセンブリではルートのジョイント改名だけを反映できます。形状や拘束の変更を確認してください。",
    )

    def blobs(file):
        with zipfile.ZipFile(file) as z:
            return {
                k: hashlib.sha256(z.read(k)).digest()
                for k in z.namelist()
                if k.startswith("blobs/")
            }

    check(blobs(old) == blobs(path), "形状データが変更されました。")
    return changes


def verify(build, embed):
    f = build.parent
    a = audit_at(f)
    check(
        a == read(build / "before.json"),
        "クラウドと元 F3D の履歴・構成・拘束が一致しません。",
    )
    changes = read(build / "changes.json")
    for change in changes:
        for j in a["joints"]:
            if j["group"] == "joints" and not j["path"] and j["name"] == change["old"]:
                j["name"] = change["new"]
        applied = next(
            c
            for c in read(build / "applied.json")
            if c["old"] == change["old"] and c["new"] == change["new"]
        )
        row = a["history"][applied["timeline"]]
        check(
            row[:2] == [change["old"], "adsk::fusion::Joint"],
            "ジョイントの履歴が一致しません。",
        )
        row[0] = change["new"]
    actual = read(build / "returned.json")
    diff = [k for k in a if a[k] != actual.get(k)]
    check(not diff, "再読込で不一致 " + ", ".join(diff))
    sha = lambda p: hashlib.sha256(p.read_bytes()).hexdigest()
    digest = sha(build / "source.sc")
    if embed:
        check(digest == sha(build / "embedded.sc"), "埋め込みが一致しません。")
    return dict(
        **actual["stats"],
        verified=True,
        groups=len(actual["groups"]),
        sourceSHA256=digest,
        designSHA256=sha(build / "design.f3d"),
        changes=changes,
        fields=list(actual),
    )
