"""SolidCraft Fusion Cloud ribbon and library dialog. All writes require a user action."""

import sys, time, threading
from pathlib import Path
import gi

gi.require_version("Gtk", "3.0")
from gi.repository import Gtk as G, GLib, Gdk, GdkPixbuf, Pango

from receive_progress import Activity
import library_model as model
from folder_tree import FolderTree, ancestors
import design_history as hist
import view_actions
import cloud_library as ui
import folder_exchange as ex
import live_sync as sync
import library
import source_bundle
from sync_page import thumbnail_path


def label(text="", style="", expand=False):
    w = G.Label(label=text, xalign=0)
    w.set_ellipsize(Pango.EllipsizeMode.END)
    if style:
        w.get_style_context().add_class(style)
    w.set_hexpand(expand)
    return w


def button(text, callback, primary=False):
    w = G.Button(label=text)
    w.connect("clicked", lambda *_: callback())
    if primary:
        w.get_style_context().add_class("suggested-action")
    return w


def pack(parent, *children):
    for child in children:
        parent.add(child)


def box(vertical=False, spacing=8):
    return G.Box(
        orientation=G.Orientation.VERTICAL if vertical else G.Orientation.HORIZONTAL,
        spacing=spacing,
    )


def pix(path, size):
    try:
        if path and path.is_file() and not path.is_symlink():
            return GdkPixbuf.Pixbuf.new_from_file_at_scale(str(path), size, size, True)
    except (GLib.Error, OSError):
        pass


class Library(G.Window):
    def __init__(self, req, *, background=False):
        super().__init__(title="Fusion Cloud   ·   SolidCraft")
        self.set_default_size(1270, 760)
        self.set_position(G.WindowPosition.CENTER)
        self.connect("delete-event", self.close_requested)
        self.connect("destroy", lambda *_: G.main_quit() if G.main_level() else None)
        self.connect("key-press-event", self.key)
        self.busy = False
        self.loading = False
        self.row = None
        self.rows = []
        self.last_request = req
        self.show_remote = {}
        self.failed = []
        self.navigation = []
        self.folder = ""
        self.received_paths = set()
        self.prefs = model.preferences()
        self.images = {}
        self.shown = []
        css = G.CssProvider()
        css.load_from_data(b"""
            .heading {font-size:18px;font-weight:700;}
            .sub {font-size:12px;opacity:.80;}
            .small {font-size:13px;}
            .accent {color:#49a5db;font-weight:bold;}
            .details {background-color:alpha(@theme_fg_color,.045);border-radius:10px;padding:14px;}
            treeview.view {padding:4px;}
            treeview.view.folders {padding:0; -GtkTreeView-expander-size:13;}
            .folders {font-size:14px;}
            treeview.view:selected {background-color:#235e88;color:white;}
            button {padding:6px 11px;}
            .crumbs button {padding:2px 5px; min-height:24px;}
            .crumbs {border-bottom:1px solid alpha(@theme_fg_color,.16); padding-bottom:5px;}
            .folder-title {font-size:14px;font-weight:700;} """)
        G.StyleContext.add_provider_for_screen(
            Gdk.Screen.get_default(), css, G.STYLE_PROVIDER_PRIORITY_APPLICATION
        )
        self.outer = box(True, 12)
        self.outer.set_border_width(16)
        overlay = G.Overlay()
        self.add(overlay)
        overlay.add(self.outer)
        self.activity = Activity(self.stop)
        self.veil = self.activity.overlay(overlay)
        header = box()
        self.back = button("← 戻る", self.go_back)
        self.back.set_no_show_all(True)
        self.context = label("", "sub", True)
        self.star = button("☆ お気に入り", self.favorite)
        self.refresh = button("一覧を更新", self.refresh_folder)
        self.launch = G.CheckButton(label="今回だけ Fusion の起動を許可")
        self.launch.set_tooltip_text(
            "クラウド接続が必要な場合のみ使用します。処理後にオフに戻ります。"
        )
        pack(
            header,
            self.back,
            label("Fusion Cloud", "heading"),
            self.context,
            self.launch,
            self.refresh,
        )
        bar = box()
        self.search = G.SearchEntry(
            placeholder_text="設計名・フォルダ・ファイル名で検索"
        )
        self.search.set_hexpand(True)
        self.group = G.ComboBoxText()
        for text in [
            "すべて",
            "この PC",
            "未送信・要確認",
            "更新あり",
            "お気に入り",
            "最近使った設計",
            "クラウドのみ",
        ]:
            self.group.append_text(text)
        self.group.set_active(0)
        self.folders = FolderTree(self.visit_folder)
        self.include = G.CheckButton(label="サブフォルダを含む")
        self.include.connect("toggled", self.filter)
        self.counter = label("", "sub")
        pack(bar, self.search, self.group, self.include, self.counter)
        self.body = G.Paned(orientation=G.Orientation.HORIZONTAL)
        self.body.set_position(275)
        self.body.set_vexpand(True)
        browser = box(True, 6)
        title = box()
        self.up = button("↑", self.parent_folder)
        self.up.set_tooltip_text("上の階層へ（Alt + ↑）")
        pack(title, label("ハブとフォルダ", "folder-title", True), self.up)
        pack(browser, title, self.folders)
        self.body.pack1(browser, False, False)
        content = G.Paned(orientation=G.Orientation.HORIZONTAL)
        self.body.pack2(content, True, False)
        content.set_position(565)
        center = box(True, 6)
        self.crumbs = box(False, 3)
        self.crumbs.get_style_context().add_class("crumbs")
        crumbs_scroll = G.ScrolledWindow()
        crumbs_scroll.set_policy(G.PolicyType.EXTERNAL, G.PolicyType.NEVER)
        crumbs_scroll.add(self.crumbs)
        crumbs_scroll.get_hadjustment().connect(
            "changed",
            lambda adj: adj.set_value(max(0, adj.get_upper() - adj.get_page_size())),
        )
        self.empty = label("", "sub")
        self.empty.set_no_show_all(True)
        pack(center, crumbs_scroll, self.empty)
        content.pack1(center, True, False)
        scroll = G.ScrolledWindow()
        scroll.set_policy(G.PolicyType.AUTOMATIC, G.PolicyType.AUTOMATIC)
        scroll.set_vexpand(True)
        scroll.set_min_content_width(295)
        self.store = G.ListStore(int, GdkPixbuf.Pixbuf, str, str, str)
        self.tree = G.TreeView(model=self.store)
        self.tree.set_enable_search(False)
        self.tree.set_headers_visible(True)
        thumb = G.CellRendererPixbuf()
        thumb.set_fixed_size(58, 50)
        self.tree.append_column(G.TreeViewColumn("", thumb, pixbuf=1))
        for i, title, width in [
            (2, "設計  /  フォルダ", 112),
            (3, "版", 96),
            (4, "状態", 88),
        ]:
            cell = G.CellRendererText(ellipsize=Pango.EllipsizeMode.MIDDLE)
            cell.set_property("size-points", 10)
            col = G.TreeViewColumn(title, cell, text=i)
            col.set_min_width(width)
            col.set_expand(i == 2)
            col.set_sort_column_id(i)
            if i == 4:
                col.set_cell_data_func(cell, self.color)
            self.tree.append_column(col)
        self.selection = self.tree.get_selection()
        self.selection.set_mode(G.SelectionMode.MULTIPLE)
        self.selection.connect("changed", self.detail)
        self.tree.connect("row-activated", lambda *_: self.open())
        self.tree.set_tooltip_column(2)
        self.tree.enable_model_drag_source(
            Gdk.ModifierType.BUTTON1_MASK,
            [G.TargetEntry.new("text/uri-list", 0, 1)],
            Gdk.DragAction.COPY,
        )
        self.tree.connect("drag-data-get", self.drag)
        scroll.add(self.tree)
        center.add(scroll)
        self.side = box(True, 6)
        self.side.get_style_context().add_class("details")
        self.side.set_size_request(334, -1)
        content.pack2(self.side, False, False)
        self.title_text = label("設計を選択", "heading")
        self.trail = button("", self.reveal_folder)
        self.trail.set_relief(G.ReliefStyle.NONE)
        self.trail.get_child().set_ellipsize(Pango.EllipsizeMode.MIDDLE)
        self.trail.get_child().set_xalign(0)
        self.trail.get_child().get_style_context().add_class("sub")
        self.trail.set_image(
            G.Image.new_from_icon_name("folder-open-symbolic", G.IconSize.MENU)
        )
        self.trail.set_always_show_image(True)
        self.trail.set_no_show_all(True)
        self.preview = G.Image()
        self.preview.set_size_request(120, 106)
        self.newer = G.ComboBoxText()
        self.newer.connect("changed", self.select_newer)
        self.fresh = button("Fusion から再取得…", self.download_again)
        self.fresh.set_tooltip_text(
            "選択した版を Fusion から読み直して別ファイルに保存します"
        )
        self.fusion_open = button("Fusion で開く…", self.open_fusion)
        self.fusion_open.set_tooltip_text(
            "保存済みの変更を未保存のコピーで確認します。参照先の版は自動で照合します。"
        )
        self.assembly_file = button("F3D を書き出す…", self.assembly_export)
        self.editable = button("作業コピーを受け取る…", self.receive_copy)
        self.receive_new = button("", self.receive_newer)
        self.ref = G.ComboBoxText()
        self.ref.connect("changed", self.goto_ref)
        self.editions = G.ComboBoxText()
        self.editions.connect("changed", self.diff)
        for combo in [self.ref, self.editions, self.newer]:
            for r in combo.get_cells():
                r.set_property("ellipsize", Pango.EllipsizeMode.END)
                r.set_property("max-width-chars", 31)
        textview = G.TextView(
            editable=False,
            cursor_visible=False,
            wrap_mode=G.WrapMode.WORD_CHAR,
            left_margin=10,
            right_margin=10,
            top_margin=9,
            bottom_margin=9,
            pixels_below_lines=3,
        )
        textview.get_style_context().add_class("small")
        self.notes = textview.get_buffer()
        note_scroll = G.ScrolledWindow()
        note_scroll.set_vexpand(True)
        note_scroll.set_min_content_height(90)
        note_scroll.add(textview)
        self.operations = button(
            "操作の対応と寸法…",
            lambda: self.run_requests([(self.row, "operations", None)]),
        )
        self.recompute = button(
            "元の F3D から履歴編集用コピーを作る…", self.recompute_history
        )
        self.source = button("元の F3D 一式を保存…", self.save_source)
        self.source.set_tooltip_text(
            "編集前の指定版と参照先の F3D を版対応表付き ZIP に保存します。"
        )
        self.versions = button("クラウドの履歴", self.get_versions)
        self.recover = button("別ファイルに復元", self.recover_file)
        self.measure = button("形状比較", self.compare_solids)
        actions = box()
        pack(actions, self.versions, self.measure, self.recover)
        pack(
            self.side,
            self.title_text,
            self.trail,
            self.newer,
            self.receive_new,
            self.editable,
            self.fresh,
            self.fusion_open,
            self.preview,
            self.ref,
            self.editions,
            note_scroll,
            self.operations,
            self.recompute,
            self.source,
            self.assembly_file,
            actions,
        )
        foot = box()
        self.info = label("", "small", True)
        self.open_button = button("開く", self.open)
        self.save_button = button("保存先を選ぶ…", self.save, True)
        self.replay = button("失敗分を確認", self.retry)
        self.cancel = button("中止", self.stop)
        self.progressbar = G.ProgressBar()
        self.output = button("F3D を表示", self.output_folder)
        pack(
            foot,
            self.info,
            self.replay,
            self.cancel,
            self.star,
            self.output,
            self.open_button,
            self.save_button,
        )
        self.header, self.bar = header, bar
        self.welcome = box(True, 16)
        self.welcome.set_halign(G.Align.CENTER)
        self.welcome.set_valign(G.Align.CENTER)
        self.welcome.set_vexpand(True)
        icon = G.Image.new_from_icon_name("folder-remote", G.IconSize.DIALOG)
        icon.set_pixel_size(68)
        intro = G.Label(label="Fusion の設計をライブラリで開く")
        intro.get_style_context().add_class("heading")
        description = G.Label(
            label="Fusion にログインして、ハブとフォルダの一覧を取得します。\n設計ファイルは、必要なものを選んでから受け取れます。"
        )
        description.set_justify(G.Justification.CENTER)
        pack(self.welcome, icon, intro, description)
        content_area = box(True)
        content_area.set_vexpand(True)
        pack(content_area, self.welcome, self.body)
        pack(self.outer, header, bar, content_area, self.progressbar, foot)
        self.search.connect("changed", self.filter)
        self.group.connect("changed", self.filter)
        self.welcome.show_all()
        self.welcome.set_no_show_all(True)
        self.welcome.hide()
        self.show_all()
        for w in self.progressbar, self.cancel, self.replay:
            w.hide()
        if background:
            self.start_catalogue(req)
        else:
            self.load(req)
        self.timer = GLib.timeout_add(450, self.handle_new)
        self.connect("destroy", lambda *_: GLib.source_remove(self.timer))

    def start_catalogue(self, req):
        self.busy = True
        self.aborted = False
        self.outer.set_sensitive(False)
        self.activity.start(
            "ライブラリを読み込み中",
            "Fusion Cloud",
            "保存済みの一覧を確認しています",
            "クラウドには接続しません",
        )
        self.veil.show()
        self.activity.cancel.grab_focus()

        def ready(data, error):
            if self.aborted or error:
                self.activity.finish()
                if error and not self.aborted:
                    self.alert("一覧を読み込めません", str(error))
                self.destroy()
                return
            try:
                self.load(req, listing=data)
            except Exception as exc:
                self.alert("一覧を読み込めません", str(exc))
                self.destroy()
                return
            finally:
                self.activity.finish()
                self.veil.hide()
                self.outer.set_sensitive(True)
                self.busy = False
            (self.refresh if self.welcome.get_visible() else self.search).grab_focus()

        def work():
            try:
                data = model.catalogue()
            except Exception as exc:
                GLib.idle_add(ready, None, exc)
            else:
                GLib.idle_add(ready, data, None)

        threading.Thread(target=work, daemon=False).start()

    def key(self, w, e):
        if self.busy and e.keyval == Gdk.KEY_Escape:
            self.stop()
            return True
        if (
            e.state & Gdk.ModifierType.MOD1_MASK
            and e.keyval == Gdk.KEY_Left
            and not self.busy
        ):
            self.go_back()
            return True
        if (
            e.state & Gdk.ModifierType.MOD1_MASK
            and e.keyval == Gdk.KEY_Up
            and not self.busy
        ):
            self.parent_folder()
            return True
        if e.keyval == Gdk.KEY_Escape and not self.busy:
            if self.search.get_text():
                self.search.set_text("")
            else:
                self.destroy()
            return True
        if e.state & Gdk.ModifierType.CONTROL_MASK and e.keyval == Gdk.KEY_f:
            self.search.grab_focus()
            return True

    def drag(self, w, context, data, *_):
        data.set_uris([x.path.as_uri() for x in self.selected() if x.path])

    def color(self, col, cell, store, it, data=None):
        color = {
            "競合": "#e36d58",
            "原本不足": "#e36d58",
            "軽量表示": "#cf962c",
            "部分変換": "#cf962c",
            "照合待ち": "#cf962c",
            "要確認": "#e36d58",
            "更新あり": "#419ae5",
            "未送信": "#cf962c",
            "送信済み": "#3caa8d",
        }.get(store[it][4])
        cell.set_property("foreground-set", bool(color))
        if color:
            cell.set_property("foreground", color)

    def handle_new(self):
        if not self.busy and not any(
            w.get_visible() and w.get_modal() for w in G.Window.list_toplevels()
        ):
            req = model.button_request()
            if req:
                self.present()
                self.start_catalogue(req)
            elif self.probe_time < time.monotonic():
                self.connection()
        return True

    def close_requested(self, *_):
        if self.busy:
            self.stop()
        return self.busy

    def message(self, text):
        self.info.set_text(text)
        self.info.set_tooltip_text(text)

    def alert(self, title, detail, ask=False, *, open_saved=False):
        dlg = G.MessageDialog(
            transient_for=self, modal=True, text=title, buttons=G.ButtonsType.NONE
        )
        dlg.format_secondary_text(detail[:1400])
        if ask:
            dlg.add_button(
                "あとで開く" if open_saved else "キャンセル", G.ResponseType.CANCEL
            )
        dlg.add_button(
            "今すぐ開く" if open_saved else "続ける" if ask else "閉じる",
            G.ResponseType.OK,
        )
        ok = dlg.run() == G.ResponseType.OK
        dlg.destroy()
        return ok

    def connection(self):
        running = ui.fusion_running()
        self.probe_time = time.monotonic() + 4
        self.launch.set_visible(not running)
        if running:
            self.launch.set_active(False)
        self.context.set_text(
            ("Fusion 起動中" if running else "ローカル")
            + ("   /   前回取得した一覧" if self.locations else "")
        )

    def load(self, req=None, *, listing=None):
        last = self.row.key if self.row else None
        self.loading = True
        self.rows, self.locations, self.parents, self.local = (
            listing if listing is not None else model.catalogue()
        )
        self.images = {}
        self.by_id = {
            hist.family(x.version): x
            for x in sorted(self.rows, key=lambda x: x.revision)
            if x.version
        }
        self.folders.rebuild(self.locations, self.rows)
        folder = self.folder
        recursive = self.include.get_active()
        if req:
            self.navigation.clear()
            self.back.hide()
            self.launch.set_active(False)
            self.last_request = req
            task = req.get("task")
            self.group.set_active(1 if task in ("history", "save") else 0)
            self.search.set_text("")
            active = req.get("active") or {}
            hint = active.get("name")
            matches = [
                r
                for r in self.rows
                if r.path
                and (
                    str(r.path) == active["path"]
                    if active.get("path")
                    else r.name == hint or r.path.stem == hint
                )
            ]
            if (
                hint
                and not matches
                and not active.get("path")
                and task in ("history", "save")
            ):
                # The desktop sometimes reports the internal document title, not the file name.
                for row in self.rows:
                    if row.path:
                        try:
                            if hist.document(row.path).get("name") == hint:
                                matches.append(row)
                                if len(matches) > 1:
                                    break
                        except (ValueError, OSError, KeyError, hist.zipfile.BadZipFile):
                            continue
            last = matches[0].key if len(matches) == 1 else None
            folder = matches[0].folder if last else ""
            recursive = None
            self.require_choice = task in ("save", "history") and not last
            self.message(
                "未保存の変更は Ctrl+S で保存してから選択してください。"
                if active.get("dirty")
                else "設計を選んで「受け取る」または「開く」を押します。複数選択は Ctrl または Shift。"
                if task == "browse"
                else "保存済みの SC が対象です。複数選択は Ctrl または Shift で行えます。"
            )
            if self.require_choice:
                self.message(
                    "作業ファイルを特定できません。保存済みの SC を選んでください。"
                )
        self.set_folder(folder, recursive)
        self.connection()
        self.loading = False
        self.filter(prefer=last)
        if not self.locations:
            self.message("初回の接続でクラウドの設計が変更されることはありません。")

    def image(self, r, size):
        key = r.key, size
        if key not in self.images:
            source = r.path or (r.cached_versions[0][1] if r.cached_versions else None)
            file = (
                thumbnail_path(source, ui.STATE / "sync-thumbnails")
                if source
                else library.preview(r.version)
            )
            self.images[key] = pix(file, size)
        return self.images[key]

    def filter(self, *_, prefer=None):
        if getattr(self, "loading", False):
            return
        self.loading = True
        self.store.clear()
        query = self.search.get_text().casefold().split()
        group = self.group.get_active()
        where = self.folder
        recursive = self.include.get_active()
        self.tree.get_column(1).set_title("設計  /  フォルダ" if recursive else "設計")
        stars = set(self.prefs.get("star", []))
        recent = self.prefs.get("recent", [])

        def order(i):
            row = self.rows[i]
            return (
                recent.index(row.key) if row.key in recent else 1000,
                not bool(row.path),
                -row.stamp,
                row.name,
            )

        selection = None
        for index in sorted(range(len(self.rows)), key=order):
            r = self.rows[index]
            if (
                where
                and r.folder != where
                and not (recursive and r.folder.startswith(where + "/"))
            ):
                continue
            if not (
                True,
                r.path,
                r.state in ("未送信", "照合待ち", "競合", "要確認"),
                r.state in ("更新あり", "競合"),
                r.key in stars,
                r.key in recent,
                not r.path,
                r.path in self.received_paths,
            )[group]:
                continue
            text = (
                r.name
                + " "
                + r.folder
                + " "
                + (r.path.name if r.path else "")
                + " "
                + r.badge
            ).casefold()
            if not all(q in text for q in query):
                continue
            name = ("★ " if r.key in stars else "") + r.name
            it = self.store.append(
                [
                    index,
                    self.image(r, 46),
                    (name + "\n" + r.folder if recursive else name),
                    r.badge,
                    r.display_state,
                ]
            )
            if r.key == prefer:
                selection = it
        self.counter.set_text(f"{len(self.store):,} 件")
        self.empty.set_visible(not len(self.store))
        self.empty.set_text(
            "「クラウドに接続」で一覧を取得できます。"
            if not self.locations
            else "検索条件を変更してください"
            if query or group
            else "このフォルダには設計がありません"
        )
        self.loading = False
        if selection is not None:
            self.selection.select_iter(selection)
            self.tree.scroll_to_cell(self.store.get_path(selection), None, True, 0.5, 0)
        elif len(self.store) and (
            not getattr(self, "require_choice", False) or len(self.store) == 1
        ):
            self.selection.select_path(0)
        else:
            self.detail()

    def selected(self):
        store, paths = self.selection.get_selected_rows()
        return [self.rows[store[p][0]] for p in paths]

    def detail(self, *_):
        if self.loading:
            return
        rows = self.selected()
        self.row = r = rows[0] if rows else None
        if r:
            self.require_choice = False
        self.operations.set_visible(
            bool(
                len(rows) == 1
                and r.f
                and r.path
                and not r.rec.get("cloud", {}).get("head")
                and not r.rec.get("cloud", {}).get("pending")
                and any(
                    (r.f / name).is_file()
                    for name in (
                        "original.json",
                        "cloud-audit.json",
                        "input.f3d",
                        "base.f3d",
                        "dutchman.json",
                    )
                )
            )
        )
        self.recompute.set_visible(len(rows) == 1 and r.can_recompute)
        self.source.set_visible(
            bool(len(rows) == 1 and r.version and r.folder in self.locations)
        )
        self.fusion_open.set_visible(
            bool(
                len(rows) == 1
                and r.path
                and r.f
                and not r.rec.get("cloud", {}).get("pending")
            )
        )
        self.assembly_file.set_visible(
            bool(len(rows) == 1 and r.linked_timeline and r.path)
        )
        self.fresh.set_visible(
            bool(
                len(rows) == 1
                and r.version
                and r.folder in self.locations
                and r.state != "クラウド"
                and not r.rec.get("cloud", {}).get("pending")
            )
        )
        self.editable.set_visible(
            bool(
                len(rows) == 1
                and r.path
                and r.f
                and r.version
                and not r.rec.get("cloud", {}).get("head")
                and not r.rec.get("cloud", {}).get("tip")
                and r.folder in self.locations
            )
        )
        self.newer.hide()
        self.receive_new.hide()
        self.newer.remove_all()
        self.matches = []
        self.history = []
        self.remote = []
        self.refrows = []
        self.ref.remove_all()
        self.editions.remove_all()
        self.preview.clear()
        self.notes.set_text("")
        self.title_text.set_text(
            r.name
            if len(rows) == 1
            else f"{len(rows)} 件を選択"
            if rows
            else "該当する設計がありません"
        )
        self.trail.set_label(r.folder if r else "")
        self.trail.set_visible(bool(r and r.folder))
        if not r:
            self.title_text.set_text(
                "設計を選択" if len(self.store) else "該当する設計がありません"
            )
        self.trail.set_tooltip_text("このフォルダを開く\n" + r.folder if r else "")
        self.side.set_sensitive(len(rows) == 1)
        self.star.set_sensitive(len(rows) == 1)
        self.refresh_row = self.refresh_target(r)
        initial = not self.locations
        welcome = initial and not self.rows
        target = self.welcome if welcome else self.header
        if self.refresh.get_parent() != target:
            for widget in self.launch, self.refresh:
                widget.get_parent().remove(widget)
                target.add(widget)
        self.welcome.set_visible(welcome)
        for widget in (
            self.bar,
            self.body,
            self.star,
            self.open_button,
            self.save_button,
        ):
            widget.set_visible(not welcome)
        style = self.refresh.get_style_context()
        (style.add_class if welcome else style.remove_class)("suggested-action")
        self.refresh.set_label(
            "クラウドに接続"
            if initial
            else "全ハブを更新"
            if not self.folder
            else "ハブを更新"
            if self.folder not in self.locations
            else "一覧を更新"
        )
        self.refresh.set_sensitive(self.refresh_row is not None)
        self.refresh.set_tooltip_text(
            "アクセス可能なハブの一覧とフォルダを読み込みます。設計は送信しません。"
            if initial or not self.folder
            else "このハブのプロジェクトとフォルダを更新します"
            if self.folder not in self.locations
            else "このフォルダの一覧を更新します\n" + self.refresh_row.folder
            if self.refresh_row
            else "更新するプロジェクトまたはフォルダを選んでください"
        )
        self.save_button.set_sensitive(
            bool(rows)
            and all(
                x.path and x.folder == r.folder and x.folder in self.locations
                for x in rows
            )
        )
        self.save_button.set_label(
            "前回の送信を照合"
            if len(rows) == 1 and r.rec.get("cloud", {}).get("pending")
            else "保存先を選ぶ…"
        )
        self.open_button.set_sensitive(bool(rows))
        missing = sum(not x.path for x in rows)
        self.open_button.set_label(
            "開く"
            if not missing
            else "受け取る"
            if missing == len(rows)
            else f"未取得の {missing} 件を受け取る"
        )
        self.output.set_visible(bool(r and r.rec.get("result")))
        if len(rows) != 1:
            return
        self.star.set_label(
            "★ 登録済み" if r.key in self.prefs.get("star", []) else "☆ お気に入り"
        )
        if (
            r.path
            and r.revision
            and r.latest.get("v", 0) > r.revision
            and hist.family(r.latest["id"]) == hist.family(r.version)
        ):
            self.matches = [
                x
                for x in self.rows
                if x.folder == r.folder
                and x.version == r.latest["id"]
                and x.key != r.key
            ]
            if self.matches:
                v = r.latest["v"]
                if len(self.matches) == 1 and not self.matches[0].path:
                    self.receive_new.set_label(f"v{v} を別ファイルで受け取る")
                    self.receive_new.show()
                else:
                    self.newer.append_text(
                        f"取得済みの v{v} を選択　{len(self.matches)} 件"
                    )
                    for other in self.matches:
                        self.newer.append_text(
                            other.path.name if other.path else other.name
                        )
                    self.newer.set_active(0)
                    self.newer.show()
        image = self.image(r, 134)
        if image:
            self.preview.set_from_pixbuf(image)
        else:
            self.preview.set_from_icon_name("folder-remote-symbolic", G.IconSize.DIALOG)
        remote = self.show_remote.get(r.version, {})
        self.versions.set_sensitive(bool(r.version and r.folder in self.locations))
        self.recorded_refs = (
            hist.references(r.f)
            if r.f and (r.rec.get("detached") or r.rec.get("cloud", {}).get("head"))
            else []
        )
        self.refrows = [] if self.recorded_refs else remote.get("children", r.refs)
        self.ref.append_text(
            f"独立版の元参照  {len(self.recorded_refs)} 件  ·  記録のみ"
            if self.recorded_refs
            else "参照先は取得後に確認できます"
            if not r.path and "children" not in remote and not self.refrows
            else f"参照先  {len(self.refrows)} 件"
            + ("   ·   部品を選択して個別に編集" if self.refrows else "")
        )
        for name, v, vid in self.recorded_refs or self.refrows:
            self.ref.append_text(f"{name}  v{v}")
        self.ref.set_active(0)
        self.ref.set_sensitive(bool(self.refrows or self.recorded_refs))
        self.history = hist.history(r.f, r.rec)
        if r.path and r.version:
            seen = set()
            for other in self.rows:
                if (
                    other is r
                    or not other.f
                    or other.folder != r.folder
                    or other.revision == r.revision
                ):
                    continue
                if hist.family(other.version) != hist.family(r.version):
                    continue
                model_file = other.f / "model.sc"
                if (
                    model_file.is_file()
                    and other.revision not in seen
                    and not other.rec.get("cloud", {}).get("head")
                ):
                    self.history.append(
                        (f"取得時 v{other.revision}  ·  比較用", model_file, None)
                    )
                    seen.add(other.revision)
        self.editions.append_text("変更内容  ·  前回の送信または取得時と比較")
        for title, *_ in self.history:
            self.editions.append_text(title)
        self.remote = remote.get("versions", [])
        for obj in self.remote:
            self.editions.append_text("クラウド  v" + str(obj["revision"]))
        self.editions.set_active(0)
        self.editions.set_sensitive(bool(self.history or self.remote))

    def diff(self, *_):
        i = self.editions.get_active() - 1
        row = self.row
        if not row or self.editions.get_active() < 0:
            return
        self.measure.set_sensitive(
            bool(row.path and self.history and i < len(self.history))
        )
        self.recover.set_sensitive(
            i >= 0 and (i >= len(self.history) or row.f is not None)
        )
        self.recover.set_label(
            "過去の版を取得" if i >= len(self.history) else "別ファイルに復元"
        )
        try:
            lines = [row.display_state + "   " + row.badge]
            if row.version:
                report = source_bundle.summary(row.version)
                lines.append(source_bundle.describe(report))
                if report and not report.get("complete"):
                    lines.append("「元の F3D 一式を保存」で不足分を再取得できます。")
            if row.fidelity and row.display_state != row.fidelity:
                lines.append("SolidCraft　" + row.fidelity)
            pending = row.rec.get("cloud", {}).get("pending")
            if pending:
                revision = pending.get("target", {}).get("revision", 0) + 1
                name = hist.clean(pending.get("name") or row.name)
                lines[0] = f"照合待ち　{name}　v{revision}"
                lines.append("「前回の送信を照合」で結果を確認できます。")
            if row.path:
                lines.append("作業ファイル　" + row.path.name)
            if row.rec.get("error"):
                lines.append(row.rec["error"])
            if i >= len(self.history):
                lines.append(
                    "過去の版は別ファイルに取得します。現在の設計には保存しません。"
                )
            elif row.path:
                lines += hist.summary(
                    row.path, row.f, row.rec, self.history[i] if i >= 0 else None
                )
            elif row.cached_versions:
                current, *prior = row.cached_versions
                data = hist.document(hist.check_entry(current))
                lines.append("照合済みの SC をこの PC から受け取れます。")
                lines.append(
                    f"加工 {len(data.get('features', []))}　ジョイント {len(data.get('assembly', {}).get('joints', []))}"
                )
                if prior:
                    lines.append(f"{prior[0][0]} → {current[0]} の変更点")
                    lines.extend(
                        hist.compare(hist.document(hist.check_entry(prior[0])), data)
                    )
            else:
                lines.append("取得するとプレビューと編集情報を確認できます。")
            impact = self.parents.get(hist.family(row.version), set()) | {
                x[0] for x in self.show_remote.get(row.version, {}).get("parents", [])
            }
            if impact:
                lines += ["", "参照している設計（確認済み）", *sorted(impact)]
            self.notes.set_text("\n".join(lines))
        except Exception as exc:
            self.notes.set_text("比較できませんでした。" + str(exc))

    def goto_ref(self, *_):
        i = self.ref.get_active() - 1
        if i < 0:
            return
        if self.recorded_refs:
            name, rev, _ = self.recorded_refs[i]
            self.ref.set_active(0)
            self.message(f"{name} v{rev} は元の版の記録です。参照先は変更されません。")
            return
        name, _, version = self.refrows[i]
        exact = [x for x in self.rows if x.version == version]
        r = next((x for x in exact if x.path), None) or self.by_id.get(
            hist.family(version)
        )
        self.ref.set_active(0)
        if not r:
            self.alert("参照先が一覧にありません", name + " のハブを更新してください。")
            return
        self.navigate(r)
        if r.version != version:
            self.message(f"参照版が一覧にないため、別の版 v{r.revision} を表示中です。")
        else:
            self.message(
                "参照先の部品を選択しました。新版保存の前に影響先を確認してください。"
            )

    def receive_copy(self):
        row = self.row
        dialog = G.Dialog(title="作業コピーを受け取る", transient_for=self, modal=True)
        dialog.add_button("キャンセル", G.ResponseType.CANCEL)
        ok = dialog.add_button("受け取る", G.ResponseType.OK)
        ok.set_sensitive(False)
        area = dialog.get_content_area()
        area.set_border_width(18)
        area.set_spacing(10)
        search = G.SearchEntry(
            placeholder_text="受け取り先のハブ・プロジェクト・フォルダ"
        )
        destination = label("受け取り先を選択してください", "sub")
        destination.set_ellipsize(Pango.EllipsizeMode.MIDDLE)

        names = []

        def pick(path):
            valid = path in names
            ok.set_sensitive(valid)
            dest = path if valid else "プロジェクトまたはフォルダを選択してください"
            destination.set_text(dest)
            destination.set_tooltip_text(dest)

        choices = FolderTree(pick)
        choices.set_size_request(540, 325)

        def update(*_):
            nonlocal names
            terms = search.get_text().casefold().split()
            names = [n for n in self.locations if all(t in n.casefold() for t in terms)]
            choices.rebuild(names, expand=bool(terms))
            pick(None)
            if not names:
                destination.set_text("該当するフォルダがありません")
            elif len(names) == 1:
                choices.choose(names[0])
                pick(names[0])

        search.connect("changed", update)
        pack(
            area,
            label(f"{row.name}   v{row.revision}", "heading"),
            label("取得時の SC から別ファイルを作成します。クラウドには送信しません。"),
            search,
            choices,
            destination,
            label(
                "受け取り先のフォルダが、別の設計として保存するときの送信先になります。",
                "sub",
            ),
        )
        update()
        dialog.show_all()
        search.grab_focus()
        try:
            if dialog.run() == G.ResponseType.OK and choices.current() in names:
                self.run_requests([(row, "workcopy", choices.current())], allow=False)
        finally:
            dialog.destroy()

    def select_newer(self, *_):
        i = self.newer.get_active() - 1
        if i < 0:
            return
        self.navigate(self.matches[i])
        self.message("取得済みの新版を選択しました。元の作業ファイルは残っています。")

    def receive_newer(self):
        if self.busy or not self.row or len(self.matches) != 1:
            return
        newer = self.matches[0]
        if (
            not newer.path
            and newer.version == self.row.latest.get("id")
            and newer.folder == self.row.folder
        ):
            self.run_requests([(newer, "receive", None)])

    def set_folder(self, folder, recursive=None):
        while folder and folder not in self.folders.paths:
            folder = folder.rpartition("/")[0]
        self.folder = folder
        self.folders.choose(folder, reveal=self.folders.current() != folder)
        children = self.folders.model.iter_has_child(
            self.folders.model.get_iter(self.folders.paths[folder])
        )
        if recursive is None:
            recursive = not any(r.folder == folder for r in self.rows)
        self.include.set_active(not folder or (children and recursive))
        self.include.set_sensitive(bool(folder and children))
        self.include.set_tooltip_text(
            "選択したフォルダの下にある設計も検索・表示します"
        )
        self.up.set_sensitive(bool(folder))
        self.search.set_placeholder_text(
            "この階層で検索" if folder else "全ハブの設計・フォルダを検索"
        )
        for widget in self.crumbs.get_children():
            widget.destroy()
        for path in [""] + ancestors(folder):
            if path:
                self.crumbs.add(label("›", "sub"))
            text = (
                path.rsplit("/", 1)[-1]
                if path
                else ("すべて" if folder else "すべての設計")
            )
            if path == folder:
                part = label(text, "folder-title", True)
                part.set_max_width_chars(22)
                part.set_width_chars(8)
            else:
                part = button(text, lambda p=path: self.visit_folder(p))
                part.set_relief(G.ReliefStyle.NONE)
                part.get_child().set_ellipsize(Pango.EllipsizeMode.END)
                part.get_child().set_max_width_chars(9)
            part.set_tooltip_text(path or text)
            self.crumbs.add(part)
        self.crumbs.show_all()
        self.crumbs.set_tooltip_text(folder or "すべての設計")

    def visit_folder(self, folder, *, target=None):
        if self.loading or self.busy or (folder == self.folder and not target):
            return
        self.navigation.append(
            (
                self.row.key if self.row else None,
                self.search.get_text(),
                self.group.get_active(),
                self.folder,
                self.include.get_active(),
            )
        )
        self.back.show()
        self.loading = True
        if target:
            self.group.set_active(0)
            self.search.set_text("")
        self.set_folder(folder, False if target else None)
        self.loading = False
        self.filter(prefer=target.key if target else None)

    def navigate(self, r):
        self.visit_folder(r.folder, target=r)

    def reveal_folder(self):
        if self.row:
            self.navigate(self.row)

    def parent_folder(self):
        if self.folder:
            self.visit_folder(self.folder.rpartition("/")[0])

    def go_back(self):
        if not self.navigation:
            return
        key, q, group, where, recursive = self.navigation.pop()
        self.back.set_visible(bool(self.navigation))
        self.loading = True
        self.group.set_active(group)
        self.set_folder(where, recursive)
        self.search.set_text(q)
        self.loading = False
        self.filter(prefer=key)
        self.message("元の一覧に戻りました。")

    def favorite(self):
        self.prefs = model.remember(self.row.key, star=True)
        self.filter(prefer=self.row.key)

    def output_folder(self):
        import subprocess

        path = sync.ROOT / self.row.rec["result"]
        if path.is_file() and path.resolve() == path and path.is_relative_to(sync.ROOT):
            subprocess.Popen(["xdg-open", str(path.parent)])
        else:
            self.alert("出力先を確認してください", str(path))

    def open(self):
        if self.busy:
            return
        rows = self.selected()
        if not rows:
            return
        requests = [(r, "receive", None) for r in rows if not r.path]
        if requests:
            self.run_requests(requests)
            return
        for row in rows:
            try:
                self.prefs = model.remember(row.key)
                hist.open_sc(row.path)
            except (ValueError, OSError) as exc:
                self.alert("SC を開けません", str(exc))
                return
        if len(rows) == 1:
            self.hide_after_open()

    def hide_after_open(self):
        if G.main_level():
            self.destroy()

    def open_fusion(self):
        row = self.row
        if not row or self.busy:
            return
        launch = not ui.fusion_running()
        if self.alert(
            "保存済みの設計を Fusion で開きますか？",
            "SolidCraft での変更を未保存のコピーに反映します。外部参照があれば受取時の版を使います。クラウドや元の設計には保存しません。"
            + (
                "\n先に SolidCraft で Ctrl+S を押すと、最新の編集も反映できます。"
                if (self.last_request.get("active") or {}).get("dirty")
                else ""
            )
            + ("\nFusion を起動します。" if launch else ""),
            True,
        ):
            self.run_requests([(row, "fusion_open", None)], allow=launch)

    def assembly_export(self):
        row = self.row
        if not row or self.busy:
            return
        launch = not ui.fusion_running()
        missing = model.read(row.f / "mapping.json").get("missing", [])
        if self.alert(
            "独立した F3D を同じフォルダに作成しますか？",
            "Fusion で指定版を再取得し、ルートの加工と変更後の部品配置を反映します。"
            "子部品の加工は対応する単一押し出しの変更のみ反映し、それ以外は基準形状として複製します。外部リンクは残りません。ジョイントは配置済みジョイントに変換され、剛性ジョイントのオフセットは配置に反映されます。"
            + (
                f"\n接続先が不明なジョイント {len(missing)} 件は単体ファイルに含まれません。残すには「Fusion で開く」を使ってください。"
                if missing
                else ""
            )
            + "\n編集した SC を埋め込みます。クラウドには送信しません。"
            + ("\n今回だけ Fusion を起動します。" if launch else ""),
            True,
        ):
            self.run_requests([(row, "assembly_file", None)], allow=launch)

    def download_again(self):
        row = self.row
        if not row or self.busy:
            return
        launch = not ui.fusion_running()
        if self.alert(
            f"{row.name}　v{row.revision} を再取得しますか？",
            f"{row.folder}\n手元の SC や F3D からは復元せず、別ファイルで受け取ります。Fusion 自身のキャッシュは利用される場合があります。"
            + ("\n今回だけ Fusion を起動します。" if launch else ""),
            True,
        ):
            if row.latest.get("id") == row.version:
                self.run_requests([(row, "fresh", dict(row.latest))], allow=launch)
            else:
                self.run_requests(
                    [(row, "past", dict(version=row.version, force=True))], allow=launch
                )

    def refresh_target(self, row):
        self.refresh_scope = None
        if not self.folder:
            self.refresh_scope = "*"
        elif self.folder not in self.locations:
            hubs = {
                v["hub"]
                for k, v in self.locations.items()
                if k.startswith(self.folder + "/")
            }
            if len(hubs) != 1:
                return None
            self.refresh_scope = hubs.pop()
        return model.Design(self.folder, "Fusion Cloud")

    def refresh_folder(self):
        if self.refresh_row:
            self.run_requests([(self.refresh_row, "refresh", self.refresh_scope)])

    def recompute_history(self, *_):
        row = self.row
        if row and self.alert(
            "取得時の F3D から別の SC を作成しますか？",
            "受取後の編集は含みません。元ファイルとクラウドは変更しません。全加工を再計算できた場合だけ、同じフォルダに独立したコピーを作成します。\nFusion の起動を許可すると、元の加工と寸法の対応も照合できます。",
            True,
        ):
            self.run_requests([(row, "recompute", None)])

    def save_source(self):
        row = self.row
        if self.busy or not row or not row.version:
            return
        chooser = G.FileChooserNative.new(
            "元の F3D 一式を保存", self, G.FileChooserAction.SAVE, "保存", "キャンセル"
        )
        chooser.set_current_name(
            library.safe(row.name) + f" v{row.revision} - Fusion.zip"
        )
        chooser.set_current_folder(str(Path.home() / "Downloads"))
        accepted = chooser.run() == G.ResponseType.ACCEPT
        dest = chooser.get_filename()
        chooser.destroy()
        if not accepted or not dest:
            return
        path = Path(dest if dest.lower().endswith(".zip") else dest + ".zip")
        if path.exists() or path.is_symlink():
            self.alert(
                "同名のファイルがあります",
                "上書きしません。別の名前を指定してください。",
            )
            return
        allow = self.launch.get_active()
        if not source_bundle.summary(row.version).get("complete") and not (
            allow or ui.fusion_running()
        ):
            allow = self.alert(
                "不足する版の取得を許可しますか？",
                "手元にない版のために今回だけ Fusion を起動します。キャンセルすると保存を中止します。",
                True,
            )
            if not allow:
                return
        self.run_requests([(row, "source", str(path))], allow=allow)

    def get_versions(self):
        self.run_requests([(self.row, "versions", None)])

    def compare_solids(self):
        i = self.editions.get_active() - 1
        if i < 0:
            entry = hist.baseline(self.row.f, self.row.rec)
            if not entry:
                self.alert("比較元がありません", "比較する版を選択してください。")
                return
        else:
            entry = self.history[i]
        self.run_requests([(self.row, "measure", entry)])

    def recover_file(self):
        i = self.editions.get_active() - 1
        if i < 0:
            return
        if i < len(self.history):
            self.run_requests([(self.row, "restore", self.history[i])])
        else:
            self.run_requests([(self.row, "past", self.remote[i - len(self.history)])])

    def save(self):
        rows = self.selected()
        if not rows:
            return
        folder = rows[0].path.parent
        lookup = {r.path: r for r in rows}
        try:
            items = [x for x in ex.local_items(folder) if x[2][0] in lookup]
        except Exception as exc:
            self.alert("保存先を確認してください", str(exc))
            return
        if not items:
            return
        if len(items) == 1 and items[0][1] in ex.BLOCKED - {"送信済み"}:
            self.alert("この SC は送信できません", items[0][0] + "　" + items[0][1])
            return
        if self.last_request.get("active") and self.last_request["active"].get("dirty"):
            if not self.alert(
                "保存済みの内容だけを送ります",
                "未保存の編集は送信されません。最新の変更を含める場合は、キャンセルして Ctrl+S で保存してください。",
                True,
            ):
                return
        result = ex.choose(
            rows[0].folder,
            True,
            items,
            focus=0 if len(items) == 1 else None,
            parent=self,
            allow_start=self.launch.get_active(),
        )
        self.launch.set_active(False)
        if not result:
            return
        allow = isinstance(result, dict) and result.get("start")
        if allow:
            result = result["choice"]
        if isinstance(result, dict) and "revision" in result:
            intent, indices, name = "revision", [result["revision"]], None
        elif isinstance(result, dict):
            intent, indices, name = result["intent"], result["indices"], result["name"]
        else:
            intent, indices, name = "check", result, None
        requests = []
        for i in indices:
            item = items[i][2]
            row = lookup[item[0]]
            requests.append((row, "save", (item, intent, name)))
        self.impacts = {
            row.key: sorted(
                self.parents.get(hist.family(row.version), set())
                | {
                    x[0]
                    for x in self.show_remote.get(row.version, {}).get("parents", [])
                }
            )
            for row in rows
        }
        self.run_requests(requests, allow=bool(allow))

    def review_dialog(self, report):
        lines = report.splitlines()
        dlg = G.Dialog(title="送信前の確認", transient_for=self, modal=True)
        dlg.set_default_size(655, 510)
        dlg.add_button("キャンセル", G.ResponseType.CANCEL)
        dlg.add_button("この内容で保存", G.ResponseType.OK)
        dlg.set_default_response(G.ResponseType.CANCEL)
        area = dlg.get_content_area()
        area.set_spacing(10)
        area.set_border_width(16)
        for text, style in [(lines[1], "heading"), ("保存先　" + lines[0], "")]:
            title = label(text, style)
            title.set_ellipsize(Pango.EllipsizeMode.NONE)
            title.set_line_wrap(True)
            title.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
            title.set_selectable(True)
            area.add(title)
        scroll = G.ScrolledWindow()
        scroll.set_vexpand(True)
        view = G.TextView(
            editable=False,
            wrap_mode=G.WrapMode.WORD_CHAR,
            left_margin=12,
            right_margin=12,
            top_margin=12,
            bottom_margin=12,
            pixels_below_lines=4,
        )
        view.get_buffer().set_text("\n".join(lines[2:]))
        scroll.add(view)
        area.add(scroll)
        dlg.show_all()
        try:
            return dlg.run() == G.ResponseType.OK
        finally:
            dlg.destroy()

    def operation_dialog(self, title, data, editable, available):
        dialog = G.Dialog(title="操作の対応と寸法", transient_for=self, modal=True)
        dialog.set_default_size(935, 570)
        dialog.add_button("閉じる", G.ResponseType.CANCEL)
        area = dialog.get_content_area()
        area.set_spacing(10)
        area.set_border_width(15)
        ops = data["operations"]
        from operation_frames import current

        linked = sum(map(current, ops))
        past = sum(bool(x.get("frame")) and not current(x) for x in ops)
        from operation_catalog import status

        copies = {str(x["index"] + 1) for x in ops if x.get("inline")}
        children = {str(x["index"] + 1) for x in ops if x.get("document")}
        pending = {
            str(x["index"] + 1)
            for x in ops
            if status(x)
            in ("パラメータのみ", "操作時点のみ", "未変換", "取込形状", "メッシュ")
        }
        if data.get("canInspect") and not data.get("fresh"):
            scan = dialog.add_button("加工の前後を照合", 1001)
            scan.set_tooltip_text(
                "Fusion の未保存の複製で操作時点の形状を照合します。大きな設計では数分かかります。"
            )
        branch = (
            dialog.add_button("組立全体で編集", 1002)
            if data.get("canUpgrade")
            else None
        )
        if branch:
            branch.set_tooltip_text(
                "受取時の全体を複製し、照合できた加工を元の部品の履歴に展開します。受取後の編集は含みません。"
            )
        total = sum(len(x["dimensions"]) for x in ops)
        area.add(label(title, "heading"))
        area.add(
            label(
                f"操作 {len(ops)} 件　SC と紐付け済み {linked} 件　過去の状態を確認 {past} 件　未照合 {len(ops) - linked - past} 件　寸法 {total} 件（ほか未確認 {len(data['unassigned'])} 件）"
            )
        )
        if data.get("localFields"):
            note = f"SC の寸法 {len(data['localFields'])} 件を編集できます。受取時の設計から別の SC を作成します。元ファイルと参照先は変更しません。"
        elif editable:
            note = "式を変更すると、取得時の F3D から別の SC を作ります。受取後の SC 編集は含みません。クラウドには送信しません。"
        elif available:
            note = "保存済みの対応を表示しています。寸法を編集するには「今回だけ Fusion の起動を許可」を選んで開き直してください。"
        else:
            note = "参照専用です。加工の再照合には「今回だけ Fusion の起動を許可」を選んでください。"
        if branch:
            note = "「組立全体で編集」で受取時の全体を複製します。確認済みの加工だけを展開します。受取後の変更は含みません。"
        elif copies:
            note = "組立内の加工は SolidCraft の履歴で編集できます。紐付け件数には配置や参照専用の操作も含まれます。"
        if data.get("fresh"):
            note = "元の F3D から全体を新たに解析します。受取後の変更は含みません。"
            if data.get("linkedSource"):
                note = "指定版と外部参照の版を照合して新しいコピーを作ります。原本と参照先には保存しません。"
            branch.set_tooltip_text(note)
        if children:
            note += "\n参照部品の履歴は「参照部品のみ」で確認できます。子部品の編集は SC に保存され、参照先には送信されません。"
        area.add(label(note, "small"))
        search = G.SearchEntry()
        search.set_placeholder_text("操作名・種類・寸法名・対応先で検索")
        bar = box()
        search.set_hexpand(True)
        filters = G.ComboBoxText()
        for item in (
            "すべての操作",
            f"組立内に展開（{len(copies)}）",
            "編集できる寸法",
            f"加工未変換（{len(pending)}）",
        ):
            filters.append_text(item)
        if children:
            filters.append_text(f"参照部品のみ（{len(children)}）")
            filters.append_text(f"参照部品の組立内編集（{len(children & copies)}）")
        filters.set_active(0)
        solidify = G.CheckButton(
            label="メッシュも照合し、確認できた形状を STEP に置換（数分）"
        )
        if data.get("canSolidify"):
            solidify.set_active(
                not any(x["type"] in ("MoveFeature", "ExtrudeFeature") for x in ops)
            )
            area.add(solidify)
        catalog = G.Button(label="全操作の対応一覧")

        def show_catalog(*_):
            from operation_catalog import audit, installed

            report = G.Dialog(
                title="Fusion の操作と SolidCraft のコマンド",
                transient_for=dialog,
                modal=True,
            )
            report.add_button("閉じる", G.ResponseType.CLOSE)
            report.set_default_size(870, 560)
            content = report.get_content_area()
            try:
                rows = audit(data, *installed(details=True))
                content.add(
                    label(
                        f"{len(rows)} 種類　件数は履歴単位です。曲線・拘束などの内訳は候補のみです。候補は変換や書き戻しを保証しません。",
                        "small",
                    )
                )
                view = G.TreeView()
                items = G.ListStore(str, int, str, str)
                for row in sorted(rows, key=lambda x: -x["count"]):
                    items.append(
                        [
                            row["type"],
                            row["count"],
                            " / ".join(f"{k} {v}" for k, v in row["states"].items()),
                            row["command"] or "—",
                        ]
                    )
                view.set_model(items)
                for i, text in enumerate(
                    ["Fusion 操作", "件数", "この設計での対応", "SC 候補"]
                ):
                    column = G.TreeViewColumn(text, G.CellRendererText(), text=i)
                    column.set_sort_column_id(i)
                    view.append_column(column)
                scroll = G.ScrolledWindow()
                scroll.set_vexpand(True)
                scroll.add(view)
                content.add(scroll)
            except Exception as exc:
                content.add(label("一覧を取得できません。" + str(exc), "small"))
            report.show_all()
            report.run()
            report.destroy()

        catalog.connect("clicked", show_catalog)
        pack(bar, search, filters, catalog)
        area.add(bar)
        store = G.ListStore(str, str, str, str, str, str, bool, str)
        rows = []
        for op in ops:
            links = op["links"] + ["加工 #" + str(v) for v in op["features"]]
            for dim in op["dimensions"] or [{}]:
                state = " / ".join(links) or "F3D のみ"
                if op.get("frame"):
                    frame = op["frame"]
                    state = " / ".join(
                        links + [frame.get("copy", "操作時点") + "　" + frame["label"]]
                    )
                if dim.get("paths"):
                    state = " / ".join(
                        "#" + str(x["feature"]) + " " + ".".join(map(str, x["path"]))
                        for x in dim["paths"]
                    )
                if dim.get("scParam"):
                    state = dim["scParam"] + (
                        "　" + state if links or dim.get("paths") else ""
                    )
                if op.get("document"):
                    state = f"参照部品・{op.get('placements', 0)} 配置　" + state
                state = status(op) + "　" + state
                name = dim.get("name", "")
                expr = dim.get("expr") or ""
                enabled = bool(
                    editable
                    and not op.get("document")
                    and (not data.get("localFields") or name in data["localFields"])
                    and name
                    and expr
                    and not op["suppressed"]
                    and not dim.get("driven")
                )
                if editable and name and not enabled and not dim.get("driven"):
                    state = "参照のみ　" + state
                if op["suppressed"]:
                    state = "抑制中"
                if dim.get("driven"):
                    state = "参照寸法"
                rows.append(
                    [
                        str(op["index"] + 1),
                        op["name"] or "—",
                        op["type"],
                        state,
                        name,
                        dim.get("role") or "",
                        enabled,
                        expr,
                    ]
                )
        for dim in data["unassigned"]:
            rows.append(
                [
                    "—",
                    dim.get("feature") or "—",
                    dim["type"],
                    "対応未確認",
                    dim["name"],
                    dim.get("role") or "",
                    False,
                    dim.get("expr") or "",
                ]
            )
        edits = {}
        action = (
            dialog.add_button("変更したコピーを作成", G.ResponseType.OK)
            if editable
            else None
        )
        if action:
            action.set_sensitive(False)
        tree = G.TreeView(model=store)
        tree.set_enable_search(False)
        tree.set_tooltip_column(3)
        for index, field in enumerate(
            ("順", "操作", "種類", "SolidCraft との対応", "寸法", "用途", "式")
        ):
            renderer = G.CellRendererText()
            renderer.set_property("ellipsize", Pango.EllipsizeMode.END)
            col = G.TreeViewColumn(field, renderer, text=index if index < 6 else 7)
            col.set_resizable(True)
            col.set_sizing(G.TreeViewColumnSizing.FIXED)
            col.set_fixed_width((46, 142, 132, 164, 67, 142, 145)[index])
            if index == 6:
                col.set_expand(True)
            tree.append_column(col)
        scroll = G.ScrolledWindow()
        scroll.set_vexpand(True)
        scroll.add(tree)
        area.add(scroll)
        bar = box()
        tag = label("寸法を選択")
        entry = G.Entry()
        entry.set_hexpand(True)
        entry.set_max_length(2048)
        entry.set_sensitive(False)
        entry.set_placeholder_text("変更する寸法を選択してください")
        pack(bar, tag, entry)
        if action:
            area.add(bar)
        current = [None]
        originals = {x[4]: x[7] for x in rows if x[6]}
        selection = tree.get_selection()

        def select(*_):
            current[0] = None
            _, it = selection.get_selected()
            enabled = it is not None and store[it][6]
            tag.set_text(store[it][4] if enabled else "参照専用")
            entry.set_sensitive(enabled)
            entry.set_text(store[it][7] if enabled else "")
            current[0] = it if enabled else None

        def changed(*_):
            it = current[0]
            if it is None:
                return
            key = store[it][4]
            value = entry.get_text().strip()
            store[it][7] = value
            if value == originals[key]:
                edits.pop(key, None)
            else:
                edits[key] = value
            if branch:
                branch.set_sensitive(not edits)
            inspect = dialog.get_widget_for_response(1001)
            if inspect:
                inspect.set_sensitive(not edits)
            action.set_sensitive(bool(edits) and all(edits.values()))
            action.set_label(f"変更したコピーを作成（{len(edits)} 件）")

        def refresh(*_):
            current[0] = None
            store.clear()
            query = search.get_text().casefold().split()
            selected = filters.get_active()
            for r in rows:
                if (
                    (selected == 1 and r[0] not in copies)
                    or (selected == 2 and not r[6])
                    or (selected == 3 and r[0] not in pending)
                    or (selected == 4 and r[0] not in children)
                    or (selected == 5 and (r[0] not in children or r[0] not in copies))
                ):
                    continue
                if all(q in " ".join(r[:6] + [r[7]]).casefold() for q in query):
                    store.append(r[:7] + [edits.get(r[4], r[7]) if r[6] else r[7]])

        entry.connect("changed", changed)
        selection.connect("changed", select)
        search.connect("search-changed", refresh)
        filters.connect("changed", refresh)
        refresh()
        dialog.show_all()
        try:
            response = dialog.run()
            if response == 1001 and not edits:
                return "inspect"
            if response == 1002 and not edits:
                if data.get("fresh"):
                    return "fresh"
                return "shapes" if solidify.get_active() else "upgrade"
            if response == G.ResponseType.OK and editable:
                return edits
        finally:
            dialog.destroy()

    def review_operations(self, *args):
        event = threading.Event()
        answer = []

        def show():
            try:
                if not self.aborted:
                    answer.append(self.operation_dialog(*args))
            except Exception as exc:
                answer.append(exc)
            finally:
                event.set()

        GLib.idle_add(show)
        event.wait()
        if answer and isinstance(answer[0], Exception):
            raise answer[0]
        return answer[0] if answer else None

    def review(self, report):
        event = threading.Event()
        answer = []

        def confirm():
            try:
                if not self.aborted:
                    answer.append(self.review_dialog(report))
            finally:
                event.set()

        GLib.idle_add(confirm)
        event.wait()
        return bool(answer and answer[0])

    def cancelled(self):
        return self.aborted

    def stop(self):
        if not self.busy or self.aborted:
            return
        self.aborted = True
        if self.veil.get_visible():
            self.activity.stopping_now()
        self.cancel.set_sensitive(False)
        self.message("現在の処理を安全に終えたところで中止します。")

    def subject(self, i):
        row, op, opts = self.requests[i]
        folder = opts if op == "workcopy" else row.folder
        if op == "refresh":
            return "Fusion Cloud", folder
        revision = opts.get("revision") if op == "past" else row.revision
        count = f"{i + 1} / {len(self.requests)}　" if len(self.requests) > 1 else ""
        version = f"　v{revision}" if revision else ""
        return count + row.name + version, folder

    def progress(self, i, total, name, message):
        start = self.start

        def show():
            if not self.busy or start != self.start:
                return
            if self.veil.get_visible():
                self.activity.update(*self.subject(i), message)
                return
            if self.aborted:
                return
            self.progressbar.set_text(f"{i + 1} / {total}　{name}　{message}")
            self.progressbar.set_tooltip_text(f"{name}　{message}")
            self.progressbar.set_show_text(True)

        GLib.idle_add(show)

    def run_requests(self, requests, allow=None):
        if not requests or self.busy:
            return
        if allow is None:
            allow = self.launch.get_active()
        self.launch.set_active(False)
        need = any(
            op in ("versions", "refresh", "past", "fresh")
            or (op == "receive" and r.state == "クラウド")
            for r, op, _ in requests
        )
        if need and not (allow or ui.fusion_running()):
            self.alert(
                "Fusion が必要です",
                "「今回だけ Fusion の起動を許可」をオンにして再度お試しください。起動や送信は行っていません。",
            )
            return
        self.aborted = False
        self.busy = True
        self.failed = []
        self.interrupted = []
        self.replay.hide()
        self.requests = requests
        start = self.start = time.monotonic()
        op = requests[0][1]
        if op == "save":
            self.cancel.show()
            self.cancel.set_sensitive(True)
            self.progressbar.set_fraction(0)
            self.progressbar.set_text("開始待ち")
            self.progressbar.set_tooltip_text(None)
            self.progressbar.set_pulse_step(0.025)
            self.progressbar.show()
            self.message("保存内容を確認中")
        else:
            title = {
                "fusion_open": "Fusion で開く準備中",
                "assembly_file": "独立 F3D を作成中",
                "operations": "操作の対応と寸法を確認中",
                "recompute": "履歴編集用コピーを作成中",
                "source": "元の F3D と参照先を保存中",
                "receive": "設計を取得中",
                "fresh": "Fusion から再取得中",
                "workcopy": "作業コピーを取得中",
                "past": "過去の版を取得中",
                "restore": "別ファイルに復元中",
                "versions": "版と参照を取得中",
                "refresh": "一覧を更新中",
                "measure": "形状を比較中",
            }[op]
            hint = (
                (
                    "変換に制限がある場合は詳細を表示します"
                    if len(requests) == 1
                    else "取得した設計はライブラリに残ります"
                )
                if op in ("receive", "workcopy", "past", "restore", "fresh")
                else "クラウドの設計は変更しません"
            )
            self.activity.start(title, *self.subject(0), hint)
            self.veil.show()
            self.activity.cancel.grab_focus()
            self.message(title)
        for w in [
            *self.outer.get_children()[:3],
            self.star,
            self.open_button,
            self.output,
            self.save_button,
        ]:
            w.set_sensitive(False)

        def tick():
            if not self.busy or self.start != start:
                return False
            self.progressbar.pulse()
            if not self.aborted:
                elapsed = int(time.monotonic() - start)
                mins, secs = divmod(elapsed, 60)
                shown = (f"{mins} 分 " if mins else "") + f"{secs} 秒経過"
                if shown != self.info.get_text():
                    self.message(shown)
            return True

        if op == "save":
            GLib.timeout_add(120, tick)

        def work():
            try:
                done, failed = view_actions.transfer(
                    self, requests, self.locations, self.local, allow
                )
            except model.Cancelled:
                done, failed = [], []
            except Exception as exc:
                done, failed = [], [(requests[0], str(exc))]
            listing, error = None, None
            if done or failed:
                self.progress(
                    len(requests) - 1,
                    len(requests),
                    requests[-1][0].name,
                    "ライブラリの表示を更新中",
                )
                try:
                    listing = model.catalogue()
                except Exception as exc:
                    error = str(exc)
            GLib.idle_add(self.finish, done, failed, listing, error)

        threading.Thread(target=work, daemon=False).start()

    def finish(self, done, failed, listing=None, error=None):
        self.activity.finish()
        self.veil.hide()
        self.busy = False
        self.cancel.hide()
        self.progressbar.hide()
        for w in [
            *self.outer.get_children()[:3],
            self.star,
            self.open_button,
            self.output,
            self.save_button,
        ]:
            w.set_sensitive(True)
        self.failed = failed
        self.replay.set_label(
            "失敗分を確認"
            if any(req[1] == "save" for req, _ in failed)
            else f"失敗した {len(failed)} 件を再試行"
        )
        self.replay.set_tooltip_text(None)
        self.replay.set_visible(bool(failed))
        for row, data in done:
            if isinstance(data, dict):
                self.show_remote[row.version] = data
        received = [path for _, path in done if isinstance(path, Path)]
        batch = self.requests[0][1] == "receive" and len(self.requests) > 1
        if listing is not None:
            self.load(listing=listing)
            if received and (batch or self.aborted) and self.requests[0][1] != "save":
                if not self.received_paths:
                    self.group.append_text("今回の受取分")
                self.received_paths = set(received)
                self.loading = True
                self.group.set_active(7)
                self.set_folder("")
                self.search.set_text("")
                self.loading = False
                self.filter(prefer=str(received[0]))
        else:
            self.detail()
        if error:
            self.alert(
                "一覧を更新できません",
                f"{len(done)} 件完了。再送せずライブラリを開き直してください。\n{error}",
            )
        if not done and not failed and self.requests[0][1] == "operations":
            self.message("変更せずに閉じました。")
            return
        if self.aborted and not failed:
            if all(
                op
                in (
                    "receive",
                    "fresh",
                    "past",
                    "refresh",
                    "versions",
                    "source",
                )
                for _, op, _ in self.requests
            ):
                self.interrupted = self.requests[len(done) :]
                if self.interrupted:
                    self.replay.set_label(
                        "再試行"
                        if len(self.requests) == 1
                        else f"残り {len(self.interrupted)} 件を再試行"
                    )
                    self.replay.set_tooltip_text(
                        "\n".join(
                            self.subject(i)[0]
                            for i in range(len(done), len(self.requests))
                        )
                    )
                    self.replay.show()
                    self.replay.grab_focus()
            if not done:
                if len(self.interrupted) == 1:
                    self.message(self.subject(0)[0] + " の取得を中止しました。")
                else:
                    self.message("中止しました。")
            elif len(done) < len(self.requests):
                self.message(f"{len(done)} 件完了。残りは中止しました。")
            elif received and not batch:
                self.message("保存済みです。自動で開く操作を中止しました。")
            else:
                self.message(f"{len(done)} 件完了")
            return
        if len(done) == 1 and isinstance(done[0][1], str):
            if self.requests[0][1] == "fusion_open":
                self.message(done[0][1])
                self.alert("Fusion で開きました", done[0][1])
                return
            if self.requests[0][1] == "assembly_file":
                self.message("独立 F3D を保存しました。")
                self.alert("独立 F3D を保存しました", done[0][1])
                return
            if self.requests[0][1] == "source":
                self.message("元の F3D 一式を保存しました。")
                self.alert("元の F3D 一式を保存しました", done[0][1])
                return
            self.alert("形状比較", done[0][1])
        if failed:
            if len(failed) == 1 and failed[0][0][1] == "save":
                key = failed[0][0][0].key
                if any(
                    r.key == key and r.rec.get("cloud", {}).get("pending")
                    for r in self.rows
                ):
                    self.retry()
                    self.alert("クラウドの照合待ち", failed[0][1])
                    return
            if len(self.requests) == 1 and failed[0][0][1] in (
                "receive",
                "fresh",
                "past",
            ):
                self.message(
                    self.subject(0)[0] + " を取得できませんでした。再試行できます。"
                )
                self.alert(
                    "設計を取得できませんでした",
                    self.subject(0)[0] + "\n" + failed[0][1],
                )
                return
            self.message(f"{len(done)} 件完了・{len(failed)} 件を確認してください")
            self.alert(
                "完了できなかった設計",
                "\n".join(r.name + "　" + e for (r, _, _), e in failed),
            )
        else:
            self.message(
                f"{len(done)} 件完了　"
                + ("残りは中止しました。" if self.aborted else "")
            )
            if not batch and len(done) == 1 and isinstance(done[0][1], Path):
                dest = done[0][1]
                target = next((r for r in self.rows if r.path == dest), None)
                if (
                    target
                    and target.f
                    and self.requests[0][1]
                    in ("receive", "fresh", "past", "operations")
                ):
                    info = model.read(target.f / "fusion.json")
                    count = info.get("inAssembly", {})
                    if count:
                        self.visit_folder(target.folder, target=target)
                        heading = f"組立内で編集できる操作　{count['confirmed']} / {count['total']} 件"
                        self.message(heading)
                        detail = "\n".join([dest.name] + info.get("warnings", []))
                        if info.get("warnings") and not self.alert(
                            heading, detail, True, open_saved=True
                        ):
                            return
                if (
                    target
                    and not (
                        target.f
                        and model.read(target.f / "fusion.json").get("inAssembly")
                    )
                    and target.display_state
                    in ("原本不足", "軽量表示", "部分変換", "精密形状", "形状のみ")
                    and self.requests[0][1] in ("receive", "fresh", "past")
                ):
                    self.visit_folder(target.folder, target=target)
                    self.message(
                        dest.name
                        + "　"
                        + target.display_state
                        + "。変換内容を確認して「開く」を押してください。"
                    )
                    return
                self.prefs = model.remember(str(dest))
                self.message(dest.name + " を開きます")
                try:
                    hist.open_sc(dest)
                except (OSError, ValueError) as exc:
                    self.alert("保存済みの SC を開けません", f"{dest}\n{exc}")
                    return
                self.hide_after_open()

    def retry(self):
        reqs = [r for r, _ in self.failed] or getattr(self, "interrupted", [])
        if not reqs or self.busy:
            return
        if any(op == "save" for _, op, _ in reqs):
            self.loading = True
            self.group.set_active(1)
            self.search.set_text("")
            self.set_folder("")
            self.loading = False
            self.require_choice = True
            self.filter(prefer=reqs[0][0].key)
            self.message(
                "保存先と「照合待ち」の設計を確認してください。自動で再送しません。"
            )
            return
        if any(
            op in ("fresh", "past", "refresh", "versions")
            or (op == "receive" and row.state == "クラウド")
            for row, op, _ in reqs
        ) and not (ui.fusion_running() or self.launch.get_active()):
            row, op, opts = reqs[0]
            target = row.folder if op == "refresh" and row.folder else row.name
            if not self.alert(
                "Fusion を起動して再試行しますか？",
                target + "\n今回だけ Fusion を起動します。",
                True,
            ):
                return
            self.run_requests(reqs, allow=True)
            return
        self.run_requests(reqs)


def main():
    req = model.button_request() if "--from-plugin" in sys.argv else dict(task="browse")
    if not req:
        return
    try:
        win = Library(req, background=True)
        win.present()
        G.main()
    except Exception as exc:
        ui.notify("Fusion Cloud を表示できません。" + str(exc)[:180])
        raise


if __name__ == "__main__":
    main()
