"""Export a new independent design with an embedded editable SC assembly."""

from collections import Counter
from contextlib import contextmanager
import shutil
import uuid

import numpy as np

from assembly import document, mat
from auto_export import digest
from link import read, rpc, write
from native import changes_for, near
from solid import check


def child_replays(doc, inline, volumes):
    """Promote edited, self-contained child profiles only after a complete solve."""
    changed = [
        (kind, item)
        for kind, rows in inline.items()
        for item in rows
        if item.get("component")
    ]
    if not changed:
        return {}
    for kind, item in changed:
        check(
            kind == "extrusions"
            and item.get("operation", 3) == 3
            and item.get("owners")
            and not item.get("historical"),
            "子部品の独立出力は単一の新規ボディを作る押し出し距離に対応します。",
        )
    plans = {}
    for _, item in changed:
        features = [
            x for x in doc["features"] if x.get("component") == item["component"]
        ]
        check(
            [r["type"] for r in features] == ["sketch", "extrude"],
            "複数の加工を含む子部品は独立出力できません。",
        )
        sk, ex = features
        check(
            ex["id"] == item["id"]
            and ex["sketch"] == sk["id"]
            and ex["operation"] == "new_body"
            and len(ex["body_names"]) == 1
            and sk["plane"]["type"] == "custom"
            and all(not x.get("suppressed") for x in features)
            and all(c["type"] in ("circle", "line") for c in sk["sketch"]["curves"]),
            "子部品のスケッチと押し出しを照合できません。",
        )
        for path in item["owners"]:
            check(path not in plans, "子部品の配置が重複しました。")
            plans[path] = dict(
                sketch=sk,
                extrude=dict(ex, profiles=dict(type="all")),
                distance=item["target"],
            )
    for path, plan in plans.items():
        check(volumes.get(path, 0) > 0, "子部品の体積を確認できません。")
        plan["volume"] = volumes[path]
    return plans


def plan(f, build):
    info = read(f / "fusion.json")
    check(
        info.get("linkedTimeline") and info.get("sourceVersion"),
        "参照元を確認してください。",
    )
    model = build / "source.sc"
    check(
        model.stat().st_size <= 512 * 1024**2,
        "SC は 512 MiB 以下に対応しています。",
    )
    doc = document(model)
    original = read(f / "original.json")
    mapping = read(f / "mapping.json")
    changes, _ = changes_for(f, model, allow_unchanged=True)
    inline = changes.get("inline", {})
    check(
        not changes["names"]
        and not changes["motion"]
        and not changes["cuts"]
        and not inline.get("planes")
        and all(
            not row.get("historical") for values in inline.values() for row in values
        ),
        "独立 F3D の出力はルートの加工と剛性ジョイントの配置変更に対応しています。",
    )
    replay = child_replays(doc, inline, changes.get("seriesVolumes", {}))
    recipe = read(f / "inline.json")
    standalone = {
        x["index"]: x["id"]
        for x in recipe["bindings"]
        if x.get("geometryOnly") and not x["component"]
    }
    separate = set(standalone.values())
    separate.update(recipe.get("auxiliary", []))
    guides = []
    by_id = {row["id"]: row for row in doc["features"]}
    for change in inline.get("sketches", []):
        fid = standalone.get(change["index"])
        check(
            fid is not None,
            "加工に使うスケッチの変更は「Fusion で開く」で確認してください。",
        )
        row = by_id[fid]
        check(
            row["plane"]["type"] == "custom"
            and all(c["type"] in ("line", "circle") for c in row["sketch"]["curves"]),
            "独立 F3D では線分と円の平面スケッチを反映できます。",
        )
        guides.append(row)
    root = [
        x for x in doc["features"] if not x.get("component") and x["id"] not in separate
    ]
    if any(x["type"] in ("import", "mesh_import") for x in root):
        check(
            not any(
                not row["component"]
                for k, rows in inline.items()
                if k != "sketches"
                for row in rows
            ),
            "ルートの取込形状を変更できません。",
        )
        root = []
    poses = changes["poses"]
    nodes = read(f / "mesh-index.json")["nodes"]
    parents = {x["parent"] for x in nodes}
    tree = []
    for n in nodes:
        k = n["key"]
        parent = n["parent"]
        local = mat(poses[k])
        if parent:
            local = np.linalg.solve(mat(poses[parent]), local)
        tree.append(
            dict(
                key=k,
                parent=parent,
                branch=k in parents,
                local=local.tolist(),
                definition=n.get("type"),
            )
        )
    joints = [
        x for i, x in enumerate(original["joints"]) if i not in mapping["missing"]
    ]
    groups = [
        x for x in original["groups"] if not x["suppressed"] and len(x["members"]) > 1
    ]
    check(set(replay) <= set(poses), "子部品の配置が見つかりません。")
    write(build / "changes.json", changes)
    write(
        build / "assembly.json",
        dict(
            nodes=tree,
            joints=joints,
            groups=groups,
            root=root,
            guides=guides,
            children=replay,
        ),
    )


def verify(f, build):
    original = read(f / "original.json")
    edits = read(build / "changes.json")
    spec = read(build / "assembly.json")
    remap = read(build / "remap.json")
    after = read(build / "returned.json")
    before = read(build / "applied.json")
    check(
        before.keys() == after.keys()
        and all(after[k] == before[k] for k in before if k not in ("occ", "joints"))
        and before["occ"].keys() == after["occ"].keys()
        and len(before["joints"]) == len(after["joints"]),
        "書き出した組立が再読込で変化しました。",
    )
    for left, right in zip(before["joints"], after["joints"]):
        check(
            dict(left, axis=right["axis"]) == right
            and (
                left["axis"] == right["axis"]
                or left["axis"] is not None
                and right["axis"] is not None
                and near(left["axis"], right["axis"], 1e-8)
            ),
            "再読込後にジョイントが変化しました。",
        )
    from assembly_timeline import number

    lengths = [
        x["value"] * 10
        for x in read(build / "returned-dimensions.json")
        if x["type"].endswith("::ExtrudeFeature")
        and x["role"] == "AlongDistance"
        and x["unit"] == "mm"
    ]
    wanted = [
        number(x["extent"]["distance"], "mm")[0]
        for x in spec["root"]
        if x["type"] == "extrude"
    ]
    wanted.extend(x["distance"] for x in spec.get("children", {}).values())
    check(
        len(lengths) == len(wanted) and near(sorted(lengths), sorted(wanted)),
        "押し出し距離を確認できません。",
    )
    check(
        after["stats"]["bodies"] == original["stats"]["bodies"]
        and remap.keys() == edits["poses"].keys() == original["occ"].keys()
        and len(set(remap.values())) == len(remap)
        and set(remap.values()) == after["occ"].keys(),
        "配置とボディ数を照合できません。",
    )
    for key, new in remap.items():
        count, pose = after["occ"][new]
        check(
            count == original["occ"][key][0] == before["occ"][new][0]
            and near(pose, edits["poses"][key])
            and near(pose, before["occ"][new][1]),
            "部品配置の不一致 " + key,
        )

    def endpoints(j, keys):
        return j["type"], keys[j["a"]], keys[j["b"]]

    actual = {k: k for k in after["occ"]}
    check(
        Counter(endpoints(x, remap) for x in spec["joints"])
        == Counter(endpoints(x, actual) for x in after["joints"]),
        "接続先が一致しません。",
    )

    def groups(rows, keys):
        return Counter(tuple(sorted(keys[k] for k in x["members"])) for x in rows)

    check(
        groups(spec["groups"], remap) == groups(after["groups"], actual),
        "剛性グループの構成が異なります。",
    )
    for j in spec["joints"]:
        if j["type"] == "rigid":
            continue
        matched = [
            x for x in after["joints"] if endpoints(x, actual) == endpoints(j, remap)
        ]
        check(
            len(matched) == 1 and near(matched[0]["axis"], j["axis"]),
            "可動軸が一致しません。",
        )
        check(
            len(j["values"]) == len(matched[0]["values"]), "可動方向の数が異なります。"
        )
        for a, b in zip(j["values"], matched[0]["values"]):
            check(
                len(a["limits"]) == len(b["limits"]) == 2
                and a["prop"] == b["prop"]
                and all(
                    (x is None and y is None)
                    or (
                        x is not None
                        and y is not None
                        and near(x - a["base"], y - b["base"])
                    )
                    for x, y in zip(a["limits"], b["limits"])
                ),
                "現在位置からの可動範囲が一致しません。",
            )
    checksum = digest(build / "source.sc")
    check(checksum == digest(build / "embedded.sc"), "埋め込んだ SC を復元できません。")
    return dict(
        **after["stats"],
        sourceSHA256=checksum,
        designSHA256=digest(build / "design.f3d"),
        groups=len(after["groups"]),
        editedChildren=len(spec.get("children", {})),
        partial=True,
    )


@contextmanager
def source_session(session, info, *, leave_open=False):
    from cloud_library import fusion_running
    from link import BASE

    owned = not fusion_running()
    session.connect(True)
    hub = info.get("sourceHub")
    active = rpc("hubs", timeout=60)["active"] if hub else None
    if not hub or hub == active:
        yield
        return
    check(owned, "Fusion で受取元のハブを開いてください。作業中のハブは変更しません。")
    owner = read(BASE / "started.json")["owner"]
    rpc("version_hub", fromHub=active, toHub=hub, owner=owner, timeout=120)
    opened = False
    try:
        yield
        opened = leave_open
    finally:
        if not opened and fusion_running():
            rpc("version_hub", fromHub=hub, toHub=active, owner=owner, timeout=120)


def local_copy(f, path, session, progress, cancelled):
    from library import unique_copy

    build = f / uuid.uuid4().hex
    build.mkdir()
    shutil.copyfile(path, build / "source.sc")
    original = digest(build / "source.sc")
    plan(f, build)
    if cancelled():
        return
    last = None

    def observe():
        nonlocal last
        if cancelled():
            (build / "receive.stop").touch(exist_ok=True)
        if (build / "receive.json").exists():
            msg = read(build / "receive.json")
            if msg != last:
                progress(msg)
                last = msg

    from operation_links import release_opened

    info = read(f / "fusion.json")
    with source_session(session, info):
        try:
            rpc(
                "rebuild_linked",
                project=f.name,
                version=info["sourceVersion"],
                build=build.name,
                watchReceive=True,
                on_wait=observe,
                timeout=2400,
            )
        finally:
            release_opened(f)
    if cancelled():
        return
    report = verify(f, build)
    check(original == digest(path), "検証中に SC が変更されました。")
    write(build / "assembly-proof.json", report)
    return unique_copy(
        build / "design.f3d", path.with_name(path.stem + "（独立版）.f3d")
    )


def linked_copy(f, path, session, progress, cancelled, *, leave_open=False):
    """Apply supported parameters to an unsaved, revision-pinned Fusion assembly."""
    info = read(f / "fusion.json")
    check(
        info.get("linkedTimeline") and (f / "pinned-links.json").is_file(),
        "参照版を記録するため、組立履歴を新しく取り込んでください。",
    )
    build = f / uuid.uuid4().hex
    build.mkdir()
    saved = build / "source.sc"
    shutil.copyfile(path, saved)
    changes, _ = changes_for(f, saved, allow_unchanged=True)
    if (f / "children.json").is_file():
        parent_count = len(read(f / "original.json")["history"])
        check(
            all(
                0 <= x["index"] < parent_count
                for items in changes.get("inline", {}).values()
                for x in items
            ),
            "外部の子部品が編集されています。「Fusion で開く」では受取時の参照版を維持するため、この変更は反映できません。編集は SC に残ります。単一の押し出し距離の変更は「F3D を書き出す」で独立コピーを作成できます。",
        )
    check(
        not changes["motion"] and not changes["cuts"] and not changes["names"],
        "この接続や切り取りの変更は、参照元の履歴を保ったまま反映できません。",
    )
    write(build / "changes.json", changes)
    if cancelled():
        return
    progress("元の版と参照先を確認中")
    last = None

    def observe():
        nonlocal last
        if cancelled():
            (build / "receive.stop").touch(exist_ok=True)
        if (build / "receive.json").is_file():
            stage = read(build / "receive.json")
            if stage != last:
                progress(stage)
                last = stage

    from operation_links import release_opened

    with source_session(session, info, leave_open=leave_open):
        try:
            check(digest(path) == digest(saved), "準備中に SC が変更されました。")
            result = rpc(
                "linked_document",
                project=f.name,
                version=info["sourceVersion"],
                build=build.name,
                leaveOpen=leave_open,
                watchReceive=True,
                timeout=2400,
                on_wait=observe,
            )
        finally:
            release_opened(f)
        return result


def open_design(f, path, session, progress, cancelled, *, leave_open=False):
    """Resolve the source from the recorded receipt, never a user's mode choice."""
    from auto_export import export

    info = read(f / "fusion.json")
    if (
        info.get("linkedTimeline")
        or info.get("linked")
        or (f / "pinned-links.json").is_file()
        or (f / "references.json").is_file()
        and read(f / "references.json")
    ):
        check(
            info.get("linkedTimeline") and (f / "pinned-links.json").is_file(),
            "この旧形式のコピーには参照版がありません。「Fusion から再取得」で新しいコピーを作成してください。",
        )
        return linked_copy(f, path, session, progress, cancelled, leave_open=leave_open)
    if cancelled():
        return
    build = f / uuid.uuid4().hex
    build.mkdir()
    src = build / "source.sc"
    shutil.copyfile(path, src)
    original = digest(src)
    check(original == digest(path), "保存中です。もう一度お試しください。")
    progress("履歴と保存済みの編集を確認中")
    base = next((f / n for n in ("base.f3d", "input.f3d") if (f / n).is_file()), None)
    baseline = f / "baseline.sc"
    if base and baseline.is_file() and digest(baseline) == original:
        archive = build / "design.f3d"
        shutil.copyfile(base, archive)
        check(digest(base) == digest(archive), "元の設計を確認できません。")
    else:
        archive, _, proof = export(f, build, session.connect, progress, preview=True)
        check(
            proof.get("verified")
            and archive == build / "design.f3d"
            and proof.get("designSHA256") == digest(archive),
            "再読込の結果を確認できません。",
        )
    if cancelled():
        return
    progress("未保存の設計を Fusion に読み込み中")
    session.connect(False)
    if cancelled():
        return
    check(digest(path) == original, "準備中に SC が変更されました。")
    return rpc(
        "open_design",
        project=f.name,
        build=build.name,
        sha256=digest(archive),
        leaveOpen=leave_open,
        timeout=1200,
    )
