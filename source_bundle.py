"""Preserve exact-version F3Ds independently of which SC converter succeeds."""

from collections import deque
from pathlib import Path
import hashlib
import json
import os
import re
import tempfile
import xml.etree.ElementTree as ET
import zipfile

from link import LIB, read, write
from offline_parts import CACHE

STORE = LIB / "sources"
VERSION = re.compile(r"urn:adsk:[A-Za-z0-9._:-]+\?version=\d+")


def key(version):
    return hashlib.sha256(version.encode()).hexdigest()


def manifest(version):
    return STORE / (key(version) + ".json")


def summary(version):
    if version:
        try:
            data = read(manifest(version))
            if data["version"] == version and data.get("complete"):
                files = data["files"]
                if version not in files or any(
                    child not in files for v in files.values() for child in v["refs"]
                ):
                    return {}
                for record in files.values():
                    path = object_file(record["sha256"])
                    if not path.is_file() or path.is_symlink():
                        return {}
            if data["version"] == version:
                return data
        except (OSError, ValueError, KeyError):
            pass
    return {}


def cache_record(xml):
    src = xml.with_suffix("")
    if not src.is_file() or src.is_symlink() or xml.is_symlink():
        return
    root = ET.fromstring(xml.read_bytes())
    if any(
        root.findtext(".//" + k) != v
        for k, v in (
            ("CreationState", "0"),
            ("OfflineNew", "0"),
            ("copiedDesignPendingUpload", "false"),
        )
    ):
        return
    version = root.findtext(".//VersionUri")
    refs = [item.text for item in root.findall(".//relatedFileVersionUrns/*")]
    if version and all(refs):
        return version, root.findtext(".//parentFolderUrn"), refs


def index():
    result = {}
    for xml in CACHE.glob("*/W.login/F/*.f3d._xx"):
        try:
            item = cache_record(xml)
            if item:
                result.setdefault(item[0], []).append(xml)
        except (OSError, ET.ParseError):
            pass
    return result


def digest(file):
    with file.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def object_file(sha):
    if not re.fullmatch("[0-9a-f]{64}", sha):
        raise ValueError("原本の検査値が不正です。")
    return STORE / "objects" / (sha + ".f3d")


def archive_refs(path):
    # Fusion stores version URNs in UTF-16 in the file manifest. Include any
    # extra references found there even when the sidecar lists only a subset.
    import archive_index

    with zipfile.ZipFile(path) as z:
        entry = z.getinfo("Manifest.dat")
        if not 0 < entry.file_size <= 64 * 1024 * 1024:
            raise ValueError("F3D のマニフェストを確認できません。")
        if entry.compress_type == 93:
            with path.open("rb") as source:
                data = archive_index.unpack(source, entry)
        else:
            data = z.read(entry)
    return {
        v
        for offset in (0, 1)
        for v in VERSION.findall(data[offset:].decode("utf-16-le", "ignore"))
    }


def preserve(path, cancelled):
    objects = STORE / "objects"
    objects.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=objects) as tmp:
        copy = Path(tmp) / "file"
        h = hashlib.sha256()
        with path.open("rb") as src, copy.open("xb") as dst:
            while chunk := src.read(1024 * 1024):
                if cancelled():
                    from library_model import Cancelled

                    raise Cancelled()
                h.update(chunk)
                dst.write(chunk)
        sha = h.hexdigest()
        if digest(path) != sha or digest(copy) != sha:
            raise ValueError("取得中に F3D が変わりました。")
        refs = archive_refs(copy)
        dest = object_file(sha)
        if dest.is_symlink():
            raise ValueError("原本の保存場所を確認してください。")
        if not dest.exists() or digest(dest) != sha:
            copy.chmod(0o400)
            copy.replace(dest)
        return sha, refs


def capture(
    version,
    parent,
    *,
    expected=(),
    count=0,
    fetch=None,
    progress=lambda _: None,
    cancelled=lambda: False,
):
    """Caller holds the library lock. Never substitute a different revision."""
    from library_model import Cancelled
    from subprocess import SubprocessError

    errors = (
        OSError,
        ValueError,
        KeyError,
        RuntimeError,
        zipfile.BadZipFile,
        ET.ParseError,
        SubprocessError,
    )
    STORE.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        initial = read(manifest(version))
    except (ValueError, OSError):
        initial = {}
    if initial.get("parent") != parent or initial.get("version") != version:
        initial = {}
    cache = index()
    pending = deque([version])
    seen = set()
    files = {}
    missing = {}
    unknown = 0
    while pending:
        if cancelled():
            raise Cancelled()
        current = pending.popleft()
        if current in seen:
            continue
        seen.add(current)
        progress(
            f"元の F3D と参照版を照合中　{len(seen)} / {len(seen) + len(set(pending) - seen)}"
        )
        refs = set(expected) if current == version else set()
        needed = count if current == version else 0
        record = initial.get("files", {}).get(current)
        if record:
            needed = max(needed, record.get("required", 0))
            refs.update(record["refs"])
            try:
                source = object_file(record["sha256"])
                if source.is_symlink() or digest(source) != record["sha256"]:
                    record = None
            except errors:
                record = None
        reason = "指定版の F3D が手元にありません。"
        attempts = 2 if fetch else 1
        for attempt in range(attempts):
            if record:
                break
            if attempt:
                try:
                    progress(
                        f"不足している指定版を Fusion から取得中（{len(seen)} 件目）"
                    )
                    meta = fetch(current)
                    if meta["version"] != current or (
                        current == version and meta["parent"] != parent
                    ):
                        raise ValueError("要求した版または保存場所と一致しません。")
                    refs.update(meta["refs"])
                    needed = max(needed, meta["linked"])
                    cache = index()
                except errors as exc:
                    reason = str(exc)[:160]
                    break
            for xml in cache.get(current, []):
                try:
                    info = cache_record(xml)
                    if (
                        not info
                        or info[0] != current
                        or (current == version and info[1] != parent)
                    ):
                        continue
                    sha, embedded = preserve(xml.with_suffix(""), cancelled)
                    if cache_record(xml) != info:
                        raise ValueError("F3D の版が変わりました。")
                    record = dict(
                        sha256=sha, refs=sorted((embedded | set(info[2])) - {current})
                    )
                    break
                except errors as exc:
                    reason = str(exc)[:160]
        if not record:
            missing[current] = reason
        else:
            refs.update(record["refs"])
            refs.discard(current)
            files[current] = dict(
                sha256=record["sha256"], refs=sorted(refs), required=needed
            )
        unknown += max(0, needed - len(refs))
        pending.extend(sorted(refs - seen))
    report = dict(
        version=version,
        parent=parent,
        files=files,
        missing=missing,
        unknown=unknown,
        complete=bool(files) and not missing and not unknown,
    )
    write(manifest(version), report)
    return report


def describe(report):
    if not report:
        return "元の F3D は未照合です。"
    n = len(report["files"])
    if report["complete"]:
        return f"元の F3D を保管済み　参照版 {n - 1} 件"
    return f"元データが未完了　保存 {n} 件・不足 {len(report['missing']) + report['unknown']} 件"


def export_bundle(report, destination, cancelled=lambda: False):
    """Ordinary ZIP with explicit version map, never a fabricated F3Z."""
    if not report.get("complete"):
        raise ValueError(describe(report))
    if report["version"] not in report["files"] or any(
        child not in report["files"]
        for r in report["files"].values()
        for child in r["refs"]
    ):
        raise ValueError("参照先が揃っていません。")
    with tempfile.TemporaryDirectory(dir=destination.parent) as tmp:
        archive = Path(tmp) / "source.zip"
        records = {}
        with zipfile.ZipFile(archive, "x") as z:
            for version, record in report["files"].items():
                if cancelled():
                    from library_model import Cancelled

                    raise Cancelled()
                name = (
                    "design.f3d"
                    if version == report["version"]
                    else "references/" + key(version) + ".f3d"
                )
                source = object_file(record["sha256"])
                if source.is_symlink() or digest(source) != record["sha256"]:
                    raise ValueError(
                        "保管した F3D が変わりました。再取得してください。"
                    )
                records[version] = dict(record, path=name)
                z.write(source, name)
            z.writestr(
                "versions.json",
                json.dumps(dict(root=report["version"], files=records), indent=2),
            )
        with zipfile.ZipFile(archive) as z:
            for r in records.values():
                with z.open(r["path"]) as f:
                    if hashlib.file_digest(f, "sha256").hexdigest() != r["sha256"]:
                        raise ValueError("書き出した F3D の照合に失敗しました。")
        if cancelled():
            from library_model import Cancelled

            raise Cancelled()
        os.link(archive, destination)


def cloud_file(version):
    """Open the pinned file read-only in the already authorized session."""
    from link import new_project, rpc

    project = new_project()
    try:
        return rpc(
            "snapshot",
            version=version,
            project=project.name,
            sourceOnly=True,
            watchReceive=True,
        )
    finally:
        marker = project / "receive-close.json"
        if marker.is_file():
            for _ in range(10):
                if rpc("release_receive", project=project.name, timeout=30):
                    marker.unlink()
                    break
            else:
                raise RuntimeError("Fusion の参照ファイルの終了を確認できません。")
        (project / "receive.json").unlink(missing_ok=True)
        try:
            project.rmdir()
        except OSError:
            pass
