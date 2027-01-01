"""A folder-scoped transfer picker. Opening it never initiates a cloud write."""

from pathlib import Path
import time
import zipfile

from auto_export import digest
from link import read
from design_history import clean
from solid import check
import live_sync as sync
import cloud_sync as cloud
import version_save
from cloud_library import fusion_running

BLOCKED = {
    "受取済み",
    "送信済み",
    "自動送信オン",
    "形状版・送信不可",
    "外部参照付き・送信不可",
    "新版を受取済み",
    "読み取り不可",
}


def choose(folder, sending, items, *, focus=None, allow_start=False, parent=None):
    import gi

    gi.require_version("Gtk", "3.0")
    from gi.repository import Gtk, GLib, Pango

    check(
        Gtk.init_check()[0],
        "画面を開けません。デスクトップへの接続を確認してください。",
    )
    title = "送る" if sending else "受け取る"
    dialog = Gtk.Dialog(title="Fusion Cloud　" + title)
    compact = sending and focus is not None and len(items) == 1
    dialog.set_default_size(640 if compact else 690, -1 if compact else 545)
    if parent:
        dialog.set_transient_for(parent)
        dialog.set_modal(True)
    dialog.set_position(Gtk.WindowPosition.CENTER)
    box = dialog.get_content_area()
    box.set_spacing(10)
    box.set_border_width(16)
    location = Gtk.Label(label="  /  ".join(Path(folder).parts), xalign=0)
    location.set_line_wrap(True)
    location.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
    box.pack_start(location, False, False, 0)
    if compact:
        source = Gtk.Label(label="保存する SC　" + items[focus][0], xalign=0)
        source.set_line_wrap(True)
        source.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
        source.set_max_width_chars(60)
        box.pack_start(source, False, False, 0)
    if sending:
        modes = Gtk.Box(spacing=16)
        copy_button = Gtk.RadioButton.new_with_label_from_widget(
            None, "別の設計として保存"
        )
        revision = Gtk.RadioButton.new_with_label_from_widget(
            copy_button, "新しいバージョンとして保存"
        )
        keep = Gtk.RadioButton.new_with_label_from_widget(copy_button, "コピーを保存")
        modes.pack_start(copy_button, False, False, 0)
        modes.pack_start(keep, False, False, 0)
        modes.pack_start(revision, False, False, 0)
        box.pack_start(modes, False, False, 0)
    message = (
        "別名で v1 を作り、新しい SC を開きます。次回から新しい SC で保存してください。\n元の設計は変わりません。共有先では SC も閲覧できます。"
        if sending
        else "この階層の保存済み一覧です。新版は別の SC で受け取れます。"
    )
    if sending and any(note == "全体アセンブリ" for _, note, _ in items):
        message += "\n独立版では、外部参照を切り離して全体を 1 つの F3D にまとめます。"
    if not items:
        message += "\n" + (
            "送れる SC がありません。ここに SC を保存してください。"
            if sending
            else "一覧に設計がありません。「一覧を更新」で最新の状態を確認できます。"
        )
    hint = Gtk.Label(label=message, xalign=0)
    hint.set_line_wrap(True)
    hint.set_max_width_chars(70)
    hint.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
    box.pack_start(hint, False, False, 0)
    if sending:
        naming = Gtk.Box(spacing=8)
        naming.pack_start(Gtk.Label(label="新しい設計名"), False, False, 0)
        new_name = Gtk.Entry(max_length=62)
        naming.pack_start(new_name, True, True, 0)
        naming.pack_end(Gtk.Label(label="＋ 識別用の番号"), False, False, 0)
        box.pack_start(naming, False, False, 0)
        naming.show_all()
        naming.set_no_show_all(True)
        naming.hide()
        named_row = None
    search = Gtk.SearchEntry(placeholder_text="ファイル名で絞り込み")
    box.pack_start(search, False, False, 0)
    scroll = Gtk.ScrolledWindow()
    scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
    box.pack_start(scroll, True, True, 0)
    listing = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
    scroll.add(listing)
    buttons = {}
    offline = not fusion_running()
    if offline:
        detail = (
            "Ctrl+S はこの PC に保存します。クラウド送信には Fusion が必要です。"
            if sending
            else "手元のデータはそのまま受け取れます。一覧更新と未取得の設計には Fusion が必要です。"
        )
        info = Gtk.Label(label=detail, xalign=0)
        info.set_line_wrap(True)
        box.pack_start(info, False, False, 0)
        launch = Gtk.CheckButton.new_with_label(
            "今回の操作に限り、必要なときに Fusion を起動する"
        )
        launch.set_active(allow_start)
        box.pack_start(launch, False, False, 0)
    if not sending:
        refresh = dialog.add_button("一覧を更新", 1)

    def online():
        return not offline or launch.get_active()

    dialog.add_button("キャンセル", Gtk.ResponseType.CANCEL)
    submit = dialog.add_button(title, Gtk.ResponseType.OK)
    submit.get_style_context().add_class("suggested-action")

    def chosen():
        return [
            i
            for i, btn in buttons.items()
            if btn.get_active() and btn.get_sensitive() and btn.get_visible()
        ]

    def destination(i):
        item = items[i][2]
        return item[2] if isinstance(item, tuple) and len(item) == 3 else None

    def update(*_):
        nonlocal named_row
        if not sending:
            refresh.set_sensitive(online())
        picked = chosen()
        count = len(picked)
        if sending:
            target = destination(picked[0]) if count == 1 else None
            pending = [i for i in picked if items[i][1] == "前回の送信を照合"]
            naming.set_visible(count == 1 and not pending and not revision.get_active())
            if naming.get_visible() and named_row != picked[0]:
                named_row = picked[0]
                new_name.set_text("")
                new_name.set_placeholder_text(
                    cloud.design_name(
                        clean(Path(items[named_row][0]).stem) + "（コピー）"
                    )
                )
            modes.set_visible(not pending)
            if compact:
                source.set_text(
                    ("照合する SC　" if pending else "保存する SC　") + items[focus][0]
                )
            copy_button.set_sensitive(not pending)
            revision.set_sensitive(not pending)
            keep.set_sensitive(not pending)
            if pending:
                hint.set_text(
                    "前回の送信結果を確認します。新しい送信はしません。"
                    + ("" if compact else "確認する項目だけを選んでください。")
                )
                submit.set_label("前回の送信を照合")
                submit.set_sensitive(online() and len(pending) == count)
                return
            if revision.get_active():
                if count == 1 and items[picked[0]][1] == "送信済み":
                    submit.set_sensitive(False)
                    hint.set_text(
                        "前回送信した内容と同じです。別名で保存するか、編集して Ctrl+S で保存してください。"
                    )
                    submit.set_label("送信済み")
                    return
                submit.set_sensitive(online() and bool(target))
                if not target:
                    hint.set_text(
                        "受け取った設計を1件選んでください。"
                        if count != 1
                        else "この SC の更新先を特定できません。受け取り元の版と場所を確認してください。"
                    )
                    submit.set_label("新版として保存")
                    return
                number = target["revision"]
                action = (
                    "別名保存した設計を更新します。受け取り元は変わりません。"
                    if target.get("lineage") and not target.get("origin")
                    else "同じ設計の最新版が変わります。過去の版は残ります。"
                )
                if (
                    items[picked[0]][1] == "全体アセンブリ"
                    and target.get("lineage")
                    and not target.get("origin")
                ):
                    action += "\n独立版の新版は対応する部品寸法のみ変更できます。床板・配列・ジョイントの変更は「別の設計として保存」を選んでください。\n"
                hint.set_text(
                    f"更新先　{clean(target['name'])}　v{number} → v{number + 1}\n{action}共有先では SC も閲覧できます。\n保存中は Fusion で対象を開きます。完了するまで編集はお待ちください。"
                )
                submit.set_label(f"v{number + 1} として保存")
                return
            hint.set_text(
                (
                    f"現在の保存先　{clean(target['name'])} v{target['revision']}\n"
                    if target
                    else ""
                )
                + (
                    "コピーを新規 v1 として保存します。作業中の設計とその更新先は変わりません。"
                    if keep.get_active()
                    else message
                )
            )
        needs_fusion = sending or any(items[i][1] == "Fusion が必要" for i in picked)
        submit.set_sensitive(count > 0 and (not needs_fusion or online()))
        submit.set_label(f"{count}件を" + ("新規 v1 で送る" if sending else "受け取る"))

    automatic_mode = True
    changing_mode = False

    def select_row(*_):
        nonlocal changing_mode
        if sending and automatic_mode:
            picked = chosen()
            target = destination(picked[0]) if len(picked) == 1 else None
            # Only verified Save As destinations default to appending a version.
            use_copy = not (
                target and target.get("lineage") and not target.get("origin")
            )
            changing_mode = True
            (copy_button if use_copy else revision).set_active(True)
            changing_mode = False
        update()

    def mode_changed(*_):
        nonlocal automatic_mode
        if not changing_mode:
            automatic_mode = False
        update()

    for i in sorted(
        range(len(items)),
        key=lambda i: (
            items[i][1] in BLOCKED,
            items[i][1] == "Fusion が必要",
            items[i][0].casefold(),
        ),
    ):
        name, note, _ = items[i]
        target = destination(i) if sending else None
        row = Gtk.ListBoxRow(activatable=False)
        btn = Gtk.CheckButton()
        line = Gtk.Box(spacing=8)
        caption = clean(name)
        if target and target.get("lineage") and not target.get("origin"):
            caption += f"\n保存先　{clean(target['name'])} v{target['revision']}"
        text = Gtk.Label(label=caption, xalign=0)
        text.set_ellipsize(Pango.EllipsizeMode.MIDDLE)
        text.set_max_width_chars(45)
        line.pack_start(text, True, True, 4)
        line.pack_end(Gtk.Label(label=note), False, False, 4)
        btn.set_tooltip_text(caption)
        btn.add(line)
        btn.set_sensitive(
            note not in BLOCKED
            or (sending and note == "送信済み" and isinstance(items[i][2], tuple))
        )
        btn.connect("toggled", select_row)
        buttons[i] = btn
        row.add(btn)
        listing.add(row)

    def filter_items(*_):
        query = search.get_text().casefold()
        for i, btn in buttons.items():
            visible = query in btn.get_tooltip_text().casefold()
            btn.get_parent().set_visible(visible)
            if not visible:
                btn.set_active(False)
        update()

    if sending:
        revision.connect("toggled", mode_changed)
        keep.connect("toggled", mode_changed)
    if offline:
        launch.connect("toggled", update)
    search.connect("changed", filter_items)
    search.connect("stop-search", lambda *_: dialog.response(Gtk.ResponseType.CANCEL))
    update()
    dialog.show_all()
    if focus is not None and buttons[focus].get_sensitive():
        buttons[focus].set_active(True)
    if compact:
        scroll.hide()
        search.hide()
        dialog.set_resizable(False)
    dialog.present()
    if not compact:
        search.grab_focus()
    elif naming.get_visible():
        new_name.grab_focus()
    elif not revision.get_sensitive():
        dialog.get_widget_for_response(Gtk.ResponseType.CANCEL).grab_focus()
    else:
        revision.grab_focus()

    def expire():
        dialog.response(Gtk.ResponseType.CANCEL)
        return True

    timeout = GLib.timeout_add_seconds(600, expire)
    try:
        result = dialog.run()
        if result == Gtk.ResponseType.OK and submit.get_sensitive():
            choice = chosen()
            if sending and revision.get_active() and revision.get_sensitive():
                choice = {"revision": choice[0]}
            elif sending and naming.get_visible() and new_name.get_text().strip():
                choice = {
                    "copy": choice[0],
                    "name": cloud.design_name(new_name.get_text().strip()),
                }
            if (
                sending
                and copy_button.get_sensitive()
                and not revision.get_active()
                and all(
                    isinstance(items[i][2], tuple) and isinstance(items[i][2][0], Path)
                    for i in chosen()
                )
            ):
                choice = dict(
                    indices=chosen(),
                    intent="copy" if keep.get_active() else "as",
                    name=choice.get("name") if isinstance(choice, dict) else None,
                )
        elif not sending and result == 1 and online():
            choice = "refresh"
        else:
            return []
        return {"start": True, "choice": choice} if offline and online() else choice
    finally:
        GLib.source_remove(timeout)
        dialog.destroy()
        while Gtk.events_pending():
            Gtk.main_iteration_do(False)


def local_items(folder):
    db = read(sync.BINDING)
    check(db["root"] == str(sync.ROOT), "ライブラリが変わりました。")
    result = []
    scope = (
        read(sync.INDEX).get("locations", {}).get(str(folder.relative_to(sync.ROOT)))
    )
    listing = version_save.candidates(scope)
    projects = sync.projects()
    for path in folder.iterdir():
        if (
            path.name.startswith((".", "~"))
            or path.suffix.lower() != ".sc"
            or path.is_symlink()
            or not path.is_file()
        ):
            continue
        target = None
        try:
            key = sync.validated(path)
            rec = db["files"].get(key, {})
            target = version_save.target(rec, projects.get(key), scope, listing)
            link = rec.get("cloud", {})
            sha = digest(path)
            if link.get("enabled"):
                note = "自動送信オン"
            elif link.get("pending"):
                note = "前回の送信を照合"
            elif link.get("incoming"):
                note = "新版を受取済み"
            elif link.get("sha") == sha or (
                link.get("sentModel")
                and link.get("sentModel") == sync.fingerprint(path)
            ):
                note = "送信済み"
            elif rec.get("kind") == "履歴なし・形状のみ":
                note = "形状版・送信不可"
            elif rec.get("kind") == "外部参照あり":
                note = "外部参照付き・送信不可"
            elif rec.get("kind") == "アセンブリ編集" or rec.get("label") == "独立版":
                note = "全体アセンブリ"
            elif rec.get("localOnly") or rec.get("stamp") != sync.stamp(path):
                note = "変更あり" if rec else "新規"
            elif rec.get("label") == "形状版":
                note = "形状版・送信不可"
            elif rec.get("label"):
                note = rec["label"]
            else:
                note = rec.get("kind", "")
        except (ValueError, OSError, KeyError, zipfile.BadZipFile):
            note, sha = "読み取り不可", None
        result.append((path.name, note, (path, sha, target)))
    return result


def verified_output(db, rec, folder, sha):
    if not rec.get("result"):
        return
    dest = sync.ROOT / rec["result"]
    if (
        dest.parent not in (folder, folder / ".solidcraft-history")
        or dest.suffix.lower() != ".f3d"
        or not dest.is_file()
        or dest.resolve() != dest
    ):
        return
    key = digest(dest)
    info = db["outputs"].get(key)
    if not info or info["path"] != rec["result"] or info["sourceSHA256"] != sha:
        return
    src = Path(info["source"])
    if (
        src.name != "source.sc"
        or src.resolve() != src
        or not src.is_file()
        or src.parent.parent.parent != sync.PROJECTS
        or src.parent.parent.name != rec.get("project")
        or digest(src) != sha
    ):
        return
    report_path = (
        src.parent.parent / ("archive-" + key + ".json")
        if rec.get("label") == "独立版"
        else src.parent / "verified.json"
    )
    if report_path.is_file():
        return dest, read(report_path), src


class BranchPending(RuntimeError):
    def __init__(self, dest, reason):
        super().__init__(
            f"{dest.name} はこの PC に保存済みです。「前回の送信を照合」で確認できます。再送は不要です。{reason}"
        )
        self.dest = dest


def branch_send(folder, scope, item, session, progress, intent, copy_name=None):
    """A separate working file keeps the previous destination intact, even on timeout."""
    from design_history import clean

    path, sha, _ = item
    key = sync.validated(path)
    check(
        path.parent == folder and cloud.location(path) == scope and digest(path) == sha,
        "送信元が変わりました。",
    )
    db = read(sync.BINDING)
    rec = db["files"].get(key, {})
    check(
        not any(
            rec.get("cloud", {}).get(k) for k in ("enabled", "pending", "incoming")
        ),
        "前回の送信状況を確認してください。",
    )
    name = cloud.design_name(copy_name or (clean(path.stem) + "（コピー）"))
    f = sync.projects().get(key)
    new, dest = sync.duplicate(folder / (name + ".sc"), f, source=path, exact=True)
    check(digest(dest) == sha, "新しい設計のコピーを確認できません。")
    row = sync.entry(dest, new)
    row.update(detached=True, localOnly=True, branchIntent=intent)
    if f:
        row["fromProject"] = f.name
    db["files"][sync.validated(dest)] = row
    sync.store(db)
    try:
        result = send(
            folder, scope, (dest, sha, None), session, progress, copy_name=name
        )
    except Exception as exc:
        saved = read(sync.BINDING)["files"].get(sync.validated(dest), {})
        if saved.get("cloud", {}).get("pending"):
            raise BranchPending(dest, exc) from exc
        raise RuntimeError(
            f"{dest.name} に作業内容を保存しました。このファイルから再試行してください。{exc}"
        ) from exc
    return result, dest


def send(folder, scope, item, session, progress, *, revision=False, copy_name=None):
    path, sha, target = item
    progress("保存内容を確認")
    key = sync.validated(path)
    check(
        path.parent == folder
        and path.suffix.lower() == ".sc"
        and cloud.location(path) == scope,
        "送信先が変わりました。",
    )
    check(
        sha and digest(path) == sha,
        "選択後に保存内容が変わりました。選び直してください。",
    )
    db = read(sync.BINDING)
    check(db["root"] == str(sync.ROOT), "ライブラリが変わりました。")
    rows = db["files"]
    rec = rows.setdefault(key, dict(kind="新規設計", state="ready"))
    link = rec.get("cloud", {})
    check(not link.get("enabled"), "この設計は自動送信の対象です。")
    check(not link.get("incoming"), "受け取った新版を確認してください。")
    check(not link or link["scope"] == scope, "以前の送信先が異なります。")
    if revision:
        check(
            target
            and target
            == version_save.target(
                rec, sync.projects().get(key), scope, version_save.candidates(scope)
            ),
            "送信先の版が変わりました。選び直してください。",
        )
    try:
        if link.get("pending"):
            progress("前回の送信を照合")
            session.connect(True)
            cloud.check_remote(
                rec,
                path,
                rows,
                progress=progress,
                cancelled=vars(session).get("cancelled")
                if hasattr(session, "__dict__")
                else None,
            )
            if link["sha"] != sha:
                progress("前回の送信分を照合しました。追加の編集は未送信です。")
        else:
            model = sync.fingerprint(path)
            check(
                link.get("sha") != sha and link.get("sentModel") != model,
                "同じ内容はすでに送信済みです。",
            )
            f = sync.projects().get(key)
            check(
                not f or not read(f / "fusion.json").get("localBaseOnly"),
                "形状のみの部品は送信できません。",
            )
            output = verified_output(db, rec, folder, sha)
            if not output:
                progress("F3D を作成・検証")
                sync.process(db, path, f, session, "retry")
                output = verified_output(db, rec, folder, sha)
            check(
                rec.get("label") != "形状版"
                and (not output or output[1].get("mode") != "rebuild_tree"),
                "形状版は履歴を保護するため送信できません。",
            )
            check(
                output and digest(path) == sha,
                "保存内容と検証済み F3D が一致しません。",
            )
            review = (
                vars(session).get("review") if hasattr(session, "__dict__") else None
            )
            if review:
                from design_history import clean, summary, assembly_counts

                f = sync.projects().get(key)
                title = (
                    f"{clean(target['name'])}   v{target['revision']} → v{target['revision'] + 1}"
                    if revision
                    else f"{copy_name or path.stem}   新規 v1"
                )
                origin = sync.PROJECTS / rec.get("fromProject", "") / "model.sc"
                previous = (
                    ("コピー元の取得時", origin, None)
                    if rec.get("fromProject")
                    and origin.is_file()
                    and not link.get("sha")
                    else None
                )
                lines = summary(path, f, rec, previous)
                lines = [
                    line for line in lines if not line.startswith("履歴の変換可否")
                ]
                notes = [
                    link.get("folder") or str(folder.relative_to(sync.ROOT)),
                    title,
                    "F3D 検証済み　" + rec.get("label", ""),
                    "送信先で埋め込み SC も閲覧できます。",
                ]
                if revision and vars(session).get("impacts"):
                    notes.append(
                        "参照している設計（確認済み）　" + "、".join(session.impacts)
                    )
                if rec.get("label") == "独立版":
                    if revision and target.get("origin"):
                        notes.append("外部参照を維持したまま親設計のみを更新します。")
                    else:
                        notes.append(
                            "独立版の新版を保存します。元の参照先は更新しません。"
                            if revision
                            else "参照を切り離し、参照元の名前と版を記録します。参照先は変更しません。"
                        )
                        notes.append(assembly_counts(output[1].get("stats", {})))
                    lines = [
                        line
                        for line in lines
                        if not line.startswith(
                            (
                                "新版では",
                                "独立版の保存先",
                                "作業コピーです。",
                                "SC 加工 ",
                                "F3D　履歴 ",
                            )
                        )
                    ]
                check(
                    review("\n".join(notes + lines)),
                    "送信を中止しました。クラウドは変更していません。",
                )
                check(digest(path) == sha, "確認中にファイルが変わりました。")
            if not link:
                cloud.enroll(path, rec, f, scope, manual=True)
                link = rec["cloud"]
            link.update(manual=True)
            progress("クラウドと照合")
            session.connect(True)
            if revision:
                progress("新版の保存・再読込")
                version_save.publish(
                    rec, path, output, target, lambda: sync.store(db), progress
                )
            else:
                cloud.publish(
                    rec,
                    path,
                    *output,
                    rows,
                    lambda: sync.store(db),
                    manual=True,
                    copy_name=copy_name,
                    progress=progress,
                    cancelled=vars(session).get("cancelled")
                    if hasattr(session, "__dict__")
                    else None,
                )
            check(link.get("sha") == sha, rec.get("error") or "送信を保留しました。")
        link.update(
            sentModel=sync.fingerprint(Path(link["snapshot"])),
            status="手動送信済み v" + str(link.get("revision", 1)),
        )
        rec.update(state="ready", updated=time.time())
        if link["sha"] == digest(path):
            rec.pop("localOnly", None)
        else:
            rec["localOnly"] = True
            link["status"] += "・以降の編集は未送信"
        rec.pop("error", None)
        return link["name"] + " v" + str(link.get("revision", 1))
    except Exception as exc:
        rec.update(state="error", error=str(exc)[:300], updated=time.time())
        if link.get("pending"):
            link.update(status="前回の送信を要確認")
        raise
    finally:
        sync.store(db)


def receive(folder, scope, item, local, session, progress, *, cancelled=lambda: False):
    from assembly import fetch_cloud
    from offline_parts import materialize
    from library import existing, working

    version = item["id"]
    trail = list(folder.relative_to(sync.ROOT).parts)
    progress("手元の設計と版を確認中")
    f = existing(version, folder)
    if not f:
        if cancelled():
            return
        progress("この PC の保存済みデータを確認中")
        f = cloud.restored(version, trail)
    xml = local.get((version, scope["id"]))
    if not f and xml and not (session.allow_start or fusion_running()):
        if cancelled():
            return
        try:
            progress("この PC の F3D を SC に変換中")
            f = materialize(item, scope["id"], trail, xml)
        except Exception as exc:
            if not session.allow_start and not fusion_running():
                raise ValueError(
                    "手元の F3D を検証できません。Fusion は起動していません。"
                ) from exc
            print("Fusion で取得を再試行", type(exc).__name__, flush=True)
    if not f:
        if cancelled():
            return
        progress("Fusion に接続中" if fusion_running() else "Fusion を起動して接続中")
        session.connect(True)
        if cancelled():
            return
        f = fetch_cloud(version, trail, progress=progress, cancelled=cancelled)
        if not f and cancelled():
            return
    progress("受け取った SC と保存先を確認中")
    dest = working(f)
    check(
        dest.is_file() and dest.parent == folder,
        "保存先を確認してください " + str(dest),
    )
    return dest.name
