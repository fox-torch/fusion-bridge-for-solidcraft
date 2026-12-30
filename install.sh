#!/usr/bin/env bash
set -Eeuo pipefail
cd "$(dirname "$0")"
unset PYTHONPATH PYTHONHOME
export PYTHONDONTWRITEBYTECODE=1
umask 077
trap 'echo "セットアップに失敗しました（行 $LINENO）。上の内容を確認し、bash install.sh --check で再確認してください。" >&2' ERR
fail() { echo "エラー　$*" >&2; exit 1; }
mode=${1:-install}
case "$mode" in
    --check|--offline|--link|--verify|install) ;;
    --help|-h) echo "bash install.sh [--check | --offline | --link | --verify]"; exit 0 ;;
    *) fail "使い方　bash install.sh [--check | --offline | --link | --verify]" ;;
esac
[[ $# -le 1 ]] || fail "オプションは1つだけ指定できます。"
[[ "$EUID" -ne 0 ]] || fail "sudo を付けずに実行してください。"
[[ "$(uname -sm)" == "Linux x86_64" ]] || fail "Ubuntu x86_64 用です。"
api="$HOME/.autodesk_fusion/proton_wayland/pfx/drive_c/users/steamuser/AppData/Roaming/Autodesk/Autodesk Fusion 360/API"
base="$HOME/.local/share/solidcraft-link"
runtime="$base/runtime"
py=/usr/bin/python3
if [[ "$mode" == --verify ]]; then
    exec "$py" deploy.py --verify
fi
if [[ -L "$base/app/ribbon.py" && "$mode" != --check ]]; then
    [[ "$base/app/ribbon.py" -ef ribbon.py ]] || fail "別の開発元にリンク済みです。そのリポジトリから更新してください。"
    mode=--link
fi
if [[ "$mode" == --link && ! -e .git ]]; then
    fail "--link は開発用の Git 作業ツリー専用です。"
fi
echo "1/4　動作環境を確認しています"
if ! "$py" -c 'import sys, numpy, gi; assert sys.version_info >= (3,11); gi.require_version("Gtk","3.0"); from gi.repository import Gtk, GdkPixbuf' 2>/dev/null; then
    fail "Python 3.11 以上が必要です。Ubuntu 24.04 で sudo apt install python3-numpy python3-gi gir1.2-gtk-3.0 を実行してください。"
fi
for tool in systemctl systemd-run pgrep xdg-open notify-send zstd; do
    command -v "$tool" >/dev/null || fail "$tool がありません。README の準備手順を確認してください。"
done
systemctl --user show-environment >/dev/null || fail "Ubuntu のデスクトップにログインして実行してください。"
[[ -d "$api" && -w "$api" ]] || fail "Fusion の API フォルダがありません。Proton Wayland 版を一度起動し、ログイン後に閉じてください。探した場所　$api"
[[ -x "$HOME/.autodesk_fusion/bin/autodesk_fusion_proton_wayland.sh" ]] || fail "Fusion の Proton Wayland 起動スクリプトが見つかりません。"
[[ -f plugin/FusionCloud.zip && -f addin/SolidCraftLink/SolidCraftLink.manifest ]] || fail "ZIP をフォルダごと展開してください。"
image=${SOLIDCRAFT_APPIMAGE:-}
cli=${SOLIDCRAFT_CLI:-}
if [[ -z "$image" && -z "$cli" ]]; then
    shopt -s nullglob
    images=("$HOME"/Applications/solidcraft-*-linux-x86_64.AppImage)
    if (( ${#images[@]} )); then
        image=$(printf '%s\n' "${images[@]}" | sort -V | tail -1)
    elif [[ -x "$runtime/usr/bin/solidcraft-cli" ]]; then
        cli="$runtime/usr/bin/solidcraft-cli"
    else
        cli=$(command -v solidcraft-cli || true)
    fi
fi
if [[ -n "$image" ]]; then
    [[ -x "$image" && -f "$image" ]] || fail "AppImage に実行権限を付けてください　$image"
    image=$(realpath "$image")
    echo "SolidCraft　$image"
else
    [[ -n "$cli" && -x "$cli" ]] && "$cli" --version || fail "SolidCraft の AppImage を ~/Applications に置き、実行権限を付けてください。"
    cli=$(realpath "$cli")
fi
if [[ ! -x "$base/dutchman" && "$mode" != --offline ]]; then
    command -v curl >/dev/null || fail "sudo apt install curl を実行してください。"
    echo "インストール時に Dutchman CLI 0.6.5 を GitHub から取得します。"
fi
if [[ "$mode" == --check ]]; then
    echo "事前確認 OK。インストールは行っていません。"
    exit 0
fi
"$py" - <<'PYTHON'
from cloud_library import INDEX, optional, ROOT
from live_sync import BINDING
for file in (BINDING, INDEX):
    if file.exists() and optional(file).get("root") != str(ROOT):
        raise SystemExit("以前のライブラリの場所に戻してから実行してください。")
if not BINDING.exists() and ROOT.exists() and any(ROOT.iterdir()):
    raise SystemExit(f"既存のファイルを保護するため停止しました。空のライブラリを指定してください。{ROOT}")
PYTHON
echo "2/4　変換ツールとリボンを準備しています"
install -d -m700 "$base"
if [[ ! -x "$base/dutchman" && "$mode" != --offline ]]; then
    echo "Dutchman を取得中…（ダウンロード後に SHA-256 を照合します）"
    "$py" install_dutchman.py
fi
if [[ -n "$image" ]]; then
    tmp=$(mktemp -d "$base/.extract.XXXXXXXX")
    trap 'rm -rf -- "$tmp"' EXIT
    (cd "$tmp" && "$image" --appimage-extract 'usr/bin/*' >/dev/null)
    "$tmp/squashfs-root/usr/bin/solidcraft-cli" --version
    install -d "$runtime/usr/bin"
    for file in solidcraft solidcraft-cli; do
        mv -fT "$tmp/squashfs-root/usr/bin/$file" "$runtime/usr/bin/$file"
    done
    cli="$runtime/usr/bin/solidcraft-cli"
fi
export SOLIDCRAFT_CLI="$cli"
install -d -m700 "$HOME/.local/share/solidcraft/plugin-user-data"
"$py" install_library_plugin.py
printf '%s\n' "$cli" > "$base/cli-path"
echo "3/4　Fusion アドインとライブラリを登録しています"
install -d -m700 "$api/SolidCraftLinkData" "$api/AddIns/SolidCraftLink" "$base/mirror"
"$py" deploy.py "$mode"
"$py" migrate.py
"$py" - <<'PYTHON'
from cloud_library import directory, INDEX, ROOT
from link import write
directory(ROOT)
if not INDEX.exists():
    write(INDEX, dict(root=str(ROOT), locations={}, sources={}))
PYTHON
"$py" live_sync.py install
echo "4/4　リボンのユーザーサービスを有効にしています"
systemctl --user daemon-reload
systemctl --user enable --now solidcraft-ribbon.path
"$py" deploy.py --verify
echo "完了。SolidCraft のリボンから「Fusion Cloud」を開いてください。"
echo "初回は Fusion にログインして「クラウドに接続」を押します。"
