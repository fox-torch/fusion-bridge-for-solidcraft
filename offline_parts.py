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
        write(
            f / "fusion.json",
            dict(
                name=item["name"] + ("（履歴なし・形状のみ）" if base_only else ""),
                version=item["id"],
                revision=item["v"],
                parent=folder,
                native=False,
                offlinePart=not base_only,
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
    write(
        f / "fusion.json",
        dict(
            name=src["name"],
            version=src["version"],
            revision=src["revision"],
            parent=src["parent"],
            native=False,
            offlinePart=True,
            mapped=mapped,
            sourceSHA256=hashlib.sha256(local.read_bytes()).hexdigest(),
            warnings=[],
        ),
    )
    return f
