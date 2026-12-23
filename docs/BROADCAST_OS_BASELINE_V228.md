# Play-Recoder v2.2.8 기준선 스냅샷 (Broadcast OS Phase 1)

> 기준 커밋: `da981936fbe2f2a1a33ed3e3202a3924c3401ab1` (tag `v2.2.8`, `origin/main`)
> 기준선 백업 브랜치: `backup/v2.2.8` (같은 커밋)
> 작업 브랜치: `feat/broadcast-os-v3`
> 작성일: 2026-12-24
> 이 문서는 리팩토링 전 기존 시스템의 크기·구조·API·테스트 기준선을 그대로 기록한 스냅샷이다.
> 기존 `REFACTORING_SPEC.md`(v2.1 명세, 40줄/2,784바이트)는 수정하지 않고 보존한다.

---

## 1. Git 기준선

| 항목 | 값 |
| --- | --- |
| HEAD | `da98193` — `fix: 소리 스레드 연결 대기·시험 버스 되돌림 — v2.2.8 전체 시험에서 미리보기 초기화·출력이 멈추던 문제 수정` |
| tag `v2.2.8` | `da981936fbe2f2a1a33ed3e3202a3924c3401ab1` (2026-12-23 07:44:23 +0900) |
| `origin/main` | `da98193` (로컬과 동일) |
| 작업 트리 | clean (`nothing to commit, working tree clean`) |
| 백업 브랜치 | `backup/v2.2.8` → `da98193` |
| 작업 브랜치 | `feat/broadcast-os-v3` |
| 앱 버전 상수 | `APP_VERSION = os.environ.get("PLAYRECODER_VERSION", "2.2.8")` (`server.py:108`) |

직전 v2.2.8 계열 커밋(최신 8건): `da98193`, `9ac5dcd`, `e69681b`, `7690f05`, `94cd4dc`, `91a77d1`, `90bcef1`, `039fe18`.

---

## 2. 파일 인벤토리

| 파일 | 줄 수 | 바이트 | 비고 |
| --- | ---: | ---: | --- |
| `server.py` | 10,622 | 462,611 | Python 표준 라이브러리 HTTP 서버 + 방송 엔진 전부 (단일 파일) |
| `static/index.html` | 6,955 | 369,129 | 인라인 `<style>` 1개 + 인라인 `<script>` 1개, 모든 화면·JS 포함 |
| `tests/test_server.py` | 6,541 | 321,734 | pytest 회귀 시험 **208개** (단일 파일) |
| `REFACTORING_SPEC.md` | 40 | 2,784 | v2.1 통합 리팩토링 명세 — **수정 금지, 그대로 보존** |
| `README.md` | — | 37,771 | 사용·설치·운영 설명 |
| `docs/DECKLINK_CHECKLIST.md` | — | 8,976 | DeckLink 수동 점검 |
| `docs/DECKLINK_SETUP.md` | — | 10,753 | DeckLink 설치 |
| `docs/MACOS_SETUP.md` | — | 13,860 | macOS 설치 |
| `docs/STABILITY_CHECKLIST_V227.md` | — | 11,357 | v2.2.7 안정성 수동 체크리스트 |
| `.github/workflows/build-windows.yml` | — | 1,302 | Windows 빌드 CI — **수정하지 않음** |
| `.github/workflows/build-macos.yml` | — | 8,878 | macOS 빌드 CI — **수정하지 않음** |
| `scripts/build_macos.sh` | — | — | macOS 빌드 보조 스크립트 |
| `Play-Recoder-mac.spec` | — | 4,074 | PyInstaller 스펙(추가 수정 없음) |

기존 `docs/` 4개 문서와 `REFACTORING_SPEC.md`, `.github/workflows/*` 는 Phase 1~2 에서 손대지 않았다.

---

## 3. `server.py` 구조 인벤토리

### 3.1 클래스 18개와 메서드 수

| # | 클래스 | 라인 | 메서드 | 책임 |
| --- | --- | ---: | ---: | --- |
| 1 | `Recorder` | 1520 | 19 | SDI 입력 녹화(CH1·CH2), FFmpeg 프로세스, MKV→MP4 마무리, 미리보기 구독, 디스크 감시, 오류 알림 |
| 2 | `FeedBroker` | 2092 | 8 | 녹화 미리보기 fMP4 피드 로컬 소켓 중계 |
| 3 | `StreamManager` | 2339 | 8 | 유튜브 RTMP 송출(FFmpeg), 스트림 키 마스킹 |
| 4 | `ProgramBus` | 2889 | 4 | PGM/PVW 프레임·오디오 버스(publish/wait_next/peek) |
| 5 | `RawDecoder` | 2918 | 14 | 항목별 FFmpeg 디코더(영상 프레임/오디오 샘플 생산) |
| 6 | `ProgramPlayer` | 3219 | 62 | **단일 Playout 엔진**: A/B 듀얼 슬롯, PVW 큐잉, TAKE, HOLD/연속, 세대 토큰(`_epoch`), 시계·립싱크, 트림·시크·스킵·루프 |
| 7 | `ProgramOut` | 5043 | 14 | PGM/PVW SDI 출력(FFmpeg DeckLink 출력, 오디오 writer, 지연 계측) |
| 8 | `ProgramFeed` | 5519 | 19 | 브라우저 미리보기 MJPEG/fMP4 피드(drop-oldest 큐, supervise) |
| 9 | `MonitorOut` | 5965 | 19 | 모니터 출력(프로그램/녹화 채널 동시 출력) |
| 10 | `PassthroughOut` | 6374 | 7 | SDI 입력 패스스루 출력 |
| 11 | `ProgramOutputs` | 6459 | 4 | PGM·패스스루 출력 상시 감시 워치독 |
| 12 | `Handler` | 6764 | 15 | HTTP 핸들러(정적 화면 + GET/POST API + 미리보기 스트림 + Origin 확인) |
| 13 | `Uploader` | 8299 | 6 | 녹화 파일 rclone 드라이브 업로드 큐 |
| 14 | `Outputter` | 8372 | 9 | SDI 출력 시작/중지/우선순위(`pick`) |
| 15 | `HyperDeck` | 8673 | 9 | HyperDeck TCP 9993 프로토콜 |
| 16 | `HyperDeckManager` | 8850 | 22 | HyperDeck 1·2 연결·제어·FTP 업로드/다운로드·동시 녹화 |
| 17 | `XdcamManager` | 9220 | 24 | 소니 XDCAM(PDW-HD1500/F1600) FTP 목록·다운로드·백업·업로드 |
| 18 | `Updater` | 9855 | 26 | 앱 내 업데이트 확인·다운로드·설치 스크립트·macOS 롤백·재시작 |

> `server.py` 안에 최상위 함수도 다수 있다(설정 로드/저장 `load_settings`/`save_settings`, ffmpeg 경로 탐색, `probe`, `make_thumbnail`, DeckLink 환경·장치 탐지, `source_input_args`, `disk_guard`, `record_capacity`, `detect_gpu`, `h264_encoder_args`, `program_still`, `program_onair`, `self_check_info`, `main` 등).

### 3.2 전역 인스턴스·상태

| 전역 | 생성 | 역할 |
| --- | --- | --- |
| `FFMPEG`, `FFPROBE` | `find_ffmpeg()` | FFmpeg/FFprobe 경로(재탐색 `refresh_ffmpeg()`) |
| `RECORDERS` | `{1: Recorder(1), 2: Recorder(2)}` | 녹화 채널 1·2 |
| `RECORDER` | `RECORDERS[1]` | 기존 코드 호환용 CH1 별칭 |
| `FEED_BROKERS` | `{1: FeedBroker(1), 2: FeedBroker(2)}` | 녹화 미리보기 중계 |
| `STREAMER` | `StreamManager()` | 유튜브 송출 |
| `PROGRAM` | `ProgramPlayer()` | 중앙 재생 엔진 |
| `PROGRAM_OUT` / `PVW_OUT` | `ProgramOut(PROGRAM.bus, "PGM", ...)` / `ProgramOut(PROGRAM.pvw_bus, "PVW", ..., silent=True)` | PGM/PVW SDI 출력 |
| `PROGRAM_FEED` / `PVW_FEED` | `ProgramFeed(PROGRAM.bus, "PGM")` / `ProgramFeed(PROGRAM.pvw_bus, "PVW")` | 브라우저 미리보기 |
| `MONITOR` | `MonitorOut()` | 모니터 출력 |
| `PASSTHROUGH_OUT` | `PassthroughOut()` | 입력 패스스루 |
| `PROGRAM_OUTPUTS` | `ProgramOutputs()` | 상시 출력 워치독 |
| `SERVER` | `main()` 에서 설정 | 자동 업데이트 재시작용 HTTP 서버 핸들 |
| `OUTPUTTER` | `Outputter()` | SDI 출력 제어 |
| `HYPERDECKS` | `HyperDeckManager()` | HyperDeck 1·2 |
| `XDCAM` | `XdcamManager()` | XDCAM FTP |
| `UPLOADER` | `Uploader()` | 드라이브 업로드 |
| `UPDATER` | `Updater()` | 앱 내 업데이트 |

주요 락: `_LOG_LOCK`, `_STILL_CACHE_LOCK`, `_UPDATE_WORK_LOCK` (모듈 전역) + 클래스별 `self._lock`/`RLock`.

### 3.3 FFmpeg·DeckLink·녹화 의존성 (기준선 계측)

| 항목 | 개수·내용 |
| --- | ---: |
| `FFMPEG` 참조 | 41곳 |
| `FFPROBE` 참조 | 9곳 |
| `subprocess.Popen` | 14곳 (디코더·출력·미리보기·녹화·송출·업데이트) |
| `threading.Thread` | 49곳 (시계, 디코더 리더, 오디오 writer, 피드, 감시, 업데이트 등) |
| `threading.Lock` / `RLock` / `Event` | 21 / 5 / 2 |
| `socket.socket` | 2곳 (로컬 피드 중계) |
| `decklink` 문자열 참조 | 146곳 (장치 탐지, 입출력 인자, 포트 역할 검증, 프리뷰 소스 등) |
| `HyperDeck` 참조 | 5곳 (+ `HyperDeckManager` 22 메서드) |
| `XDCAM` 참조 | 43곳 (+ `XdcamManager` 24 메서드) |
| `/api/` 문자열 | 76곳 |

DeckLink 포트 기본 배정(`DEFAULT_SETTINGS["decklink_ports"]`): 1 `pgm_out`, 2 `rec_in`(hyperdeck), 3 `passthrough_out`(from 2), 4 `none`.
해상도·규격: `RESOLUTIONS = {"sd": (720, 480), "hd": (1920, 1080), "4k": (3840, 2160)}`, 기본 `program_standard = "1080i59.94"`.
디스크 가드: `DISK_BLOCK_BYTES = 200MB`, `DISK_WARN_BYTES = 2GB`.

### 3.4 기존 상태·출력 소유권 처리 지점 (Phase 3 이후 이관 대상)

- 재생 상태: `ProgramPlayer.status()`의 슬롯(A/B)·PVW·PGM·epoch·HOLD/연속 상태.
- 세대 토큰: `ProgramPlayer._next_epoch()` / `_next_cmd_epoch()` (`_epoch`), 비동기 PVW·프리로드 결과 폐기.
- 출력: `PROGRAM_OUT`(PGM) · `PVW_OUT`(PVW) · `MONITOR` · `PASSTHROUGH_OUT` · `PROGRAM_OUTPUTS` 워치독, `program_onair(on)` 가 PGM 출력 시작/정지.
- 녹화: `RECORDERS[1|2].start()/stop()`, `disk_guard()`, `StreamManager`·`MONITOR`·`HYPERDECKS` 동시 연동.
- 업데이트 보호: `_UPDATE_WORK_LOCK`, `update_guard_reason()` 로 방송 중 업데이트·신규 방송 시작 차단.
- 미리보기 격리: `ProgramFeed` 의 비차단 drop-oldest 큐.

---

## 4. API 엔드포인트 기준선

모든 요청은 `Handler._origin_ok()` 로 Host(`127.0.0.1:{PORT}` / `localhost:{PORT}` / `[::1]:{PORT}`)와 Origin 을 검사한다(교차 사이트 POST 차단). JSON 응답은 `Content-Type: application/json; charset=utf-8` 이며 `ensure_ascii=False`.

### 4.1 GET — 경로 37개 (정적 1개 포함)

| 경로 | 응답 형태(핵심 키) |
| --- | --- |
| `/`, `/index.html` | HTML `static/index.html` (Cache-Control no-store) |
| `/icon.png`, `/favicon.ico` | 이미지 바이너리 |
| `/api/streamdeck/info` | Stream Deck 정보 dict |
| `/api/streamdeck/poll` | 현재 방송 상태 요약 dict |
| `/api/streamdeck/<action>?key=` | `{ok/status/message...}` (action 별) |
| `/api/health` | `{ok, app:"play-recoder", version, pid, busy, busy_reason}` |
| `/api/ui/status` | `{ok, active}` |
| `/api/probe?path=` | 파일 정보(probe) 또는 404 `{error}` |
| `/api/explore?folder=` | 탐색기 목록 `{folder, dirs, files, ...}` |
| `/api/scan?folder=` | `{files:[probe...]}` (영상 확장자) |
| `/api/decklink/status?refresh=` | DeckLink 환경 dict |
| `/api/decklink/devices?refresh=` | `{devices, note, device_info, auto_roles, default_inputs, port_warnings}` |
| `/api/ndi/sources` | `{available, sources, note}` |
| `/api/gpu` | `detect_gpu()` dict |
| `/api/storage/devices` | `{devices:[...]}` |
| `/api/record/capacity?codec=&resolution=&folder=` | 녹화 가능 시간·공간 dict |
| `/api/record/status` | `{channels:{1,2}, recording, saving, elapsed, alerts, hyperdecks, monitor, stream}` |
| `/api/devices/check?force=` | `device_report()` (시작 점검) |
| `/api/program/status` | `PROGRAM.status()` — 슬롯·PGM/PVW·epoch·playMode·hold 등 |
| `/api/program/meter` | `PROGRAM.meter()` — PGM/PVW 오디오 peak dBFS |
| `/api/program/preview/info?bus=pgm|pvw` | 미리보기 정보 dict |
| `/api/program/preview?bus=pgm|pvw` | 미리보기 MJPEG/스트림 응답 |
| `/api/program/still?bus=pvw|pgm` | JPEG 또는 404 `{error}` |
| `/api/logs` | `{files:[경로], lines:[최근 120줄]}` |
| `/api/settings` | `load_settings()` 전체 dict |
| `/api/update/status` | `UPDATER.status()` |
| `/api/hyperdeck/status` | `HYPERDECKS.status()` |
| `/api/xdcam/status` | `XDCAM.status()` |
| `/api/xdcam/files` | `{ok, message, files, ...XDCAM.status()}` |
| `/api/hyperdeck/files?deck=1|2` | `{ok, message, files}` |
| `/api/stream/status` | `STREAMER.status()` |
| `/oauth/callback?code=&state=` | HTML 안내 페이지 (구글 OAuth 콜백) |
| `/api/output/status` | `OUTPUTTER.status() + {monitor:{...}, program: PROGRAM_OUT.status()}` |
| `/api/upload/status` | `{jobs: UPLOADER.status(), rclone: bool}` |
| `/api/playlist/list` | `{playlists:[이름...]}` |
| `/api/playlist/load?name=` | `{files:[probe+stopAfter/loop/excluded/trimStart/trimEnd], missing:[...]}` 또는 `{error, files:[]}` |
| `/thumbnail?path=` | JPEG(캐시 3600) 또는 404 `{error}` |
| `/preview?device=&kind=&url=&channel=...` | 라이브 입력 미리보기 스트림(fMP4/MJPEG) 또는 `{ok:false,message}` |
| `/stream?path=&t=&end=` | 파일 재생 스트림(fMP4) 또는 404 `{error}` |

### 4.2 POST — 경로 33개 (프로그램 명령 와일드카드 1개 포함)

공통: 본문 JSON(`Content-Length`), 대부분 `{ok: bool, message: str, ...}` 응답.

| 경로 | 응답 형태(핵심 키) |
| --- | --- |
| `/api/ui/claim` `{client, takeover}` | UI 점유 결과 dict |
| `/api/ui/release` `{client}` | `{ok}` |
| `/api/program/<action>` | `{ok, message, program: PROGRAM.status()}` — **action 22종**: `load, play, pause, stop, standby, standbyoff, manualhold, manualadvance, take, playmode, pvw, skip, seekrel, length, next, prev, goto, seek, trim, loop, output, monitor` |
| `/api/record/start` `{channel, device, codec, folder, name, resolution, gpu, source_kind, source_url, hyperdeck_together}` | `{ok, message, channel, outfile, device, port_warning, monitor_active, monitor_channel, monitor_device, monitor_error, hyperdeck_ok, hyperdeck_message}` |
| `/api/record/stop` `{channel}` | `{ok, message, channel, outfile, info, upload_queued, hyperdeck_ok, hyperdeck_message}` |
| `/api/stream/start` | `{ok, message, ...STREAMER.status()}` (업데이트 중이면 차단) |
| `/api/stream/stop` | `{ok, message, ...}` |
| `/api/stream/key` | 저장/삭제 결과 `{ok, message}` (키는 마스킹) |
| `/api/oauth/client` | `{ok, message}` |
| `/api/oauth/start` | `{ok, auth_url, ...}` 또는 `{ok:false, message}` |
| `/api/oauth/fetch` | `{ok, message, ...}` |
| `/api/oauth/disconnect` | `{ok, message}` |
| `/api/settings` | `{ok:true, ...저장된 설정}` 또는 `{ok:false, message, ...현재 설정}` |
| `/api/monitor/select` | 모니터 채널/소스 선택 결과 |
| `/api/output/start` | 출력 시작 결과(업데이트 보호 확인) |
| `/api/output/stop` | 출력 정지 결과 |
| `/api/hyperdeck/connect` / `disconnect` | `{ok, message}` |
| `/api/hyperdeck/command` | `{ok, message}` |
| `/api/hyperdeck/play-clip` / `cue-clip` | `{ok, message}` |
| `/api/hyperdeck/upload` / `download` | 작업 등록 `{ok, message, job...}` |
| `/api/xdcam/connect` / `disconnect` | `{ok, message}` |
| `/api/xdcam/download` / `backup` / `upload` | 작업 등록 `{ok, message, job...}` |
| `/api/update/check` | `{...UPDATER.status(), ok:true}` |
| `/api/update/apply` | `{...UPDATER.status(), ok, message}` (방송 중이면 차단) |
| `/api/update/restart` | `{...UPDATER.status(), ok, message}` |
| `/api/upload/retry` | `{ok:true, retried: n}` |
| `/api/playlist/save` `{name, items/paths}` | `{ok, message}` |
| `/api/upload` | 업로드 `{ok, info}` |
| 그 외 | 404 `{"error": "not found"}` |

### 4.3 설정·플레이리스트 호환 기준

- 설정 파일: `APP_DATA/settings.json` (`SETTINGS_FILE`), 기본값 `DEFAULT_SETTINGS` — 키: `drive_enabled`, `rclone_remote`, `drive_folder`, `decklink_ports`, `port_pgm_out`, `port_record_in`, `port_record_in2`, `port_passthrough_out`, `port_spare`, `port_pvw_out`, `port_play_out`, `port_monitor_out`, `monitor_source`, `monitor_channel`, `resolution`, `gpu`, `audio_tracks`, `ffmpeg_path`, `program_standard`, `program_loop`, `manual_hold_advance`, `program_play_mode`, `auto_output`, `source1_kind/ndi/url`, `source2_kind/ndi/url`, `stream_channel`, `stream_bitrate`, `stream_record_together`, `record_stream_together`, `storage_device`, `hyperdeck1_ip`, `hyperdeck2_ip`, `hyperdeck_download_folder`, `hyperdeck1_record_together`, `hyperdeck2_record_together`, `hyperdeck1_preview_channel`, `hyperdeck2_preview_channel`, `xdcam_ip`, `xdcam_model`, `xdcam_user`, `xdcam_download_folder`, `xdcam_backup_folder`.
- 별도 비밀 파일(권한 600, 설정과 분리): `stream_key.txt`, `oauth_client.json`, `oauth_token.json`.
- 플레이리스트: `DATA_DIR/playlists/<name>.json` — 최신 형식 `{"items":[{"path", "stopAfter", "loop", "excluded", "trimStart", "trimEnd"}]}`, 옛 형식 `{"paths":[...]}` 도 그대로 읽는다.
- 재생 항목 모델: `id/title/source(local|hyperdeck)/target/endAction` + `path/stopAfter/loop/excluded/trimStart/trimEnd` 호환.

---

## 5. `static/index.html` JS 구조

| 항목 | 값 |
| --- | ---: |
| 줄 수 / 바이트 | 6,955 / 369,129 |
| `<style>` / `<script>` | 1개 / 1개 (모두 인라인) |
| 화면(page) | `pagePlay`, `pageRec`, `pageSettings`, `pageHyper`, `pageXdcam` (5개) |
| `function` 선언 | 199개 (그중 `async function` 49개) |
| `fetch(` 호출 | 61곳 |
| `EventSource` / `WebSocket` | 0 — 상태는 주기적 polling |
| DOM `id` | 348개(중복 제외) |

특징: 화면 전환은 상단 탭 버튼으로 `page*` 섹션을 토글한다. 재생 화면(`pagePlay`)이 PGM/PVW 미리보기·플레이리스트·VCR·세팅을 모두 포함하고, 탭별로 `loadProgramStatus` 계열 polling 이 돈다. 레이아웃은 1366/1600/1920/2560 폭에 맞춘 CSS 와 인라인 스타일이 섞여 있다. Phase 1~2 에서는 **한 글자도 수정하지 않았다**(`static/css/`, `static/js/` 는 `.gitkeep` 골격만 추가).

---

## 6. `tests/test_server.py` 기준선

| 항목 | 값 |
| --- | ---: |
| 줄 수 / 바이트 | 6,541 / 321,734 |
| 테스트 함수 수 | **208** |
| 실행 방식 | `python3 -m pytest tests/` (또는 `python3 tests/test_server.py`) |
| import | `sys.path.insert(0, 상위 폴더)` 후 `import server` |

버전 태그별 테스트 수(상위): general 49, v190 32, v227 19, v201 11, v200 9, v182 7, v183 7, v204 7, v193 6, v194 6, v202 6, v225 6, v212 6, v217 4, v184 3, v192 3, v203 3, v205 3, v221 3, 나머지 소수.

**기준선 실행 결과 (Phase 1 확인)**

> 컨테이너 `RLIMIT_NPROC=256` 플레이크를 피하기 위해 208개 node-id 를 52개씩 4구간으로 나눠 실행했다.

| 구간 (node 1~208) | 결과 |
| --- | --- |
| 1–52 | `52 passed in 2.76s` |
| 53–104 | `52 passed in 52.56s` |
| 105–156 | `52 passed in 86.27s` |
| 157–208 | `52 passed in 17.04s` |
| **합계** | **208 passed / 0 failed / 0 skipped** |

기존 테스트는 하드웨어 없이 실행되도록 mock·가짜 서버·임시 폴더를 쓴다. 실제 DeckLink/SDI 장치가 필요한 검증은 테스트에 포함되지 않았으며 별도 수동 체크리스트(`docs/STABILITY_CHECKLIST_V227.md` 등)로 분리되어 있다.

---

## 7. Phase 1~2 에서 보존한 것 / 새로 추가한 것

| 구분 | 내용 |
| --- | --- |
| 보존(변경 없음) | `static/index.html`, `tests/test_server.py`, `REFACTORING_SPEC.md`, 기존 `docs/*.md`, `.github/workflows/*`, `README.md`, `Play-Recoder-mac.spec`, 기존 API 경로·응답 형식·설정·플레이리스트 |
| `server.py` 최소 변경 | `from app.bootstrap import init_application` 1줄, 브리지 함수 2개(`broadcast_os`, `broadcast_os_status`), GET 분기 1개(`/api/os/status`), `main()` 첫 줄 `broadcast_os()` 1줄 — 기존 분기·로직 변경 없음 |
| 추가 | `app/` 패키지 골격, Core 4대 모듈, `docs/ARCHITECTURE.md`·`STATE_MACHINE.md`·`OUTPUT_POLICY.md`·`TEST_PLAN.md`·이 문서, `tests/unit/core/*`, `tests/integration/*` |

---

## 8. 기준선에서 확인한 리팩토링 위험 지점

1. `server.py` 단일 파일에 HTTP·재생·녹화·출력·장치·업데이트가 모두 있어 전역 상태 간 결합이 강하다(특히 `PROGRAM`·`PROGRAM_OUT`·`RECORDERS`·`UPDATE_WORK_LOCK`).
2. `ProgramPlayer` 의 A/B 슬롯·epoch·PVW 큐잉 흐름은 테스트가 촘촘히 고정하고 있어 Phase 3 에서 한 번에 옮기면 회귀 위험이 크다.
3. 미리보기(`ProgramFeed`)와 PGM 출력(`ProgramOut`)이 같은 디코더·버스(`ProgramBus`)를 공유한다 — Phase 5 격리 검증 필요.
4. FFmpeg 프로세스·스레드가 많아(Thread 49곳) 기동·종료 순서를 바꾸면 테스트가 멈출 수 있다 — `RLIMIT_NPROC=256` 환경에서는 구간 실행 필요.
5. 업데이트 보호(`_UPDATE_WORK_LOCK`)와 방송 상태 확인이 `Handler` 안에 섞여 있다 — Phase 6 복구·모니터링과 함께 정리 대상.
6. 하드웨어 동작(DeckLink Duo 2, UltraStudio 4K Mini, HyperDeck TCP 9993, XDCAM FTP, Windows/macOS 실기)은 자동 테스트로 검증되지 않는다 — 항상 `HARDWARE_REQUIRED` 로 분리 보고한다.
