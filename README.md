# SolidCraft Fusion Link

SolidCraft のリボンで **Fusion Cloud** を開き、ハブ → プロジェクト → フォルダから設計を選びます。前回の一覧はローカルで表示できます。クラウドに接続するときはログイン済みの Autodesk Fusion を使います。APS アプリの登録は不要です。

## インストール

**対象は Ubuntu 24.04 x86_64 のデスクトップです。** SolidCraft の Linux AppImage と、Proton Wayland 版の Fusion を先に用意します。Windows、macOS、別の Wine 環境は未対応です。SolidCraft 0.77.0 の CLI でプラグインの登録と実行を確認しています。

1. SolidCraft の AppImage を実行可能にし、`~/Applications/` に置きます。SolidCraft と Fusion を一度起動し、Fusion にログインしてから、両方を閉じます。
2. [最新版の ZIP](https://github.com/fox-torch/solidcraft-fusion-link/releases/latest/download/solidcraft-fusion-link.zip) を展開します。非公開のため、リポジトリにアクセスできるアカウントで GitHub にログインしてください。
3. 展開したフォルダで「端末で開く」を選び、次のコマンドを実行します。インストーラーに sudo は付けません。

```bash
bash install.sh
```

プラグインはビルド済みです。初回は変換用の [Dutchman CLI](https://github.com/dutchman-cad/dutchman/releases/tag/v0.6.5) をダウンロードして SHA-256 を照合します。SolidCraft 本体、Fusion、設計データは配布物に含みません。インストール中に Fusion の起動や設計の送信は行いません。

<details>
<summary>必要なパッケージ、事前確認、AppImage の場所を指定する方法</summary>

Ubuntu で依存パッケージが不足している場合は次を実行してください。Python は 3.11 以上、systemd ユーザーセッションが必要です。

```bash
sudo apt install python3-numpy python3-gi gir1.2-gtk-3.0 curl libnotify-bin xdg-utils procps zstd
bash install.sh --check
```

`~/Applications/solidcraft-*-linux-x86_64.AppImage` が複数あるときは版番号の新しいものを使います。明示する場合は以下のパスを置き換えてください。

```bash
SOLIDCRAFT_APPIMAGE="/path/to/SolidCraft.AppImage" bash install.sh
```

既存 CLI は `SOLIDCRAFT_CLI` で指定できます。`bash install.sh --offline` は Dutchman の取得を省略します。未導入の場合、F3D からの一部の変換を利用できません。

</details>

## 最初の受け取り

1. Fusion を起動し、SolidCraft の **モデル → Fusion Cloud** を押します。メニューの **ファイル → Fusion Cloud を開く** からも開けます。
2. **クラウドに接続** を押します。アクセス可能なハブのフォルダと設計の一覧を読み込みます。Fusion を閉じている場合は「今回だけ Fusion の起動を許可」を選べます。
3. 左のツリーでフォルダを開き、設計を選んで **受け取る** を押します。中止後は画面から再試行できます。取得後は **開く** で作業します。

![初回の接続画面](docs/start.png)
![テスト用のハブと設計を使った表示例](docs/library.png)

一覧の最上位で「全ハブを更新」、ハブで「ハブを更新」、各フォルダで「一覧を更新」を使えます。SolidCraft 本体のパーツライブラリを切り替える必要はありません。

## 受け取りの内容を確認する

右側で、元の F3D の取得状況と SolidCraft での編集範囲を確認できます。**元の F3D 一式を保存…** を押すと、指定版と参照先を ZIP に保存できます。SC に変換できない設計でも使えます。既存ファイルは上書きしません。

- **原本不足**　指定した版と、参照に必要な版をすべて確認できていません。Fusion にログインし、「元の F3D 一式を保存…」で再試行してください。異なる版で代用せず、不足がある間は ZIP を作成しません。
- **履歴再計算**　F3D の変換記録から各加工と SC の操作を対応付け、予備の取込形状を外して再計算しました。右側に対応件数と未確認の輪郭を表示します。Fusion の履歴を直接照合した場合は「Fusion 履歴」、変換ツールの記録だけの場合は「F3D 変換記録」と表示します。全寸法やスケッチ拘束、外部参照の再現を保証する表示ではありません。
- **精密形状**　Fusion のボディ数、配置、閉じたソリッドかどうか、体積を照合しました。元の加工操作の順序や寸法がそのまま SC の個別編集項目になるとは限りません。
- **軽量表示**　メッシュによる確認用です。精密な加工には使用できません。
- **部分変換**　変換できなかった加工や拘束などを右側で確認してください。

以前受け取った単独 F3D では、右側の **元の F3D から履歴編集用コピーを作る…** を使えます。受け取った時点の F3D から再計算し、確認できた場合だけ同じフォルダに別の SC を作ります。受取後の編集は元の SC に残ります。新しいコピーは元のクラウド設計と切り離されます。Fusion の起動を許可すると、元の加工に紐付く寸法も照合できます。

履歴再計算済みの F3D では、変更した寸法や式を元設計の複製に反映し、再読込後に加工順・寸法・体積・外形を確認します。対応外の変更や検証エラーがあれば通常の送信を停止し、形状だけのデータに自動で切り替えません。

ZIP には `design.f3d`、関連する F3D（`references/`）、各版の ID と SHA-256 を記録した `versions.json` が入ります。指定された版の保管用で、全バージョンのバックアップや、Fusion に一括インポートできる F3Z ではありません。リンク先の自動再接続は保証しません。参照先のファイルや版 ID が含まれるので共有範囲に注意してください。

この機能は Fusion がこの PC に取得した F3D、参照情報、ファイル内部の記録を照合します。クラウド上のすべての形式や権限に対応するものではありません。保管先は `~/.local/share/solidcraft-link/sources` です。外部参照が多い場合、初回の取得には時間とディスク容量が必要です。

## 保存先を確認する

Ctrl+S で手元に保存してから、リボンの **保存先を選ぶ** を開きます。初めて試すときは書き込み可能な試験用フォルダに別名で保存してください。

| 操作 | 送信先 |
| --- | --- |
| 別の設計として保存 | 新しい設計を作成します。以降は新しい SC を開いて編集すると、その設計が新版保存の対象になります。 |
| 新しいバージョンとして保存 | 確認画面に表示された設計に版を追加します。元の SC を開いている場合は元の設計が対象です。 |
| コピーを保存 | コピーを作って元の SC で作業を続けます。 |

加工履歴、ジョイント、外部参照の変換可否は設計ごとに異なります。軽量表示は形状確認用です。未変換のジョイントや送信制限は右の詳細に表示されます。履歴の記録だけが残る加工もあります。別の設計にすると外部参照が独立化する場合があります。送信先と版を毎回確認してください。

## 更新とトラブル対応

- **更新**　新しい ZIP で `bash install.sh` を再実行し、両アプリを再起動します。旧版の左パネル連携は自動で解除します。作業ファイルはその場に残ります。旧版で自動送信を個別に有効にした設計は、更新前に設定を確認してください。
- **ボタンが反応しない**　`bash install.sh --verify` で導入ファイルを照合し、`systemctl --user status solidcraft-ribbon.path` で待機状態を確認します。ログは `journalctl --user -u solidcraft-ribbon.service -n 30` で確認できます。共有時はファイル名などを伏せてください。
- **Fusion が応答しない**　Fusion 側でアドイン SolidCraftLink の実行とログイン状態を確認します。標準の起動スクリプトは `~/.autodesk_fusion/bin/autodesk_fusion_proton_wayland.sh` です。
- **保存場所**　新規導入時の作業フォルダは `~/Downloads/Fusion Cloud`、旧版からは以前の場所を引き継ぎます。設定は `~/.local/share/solidcraft-link`、取得元の記録は Fusion の `API/SolidCraftLinkData` に残ります。再インストールの際も削除しないでください。
- **サービスを停止**　作業を終えてから `systemctl --user disable --now solidcraft-ribbon.path solidcraft-native-sync-watch.service` を実行します。アドインとリボンの無効化はそれぞれのアプリ内で行えます。

開発に参加する場合は [開発・動作確認](AGENTS.md) と [リボンのビルド方法](plugin/README.md) を参照してください。
