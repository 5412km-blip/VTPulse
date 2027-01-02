🌐 [繁體中文](README.md) | [English](README.en.md) | **日本語** | [한국어](README.ko.md)

# VTPulse — VTuber 配信切り抜き自動抽出・メディアツール

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

🏠 **公式紹介・ダウンロードページ**：[https://5412km-blip.github.io/VTPulse/](https://5412km-blip.github.io/VTPulse/) ｜ 📦 **最新版ダウンロード（Releases）**：[GitHub Releases](https://github.com/5412km-blip/VTPulse/releases/latest)

**VTPulse**（旧ディレクトリ構成 `vtuber_clipper` 互換）は、**Rust（高速コメント／ヒートマップ事前抽出、純 Python 自動フォールバック対応）＋ Whisper（ローカル音声文字起こし）＋ Gemini／OpenAI 互換／ローカル Ollama（AI 見どころ判定）＋ FFmpeg（無劣化・フレーム精度切り抜き）** を統合したデスクトップアプリです。4 か国語 UI（繁体字中国語／英語／日本語／韓国語）に対応し、YouTube・Twitch・Bilibili の配信 URL からタイムスタンプとタイトル付きの切り抜き素材を自動生成できます。

---

## 5 つのメインタブ概要

1. **タブ 1：🎬 配信切り抜き編集** — URL 読み込み／元動画ダウンロード不要モード／複数 IN-OUT 区間管理、歌枠の曲分割モード、Step 1 ホットスポット抽出 → Step 2 AI 見どころ分析 → 無劣化またはフレーム精度カット、プレビュー微調整、NLE タイムライン出力（FCPXML／EDL／XML）。
2. **タブ 2：🎙️ ボーカル / BGM 分離** — 隔離環境 `bin/audio_separator/`（BS-RoFormer／Mel-Band RoFormer／HTDemucs）を統合。初心者向けの 5 モード出力選択、元ファイルと同じフォルダへの出力、OBS マルチトラック自動検出・一括無劣化抽出に対応。
3. **タブ 3：📝 動画から SRT 字幕作成** — マルチエンジン ASR（`faster-whisper`、`Const-me DirectCompute`、`whisper.cpp`、`openai-whisper`、隔離環境 `Cohere Transcribe 2`、カスタム ASR）、歌詞／テキスト強制アラインメント、二言語・多言語 AI 字幕翻訳、用語集校正に対応。
4. **タブ 4：📥 全プラットフォーム動画ダウンロード** — VOD・再生リスト・チャンネルのバックグラウンド並列キュー、レジューム、重複防止に対応。
5. **タブ 5：🖼️ 画像 / GIF ダウンロード** — 複数 URL からの画像・GIF 一括保存。

---

## 📊 シート一括処理と公式 Google スプレッドシートテンプレート（For VTPulse use）

- **📋 公式テンプレートをワンクリックでコピー**：[公式テンプレート「For VTPulse use」を自分のドライブにコピー](https://docs.google.com/spreadsheets/d/1FiD4LWdRxlclDhR69bvoRrtjI4aFYJPGQ0ulguu6hkw/copy)
  - リンクをクリックすると、**ご自身の Google ドライブ**に専用コピーが直接作成され、自由にカスタマイズできます（配布元マスターは閲覧専用のため、他ユーザーと上書きし合うことはありません）。
- **✨ 2 つの主な特長**：
  - **自由なカスタマイズに完全対応**：基本ヘッダーは `A1` 空欄（`🔄 Update` ボタンおよびステータス選択用）、`B1` `直播名稱/Stream Title`、`C1` `直播日期/Stream Date`、`D1` `時間軸/Timestamps`（1 配信 1 行・セル内複数行折り返し）です。個人コピー上で列名変更・列の並び替え・独自列の挿入を自由に行っても、書き戻し時に既存の `A` 列ステータスや `B` 列のハイパーリンクを上書きしません。
  - **4 か国語対応 2-in-1 Apps Script 内蔵（Google Sheets API 申請不要）**：「配信自動取得（YouTube Data API v3）」と「VTPulse 双方向同期（ウェブアプリ）」を統合し、繁体字中国語／英語／日本語／韓国語を自動判別します（シート上部メニューから手動切替も可能）。配信日はスプレッドシートのタイムゾーンに従うため、`ファイル → 設定` から現地タイムゾーンへ変更できます。
- **⚡ かんたん 3 ステップ導入手順**：
  1. 上記の `/copy` リンクから個人用コピーを作成します（VTPulse の「**表一括処理 → 📑 テンプレート**」からも開けます）。
  2. コピーしたシートで「**拡張機能 → Apps Script → デプロイ → 新しいデプロイ → ウェブアプリ**」（**次のユーザーとして実行：自分**／**アクセスできるユーザー：全員**）を選択し、`.../exec` URL を取得します（シート上部メニューからシークレットを設定しておくと、シート自体を非公開のまま安全に連携できます）。
  3. 取得した `.../exec` URL（とシークレット）を VTPulse 表一括処理ウィンドウの Webhook 欄に貼り付け、「**🔌 接続テスト**」を実行すれば双方向読み書きの準備完了です。
- **💾 完全オフライン代替手段（ローカル限定モード対応）**：Google アカウントを使わない場合や「**🔒 ローカル限定モード（`local_only`）**」を有効にしている場合は、VTPulse の「**表一括処理 → 📑 テンプレート**」から全く同じ構成のローカル `.xlsx` テンプレートをワンクリックで出力して利用できます。

---

## 🚀 初心者向け 3 ステップ簡単導入（Windows 推奨）

1. **ダウンロードと解凍**：[公式紹介ページ](https://5412km-blip.github.io/VTPulse/) または [GitHub Releases](https://github.com/5412km-blip/VTPulse/releases/latest) から最新版 `VTPulse-x.x.x.zip` をダウンロードし（GitHub 右上の緑色の **`Code` → `Download ZIP`** でも可）、半角英数字のみのフォルダ（例：`C:\VTPulse`）に解凍します。
2. **ダブルクリックで起動**：フォルダ内の **`00_Windows Launch Tool.bat`** をダブルクリックします（仮想環境 `.venv` の作成・依存導入・デスクトップへの `VTPulse` ショートカット作成を自動で実施します。macOS は `00_macOS Launch Tool.command`、Linux は `00_Linux Launch Tool.sh` を実行してください）。
3. **環境診断と AI 設定**：
   - 初回起動時に必須ツールが不足している場合、「**環境チェックウィザード**」が表示されます（ウィザード右上から即座に日本語へ切り替え可能）。
   - AI 見どころ抽出を使うには、メイン画面の「**AI 設定**」→「**🔑 無料キー取得**」から API キーを貼り付け、「**🔌 接続テスト**」を確認後に「**保存して適用**」をクリックしてください。

---

## 詳細環境・オプション構成

### 1. 必須環境とバージョン
- **Python**：**Python 3.11 推奨**（Python 3.9–3.12 対応、独立仮想環境 `.venv` 推奨）。
- **yt-dlp（単体実行ファイル優先）**：
  - `yt-dlp >= 2025.10.22` は Python 3.10 以上が必要です。
  - **Windows では単体版 `yt-dlp.exe` を最優先で使用します**（プロジェクト直下、`bin/yt-dlp.exe`、WinGet、または `PATH` に配置）。
- **FFmpeg**：`PATH`、WinGet、プロジェクト直下、`bin/` から自動検出し、NVIDIA NVENC／AMD AMF／Intel QSV／CPU `libx264` を自動選択します。
- **Node.js または Deno**：YouTube 1080p やメンバー限定配信の JS 検証に使用します。
- **Rust ツールチェーン（任意）**：`rust_core` をソースからビルドする場合のみ必要です。未導入でも純 Python エンジンへ自動フォールバックし、全機能が正常動作します。

### 2. 手動インストール（`requirements.txt`）
```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
pip install -r requirements.txt

# 任意：60fps ハードウェア加速トリミングプレビュー（未導入時は内蔵 Tkinter 版を使用）
pip install "PySide6>=6.6.0,<7.0.0"
```

---

## `bin/` オプションバイナリについて

大容量の事前ビルドバイナリ（`bin/whisper-cli.exe`、`bin/whisper_gpu/` 等）は Git には含まれていません。入手方法は [bin/README.md](bin/README.md) をご参照ください。未配置でも `faster-whisper`（CUDA／CPU）でそのまま利用できます。

詳細な機能ガイドは [PROGRAM_GUIDE.md](PROGRAM_GUIDE.md)（繁体字中国語）をご参照ください。

---

## 公開前セキュリティ・漏洩チェック

```powershell
python scripts/pre_release_check.py
python scripts/pre_release_check.py --export-zip release_vtpulse_src.zip
```

---

## 免責事項および著作権について

- 本ツールは、正当な利用権限のあるコンテンツの切り抜き制作支援・個人利用・学習研究を目的としています。
- YouTube・Twitch・X・Instagram・Bilibili 等の各プラットフォーム利用規約、関連する著作権法、ならびに各配信者・VTuber 事務所の二次創作・切り抜きガイドラインは利用者ご自身の責任で遵守してください。
- 無断での営利再配布や、有料メンバーシップ・DRM 等のアクセス制限を回避する用途には使用しないでください。利用者の行為により生じた問題について、開発者は一切の責任を負いません。

---

## ライセンスと謝辞

本プロジェクトは **MIT License** で公開されています（[LICENSE](LICENSE) / [THIRD_PARTY_LICENSES.md](THIRD_PARTY_LICENSES.md)（繁体字中国語））。[yt-dlp](https://github.com/yt-dlp/yt-dlp)、[FFmpeg](https://ffmpeg.org/)、[faster-whisper](https://github.com/SYSTRAN/faster-whisper)、[whisper.cpp](https://github.com/ggerganov/whisper.cpp)、[Const-me/Whisper](https://github.com/Const-me/Whisper)、[python-audio-separator](https://github.com/nomadkaraoke/python-audio-separator)、[BS-RoFormer / Mel-Band RoFormer](https://github.com/ZFTurbo/Music-Source-Separation-Training)、[HTDemucs](https://github.com/facebookresearch/demucs)、[Cohere Transcribe](https://huggingface.co/CohereLabs)、[PySide6](https://doc.qt.io/qtforpython-6/) など多くのオープンソースプロジェクトに感謝いたします。

- **コミュニティ素材・音声への謝辞**：クリップの参考となる [灰妲語音博物館（dada-vtuber-button.vercel.app）](https://dada-vtuber-button.vercel.app) を制作された X ユーザー **彼得與狼（@tn604000）** 氏、および音声ご本人の **灰妲（[@ReLiveDaDa](https://www.youtube.com/@ReLiveDaDa)）** 氏に深く感謝いたします。関連音声はローカル環境でのお楽しみイースターエッグ・謝辞目的のみに使用しており、公式の推奨を意味するものではありません。権利者様より調整または削除のご要望がある場合は、Issue または連絡窓口よりお知らせください。

---

## 💬 不具合報告・ご意見フィードバック（Feedback & Support）

ご利用しやすい窓口から直接ご連絡ください（**GitHub アカウントがなくても送信可能です**）：

- 📝 **GitHub アカウント不要：ご感想・不具合報告（Google フォーム）** — [**Google フォームを開く**](https://forms.gle/W8M8junZjNhEzd7w7)（**GitHub 登録・ログイン不要**で、不具合の報告やご要望をそのまま送信できます）
- 💡 **機能リクエスト・使い方相談（GitHub Discussions）** — [**GitHub Discussions へ**](https://github.com/5412km-blip/VTPulse/discussions)（**ログイン不要で閲覧可能**。ログインすると新機能の提案・投票やユーザー同士の交流に参加できます）
- 🐛 **バグ報告（GitHub Issue フォーム）** — [**GitHub Issue フォームを開く**](https://github.com/5412km-blip/VTPulse/issues/new/choose)（**GitHub ログインが必要**。OS・モジュール・再現手順を記入して修正状況を追跡できます）
