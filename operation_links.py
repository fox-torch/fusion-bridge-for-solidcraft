"""Trace source operations and parameter owners independently of translator coverage."""

from collections import Counter, defaultdict
import re
import shutil
import subprocess

from assembly import audit_at, document, match
from link import new_project, read, write, rpc
from solid import check


def optional(folder, name, default):
    path = folder / (name + ".json")
    return read(path) if path.is_file() else default


def param_paths(feature, names):
    """Find parameter names inside expressions, nested profiles and sketch constraints."""

    def walk(item, path):
        if isinstance(item, dict):
            for key, value in item.items():
                if key not in (
                    "id",
                    "type",
                    "name",
                    "body",
                    "bodies",
                    "body_names",
                    "file",
                    "component",
                    "meshes",
                ):
                    yield from walk(value, path + [key])
        elif isinstance(item, list):
            for i, value in enumerate(item):
                yield from walk(value, path + [i])
        elif isinstance(item, str):
            for token in set(re.findall(r"[^\W\d]\w*", item)) & names:
                yield token, path

    yield from walk(feature, [])


def operation_map(audit, dimensions, targets, model, graph, mapping):
    """One entry per Fusion timeline index, keeping missing or ambiguous edges visible."""
    from history_engine import kind

    timeline = audit["history"]
    ops = [
        dict(
            index=i,
            name=name,
            type=typ.split("::")[-1],
            suppressed=suppressed,
            health=health,
            features=[],
            dimensions=[],
            links=[],
        )
        for i, (name, typ, suppressed, health) in enumerate(timeline)
    ]
    by_id = {x["id"]: x for x in model.get("features", [])}
    params = {x["name"] for x in model.get("params", [])}
    names = Counter(d["name"] for d in dimensions)
    for node in graph.get("nodes", []):
        i = node["index"]
        if not (
            0 <= i < len(ops)
            and node["matched"]
            and kind(ops[i]["type"]) == kind(node["kind"])
        ):
            continue
        if all(k in by_id for k in node["ids"]):
            ops[i]["features"] = node["ids"]
            ops[i]["source"] = node.get("source")
    standalone = []
    for d in dimensions:
        i = d.get("index")
        entry = dict(d, paths=[])
        if (
            type(i) is not int
            or not 0 <= i < len(ops)
            or names[d["name"]] != 1
            or kind(d["type"]) != kind(ops[i]["type"])
        ):
            standalone.append(entry)
            continue
        ops[i]["dimensions"].append(entry)
    joints = {str(j["id"]): j for j in model.get("assembly", {}).get("joints", [])}
    by_joint = defaultdict(list)
    occurrences = mapping.get("occurrences", {})
    suffixes = defaultdict(list)
    for key in occurrences:
        parts = key.split("+")
        for i in range(len(parts)):
            suffixes["+".join(parts[i:])].append(key)

    def unique_path(path):
        options = suffixes.get(path, [])
        return options[0] if len(options) == 1 else None

    # IDs from a previous load are not traversal indices. Re-check both endpoints.
    connections = defaultdict(list)
    for key in mapping.get("mapping", {}):
        if key in joints:
            sc = joints[key]
            connections[
                (
                    sc.get("kind", sc.get("type")),
                    sc["a"]["occurrence"],
                    sc["b"]["occurrence"],
                )
            ].append(key)
    for j in audit.get("joints", []):
        if j["a"] not in occurrences or j["b"] not in occurrences:
            continue
        keys = connections.get(
            (j["type"], occurrences[j["a"]], occurrences[j["b"]]), []
        )
        by_joint[(j["group"], j["name"])].append((j, keys))
    occurrence_ids = {x["id"] for x in model.get("occurrences", [])}
    counts = Counter((op["type"], op["name"]) for op in ops)
    group_names = Counter(v["name"] for v in audit.get("groups", []))
    components = {x["id"]: x["component"] for x in model.get("occurrences", [])}
    # A BaseFeature is a precise imported body, not an editable SC operation.
    imports = defaultdict(list)
    for fid, x in by_id.items():
        if x["type"] in ("import", "mesh_import") and not x.get("suppressed"):
            imports[x.get("component", 0)].append(fid)

    def owner_keys(meta):
        if meta.get("root"):
            return {0}
        ids = {components.get(occurrences.get(p)) for p in meta.get("owners", [])}
        return ids if None not in ids else set()

    base_owners = Counter(
        cid
        for o in ops
        if o["type"] == "BaseFeature"
        for cid in owner_keys(targets.get(str(o["index"]), {}))
    )
    # Older assemblies store individual rigid constraints but no reverse group map.
    rigid = dict(mapping.get("rigidGroups", {}))
    if not rigid and mapping.get("groups"):
        candidates = [
            j
            for key, j in joints.items()
            if key not in mapping["mapping"] and j.get("kind") == "rigid"
        ]
        for group in audit.get("groups", []):
            members = {occurrences.get(k) for k in group["members"]}
            if None in members or group.get("suppressed") or len(members) < 2:
                continue
            matches = [
                j
                for j in candidates
                if {j["a"]["occurrence"], j["b"]["occurrence"]} <= members
            ]
            if (
                len(matches) == len(members) - 1
                and {j[k]["occurrence"] for j in matches for k in ("a", "b")} == members
            ):
                rigid[group["name"]] = [j["id"] for j in matches]
    aliases = defaultdict(list)
    for name in params:
        alias = re.fullmatch(r"F(\d+)_[a-zA-Z]+_(d\d+)", name)
        if alias:
            aliases[int(alias[1]) - 1, alias[2]].append(name)
    references = defaultdict(list)
    for fid, feature in by_id.items():
        for param, path in param_paths(feature, params):
            references[param].append(dict(feature=fid, path=path))
    for op in ops:
        typ, name = op["type"], op["name"]
        meta = targets.get(str(op["index"]), {})
        paths = defaultdict(list)
        for fid in op["features"]:
            for param, path in param_paths(by_id[fid], params):
                paths[param].append(dict(feature=fid, path=path))
        for item in op["dimensions"]:
            parameter = item["name"]
            item["paths"] = paths[parameter]
            choices = aliases[op["index"], parameter]
            if len(choices) == 1:
                item["scParam"] = choices[0]
                item["paths"] = references[choices[0]]
            elif item["paths"]:
                item["scParam"] = parameter
            item["driven"] = any(
                v.get("driven") and v.get("name") == item["name"]
                for v in meta.get("constraints", [])
            )
        if typ == "BaseFeature":
            ids = owner_keys(meta)
            if ids and all(
                base_owners[cid] == 1 and len(imports[cid]) == 1 for cid in ids
            ):
                for cid in sorted(ids):
                    ref = imports[cid][0]
                    mesh = by_id[ref]["type"] == "mesh_import"
                    op["links"].append(
                        ("メッシュ #" if mesh else "取込形状 #") + str(ref)
                    )
                    op.setdefault("imports", []).append(dict(feature=ref, mesh=mesh))
        elif typ == "Occurrence":
            key = unique_path(meta.get("path"))
            oid = mapping.get("occurrences", {}).get(key)
            if oid in occurrence_ids:
                op["links"].append("配置 #" + str(oid))
        elif typ in ("Joint", "AsBuiltJoint"):
            group = "joints" if typ == "Joint" else "asBuiltJoints"
            pairs = by_joint[(group, meta.get("name", name))]
            if meta.get("a") and meta.get("b"):
                pairs = [
                    (j, ids)
                    for j, ids in pairs
                    if all(
                        j[k] == meta[k] or j[k].endswith("+" + meta[k])
                        for k in ("a", "b")
                    )
                ]
            elif counts[(typ, name)] != 1:
                pairs = []
            if len(pairs) == 1 and len(pairs[0][1]) == 1:
                op["links"].append("ジョイント #" + pairs[0][1][0])
        elif typ == "RigidGroup" and group_names[name] == 1:
            for jid in rigid.get(name, []):
                if str(jid) in joints:
                    op["links"].append("剛性拘束 #" + str(jid))
    return dict(operations=ops, unassigned=standalone)


def reconcile_placements(old, current, ids):
    """Handle session-specific Fusion aliases only when the match is one-to-one."""

    def signature(key, values):
        count, pose = values[key]
        return key.rpartition("+")[0], count, tuple(pose)

    found = {
        k: ids[k]
        for k in current.keys() & old.keys()
        if k in ids and old[k] == current[k]
    }
    remaining = defaultdict(list)
    for k in old.keys() - current.keys():
        remaining[signature(k, old)].append(k)
    new = current.keys() - old.keys()
    counts = Counter(signature(k, current) for k in new)
    for k in new:
        sig = signature(k, current)
        if len(remaining[sig]) == counts[sig] == 1 and remaining[sig][0] in ids:
            found[k] = ids[remaining[sig][0]]
    return found


def inventory(f, scan=None):
    from history_engine import trace

    source = scan or f
    model_path = f / ("baseline.sc" if (f / "baseline.sc").is_file() else "model.sc")
    doc = document(model_path)
    graph = optional(f, "history", {})
    report = optional(f, "dutchman", {})
    if (source / "cloud-audit.json").is_file() or (source / "original.json").is_file():
        audit = audit_at(source)
    else:
        records = (report.get("history") or {}).get("features", [])
        audit = dict(
            history=[[x.get("name", ""), x["kind"], None, None] for x in records]
        )
    mapping = optional(f, "mapping", {})
    if (
        mapping
        and audit.get("occ")
        and scan
        and ((f / "original.json").exists() or (f / "cloud-audit.json").exists())
    ):
        try:
            old = audit_at(f)
            old_ids = match(model_path, old, mapping.get("wrapper", False))[0]
            mapping["occurrences"] = reconcile_placements(
                old["occ"], audit["occ"], old_ids
            )
        except (ValueError, KeyError, RuntimeError):
            mapping.pop("occurrences", None)
    if mapping and not mapping.get("occurrences") and audit.get("occ"):
        try:
            mapping["occurrences"] = match(
                model_path, audit, mapping.get("wrapper", False)
            )[0]
        except (ValueError, KeyError, RuntimeError):
            pass
    if report and (not graph or (scan and not graph["summary"]["audited"])):
        graph = trace(
            report, doc, audit if (source / "original.json").is_file() else None
        )
    dims = optional(source, "dimensions", [])
    from external_history import append_operations

    data = operation_map(
        audit, dims, optional(source, "targets", {}), doc, graph, mapping
    )
    return append_operations(f, data)


def archive(f):
    info = read(f / "fusion.json")
    if info.get("linked") or info.get("four"):
        return None
    for name in ("input.f3d", "base.f3d"):
        path = f / name
        if path.is_file() and not path.is_symlink():
            return path
    return None


def scan_archive(f, session, progress):
    from auto_export import digest

    source = archive(f)
    check(source, "独立した F3D がありません。")
    progress("取得時の F3D の複製を確認中")
    stage = new_project()
    local = stage / "input.f3d"
    shutil.copyfile(source, local)
    sha = digest(local)
    info = read(f / "fusion.json")
    check(
        sha == digest(source)
        and (
            source.name != "input.f3d"
            or not info.get("sourceSHA256")
            or sha == info["sourceSHA256"]
        ),
        "元の F3D が変わっています。",
    )
    session.connect(False)
    progress("Fusion の全操作と寸法を照合中")
    rpc("operation_scan", project=stage.name)
    check(
        (stage / "dimensions.json").is_file(), "Fusion から寸法の一覧を取得できません。"
    )
    write(stage / "identity.json", dict(sha=sha, project=f.name))
    return stage


def edit_copy(f, stage, edits, progress, cancelled):
    from auto_export import digest
    from solid import pull, measures
    from offline_parts import editable_download
    import math

    identity = read(stage / "identity.json")
    check(
        identity["project"] == f.name
        and identity["sha"] == digest(stage / "input.f3d") == digest(archive(f)),
        "選択時の設計が変わっています。",
    )
    valid = {
        d["name"]
        for x in inventory(f, stage)["operations"]
        for d in x["dimensions"]
        if not d["driven"] and not x["suppressed"]
    }
    check(edits and set(edits) <= valid, "寸法と加工の対応を確認してください。")
    write(stage / "operation-edits.json", edits)
    progress("複製で寸法を変更し、F3D を再読込中")
    report = rpc("operation_copy", project=stage.name)
    check(
        report.get("verified") and set(report["checked"]) == set(edits),
        "F3D の再読込に失敗しました。",
    )
    if cancelled():
        return
    progress("再計算した形状と SolidCraft のボディを照合中")
    if report["occurrences"]:
        import assembly

        out = new_project()
        shutil.copyfile(stage / "edited.f3d", out / "base.f3d")
        shutil.copyfile(stage / "after.json", out / "original.json")
        src = dict(
            name="copy",
            native=True,
            linked=0,
            stats=read(stage / "after.json")["stats"],
        )
        write(out / "source.json", src)
        assembly.import_assembly(out, src, None, progress=progress, cancelled=cancelled)
        if cancelled():
            return
        mapping = read(out / "mapping.json")
        check(
            not mapping["missing"]
            and mapping["groups"] == len(read(stage / "after.json")["groups"]),
            "再計算後のジョイントまたは剛性グループを復元できません。",
        )
    else:
        out = pull(local=stage / "edited.f3d")
    data = read(out / "fusion.json")
    remaining = measures(out / "model.sc")
    for item in read(stage / "after-shape.json"):
        i = next(
            (
                i
                for i, b in enumerate(remaining)
                if b["closed"]
                and math.isclose(
                    b["volume_mm3"], item["volume"], rel_tol=1e-4, abs_tol=0.001
                )
                and all(
                    abs(x - y) < 0.01
                    for k in ("min", "max")
                    for x, y in zip(b["bbox"][k], item["bbox"][k])
                )
            ),
            None,
        )
        check(i is not None, "再計算したボディの体積または外形が一致しません。")
        remaining.pop(i)
    check(not remaining and data["native"], "再計算後の構成が異なります。")
    for old, new in (
        ("after", "original"),
        ("after-dimensions", "dimensions"),
        ("targets", "targets"),
    ):
        if (stage / (old + ".json")).exists():
            shutil.copyfile(stage / (old + ".json"), out / (new + ".json"))
    if cancelled():
        return
    if not report["occurrences"] and not data["joints"]:
        progress("変更後の履歴を SolidCraft で再計算中")
        try:
            candidate = editable_download(
                out, dict(name="copy", version="", revision=0, parent="")
            )
            candidate_info = read(candidate / "fusion.json")
            if candidate_info.get("timeline", {}).get("replayed"):
                out, data = candidate, candidate_info
        except (
            RuntimeError,
            ValueError,
            OSError,
            subprocess.SubprocessError,
            KeyError,
        ):
            pass
    if not data.get("offlinePart") and not data.get("assembly"):
        data.update(geometryMode="solid")
        data["warnings"].append(
            "加工寸法は「操作の対応と寸法」から編集できます。SC は形状を表示しています。"
        )
    for key in ("version", "parent", "revision"):
        data.pop(key, None)
    data.update(
        name=read(f / "fusion.json")["name"].removesuffix("（寸法変更）")
        + "（寸法変更）",
        branch=True,
        operationCopy=True,
        origin=f.name,
        sourceSHA256=digest(archive(out)),
    )
    write(out / "fusion.json", data)
    write(out / "operation-result.json", report)
    return out


def release_opened(stage):
    import time

    marker = stage / "receive-close.json"
    if not marker.exists():
        return
    for _ in range(10):
        try:
            done = rpc("release_receive", project=stage.name, timeout=30)
        except RuntimeError:
            from cloud_library import fusion_running

            if fusion_running():
                if _ == 0:
                    continue
                raise
            # No temporary document can remain in an exited session.
            done = True
        if done:
            marker.unlink(missing_ok=True)
            return
        time.sleep(0.2)
    raise RuntimeError("参照先の文書を閉じられません。")


def fresh_cloud(row, scope, session, progress, cancelled):
    """Use only the selected version address, never a prior local project."""
    stage = new_project()
    try:
        result = scan_linked(
            None,
            row.version,
            scope["hub"],
            session,
            progress,
            cancelled,
            fresh=(stage, scope["id"], row.name),
        )
        if not result or cancelled():
            return
        if result != stage:
            return result
        if not cancelled():
            return fresh_assembly(
                stage / "input.f3d",
                row.name,
                progress,
                cancelled,
                expected=audit_at(stage),
            )
    finally:
        shutil.rmtree(stage, ignore_errors=True)


def scan_linked(
    f,
    version,
    hub,
    session,
    progress,
    cancelled,
    *,
    inspect_stage=None,
    owned=None,
    rebuild=False,
    fresh=None,
):
    """Inspect a pinned assembly without exporting, resolving to latest or saving it."""
    from link import BASE
    from cloud_library import fusion_running

    if fresh:
        check(version and fresh[1], "取得する版とフォルダを確認してください。")
    else:
        info = read(f / "fusion.json")
        check(
            info.get("linked") and version and version == info.get("version"),
            "受取時の版を確認できません。",
        )
    if owned is None:
        owned = not fusion_running()
    session.connect(True)
    active = rpc("hubs", timeout=60)["active"]
    stage = fresh[0] if fresh else inspect_stage or new_project()
    switched = False
    if hub and active != hub:
        check(
            owned, "Fusion の作業中のハブは切り替えません。対象のハブを開いてください。"
        )
        owner = read(BASE / "started.json")["owner"]
        rpc("version_hub", fromHub=active, toHub=hub, owner=owner, timeout=120)
        switched = True

    last = None

    def observe():
        nonlocal last
        if cancelled():
            (stage / "receive.stop").touch(exist_ok=True)
        message = stage / "receive.json"
        if message.is_file():
            current = read(message)
            if current != last:
                progress(current)
                last = current

    def release():
        release_opened(stage)

    try:
        if inspect_stage is not None and rebuild:
            return linked_assembly(
                stage, version, info["name"], progress, cancelled, observe
            )
        if inspect_stage is not None:
            from operation_frames import collect
            from assembly_timeline import indices

            collect(stage, indices(inventory(f, stage)), progress, cancelled, version)
            return stage

        progress("指定版の参照先と全加工を読み取り中")
        try:
            response = rpc(
                "snapshot",
                project=stage.name,
                version=version,
                part=True,
                operationsOnly=True,
                exportSingle=bool(fresh),
                watchReceive=True,
                on_wait=observe,
            )
        finally:
            release()
        if cancelled() or response.get("cancelled"):
            return
        actual = read(stage / "original.json")
        if fresh:
            check(
                response["version"] == version and response["parent"] == fresh[1],
                "指定した版またはフォルダと一致しません。",
            )
            check(actual["occ"], "アセンブリを選択してください。")
            if response["linked"]:
                # Every link belongs to the pinned design, regardless of depth.
                return linked_assembly(
                    stage, version, fresh[2], progress, cancelled, observe
                )
            return stage
        baseline = audit_at(f)
        check(
            response["version"] == version
            and response["parent"] == info["parent"]
            and baseline["stats"] == actual["stats"]
            and [x[1:] for x in baseline["history"]]
            == [x[1:] for x in actual["history"]],
            "受取時の構成と異なるため紐付けを止めました。",
        )
        return stage
    finally:
        if switched:
            rpc("version_hub", fromHub=hub, toHub=active, owner=owner, timeout=120)


def index_location(f):
    from auto_export import digest
    from link import LIB

    info = read(f / "fusion.json")
    reference = f / ("baseline.sc" if (f / "baseline.sc").is_file() else "model.sc")
    cache = LIB / "operation-index" / (f.name + ".json")
    key = dict(version=info.get("version"), model=digest(reference), schema=4)
    return cache, key


def save_index(f, data):
    cache, key = index_location(f)
    cache.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    write(cache, dict(key=key, data=data))


def library_map(f, scan=None):
    cache, key = index_location(f)
    previous = None
    if cache.is_file():
        try:
            previous = read(cache)
            if previous["key"] == dict(key, schema=3):
                # Older caches still hold correctly scoped STEP assets. Re-index
                # expressions from the exact matching baseline before reusing them.
                doc = document(
                    f / ("baseline.sc" if (f / "baseline.sc").is_file() else "model.sc")
                )
                refs = defaultdict(list)
                names = {row["name"] for row in doc.get("params", [])}
                for feature in doc.get("features", []):
                    for name, path in param_paths(feature, names):
                        refs[name].append(dict(feature=feature["id"], path=path))
                for op in previous["data"]["operations"]:
                    for dim in op["dimensions"]:
                        param = dim.get("scParam", "")
                        if re.fullmatch(r"F\d+_[a-zA-Z]+_d\d+", param):
                            dim["paths"] = refs[param]
                previous["key"] = key
            previous = previous["data"] if previous["key"] == key else None
            if not scan and previous:
                return previous
        except (OSError, ValueError, KeyError, TypeError):
            previous = None
    data = inventory(f, scan)
    data["canPosition"] = (f / "mapping.json").is_file()
    if scan:
        from operation_frames import store_assets, asset, bind

        if (scan / "frames.json").exists():
            data["assets"] = store_assets(scan)
        elif (
            previous
            and previous.get("assets")
            and [(x["index"], x["type"], x["suppressed"]) for x in data["operations"]]
            == [
                (x["index"], x["type"], x["suppressed"]) for x in previous["operations"]
            ]
        ):
            data["assets"] = previous["assets"]
        if data.get("assets"):
            try:
                bind(data, read(asset(data, "frames.json")))
            except (OSError, ValueError, KeyError, RuntimeError):
                data.pop("assets", None)
    if (f / "inline.json").exists():
        from assembly_timeline import bind as bind_assembly

        bind_assembly(data, read(f / "inline.json"), document(f / "baseline.sc"))
    if scan:
        save_index(f, data)
    return data


def review_copy(f, row, scope, job, session, progress, allow):
    from cloud_library import fusion_running

    from operation_frames import collect
    from assembly_timeline import indices, upgrade, eligible, wholly_mesh

    owned = not fusion_running()
    available = bool(archive(f))
    stage = None
    if available and (allow or fusion_running()):
        stage = scan_archive(f, session, progress)
    elif row.linked and row.version and scope and allow:
        stage = scan_linked(
            f, row.version, scope["hub"], session, progress, job.cancelled
        )
    try:
        if job.cancelled():
            return
        progress("加工・配置・ジョイントの対応を照合中")
        inspected = False
        while True:
            data = library_map(f, stage)
            fields = {} if available and stage else local_fields(f, data)
            if fields:
                data["localFields"] = fields
                expressions = {
                    x["name"]: x["expr"]
                    for x in document(f / "model.sc").get("params", [])
                }
                for op in data["operations"]:
                    for dim in op["dimensions"]:
                        if not op.get("document") and dim["name"] in fields:
                            dim["expr"] = expressions[fields[dim["name"]]]
            data["canInspect"] = bool(stage and not inspected and indices(data))
            data["fresh"] = bool(stage and audit_at(stage).get("occ"))
            data["linkedSource"] = data["fresh"] and not available
            data["canUpgrade"] = data["fresh"] or eligible(f, data)
            data["canSolidify"] = (
                not data["fresh"]
                and data["canUpgrade"]
                and any(wholly_mesh(op) for op in data["operations"])
            )
            edits = job.review_operations(
                row.name, data, bool(fields or (available and stage)), available
            )
            if edits != "inspect" or job.cancelled():
                break
            check(data["canInspect"], "操作の再照合には Fusion の起動が必要です。")
            if owned and not fusion_running():
                session.active = False
                session.connect(not available)
            if available:
                collect(stage, indices(inventory(f, stage)), progress, job.cancelled)
            else:
                scan_linked(
                    f,
                    row.version,
                    scope["hub"],
                    session,
                    progress,
                    job.cancelled,
                    inspect_stage=stage,
                    owned=owned,
                )
            if job.cancelled():
                return
            inspected = True
        if edits == "fresh" and not job.cancelled():
            check(stage and data["fresh"], "元のアセンブリを開き直してください。")
            if not available:
                return scan_linked(
                    f,
                    row.version,
                    scope["hub"],
                    session,
                    progress,
                    job.cancelled,
                    inspect_stage=stage,
                    owned=owned,
                    rebuild=True,
                )
            session.connect(False)
            return fresh_assembly(
                stage / "input.f3d",
                row.name,
                progress,
                job.cancelled,
                expected=audit_at(stage),
            )
        if edits in ("upgrade", "shapes") and not job.cancelled():
            from whole import copy_context

            return upgrade(
                f,
                data,
                progress,
                job.cancelled,
                shapes=edits == "shapes",
                context=copy_context if read(f / "fusion.json").get("four") else None,
            )
        if not edits or job.cancelled():
            return
        if fields:
            return edit_sc(f, fields, edits, row.path, progress, job.cancelled)
        check(
            available and stage is not None,
            "寸法の編集には単独の F3D と Fusion が必要です。",
        )
        return edit_copy(f, stage, edits, progress, job.cancelled)
    finally:
        # Only our unpublished scratch stage. The original and the new project are independent.
        if stage is not None and not (stage / "operation-edits.json").exists():
            shutil.rmtree(stage, ignore_errors=True)


def local_fields(f, data):
    """Enable only fields whose SC parameters have a verified writeback route."""
    info = read(f / "fusion.json")
    if info.get("four"):
        from whole import controls

        allowed = {name for name, _ in controls(f)}
    elif info.get("timeline", {}).get("replayed") and info.get("offlinePart"):
        allowed = {p["name"] for p in document(f / "model.sc").get("params", [])}
    else:
        return {}
    return {
        d["name"]: d["scParam"]
        for op in data["operations"]
        for d in op["dimensions"]
        if not op.get("document")
        and d.get("scParam") in allowed
        and not op["suppressed"]
        and not d.get("driven")
    }


def edit_sc(f, fields, edits, path, progress, cancelled):
    from solid import run, INSPECT
    from auto_export import duplicate
    from library import safe
    from tempfile import TemporaryDirectory
    from pathlib import Path

    check(
        edits and set(edits) <= fields.keys(),
        "SC で一意に特定できない寸法が含まれます。",
    )
    info = read(f / "fusion.json")
    progress("SolidCraft で寸法を変更して再計算中")
    with TemporaryDirectory() as temp:
        work = Path(temp)
        out = work / "source.sc"
        commands = [
            ("parameters.change", dict(name=fields[name], expression=value))
            for name, value in edits.items()
        ]
        # parameters.change recomputes its dependents. The validator below also
        # checks the full saved model before it can appear in the library.
        run(commands + INSPECT, f / "model.sc", out)
        if cancelled():
            return
        if info.get("four"):
            from whole import edits as validate

            changes = validate(f, out)
            check(
                set(edits) <= set(changes["dimensions"]),
                "変更が寸法に反映されていません。",
            )
        else:
            from part_edit import plan_part

            changes = plan_part(f, work)
            check(set(edits) <= set(changes), "変更が寸法に反映されていません。")
        if cancelled():
            return
        target = path.with_name(safe(path.stem) + "（寸法変更）.sc")
        new, _ = duplicate(target, f, source=out, exact=True)
        return new


def verify_reference_versions(work):
    """A wrapper must resolve the direct children recorded by the pinned parent."""
    pins = read(work / "pinned-links.json")
    refs = pins["references"]
    check(refs and refs == pins["source"], "複製の外部参照が指定版と異なります。")
    if (work / "references.json").is_file():
        check(
            sorted(x["version"] for x in read(work / "references.json")) == refs,
            "取込中に参照先の版が変化しました。",
        )


def linked_assembly(
    work, version, name, progress, cancelled, observe, *, captured=False
):
    from assembly_timeline import machining_indices
    from operation_frames import collect

    if captured:
        meta = read(work / "source.json")
        check(
            meta["version"] == version
            and meta["linked"]
            and (work / "mesh-index.json").is_file(),
            "指定版の精密形状を確認できません。",
        )
    else:
        progress("参照先の配置と加工対象の精密形状を取得中")
        try:
            rpc(
                "geometry",
                project=work.name,
                version=version,
                precise=True,
                allDefinitions=True,
                watchReceive=True,
                on_wait=observe,
                timeout=2400,
            )
        finally:
            release_opened(work)
    if cancelled():
        return
    meta = dict(
        name=name,
        assembly=True,
        linked=True,
        native=False,
        linkedTimeline=True,
        geometryMode="solid",
        sourceVersion=version,
        sourceHub=rpc("hubs", timeout=60)["active"],
        warnings=[
            "参照先は受取時の版を使います。Fusion で開くときは対応する変更を未保存の複製に反映します。"
        ],
    )
    write(work / "source.json", meta)
    # Ask Fusion once about the active operations. Avoid repeatedly rebuilding
    # unrelated STEP definitions for each intermediate feature solve.
    raw = audit_at(work)["history"]
    indices = machining_indices(
        dict(
            operations=[
                dict(index=i, type=t.split("::")[-1], suppressed=s)
                for i, (_, t, s, _) in enumerate(raw)
            ]
        )
    )
    collect(work, indices, progress, cancelled, version)
    if cancelled():
        return
    release_opened(work)
    verify_reference_versions(work)
    from external_history import capture

    capture(work, progress, cancelled)
    if cancelled():
        return
    return solve_linked(work, meta, progress, cancelled)


def solve_linked(work, meta, progress, cancelled):
    from assembly import mesh_source, repair

    verify_reference_versions(work)
    frames = optional(work, "frames", {})
    index = read(work / "mesh-index.json")
    owners = {owner for r in frames.values() for owner in r.get("owners", [])}
    used = {index["root"]} | {x["type"] for x in index["nodes"] if x["key"] in owners}
    precise = used.intersection(index["precise"])
    write(work / "deferred.json", sorted(set(index["precise"]) - precise))
    progress("全配置とジョイントを組立内に復元中")
    mesh_source(work, work / "geometry.sc", precise=precise)
    report = repair(work, work / "geometry.sc", work / "baseline.sc", False)
    meta.update(mapped=len(report["mapping"]), groupCount=report["groups"])
    if report["missing"]:
        meta["warnings"].append(
            f"ジョイント {len(report['missing'])} 件は接続を確認できません。"
        )
    index = read(work / "mesh-index.json")
    count = sum(
        len(index["items"][key])
        for key in [index["root"]] + [n["type"] for n in index["nodes"]]
        if key not in index["precise"]
    )
    if count:
        meta["geometryMode"] = "mixed"
        meta["warnings"].append(f"{count} ボディは表示用メッシュです。")
    write(work / "fusion.json", meta)
    data = inventory(work)
    if cancelled():
        return
    if not cancelled():
        return compile_fresh(work, data, progress, cancelled)


def fresh_assembly(source, name, progress, cancelled, *, expected=None):
    """Start only from an independent F3D. No project metadata or previous conversion."""
    from auto_export import digest
    from assembly import mesh_source, repair, verify_solids
    from assembly_timeline import machining_indices
    from operation_frames import collect

    work = new_project()
    keep = False
    try:
        last = None

        def observe():
            nonlocal last
            if cancelled():
                (work / "receive.stop").touch(exist_ok=True)
            if (work / "receive.json").exists():
                msg = read(work / "receive.json")
                if last != msg:
                    progress(msg)
                    last = msg

        def proceed():
            check(not cancelled(), "読み込みを中止しました。")

        progress("F3D の履歴と構成を新たに読み取り中")
        proceed()
        local = work / "input.f3d"
        shutil.copyfile(source, local)
        sha = digest(local)
        check(sha == digest(source), "読込中に元データが変わりました。")
        rpc("operation_scan", project=work.name)
        original = audit_at(work)
        check(original.get("occ"), "アセンブリを選択してください。")
        if expected:
            from native import near

            check(
                original["occ"].keys() == expected["occ"].keys()
                and all(
                    n == expected["occ"][key][0] and near(pose, expected["occ"][key][1])
                    for key, (n, pose) in original["occ"].items()
                )
                and original["stats"]["bodies"] == expected["stats"]["bodies"]
                and [
                    (j["type"], j["a"], j["b"], j["suppressed"])
                    for j in original["joints"]
                ]
                == [
                    (j["type"], j["a"], j["b"], j["suppressed"])
                    for j in expected["joints"]
                ]
                and original["groups"] == expected["groups"],
                "独立化後の形状・配置・拘束を照合できません。",
            )
        proceed()
        shutil.copyfile(local, work / "base.f3d")
        meta = dict(
            name=name,
            assembly=True,
            native=True,
            linked=False,
            sourceSHA256=sha,
            warnings=[],
        )
        write(work / "source.json", meta)
        progress("全コンポーネントの入力形状を取得中")
        rpc(
            "geometry",
            project=work.name,
            precise=True,
            allDefinitions=True,
            watchReceive=True,
            on_wait=observe,
            timeout=2400,
        )
        proceed()
        base = work / "baseline.sc"
        try:
            index = read(work / "mesh-index.json")
            mixed = any(
                rows and k not in index.get("precise", {})
                for k, rows in index["items"].items()
            )
            mesh_source(
                work, work / "geometry.sc", precise="available" if mixed else True
            )
            report = repair(work, work / "geometry.sc", base, False)
            if mixed:
                counts = Counter([index["root"]] + [x["type"] for x in index["nodes"]])
                count = sum(
                    counts[k] * len(v)
                    for k, v in index["items"].items()
                    if k not in index["precise"]
                )
                meta["warnings"].append(f"{count} ボディは表示用メッシュです。")
                meta["geometryMode"] = "mixed"
            elif all(
                b["solid"]
                for definition in index["precise"].values()
                for b in definition["bodies"]
            ):
                report["solidBodies"] = verify_solids(work, base)
            else:
                # An intentional surface is a BRep operand too. Do not downgrade
                # an assembly just because one of its bodies encloses no volume.
                from assembly_timeline import check_definitions
                from solid import measures

                measured = measures(base, on_wait=observe)
                check(
                    len(measured) == original["stats"]["bodies"],
                    "開いた面を含む設計のボディ数が一致しません。",
                )
                check_definitions(index, document(base), measured, meta)
                meta["geometryMode"] = "solid"
        except (KeyError, ValueError, RuntimeError, subprocess.SubprocessError):
            proceed()
            from assembly import import_assembly

            progress("別の変換方法で履歴と形状を照合中")
            import_assembly(work, meta, None, progress=progress, cancelled=cancelled)
            proceed()
            check(base.exists(), "組立の復元を確認できません。")
            report = read(work / "mapping.json")
            meta.update(read(work / "fusion.json"))
        write(work / "mapping.json", report)
        meta.update(mapped=len(report["mapping"]), groupCount=report["groups"])
        if report["missing"]:
            meta["warnings"].append(
                f"ジョイント {len(report['missing'])} 件は F3D にのみ保持されています。"
            )
        write(work / "fusion.json", meta)
        proceed()
        data = inventory(work)
        collect(work, machining_indices(data), progress, cancelled)
        proceed()
        try:
            return compile_fresh(work, data, progress, cancelled)
        except (ValueError, RuntimeError, subprocess.SubprocessError) as exc:
            proceed()
            # Keep the verified assembly and every unmapped source operation.
            # Never claim an unverified replacement was compiled.
            progress(
                "加工の変換に制限があります。元の履歴と確認済みの形状を保持します。"
            )
            meta.update(
                name=name + "（部分変換）",
                primary=False,
                branch=True,
                operationCopy=True,
                featureCount=len(document(base)["features"]),
            )
            meta["warnings"].append(
                "組立内での加工展開を保留しました。" + str(exc)[:180]
            )
            write(work / "fusion.json", meta)
            if not (work / "model.sc").exists():
                shutil.copyfile(base, work / "model.sc")
            keep = True
            return work
    finally:
        if not keep:
            from link import LIB

            (LIB / "operation-index" / (work.name + ".json")).unlink(missing_ok=True)
            shutil.rmtree(work, ignore_errors=True)


def compile_fresh(work, data, progress, cancelled):
    from assembly_timeline import machining_indices, upgrade
    from operation_frames import store_assets, bind

    data["canPosition"] = True
    if (work / "frames.json").is_file():
        data["assets"] = store_assets(work, fresh=True)
        bind(data, read(work / "frames.json"))
    out = upgrade(work, data, progress, cancelled)
    info = read(out / "fusion.json")
    info.pop("origin", None)
    recipe = read(out / "inline.json")
    if info.get("linkedTimeline") and (out / "pinned-links.json").is_file():
        from assembly_history import linked_parameters

        linked_parameters(recipe, read(work / "frames.json"))
        write(out / "inline.json", recipe)
    wanted = set(machining_indices(data))
    bound = {row["index"] for row in recipe["bindings"]}
    info["inAssembly"] = {
        "confirmed": len(bound & wanted),
        "total": len(wanted),
    }
    child_indices = {op["index"] for op in data["operations"] if op.get("document")}
    if (work / "children.json").exists():
        documents = read(work / "children.json")
        unseen = sum(bool(x.get("unplaced")) for x in documents)
        info["inAssembly"].update(
            childHistory=len(child_indices),
            childTotal=len(child_indices & wanted),
            childConfirmed=len(child_indices & bound & wanted),
            unplaced=unseen,
        )
        if unseen:
            info["warnings"].append(f"参照先 {unseen} 件の配置を確認できません。")
    relations = {
        (row["index"], n)
        for row in recipe["bindings"]
        for n in range(len(row.get("relations", [])))
    }
    if relations:
        info["inAssembly"]["relations"] = len(relations)
    if recipe.get("unresolvedConstraints"):
        info["warnings"].append(
            f"スケッチ {len(recipe['unresolvedConstraints'])} 件の幾何拘束は再計算で一致しませんでした。"
        )
    sketch_only = {x["index"] for x in recipe["bindings"] if x.get("geometryOnly")}
    removed = {x["index"] for x in recipe["bindings"] if x.get("historical")}
    protected = {
        row["index"]
        for row in recipe["bindings"]
        if row.get("fixedCurves") or row.get("fixedPoints")
    }
    if protected:
        info["inAssembly"]["protectedSketches"] = len(protected)
        info["warnings"].append(
            f"スケッチ {len(protected)} 件に投影または固定箇所があります。SolidCraft で位置を固定し、元の拘束は Fusion に残します。"
        )
    if removed:
        info["inAssembly"]["historical"] = len(removed)
        info["warnings"].append(
            f"{len(removed)} 件は削除前のボディの加工です。履歴の除去操作より前で確認できます。"
        )
    if sketch_only:
        info["inAssembly"]["sketchOnly"] = len(sketch_only)
        info["warnings"].append(
            f"編集できる操作のうち {len(sketch_only)} 件はスケッチの曲線だけを編集できます。ボディの加工とは連動せず、拘束の復元は一部に限られます。"
        )
    if wanted - bound:
        info["warnings"].append(
            f"組立内で個別編集できる加工・スケッチ・作業平面は {len(bound & wanted)} / {len(wanted)} 件です。ほかの操作は元の設計で確認してください。"
        )
    write(out / "fusion.json", info)
    return out
