"""One source tree for local development and release installations."""

import os
from pathlib import Path
import shutil
import sys
import tempfile
from zipfile import ZipFile
from link import BASE, HOME, LIB

SOURCE = Path(__file__).resolve().parent
APP = LIB / "app"
ADDIN = BASE.parent / "AddIns/SolidCraftLink"
PLUGIN = HOME / ".local/share/solidcraft/plugins/fusion-library"
UNITS = HOME / ".config/systemd/user"
MODULES = """solid link library cloud_library folder_exchange version_save offline_parts
archive_index cloud_sync part_edit auto_export sync_page watch_library live_sync
design_history library_model folder_tree view_actions receive_progress ribbon
assembly external_history sketch_relations native whole migrate source_bundle history_engine operation_links operation_frames operation_catalog assembly_timeline assembly_series assembly_history linked_export assembly_shapes""".split()


def files():
    for module in MODULES:
        yield SOURCE / (module + ".py"), APP / (module + ".py")
    for name in ("SolidCraftLink.manifest", "SolidCraftLink.py", "fusion_ops.py"):
        yield SOURCE / "addin/SolidCraftLink" / name, ADDIN / name
    for name in ("solidcraft-ribbon.path", "solidcraft-ribbon.service"):
        yield SOURCE / name, UNITS / name


def deploy(link):
    for src, dst in files():
        dst.parent.mkdir(exist_ok=True, parents=True)
        with tempfile.TemporaryDirectory(dir=dst.parent) as tmp:
            staged = Path(tmp) / dst.name
            if link and dst.parent == APP:
                staged.symlink_to(src)
            else:
                shutil.copyfile(src, staged)
                staged.chmod(0o644 if dst.parent == UNITS else 0o600)
            os.replace(staged, dst)
    old = APP / "app.py"
    if old.is_file() and "SolidCraft Link" in old.read_text():
        old.unlink()


def verify():
    errors = []
    for src, dst in files():
        if (
            not dst.is_file()
            or src.read_bytes() != dst.read_bytes()
            or (dst.is_symlink() and dst.resolve() != src)
        ):
            errors.append(str(dst))
    with ZipFile(SOURCE / "plugin/FusionCloud.zip") as z:
        for name in (
            "library.wasm",
            "plugin.json",
            "browse.svg",
            "save.svg",
            "history.svg",
        ):
            installed = PLUGIN / name
            if not installed.is_file() or not (
                installed.read_bytes()
                == z.read(name)
                == (SOURCE / "plugin/package" / name).read_bytes()
            ):
                errors.append(name)
    if errors:
        raise SystemExit("導入版とソースの差分があります。\n" + "\n".join(errors))
    print("導入版と一致　Python、Fusion アドイン、リボン、サービス")
    if (APP / "ribbon.py").is_symlink():
        print("開発元", SOURCE)


if __name__ == "__main__":
    if sys.argv[1:] == ["--verify"]:
        verify()
    else:
        deploy(sys.argv[1:] == ["--link"])
