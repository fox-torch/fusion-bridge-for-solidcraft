"""Ribbon folder index and user-authorized Fusion sessions."""

from contextlib import contextmanager
import hashlib
import os
import re
from pathlib import Path
import subprocess
import time
import uuid

from library import ROOT, catalog, registered, safe, working
from link import BASE, HOME, LIB, read, rpc, write

STATE = LIB / "mirror"
INDEX = STATE / "index.json"


def optional(path):
    return read(path) if path.is_file() else {}


def directory(path):
    if (
        ".." in path.parts
        or not path.is_relative_to(ROOT)
        or path.resolve() != ROOT.parent.resolve() / path.relative_to(ROOT.parent)
    ):
        raise ValueError("ライブラリ内のリンク先には書き込めません")
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    return path


def label(name):
    return safe(name).encode()[:184].decode(errors="ignore").rstrip(". ") or "Fusion"


def mirror(refresh="*", *, on_listing=None):
    """Rebuild the ribbon tree. Only real folders belong on disk."""
    old = optional(INDEX)
    if old and old.get("root") != str(ROOT):
        raise ValueError("作業フォルダが変わりました。")
    names = old.get("names", {})
    walk = uuid.uuid4().hex
    errors = []
    stats = dict(hubs=0, projects=0, folders=0, designs=0, ready=0)
    sources = {}
    locations = {}
    seen = set()
    available = registered()
    directory(ROOT)

    def listing(online, action="catalog", **args):
        if online:
            if on_listing:
                on_listing(stats)
            try:
                data = catalog(action, True, walk=walk, **args)
                if on_listing:
                    on_listing(stats)
                return data
            except (OSError, RuntimeError, ValueError) as exc:
                errors.append(str(exc)[:300])
        return catalog(action, **args)

    def assign(parent, proposed, key):
        token = hashlib.sha256(str((str(parent), key, proposed)).encode()).hexdigest()
        name = names.get(token, proposed)
        path = parent / name
        if path in seen or path.is_symlink() or (path.exists() and not path.is_dir()):
            name = proposed + " · " + token[:9]
            path = parent / name
        if path in seen or path.is_symlink() or Path(name).name != name:
            raise ValueError("フォルダ名を確認してください " + name)
        names[token] = name
        seen.add(path)
        return directory(path)

    def visit(parent, hub, project, parents, online):
        if len(parents) > 64:
            raise ValueError("クラウド階層が深すぎます")
        data = listing(
            online,
            hub=hub,
            project=project,
            parents=parents,
            folder=parents[-1] if parents else "",
        )
        stats["folders"] += 1
        if data.get("id"):
            locations[str(parent.relative_to(ROOT))] = dict(
                hub=hub, project=project, parents=parents, id=data["id"]
            )
        for sub in data.get("folders", []):
            if sub["id"] not in parents:
                child = assign(parent, label(sub["name"]), sub["id"])
                visit(child, hub, project, parents + [sub["id"]], online)
        for item in data.get("files", []):
            version = item["id"]
            stats["designs"] += 1
            ready = next(
                (
                    working(f)
                    for f, _ in available.get(version, [])
                    if working(f).parent == parent
                ),
                None,
            )
            if ready:
                stats["ready"] += 1
                continue
            sources[version] = dict(item=item, folder=data["id"])

    hubs = listing(refresh == "*", "hubs").get("hubs", [])
    if not hubs:
        raise RuntimeError("ハブを読み込めません。ログイン状態を確認してください。")
    for h in hubs:
        hid = h["id"]
        online = refresh in ("*", hid)
        stats["hubs"] += 1
        top = assign(ROOT, label(h["name"]), hid)
        for project in listing(online, hub=hid).get("projects", []):
            stats["projects"] += 1
            project_dir = assign(top, label(project["name"]), project["id"])
            visit(project_dir, hid, project["id"], [], online)
    write(
        INDEX,
        dict(
            root=str(ROOT),
            sources=sources,
            locations=locations,
            names=names,
            stats=stats,
            errors=errors,
        ),
    )
    return stats, errors


def running(pattern, match="-f"):
    return (
        subprocess.run(
            ["pgrep", "-u", str(os.getuid()), match, pattern], stdout=subprocess.DEVNULL
        ).returncode
        == 0
    )


def fusion_running():
    return running(r"[\\/]Fusion360[.]exe($| )")


def wait_for_launch(owner):
    # A launcher may briefly replace its own process. Require repeated absence
    # after seeing Fusion, and never terminate a session that has not replied.
    seen = False
    missing = 0
    for elapsed in range(135):
        if optional(BASE / "started.json").get("owner") == owner:
            return
        if elapsed % 2 == 0:
            if fusion_running():
                seen = True
                missing = 0
            elif seen:
                missing += 1
                if missing >= 3:
                    raise RuntimeError(
                        "Fusion が接続前に終了しました。再試行してください。"
                    )
        time.sleep(1)
    raise RuntimeError("Fusion の起動またはログインを確認してください")


@contextmanager
def fusion(*, require_cloud=True, allow_start=False):
    owner = None
    if not fusion_running():
        if not allow_start:
            raise RuntimeError(
                "Fusion は起動していません。手元のデータだけを使用しています。クラウド接続にはリボンで今回の起動を許可してください。"
            )
        owner = uuid.uuid4().hex
        # Isolate the Fusion process from the short-lived watcher. If the user
        # opens a document, finishing this job must never terminate Fusion.
        subprocess.run(
            [
                "systemd-run",
                "--user",
                "--quiet",
                "--collect",
                "--property=SuccessExitStatus=99",
                "--property=TimeoutStopSec=15s",
                "--property=StandardOutput=null",
                "--property=StandardError=null",
                "--unit=solidcraft-library-fusion-" + owner,
                "--setenv=SOLIDCRAFT_LINK_SESSION=" + owner,
                HOME / ".autodesk_fusion/bin/autodesk_fusion_proton_wayland.sh",
            ],
            check=True,
        )
        wait_for_launch(owner)
    try:
        if rpc("ping", timeout=15)["offline"] and require_cloud:
            raise RuntimeError("Fusion がオフラインです")
        if owner and require_cloud:
            for _ in range(12):
                try:
                    if rpc("hubs", timeout=20)["hubs"]:
                        break
                except RuntimeError:
                    pass
                time.sleep(2)
            else:
                raise RuntimeError("ハブに接続できません")
        yield
    finally:
        if owner:
            try:
                finish_owned(owner)
            except RuntimeError:
                pass


def finish_owned(owner, grace=30):
    """Acknowledge exit only for the empty session started by this job."""
    if not re.fullmatch(r"[a-f0-9]{32}", owner):
        return
    if not rpc("quit_owned", owner=owner, timeout=8):
        return
    unit = "solidcraft-library-fusion-" + owner + ".service"
    for _ in range(grace):
        if not running(r"[\\/]Fusion360[.]exe($| )"):
            return
        time.sleep(1)
    # On Proton, ExitApplicationCommand can report success without exiting.
    # A fresh positive response from this same empty session is mandatory.
    if (
        optional(BASE / "started.json").get("owner") != owner
        or any(BASE.glob("*.req"))
        or any(BASE.glob("*.busy"))
    ):
        return
    if rpc("quit_owned", owner=owner, check_only=True, timeout=4) is True:
        # Keep the library lock until Proton releases this session. Another
        # immediate receive can otherwise attach to the exiting Wine server.
        try:
            subprocess.run(
                ["systemctl", "--user", "stop", unit], check=False, timeout=25
            )
        except subprocess.TimeoutExpired:
            pass


def notify(text):
    print(text, flush=True)
    try:
        subprocess.run(
            ["notify-send", "-a", "SolidCraft", "Fusion Cloud", text], timeout=4
        )
    except (OSError, subprocess.TimeoutExpired):
        pass
