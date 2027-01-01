"""Operations behind the ribbon. Each explicit batch has one session."""

from contextlib import ExitStack
from pathlib import Path

import folder_exchange as ex
import live_sync as sync
import cloud_sync as cloud
import library
from link import read, write
from library_model import scope_for, locked, args, Cancelled
from solid import check
from design_history import restore


def transfer(job, requests, locations, local, allow):
    errors = []
    completed = []
    refresh = {}

    def waiting():
        job.progress(
            0, len(requests), requests[0][0].name, "別の処理が終了するまで待機中"
        )

    with locked(job.cancelled, waiting), ExitStack() as stack:
        session = sync.Session(stack, allow_start=allow)
        session.review = job.review
        session.cancelled = job.cancelled
        for i, request in enumerate(requests):
            if job.cancelled():
                break
            row, operation, opts = request

            def progress(message):
                job.progress(i, len(requests), row.name, message)

            progress("確認中")
            try:
                if operation in ("assembly_file", "linked_document"):
                    from linked_export import local_copy, linked_copy

                    check(
                        sync.projects().get(sync.validated(row.path)) == row.f,
                        "作業中の SC を確認してください。",
                    )
                    if operation == "linked_document":
                        result = linked_copy(
                            row.f,
                            row.path,
                            session,
                            progress,
                            job.cancelled,
                            leave_open=True,
                        )
                        if result:
                            completed.append(
                                (
                                    row,
                                    f"Fusion で未保存のコピーを開きました。履歴 {result['history']} 件、外部参照 {result['refs']} 件。保存する場合は新しい設計名を指定してください。",
                                )
                            )
                        continue
                    target = local_copy(
                        row.f, row.path, session, progress, job.cancelled
                    )
                    if target:
                        completed.append((row, str(target)))
                    continue
                if operation in ("recompute", "operations"):
                    from offline_parts import replay_copy
                    from cloud_library import fusion_running

                    rel = sync.validated(row.path)
                    db = read(sync.BINDING)
                    check(
                        sync.projects().get(rel) == row.f
                        and not db["files"].get(rel, {}).get("cloud", {}).get("head"),
                        "受取元の設計を確認してください。",
                    )
                    if operation == "operations":
                        import operation_links as links

                        f = links.review_copy(
                            row.f,
                            row,
                            locations.get(row.folder),
                            job,
                            session,
                            progress,
                            allow,
                        )
                    else:
                        f = replay_copy(
                            row.f,
                            session.connect if allow or fusion_running() else None,
                            progress,
                            job.cancelled,
                        )
                    if not f or job.cancelled():
                        break
                    dest = library.place(f, list(Path(rel).parent.parts))
                    new = sync.entry(dest, f)
                    new.update(detached=True, localOnly=True, fromProject=row.f.name)
                    db["files"][sync.validated(dest)] = new
                    sync.store(db)
                    completed.append((row, dest))
                    continue
                if operation == "measure":
                    from design_history import geometry
                    from auto_export import digest

                    sync.validated(row.path)
                    initial = digest(row.path)
                    progress("体積・外形寸法を計算中")
                    report = geometry(opts, row.path)
                    check(initial == digest(row.path), "比較中に SC が保存されました。")
                    completed.append((row, report))
                    continue
                if operation == "restore":
                    sync.validated(row.path)
                    f, dest = restore(row.path, row.f, opts)
                    db = read(sync.BINDING)
                    new = sync.entry(dest, f)
                    new.update(localOnly=True)
                    original = db["files"][sync.validated(row.path)]
                    scope = locations.get(row.folder)
                    target = ex.version_save.target(
                        original, row.f, scope, ex.version_save.candidates(scope)
                    )
                    if target and not target.get("lastBuild") and not row.refs:
                        # A restored snapshot may only become a new version of the checked tip.
                        from copy import deepcopy

                        if target.get("origin"):
                            if target.get("lineage"):
                                new["cloud"] = deepcopy(original["cloud"])
                            else:
                                info = read(f / "fusion.json")
                                info.update(branch=False, primary=False)
                                write(f / "fusion.json", info)
                        else:
                            new["cloud"] = deepcopy(original["cloud"])
                        if "cloud" in new:
                            new["cloud"]["project"] = f.name
                            if new["cloud"].get("tip"):
                                new["cloud"]["tip"]["project"] = f.name
                    db["files"][sync.validated(dest)] = new
                    sync.store(db)
                    completed.append((row, dest))
                    continue
                if operation == "refresh" and opts:
                    from cloud_library import mirror

                    def update(stats):
                        if job.cancelled():
                            raise Cancelled()
                        progress(
                            f"ハブ {stats['hubs']} 件・フォルダ {stats['folders']} 件を確認中"
                        )

                    progress("Fusion に接続中")
                    session.connect(True)
                    stats, warnings = mirror(opts, on_listing=update)
                    if warnings:
                        raise RuntimeError(
                            "一部の一覧を取得できません。再試行できます。\n"
                            + warnings[0]
                        )
                    check(
                        stats["folders"],
                        "表示可能なプロジェクトがありません。Fusion のログイン先を確認してください。",
                    )
                    completed.append((row, None))
                    continue
                scope = scope_for(row, locations)
                folder = sync.ROOT / row.folder
                if operation == "assembly_import":
                    from operation_links import fresh_cloud

                    f = fresh_cloud(row, scope, session, progress, job.cancelled)
                    if not f or job.cancelled():
                        break
                    dest = library.place(f, list(Path(row.folder).parts))
                    db = read(sync.BINDING)
                    new = sync.entry(dest, f)
                    new.update(detached=True, localOnly=True)
                    db["files"][sync.validated(dest)] = new
                    sync.store(db)
                    completed.append((row, dest))
                    continue
                if operation == "source":
                    import source_bundle as sources

                    dest = Path(opts)
                    check(
                        row.version
                        and dest.is_absolute()
                        and not dest.exists()
                        and not dest.is_symlink(),
                        "元データの保存先を確認してください。上書きしません。",
                    )

                    def fetch(version):
                        session.connect(True)
                        return sources.cloud_file(version)

                    report = sources.capture(
                        row.version,
                        scope["id"],
                        expected=[x[2] for x in row.refs],
                        count=row.linked,
                        fetch=fetch,
                        progress=progress,
                        cancelled=job.cancelled,
                    )
                    check(
                        report["complete"],
                        sources.describe(report)
                        + "\n"
                        + next(
                            iter(report["missing"].values()),
                            "参照先の版を特定できません。",
                        ),
                    )
                    progress("書き出した ZIP と元の F3D を照合中")
                    sources.export_bundle(report, dest, job.cancelled)
                    completed.append(
                        (
                            row,
                            str(dest)
                            + "\n"
                            + sources.describe(report)
                            + "\n版対応表を含む ZIP です。Fusion の F3Z とは異なります。",
                        )
                    )
                    continue
                if operation == "workcopy":
                    from auto_export import duplicate, digest
                    from design_history import clean

                    sync.validated(row.path)
                    info = read(row.f / "fusion.json")
                    target = sync.ROOT / opts
                    check(
                        info.get("version") == row.version
                        and info.get("parent") == scope["id"]
                        and not info.get("branch")
                        and sync.projects().get(sync.validated(row.path)) == row.f
                        and opts in locations
                        and target.is_dir()
                        and target.resolve() == target
                        and target.is_relative_to(sync.ROOT)
                        and read(sync.INDEX)["locations"].get(opts) == locations[opts],
                        "受け取り元の版または保存先を確認してください。",
                    )
                    src = row.f / "model.sc"
                    check(
                        src.is_file() and src.resolve() == src,
                        "取得時の SC がありません。",
                    )
                    if job.cancelled():
                        break
                    progress(f"取得時の v{row.revision} を別ファイルにコピー中")
                    f, dest = duplicate(
                        target / (library.safe(clean(row.path.stem)) + ".sc"),
                        row.f,
                        source=src,
                    )
                    progress("コピー内容を照合中")
                    check(
                        dest != row.path and digest(dest) == digest(src),
                        "コピー内容を確認できません。",
                    )
                    db = read(sync.BINDING)
                    progress("作業コピーをライブラリに登録中")
                    new = sync.entry(dest, f)
                    new.update(detached=True, localOnly=True, fromProject=row.f.name)
                    db["files"][sync.validated(dest)] = new
                    sync.store(db)
                    completed.append((row, dest))
                elif operation == "refresh":
                    progress("Fusion に接続中")
                    session.connect(True)
                    if job.cancelled():
                        break
                    progress("フォルダの最新一覧を照合中")
                    check(
                        library.catalog("catalog", True, **args(scope))["id"]
                        == scope["id"],
                        "フォルダが移動しました。",
                    )
                    completed.append((row, None))
                elif operation == "versions":
                    session.connect(True)
                    progress("版と参照関係を確認中")
                    data = cloud.rpc(
                        "remote_history",
                        scope=scope,
                        version=row.latest.get("id") or row.version,
                        timeout=150,
                    )
                    completed.append((row, data))
                elif operation == "receive":
                    item = opts or row.latest
                    current = ex.version_save.candidates(scope)
                    check(
                        current.get(item["id"]) == item,
                        "一覧が変わりました。更新してください。",
                    )
                    name = ex.receive(
                        folder,
                        scope,
                        item,
                        local,
                        session,
                        progress,
                        cancelled=job.cancelled,
                    )
                    if name is None:
                        break
                    from source_bundle import summary, capture

                    if not summary(item["id"]):
                        capture(
                            item["id"],
                            scope["id"],
                            progress=progress,
                            cancelled=job.cancelled,
                        )
                    completed.append((row, folder / name))
                elif operation == "fresh":
                    from assembly import fetch_cloud

                    progress(
                        "Fusion に接続中"
                        if sync.fusion_running()
                        else "Fusion を起動して接続中"
                    )
                    session.connect(True)
                    if job.cancelled():
                        break
                    progress("クラウドのフォルダと版を確認中")
                    listing = library.catalog("catalog", True, **args(scope))
                    check(
                        listing.get("id") == scope["id"]
                        and opts["id"] == row.version
                        and any(x["id"] == row.version for x in listing["files"]),
                        "クラウドの版が変わりました。一覧を更新してください。",
                    )
                    if job.cancelled():
                        break
                    f = fetch_cloud(
                        row.version,
                        list(Path(row.folder).parts),
                        progress=progress,
                        cancelled=job.cancelled,
                    )
                    if not f and job.cancelled():
                        break
                    dest = library.working(f)
                    check(
                        dest.is_file() and dest.parent == folder and dest != row.path,
                        "再取得した設計の保存先を確認できません。",
                    )
                    completed.append((row, dest))
                elif operation == "past":
                    from assembly import fetch_cloud
                    from design_history import family

                    check(
                        family(opts["version"]) == family(row.version),
                        "別の設計の版です。",
                    )
                    version = opts["version"]
                    prior = cloud.restored(version, list(Path(row.folder).parts))
                    if not prior:
                        if job.cancelled():
                            break
                        progress("Fusion に接続中")
                        session.connect(True)
                        if job.cancelled():
                            break
                        prior = fetch_cloud(
                            version,
                            list(Path(row.folder).parts),
                            progress=progress,
                            cancelled=job.cancelled,
                        )
                        if not prior and job.cancelled():
                            break
                    dest = library.working(prior)
                    check(
                        dest.parent == folder and dest != row.path,
                        "過去の版の保存先を確認できません。",
                    )
                    completed.append((row, dest))
                elif operation == "save":
                    item, intent, name = opts
                    session.impacts = getattr(job, "impacts", {}).get(row.key, [])
                    if intent == "check":
                        current = read(sync.BINDING)["files"].get(
                            sync.validated(row.path), {}
                        )
                        check(
                            current.get("cloud", {}).get("pending"),
                            "前回分の照合は完了しています。",
                        )
                    if intent in ("as", "copy"):
                        _, dest = ex.branch_send(
                            folder, scope, item, session, progress, intent, name
                        )
                    else:
                        ex.send(
                            folder,
                            scope,
                            item,
                            session,
                            progress,
                            revision=intent == "revision",
                        )
                        dest = None
                        if (
                            intent == "check"
                            and current.get("branchIntent") == "as"
                            and not current["cloud"]["pending"].get("target")
                        ):
                            dest = row.path
                    completed.append((row, dest if intent != "copy" else None))
                    refresh[row.folder] = scope
                else:
                    raise ValueError(operation)
            except Cancelled:
                break
            except ex.BranchPending as exc:
                from dataclasses import replace

                pending = replace(row, path=exc.dest, name=exc.dest.stem)
                errors.append(((pending, operation, None), str(exc)[:500]))
            except Exception as exc:
                if job.cancelled() and (
                    operation in ("assembly_file", "assembly_import", "linked_document")
                    or operation == "refresh"
                    and opts
                ):
                    break
                errors.append((request, str(exc)[:400]))
        if session.active:
            if operation in ("receive", "fresh", "past", "versions", "refresh"):
                progress("Fusion との接続を終了中")
            for scope in refresh.values():
                try:
                    library.catalog("catalog", True, **args(scope))
                except (ValueError, RuntimeError, OSError):
                    pass
    return completed, errors
