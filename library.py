"""Version-keyed offline catalog and real files in SolidCraft's library."""

import base64
import hashlib
import json
import os
import tempfile
import re
import shutil
import zipfile
from pathlib import Path

from link import HOME, LIB, PROJECTS, read, rpc, write


def preferences():
    prefs = HOME / ".local/share/solidcraft/app.ron"
    try:
        data = json.loads(re.sub(r",\s*}$", "}", prefs.read_text().strip()))
        saved = json.loads(data["solidcraft.prefs"])
        return saved.get("preferences", saved)
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {}


def workspace_root():
    # Never follow the current SolidCraft parts browser selection.
    for name in ("sync-library.json", "index.json"):
        path = LIB / "mirror" / name
        if path.exists():
            root = Path(read(path)["root"])
            if (
                not root.is_absolute()
                or root.name != "Fusion Cloud"
                or root.resolve() != root
            ):
                raise ValueError("以前の作業フォルダの場所を確認してください。")
            return root
    return HOME / "Downloads/Fusion Cloud"


ROOT = workspace_root()
CACHE = LIB / "catalog"
CACHE.mkdir(parents=True, exist_ok=True, mode=0o700)


def cached(action, args):
    key = hashlib.sha256(
        json.dumps([action, args], sort_keys=True).encode()
    ).hexdigest()
    return CACHE / (key + (".png" if action == "thumbnail" else ".json"))


def catalog(action, online=False, *, walk=None, **args):
    p = cached(action, args)
    if online:
        data = rpc(action, **args, **({"walk": walk} if walk else {}))
        write(p, data)
        return data
    return read(p) if p.exists() else {}


def preview(version, online=False):
    p = cached("thumbnail", dict(version=version))
    if online and not p.exists():
        data = rpc("thumbnail", version=version)
        if data:
            buf = base64.b64decode(data)
            if buf.startswith(b"\x89PNG"):
                p.write_bytes(buf)
    return p


def safe(name):
    name = re.sub(r'[\x00-\x1f/\\:*?"<>|]', "_", name).strip(". ~")
    return name[:66].encode()[:218].decode(errors="ignore").rstrip(". ") or "Fusion"


def working(f):
    if not (f / "library.json").exists():
        return f / "model.sc"
    path = Path(read(f / "library.json")["path"])
    if path.suffix.lower() != ".sc" or not path.is_absolute():
        raise ValueError("ライブラリの指定が無効です。")
    return path


def archive_path(dest):
    directory = dest.parent / ".solidcraft-history"
    if directory.resolve() != directory:
        raise ValueError("履歴の保存先を確認してください。")
    directory.mkdir(mode=0o700, exist_ok=True)
    return directory / dest.name


def unique_copy(src, dest):
    # A library rescan must never see a partly written SC archive.
    with tempfile.NamedTemporaryFile(dir=dest.parent, prefix=".solidcraft-") as temp:
        with src.open("rb") as source:
            shutil.copyfileobj(source, temp)
        temp.flush()
        for n in range(1, 10000):
            p = dest if n == 1 else dest.with_stem(dest.stem + " (" + str(n) + ")")
            try:
                os.link(temp.name, p)
                return p
            except FileExistsError:
                continue
    raise FileExistsError(str(dest))


def place(f, trail):
    if (f / "library.json").exists():
        return working(f)
    info = read(f / "fusion.json")
    folder = ROOT.joinpath(*(safe(x) for x in trail))
    if not folder.resolve().is_relative_to(ROOT.resolve()):
        raise ValueError(str(folder))
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    name = safe(info["name"]) + (
        " v" + str(info["revision"]) if "revision" in info else ""
    )
    if info.get("geometryMode") == "solid" and (folder / (name + ".sc")).exists():
        name += "（精密形状）"
    dest = unique_copy(f / "model.sc", folder / (name + ".sc"))
    write(f / "library.json", dict(path=str(dest), trail=trail))
    image = f / "preview.png"
    if not image.exists():
        with zipfile.ZipFile(dest) as z:
            if "cache/thumbnail.png" in z.namelist():
                image.write_bytes(z.read("cache/thumbnail.png"))
    if image.exists():
        unique_copy(image, dest.with_suffix(".png"))
    if info.get("assembly"):
        try:
            history_sheet(f)
        except FileExistsError:
            pass
    return dest


def registered(*, originals=None):
    # A working file which switched to a new design cannot double as its source.
    from live_sync import BINDING

    db = read(BINDING) if BINDING.is_file() else {}
    records = db.get("files", {}) if db.get("root") == str(ROOT) else {}
    by_version = {}
    for file in PROJECTS.glob("*/library.json"):
        f = file.parent
        info = read(f / "fusion.json")
        if (
            (not info.get("four") or info.get("primary"))
            and not info.get("branch")
            and info.get("version")
            and working(f).is_file()
        ):
            path = working(f)
            row = (
                records.get(str(path.relative_to(ROOT)), {})
                if path.is_relative_to(ROOT)
                else {}
            )
            link = row.get("cloud", {})
            if row.get("detached") or (link.get("manual") and link.get("head")):
                if originals is not None and (f / "model.sc").is_file():
                    originals[(info["version"], path.parent)] = f
                continue
            by_version.setdefault(info["version"], []).append((f, info))
    for rows in by_version.values():
        rows.sort(key=lambda row: not row[1].get("primary"))
    return by_version


def existing(version, parent=None):
    fallback = None
    for f, info in registered().get(version, []):
        if parent and working(f).parent != parent:
            continue
        if not info.get("four"):
            return f
        if (f / "live.json").exists():
            if read(f / "live.json").get("version", 1) >= 2:
                return f
            fallback = f
            continue
        if fallback and (fallback / "live.json").exists():
            continue
        if fallback is None or (f / "extended.json").exists():
            fallback = f
    return fallback


def ensure_thumbnail(path):
    import subprocess

    from solid import cli

    with zipfile.ZipFile(path) as z:
        if (
            "cache/thumbnail.png" in z.namelist()
            or "cache/model.json" not in z.namelist()
        ):
            return
        ver = json.loads(z.read("cache/model.json"))["app"]
        doc = hashlib.sha256(z.read("document.json")).hexdigest()
    with tempfile.TemporaryDirectory() as tmp:
        png = Path(tmp) / "thumb.png"
        subprocess.run(
            [
                cli(),
                "snapshot",
                "--in",
                path,
                "--out",
                png,
                "--width",
                "512",
                "--height",
                "384",
                "--no-axes",
                "--no-grid",
            ],
            capture_output=True,
            timeout=160,
            check=True,
        )
        buf = png.read_bytes()
        meta = dict(
            app=ver,
            document=doc,
            format="solidcraft-thumbnail/2",
            payload=hashlib.sha256(buf).hexdigest(),
        )
        with zipfile.ZipFile(path, "a") as z:
            z.writestr("cache/thumbnail.json", json.dumps(meta))
            z.writestr("cache/thumbnail.png", buf)


def whole_archive(path):
    """Look up verified independent exports by content, even after renaming."""
    with path.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    for ptr in PROJECTS.glob("*/archive-" + digest + ".json"):
        record = read(ptr)
        if record["designSHA256"] == digest:
            return ptr.parent, record


def associated(path):
    if path.suffix.lower() == ".sc":
        for ptr in PROJECTS.glob("*/library.json"):
            if working(ptr.parent).resolve() == path.resolve():
                return ptr.parent
    elif path.suffix.lower() == ".f3d" and path.is_file():
        # Identify only previously verified files. No dependency on file name.
        with path.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        for report in [
            *PROJECTS.glob("*/latest.json"),
            *PROJECTS.glob("*/whole-latest.json"),
        ]:
            if (
                read(report).get("designSHA256") == digest
                and working(report.parent).is_file()
            ):
                return report.parent


def history_sheet(f):
    """Small offline companion to an assembly, with no active content or external requests."""
    from html import escape
    from urllib.parse import quote

    from assembly import audit_at

    p = working(f)
    a = audit_at(f)
    mapping = read(f / "mapping.json")
    missing = set(mapping["missing"])

    def table(title, head, rows, opened=False):
        return (
            "<details "
            + ("open" if opened else "")
            + "><summary>"
            + escape(title)
            + "　"
            + str(len(rows))
            + "</summary><table><thead><tr>"
            + "".join("<th>" + escape(x) + "</th>" for x in head)
            + "</tr></thead><tbody>"
            + "".join(
                "<tr>"
                + "".join("<td>" + escape(str(v)) + "</td>" for v in row)
                + "</tr>"
                for row in rows
            )
            + "</tbody></table></details>"
        )

    page = """<!doctype html><html lang="ja"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Fusion Cloud</title>
<style>body{font:15px/1.65 system-ui,sans-serif;background:#f1f5f8;color:#17344b;margin:4% auto;width:min(94%,1080px)}header,details{border-radius:12px;margin:12px auto;padding:18px 26px;background:white}header{display:flex;flex-wrap:wrap;gap:24px;align-items:center}img{width:220px;max-width:100%}h1{font-size:24px;margin:5px 0;overflow-wrap:anywhere}summary{font-weight:650;cursor:pointer}table{border-collapse:collapse;width:100%;font-size:14px;text-align:left;margin:12px 0}td,th{padding:8px;border-bottom:1px solid #dde7ed;overflow-wrap:anywhere}th{background:#e1ecf2;position:sticky;top:0}a,b{color:#07678e}small{color:#556a79}</style><header>"""
    with zipfile.ZipFile(p) as z:
        if "cache/thumbnail.png" in z.namelist():
            page += (
                '<img src="data:image/png;base64,'
                + base64.b64encode(z.read("cache/thumbnail.png")).decode()
                + '" alt="">'
            )
    page += "<div><b>Fusion Cloud　/　取得時の記録</b><h1>" + escape(p.stem) + "</h1>"
    page += "配置 %d　ボディ %d　SC に取り込んだジョイント %d / %d<br>" % (
        len(a["occ"]),
        a["stats"]["bodies"],
        len(mapping["mapping"]),
        len(a["joints"]),
    )
    page += (
        '<a href="'
        + quote(p.name)
        + '">SolidCraft ファイル</a>　<small>Ctrl + F で展開した表を検索</small></div></header>'
    )
    info = read(f / "fusion.json")
    for note in info["warnings"]:
        page += "<p>" + escape(note) + "</p>"
    issues = info.get("geometryCheck", {}).get("issues", [])
    if issues:
        page += table(
            "形状の要確認箇所",
            ["ボディ", "差異", "Fusion 体積（mm³）", "SolidCraft 体積（mm³）"],
            [
                [name, reason, *["—" if v is None else f"{v:.6g}" for v in (a, b)]]
                for name, reason, a, b in issues
            ],
            True,
        )
    if read(f / "fusion.json").get("four"):
        from whole import edit_fields

        page += table(
            "SolidCraft での編集項目",
            ["パラメータまたはジョイント", "元の順序", "対象", "登録時の値"],
            edit_fields(f),
            True,
        )
    history = list(a["history"])
    if (f / "inline.json").is_file():
        from assembly_timeline import machining_indices

        if (f / "children.json").is_file():
            scopes = read(f / "children.json")
            page += table(
                "参照部品の配置と履歴",
                ["部品名", "配置数", "履歴数", "組立内の配置パス"],
                [
                    (
                        x["name"],
                        len(x.get("paths", [])),
                        len(x.get("history", [])),
                        " / ".join(x.get("paths", [])) or "配置未確認",
                    )
                    for x in scopes
                ],
            )
            for scope in scopes:
                history.extend(
                    [
                        [f"{scope['name']} / {k + 1} {h[0]}", *h[1:]]
                        for k, h in enumerate(scope.get("history", []))
                    ]
                )
        operations = [
            dict(index=i, type=h[1].split("::")[-1], suppressed=h[2])
            for i, h in enumerate(history)
        ]
        bindings = {}
        for item in read(f / "inline.json")["bindings"]:
            bindings.setdefault(item["index"], []).append(item)

        def describe(index):
            rows = bindings.get(index, [])
            if not rows:
                return "個別編集未対応", "—"
            label = (
                "スケッチの曲線のみ"
                if any(row.get("geometryOnly") for row in rows)
                else "組立内の加工履歴"
            )
            if any(row.get("historical") for row in rows):
                label = "削除前の加工"
            if any(row["kind"] == "construction_plane" for row in rows):
                label = "作業平面（独立）"
            if any(r.get("fixedCurves") or r.get("fixedPoints") for r in rows):
                label += "（投影・固定箇所あり）"
            relations = max((len(r.get("relations", [])) for r in rows), default=0)
            if relations:
                label += f"　幾何拘束 {relations} 件"
            lengths = [p for r in rows for p in r.get("lengths", [])]
            if lengths:
                label += "　長さ " + "、".join(lengths)
            return label, "、".join("#" + str(row["id"]) for row in rows)

        page += table(
            "組立内の加工・スケッチ・作業平面",
            ["順序", "名称", "種類", "SolidCraft での編集", "フィーチャ ID"],
            [
                (i + 1, history[i][0], operations[i]["type"], *describe(i))
                for i in machining_indices(dict(operations=operations))
            ],
            True,
        )

    jrows = [
        (x["name"], x["type"], x["a"] or "取得不可", x["b"] or "取得不可")
        for x in a["joints"]
    ]
    if missing:
        page += table(
            "未変換のジョイント",
            ["名称", "種類", "接続 A", "接続 B"],
            [jrows[i] for i in sorted(missing)],
            True,
        )
    page += table(
        "Fusion の履歴",
        ["順序", "名称", "種類", "抑制", "状態値"],
        [
            (i + 1, h[0], h[1].split("::")[-1], "抑制" if h[2] else "", h[3])
            for i, h in enumerate(history)
        ],
        True,
    )
    if jrows:
        page += table("ジョイント", ["名称", "種類", "接続 A", "接続 B"], jrows, True)
    if a["groups"]:
        page += table(
            "剛性グループ",
            ["名称", "部品数", "配置"],
            [
                (g["name"], len(g["members"]), " / ".join(g["members"]))
                for g in a["groups"]
            ],
        )
    with p.with_suffix(".html").open("x", encoding="utf8") as out:
        out.write(page + "</html>")
