"""Compare the selected cloud revision, then append a version only by explicit request."""

import shutil
import time
import cloud_sync as cloud
from auto_export import digest
from library import catalog
from link import BASE, new_project, read, write
from solid import check


def candidates(scope):
    if not scope:
        return {}
    data = catalog(
        "catalog",
        hub=scope["hub"],
        project=scope["project"],
        parents=scope["parents"],
        folder=scope["parents"][-1] if scope["parents"] else "",
    )
    return (
        {item["id"]: item for item in data.get("files", [])}
        if data.get("id") == scope["id"]
        else {}
    )


def target(rec, f, scope, listing):
    link = rec.get("cloud", {})
    if (
        not scope
        or (link and link.get("scope") != scope)
        or link.get("pending")
        or link.get("enabled")
        or link.get("incoming")
    ):
        return
    # A verified Save As changes the working destination. fusion.json stays
    # immutable because the exporter still needs its original modelling baseline.
    if link.get("head") or link.get("lineage"):
        if not (
            link.get("manual")
            and link.get("head")
            and link.get("lineage")
            and link.get("name")
            and not link.get("tip")
            and not (link.get("project") and (not f or link["project"] != f.name))
        ):
            return
        return dict(
            version=link["head"],
            revision=link.get("revision", 1),
            name=link["name"],
            lineage=link["lineage"],
            origin=None,
            project=rec.get("project"),
        )
    if rec.get("detached"):
        return
    info = read(f / "fusion.json") if f else {}
    if info.get("branch") and not link.get("tip"):
        # A separate local copy has no confirmed cloud destination of its own.
        return
    if info.get("localBaseOnly") or (info.get("linked") and not info.get("four")):
        return
    original = info.get("version") if info.get("parent") == scope["id"] else None
    if original:
        if link.get("tip"):
            if link["tip"]["origin"] != original:
                return
            return link["tip"]
        item = listing.get(original)
        if not item:
            return
        return dict(
            version=original,
            revision=item["v"],
            name=item["name"],
            origin=original,
            project=f.name,
        )


def confirm(rec, path, item, *, progress=None):
    link = rec["cloud"]
    pending = link["pending"]
    expected = pending["target"]
    check(
        item["lineage"] == expected["lineage"]
        and item["revision"] == expected["revision"] + 1
        and item["version"] != expected["version"]
        and item["name"] == expected["name"]
        and item["complete"],
        "新版をまだ確認できません。重複保存を防ぐため再送を保留しました。",
    )
    scope = cloud.request_scope(rec, path)
    stage, result = cloud.retrieve(
        scope, item["version"], pending["check"], progress=progress
    )
    check(
        result.get("commit") == pending["stage"]
        and result["version"] == item["version"]
        and result["name"] == item["name"]
        and result["lineage"] == item["lineage"]
        and result["revision"] == item["revision"],
        "送信した版と再取得した版の識別情報が異なります。",
    )
    write(
        stage / "receipt.json",
        dict(
            scope=scope,
            project=stage.name,
            version=result["version"],
            sourceSHA256=pending["sha"],
            source=pending["snapshot"],
        ),
    )
    cloud.reuse_preview(path, stage / "embedded.sc", pending["sha"])
    if expected["origin"]:
        link.update(
            source=result["version"],
            base=result["lineage"],
            tip=dict(expected, version=result["version"], revision=result["revision"]),
        )
    else:
        link.update(head=result["version"], source=None)
        link.pop("base", None)
    link.update(
        name=result["name"],
        revision=result["revision"],
        status="新版を照合済み",
        checked=time.time(),
        sha=pending["sha"],
        snapshot=pending["snapshot"],
        evidence=stage.name,
    )
    link.pop("pending")


def publish(rec, path, output, expected, save, progress=None):
    scope = cloud.request_scope(rec, path)
    original = cloud.rpc("hubs", timeout=60)["active"]
    target_hub = scope["hub"]
    if original == target_hub:
        return publish_active(rec, path, output, expected, save, progress)
    owner = (
        read(BASE / "started.json").get("owner", "")
        if (BASE / "started.json").is_file()
        else ""
    )
    check(
        owner, "Fusion で保存先のハブを開いてください。別の作業中のハブは変更しません。"
    )
    if progress:
        progress("保存先のハブに切り替え中")
    cloud.rpc(
        "version_hub", fromHub=original, toHub=target_hub, owner=owner, timeout=120
    )
    try:
        return publish_active(rec, path, output, expected, save, progress)
    finally:
        try:
            cloud.rpc(
                "version_hub",
                fromHub=target_hub,
                toHub=original,
                owner=owner,
                timeout=120,
            )
        except (RuntimeError, OSError, ValueError):
            cloud.notify(
                "Fusion のハブを元に戻せませんでした。開いている文書と保存状況を確認してください。"
            )


def publish_active(rec, path, output, expected, save, progress):
    link = rec["cloud"]
    scope = cloud.request_scope(rec, path)
    check(
        not link.get("enabled") and not link.get("pending"), "別の送信処理があります。"
    )
    entries = cloud.rpc("remote_list", scope=scope, expected=expected["version"])
    if not entries:
        if progress:
            progress("ハブの読み込み待ち・保存先を再確認中")
        time.sleep(2)
        entries = cloud.rpc("remote_list", scope=scope)
    matches = [x for x in entries if x["version"] == expected["version"]]
    check(
        len(matches) == 1,
        "クラウド側の版または保存先が変わりました。「受け取る」で一覧を更新してください。",
    )
    item = matches[0]
    check(
        item["complete"]
        and item["name"] == expected["name"]
        and item["revision"] == expected["revision"]
        and item["lineage"] == expected.get("lineage", item["lineage"]),
        "対象の設計名または版が変わりました。最新版を確認してください。",
    )
    dest, report, source = output
    sha = digest(source)
    check(
        (report.get("verified") or report.get("recheckedShapes"))
        and sha == report["sourceSHA256"]
        and digest(dest) == report["designSHA256"],
        "検証済み F3D と一致しません。",
    )
    stage = new_project()
    shutil.copyfile(source, stage / "source.sc")
    mode = report.get("mode")
    if item["linked"]:
        check(
            report.get("recheckedShapes") and expected.get("origin"),
            "参照付きの設計には独立版を上書きできません。",
        )
        f = source.parent.parent
        job = read(source.parent / "edit.json")
        check(
            job["version"] == expected["origin"] and not job.get("local"),
            "参照先の部品を変更しています。独立した別設計として保存してください。",
        )
        ref = read(f / "cloud-audit.json")
        previous = None
        if expected.get("lastBuild"):
            previous = read(f / expected["lastBuild"] / "edit.json")
        write(
            stage / "assembly.json",
            dict(
                job=job,
                previous=previous,
                references=sorted(x[2] for x in read(f / "ref.json")["children"]),
                stats=ref["stats"],
                joints=ref["joints"],
                dimensions=read(f / "dimensions.json"),
            ),
        )
        mode = "linked"
    else:
        if not mode and report.get("recheckedShapes") and not expected.get("origin"):
            mode = "archive"
        check(
            mode in ("patch", "native_edit", "archive", "history", "edit_part"),
            "この設計は別の設計として保存してください。",
        )
        shutil.copyfile(dest, stage / "verified.f3d")
    check(
        digest(path) == sha == digest(stage / "source.sc")
        and cloud.request_scope(rec, path) == scope,
        "選択後にファイルが変わりました。",
    )
    target_info = dict(expected, lineage=item["lineage"])
    if mode == "archive":
        target_info["priorSHA256"] = link["sha"]
    if mode == "linked":
        target_info["lastBuild"] = source.parent.name
    link.update(
        status="新版を保存中",
        pending=dict(
            stage=stage.name,
            sha=sha,
            name=item["name"],
            snapshot=str(source),
            target=target_info,
            check=dict(sourceSHA256=sha, commit=stage.name),
        ),
    )
    save()
    try:
        result = cloud.rpc(
            "remote_version",
            scope=scope,
            stage=stage.name,
            target=target_info,
            mode=mode,
            sha=sha,
            designSHA256=report["designSHA256"],
            timeout=900,
        )
    except Exception:
        if (stage / "rejected.json").exists() and not (
            stage / "submitted.json"
        ).exists():
            link.pop("pending")
            link["status"] = "保存前に停止"
        raise
    link["status"] = "新版を再取得中"
    save()
    if result.get("accepted"):
        deadline = 1800 if dest.stat().st_size > 16 * 1024**2 else 160
        result = wait_for_version(scope, link["pending"], deadline, progress)
    if progress:
        progress("保存した版を開き直して照合中")
    confirm(rec, path, result, progress=progress)


def wait_for_version(scope, pending, deadline, progress=None, cancelled=None):
    """Follow one submitted version, including after a library restart."""
    target = pending["target"]
    start = time.monotonic()
    while True:
        if cancelled and cancelled():
            break
        state = cloud.rpc(
            "remote_version_status", scope=scope, stage=pending["stage"], timeout=80
        )
        if not state.get("waiting"):
            check(
                state["lineage"] == target["lineage"],
                "保存した設計の ID が変わりました。",
            )
            check(
                state["revision"] in (target["revision"], target["revision"] + 1),
                "保存先の版が変わりました。再送せず履歴を確認してください。",
            )
            if state["version"] != target["version"] and state["complete"]:
                return state
        elapsed = time.monotonic() - start
        if elapsed >= deadline:
            break
        if progress:
            progress(
                f"v{target['revision'] + 1} の転送と処理を確認中（{int(elapsed)} 秒）"
            )
        time.sleep(4)
    raise ValueError(
        "新版の照合を保留しました。転送は取り消されません。「前回の送信を照合」で再開できます。"
    )
