"""Retire the previous Parts Library UI without moving designs or user folders."""

import json
import os
import select
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from cloud_library import INDEX, ROOT, STATE, optional, running
from library_model import locked
from link import HOME, LIB, write

MARKERS = {
    "選択の反映待ち（約1分かかることがあります）",
    "中止しました　ひとつ上に戻ってください",
    "✓ 完了　ひとつ上に戻ってください",
    "完了できませんでした　通知をご確認ください",
    "ファイルを選択してください",
    "このままお待ちください（取得開始まで約1分）",
    "取得中…",
    "取得できませんでした　戻ってから再度開いてください",
    "✓ 作成済み　2つ上のフォルダに戻ってください",
}


def retire_folders(index, root):
    removed = 0
    for rel, action in index.get("actions", {}).items():
        folder = root / rel
        if not (
            {"pullHere", "pushHere", "refresh", "copy", "enroll", "disconnect"}
            & action.keys()
        ):
            continue
        if (
            not rel
            or folder == root
            or not folder.is_relative_to(root)
            or folder.resolve() != folder
            or not folder.is_dir()
        ):
            continue
        for child in folder.iterdir():
            if child.name in MARKERS and not child.is_symlink() and child.is_dir():
                try:
                    child.rmdir()
                except OSError:
                    pass
        try:
            folder.rmdir()
            removed += 1
        except OSError:
            pass  # A file or an unknown subfolder belongs to the user.
    return removed


def wait_for_exit():
    # A one-shot upgrade only. Wait on kernel process handles without polling.
    while True:
        result = subprocess.run(
            ["pgrep", "-u", str(os.getuid()), "-x", "solidcraft"],
            text=True,
            capture_output=True,
        )
        if result.returncode == 1:
            return
        result.check_returncode()
        for pid in result.stdout.split():
            try:
                fd = os.pidfd_open(int(pid))
            except ProcessLookupError:
                continue
            try:
                select.select([fd], [], [])
            finally:
                os.close(fd)


def detach():
    # Respect an open GUI's ownership of its preferences, including recovery data.
    path = HOME / ".local/share/solidcraft/app.ron"
    if not path.is_file() or path.is_symlink():
        return
    raw = path.read_text()
    data = json.loads(re.sub(r",\s*}$", "}", raw.strip()))
    key = "solidcraft.prefs"
    if key not in data:
        return
    saved = json.loads(data[key])
    prefs = saved.get("preferences", saved)
    if prefs.get("library_folder") != str(ROOT):
        return
    if running("solidcraft", "-x"):
        raise SystemExit(75)
    prefs.update(library_open=False, library_subfolder="", library_folder="")
    data[key] = json.dumps(saved, ensure_ascii=False)
    with tempfile.TemporaryDirectory(dir=path.parent) as tmp:
        dest = Path(tmp) / "prefs"
        # Keep the rest of the preferences file byte-for-byte intact.
        pattern = r'("solidcraft\.prefs"\s*:\s*)"(?:[^"\\]|\\.)*"'
        updated, count = re.subn(
            pattern, lambda m: m[1] + json.dumps(data[key], ensure_ascii=False), raw
        )
        if count != 1 or json.loads(re.sub(r",\s*}$", "}", updated.strip())) != data:
            raise ValueError("SolidCraft の設定形式を確認してください。")
        dest.write_text(updated)
        shutil.copymode(path, dest)
        if path.read_text() != raw or running("solidcraft", "-x"):
            raise SystemExit(75)
        shutil.copy2(path, LIB / "before-ribbon.ron")
        dest.replace(path)


def retire():
    units = HOME / ".config/systemd/user"
    for name in ("solidcraft-cloud-library", "solidcraft-cloud-queue"):
        service = units / (name + ".service")
        trigger = units / (name + ".path")
        if (
            service.is_file()
            and "/solidcraft-link/app/cloud_library.py " in service.read_text()
        ):
            subprocess.run(
                ["systemctl", "--user", "disable", "--now", trigger.name], check=True
            )
            service.unlink()
            trigger.unlink(missing_ok=True)
    desktop = HOME / ".local/share/applications/solidcraft-link.desktop"
    if desktop.is_file() and "/solidcraft-link/app/app.py" in desktop.read_text():
        desktop.unlink()
    scripts = HOME / ".local/share/nautilus/scripts/Fusion Cloud"
    if scripts.is_dir() and not scripts.is_symlink():
        for file in scripts.iterdir():
            if (
                file.is_file()
                and not file.is_symlink()
                and file.read_bytes().startswith(
                    b"#!/bin/bash\n# SolidCraftLink managed\n"
                )
            ):
                file.unlink()
        if not any(scripts.iterdir()):
            scripts.rmdir()
    with locked():
        index = optional(INDEX)
        if index.get("root") == str(ROOT) and index.get("actions"):
            shutil.copy2(INDEX, STATE / "before-ribbon.json")
            print("旧メニューの空フォルダを整理しました", retire_folders(index, ROOT))
            index.pop("actions")
            write(INDEX, index)
            try:
                detach()
            except SystemExit as exc:
                if exc.code != 75:
                    raise
                print("SolidCraft の終了後に旧パーツライブラリの表示を解除します。")
                subprocess.run(
                    [
                        "systemd-run",
                        "--user",
                        "--collect",
                        "--quiet",
                        "--unit=solidcraft-detach-legacy",
                        sys.executable,
                        "-B",
                        str(LIB / "app/migrate.py"),
                        "--detach",
                    ],
                    check=True,
                )


if __name__ == "__main__":
    if sys.argv[1:] == ["--detach"]:
        wait_for_exit()
        detach()
    else:
        retire()
