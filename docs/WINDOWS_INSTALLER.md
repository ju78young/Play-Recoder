# Play-Recoder Windows 설치형 (`Play-Recoder-Setup-v<버전>.exe`)

현장 방송 PC의 표준 배포는 **설치형(Setup.exe)** 입니다. 기존 단일 파일
`Play-Recoder.exe` 와 `Play-Recoder-windows.zip` 은 그대로 병행합니다.

## 1. 설치하면 생기는 것

| 항목 | 내용 |
| --- | --- |
| 설치 위치 | `%LOCALAPPDATA%\Play-Recoder` (사용자 계정 전용 — 관리자 권한 불필요) |
| 실행 파일 | `%LOCALAPPDATA%\Play-Recoder\Play-Recoder.exe` (최상위) |
| 라이브러리 | `%LOCALAPPDATA%\Play-Recoder\_internal\` (PyInstaller `onedir`) |
| 바로가기 | 바탕화면 · 시작 메뉴 — 설치 중 작업(Tasks)에서 각각 고를 수 있음 |
| 제거 | Windows 설정 → 앱 → Play-Recoder, 또는 시작 메뉴의 `Play-Recoder 제거` |
| 제어판 표시 | 이름 · 버전 · 아이콘 · 제거 명령 등록 (HKCU, 사용자 계정) |

- 실행하면 검은 콘솔 창 없이 기본 브라우저에 조작 화면이 열립니다.
- `ffmpeg.exe` · `ffprobe.exe` 는 설치 파일에 들어 있지 않습니다. 같은 폴더 또는
  앱 설정의 **ffmpeg 경로**에 두세요. DeckLink SDI 출력에는 decklink 지원 ffmpeg 가 필요합니다.
- `icon.ico` 아이콘은 실행 파일과 바로가기에 박혀 있습니다.

## 2. 사용자 데이터 보존 (업데이트 · 제거)

설치형은 **프로그램 파일만** 바꿉니다. 아래 데이터는 앱 폴더가 아닌 사용자 폴더
또는 기존 경로에 남고, 업그레이드·제거해도 지우지 않습니다.

| 데이터 | 경로 |
| --- | --- |
| 저장한 플레이리스트(큐시트) | `%APPDATA%\Play-Recoder\playlists` (`server.py` 의 `DATA_DIR`) |
| 설정 · 로그 · 녹화 · 업로드 | `%LOCALAPPDATA%\Play-Recoder\` 의 `settings.json`, `logs\`, `recordings\`, `uploads\` |
| 기타 비밀 파일 | `stream_key.txt`, `oauth_client.json`, `oauth_token.json` (같은 폴더, 권한 600) |

- **업그레이드(덮어 설치)**: `[InstallDelete]` 가 `{app}\_internal` 만 비운 뒤 새 묶음을
  복사합니다. `settings.json`·`playlists`·`recordings`·`uploads`·`logs` 는 그대로 남습니다.
- **제거**: 제거할 때 “설정·플레이리스트·녹화 파일도 함께 삭제할까요?”를 묻습니다.
  기본값은 **아니오**(보존)입니다. 예를 고른 경우에만 `%APPDATA%\Play-Recoder` 와
  앱 폴더의 사용자 데이터를 지웁니다.
- 설치 중에는 `.installed-by-setup` 표식을 남겨 앱이 설치형임을 알아봅니다.
- 바탕화면 아이콘 작업을 해제하면 `.no_desktop_shortcut` 표식을 남겨, 첫 실행 때
  서버(`ensure_desktop_shortcut`)가 아이콘을 다시 만들지 않습니다. 아이콘을 만들었으면
  `.desktop_shortcut_done` 에 실행 파일 경로를 적어 중복 생성을 막습니다.

## 3. 자동 업데이트와의 충돌 방지

기존 앱 내 업데이트는 윈도우에서 `Play-Recoder-windows.zip`(단일 파일 exe)을
설치 폴더에 `robocopy` 로 덮어쓰는 방식입니다. `onedir`(실행 파일 + `_internal`)
설치본에 그 zip 을 덮으면 실행 파일과 라이브러리가 섞여 깨질 수 있습니다.

그래서 `server.py` 의 `Updater` 는 설치형(`frozen` + `.installed-by-setup` 또는
`unins000.exe`)을 감지하면(`Updater.install_mode == "installed"`) 앱 안에서 파일을
바꾸지 않고, 새 **`Play-Recoder-Setup-v<버전>.exe`** 를 내려받아 실행하도록 안내합니다.
`/api/update/status` 에는 `install_mode` 와 릴리즈에 있으면 선택된
`installer_asset`(`Play-Recoder-Setup-v*.exe`)이 함께 표시됩니다.

- 릴리즈에 Setup.exe 가 첨부돼 있으면 그 주소를 안내 메시지에 넣습니다.
- Setup.exe 가 없으면 릴리즈 페이지 주소를 안내합니다.
- 기존 포터블(단일 exe·zip) 빌드는 `install_mode == "portable"` 로 예전처럼
  앱 안 자동 업데이트를 그대로 씁니다.

## 4. 빌드 방법

```bash
# 어느 OS 에서나 — 스크립트·설정·묶음 구조 점검
python installer/build_installer.py --check

# Windows 빌드 PC — 실제 Setup.exe 생성
pip install pyinstaller
# Inno Setup 6 설치 후:
python installer/build_installer.py
# → dist/Play-Recoder-Setup-v<버전>.exe, dist/Play-Recoder-Setup-v<버전>.manifest.json
```

- PyInstaller 설정: `Play-Recoder-windows.spec` (`onedir` → `dist/Play-Recoder/Play-Recoder.exe`
  최상위 + `_internal\`). 사용자 데이터·비밀 파일은 묶음에 넣지 않습니다.
- Inno Setup 스크립트: `installer/Play-Recoder.iss` (`ISCC /DAppVersion=<버전>` 으로 컴파일).
- 버전은 `server.py` 의 `APP_VERSION` 을 기본으로 쓰고 `--version` 으로 덮을 수 있습니다.

### GitHub Actions 빌드

`.github/workflows/build-windows-installer.yml` 을 GitHub 웹에서 새 파일로 올리세요.
같은 내용의 초안이 저장소 안 `drafts/build-windows-installer.yml` 에 있습니다.
(자동 커밋 토큰에 `workflows` 쓰기 권한이 없어 초안으로 둡니다.)

- `v*` 태그 푸시 또는 `workflow_dispatch` 로 실행됩니다.
- ubuntu 에서 시험 전체 실행 → windows-latest 에서 PyInstaller onedir + Inno Setup 6 →
  Artifact 업로드, 태그이면 같은 GitHub Release 에 `Play-Recoder-Setup-v<버전>.exe` 첨부.
- 기존 `.github/workflows/build-windows.yml`(단일 `.exe` + `Play-Recoder-windows.zip`)은
  수정하지 않고 그대로 둡니다.

## 5. 배포 자산

| 자산 | 용도 |
| --- | --- |
| `Play-Recoder-Setup-v<버전>.exe` | **현장 표준** — 설치형 (onedir + Inno Setup) |
| `Play-Recoder-Setup-v<버전>.manifest.json` | 설치 파일 크기·SHA-256·설치 경로 기록 |
| `Play-Recoder.exe` | 포터블 단일 파일 (병행 유지) |
| `Play-Recoder-windows.zip` | 포터블 ZIP (병행 유지) |
| macOS `.dmg` / `Play-Recoder-macos-arm64.zip` | macOS 빌드 (`docs/MACOS_SETUP.md`) |
