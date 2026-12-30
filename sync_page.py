"""Local, read-only view of saved designs. No server or external resources."""

from collections import Counter
from html import escape
import os
from pathlib import Path
import tempfile
import time
import zipfile
import hashlib

MARKER = "<!doctype html><!-- solidcraft-sync-v2 -->"
STYLE = """
*{box-sizing:border-box}
body{margin:0;background:#f3f5f8;color:#192937;font:14px/1.55 system-ui,sans-serif}main{max-width:1180px;margin:auto;padding:0 28px 50px}
header,nav,.tools,article,.design{display:flex;align-items:center;gap:12px}
header{height:66px;border-bottom:1px solid #d8dfe5}header b{font-size:16px;letter-spacing:.3px}header svg{background:#135955;padding:5px;border-radius:8px}
header small{margin-left:auto;color:#536475}button,input,.btn{font:inherit;color:inherit;border:1px solid #cdd7dd;background:white;border-radius:8px;padding:8px 14px}
button{cursor:pointer}button:hover,.btn:hover{border-color:#137972}h1{font-size:30px;letter-spacing:-1px;margin:26px 0 4px}p{color:#536475;margin:3px 0 20px}
.tools{justify-content:space-between;flex-wrap:wrap;margin:18px 0}input{min-width:260px;max-width:100%;padding-left:14px}nav{gap:4px;flex-wrap:wrap}
nav button{background:none;border-color:transparent;padding:7px 12px;font-size:13px}button[aria-pressed=true]{color:white;background:#164b4c}
section{background:white;border:1px solid #d9e1e7;border-radius:14px;overflow:hidden}
article{padding:14px 18px;display:grid;grid-template-columns:minmax(240px,2fr) minmax(115px,.56fr) minmax(110px,.6fr) minmax(122px,.62fr);border-top:1px solid #e6ebef;gap:16px}
article:first-child{border:none}article:hover{background:#f9fcfe}
.design>*{min-width:0}.design{min-width:0}.design img,.icon{width:78px;height:60px;flex:none;border-radius:8px;object-fit:contain;background:#ebf0f5}.icon{display:grid;place-items:center;font-weight:600;color:#47637b}
a{text-decoration:none;color:#146765}a:hover{text-decoration:underline}
strong{color:#142538;display:block;overflow-wrap:anywhere}small{font-size:12px;color:#637381;display:block;overflow-wrap:anywhere}
.badge{display:inline-block;font-size:12px;background:#e5f4ed;color:#165945;padding:5px 10px;border-radius:7px}
.error{background:#fff0e4;color:#953e0c}.busy{background:#ebf2ff;color:#164598}.paused{background:#edf0f3;color:#5c6971}
article .remote{color:#125a57;background:#ecf6f5;grid-column:1/-1;padding:8px 12px;border-radius:7px;overflow-wrap:anywhere;font-size:13px}article .remote b{margin-right:12px}article p{grid-column:1/-1;color:#973913;background:#fff6ed;padding:10px;margin:0;overflow-wrap:anywhere;border-radius:6px}
details{margin-top:15px;padding:12px 16px;background:#e5eeef;border-radius:9px}summary{cursor:pointer;color:#164b4c}
[hidden]{display:none!important}#count{padding-bottom:9px}
@media(max-width:800px){article{grid-template-columns:1fr 1fr;gap:10px}.design,article div:last-of-type{grid-column:1/-1}main{padding:0 14px}header small{display:none}header button{margin-left:auto}h1{font-size:24px}input{width:100%}}
"""
SCRIPT = """
const q=document.querySelector('input'),tabs=document.querySelectorAll('nav button'),rows=[...document.querySelectorAll('article')];
let filter=location.hash==='#cloud'?'cloud':'all';
function draw(){
 let n=0;
 rows.forEach(r=>{r.hidden=!(filter==='all'||filter===r.dataset.state||(filter==='cloud'&&r.dataset.cloud==='1'))||!r.textContent.toLowerCase().includes(q.value.trim().toLowerCase());if(!r.hidden)n++});
 tabs.forEach(b=>b.setAttribute('aria-pressed',b.dataset.filter===filter));
 document.getElementById('count').textContent=n+' 件を表示';
}
tabs.forEach(b=>b.onclick=()=>{filter=b.dataset.filter;draw()});q.oninput=draw;draw();
"""


def thumb_key(path):
    st = path.stat()
    return hashlib.sha256(
        str((path, st.st_ino, st.st_mtime_ns, st.st_size)).encode()
    ).hexdigest()


def render_if_missing(path, cache):
    """Store a preview without modifying the signed-off SC file."""
    from solid import cli
    import subprocess

    try:
        if path.is_symlink() or not path.is_file() or path.resolve() != path:
            return
        cache.mkdir(mode=0o700, exist_ok=True)
        key = thumb_key(path)
        target = cache / (key + ".png")
        if thumbnail_path(path, cache) == target:
            return
        with tempfile.TemporaryDirectory(dir=cache) as tmp:
            png = Path(tmp) / "preview.png"
            subprocess.run(
                [
                    cli(),
                    "snapshot",
                    "--in",
                    path,
                    "--out",
                    png,
                    "--width",
                    "640",
                    "--height",
                    "480",
                    "--no-axes",
                    "--no-grid",
                ],
                capture_output=True,
                timeout=100,
                check=True,
            )
            if key == thumb_key(path) and png.is_file():
                png.replace(target)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        pass


def carry_thumbnail(source, destination, sha, cache):
    """Only transfer a generated preview between byte-identical SC files."""
    from auto_export import digest

    try:
        if any(p.resolve() != p or not p.is_file() for p in (source, destination)):
            return
        origin = cache / (thumb_key(source) + ".png")
        target = cache / (thumb_key(destination) + ".png")
        if (
            not origin.is_file()
            or origin.is_symlink()
            or target.exists()
            or origin.stat().st_size > 4 * 1024**2
        ):
            return
        if digest(source) != sha or digest(destination) != sha:
            return
        if origin.stem != thumb_key(source) or target.stem != thumb_key(destination):
            return
        data = origin.read_bytes()
        if data.startswith(b"\x89PNG\r\n\x1a\n"):
            with tempfile.NamedTemporaryFile(dir=cache) as out:
                out.write(data)
                out.flush()
                os.link(out.name, target)
    except (OSError, ValueError):
        # The optional thumbnail must never invalidate a verified receipt.
        return


def thumbnail_path(path, cache):
    fallback = path.with_suffix(".png")
    if path.suffix.lower() != ".sc" or path.is_symlink():
        return fallback
    try:
        token = thumb_key(path)
        preview = cache / (token + ".png")
        if not preview.exists():
            with zipfile.ZipFile(path) as z:
                thumb = z.getinfo("cache/thumbnail.png")
                if thumb.file_size > 4 * 1024**2:
                    return fallback
                content = z.read(thumb)
            if content.startswith(b"\x89PNG") and not preview.is_symlink():
                with preview.open("xb") as file:
                    file.write(content)
        if preview.is_file():
            return preview
    except (OSError, KeyError, ValueError, zipfile.BadZipFile, RuntimeError):
        pass
    return fallback


def render(db, root, page, cache):
    if page.is_symlink():
        return
    if page.exists():
        with page.open("rb") as stream:
            if stream.read(len(MARKER)) != MARKER.encode():
                return
    cache.mkdir(exist_ok=True, mode=0o700)
    outputs = {o["path"] for o in db.get("outputs", {}).values()}
    items = {
        k: r
        for k, r in db["files"].items()
        if k not in outputs or r["state"] != "ready" or r.get("result")
    }
    counts = Counter(v["state"] for v in items.values())
    counts["cloud"] = sum(bool(r.get("cloud")) for r in items.values())
    buttons = "".join(
        f'<button data-filter="{k}">{title}　{len(items) if k == "all" else counts[k]}</button>'
        for k, title in [
            ("all", "すべて"),
            ("cloud", "クラウド"),
            ("busy", "処理中"),
            ("error", "要確認"),
            ("paused", "停止中"),
        ]
    )
    html = [
        MARKER,
        f"""<html lang="ja"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>同期状況 | Fusion Cloud</title><style>{STYLE}</style><main>
    <header><svg viewBox="0 0 24 24" width="32" height="32" fill="none" stroke="white" stroke-width="1.8"><path d="M12 2 22 7.5v10L12 23 2 17.5v-10zM2 7.5l10 5.3 10-5.3M12 13v10"/></svg><b>Fusion Cloud</b> / SolidCraft <small>{time.strftime("%m月%d日 %H:%M")} 時点</small><button onclick="location.reload()">更新</button></header>
    <h1>ライブラリの同期状況</h1>
    <p>Ctrl+S はローカル保存です。「別の設計として保存」では新しい SC で編集を続けます。「コピーを保存」では元の SC に残ります。</p>
    <details><summary>保存・取り込み・一時停止の使い方</summary>
    <ol><li>「↓ 受け取る」で設計を選びます。最新の一覧が必要なときは「一覧を更新」を押してください。</li><li>Fusion は自動起動しません。閉じている間は SC だけを保存し、送信・変換時に F3D を作ります。</li>
    <li>「↑ 送る」で保存した SC を選び、保存方法と対象の版を確認して確定します。自動送信を有効にした設計も Fusion が閉じている間は送信を保留します。</li>
    <li>「形状版」は現在の形状と対応するジョイントを再構成し、SC を埋め込みます。Fusion の元の加工履歴は引き継ぎません。</li>
    <li>F3D または F3Z をライブラリに追加すると SC を別名で作ります。</li>
    <li>ファイルマネージャーで対象を右クリックし、スクリプトから同期の停止・再開や再試行ができます。</li></ol></details>
    <div class="tools"><nav>{buttons}</nav><input type="search" aria-label="設計名・フォルダを検索" placeholder="設計名・フォルダを検索"></div><small id="count"></small><section>""",
    ]
    for rel, r in sorted(
        items.items(),
        key=lambda kv: (
            kv[1]["state"] != "busy",
            -kv[1].get("updated", 0),
            kv[0].casefold(),
        ),
    ):
        p = root / rel
        state = r["state"]
        img = thumbnail_path(p, cache)
        thumbnail = (
            f'<img loading="lazy" alt="" src="{img.as_uri()}">'
            if img.is_file() and not img.is_symlink()
            else f'<span class="icon">{escape(p.suffix[1:].upper())}</span>'
        )
        status = {
            "ready": "検証済み" if r.get("result") else "待機中",
            "error": "要確認",
            "paused": "停止中",
            "busy": r.get("step", "処理中"),
        }[state]
        dest = root / r["result"] if r.get("result") else None
        link = f'<a href="{p.parent.as_uri()}/">フォルダ ↗</a>'
        if dest and dest.is_file():
            link = f'<a href="{dest.as_uri()}">{"" if state == "ready" else "前回の"}{escape(r["label"])} ↗</a>'
        note = f"<p>{escape(r['error'])}</p>" if state == "error" else ""
        if state == "ready" and r.get("label") == "形状版":
            note = "<p>加工履歴は SC で編集できます。F3D は現在の形状と対応ジョイントを収録した独立コピーです。</p>"
        if state == "ready" and dest and not dest.is_file():
            status = "出力先を確認"
        elif state == "ready" and p.suffix.lower() != ".sc":
            status = "取込済み" if dest else "Fusion ファイル"
        if state == "ready" and r.get("localOnly"):
            status = "ローカル保存済み"
            note = "<p>クラウド未送信。送信するには「↑ 送る」で選択してください。</p>"
            if dest and dest.is_file():
                link = f'<a href="{dest.as_uri()}">前回の F3D ↗</a>'
        c = r.get("cloud")
        if c:
            status_label = (
                "手動送信"
                if c.get("manual")
                else "自動送信オン"
                if c.get("enabled") and not r.get("paused")
                else "自動送信オフ"
            )
            last = c.get("name", "")
            if c.get("manual") and last and not c.get("pending"):
                last = f"次の新版の保存先　{last} v{c.get('revision', 1)}"
            received = root / c["incoming"] if c.get("incoming") else None
            remote_link = (
                f'　<a href="{received.as_uri()}">受信した SC ↗</a>'
                if received and received.is_file()
                else ""
            )
            stamp = (
                time.strftime(" %m/%d %H:%M", time.localtime(c["checked"]))
                if c.get("checked")
                else ""
            )
            note += f'<div class="remote"><b>⇅ {status_label}</b>{escape(c["status"])}{stamp}　{escape(c["folder"])} / {escape(last)}{remote_link}</div>'
        parent = str(Path(rel).parent)
        html.append(
            f"""<article data-state="{state}" data-cloud="{int(bool(c))}"><div class="design">{thumbnail}<div><a href="{p.as_uri()}"><strong>{escape(p.name)}</strong></a><small>{escape(parent) if parent != "." else "Fusion Cloud"}</small></div></div><div>{escape(r["kind"])}</div><div><span class="badge {state}">{escape(status)}</span></div><div>{link}</div>{note}</article>"""
        )
    html.append(f"</section></main><script>{SCRIPT}</script></html>")
    with tempfile.NamedTemporaryFile(
        dir=page.parent, prefix=".status-", mode="w", delete=False
    ) as file:
        file.write("".join(html))
    os.replace(file.name, page)
