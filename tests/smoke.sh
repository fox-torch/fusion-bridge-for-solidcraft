#!/usr/bin/env bash
# Real SolidCraft CLI in a disposable user profile, no host services or Fusion.
set -euo pipefail
cd "$(dirname "$0")/.."
image=$(realpath "${1:?Specify the path to the SolidCraft AppImage}")
tmp=$(mktemp -d)
trap 'rm -rf -- "$tmp"' EXIT
mkdir -p "$tmp/bin" "$tmp/home"
cat > "$tmp/bin/systemctl" <<'STUB'
#!/bin/bash
echo "$@" >> "$HOME/service-calls"
STUB
chmod +x "$tmp/bin/systemctl"
env -i PATH="$tmp/bin:/usr/bin:/bin" HOME="$tmp/home" LANG=C.UTF-8 SOLIDCRAFT_APPIMAGE="$image" /bin/bash -euo pipefail <<'TEST'
test "$(realpath "$(command -v systemctl)")" = "$(realpath "$HOME/../bin/systemctl")"
test "$(python3 -c 'from pathlib import Path;print(Path.home())')" = "$HOME"
api="$HOME/.autodesk_fusion/proton_wayland/pfx/drive_c/users/steamuser/AppData/Roaming/Autodesk/Autodesk Fusion 360/API"
mkdir -p "$api" "$HOME/.autodesk_fusion/bin"
ln -s /usr/bin/false "$HOME/.autodesk_fusion/bin/autodesk_fusion_proton_wayland.sh"
base="$HOME/.local/share/solidcraft-link"
bash install.sh --check
test ! -e "$base"
bash install.sh --offline
bash install.sh --verify
test -f "$api/AddIns/SolidCraftLink/SolidCraftLink.py"
test -f "$HOME/.config/systemd/user/solidcraft-ribbon.path"
grep -q 'enable --now .*solidcraft-ribbon.path' "$HOME/service-calls"
export PYTHONPATH="$base/app"
python3 -B tests/regression.py
python3 -B tests/test_sources.py
python3 -B tests/test_history.py
python3 -B tests/test_operation_links.py
python3 -B tests/test_assembly_timeline.py
python3 -B tests/test_assembly_series.py
python3 -B -m unittest discover -s tests -p test_assembly_history.py
python3 -B -m unittest discover -s tests -p test_design_workflow.py
python3 -B -m unittest discover -s tests -p test_external_history.py
xvfb-run -a python3 -B tests/first_run.py
cp "$base/mirror/index.json" "$HOME/before"
bash install.sh --offline
cmp "$HOME/before" "$base/mirror/index.json"
echo "PASS - install, first connection, folder tree, reinstall"
TEST
