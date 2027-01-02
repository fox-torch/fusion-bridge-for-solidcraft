"""Select the highest-fidelity route for a saved SolidCraft document."""

import hashlib
from pathlib import Path
import shutil

from assembly import document
from link import read, write, PROJECTS, new_project, LIB
from library import working, unique_copy, ensure_thumbnail, place, ROOT
from solid import check, prepare, finish, prepare_rebuild, history_spec, inspect, cli
from part_edit import plan_part, tree_spec


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def bind(path):
    f = new_project()
    shutil.copyfile(path, f / "model.sc")
    write(
        f / "fusion.json",
        dict(name=path.stem, native=False, warnings=[], localSC=True, mapped=0),
    )
    write(
        f / "library.json",
        dict(path=str(path), trail=list(path.parent.relative_to(ROOT).parts)),
    )
    return f


def duplicate(
    path,
    original=None,
    *,
    source=None,
    restored=False,
    existing=False,
    syncing=False,
    exact=False,
):
    """Branch the working file, retaining the immutable Fusion baseline."""
    info = (
        read(original / "fusion.json")
        if original
        else dict(native=False, warnings=[], localSC=True, mapped=0)
    )
    if info.get("four"):
        from whole import copy_context

        f = copy_context(original)
    else:
        f = new_project()
    if original:
        for name in (
            "input.f3d",
            "input.f3z",
            "base.f3d",
            "original.json",
            "source.json",
            "cloud-audit.json",
            "mapping.json",
            "aliases.json",
            "references.json",
            "children.json",
            "pinned-links.json",
            "mesh-index.json",
            "model.link.json",
            "dutchman.json",
            "history.json",
            "inline.json",
            "dimensions.json",
            "targets.json",
            "root.step",
            "baseline.sc",
        ):
            if (original / name).is_file() and not (f / name).exists():
                shutil.copyfile(original / name, f / name)
        if info.get("offlinePart") and not (f / "baseline.sc").exists():
            shutil.copyfile(original / "model.sc", f / "baseline.sc")
    model = f / "model.sc"
    shutil.copyfile(source or path, model)
    check(
        digest(model) == digest(source or path), "保存中です。もう一度お試しください。"
    )
    info.update(
        primary=False,
        branch=True,
        origin=info.get("origin") or (original.name if original else f.name),
    )
    write(f / "fusion.json", info)
    dest = (
        path
        if existing
        else unique_copy(
            model,
            path.with_name(
                path.stem
                + (
                    ""
                    if exact
                    else "（復元）"
                    if restored
                    else "（同期用）"
                    if syncing
                    else "（編集用）"
                )
                + ".sc"
            ),
        )
    )
    write(
        f / "library.json",
        dict(path=str(dest), trail=list(dest.parent.relative_to(ROOT).parts)),
    )
    import zipfile

    with zipfile.ZipFile(model) as z:
        if "cache/thumbnail.png" in z.namelist():
            preview = f / "preview.png"
            preview.write_bytes(z.read("cache/thumbnail.png"))
            if not dest.with_suffix(".png").exists():
                unique_copy(preview, dest.with_suffix(".png"))
    return f, dest


def kind(f):
    if not f:
        return "新規設計"
    info = read(f / "fusion.json")
    if info.get("localBaseOnly"):
        return "履歴なし・形状のみ"
    if info.get("four"):
        return "アセンブリ編集"
    if info.get("linked"):
        return "外部参照あり"
    if info.get("offlinePart"):
        return "Fusion 部品"
    if info.get("assembly"):
        return "組立・ジョイント"
    if info.get("native"):
        return "元の履歴"
    return "SolidCraft"


def export(f, b, connect, progress, force_shape=False, *, preview=False):
    src = b / "source.sc"
    info = read(f / "fusion.json")
    if info.get("four") and not force_shape:
        from whole import edits, local_parts, standalone

        from sync_page import render_if_missing
        from cloud_library import STATE

        progress("形状・ジョイントを検査中")
        job = edits(f, src)
        write(b / "edit.json", job)
        progress("プレビューを準備中")
        render_if_missing(working(f), STATE / "sync-thumbnails")
        cached = local_parts(f, b)
        progress("独立版を再構築・再読込中")
        connect(not cached)
        dest = standalone(f, b, cached=cached)
        return dest, "独立版", read(f / "whole-latest.json")
    if info.get("linked") and not force_shape:
        raise ValueError(
            "外部参照を含むため自動出力を止めました。参照先は変更していません。"
        )
    protected = (
        info.get("timeline", {}).get("replayed")
        or info.get("operationCopy")
        or (f / "inline.json").exists()
    )
    frame_history = info.get("operationFrame", {}).get("replayed", False)
    errors = []
    mode = None
    if not force_shape:
        try:
            if info.get("offlinePart"):
                plan_part(f, b)
                mode = "edit_part"
            elif info.get("native"):
                prepare(f, "patch", b)
                mode = "patch"
        except (
            ValueError,
            KeyError,
            RuntimeError,
            StopIteration,
            IndexError,
            TypeError,
        ) as exc:
            if protected:
                raise ValueError(
                    "履歴を保ったまま反映できないため送信を停止しました。" + str(exc)
                ) from exc
            errors.append(str(exc))
        check(mode or not protected, "元の履歴への書き戻しに対応していない形式です。")
        if not mode and not info.get("assembly"):
            try:
                history_spec(b, src, prepare_rebuild(b, src, False))
                mode = "history"
            except (ValueError, KeyError, RuntimeError, TypeError, IndexError) as exc:
                if frame_history:
                    raise ValueError(
                        "切り出した操作を履歴として再構成できないため送信を止めました。"
                        + str(exc)
                    ) from exc
                errors.append(str(exc))
    if mode:
        progress("元の履歴に反映中" if mode != "history" else "履歴を再構築中")
        connect(False)
        try:
            report = finish(b, mode, True)
            label = "履歴再構築" if mode == "history" else "履歴付き"
        except (ValueError, RuntimeError) as exc:
            if (
                protected
                or frame_history
                or mode not in ("edit_part", "history")
                or "応答" in str(exc)
                or "処理中" in str(exc)
            ):
                raise
            errors.append(str(exc))
            mode = None
    if not mode:
        check(
            not preview,
            "元の履歴と編集を両方確認できないため、Fusion で開く処理を止めました。",
        )
        if (b / "design.f3d").exists():
            (b / "design.f3d").rename(b / "rejected.f3d")
        progress("形状とジョイントを検査中")
        tree_spec(b)
        connect(False)
        report = finish(b, "rebuild_tree", True)
        label = "形状版"
    check(
        report.get("verified") and (b / "design.f3d").is_file(),
        "再読込を確認できません。",
    )
    report.update(
        sourceSHA256=digest(src), designSHA256=digest(b / "design.f3d"), fallback=errors
    )
    write(b / "verified.json", report)
    write(f / "latest.json", report)
    if preview:
        return b / "design.f3d", label, report
    path = working(f)
    from library import archive_path

    dest = unique_copy(
        b / "design.f3d",
        archive_path(path.with_name(path.stem + "（" + label + "）.f3d")),
    )
    return dest, label, report


def import_file(path, known=None):
    """Restore our exact checked snapshot, or convert an unrelated local archive."""
    import os
    from offline_parts import convert_checked

    if known and known.get("source"):
        src = Path(known["source"])
        check(
            src.resolve().is_relative_to(PROJECTS.resolve())
            and src.name == "source.sc"
            and digest(src) == known["sourceSHA256"],
            "保存時の SC を確認できません。",
        )
        f, dest = duplicate(path, src.parent.parent, source=src, restored=True)
        return f, dest, "保存時のSC"
    f = new_project()
    local = f / ("input" + path.suffix.lower())
    shutil.copyfile(path, local)
    sha = digest(local)
    check(sha == digest(path), "保存中のファイルです。")
    data = dict(name=path.stem, native=False, warnings=[], sourceSHA256=sha)
    model = f / "model.sc"
    result = convert_checked(
        [
            LIB / "dutchman",
            "convert",
            local.name,
            model.name,
            "--preset",
            "full",
            "--keep-axes",
            "--yes",
            "--threads",
            "2",
            "--json",
        ],
        cwd=f,
        env=dict(os.environ, SOLIDCRAFT_CLI=str(cli()), RAYON_NUM_THREADS="2"),
    )
    write(f / "dutchman.json", result)
    completeness = result.get("completeness") or {}
    check(
        result.get("ok")
        and not result.get("missing_linked_components")
        and not any(
            completeness.get(k) for k in ("left_out", "unplaced", "placed_empty")
        ),
        "参照先が足りません。参照を含む F3Z または独立 F3D を選択してください。",
    )
    verified = (result.get("verification") or {}).get("status") == "verified"
    data.update(offlinePart=verified and local.suffix == ".f3d")
    label = "変換済み" if verified else "一部変換・要確認"
    if not verified:
        data.update(name=path.stem + "（一部変換・要確認）", warnings=[label])
    _, j, _ = inspect(model)
    check(document(model).get("features"), "変換できる形状がありません。")
    data["mapped"] = len(j["joints"])
    from history_engine import compile_history

    data["timeline"] = compile_history(f, model, result)
    if data["timeline"]["replayed"]:
        label = "履歴を再計算済み"
    ensure_thumbnail(model)
    write(f / "fusion.json", data)
    dest = place(f, list(path.parent.relative_to(ROOT).parts))
    return f, dest, label
