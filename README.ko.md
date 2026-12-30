🌐 [繁體中文](README.md) | [English](README.en.md) | [日本語](README.ja.md) | **한국어**

# VTPulse — VTuber 방송 하이라이트 자동 추출 및 미디어 도구

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

**VTPulse**(기존 `vtuber_clipper` 폴더 구조와 하위 호환)는 **Rust(고속 채팅·히트맵 사전 필터링, 순수 Python 자동 폴백 지원) + Whisper(로컬 음성 인식) + Gemini / OpenAI 호환 / 로컬 Ollama(AI 하이라이트 분석) + FFmpeg(무손실·프레임 정밀 컷 편집)** 을 결합한 데스크톱 앱입니다. 4개 국어 UI(번체 중국어 / 영어 / 일본어 / 한국어)를 지원하며 YouTube, Twitch, Bilibili 방송 URL에서 타임코드와 제목이 포함된 하이라이트 클립을 자동으로 생성합니다.

---

## 5대 메인 탭 개요

1. **탭 1: 🎬 방송 하이라이트 편집** — URL 불러오기 / 원본 다운로드 생략 모드 / 다중 IN-OUT 구간 관리, 노래 방송 곡 분할 모드, Step 1 핫스팟 사전 필터링 → Step 2 AI 하이라이트 분석 → 무손실 또는 정밀 재인코딩 컷, 미리보기 미세 조정, NLE 타임라인 내보내기(FCPXML / EDL / XML).
2. **탭 2: 🎙️ 보컬 / 배경음 분리** — 격리 환경 `bin/audio_separator/`(BS-RoFormer / Mel-Band RoFormer / HTDemucs) 통합. 초보자용 5가지 출력 모드 선택, 원본 파일과 같은 폴더에 출력, OBS 멀티 오디오 트랙 자동 감지 및 원클릭 무손실 추출 지원.
3. **탭 3: 📝 영상 → SRT 자막 변환** — 멀티 엔진 로컬 ASR(`faster-whisper`, `Const-me DirectCompute`, `whisper.cpp`, `openai-whisper`, 격리 환경 `Cohere Transcribe 2`, 사용자 지정 ASR), 가사/텍스트 강제 정렬, 이중/다국어 AI 자막 번역 및 고유명사 사전 교정 지원.
4. **탭 4: 📥 전 플랫폼 영상 다운로드** — VOD·재생목록·채널 백그라운드 대기열 다운로드, 이어받기 및 중복 방지 지원.
5. **탭 5: 🖼️ 이미지 / GIF 다운로드** — 여러 URL의 이미지 및 GIF 일괄 다운로드.

---

## 🚀 초보자 3단계 간편 설치 (Windows 권장)

1. **다운로드 및 압축 해제**: GitHub 페이지 우측 상단의 초록색 **`Code` → `Download ZIP`** 을 눌러 원하는 폴더에 압축을 풉니다.
2. **더블클릭으로 실행**: 폴더 안의 **`00_Windows Launch Tool.bat`** 을 더블클릭합니다(`.venv` 생성, 필수 패키지 설치, 바탕화면 `VTPulse` 바로가기 생성까지 자동 처리됩니다. macOS는 `00_macOS Launch Tool.command`, Linux는 `00_Linux Launch Tool.sh` 실행).
3. **환경 점검 및 AI 설정**:
   - 첫 실행 시 필수 도구가 없으면 **환경 점검 마법사**가 표시됩니다(마법사 우측 상단에서 바로 한국어로 전환 가능).
   - AI 하이라이트 분석을 사용하려면 메인 화면의 **AI 설정** → **🔑 무료 키 발급** 에서 API 키를 붙여넣고 **🔌 연결 테스트** 확인 후 **저장 및 적용** 을 누르세요.

---

## 고급 환경 및 선택 구성 요소

### 1. 필수 환경 및 버전
- **Python**: **Python 3.11 권장** (Python 3.9–3.12 지원, 독립 `.venv` 가상 환경 권장).
- **yt-dlp (단독 실행 파일 우선)**:
  - `yt-dlp >= 2025.10.22` 부터 Python 3.10+가 필요합니다.
  - **Windows에서는 단독 실행 파일 `yt-dlp.exe` 를 최우선으로 사용합니다**(프로젝트 루트, `bin/yt-dlp.exe`, WinGet 또는 `PATH` 지원).
- **FFmpeg**: `PATH`, WinGet, 프로젝트 루트 또는 `bin/`에서 자동 감지하며 NVIDIA NVENC / AMD AMF / Intel QSV / CPU `libx264` 인코더를 자동 선택합니다.
- **Node.js 또는 Deno**: YouTube 1080p 및 멤버십 영상 JS 검증에 사용됩니다.
- **Rust 도구 모음(선택)**: `rust_core`를 소스에서 직접 빌드할 때만 필요하며, 없어도 순수 Python 엔진으로 자동 폴백되어 모든 기능이 정상 동작합니다.

### 2. 수동 설치 (`requirements.txt`)
```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
pip install -r requirements.txt

# 선택: 60fps 하드웨어 가속 트리밍 미리보기 (미설치 시 내장 Tkinter 창 사용)
pip install "PySide6>=6.6.0,<7.0.0"
```

---

## `bin/` 선택 사전 빌드 바이너리 안내

대용량 사전 빌드 바이너리(`bin/whisper-cli.exe`, `bin/whisper_gpu/` 등)는 Git 저장소에 포함되지 않습니다. 자세한 내용은 [bin/README.md](bin/README.md)를 참고하세요. 별도 바이너리 없이도 `faster-whisper`(CUDA/CPU)로 바로 사용할 수 있습니다.

상세 사용 설명서는 [PROGRAM_GUIDE.md](PROGRAM_GUIDE.md) (번체 중국어)를 참고하세요.

---

## 배포 전 보안 및 유출 점검

```powershell
python scripts/pre_release_check.py
python scripts/pre_release_check.py --export-zip release_vtpulse_src.zip
```

---

## 라이선스 및 감사

본 프로젝트는 **MIT License** 로 배포됩니다([LICENSE](LICENSE) / [THIRD_PARTY_LICENSES.md](THIRD_PARTY_LICENSES.md) (번체 중국어)). [yt-dlp](https://github.com/yt-dlp/yt-dlp), [FFmpeg](https://ffmpeg.org/), [faster-whisper](https://github.com/SYSTRAN/faster-whisper), [whisper.cpp](https://github.com/ggerganov/whisper.cpp), [Const-me/Whisper](https://github.com/Const-me/Whisper), [python-audio-separator](https://github.com/nomadkaraoke/python-audio-separator), [BS-RoFormer / Mel-Band RoFormer](https://github.com/ZFTurbo/Music-Source-Separation-Training), [HTDemucs](https://github.com/facebookresearch/demucs), [Cohere Transcribe](https://huggingface.co/CohereLabs), [PySide6](https://doc.qt.io/qtforpython-6/) 등 오픈소스 프로젝트에 감사드립니다.

- **커뮤니티 자료 및 음성 감사**: 클립 참고용으로 [灰妲語音博物館 (dada-vtuber-button.vercel.app)](https://dada-vtuber-button.vercel.app)을 구축해 주신 X 사용자 **彼得與狼 (@tn604000)** 님과 음성 본인인 **灰妲 ([@ReLiveDaDa](https://www.youtube.com/@ReLiveDaDa))** 님께 감사드립니다. 관련 효과음은 로컬 재미용 이스터에그 및 감사 표시 목적으로만 사용되며 공식 보증을 의미하지 않습니다. 권리자께서 수정이나 삭제를 원하실 경우 Issue 또는 연락 채널로 알려주시기 바랍니다.
