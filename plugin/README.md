# Fusion Cloud リボン

`../install.sh` がこのフォルダの `FusionCloud.zip` を SolidCraft に登録します。実行時に Rust や外部サイトへの接続は不要です。WASM は開いている文書の一覧を取得し、操作の種類と選択中の文書情報をプラグイン用ストレージに記録します。Ubuntu のユーザーサービスが変更を検知し、ライブラリ画面を開きます。プラグインにはネットワークや任意フォルダへのアクセス権を付けていません。

## 再ビルド

SolidCraft の [WIT 定義](https://github.com/tangency-labs/solidcraft/blob/a412ee132833d629d71d7f509d4fa942b1f3c1ab/crates/craft-plugin/wit/plugin.wit) を使用します。下記はこのフォルダで実行します。Rust、wasm-tools、zip が必要です。動作確認には SolidCraft 0.76.0 を使用しました。

```sh
set -eu
mkdir -p wit
curl -fsSL https://raw.githubusercontent.com/tangency-labs/solidcraft/a412ee132833d629d71d7f509d4fa942b1f3c1ab/crates/craft-plugin/wit/plugin.wit -o wit/plugin.wit
echo "ec29758f2b24ca2e0f6d22eef54902abffe4a64c82a485ad0f23f500d0a186c7  wit/plugin.wit" | sha256sum -c -
rustup target add wasm32-unknown-unknown
RUSTFLAGS="--remap-path-prefix=$HOME=." cargo build --locked --release --target wasm32-unknown-unknown
wasm-tools component new target/wasm32-unknown-unknown/release/fusion_library.wasm -o package/library.wasm
(cd package && zip -q ../FusionCloud.zip plugin.json library.wasm *.svg)
```
