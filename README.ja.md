🌐 [繁體中文](README.md) | [English](README.en.md) | **日本語** | [한국어](README.ko.md)

# VTPulse — VTuber 配信切り抜き自動抽出・メディアツール

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

**VTPulse**（旧ディレクトリ構成 `vtuber_clipper` 互換）は、**Rust（高速コメント／ヒートマップ事前抽出、純 Python 自動フォールバック対応）＋ Whisper（ローカル音声文字起こし）＋ Gemini／OpenAI 互換／ローカル Ollama（AI 見どころ判定）＋ FFmpeg（無劣化・フレーム精度切り抜き）** を統合したデスクトップアプリです。4 か国語 UI（繁体字中国語／英語／日本語／韓国語）に対応し、YouTube・Twitch・Bilibili の配信 URL からタイムスタンプとタイトル付きの切り抜き素材を自動生成できます。

---

## 5 つのメインタブ概要

1. **タブ 1：🎬 配信切り抜き編集** — URL 読み込み／元動画ダウンロード不要モード／複数 IN-OUT 区間管理、歌枠の曲分割モード、Step 1 ホットスポット抽出 → Step 2 AI 見どころ分析 → 無劣化またはフレーム精度カット、プレビュー微調整、NLE タイムライン出力（FCPXML／EDL／XML）。
2. **タブ 2：🎙️ ボーカル / BGM 分離** — 隔離環境 `bin/audio_separator/`（BS-RoFormer／Mel-Band RoFormer／HTDemucs）を統合。初心者向けの 5 モード出力選択、元ファイルと同じフォルダへの出力、OBS マルチトラック自動検出・一括無劣化抽出に対応。
3. **タブ 3：📝 動画から SRT 字幕作成** — マルチエンジン ASR（`faster-whisper`、`Const-me DirectCompute`、`whisper.cpp`、`openai-whisper`、隔離環境 `Cohere Transcribe 2`、カスタム ASR）、歌詞／テキスト強制アラインメント、二言語・多言語 AI 字幕翻訳、用語集校正に対応。
4. **タブ 4：📥 全プラットフォーム動画ダウンロード** — VOD・再生リスト・チャンネルのバックグラウンド並列キュー、レジューム、重複防止に対応。
5. **タブ 5：🖼️ 画像 / GIF ダウンロード** — 複数 URL からの画像・GIF 一括保存。

---

## 🚀 初心者向け 3 ステップ簡単導入（Windows 推奨）

1. **ダウンロードと解凍**：GitHub ページ右上の緑色の **`Code` → `Download ZIP`** をクリックし、任意のフォルダに解凍します。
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

## ライセンスと謝辞

本プロジェクトは **MIT License** で公開されています（[LICENSE](LICENSE) / [THIRD_PARTY_LICENSES.md](THIRD_PARTY_LICENSES.md)（繁体字中国語））。[yt-dlp](https://github.com/yt-dlp/yt-dlp)、[FFmpeg](https://ffmpeg.org/)、[faster-whisper](https://github.com/SYSTRAN/faster-whisper)、[whisper.cpp](https://github.com/ggerganov/whisper.cpp)、[Const-me/Whisper](https://github.com/Const-me/Whisper)、[python-audio-separator](https://github.com/nomadkaraoke/python-audio-separator)、[BS-RoFormer / Mel-Band RoFormer](https://github.com/ZFTurbo/Music-Source-Separation-Training)、[HTDemucs](https://github.com/facebookresearch/demucs)、[Cohere Transcribe](https://huggingface.co/CohereLabs)、[PySide6](https://doc.qt.io/qtforpython-6/) など多くのオープンソースプロジェクトに感謝いたします。

- **コミュニティ素材・音声への謝辞**：クリップの参考となる [灰妲語音博物館（dada-vtuber-button.vercel.app）](https://dada-vtuber-button.vercel.app) を制作された X ユーザー **彼得與狼（@tn604000）** 氏、および音声ご本人の **灰妲（[@ReLiveDaDa](https://www.youtube.com/@ReLiveDaDa)）** 氏に深く感謝いたします。関連音声はローカル環境でのお楽しみイースターエッグ・謝辞目的のみに使用しており、公式の推奨を意味するものではありません。権利者様より調整または削除のご要望がある場合は、Issue または連絡窓口よりお知らせください。
