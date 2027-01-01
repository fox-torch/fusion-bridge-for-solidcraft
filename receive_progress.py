"""GTK activity feedback shared by the ribbon and the Parts Library picker."""

import threading
import time

import gi

gi.require_version("Gtk", "3.0")
from gi.repository import Gtk, GLib, Pango


class Activity(Gtk.Box):
    def __init__(self, stop):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        css = Gtk.CssProvider()
        css.load_from_data(b"""
            .sc-activity {background-color: @theme_bg_color; padding: 20px 24px;
                          border-radius: 12px; border: 1px solid alpha(@theme_fg_color,.16);}
            .sc-activity .sc-title {font-size:18px; font-weight:700;}
            .sc-activity .sc-muted {font-size:13px;opacity:.78;}
            .sc-activity .sc-stage {font-size:14px;font-weight:600;}
            .sc-activity spinner {color: @theme_selected_bg_color;}
            .sc-activity progressbar trough, .sc-activity progressbar progress {
                min-height:5px; border-radius:3px;}
            .sc-activity button {padding:5px 16px;}
            .sc-veil {background-color:rgba(8,12,18,.48);}
        """)
        self.get_style_context().add_class("sc-activity")
        self.set_size_request(450, -1)
        self.set_halign(Gtk.Align.CENTER)
        self.set_valign(Gtk.Align.CENTER)
        self.set_hexpand(True)
        self.set_vexpand(True)
        self.source = None
        self.stopping = False

        def text(style=""):
            line = Gtk.Label(xalign=0, hexpand=True)
            line.set_ellipsize(Pango.EllipsizeMode.MIDDLE)
            line.set_max_width_chars(38)
            if style:
                line.get_style_context().add_class(style)
            return line

        header = Gtk.Box(spacing=12)
        self.spinner = Gtk.Spinner()
        self.spinner.set_size_request(24, 24)
        self.title = text("sc-title")
        self.elapsed = Gtk.Label()
        self.elapsed.get_style_context().add_class("sc-muted")
        for w in (self.spinner, self.title, self.elapsed):
            header.add(w)
        self.add(header)
        self.name = text("sc-stage")
        self.trail = text("sc-muted")
        subject = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        subject.add(self.name)
        subject.add(self.trail)
        self.add(subject)
        self.bar = Gtk.ProgressBar()
        self.bar.set_pulse_step(0.022)
        self.add(self.bar)
        self.stage = text()
        self.stage.set_ellipsize(Pango.EllipsizeMode.END)
        self.add(self.stage)
        footer = Gtk.Box(spacing=8)
        self.hint = text("sc-muted")
        self.cancel = Gtk.Button(label="中止")
        self.cancel.connect("clicked", lambda *_: stop())
        footer.add(self.hint)
        footer.add(self.cancel)
        self.add(footer)

        def style(widget):
            widget.get_style_context().add_provider(
                css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION + 1
            )
            if isinstance(widget, Gtk.Container):
                for child in widget.get_children():
                    style(child)

        style(self)
        self.css = css

    def overlay(self, parent):
        veil = Gtk.EventBox()
        veil.set_halign(Gtk.Align.FILL)
        veil.set_valign(Gtk.Align.FILL)
        veil.get_style_context().add_class("sc-veil")
        veil.get_style_context().add_provider(
            self.css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
        )
        veil.add(self)
        parent.add_overlay(veil)
        veil.set_no_show_all(True)
        self.show_all()
        return veil

    def start(self, title, name, folder, hint):
        self.finish()
        self.started = time.monotonic()
        self.stopping = False
        self.title.set_text(title)
        self.default_hint = hint
        self.set_hint(hint)
        self.cancel.set_sensitive(True)
        self.cancel.show()
        self.bar.set_fraction(0)
        self.update(name, folder, "準備しています")
        self.spinner.start()
        self.tick()
        self.source = GLib.timeout_add(110, self.tick)

    def set_hint(self, text):
        if self.hint.get_text() != text:
            self.hint.set_text(text)
            self.hint.set_tooltip_text(text)

    def update(self, name, folder, stage):
        if self.stopping:
            if (
                "ブロック" in stage
                or "本体の取得完了" in stage
                or "接続を終了中" in stage
            ):
                self.set_hint(stage)
            return
        self.changed = time.monotonic()
        self.set_hint(self.default_hint)
        for widget, value in (
            (self.name, name),
            (self.trail, folder),
            (self.stage, stage),
        ):
            widget.set_text(value)
            widget.set_tooltip_text(value)
            widget.set_visible(bool(value))

    def tick(self):
        self.bar.pulse()
        if not self.stopping and time.monotonic() - self.changed >= 12:
            stage = self.stage.get_text()
            if "起動" in stage:
                self.set_hint("Fusion のログイン画面をご確認ください")
            elif "SolidCraft で" in stage and "ボディ" in stage:
                self.set_hint(
                    "曲面を含む設計では数分かかります。中止すると計算を停止します。"
                )
            elif "参照先" in stage:
                self.set_hint("大きな設計は数分かかることがあります")
        minutes, seconds = divmod(int(time.monotonic() - self.started), 60)
        self.elapsed.set_text(f"{minutes:02d}:{seconds:02d}")
        return True

    def stopping_now(self):
        self.stopping = True
        self.cancel.set_sensitive(False)
        self.title.set_text("中止しています")
        stage = self.stage.get_text()
        if "参照先" in stage or "本体を取得中" in stage:
            reason = "Fusion の読み込みが終わり次第、設計を閉じます"
        elif "起動" in stage:
            reason = "起動の完了を待って Fusion を終了します"
        else:
            reason = "実行中の処理が終わり次第、停止します"
        self.stage.set_text(reason)
        self.set_hint(stage if "ブロック" in stage else "保存済みのファイルは残ります")
        for w in (self.stage, self.hint):
            w.set_tooltip_text(w.get_text())

    def finish(self):
        if self.source is not None:
            GLib.source_remove(self.source)
            self.source = None
        self.spinner.stop()


def folder_progress(title, name, folder, run):
    """Keep GTK on the main thread and wait for the worker before releasing its lock."""
    cancelled = threading.Event()
    if not Gtk.init_check()[0]:
        return run(lambda *_: None, cancelled.is_set)
    loop = GLib.MainLoop()
    win = Gtk.Window(title="Fusion Cloud  ·  " + title)
    win.set_position(Gtk.WindowPosition.CENTER)
    win.set_resizable(False)

    def stop(*_):
        cancelled.set()
        pane.stopping_now()
        return True

    pane = Activity(stop)
    win.add(pane)
    win.connect("delete-event", stop)
    pane.show_all()
    pane.start(title, name, folder, "SolidCraft でほかの作業を続けられます")
    result = []
    errors = []

    def update(subject, stage):
        GLib.idle_add(pane.update, subject, folder, stage)

    def work():
        try:
            result.append(run(update, cancelled.is_set))
        except BaseException as exc:
            errors.append(exc)
        finally:
            GLib.idle_add(loop.quit)

    def show():
        win.show()
        return False

    # Avoid flashing a separate window for instant local hits.
    reveal = GLib.timeout_add(250, show)
    thread = threading.Thread(target=work)
    thread.start()
    try:
        loop.run()
    finally:
        thread.join()
        pane.finish()
        if GLib.MainContext.default().find_source_by_id(reveal):
            GLib.source_remove(reveal)
        win.destroy()
    if errors:
        raise errors[0]
    return result[0]
