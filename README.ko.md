🌐 [繁體中文](README.md) | [English](README.en.md) | [日本語](README.ja.md) | **한국어**

# VTPulse — VTuber 방송 하이라이트 자동 추출 및 미디어 도구

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

🏠 **공식 소개 및 빠른 다운로드 페이지**: [https://5412km-blip.github.io/VTPulse/](https://5412km-blip.github.io/VTPulse/) | 📦 **최신 버전 다운로드 (Releases)**: [GitHub Releases](https://github.com/5412km-blip/VTPulse/releases/latest)

**VTPulse**(기존 `vtuber_clipper` 폴더 구조와 하위 호환)는 **Rust(고속 채팅·히트맵 사전 필터링, 순수 Python 자동 폴백 지원) + Whisper(로컬 음성 인식) + Gemini / OpenAI 호환 / 로컬 Ollama(AI 하이라이트 분석) + FFmpeg(무손실·프레임 정밀 컷 편집)** 을 결합한 데스크톱 앱입니다. 4개 국어 UI(번체 중국어 / 영어 / 일본어 / 한국어)를 지원하며 YouTube, Twitch, Bilibili 방송 URL에서 타임코드와 제목이 포함된 하이라이트 클립을 자동으로 생성합니다.

---

## 5대 메인 탭 개요

1. **탭 1: 🎬 방송 하이라이트 편집** — URL 불러오기 / 원본 다운로드 생략 모드 / 다중 IN-OUT 구간 관리, 노래 방송 곡 분할 모드, Step 1 핫스팟 사전 필터링 → Step 2 AI 하이라이트 분석 → 무손실 또는 정밀 재인코딩 컷, 미리보기 미세 조정, NLE 타임라인 내보내기(FCPXML / EDL / XML).
2. **탭 2: 🎙️ 보컬 / 배경음 분리** — 격리 환경 `bin/audio_separator/`(BS-RoFormer / Mel-Band RoFormer / HTDemucs) 통합. 초보자용 5가지 출력 모드 선택, 원본 파일과 같은 폴더에 출력, OBS 멀티 오디오 트랙 자동 감지 및 원클릭 무손실 추출 지원.
3. **탭 3: 📝 영상 → SRT 자막 변환** — 멀티 엔진 로컬 ASR(`faster-whisper`, `Const-me DirectCompute`, `whisper.cpp`, `openai-whisper`, 격리 환경 `Cohere Transcribe 2`, 사용자 지정 ASR), 가사/텍스트 강제 정렬, 이중/다국어 AI 자막 번역 및 고유명사 사전 교정 지원.
4. **탭 4: 📥 전 플랫폼 영상 다운로드** — VOD·재생목록·채널 백그라운드 대기열 다운로드, 이어받기 및 중복 방지 지원.
5. **탭 5: 🖼️ 이미지 / GIF 다운로드** — 여러 URL의 이미지 및 GIF 일괄 다운로드.

---

## 📊 시트 일괄 처리 및 공식 Google 스프레드시트 템플릿 (For VTPulse use)

- **📋 공식 템플릿 원클릭 사본 만들기**: [공식 'For VTPulse use' Google 스프레드시트 템플릿 복사하기](https://docs.google.com/spreadsheets/d/1FiD4LWdRxlclDhR69bvoRrtjI4aFYJPGQ0ulguu6hkw/copy)
  - 링크를 클릭하면 **본인의 Google 드라이브**에 개인 사본이 바로 생성되어 자유롭게 수정할 수 있습니다(원본 템플릿은 읽기 전용이므로 다른 사용자와 내용이 덮어써지지 않습니다).
- **✨ 두 가지 핵심 특징**:
  - **자유로운 개인화 호환**: 기본 헤더는 `A1` 공백(`🔄 Update` 버튼 및 상태 드롭다운용), `B1` `直播名稱/Stream Title`, `C1` `直播日期/Stream Date`, `D1` `時間軸/Timestamps`(방송당 1행, 셀 내 여러 줄 줄바꿈)로 구성됩니다. 개인 사본에서 열 이름 변경, 열 순서 이동, 사용자 지정 열 삽입을 자유롭게 해도 제자리 업데이트 시 기존 `A`열 상태와 `B`열 하이퍼링크를 절대 덮어쓰지 않습니다.
  - **국제 4개 국어 2-in-1 Apps Script 내장 (Google Sheets API 신청 불필요)**: '방송 자동 수집(YouTube Data API v3)'과 'VTPulse 양방향 동기화(웹 앱)'를 하나로 통합했으며, 번체 중국어 / 영어 / 일본어 / 한국어를 자동 감지합니다(시트 상단 메뉴에서 수동 전환 가능). 방송 날짜는 스프레드시트 시간대를 따르므로 `파일 → 설정`에서 현지 시간대로 맞출 수 있습니다.
- **⚡ 초간단 3단계 시작하기**:
  1. 위의 `/copy` 링크를 눌러 개인 사본을 생성합니다(또는 VTPulse **표 일괄 처리 → 📑 템플릿** 메뉴에서 열기).
  2. 개인 사본에서 **확장 프로그램 → Apps Script → 배포 → 새 배포 → 웹 앱**(**실행 주체: 나** / **액세스 권한: 모든 사용자**)으로 배포해 `.../exec` URL을 발급받습니다(시트 상단 메뉴에서 연결 시크릿을 설정하면 시트를 비공개로 유지한 채 안전하게 연동할 수 있습니다).
  3. 발급받은 `.../exec` URL(및 시크릿)을 VTPulse 표 일괄 처리 창의 Webhook 칸에 붙여넣고 **🔌 연결 테스트**를 누르면 바로 양방향 읽기·쓰기를 사용할 수 있습니다.
- **💾 완전 오프라인 대안 (로컬 전용 모드 친화)**: Google 계정을 연동하지 않거나 **🔒 로컬 전용 모드(`local_only`)**를 활성화한 경우, VTPulse **표 일괄 처리 → 📑 템플릿**에서 동일한 구조의 로컬 `.xlsx` 템플릿을 원클릭으로 내보내 오프라인으로 사용할 수 있습니다.

---

## 🚀 초보자 3단계 간편 설치 (Windows 권장)

1. **다운로드 및 압축 해제**: [공식 소개 페이지](https://5412km-blip.github.io/VTPulse/) 또는 [GitHub Releases](https://github.com/5412km-blip/VTPulse/releases/latest)에서 최신 `VTPulse-x.x.x.zip` 파일을 다운로드한 뒤(GitHub 우측 상단의 초록색 **`Code` → `Download ZIP`** 도 가능), 순수 영문 경로 폴더(예: `C:\VTPulse`)에 압축을 풉니다.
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

## 면책 조항 및 저작권 안내

- 본 도구는 정당한 이용 권한이 있는 콘텐츠의 클립 편집 보조, 개인 학습 및 연구 목적으로만 제공됩니다.
- 사용자는 YouTube, Twitch, X, Instagram, Bilibili 등 각 플랫폼의 서비스 약관, 관련 저작권법 및 각 크리에이터·VTuber 소속사의 2차 창작·클립 가이드라인을 직접 준수해야 합니다.
- 무단 영리 재배포나 유료 멤버십·DRM 보호 우회 등의 용도로 사용하지 마세요. 사용자의 개별 행위에 대해 개발자는 책임을 지지 않습니다.

---

## 라이선스 및 감사

본 프로젝트는 **MIT License** 로 배포됩니다([LICENSE](LICENSE) / [THIRD_PARTY_LICENSES.md](THIRD_PARTY_LICENSES.md) (번체 중국어)). [yt-dlp](https://github.com/yt-dlp/yt-dlp), [FFmpeg](https://ffmpeg.org/), [faster-whisper](https://github.com/SYSTRAN/faster-whisper), [whisper.cpp](https://github.com/ggerganov/whisper.cpp), [Const-me/Whisper](https://github.com/Const-me/Whisper), [python-audio-separator](https://github.com/nomadkaraoke/python-audio-separator), [BS-RoFormer / Mel-Band RoFormer](https://github.com/ZFTurbo/Music-Source-Separation-Training), [HTDemucs](https://github.com/facebookresearch/demucs), [Cohere Transcribe](https://huggingface.co/CohereLabs), [PySide6](https://doc.qt.io/qtforpython-6/) 등 오픈소스 프로젝트에 감사드립니다.

- **커뮤니티 자료 및 음성 감사**: 클립 참고용으로 [灰妲語音博物館 (dada-vtuber-button.vercel.app)](https://dada-vtuber-button.vercel.app)을 구축해 주신 X 사용자 **彼得與狼 (@tn604000)** 님과 음성 본인인 **灰妲 ([@ReLiveDaDa](https://www.youtube.com/@ReLiveDaDa))** 님께 감사드립니다. 관련 효과음은 로컬 재미용 이스터에그 및 감사 표시 목적으로만 사용되며 공식 보증을 의미하지 않습니다. 권리자께서 수정이나 삭제를 원하실 경우 Issue 또는 연락 채널로 알려주시기 바랍니다.

---

## 💬 문제 제보 및 의견 피드백 (Feedback & Support)

편하신 채널을 직접 선택해 의견을 보내주세요 (**GitHub 계정이 없어도 바로 제보할 수 있습니다**):

- 📝 **GitHub 계정 불필요: 사용 후기 및 문제 제보 (Google 설문지)** — [**Google 설문지 열기**](https://forms.gle/W8M8junZjNhEzd7w7) (**GitHub 가입·로그인 불필요** — 누구나 바로 문제 제보나 개선 의견을 작성할 수 있습니다)
- 💡 **기능 건의 및 사용 토론 (GitHub Discussions)** — [**GitHub Discussions 바로가기**](https://github.com/5412km-blip/VTPulse/discussions) (**비로그인 상태로 열람 가능**하며, 로그인 후 새 기능 제안·투표 및 사용 팁 교류에 참여할 수 있습니다)
- 🐛 **버그 제보 (GitHub Issue 양식)** — [**GitHub Issue 양식 열기**](https://github.com/5412km-blip/VTPulse/issues/new/choose) (**GitHub 로그인 필요** — OS, 모듈, 재현 단계를 구조화된 양식으로 제출해 수정 진행 상황을 추적할 수 있습니다)
