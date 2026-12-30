import json
import os
import re
import runpy
import threading
import time
import traceback
from pathlib import Path

import adsk.core
import adsk.fusion

EVENT = "solidcraft.link.71ae2caa"
HERE = Path(__file__).resolve().parent
BASE = HERE.parents[1] / "SolidCraftLinkData"
handler = event = stopping = thread = None


def write(path, obj):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(
        json.dumps(obj, ensure_ascii=False, allow_nan=False), encoding="utf8"
    )
    os.replace(tmp, path)


class Receive(adsk.core.CustomEventHandler):
    busy = False
    walk_cache = {}
    pending_closes = {}
    idle_since = time.monotonic()
    owner = os.getenv("SOLIDCRAFT_LINK_SESSION", "")

    def notify(self, args):
        ident = args.additionalInfo
        if ident == "idle":
            if (
                self.busy
                or not self.owner
                or time.monotonic() - self.idle_since < 120
                or any(BASE.glob("*.req"))
            ):
                return
            self.idle_since = time.monotonic()
            try:
                dispatch = runpy.run_path(str(HERE / "fusion_ops.py"))["dispatch"]
                dispatch(
                    adsk.core.Application.get(),
                    BASE,
                    dict(action="quit_owned", owner=self.owner),
                )
            except Exception:
                (BASE / "idle.log").write_text(traceback.format_exc(), encoding="utf8")
            return
        if self.busy or not re.fullmatch("[0-9a-f]{32}", ident):
            return
        request = BASE / (ident + ".req")
        running = request.with_suffix(".busy")
        if not request.exists():
            return
        self.busy = True
        try:
            request.rename(running)
            payload = json.loads(running.read_text(encoding="utf8"))
            if time.time() - payload["time"] > 45:
                raise RuntimeError("要求が期限切れです。もう一度操作してください。")
            app = adsk.core.Application.get()
            if payload["action"] == "ping":
                out = dict(version=app.version, offline=app.isOffLine)
            else:
                # Only load the module installed next to this add-in.
                walk = payload.get("walk")
                if (
                    walk != getattr(self, "last_walk", None)
                    or len(self.walk_cache) > 4096
                ):
                    self.walk_cache.clear()
                self.last_walk = walk
                dispatch = runpy.run_path(
                    str(HERE / "fusion_ops.py"),
                    init_globals={
                        "walk_cache": self.walk_cache,
                        "pending_closes": self.pending_closes,
                    },
                )["dispatch"]
                out = dispatch(app, BASE, payload)
            write(request.with_suffix(".res"), {"result": out})
        except Exception as exc:
            write(
                request.with_suffix(".res"),
                dict(error=str(exc), detail=traceback.format_exc()),
            )
        finally:
            running.unlink(missing_ok=True)
            self.idle_since = time.monotonic()
            self.busy = False


def watch(app, done):
    while not done.wait(0.45):
        try:
            if (
                handler.owner
                and not handler.busy
                and time.monotonic() - handler.idle_since >= 120
            ):
                app.fireCustomEvent(EVENT, "idle")
            for job in BASE.glob("*.req"):
                app.fireCustomEvent(EVENT, job.stem)
        except Exception:
            if not done.is_set():
                (BASE / "watch.log").write_text(traceback.format_exc(), encoding="utf8")


def run(context):
    global handler, event, stopping, thread
    BASE.mkdir(exist_ok=True)
    try:
        app = adsk.core.Application.get()
        handler = Receive()
        event = app.registerCustomEvent(EVENT)
        event.add(handler)
        stopping = threading.Event()
        thread = threading.Thread(target=watch, args=(app, stopping), daemon=True)
        thread.start()
        write(
            BASE / "started.json",
            dict(
                time=time.time(),
                version=app.version,
                owner=os.getenv("SOLIDCRAFT_LINK_SESSION", ""),
            ),
        )
    except Exception:
        (BASE / "startup.log").write_text(traceback.format_exc(), encoding="utf8")


def stop(context):
    if stopping:
        stopping.set()
    if thread:
        thread.join(1.5)
    if event:
        event.remove(handler)
        adsk.core.Application.get().unregisterCustomEvent(EVENT)
