"""Build checked SC parts from completed Fusion downloads, without starting Fusion."""

import hashlib
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import tempfile
import xml.etree.ElementTree as ET
import zipfile

from link import HOME, LIB, new_project, read, write
from library import existing, place, safe
from solid import cli, inspect
from history_engine import compile_history

CACHE = (
    HOME
    / ".autodesk_fusion/proton_wayland/pfx/drive_c/users/steamuser/AppData/Local/Autodesk/Autodesk Fusion 360"
)


def identity(xml):
    doc = ET.fromstring(xml.read_bytes())
    if (
        doc.findtext(".//CreationState") == "0"
        and doc.findtext(".//OfflineNew") == "0"
        and doc.findtext(".//copiedDesignPendingUpload") == "false"
        and not doc.findall(".//relatedFileVersionUrns/*")
    ):
        return doc.findtext(".//VersionUri"), doc.findtext(".//parentFolderUrn")


def downloads():
    found = {}
    for xml in CACHE.glob("*/W.login/F/*.f3d._xx"):
        src = xml.with_suffix("")
        try:
            if (
                xml.is_symlink()
                or src.is_symlink()
                or not src.is_file()
                or src.stat().st_size > 3 * 1024**2
            ):
                continue
            key = identity(xml)
            if key and all(key):
                found[key] = xml
        except (OSError, ET.ParseError):
            continue
    return found


def convert_checked(args, **opts):
    # The converter launches a CLI verifier. Stop only this conversion tree on timeout.
    with subprocess.Popen(
        args,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
        **opts,
    ) as proc:
        try:
            stdout, stderr = proc.communicate(timeout=95)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.communicate()
            raise
        if proc.returncode:
            raise subprocess.CalledProcessError(proc.returncode, args, stdout, stderr)
        return json.loads(stdout)


def stage(xml, version, folder, name, work):
    source = xml.with_suffix("")
    if identity(xml) != (version, folder):
        raise ValueError("版または保存先が変更されました")
    local = work / (safe(name) + ".f3d")
    shutil.copyfile(source, local)
    if identity(xml) != (version, folder) or source.read_bytes() != local.read_bytes():
        raise ValueError("取得中に変更されました")
    return convert_archive(local, work)


def convert_archive(local, work):
    out = work / "model.sc"
    report = convert_checked(
        [
            LIB / "dutchman",
            "convert",
            local.name,
            out.name,
            "--preset",
            "full",
            "--threads",
            "1",
            "--yes",
            "--keep-axes",
            "--json",
        ],
        cwd=work,
        env=dict(os.environ, SOLIDCRAFT_CLI=str(cli()), RAYON_NUM_THREADS="1"),
    )
    # A history-free part can be used locally as a single imported solid.
    # Keep the original verifier result and never treat this as native replay.
    base_only = (
        report["verification"]["status"] == "not_applicable"
        and (report.get("history") or {}).get("total") == 0
        and (report.get("part_positions") or {}).get("total") == 0
        and report.get("mode") == "import"
        and any(
            x.get("kind") == "saved_design_replay" and x.get("status") == "complete"
            for x in report.get("verification_checks", [])
        )
    )
    parts = report.get("completeness")
    if (
        not report["ok"]
        or (not base_only and report["verification"]["status"] != "verified")
        or report.get("missing_linked_components")
        or (
            parts is not None
            and (
                parts["left_out"]
                or parts["unplaced"]
                or parts["placed_empty"]
                or parts["placed"] != parts["placements"]
            )
        )
    ):
        raise ValueError("変換結果を検証できません")
    result = json.loads(
        subprocess.run(
            [cli(), "eval", out], capture_output=True, timeout=60, check=True
        ).stdout
    )
    if (
        not result["bodies"]
        or any(t.get("error") for t in result["timeline"])
        or not all(b["closed"] for b in result["bodies"])
    ):
        raise ValueError("有効なソリッドでないか、履歴にエラーがあります")
    with zipfile.ZipFile(out) as z:
        if not z.read("cache/thumbnail.png").startswith(b"\x89PNG"):
            raise ValueError("プレビューがありません")
    _, j, _ = inspect(out)
    if j["errors"] or j["conflicts"]:
        raise ValueError("ジョイントを検証できません")
    if base_only:
        if (
            len(result["bodies"]) != 1
            or j["joints"]
            or len(result["timeline"]) != 1
            or result["timeline"][0]["type"] != "BaseFeature"
            or not result["total"]["volume_mm3"] > 0
        ):
            raise ValueError("単一の履歴なしソリッドを確認できません。")
        report["localBaseOnly"] = True
    write(work / "dutchman.json", report)
    if local != work / "input.f3d":
        local.rename(work / "input.f3d")
    return len(j["joints"])


def materialize(item, folder, trail, xml):
    with tempfile.TemporaryDirectory() as temp:
        work = Path(temp)
        mapped = stage(xml, item["id"], folder, item["name"], work)
        base_only = read(work / "dutchman.json").get("localBaseOnly", False)
        from library import ROOT

        parent = ROOT.joinpath(*trail)
        current = existing(item["id"], parent)
        if current:
            return current
        f = new_project()
        for name in ("model.sc", "input.f3d", "dutchman.json"):
            shutil.copyfile(work / name, f / name)
        timeline = compile_history(f, f / "model.sc", read(f / "dutchman.json"))
        write(
            f / "fusion.json",
            dict(
                name=item["name"] + ("（履歴なし・形状のみ）" if base_only else ""),
                version=item["id"],
                revision=item["v"],
                parent=folder,
                native=False,
                offlinePart=not base_only,
                timeline=timeline,
                localBaseOnly=base_only,
                mapped=mapped,
                sourceSHA256=hashlib.sha256((f / "input.f3d").read_bytes()).hexdigest(),
                warnings=[
                    "単一ソリッドとして取り込みました。元の形状との一致は未検証です。挿入時に向きを確認してください。"
                ]
                if base_only
                else [
                    "取得済みの同じ版を Dutchman で変換。元の履歴やジョイントの完全な再現、F3D への自動反映は保証されません。"
                ],
            ),
        )
        place(f, trail)
        return f


def replay_assembly(original, src):
    """Test the complete design before falling back to partial assembly editors."""
    import assembly
    from solid import check

    f = new_project()
    local = f / "input.f3d"
    for name in ("original.json", "dimensions.json", "targets.json", "aliases.json"):
        if (original / name).is_file():
            shutil.copyfile(original / name, f / name)
    shutil.copyfile(original / "base.f3d", local)
    convert_archive(local, f)
    model = f / "model.sc"
    result = read(f / "dutchman.json")
    out = f / "repaired.sc"
    mapping = assembly.repair(f, model, out, True)
    check(
        not mapping["missing"]
        and mapping["groups"] == len(assembly.audit_at(f)["groups"]),
        "ジョイントまたは剛性グループが未変換です。",
    )
    timeline = compile_history(f, out, result, reference=model)
    check(timeline["replayed"], "全加工を再計算できません。")
    assembly.match(out, assembly.audit_at(f), True)
    write(
        f / "source.json",
        dict(
            src,
            offlinePart=True,
            native=False,
            timeline=timeline,
            sourceSHA256=hashlib.sha256(local.read_bytes()).hexdigest(),
        ),
    )
    return assembly.register(f, out)


def editable_download(original, src):
    """Keep the Fusion baseline alongside checked full-preset SC features."""
    from link import read
    from solid import same_solids

    f = new_project()
    local = f / "input.f3d"
    shutil.copyfile(original / "base.f3d", local)
    mapped = convert_archive(local, f)
    report = read(f / "dutchman.json")
    if not any(
        x.get("status") == "mapped"
        for x in (report.get("history") or {}).get("features", [])
    ):
        raise ValueError("加工を変換できません。")
    if not same_solids(original / "baseline.sc", f / "model.sc"):
        raise ValueError("受信した形状が異なります。")
    for name in ("original.json", "dimensions.json", "targets.json"):
        if (original / name).is_file():
            shutil.copyfile(original / name, f / name)
    timeline = compile_history(
        f, f / "model.sc", report, reference=original / "baseline.sc"
    )
    write(
        f / "fusion.json",
        dict(
            name=src["name"],
            version=src["version"],
            revision=src["revision"],
            parent=src["parent"],
            native=False,
            offlinePart=True,
            timeline=timeline,
            mapped=mapped,
            sourceSHA256=hashlib.sha256(local.read_bytes()).hexdigest(),
            warnings=[],
        ),
    )
    return f


def replay_copy(original, connect, progress, cancelled):
    """Build a detached, history-only SC from the received archive, never from user edits."""
    from solid import check
    from link import rpc
    from assembly import document

    info = read(original / "fusion.json")
    check(not info.get("linked"), "外部参照を含む設計は独立した F3D にできません。")
    source = original / (
        "input.f3d" if (original / "input.f3d").exists() else "base.f3d"
    )
    check(
        source.is_file() and not source.is_symlink(), "受取時の F3D が見つかりません。"
    )
    f = new_project()
    local = f / "input.f3d"
    shutil.copyfile(source, local)
    sha = hashlib.sha256(local.read_bytes()).hexdigest()
    if source.name == "input.f3d":
        check(sha == info.get("sourceSHA256"), "受取時の F3D が変わりました。")
    progress("受取時の F3D から加工を読み込み中")
    try:
        mapped = convert_archive(local, f)
    except (subprocess.CalledProcessError, ValueError) as exc:
        raise ValueError(
            "全加工を再現できません。形状だけのコピーは作成しませんでした。"
        ) from exc
    if cancelled():
        return
    for name in ("original.json", "dimensions.json", "targets.json"):
        if (original / name).is_file():
            shutil.copyfile(original / name, f / name)
    if connect and not (
        (f / "dimensions.json").exists() and (f / "original.json").exists()
    ):
        progress("Fusion で加工ごとの寸法を照合中")
        connect(False)
        shutil.copyfile(local, f / "base.f3d")
        rpc("part_dimensions", project=f.name, withHistory=True)
    if cancelled():
        return
    progress("取込形状を外して全加工を再計算中")
    model = f / "model.sc"
    report = read(f / "dutchman.json")
    audit = read(f / "original.json") if (f / "original.json").exists() else {}
    if audit.get("occ"):
        import assembly

        repaired = f / "repaired.sc"
        mapping = assembly.repair(f, model, repaired, True)
        check(
            not mapping["missing"] and mapping["groups"] == len(audit["groups"]),
            "組立の拘束が不足しています。",
        )
        repaired.replace(model)
    check(
        bool(audit.get("occ")) == bool(document(model).get("occurrences")),
        "配置の確認には Fusion の起動を許可してください。",
    )
    reference = original / (
        "baseline.sc" if (original / "baseline.sc").exists() else "model.sc"
    )
    timeline = compile_history(f, model, report, reference=reference)
    check(
        timeline["replayed"],
        f"加工の対応は {timeline['matched']} / {timeline['total']} 件です。履歴と形状を再現できないためコピーを作成しませんでした。",
    )
    write(
        f / "fusion.json",
        dict(
            name=info["name"] + "（履歴編集用）",
            native=False,
            offlinePart=True,
            branch=True,
            origin=original.name,
            sourceSHA256=sha,
            timeline=timeline,
            mapped=mapped,
            warnings=[],
        ),
    )
    return f
