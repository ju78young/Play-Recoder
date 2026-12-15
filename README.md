# Play-Recoder

VCR 개념의 동영상 플레이리스트 플레이어 + 덱링크 녹화 프로그램.
윈도우와 맥 모두 지원합니다. Python 표준 라이브러리 + ffmpeg 기반이라
추가 패키지 설치가 필요 없습니다.

## 기능

### 재생 탭
- 우측 동영상 목록, 드래그로 순서 변경, 두 번 눌러 재생, 끝나면 다음 파일 자동 재생
- 폴더 경로로 불러오기, 파일 끌어다 놓기
- **XDCAM HD422 소니 코덱(MXF MPEG-2 4:2:2)** 재생 (ffmpeg 실시간 변환, 1080i 디인터레이스)
- VCR 조작부: 이전 / 되감기 / 재생 / 일시정지 / 정지 / 빨리감기 / 다음
- 조그: -1분 -10초 -1초 +1초 +10초 +1분, 재생 속도 0.5~2배속
- 테이프 카운터식 현재 위치 표시, 진행 바 눌러 이동, 전체화면
- 플레이리스트 저장 / 불러오기 (`playlists/` 폴더에 JSON)

### 녹화 탭
- 덱링크 SDI 입력 녹화 (ffmpeg decklink 장치 자동 조회)
- 코덱 선택: **H.264 MP4** / **소니 XDCAM HD422 MXF** (50Mbps, 4:2:2, PCM 24bit)
- 빨간 녹화 버튼, 녹화 중 표시와 경과 시간
- 저장 폴더·파일 이름 지정, 녹화 끝나면 목록에 바로 추가 옵션
- 덱링크가 없으면 안내만 표시하고 재생 기능은 정상 동작
  (테스트 신호로 코덱 경로 확인 가능)

### 덱링크 포트 배정 (Duo 2 기준 4포트 중 3개)
- 녹화 입력 1 / 재생 출력 1 / 모니터 출력 1을 녹화 탭에서 각각 선택
- 같은 포트를 두 곳에 배정하면 저장할 때 막습니다
- 재생 탭 VCR 조작부의 [재생 출력] [모니터 출력] 버튼으로 SDI 출력 시작·정지
- 모니터 화면은 재생 화면 또는 녹화 입력(들어오는 신호) 중 선택
  (녹화와 같은 입력 동시 열기는 카드·드라이버에 따라 실기 확인 필요)

### 구글 드라이브 자동 업로드
- 녹화 파일을 로컬에 저장한 뒤 드라이브로 자동 업로드 (설정에서 켜고 끄기)
- 인증은 **rclone**에 맡깁니다. 자격증명은 코드에 없습니다.
  1. [rclone](https://rclone.org/downloads/) 설치
  2. 터미널에서 `rclone config` → 구글 드라이브 연결 (자기 계정으로 로그인)
  3. 프로그램 녹화 탭에서 원격 이름(예: `gdrive:`)과 폴더 입력 후 켜기
- 업로드 상태 표시, 실패 시 자동 재시도(3회) + 수동 재시도 버튼
- rclone 연결 전에도 로컬 저장은 정상 동작합니다.

## 실행

준비물: Python 3.10+, ffmpeg (덱링크 녹화는 decklink 포함 빌드 +
Blackmagic Desktop Video 드라이버 필요)

- 윈도우: `run.bat` 더블클릭
- 맥: `run.command` 더블클릭 (처음엔 우클릭 → 열기)
- 직접: `python3 server.py` → 브라우저가 자동으로 열립니다 (포트 8090)

ffmpeg를 앱 폴더에 같이 두면 그걸 먼저 씁니다 (`ffmpeg.exe` / `ffmpeg`).

## 윈도우 설치 파일 빌드

PyInstaller로 단일 exe를 만들 수 있습니다.

```
pip install pyinstaller
pyinstaller --onefile --name PlayRecoder --add-data "static;static" server.py
```

맥은 `--add-data "static:static"` 으로 바꿉니다.
ffmpeg.exe와 rclone.exe를 exe 옆에 같이 배포하면 됩니다.

## 구조

- `server.py` — 서버 본체 (표준 라이브러리만 사용)
- `static/index.html` — 화면 (재생/녹화 탭, VCR 조작부)
- `tests/test_server.py` — 자동 시험
- 실행 중 생기는 것: `settings.json`, `playlists/`, `uploads/`, `recordings/`
