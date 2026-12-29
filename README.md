# JBL PartyBox Controller for Linux (`jbl-bass-control`)

> Unofficial Linux desktop GUI (PyQt6 + System Tray) and CLI controller for JBL PartyBox Bluetooth speakers over Bluetooth Classic (L2CAP PSM 31 / ATT).

Linux（Ubuntu / BlueZ）環境から **JBL PartyBox** スピーカーをフル制御するための非公式コントローラーです。  
Python 標準ライブラリのみで Bluetooth 通信を実装しており、GUI を利用する場合も OS パッケージの `python3-pyqt6` のみで軽量に動作します（`pip` / `venv` 不要）。

## 主な機能

- **Bass Boost 切替**: `OFF` / `DEEP` (Level 1) / `PUNCHY` (Level 2) / `cycle`
- **ワンクリック・シーンプリセット**:
  - 標準シーン: `night`（深夜・ナイト）、`talk`（動画・トーク）、`cinema`（映画・シネマ）、`party`（パーティー全開）
  - 現在のスピーカー状態を「マイシーン」として保存・呼び出し・削除可能
- **7バンド・パラメトリックイコライザー (EQ)**:
  - プリセット: `JBL Signature` / `Chill` / `Energetic` / `Vocal` / `Custom`
  - 125Hz〜8kHz の7バンド手動調整＋リアルタイム周波数特性カーブ描画
  - カスタム EQ カーブの保存・読み込み（`config.json`）
- **ライトショー制御**:
  - ON / OFF、パターン切替、カラープリセット＆カラーピッカー（単色 / オートループ）、6系統ゾーン別サブスイッチ
- **マイク / カラオケ EQ & DJ 効果音**:
  - マイク Bass / Treble / Echo 調整
  - DJ サウンドエフェクトパッド送信
- **本体・再生コントロール**:
  - バッテリー残量 / AC給電状態・入力ソース・ファームウェア情報表示
  - マスター音量 (`0..32`)、ミュート、再生 / 一時停止 / 次へ / 前へ
  - パネルロック、操作音（フィードバックトーン）、電源 OFF
- **GUI & システムトレイ常駐**:
  - コンパクトなタブ式 PyQt6 GUI＋システムトレイ常駐（右クリックメニューから即座に操作）
  - スピーカー側からの再接続時に L2CAP PSM 31 が応答しなくなる現象を回避する「PC側からの自動再接続 (`--reconnect`)」機能付き

## 動作確認済み環境

- **実機検証モデル**: JBL PartyBox Encore 2 (`PID 0x2118`)
  - 他の JBL PartyBox シリーズ（110 / 310 / 710 / Stage 320 / Club 120 等）でも同一プロトコル（L2CAP PSM 31）対応機であれば動作する可能性がありますが、実機検証は Encore 2 のみです。
- **OS**: Ubuntu / Linux (BlueZ + systemd `busctl`)
- **Python**: Python 3.10+

## 動作要件・セットアップ

Bluetooth 通信・CLI 機能は **Python 標準ライブラリのみ**で動作します（外部 pip パッケージ不要）。  
GUI およびシステムトレイを使用する場合は、ディストリビューションの PyQt6 パッケージをインストールしてください。

```bash
# Ubuntu / Debian の場合（GUIを使う場合のみ）
sudo apt install python3-pyqt6
```

リポジトリを取得します:

```bash
git clone https://github.com/sakat117/jbl-bass-control.git
cd jbl-bass-control
```

※ あらかじめ Linux の Bluetooth 設定から JBL PartyBox スピーカーとペアリング・接続しておいてください。

## 使い方

### GUI / システムトレイ起動

```bash
# GUI ウィンドウを起動
python3 jbl_bass.py

# システムトレイに常駐して起動
python3 jbl_bass.py --tray
```

### CLI コマンド例

```bash
# 現在のスピーカー状態・バッテリー・EQ・ライト一覧を表示（JSON出力も可）
python3 jbl_bass.py info
python3 jbl_bass.py info --json
python3 jbl_bass.py battery

# Bass Boost 操作
python3 jbl_bass.py status
python3 jbl_bass.py off       # 0
python3 jbl_bass.py deep      # 1
python3 jbl_bass.py punchy    # 2
python3 jbl_bass.py cycle

# シーン適用・一覧表示
python3 jbl_bass.py scenes
python3 jbl_bass.py scene night
python3 jbl_bass.py scene cinema

# イコライザー設定
python3 jbl_bass.py eq signature
python3 jbl_bass.py eq vocal
python3 jbl_bass.py eq custom 3.0 2.0 0.5 0.0 -0.5 1.0 1.5

# ライトショー制御
python3 jbl_bass.py light on
python3 jbl_bass.py light off
python3 jbl_bass.py light auto
python3 jbl_bass.py light "#FF8C14"

# 音量・再生・マイク・DJ・本体設定
python3 jbl_bass.py volume 16
python3 jbl_bass.py mute on
python3 jbl_bass.py play
python3 jbl_bass.py mic 0 0 4
python3 jbl_bass.py dj horn
python3 jbl_bass.py lock on
python3 jbl_bass.py tone off
python3 jbl_bass.py poweroff
```

主なオプション:
- `--mac XX:XX:XX:XX:XX:XX`: 対象スピーカーの MAC アドレスを明示指定（省略時は BlueZ から自動検出）
- `--reconnect`: 実行前に `busctl` 経由で PC 側から Bluetooth 再接続を行ってからコマンドを送信

### 自動起動（オプション）

ログイン時にシステムトレイへ自動常駐させたい場合は、`~/.config/autostart/jbl-bass-control.desktop` を作成します（パスは環境に合わせて変更してください）:

```ini
[Desktop Entry]
Type=Application
Name=JBL PartyBox Controller
Exec=python3 /path/to/jbl-bass-control/jbl_bass.py --tray
Icon=/path/to/jbl-bass-control/icon.svg
Terminal=false
Categories=AudioVideo;Audio;
```

## 設定ファイル

ユーザー設定（カスタムシーン、保存済み EQ カーブ、自動更新間隔など）は以下の XDG パスに自動保存されます:

```text
~/.config/jbl-bass-control/config.json
```

## ファイル構成

| ファイル | 役割 |
|---|---|
| `jbl_bass.py` | CLI エントリポイントおよび PyQt6 タブ式 GUI・システムトレイ実装 |
| `partybox_protocol.py` | Bluetooth Classic L2CAP (PSM 31) / ATT 通信・`0xAA` プロトコルエンコード/デコード層 |
| `partybox_config.py` | XDG 設定ファイルおよびビルトイン／カスタムシーン永続化 |
| `icon.svg` | アプリケーション／トレイ用オリジナルアイコン |

## 謝辞・参考文献 (Acknowledgments)

本プロジェクトの通信プロトコル（GATT-over-Classic / L2CAP PSM 31・`0xAA` フレーム構造等）の実装にあたり、以下のオープンソースプロジェクトの知見を参考にさせていただきました。

- [BaggaBruh/jbl-partybox-ha](https://github.com/BaggaBruh/jbl-partybox-ha) (MIT License)
- [ffrafat/JBLControl](https://github.com/ffrafat/JBLControl) (MIT License)

## 免責事項 (Disclaimer)

本ソフトウェアは個人による**非公式**プロジェクトであり、JBL および Harman International Industries とは一切関係ありません。  
本ソフトウェアの使用によって生じたいかなる損害についても作者は責任を負いません。自己責任でご利用ください。

## ライセンス (License)

[MIT License](LICENSE)
