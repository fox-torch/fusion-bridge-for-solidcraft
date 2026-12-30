"""Folder navigation shared by the ribbon and its working-copy picker."""

from collections import Counter
from pathlib import PurePosixPath

import gi

gi.require_version("Gtk", "3.0")
from gi.repository import Gtk as G, Pango


def ancestors(folder):
    parts = PurePosixPath(folder).parts
    return ["/".join(parts[: i + 1]) for i in range(len(parts))]


class FolderTree(G.ScrolledWindow):
    def __init__(self, changed):
        super().__init__()
        self.set_policy(G.PolicyType.NEVER, G.PolicyType.AUTOMATIC)
        self.set_vexpand(True)
        self.set_min_content_width(172)
        self.model = G.TreeStore(str, str, str, str, int)
        self.view = G.TreeView(model=self.model, headers_visible=False)
        self.view.set_search_column(1)
        self.view.set_tooltip_column(0)
        self.view.get_style_context().add_class("folders")
        column = G.TreeViewColumn()
        icon = G.CellRendererPixbuf(xpad=4)
        column.pack_start(icon, False)
        column.add_attribute(icon, "icon-name", 2)
        name = G.CellRendererText(ellipsize=Pango.EllipsizeMode.END, ypad=5)
        column.pack_start(name, True)
        column.add_attribute(name, "text", 1)
        column.add_attribute(name, "weight", 4)
        column.set_expand(True)
        self.view.append_column(column)
        count = G.CellRendererText(xalign=1, xpad=6)
        count.set_property("scale", 0.85)
        self.view.append_column(G.TreeViewColumn("", count, text=3))
        self.add(self.view)
        self.paths = {}
        self.updating = False
        self.selection = self.view.get_selection()
        self.selection.connect("changed", self._selected)
        self.changed = changed

    def _selected(self, *_):
        if self.updating:
            return
        path = self.current()
        if path is not None:
            self.changed(path)

    def current(self):
        model, it = self.selection.get_selected()
        return model[it][0] if it else None

    def rebuild(self, locations, rows=None, *, expand=False):
        # Include intermediate nodes and empty locations, even when no design
        # in the current catalogue is directly inside them.
        expanded = {p for p, key in self.paths.items() if self.view.row_expanded(key)}
        cloud = {p for folder in locations for p in ancestors(folder)}
        counts = Counter(p for row in rows or () for p in ancestors(row.folder))
        folders = cloud | set(counts)
        hubs = {p.split("/")[0] for p in cloud}
        self.updating = True
        try:
            self.model.clear()
            self.paths.clear()

            def append(parent, path, title, icon, bold, count=""):
                it = self.model.append(
                    parent, [path, title, icon, count, 700 if bold else 400]
                )
                self.paths[path] = self.model.get_path(it)
                return it

            if rows is not None:
                append(
                    None,
                    "",
                    "すべての設計",
                    "view-grid-symbolic",
                    True,
                    f"{len(rows):,}",
                )
            items = {}
            for path in sorted(
                folders, key=lambda p: (p.split("/")[0] not in hubs, p.casefold(), p)
            ):
                parent, _, title = path.rpartition("/")
                if path not in cloud:
                    icon = "folder" if parent else "computer-symbolic"
                elif not parent and path not in locations:
                    icon = "folder-remote"
                else:
                    icon = "folder"
                items[path] = append(
                    items.get(parent),
                    path,
                    title,
                    icon,
                    not parent,
                    f"{counts[path]:,}" if rows is not None and not parent else "",
                )
            for p, key in self.paths.items():
                if expand or p in expanded or (not expanded and "/" not in p):
                    self.view.expand_row(key, False)
        finally:
            self.updating = False

    def choose(self, folder, *, reveal=True):
        key = self.paths[folder]
        self.updating = True
        try:
            self.view.expand_to_path(key)
            self.view.expand_row(key, False)
            self.selection.select_path(key)
            if reveal:
                self.view.scroll_to_cell(key, None, True, 0.54, 0)
            else:
                self.view.scroll_to_cell(key, None, False, 0, 0)
        finally:
            self.updating = False
