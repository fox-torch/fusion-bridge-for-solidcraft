"""Saved documents in the whole local Fusion Cloud library. No cloud writes."""

import fcntl
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
import uuid
import zipfile
from contextlib import ExitStack
from pathlib import Path

from cloud_library import STATE, INDEX, fusion, fusion_running, notify, optional
from library import ROOT, working
from link import HOME, PROJECTS, read, write
from auto_export import duplicate, bind, export, import_file, digest, kind
from solid import check

BINDING = STATE / "sync-library.json"
UNIT = "solidcraft-native-sync"
PAGE = ROOT / "同期状況.html"
EXTENSIONS = {".sc", ".f3d", ".f3z"}


def fingerprint(path):
    if path.suffix.lower() != ".sc":
        return digest(path)
    with zipfile.ZipFile(path) as z:
        model = json.loads(z.read("document.json"))
        for key in (
            "camera",
            "view",
            "selection",
            "active_component",
            "thumbnail",
            "name",
            "visibility",
            "next_component_color_index",
            "appearances",
        ):
            model.pop(key, None)
        result = hashlib.sha256(json.dumps(model, sort_keys=True).encode())
        for name in sorted(n for n in z.namelist() if n.startswith("blobs/")):
            result.update(name.encode())
            result.update(z.read(name))
    return result.hexdigest()


def validated(path):
    path = path.absolute()
    check(
        path.is_relative_to(ROOT)
        and path.resolve() == path
        and not path.is_symlink()
        and path.is_file()
        and path.suffix.lower() in EXTENSIONS,
        "Fusion Cloud 内の SC、F3D または F3Z を選択してください。",
    )
    return str(path.relative_to(ROOT))


def inventory():
    files = {}
    folders = []
    ignored = optional(INDEX).get("actions", {})
    check(
        ROOT.is_dir() and ROOT.resolve() == ROOT, "ライブラリの場所を確認してください。"
    )
    for base, dirs, names in os.walk(ROOT):
        folder = Path(base)
        dirs[:] = [
            s
            for s in dirs
            if not s.startswith(".")
            and not (folder / s).is_symlink()
            and str((folder / s).relative_to(ROOT)) not in ignored
        ]
        folders.append(folder)
        for s in names:
            path = folder / s
            if (
                s.startswith((".", "~"))
                or path.suffix.lower() not in EXTENSIONS
                or path.is_symlink()
                or not path.is_file()
            ):
                continue
            files[str(path.relative_to(ROOT))] = path
    return files, sorted(folders)


def projects():
    result = {}
    for file in PROJECTS.glob("*/library.json"):
        try:
            f = file.parent
            path = working(f)
            if path.is_relative_to(ROOT) and (f / "fusion.json").exists():
                result[str(path.relative_to(ROOT))] = f
        except (OSError, ValueError, KeyError):
            continue
    return result


def stamp(path):
    stat = path.stat()
    return [stat.st_ino, stat.st_size, stat.st_mtime_ns]


def entry(path, f=None):
    rec = dict(
        stamp=stamp(path),
        state="ready",
        kind=kind(f) if path.suffix.lower() == ".sc" else "Fusion",
        project=f.name if f else None,
    )
    try:
        rec["last"] = fingerprint(path)
    except (OSError, ValueError, KeyError, zipfile.BadZipFile) as exc:
        rec.update(state="error", error=str(exc)[:200])
    return rec


def setup():
    units = HOME / ".config/systemd/user"
    units.mkdir(parents=True, exist_ok=True)
    old = units / (UNIT + ".path")
    if old.is_file() and "solidcraft" in old.read_text().lower():
        subprocess.run(
            ["systemctl", "--user", "disable", "--now", old.name], check=True
        )
        old.unlink()
    watch = units / (UNIT + "-watch.service")
    watch.write_text("""[Unit]
Description=Monitor local SolidCraft saves in Fusion Cloud

[Service]
ExecStart=/usr/bin/python3 -B %h/.local/share/solidcraft-link/app/watch_library.py
Restart=on-failure
RestartSec=15
UMask=0077

[Install]
WantedBy=default.target
""")
    (units / (UNIT + ".service")).write_text("""[Unit]
Description=Check saved SolidCraft designs and export local Fusion copies

[Service]
Type=oneshot
ExecStart=/usr/bin/python3 -B %h/.local/share/solidcraft-link/app/live_sync.py sync
TimeoutStartSec=infinity
UMask=0077
""")
    for args in [
        ["daemon-reload"],
        ["enable", watch.name],
        ["restart", watch.name],
    ]:
        subprocess.run(["systemctl", "--user", *args], check=True)


def store(db):
    from sync_page import render

    write(BINDING, db)
    render(db, ROOT, PAGE, BINDING.parent / "sync-thumbnails")


def install():
    files, folders = inventory()
    db = optional(BINDING)
    if db.get("root") != str(ROOT):
        check(not db, "ライブラリの場所が変わりました。")
        by_path = projects()
        db = dict(root=str(ROOT), files={}, outputs={})
        for rel, path in files.items():
            db["files"][rel] = entry(path, by_path.get(rel))
    store(db)
    setup()
    print(len(db["files"]), "files in", len(folders), "folders")


def stable(path):
    for _ in range(12):
        try:
            before = stamp(path)
            time.sleep(1.2)
            if stamp(path) != before:
                continue
            key = fingerprint(path)
            if stamp(path) == before:
                return before, key
        except (OSError, zipfile.BadZipFile, KeyError):
            if not path.exists():
                raise
    raise ValueError("保存の完了を待ってから再試行してください。")


class Session:
    def __init__(self, stack, *, allow_start=False):
        self.allow_start = allow_start
        self.stack = stack
        self.active = False

    def connect(self, cloud):
        if not self.active:
            self.stack.enter_context(
                fusion(require_cloud=cloud, allow_start=self.allow_start)
            )
            self.active = True
        elif cloud:
            from link import rpc

            check(
                not rpc("ping", timeout=15)["offline"],
                "Fusion の接続を確認してください。",
            )


def match_saved_copy(rows, key):
    # Name or folder changes never authorize guessing between different designs.
    matches = {}
    for rec in rows.values():
        if rec.get("last") != key or not rec.get("project"):
            continue
        f = PROJECTS / rec["project"]
        if (f / "fusion.json").is_file():
            info = read(f / "fusion.json")
            matches[info.get("origin") or f.name] = f
    return next(iter(matches.values())) if len(matches) == 1 else None


def register_copy(src):
    from cloud_sync import location, enroll

    db = read(BINDING)
    rel = validated(src)
    scope = location(src)
    stable(src)
    new, dest = duplicate(src, projects().get(rel), syncing=True)
    row = entry(dest, new)
    enroll(dest, row, new, scope)
    db["files"][validated(dest)] = row
    store(db)
    return dest


def receive(automatic=False):
    from cloud_sync import refresh
    from cloud_library import running

    db = read(BINDING)
    check(db.get("root") == str(ROOT), "ライブラリの場所を確認してください。")
    with ExitStack() as stack:
        session = Session(stack)
        if automatic:
            if not running(r"[\\/]Fusion360[.]exe($| )") or not any(
                r.get("cloud", {}).get("enabled") and not r.get("paused")
                for r in db["files"].values()
            ):
                return 0, 0
            # A background poll must never launch Fusion.
            session.active = True
        return refresh(db, session, lambda: store(db))


def process(db, path, f, session, action=None):
    rel = validated(path)
    rows = db["files"]
    rec = rows.setdefault(rel, dict(kind=kind(f), state="ready"))
    if action == "unlink":
        check(
            not rec.get("cloud", {}).get("pending"),
            "送信結果を照合してから解除してください。",
        )
        if rec.get("cloud", {}).get("head"):
            rec["detached"] = True
        rec.pop("cloud", None)
        if (
            rec.pop("cloudError", None)
            or rec.get("state") == "error"
            and rec.get("last") == fingerprint(path)
        ):
            rec.update(state="ready")
            rec.pop("error", None)
        notify("クラウド連携を解除しました。ファイルは残ります。" + path.name)
        return
    if action == "enroll":
        from cloud_sync import enroll

        initial, key = stable(path)
        previous = rec.get("cloud", {})
        check(not previous.get("pending"), "前回の送信を照合してください。")
        if previous and not previous.get("enabled"):
            rec.pop("cloud")
        enroll(path, rec, f)
        if previous.get("received") and previous["scope"] == rec["cloud"]["scope"]:
            # Explicit local-side resolution: watch the revision the user has just compared.
            rec["cloud"]["source"] = previous["received"]
        rec.update(last=key, stamp=initial, state="ready", paused=False)
        rec.pop("error", None)
        notify("次回の保存から新規送信します。" + rel)
        return
    if action in ("copy", "shape"):
        check(path.suffix.lower() == ".sc", "SC ファイルを選択してください。")
    if action == "copy":
        stable(path)
        new, dest = duplicate(path, f)
        rows[validated(dest)] = entry(dest, new)
        notify("同じフォルダに編集用コピーを作成しました。\n" + dest.name)
        return
    if action == "pause":
        rec["paused"] = not rec.get("paused")
        rec.update(
            state="paused" if rec["paused"] else "ready",
            stamp=stamp(path) if rec["paused"] else None,
        )
        notify(
            path.name
            + (
                " の自動同期を停止しました。"
                if rec["paused"]
                else " の自動同期を再開しました。"
            )
        )
        if rec["paused"]:
            return
        action = None
    if not action and rec.get("paused"):
        rec.update(stamp=stamp(path), state="paused")
        return
    initial, key = stable(path)
    if f and path.suffix.lower() == ".sc" and not action:
        from design_history import checkpoint

        checkpoint(f, path, key, rec)
    rec.update(stamp=initial)
    if not action and key == rec.get("last"):
        rec["state"] = "ready"
        rec.pop("error", None)
        return
    if (
        not action
        and not rec.get("cloud")
        and not rec.get("detached")
        and not rec.get("last")
        and rec.get("state") == "ready"
        and f
        and (f / "model.sc").is_file()
        and fingerprint(f / "model.sc") == key
    ):
        rows[rel] = entry(path, f)
        return
    check(
        shutil.disk_usage(PROJECTS).free > 2 * 1024**3,
        "空き容量を2 GB 以上確保してから再試行してください。",
    )
    if (
        not action
        and not f
        and not rec.get("last")
        and not rec.get("cloud")
        and not rec.get("detached")
        and path.suffix.lower() == ".sc"
    ):
        match = match_saved_copy(rows, key)
        if match:
            branch, _ = duplicate(path, match, existing=True)
            rows[rel] = entry(path, branch)
            return
    if not action and path.suffix.lower() == ".sc" and not fusion_running():
        # Keep the latest local save, never trigger the desktop from a watcher.
        # Explicit send/retry builds from this file and rechecks its hash.
        if not f:
            f = bind(path)
        rec.update(
            last=key,
            project=f.name,
            kind=kind(f),
            state="ready",
            localOnly=True,
            updated=time.time(),
        )
        rec.pop("step", None)
        rec.pop("error", None)
        if rec.get("cloud", {}).get("enabled"):
            rec["cloud"].update(status="未送信・Fusion 起動後に再試行")
            notify(path.name + " をローカルに保存しました。自動送信は保留中です。")
        return
    rec.update(updated=time.time(), state="busy", step="保存内容を確認中")
    rec.pop("error", None)
    store(db)
    if path.suffix.lower() != ".sc":
        known = db["outputs"].get(key)
        if not known and path.suffix.lower() == ".f3d":
            for ptr in PROJECTS.glob("*/archive-" + key + ".json"):
                record = read(ptr)
                if record.get("designSHA256") == key:
                    src = (
                        PROJECTS
                        / record["sourceProject"]
                        / record["build"]
                        / "source.sc"
                    )
                    known = dict(
                        source=str(src),
                        sourceSHA256=record["sourceSHA256"],
                        path=rel if record["path"] == str(path) else None,
                    )
                    break
        if not action and known and known["path"] == rel:
            rows[rel] = entry(path)
            return
        new, dest, label = import_file(path, known)
        rows[validated(dest)] = entry(dest, new)
        rec["kind"] = "Fusion"
    else:
        if f is None:
            f = bind(path)
        rec.update(project=f.name, kind=kind(f))
        check(working(f) == path, "保存先が変わりました。")
        build = f / uuid.uuid4().hex
        build.mkdir(mode=0o700)
        snapshot = build / "source.sc"
        shutil.copyfile(path, snapshot)
        if stamp(path) != initial or fingerprint(snapshot) != key:
            rec.update(stamp=None)
            return

        def progress(message):
            if rec.get("step") != message:
                rec.update(step=message)
                store(db)

        notify(path.name + " を検証しています。作業を続けられます。")
        dest, label, report = export(
            f, build, session.connect, progress, action == "shape"
        )
        output = validated(dest)
        check(report["designSHA256"] == digest(dest), "出力内容が変わりました。")
        db["outputs"][report["designSHA256"]] = dict(
            source=str(snapshot), sourceSHA256=digest(snapshot), path=output
        )
        if dest.parent.name != ".solidcraft-history":
            rows[output] = entry(dest)
    rec.update(
        state="paused" if rec.get("paused") else "ready",
        last=key,
        updated=time.time(),
        result=validated(dest),
        label=label,
    )
    rec.pop("step", None)
    rec.pop("localOnly", None)
    if (
        path.suffix.lower() == ".sc"
        and rec.get("cloud", {}).get("enabled")
        and not rec.get("paused")
    ):
        from cloud_sync import publish

        link = rec["cloud"]
        if label == "形状版":
            link.update(status="形状版のため送信保留")
            raise ValueError(
                "形状版はローカルに保存しました。加工履歴の欠落を避けるため自動送信していません。"
            )
        if stamp(path) != initial:
            link.update(status="再保存されたため最新版を待機")
            return
        rec.update(state="busy", step="クラウド照合中")
        store(db)
        try:
            session.connect(True)
            publish(rec, path, dest, report, snapshot, rows, lambda: store(db))
        except Exception:
            rec.update(cloudError=True)
            link.update(
                status="送信結果を確認" if link.get("pending") else "送信待ち・再試行"
            )
            raise
        if link["enabled"]:
            rec["state"] = "ready"
            rec.pop("cloudError", None)
            rec.pop("step", None)
        return
    notify(
        label
        + " を保存しました。\n"
        + dest.name
        + (
            "\nSC の履歴を埋め込みました。Fusion の加工履歴は引き継ぎません。"
            if label == "形状版"
            else ""
        )
    )


def sync(action=None, selected=()):
    db = read(BINDING)
    check(db["root"] == str(ROOT), "ライブラリが変わりました。")
    rows = db["files"]
    targets = {validated(p) for p in selected}
    with ExitStack() as stack:
        session = Session(stack)
        for _ in range(40):
            files, _ = inventory()
            missing = rows.keys() - files.keys()
            refs = projects()
            changed = False
            for rel, path in sorted(files.items()):
                observed = None
                rec = rows.get(rel, {})
                request = action if rel in targets else None
                targets.discard(rel)
                try:
                    observed = stamp(path)
                    if (
                        not request
                        and rec.get("stamp") == observed
                        and rec.get("state") != "busy"
                    ):
                        continue
                    process(db, path, refs.get(rel), session, request)
                except Exception as exc:
                    if path.is_file() and not path.is_symlink():
                        message = str(exc).strip()[:290] or "対応していない編集です。"
                        rows.setdefault(rel, dict(kind="要確認")).update(
                            state="error",
                            stamp=observed,
                            error=message,
                            updated=time.time(),
                        )
                        notify(
                            path.name
                            + " の同期を止めました。元ファイルは変更していません。\n"
                            + message[:150]
                        )
                changed = True
                store(db)
            for rel in missing:
                del rows[rel]
                changed = True
            if not changed:
                break
            store(db)
            action = None


def main():
    STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
    command = sys.argv[1]
    if command == "status":
        subprocess.run(["xdg-open", PAGE])
        return
    with (STATE / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if command == "install":
            install()
        elif command == "sync":
            sync()
        elif command in ("receive", "poll"):
            try:
                n, failed = receive(command == "poll")
                if command == "receive":
                    notify(f"同期先 {n} 件を確認しました。要確認 {failed} 件。")
            except Exception as exc:
                if command != "poll":
                    notify(str(exc)[:220])
        elif command in ("retry", "pause", "shape", "copy", "enroll", "unlink"):
            paths = [Path(p) for p in sys.argv[2:]]
            if paths:
                if command in ("shape", "copy", "enroll", "unlink") and any(
                    path.suffix.lower() != ".sc" for path in paths
                ):
                    notify("SC ファイルを選択してください。")
                    return
                try:
                    sync(command, paths)
                except Exception as exc:
                    notify(str(exc)[:240])
                    raise


if __name__ == "__main__":
    main()
