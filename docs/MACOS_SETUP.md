# macOS(.app) 설치·운영 안내 — Play-Recoder

이 문서는 **Apple Silicon 맥(예: 맥미니 M4)** 에서 Play-Recoder 를 쓰는 방법과
**Blackmagic UltraStudio 4K Mini / UltraStudio Mini Recorder·Mini Monitor(1포트 장치)**
지원 내용을 정리한 것입니다. DeckLink Duo 2 4포트는 기존
[docs/DECKLINK_SETUP.md](DECKLINK_SETUP.md) 그대로 동작합니다.

> 요약: ① Blackmagic Desktop Video 설치 → ② 덱링크용 ffmpeg(맥) 준비 →
> ③ `Play-Recoder-<버전>-macOS-arm64.dmg` 를 Applications 로 끌어놓기 →
> ④ 처음 한 번 우클릭 → [열기] → ⑤ ⚙ 설정 › 장치 점검에서 장치·포트 확인.

---

## 1. 맥에서 달라진 것

| 항목 | 내용 |
|---|---|
| 실행 파일 | `Play-Recoder.app` (Apple Silicon arm64, PyInstaller .app 꾸러미) |
| 쓰는 데이터 폴더 | `~/Library/Application Support/Play-Recoder` — 설정(`settings.json`)·로그·업로드·녹화·플레이리스트. `.app` 안은 쓰지 않습니다(예전에 exe 옆에 있던 `playlists/` 는 자동 복사). |
| ffmpeg 찾기 순서 | 설정의 **ffmpeg 경로** → 앱 꾸러미 안(`Contents/Frameworks/bin`, `Contents/Resources/bin`) → `/opt/homebrew/bin` → `/opt/homebrew/opt/ffmpegdecklink/bin` → `/usr/local/bin` → PATH. 이 중 **decklink 입출력이 들어 있는 빌드를 먼저 고릅니다.** |
| 인코더 | `h264_videotoolbox` 우선 → `libx264`(또는 `h264_videotoolbox`) 폴백. 녹화 파일은 `hevc_videotoolbox` 도 같은 방식. Windows 의 NVENC/QSV/AMF 경로는 그대로입니다. |
| 프로세스 | macOS 에서는 전용 PowerShell/`taskkill` 코드를 쓰지 않고 `/bin/sh`·일반 종료를 씁니다. |
| 자동 업데이트 | 맥은 `Play-Recoder-macos-arm64.zip`(앱 꾸러미) 또는 `.dmg` 를 받아 `.app` 을 통째로 교체합니다(§5). |

앱에 함께 넣는 ffmpeg(워크플로의 `eugeneware/ffmpeg-static` arm64 정적 빌드)는 **일반 재생·미리보기용**이며
덱링크 입출력은 들어 있지 않습니다(nonfree 라이선스 때문에 재배포 불가). 그래서 맥에서는
**덱링크 ffmpeg 를 따로 두는 것**이 녹화·PGM 송출의 전제입니다.

## 2. 준비물 (맥)

1. **Blackmagic Desktop Video** — 블랙매직 공식 사이트의 macOS용(최신, Apple Silicon 지원)을 설치하고 재부팅합니다.
   - Desktop Video Setup 이 보이면 드라이버가 설치된 것입니다 (앱의 장치 점검 '드라이버' 줄에 'Desktop Video 설치됨').
   - UltraStudio 4K Mini 는 Apple Silicon 지원 장치입니다.
   - **Discontinued 제품(구형 UltraStudio Mini Recorder / Mini Monitor)** 은 Apple Silicon 호환이 되지 않을 수 있습니다 —
     장치가 점검 목록에 보이지 않으면 드라이버·장치 사양을 먼저 확인하세요. (지원 코드는 어느 맥에서나 동작합니다)
2. **덱링크용 ffmpeg (--enable-decklink --enable-nonfree)**
   - 방법 A — Homebrew 의 `ffmpegdecklink`(ffmpeg-dl/ffprobe-dl 로 설치, keg-only):
     ```bash
     brew tap amiaopensource/amiaos
     brew install ffmpegdecklink
     # 보통 /opt/homebrew/opt/ffmpegdecklink/bin/ffmpeg-dl 에 설치됩니다.
     ```
     앱의 ffmpeg 찾기 순서에 `/opt/homebrew/opt/ffmpegdecklink/bin` 이 포함돼 있어 따로 지정하지 않아도 잡힙니다.
     (배포판 버전에 따라 위치가 다르면 ⚙ 설정 › **ffmpeg 경로**에 그 폴더나 `ffmpeg-dl` 파일을 지정하세요.)
   - 방법 B — FFmpeg 소스를 Blackmagic DeckLink SDK 와 함께 직접 빌드:
     ```bash
     # DeckLink SDK(macOS): Blackmagic 다운로드 → Mac/include/DeckLinkAPI.h 등
     git clone https://git.ffmpeg.org/ffmpeg.git && cd ffmpeg
     ./configure --prefix="$HOME/ffmpeg-decklink" --enable-decklink --enable-nonfree \
       --extra-cflags="-I$HOME/decklink-sdk/Mac/include" \
       --extra-cxxflags="-I$HOME/decklink-sdk/Mac/include" \
       --extra-ldflags="-F$HOME/decklink-sdk/Mac/Library" \
       --enable-gpl --enable-libx264
     make -j"$(sysctl -n hw.ncpu)" && make install
     ```
     결과 `~/ffmpeg-decklink/bin/ffmpeg`, `ffprobe` 를 ⚙ 설정 › **ffmpeg 경로**에 지정합니다.
     - 이 경로 안내는 일반적인 FFmpeg·SDK 구성 기준이며 이 작업 환경(리눅스)에서 맥 빌드를 직접 시험하지 못했습니다.
       Homebrew(방법 A)가 가장 간단합니다.
   - 확인: `ffmpeg -hide_banner -devices | grep decklink` 와 `ffmpeg -hide_banner -sinks decklink`,
     `ffmpeg -hide_banner -sources decklink` 가 장치를 보여 주면 됩니다.
3. (선택) Homebrew 일반 ffmpeg — 앱에 함께 들어가는 ffmpeg 가 없는 빌드일 때 `brew install ffmpeg`.

## 3. 설치

1. GitHub Releases 에서 `Play-Recoder-<버전>-macOS-arm64.dmg` 를 받아 엽니다.
2. `Play-Recoder.app` 을 Applications 로 끌어놓습니다.
3. 처음 한 번은 서명(ad-hoc)만 되어 있어 '확인되지 않은 개발자' 경고가 나옵니다 →
   앱을 **우클릭 → 열기** → [열기]. (이후에는 더블클릭으로 열립니다.)
   - "손상된 앱" 이라고 나오면: `xattr -dr com.apple.quarantine /Applications/Play-Recoder.app`
4. 앱을 열면 기본 브라우저에 `http://127.0.0.1:8090/` 화면이 뜹니다.
   - 터미널에서 직접: `./Play-Recoder.app/Contents/MacOS/Play-Recoder --version` / `--self-check`
   - 창은 하나만 주인으로 인정됩니다(다른 탭은 음소거 안내 화면).

## 4. UltraStudio 4K Mini · 1포트 장치 지원

### 장치는 입력/출력 방향으로 구분됩니다

`ffmpeg -sources decklink`(입력 가능) 와 `ffmpeg -sinks decklink`(출력 가능) 목록을 함께 읽어
장치마다 입출력 가능 여부를 판별합니다. 오래된 ffmpeg(`-sources` 미지원)는 `-list_devices 1` 로
대체하고, 한쪽 목록만 얻으면 이름(`Recorder`/`Monitor`)으로 방향을 보충합니다.

| 장치 | 가능한 일 | 앱의 자동 배정 |
|---|---|---|
| **UltraStudio 4K Mini** (Thunderbolt 3, 12G-SDI 입력 1 + 출력 1 동시, HDMI 입·출력) | 입력+출력 **동시**(풀듀플렉스) | **PGM 출력 = 이 장치, 녹화 입력 = 이 장치** (같은 이름으로 동시 사용). 물리 PVW 출력 포트 없음 → 화면 PVW 미리보기 사용. 패스스루 없음. |
| **UltraStudio Mini Recorder** / DeckLink … Recorder 등 입력 전용 | 입력(캡처)만 | **녹화 CH1·CH2 입력 = 이 장치**(한 번에 한 채널). SDI PGM 출력 없이 화면 미리보기(PGM)로 재생·녹화. |
| **UltraStudio Mini Monitor** / DeckLink … Monitor 등 출력 전용 | 출력(PGM 송출)만 | **PGM 출력 = 이 장치.** 녹화 없음. PVW 물리 출력 없음(화면 미리보기). |
| Recorder + Monitor 둘 다 | 입력 1 + 출력 1 | 녹화 입력 = Recorder, PGM 출력 = Monitor |
| DeckLink Duo 2 4포트 (`… (1)`~`(4)`) | 포트마다 입력/출력 겸용(한 포트는 한 번에 하나) | **기존 그대로** — 1번 PGM / 2번 하이퍼덱 입력 / 3번 패스스루 / 4번 예비 |

- **`-duplex_mode full`**: UltraStudio 4K Mini 처럼 번호 없는 풀듀플렉스 장치를 입력에 열 때는
  `-duplex_mode full` 을 붙여 1080i/1080p/4K 를 오가며 입력·출력을 동시에 열 수 있게 합니다.
  Duo 2 의 각 포트(`(1)`~`(4)`)에는 붙이지 않습니다(같은 포트 동시 입출력 불가는 기존 경고 그대로).
- **같은 장치 입·출력 경고 완화**: UltraStudio 4K Mini 는 같은 이름을 PGM 출력과 녹화 입력에 함께
  배정해도 경고하지 않고 정상 동작합니다. Duo 2 에서 입력·출력이 같은 포트면 예전처럼 경고만 띄웁니다.
- 장치 목록·드롭다운에는 장치 이름 옆에 `입력+출력 동시 사용 (풀 듀플렉스)` · `입력 전용 (녹화)` ·
  `출력 전용 (PGM 송출)` · `입력/출력 겸용 (한 포트는 한 번에 하나)` 가 붙습니다.
- ⚙ 설정 › **덱링크 포트 배정** 아래에 장치별 방향과 자동 배정이 표시됩니다. 서버 응답
  (`/api/decklink/devices`)에 `device_info`, `auto_roles`, `default_inputs` 가 추가됐습니다.

### SDI 출력 규격 (1080i59.94 / 1080p / 4K)

⚙ 설정 › **1번 · SDI 출력 규격**에서 고릅니다. 기본은 방송 표준 `1080i59.94` 입니다.

| 규격 | 해상도·프레임 | 비고 |
|---|---|---|
| `1080i59.94` (기본) | 1920×1080, 29.97 fps, TFF 인터레이스 | 방송 표준 · 기존과 동일 |
| `1080p29.97` | 1920×1080, 29.97 fps 프로그레시브 | 기존 |
| `1080p59.94` | 1920×1080, 59.94 fps 프로그레시브 | 3G-SDI (신규) |
| `720p59.94` | 1280×720, 59.94 fps | 기존 |
| `2160p29.97` | 3840×2160, 29.97 fps 프로그레시브 | **4K UHD · 12G-SDI** (신규, UltraStudio 4K Mini 등) |

- 4K 는 프레임당 16.6MB(uyvy422)를 파이프로 흘려보내므로 CPU·메모리 대역폭을 1080i 의 약 4배 씁니다.
  맥미니 M4 에서 되지만, 방송 운용이 1080i59.94 라면 그대로 두는 것이 가장 가볍습니다.
- SDI 입력(녹화)은 ffmpeg decklink 자동 감지로 1080i / 1080p / 4K 입력을 받습니다.
  녹화 해상도(코덱·해상도)는 녹화 탭에서 따로 고릅니다.
- 규격을 바꾼 뒤 SDI 출력을 껐다 켜면(또는 앱 재시작) 적용됩니다.

### 이번에 확인하지 못한 것 (실기 확인 필요)

- 이 작업 환경은 리눅스(덱링크·맥 없음)라, 파싱·명령·자동 배정·업데이터 스크립트는 가짜 ffmpeg 출력과
  모의 데이터로 시험했습니다. **실제 UltraStudio 4K Mini + 맥 + Desktop Video** 에서 아래를 확인해야 합니다:
  - `ffmpeg -sources/-sinks decklink` 에 `UltraStudio 4K Mini` 가 보이는지
  - PGM 출력과 녹화 입력을 같은 장치로 동시에 켰을 때 `-duplex_mode full` 로 둘 다 열리는지
  - 2160p29.97·1080p59.94 로 출력했을 때 수신 장비가 그 규격으로 인식하는지
  - 4K 입력 캡처·녹화와 4K 송출을 동시에 할 때 성능(프레임 누락) 여부

## 5. 맥 자동 업데이트

- 릴리즈에 `Play-Recoder-macos-arm64.zip` (`.app` 꾸러미) 이 있으면 그것을, 없으면
  `Play-Recoder-*-macOS-arm64.dmg` 를 받습니다. Windows 용 `Play-Recoder-windows.zip` 은 고르지 않습니다.
- 받은 zip 은 Python 으로 풀지 않고(심볼릭 링크·실행 권한 보존) 업데이터 스크립트가 `ditto -x -k` /
  `hdiutil attach` 로 꺼낸 뒤:
  1. 옛 앱이 완전히 꺼질 때까지 최대 15초 기다리고, 남아 있으면 `kill -9`
  2. 새 꾸러미를 검증하고 `xattr -dr com.apple.quarantine` + `codesign --force --deep --sign -`(ad-hoc)
  3. 지금 실행 중인 `Play-Recoder.app` 을 `.old` 로 옮기고 새 꾸러미를 같은 자리에 복사(실패하면 옛 앱 복구)
  4. `open -n Play-Recoder.app` 으로 다시 실행
- 설정·플레이리스트·녹화 파일은 `~/Library/Application Support/Play-Recoder` 에 있어 꾸러미를 바꿔도 그대로입니다.
- 업데이트 작업 파일은 `~/Library/Application Support/Play-Recoder/.update` 에 풀리고 결과는 `.update-result.txt` 에 남습니다.
- 앱이 쓰기 어려운 자리(읽기 전용 볼륨·다른 사용자 소유 `/Applications`)에 있으면 교체가 실패하고 옛 앱으로 다시 켜집니다.
  Finder 로 Applications 에 끌어놓은 앱은 보통 현재 사용자 소유라 문제없습니다.

## 6. 맥 빌드 (개발자용)

- `.github/workflows/build-macos.yml` — GitHub Actions(macos-15, arm64 러너):
  1) ubuntu 테스트 → 2) ffmpeg·ffprobe arm64 정적 빌드(`eugeneware/ffmpeg-static b6.1.1`) 내려받기 →
  3) `icon.png` → `Play-Recoder.icns` → 4) `PyInstaller Play-Recoder-mac.spec` →
  5) ad-hoc 서명 + `--self-check` → 6) `.dmg` + 업데이트용 `.zip` + `SHA256SUMS.txt` →
  7) 태그(`v*`)면 Release 업로드.
  - 앱 토큰에 `workflows` 쓰기 권한이 없으면 `.github/workflows/build-macos.yml` 을 푸시할 수 없습니다.
    같은 내용을 `drafts/build-macos.yml` 에도 두었으니 GitHub 웹에서 새 파일로 올리면 됩니다.
- 로컬 맥 빌드:
  ```bash
  ./scripts/build_macos.sh                 # .app + .dmg + zip
  DOWNLOAD_FFMPEG=1 ./scripts/build_macos.sh   # 일반 ffmpeg 도 앱에 함께 넣기
  ```
- `--version` / `--self-check`: 창·서버 없이 버전과 묶인 앱 경로(`frozen`, `data_dir`, `static_index`, `writable`,
  `ffmpeg`)를 JSON 으로 확인합니다(워크플로가 이걸로 빌드를 검사).

## 7. 덱링크 ffmpeg 관련 자주 겪는 문제 (맥)

| 증상 | 원인 / 해결 |
|---|---|
| 장치 점검에서 덱링크 입출력 없음 | 앱에 함께 들어온 일반 ffmpeg만 찾은 경우입니다. 덱링크 ffmpeg(§2)를 `/opt/homebrew/opt/ffmpegdecklink/bin` 등에 두거나 ⚙ 설정 › ffmpeg 경로에 지정하세요. 앱은 decklink 가 들어 있는 빌드를 우선 선택합니다. |
| 장치가 목록에 없음 | Desktop Video 미설치/재부팅 안 함, 케이블·Thunderbolt 연결, 장치 사양(Apple Silicon 호환) 확인 후 [장치 다시 찾기]. |
| `Device is busy` / ffmpeg가 바로 죽음 | Duo 2 의 같은 포트를 두 번 연 경우(기존) 또는 다른 앱(OBS 등)이 UltraStudio 를 잡고 있는 경우. UltraStudio 4K Mini 는 이 앱 안에서 입·출력을 동시에 써야 하므로(같은 이름) 포트 배정이 자동 배정을 따르게 두세요. |
| 덱링크 ffmpeg에 `libx264` 가 없음 | 비GPL 빌드(amiaos ffmpegdecklink 등)는 `h264_videotoolbox` 로 인코딩합니다. 앱이 맥에서 videotoolbox 를 우선 쓰고, libx264 가 없으면 녹화 미리보기도 videotoolbox 로 바꿉니다. |
| 처음 열 때 '확인되지 않은 개발자' | 우클릭 → 열기 (또는 `xattr -dr com.apple.quarantine`). |
