"""Read-only index for the SolidCraft ribbon. The network is only used on explicit actions."""

from dataclasses import dataclass, field
from pathlib import Path
from collections import defaultdict
import time
import fcntl
from contextlib import contextmanager
import re
import cloud_library as ui
import live_sync as sync
import library
import source_bundle
from design_history import family, clean, references
from link import read, write, PROJECTS
from solid import check
from offline_parts import downloads


@dataclass
class Design:
    folder: str
    name: str
    version: str = ""
    revision: int = 0
    state: str = ""
    path: Path | None = None
    f: Path | None = None
    rec: dict = field(default_factory=dict)
    latest: dict = field(default_factory=dict)
    refs: list = field(default_factory=list)
    stamp: float = 0
    cached_versions: list = field(default_factory=list)
    fidelity: str = ""
    linked: int = 0
    can_recompute: bool = False
    linked_timeline: bool = False

    @property
    def display_state(self):
        if self.state not in ("取得済み", "形状のみ", "版未確認", "クラウド"):
            return self.state
        report = source_bundle.summary(self.version)
        if report and not report.get("complete"):
            return "原本不足"
        if self.state == "クラウド":
            return "原本あり" if report else self.state
        return self.fidelity or ("SC あり" if self.state == "取得済み" else self.state)

    @property
    def key(self):
        return str(self.path) if self.path else self.folder + "/" + family(self.version)

    @property
    def badge(self):
        latest = self.latest.get("v", 0)
        return (f"v{self.revision}" if self.revision else "—") + (
            f" → v{latest}" if latest > self.revision and self.revision else ""
        )


def args(scope):
    return dict(
        hub=scope["hub"],
        project=scope["project"],
        parents=scope["parents"],
        folder=scope["parents"][-1] if scope["parents"] else "",
    )


def catalogue():
    db = read(sync.BINDING)
    index = read(ui.INDEX)
    check(
        index["root"] == db["root"] == str(sync.ROOT),
        "ライブラリの場所を確認してください。",
    )
    locations = index["locations"]
    local = downloads()
    result = []
    remote = {}
    known = set()
    parents = defaultdict(set)
    cached = defaultdict(dict)
    for receipt in PROJECTS.glob("*/receipt.json"):
        try:
            a = read(receipt)
            version = a["version"]
            remote_data = read(receipt.parent / "remote.json")
            path = receipt.parent / "embedded.sc"
            if (
                not remote_data.get("verified")
                or remote_data["version"] != version
                or not path.is_file()
                or path.resolve() != path
                or not a["sourceSHA256"]
            ):
                continue
            rev = int(remote_data["revision"])
            cached[family(version), a["scope"]["id"]][rev] = (
                version,
                path,
                a["sourceSHA256"],
                a["scope"],
            )
        except (ValueError, OSError, KeyError, TypeError):
            continue
    for folder, scope in locations.items():
        data = library.catalog("catalog", **args(scope))
        if data.get("id") == scope["id"]:
            for item in data["files"]:
                remote[folder, family(item["id"])] = item
    for rel, f in sync.projects().items():
        path = sync.ROOT / rel
        if not path.is_file() or path.resolve() != path:
            continue
        rec = db["files"].get(rel, {})
        folder = str(Path(rel).parent)
        info = read(f / "fusion.json")
        link = rec.get("cloud", {})
        detached = rec.get("detached") or info.get("branch")
        ver = (
            link.get("head")
            or link.get("tip", {}).get("version")
            or ("" if detached else info.get("version"))
            or ""
        )
        rev = link.get("revision") or (info.get("revision") if ver else 0) or 0
        name = link.get("name") or path.stem
        if not link.get("name") and rev:
            name = re.sub(r" v" + str(rev) + "$", "", name)
        item = remote.get((folder, family(ver)), {})
        refs = references(f) if not link.get("head") else []
        for child, _, id_ in [] if detached else refs:
            parents[family(id_)].add(clean(name))
        if ver:
            known.add((folder, ver))
        changed = rec.get("localOnly") or rec.get("stamp") != sync.stamp(path)
        if link.get("sentModel") and rec.get("last"):
            changed = changed or link["sentModel"] != rec["last"]
        elif rec.get("result") and not link.get("sha"):
            changed = True
        if link.get("pending"):
            state = "照合待ち"
        elif link.get("incoming") or (item.get("v", 0) > rev and rev):
            state = "競合" if changed or rec.get("state") == "error" else "更新あり"
        elif rec.get("state") == "error":
            state = "要確認"
        elif rec.get("state") == "busy":
            state = "処理中"
        elif changed:
            state = "未送信"
        elif info.get("localBaseOnly"):
            state = "形状のみ"
        elif not ver:
            state = "ローカル"
        elif not item:
            state = "版未確認"
        else:
            state = "送信済み" if link.get("sha") else "取得済み"
        mode = info.get("geometryMode")
        coverage = info.get("inAssembly")
        if coverage and coverage.get("total"):
            fidelity = f"加工等 {coverage['confirmed']}/{coverage['total']}"
            if info.get("geometryCheck", {}).get("issues") or mode == "mixed":
                fidelity += "・形状要確認"
        elif mode == "mesh" or any(
            "軽量メッシュ" in str(w) for w in info.get("warnings", [])
        ):
            fidelity = "軽量表示"
        elif mode == "solid":
            fidelity = "精密形状"
        elif info.get("localBaseOnly"):
            fidelity = "形状のみ"
        elif info.get("timeline", {}).get("replayed"):
            fidelity = f"履歴再計算 {info['timeline']['matched']}件"
        elif info.get("warnings") or info.get("offlinePart"):
            fidelity = "部分変換"
        else:
            fidelity = ""
        result.append(
            Design(
                folder,
                clean(name),
                ver,
                rev,
                state,
                path,
                f,
                rec,
                item,
                refs,
                path.stat().st_mtime,
                fidelity=fidelity,
                linked_timeline=bool(info.get("linkedTimeline")),
                can_recompute=bool(
                    not info.get("linked")
                    and not info.get("inAssembly")
                    and not link.get("head")
                    and not link.get("pending")
                    and not info.get("localBaseOnly")
                    and (
                        not info.get("timeline", {}).get("replayed")
                        or not (f / "dimensions.json").is_file()
                    )
                    and (
                        (f / "base.f3d").is_file()
                        or (info.get("sourceSHA256") and (f / "input.f3d").is_file())
                    )
                ),
                linked=(len(refs) or int(info.get("linked") or 0))
                if not link.get("head")
                else 0,
            )
        )
    paths = {d.path for d in result}
    for rel, rec in db["files"].items():
        path = sync.ROOT / rel
        if (
            path.suffix.lower() == ".sc"
            and path not in paths
            and path.is_file()
            and path.resolve() == path
            and path.is_relative_to(sync.ROOT)
        ):
            result.append(
                Design(
                    str(Path(rel).parent),
                    path.stem,
                    state="ローカル",
                    path=path,
                    rec=rec,
                    stamp=path.stat().st_mtime,
                )
            )
    for (folder, _), item in remote.items():
        if (folder, item["id"]) in known:
            continue
        key = item["id"], locations[folder]["id"]
        sources = cached.get((family(item["id"]), locations[folder]["id"]), {})
        snapshots = [
            (f"v{rev}", file, sha)
            for rev, (version, file, sha, scope) in sorted(
                sources.items(), reverse=True
            )
            if scope == locations[folder]
            and (rev < item["v"] or (rev == item["v"] and version == item["id"]))
        ]
        if not snapshots or snapshots[0][0] != f"v{item['v']}":
            snapshots = []
        state = (
            "手元に SC" if snapshots else "手元に F3D" if key in local else "クラウド"
        )
        result.append(
            Design(
                folder,
                clean(item["name"]),
                item["id"],
                item["v"],
                state,
                latest=item,
                cached_versions=snapshots,
            )
        )
    return result, locations, parents, local


def scope_for(row, locations):
    scope = locations.get(row.folder)
    check(
        scope and scope == read(ui.INDEX)["locations"].get(row.folder),
        "クラウドの保存先を確認してください。",
    )
    check(
        (sync.ROOT / row.folder).resolve() == sync.ROOT / row.folder,
        "フォルダが変わりました。",
    )
    return scope


class Cancelled(Exception):
    pass


@contextmanager
def locked(cancelled=lambda: False, waiting=None):
    with (ui.STATE / "lock").open("a") as lock:
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if cancelled():
                    raise Cancelled()
                if waiting:
                    waiting()
                    waiting = None
                time.sleep(0.15)
        yield lock


def button_request():
    event = Path.home() / ".local/share/solidcraft/plugin-user-data/fusion-library.json"
    if not event.is_file() or event.is_symlink() or event.stat().st_size > 65536:
        return
    marker = ui.STATE / "last-click.json"
    request = read(event).get("request", {})
    if request.get("task") not in ("save", "history", "browse"):
        return
    tag = dict(seq=request.get("seq"), time=event.stat().st_mtime_ns)
    if tag == ui.optional(marker) or time.time() - event.stat().st_mtime > 45:
        return
    write(marker, tag)
    return request


def preferences():
    return ui.optional(ui.STATE / "browser.json")


def remember(key, star=False):
    path = ui.STATE / "browser.json"
    with (ui.STATE / "browser.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        p = preferences()
        if star:
            stars = set(p.get("star", []))
            p["star"] = sorted(stars ^ {key})
        else:
            p["recent"] = [key] + [x for x in p.get("recent", []) if x != key][:39]
        write(path, p)
        return p
