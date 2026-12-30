"""Two-way exchange of explicitly enrolled designs. Automatic sends always create new files."""

import re
import shutil
import time
import uuid

from library import ROOT, safe, working
from link import PROJECTS, new_project, read, rpc, write
from solid import check
from auto_export import digest
from cloud_library import notify, INDEX
from part_edit import shape


def location(path):
    index = read(INDEX)
    check(index["root"] == str(ROOT), "ライブラリが変わりました。")
    rel = str(path.parent.relative_to(ROOT))
    scope = index.get("locations", {}).get(rel)
    check(
        scope and scope.get("id"),
        "クラウドのハブ・プロジェクト内にあるフォルダを選んでください。",
    )
    return scope


def enroll(path, rec, f, scope=None, *, manual=False):
    check(
        path.suffix.lower() == ".sc"
        and path.resolve() == path
        and path.is_relative_to(ROOT),
        "同期する SC を選択してください。",
    )
    scope = scope or location(path)
    check(not rec.get("cloud"), "この設計は登録済みです。")
    info = read(f / "fusion.json") if f else {}
    check(not info.get("localBaseOnly"), "形状のみの部品は送信できません。")
    rec["cloud"] = dict(
        scope=scope,
        source=info.get("version")
        if not rec.get("detached") and info.get("parent") == scope["id"]
        else None,
        folder=str(path.parent.relative_to(ROOT)),
        status="手動送信" if manual else "次回の保存で送信",
        manual=manual,
        enabled=not manual,
    )
    rec["updated"] = time.time()


def request_scope(rec, path):
    link = rec["cloud"]
    check(
        link["folder"] == str(path.parent.relative_to(ROOT))
        and path.resolve() == path
        and path.is_file(),
        "送信先と作業場所が一致しません。再登録してください。",
    )
    scope = link["scope"]
    check(
        scope == location(path),
        "送信先が移動または変更されました。再登録してください。",
    )
    return scope


def retrieve(scope, version, checkfile=None, *, progress=None):
    # Fusion can mark an upload complete before documents.open can read it.
    # Re-read only the same immutable version. Never retry a write or mismatch.
    waits = (8, 20, 45) if checkfile else ()
    for attempt in range(len(waits) + 1):
        try:
            return _retrieve_once(scope, version, checkfile)
        except RuntimeError as exc:
            if not checkfile or not any(
                msg in str(exc).lower()
                for msg in (
                    "ファイルのダウンロードに失敗しました",
                    "failed to download file",
                    "failed to download the file",
                )
            ):
                raise
            if attempt == len(waits):
                raise RuntimeError(
                    "転送先に設計がありますが、まだ開けません。再送せず、時間をおいて「前回の送信を照合」を選んでください。"
                ) from exc
            delay = waits[attempt]
            if progress:
                progress(
                    f"転送済み・{delay} 秒後に同じ版の読み込みを再試行（{attempt + 1}/{len(waits)}）"
                )
            time.sleep(delay)


def _retrieve_once(scope, version, checkfile):
    stage = new_project()
    if checkfile:
        write(stage / "check.json", checkfile)
    result = rpc(
        "remote_receive",
        scope=scope,
        version=version,
        stage=stage.name,
        check=bool(checkfile),
        timeout=900,
    )
    check(
        result["version"] == version and result["complete"], "取得した版が異なります。"
    )
    write(stage / "remote.json", result)
    if checkfile:
        check(
            result.get("verified")
            and digest(stage / "embedded.sc") == checkfile["sourceSHA256"],
            "クラウドから再取得した編集データが一致しません。",
        )
    return stage, result


def reuse_preview(source, destination, sha):
    from sync_page import carry_thumbnail

    carry_thumbnail(source, destination, sha, INDEX.parent / "sync-thumbnails")


def confirm(rec, path, item, *, progress=None):
    link = rec["cloud"]
    pending = link["pending"]
    check(
        item["name"] == pending["name"] and item["complete"] and item["revision"] == 1,
        "送信した版を処理中、またはクラウドで変更されています。再送は停止しました。",
    )
    scope = request_scope(rec, path)
    stage, result = retrieve(
        scope, item["version"], pending["check"], progress=progress
    )
    check(
        result["version"] == item["version"]
        and result["name"] == pending["name"]
        and result["revision"] == 1
        and result["lineage"]
        and result["lineage"] == item["lineage"]
        and result["lineage"] not in (link.get("base"), link.get("lineage")),
        "新規設計の識別情報を確認できません。保存先の切り替えを保留しました。",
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
    reuse_preview(path, stage / "embedded.sc", pending["sha"])
    if link.get("manual"):
        # Commit the switch only after successful readback, including retries.
        link.pop("tip", None)
        link.pop("base", None)
        link.update(source=None, project=rec.get("project"))
        rec["detached"] = True
    link.update(
        revision=1,
        head=result["version"],
        lineage=result["lineage"],
        name=result["name"],
        status="クラウドで照合済み",
        checked=time.time(),
        sha=pending["sha"],
        snapshot=pending["snapshot"],
        evidence=stage.name,
    )
    link.pop("pending")
    notify(
        path.name
        + " をクラウドで開き直して照合しました。\n"
        + link["folder"]
        + " / "
        + result["name"]
        + (
            " v1\n次の新版もこの設計に保存します。Ctrl+S はローカル保存です。"
            if link.get("manual")
            else ""
        )
    )


def restored(version, trail):
    """Restore only a locally verified, immutable cloud version."""
    from auto_export import duplicate
    from pathlib import Path

    from library import registered

    originals = {}
    registered(originals=originals)
    folder = ROOT.joinpath(*trail)
    origin = originals.get((version, folder))
    if origin:
        info = read(origin / "fusion.json")
        scope = read(INDEX)["locations"].get(str(folder.relative_to(ROOT)))
        if scope and info.get("parent") == scope["id"]:
            dest = folder / (safe(info.get("name", "Fusion")) + "（元の設計）.sc")
            f, _ = duplicate(dest, origin, source=origin / "model.sc", restored=True)
            write(
                f / "fusion.json",
                dict(
                    read(f / "fusion.json"),
                    branch=False,
                    primary=bool(info.get("primary")),
                ),
            )
            return f
    for marker in PROJECTS.glob("*/receipt.json"):
        receipt = read(marker)
        if receipt.get("version") != version:
            continue
        folder = ROOT.joinpath(*trail)
        scope = read(INDEX)["locations"].get(str(folder.relative_to(ROOT)))
        if scope != receipt["scope"]:
            continue
        remote = read(marker.parent / "remote.json")
        src = marker.parent / "embedded.sc"
        check(
            remote["version"] == version
            and remote.get("verified")
            and digest(src) == receipt["sourceSHA256"],
            "保存時の埋め込み SC を検証できません。",
        )
        parent = Path(receipt["source"]).parent.parent
        check(
            parent.resolve().parent == PROJECTS.resolve() and parent.is_dir(),
            "元の設計がありません。",
        )
        from design_history import clean

        title = safe(clean(remote["name"])) + f" v{int(remote['revision'])}.sc"
        f, dest = duplicate(
            folder / title, parent, source=src, restored=True, exact=True
        )
        reuse_preview(src, dest, receipt["sourceSHA256"])
        info = read(f / "fusion.json")
        info.update(
            name=remote["name"],
            branch=False,
            primary=False,
            version=version,
            parent=scope["id"],
            revision=remote["revision"],
        )
        write(f / "fusion.json", info)
        return f


def pull_change(rec, path, item, rows):
    """Never trust a previous embedded SC after a new Fusion-side revision."""
    from live_sync import entry, validated
    from assembly import fetch_cloud

    link = rec["cloud"]
    check(item["complete"], "クラウドで処理中です。再度更新してください。")
    request_scope(rec, path)
    trail = list(path.parent.relative_to(ROOT).parts)
    f = fetch_cloud(item["version"], trail)
    dest = working(f)
    check(
        dest != path and dest.parent == path.parent,
        "クラウド版の作成先を確認してください。",
    )
    rows[validated(dest)] = entry(dest, f)
    link.update(
        incoming=validated(dest),
        received=item["version"],
        status="クラウドで変更あり",
        enabled=False,
    )
    message = (
        "クラウドの新版を別ファイルで受信しました。両方を残し、自動送信を止めました。比較して同期したい SC を再登録してください。\n"
        + dest.name
    )
    rec.update(state="error", error=message, updated=time.time())
    notify(message)


def check_remote(rec, path, rows, cache=None, *, progress=None, cancelled=None):
    scope = request_scope(rec, path)
    link = rec["cloud"]
    if link.get("pending", {}).get("target"):
        from version_save import confirm as confirm_version, wait_for_version

        entry = wait_for_version(
            scope, link["pending"], 1800 if progress else 0, progress, cancelled
        )
        if progress:
            progress("保存した版を開き直して照合中")
        confirm_version(rec, path, entry, progress=progress)
        return
    if cache is None:
        cache = {}
    if scope["id"] not in cache:
        cache[scope["id"]] = rpc("remote_list", scope=scope)
    items = cache[scope["id"]]
    if link.get("pending"):
        found = [v for v in items if v["name"] == link["pending"]["name"]]
        check(
            len(found) == 1,
            "前回の送信結果が未確認です。時間をおいて再度照合してください。二重送信はしません。",
        )
        confirm(rec, path, found[0], progress=progress)
        return
    if link.get("source") and not link.get("base"):
        match = next((x for x in items if x["version"] == link["source"]), None)
        if match is None:
            desc = rpc("describe", version=link["source"])
            match = next((x for x in items if x["version"] == desc["latestId"]), None)
            check(match, "元のクラウド設計が移動または削除されました。")
        link["base"] = match["lineage"]
    for lineage, version in [
        (link.get("lineage"), link.get("head")),
        (link.get("base"), link.get("source")),
    ]:
        if not lineage:
            continue
        match = next((x for x in items if x["lineage"] == lineage), None)
        check(match, "同期先が移動または削除されました。送信を保留しました。")
        if version != match["version"]:
            pull_change(rec, path, match, rows)
            return
    link["checked"] = time.time()


def design_name(stem):
    short = safe(stem).replace("（同期用）", "").encode()[:100].decode(errors="ignore")
    return re.sub(r"[^\w .()（）-]", "_", short).strip(" .")[:62] or "Fusion"


def publish(
    rec,
    path,
    dest,
    report,
    source,
    rows,
    save,
    *,
    manual=False,
    copy_name=None,
    progress=None,
    cancelled=None,
):
    link = rec["cloud"]
    scope = request_scope(rec, path)
    check_remote(rec, path, rows)
    if link.get("incoming") or (not manual and not link["enabled"]):
        return
    source_sha = digest(source)
    if link.get("sha") == source_sha:
        return
    check(
        report.get("verified") or report.get("recheckedShapes"),
        "未検証の出力は送信しません。",
    )
    check(
        report.get("sourceSHA256") == source_sha
        and digest(dest) == report["designSHA256"],
        "送信前の照合に失敗しました。",
    )
    stage = new_project()
    name = design_name(copy_name or path.stem) + " SC-" + uuid.uuid4().hex[:12]
    shutil.copyfile(dest, stage / (name + ".f3d"))
    stats = report.get("stats", report)
    expected = {
        k: stats[k]
        for k in ("timeline", "bodies", "joints", "asBuilt", "occurrences")
        if k in stats
    }
    expected.update(sourceSHA256=source_sha)
    if report.get("recheckedShapes"):
        project = source.parent.parent
        expected["assembly"] = dict(
            references=read(project / "ref.json")["children"],
            version=read(project / "source.json")["version"],
        )
    if report.get("mode") in ("history", "edit_part", "rebuild_tree"):
        expected.update(measure=shape(source))
    if manual:
        check(
            not link["enabled"]
            and digest(path) == source_sha
            and request_scope(rec, path) == scope,
            "送信前に保存内容または保存先が変わりました。選び直してください。",
        )
    link.update(
        status="クラウドへ新規送信中",
        pending=dict(
            name=name,
            stage=stage.name,
            sha=source_sha,
            check=expected,
            snapshot=str(source),
        ),
    )
    save()
    size = dest.stat().st_size
    large = manual and size > 16 * 1024**2
    if progress:
        progress(f"Fusion に新規送信中（{size / 1024**2:.1f} MiB）")
    start = time.monotonic()
    item = rpc(
        "remote_upload",
        scope=scope,
        stage=stage.name,
        name=name,
        sha256=report["designSHA256"],
        timeout=600,
        **({"defer": True} if large else {}),
    )
    if large and (item.get("waiting") or not item.get("complete")):
        while time.monotonic() - start < 1800:
            if cancelled and cancelled():
                break
            if progress:
                progress(
                    f"v1 の転送と処理を確認中（{size / 1024**2:.1f} MiB・{int(time.monotonic() - start)} 秒）"
                )
            time.sleep(5)
            hits = [x for x in rpc("remote_list", scope=scope) if x["name"] == name]
            check(
                len(hits) <= 1, "保存先に同じ名前の設計があります。照合を保留しました。"
            )
            if hits and hits[0]["complete"]:
                item = hits[0]
                break
        check(
            item.get("complete"),
            "転送の確認を保留しました。Fusion の転送は取り消されません。",
        )
    if progress:
        progress("v1 を開き直して照合中")
    link["status"] = "クラウドから再取得中"
    save()
    confirm(rec, path, item, progress=progress)


def refresh(db, session, save):
    """Check enrolled files only. No cloud writes on a refresh."""
    from live_sync import validated

    rows = db["files"]
    targets = [
        (ROOT / rel, r)
        for rel, r in rows.items()
        if r.get("cloud", {}).get("enabled") and not r.get("paused")
    ]
    if not targets:
        return 0, 0
    session.connect(True)
    cache = {}
    failures = 0
    for path, rec in targets:
        try:
            validated(path)
            confirming = bool(rec["cloud"].get("pending"))
            check_remote(rec, path, rows, cache)
            if not rec["cloud"]["enabled"]:
                failures += 1
            elif rec.get("cloudError") and (
                confirming or rec["cloudError"] == "receive"
            ):
                rec.pop("cloudError", None)
                rec.pop("error", None)
                rec["state"] = "ready"
        except Exception as exc:
            failures += 1
            if rec.get("state") != "error" or rec.get("cloudError"):
                rec.update(
                    cloudError=rec.get("cloudError") or "receive",
                    state="error",
                    error=str(exc)[:320],
                )
        save()
    return len(targets), failures
