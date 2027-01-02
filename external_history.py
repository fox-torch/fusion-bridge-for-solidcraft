"""Join version-scoped operation records without merging the source timelines."""

from collections import defaultdict, deque
from copy import deepcopy
import shutil

from link import read, write, new_project, rpc
from solid import check


def addresses(index):
    by_version = defaultdict(list)
    for node in index["nodes"]:
        if node.get("reference"):
            by_version[node["reference"]].append(node["key"])
    return by_version


def read_scope(folder, ref, progress, cancelled):
    """Use a separate, new scratch directory for each exact revision."""
    from operation_links import release_opened, verify_reference_versions
    from operation_frames import collect
    from assembly_timeline import machining_indices

    version = ref["version"]

    def observe():
        if cancelled():
            (folder / "receive.stop").touch(exist_ok=True)

    try:
        result = rpc(
            "snapshot",
            project=folder.name,
            version=version,
            part=True,
            operationsOnly=True,
            exportSingle=True,
            watchReceive=True,
            timeout=2400,
            on_wait=observe,
        )
    finally:
        release_opened(folder)
    if cancelled() or result.get("cancelled"):
        return
    check(result["version"] == version, "子設計の版が変わりました。")
    hist = read(folder / "original.json")["history"]
    indices = machining_indices(
        dict(
            operations=[
                dict(index=i, type=x[1].split("::")[-1], suppressed=x[2])
                for i, x in enumerate(hist)
            ]
        )
    )
    if indices:
        try:
            collect(
                folder,
                indices,
                progress,
                cancelled,
                version if result["linked"] else None,
            )
        finally:
            release_opened(folder)
        if result["linked"] and not cancelled():
            verify_reference_versions(folder)
    return result


def merge_scope(stage, child, version, name, paths, offset, frames, known):
    """Translate local operands and target paths into disjoint assembly addresses."""
    original = read(child / "original.json")
    history = original["history"]
    check(paths and set(paths) <= known, "参照部品の配置を照合できません。")
    dims = (
        read(child / "dimensions.json") if (child / "dimensions.json").is_file() else []
    )
    local = read(child / "frames.json") if (child / "frames.json").is_file() else {}
    rows = {}
    for key, source in local.items():
        i = int(key)
        global_id = offset + i
        check(
            0 <= i < len(history)
            and source["type"] == history[i][1].split("::")[-1]
            and str(global_id) not in frames,
            "子設計の履歴番号が異なります。",
        )
        data = deepcopy(source)
        owners = (
            paths
            if data.get("root")
            else [
                parent + "+" + rel
                for parent in paths
                for rel in source.get("owners", [])
            ]
        )
        if not owners or not set(owners) <= known:
            continue
        data.update(
            root=False,
            owners=owners,
            document=version,
            localIndex=i,
            component=f"ref/{offset}/{source.get('component', '')}",
        )
        if data.get("sketchIndex") is not None:
            check(
                0 <= data["sketchIndex"] < len(history),
                "子設計のスケッチ番号が異なります。",
            )
            data["sketchIndex"] += offset
        for step in data.get("steps", []):
            slot = step["slot"]
            check(
                type(slot) is int
                and slot >= 0
                and step["file"] == f"frame-{i}-{slot}.step",
                "形状の参照元が異なります。",
            )
            source_file = child / step["file"]
            step["file"] = f"frame-{global_id}-{slot}.step"
            with (
                source_file.open("rb") as src,
                (stage / step["file"]).open("xb") as dest,
            ):
                shutil.copyfileobj(src, dest)
        rows[str(global_id)] = data
    frames.update(rows)
    return dict(
        version=version,
        name=name,
        paths=paths,
        start=offset,
        history=history,
        dimensions=dims,
    )


def capture(stage, progress, cancelled, *, reader=read_scope):
    index = read(stage / "mesh-index.json")
    paths = addresses(index)
    refs = read(stage / "references.json")
    known = set(read(stage / "original.json")["occ"])
    frames = read(stage / "frames.json")
    start = len(read(stage / "original.json")["history"])
    # Resolve placements separately from reading documents. A shared definition
    # can first appear directly and later via another (possibly repeated) parent.
    sources = {}
    try:
        return collect_scopes(
            stage,
            refs,
            paths,
            known,
            frames,
            start,
            sources,
            progress,
            cancelled,
            reader,
        )
    finally:
        # Only readers that returned successfully have relinquished their RPC folder.
        for child in sources.values():
            shutil.rmtree(child, ignore_errors=True)


def collect_scopes(
    stage, refs, paths, known, frames, start, sources, progress, cancelled, reader
):
    links = {}
    queue = deque((r, key) for r in refs for key in paths[r["version"]])
    names = {r["version"]: r["name"] for r in refs}
    placed = {}
    while queue:
        if cancelled():
            return
        ref, path = queue.popleft()
        v = ref["version"]
        check(
            path in known and placed.get(path, v) == v,
            "参照部品の配置と版が一致しません。",
        )
        if path in placed:
            continue
        placed[path] = v
        if v not in sources:
            progress(
                f"参照部品の履歴を確認中（{len(sources) + 1} / {len(names)}）　{ref['name']}"
            )
            child = new_project()
            result = reader(child, ref, progress, cancelled)
            if not result or cancelled():
                shutil.rmtree(child, ignore_errors=True)
                return
            check(result["version"] == v, "参照部品の版が異なります。")
            sources[v] = child
            children = read(child / "references.json") if result["linked"] else []
            check(
                len(children) == result["linked"],
                "参照部品の下位の版を照合できません。",
            )
            links[v] = children
            for sub in children:
                names[sub["version"]] = sub["name"]
        for sub in links[v]:
            for relative in sub.get("paths", []):
                key = path + "+" + relative
                if key in known:
                    queue.append((sub, key))
    tree = []
    for v, name in names.items():
        if cancelled():
            return
        if v not in sources:
            tree.append(dict(version=v, name=name, unplaced=True))
            continue
        roots = [path for path, pin in placed.items() if pin == v]
        child = sources[v]
        scope = merge_scope(stage, child, v, name, roots, start, frames, known)
        start += len(scope["history"])
        tree.append(scope)
    split_definitions(stage, tree, frames)
    write(stage / "children.json", tree)
    write(stage / "frames.json", frames)
    return tree


def append_operations(folder, data):
    if not (folder / "children.json").exists():
        return data
    for scope in read(folder / "children.json"):
        if scope.get("unplaced"):
            continue
        check(
            len(data["operations"]) == scope["start"],
            "親と子の履歴の範囲が異なります。",
        )
        dims = defaultdict(list)
        for d in scope["dimensions"]:
            dims[d.get("index")].append(dict(d, paths=[]))
        for i, (name, typ, suppressed, health) in enumerate(scope["history"]):
            data["operations"].append(
                dict(
                    index=scope["start"] + i,
                    document=scope["version"],
                    localIndex=i,
                    name=f"{scope['name']} / {i + 1} {name}",
                    type=typ.split("::")[-1],
                    suppressed=suppressed,
                    health=health,
                    features=[],
                    dimensions=dims[i],
                    placements=len(scope["paths"]),
                    links=[],
                )
            )
    return data


def split_definitions(stage, tree, frames):
    """Two independent files (e.g. Save As) can share a component GUID.
    For a collision use the owning design's final, verified feature state.
    No body name, mesh, or volume is used to decide which owner to use.
    """
    index = read(stage / "mesh-index.json")
    owners = {key: scope for scope in tree for key in scope.get("paths", [])}
    definitions = defaultdict(set)
    for node in index["nodes"]:
        if node["key"] in owners:
            definitions[node["type"]].add(owners[node["key"]]["start"])
    conflicts = {t for t, versions in definitions.items() if len(versions) > 1}
    if not conflicts:
        return
    import re

    seq = max(
        [
            int(m[1])
            for x in index["precise"].values()
            if (m := re.fullmatch(r"definition-(\d+)\.step", x["file"]))
        ]
        + [0]
    )
    for node in index["nodes"]:
        original = node["type"]
        scope = owners.get(node["key"])
        if original not in conflicts or not scope:
            continue
        key = f"{original}@{scope['start']}"
        node["type"] = key
        if key in index["items"]:
            continue
        if not index["items"][original]:
            index["items"][key] = []
            continue
        active = [
            scope["start"] + i for i, h in enumerate(scope["history"]) if not h[2]
        ]
        last = frames.get(str(active[-1]), {}) if active else {}
        final = [item for item in last.get("steps", []) if item["slot"] == 0]
        check(
            len(final) == 1
            and last.get("document") == scope["version"]
            and set(last["owners"]) == set(scope["paths"])
            and not last.get("error"),
            "同じ部品 ID を使う別設計の最終形状を確認できません。",
        )
        step = final[0]
        check(
            step["bodies"]
            and len(step["bodies"]) == len(step["volumes"])
            and step["file"] == f"frame-{active[-1]}-0.step",
            "参照部品の形状の出所が異なります。",
        )
        seq += 1
        file = f"definition-{seq}.step"
        with (
            (stage / step["file"]).open("rb") as src,
            (stage / file).open("xb") as dest,
        ):
            shutil.copyfileobj(src, dest)
        index["items"][key] = [dict(name=name) for name in step["bodies"]]
        index["precise"][key] = dict(
            file=file,
            bodies=[dict(solid=v is not None, volume=v or 0) for v in step["volumes"]],
        )
    write(stage / "mesh-index.json", index)
