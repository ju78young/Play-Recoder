# v2.4.2 보류·계획 항목 조사 보고 (#15 · #19 · #20)

기준: `v2.4.1` (`90a4a68`) → 작업 브랜치 `fix/v2.4.2-audit`.
이 문서는 **조사·영향도 분석·계획**을 담는다. #15 는 승인 전이라 손대지 않았고,
#19 · #20 은 사용자 승인 뒤 v2.4.2 브랜치에서 진행했다(맨 아래 「진행 결과」 참조).

---

## #15 E-VCR LAN 포트 8780 — 현황과 영향도 (보류)

### 현황 (코드 확인)
- `server.py` `ClipsHandler` (`EVCR_CLIPS_PORT`, 기본 **8780**, `0.0.0.0` 바인딩 — LAN 공개)가 `GET /api/clips` · `GET /api/health` 만 제공하고, POST·OPTIONS(외)는 405/404. 쓰기·조작 경로는 없다.
- **인증이 없다.** 같은 LAN 의 누구나 `GET /api/clips` 로 다음을 읽을 수 있다.
  - `id` · `name`(파일명) · `path`(**로컬 절대 경로**, 예: `D:\VTR\2026\12\....mxf`) · `duration_s` · `size`
  - `GET /api/health` → 앱 이름·버전 문자열
  - 응답 헤더 `Access-Control-Allow-Origin: *`
- 목록 범위: `clip_library_dirs()`(설정의 E-VCR 클립 폴더·업로드·녹화 폴더) + 저장된 플레이리스트(`playlists/*.json`)의 모든 클립 경로.

### 이 포트를 쓰는 곳
- **Auto-News** (`ju78young/Auto-News`, `desktop/evcr_bridge.py` `fetch_clips()`):
  - `GET {evcr.server_url}/api/clips` 를 **헤더·토큰 없이** 호출 (`Accept: application/json`, `User-Agent: Auto-News-EVCR-Bridge/1.0`).
  - 설정값: Auto-News `data/settings.json` 의 `evcr.server_url`(예 `http://E-VCR-서버IP:8780`) · `evcr.timeout_sec`(3) · `evcr.cache_sec`(30).
  - 규약 문서: Auto-News `docs/EVCR_BRIDGE.md` (v2.1.8) — 여기에 토큰 헤더가 없다.
  - 오류를 받으면 `status: "offline"` 으로 표시하고 앱은 깨지지 않는다(`http 4xx/5xx → offline`). 캐시된 클립 목록으로 계속 동작.
- Play-Recoder 자신은 이 포트를 자체 호출하지 않는다. (메인 포트 8090 의 `/api/clips` 는 같은 목록을 내려 주는 별개 경로다)

### 토큰을 요구하면 생기는 영향
1. **Auto-News 를 같이 바꿔야 한다.**
   - `desktop/evcr_bridge.py::fetch_clips()` 에 토큰 헤더 추가(예 `X-EVCR-Token: <값>` 또는 `?token=`), 설정 `evcr.token` 추가, Auto-News 설정 화면에 토큰 입력 칸 추가.
   - `docs/EVCR_BRIDGE.md` 규약 개정(헤더 이름·미전송 시 401 동작 명시).
   - Auto-News 시험 `tests/test_v218_evcr_bridge.py`(가짜 E-VCR 서버 포함) 갱신.
2. **배포 순서 제약**: Play-Recoder 먼저 토큰을 요구하면, 구버전 Auto-News 는 `offline` 이 되어 클립 연동(E-VCR 클립 미지정/빈 슬롯)이 캐시만 남고 새로고침이 멈춘다.
   → Auto-News 를 먼저 **선택적 토큰**을 보내도록 배포 → Play-Recoder 가 토큰을 요구(또는 「토큰 없으면 거부」 옵션 → 기본값) → 양쪽 모두 설정.
3. **Play-Recoder 쪽 작업 범위**(승인 후):
   - 토큰 생성·보관(`streamdeck_token()` 과 같은 방식: 사용자 데이터 폴더 `evcr_token.txt`, 환경변수 `PLAYRECODER_EVCR_TOKEN` 재정의, `secrets.compare_digest`).
   - `ClipsHandler do_GET`: `/api/clips` 는 토큰(헤더 `X-EVCR-Token`  또는 쿼리 `?token=`)이 없으면 401 JSON. `/api/health` 는 유지하되 버전 노출 정도로 최소화.
   - 설정/문서(README·E-VCR 연동 안내)에 토큰을 넣는 법 안내. `tests/test_v239_evcr.py`(현재 무토큰 GET) 갱신.
   - 대안: LAN IP 대역 제한은 NAT/공유기에서 위조 가능·운용 부담 → **토큰 방식 권장**.
4. **관련 위험(참고, #15 와 별개)**: 메인 포트 8090 의 `GET /api/clips` 도 `Access-Control-Allow-Origin: *` 로 **절대 경로 목록**을 내려준다. 8090 은 127.0.0.1 바인딩이지만, 사용자가 방문한 아무 웹페이지나 CORS 로 이 목록을 읽어갈 수 있다(v2.4.1 이전부터 있던 것). #15 승인 시 함께 CORS 를 끄거나(같은 화면만 필요) 토큰/세션을 요구하는 것을 제안한다.

### 결정이 필요한 것
- 토큰 헤더 이름/전달 방식(헤더 권장, 쿼리 병용 여부), Auto-News 와의 배포 순서, 8090 `/api/clips` CORS 처리.

---

## #19 `app/` 빈 스텁·미사용 엔진 정리 계획 (계획만)

### A. 빈 스텁(문서 문자열만 있는 모듈) — 삭제 후보
어디서도 import 되지 않는다(서버·앱·시험 모두 0건). 패키지 `__init__.py` 도 함께 정리 후보.

| 패키지 | 스텁 파일 | 줄 수 |
|---|---|---|
| `app/api/` | `routes.py` (+`__init__.py`) | 5 |
| `app/recording/` | `recording_manager.py` (+`__init__.py`) | 5 |
| `app/streaming/` | `streaming_manager.py` (+`__init__.py`) | 5 |
| `app/devices/` | `hyperdeck.py`, `xdcam.py` (+`__init__.py`) | 5 · 5 |
| `app/monitoring/` | `log_manager.py`, `performance.py`, `watchdog.py` (+`__init__.py`) | 5 × 3 |
| `app/storage/` | `data_manager.py`, `settings.py` (+`__init__.py`) | 5 · 5 |
| `app/core/` | `recovery_manager.py` (주석 전용, Phase 6 예정) | 16 |

### B. 실행 경로에서 쓰이지 않는 엔진 — 정리 판단 필요
`server.py` 가 직접 쓰는 `app` 부분은 다음 3가지뿐이다.
- `app.core.hardware_lock` (실경로 잠금: 녹화·미리보기·출력·HyperDeck)
- `app.output.device_manager` 의 상수 `DEFAULT_PORT_ROLES` · `PORT_ROLES` · `ROLE_ALIASES`
- `app.bootstrap.init_application()` → `BroadcastApplication` (장치 잠금·소유권·`/api/os/status` 스냅샷용)

아래 모듈은 `BroadcastApplication` 이 조립해 `/api/os/status` 스냅샷과 단위 시험에만 쓰이고, **실제 송출·녹화·재생을 움직이지 않는다**(각자의 구현은 `server.py` 의 `ProgramPlayer`·`Recorder` 등이 담당).
- `app/playback/{playout_engine, playlist, cue_manager, transition, timeline}` (약 2,730줄)
- `app/media/{pipeline, decoder, audio_pipeline, video_pipeline, ffmpeg_backend}` (약 1,910줄)
- `app/preview/{preview_manager, frame_queue, renderer}` (약 400줄)
- `app/output/{sdi_controller, decklink_adapter, passthrough}` (약 1,230줄)
- `app/core/{scheduler, state_manager, output_ownership, resource_manager}` (약 2,320줄)

### 단계별 정리 계획(승인 후)
1. **스텁 삭제**: A 표의 모듈·빈 패키지 삭제, `app/core/__init__.py` 의 Phase 6 언급 정리. 시험 영향 0 확인.
2. **사용 현황 확정**: `BroadcastApplication.status_snapshot()` 과 `app`, `app/output/device_manager` 이 각 하위 엔진의 어떤 메서드만 읽는지 호출 지점 목록화(현재는 상태 노출용).
3. **선택지 결정** — 다음 중 하나를 사용자 승인으로:
   - (a) **보존**: Broadcast OS 엔진은 "차기 구조" 자산으로 두고, `docs/ARCHITECTURE.md` 에 "실송출 경로 아님(관찰·시험 전용)" 표시만 명확히 한다.
   - (b) **점진 이관**: #20 분리 후 실제로 `Recorder`/`ProgramPlayer` 를 이 엔진으로 옮겨 실제 경로로 만든다 (범위 큼, 실장비 검증 필수).
   - (c) **삭제**: 상태 노출은 `server.py` 의 기존 status 로 충분하므로 `BroadcastApplication` 과 딸린 엔진·단위 시험을 함께 정리 (테스트 다수 삭제 수반).
4. 회귀: 정리 뒤 `pytest` 전체 통과 + `/api/os/status` 키 계약 유지 여부 확인.

> 권장: 지금은 (a) 로 두고(위험 0, 되돌리기 쉬움), #20 분리 이후에 (b)/(c) 를 결정.

---

## #20 `server.py` 분리 단계 계획 (계획만)

현재 `server.py` **13,729줄**(v2.4.2 커밋 기준 · v2.4.1 13,289줄). 주요 덩어리:

| 영역 | 위치(대략) | 규모 |
|---|---|---|
| 공통 유틸·ffmpeg 탐색·probe | 1 ~ 1,720 | 약 1,720줄 |
| `Recorder` + `RECORDERS` | 1,726 ~ 2,383 | 약 660줄 |
| `FeedBroker` · `StreamManager` · OAuth/송출키 | 2,384 ~ 3,209 | 약 830줄 |
| `ProgramBus` · `RawDecoder` · `ProgramPlayer` | 3,210 ~ 5,632 | 약 2,420줄 |
| `ProgramOut` / `ProgramFeed` / `MonitorOut` / `PassthroughOut` / `ProgramOutputs` | 5,635 ~ 7,605 | 약 1,970줄 |
| `BroadcastCommandGate` · Stream Deck · E-VCR 클립 | 7,606 ~ 8,340 | 약 730줄 |
| `ClipsHandler` · `Handler`(라우트 250여 개) | 8,341 ~ 9,695 | 약 1,350줄 |
| Broadcast OS 브리지·잠금 연결(`_attach_*`) | 9,760 ~ 10,570 | 약 810줄 |
| `main()` 부트스트랩 | 10,571 ~ 10,880 | 약 310줄 |
| `Uploader` · `Outputter` | 10,884 ~ 11,257 | 약 370줄 |
| `HyperDeck` · `HyperDeckManager` · `XdcamManager` | 11,258 ~ 12,723 | 약 1,470줄 |
| `Updater` (`UPDATER`) | 12,724 ~ 13,729 | 약 1,000줄 |

### 공통 원칙
- **동작 무변경**: `server.py` 는 기존 공개 이름(`server.Recorder`, `server.PROGRAM`, `server.UPDATER`, `server.update_busy_reason` …)을 **그대로 re-export** 하는 얇은 파사드로 남긴다. 시험·다른 모듈의 `monkeypatch.setattr(server, "...")` 가 계속 동작해야 하므로, 옮긴 모듈은 `server` 전역을 직접 참조하지 말고 **의존성은 인자/주입**으로 받거나, 호출 시점에 `server` 쪽 함수를 찾도록 한다(예: `from . import server_runtime as rt`).
- **항목 하나당 커밋 하나 · 단계마다 전체 pytest 통과**. 작업 중 테스트가 참조하는 문자열 단언(`"elif u.path == ..."` 등)이 있으므로 라우트는 마지막에 옮긴다.
- 패키지 제안: `playrecoder/` (앱 코드)·`server.py`(진입점 파사드).

### 단계 (지시 순서: updater → recorder → program player)
1. **1단계 — Updater**: `app2/updater.py` 로 `Updater` 클래스·상수(`UPDATE_*`, `parse_version`, `pick_update_asset`, `update_asset_matches_platform`, `compare_version` 등)를 옮긴다. `update_busy_reason`/`update_guard_reason`/`schedule_server_shutdown` 는 기존 전역(`RECORDERS`, `PROGRAM_OUT`, …)을 읽으므로 콜백 주입(`busy_check`)으로 바꾼 뒤 `server.py` 에 얇은 래퍼를 둔다. `/api/update/*`·`/api/quit` 라우트는 아직 `server.py` 에 둔다(라우트 이전은 별도 단계).
   - 시험: `test_v2313_installed_updater.py`, `test_v227_updater_*`, updater 스크립트 시험.
2. **2단계 — Recorder**: `app2/recorder.py` 로 `Recorder` · `FeedBroker` · `_unique_recording_outfile` · `_remux_duration_ok` · `pump_fmp4` · `video/audio` 헬퍼(`program_standard`, `silence`, `crossfade_audio` …)를 옮긴다. 의존: `FFMPEG/FFPROBE`(런타임 조회), `_hardware_locks`·잠금 상수, `log_event`, `disk_guard`, `source_input_args`, `h264_encoder_args`, `probe`. `source_input_args` 등은 `app2/media_args.py` 로 같이 내보낸다. `RECORDERS` 인스턴스는 새 모듈에서 만들고 `server.py` 가 import.
   - 시험: 녹화·리먹스·`test_resource_lock_wiring.py` (`server.RECORDERS` monkeypatch 호환 확인).
3. **3단계 — ProgramPlayer**: `app2/program_player.py` + `app2/program_bus.py`(`RawDecoder`, `ProgramBus`) + `app2/program_out.py`(`ProgramOut`, `ProgramFeed`, `MonitorOut`, `PassthroughOut`, `ProgramOutputs`). `PROGRAM`·`PROGRAM_OUT` 등 싱글턴은 새 모듈에서 생성하고 `server.py` 가 re-export. `BroadcastCommandGate`·라우트(`_program_post_locked`)는 이 단계 끝까지 `server.py` 에 둔다.
   - 시험: `test_v190_program_*`, `test_v231x`·`test_v240_matrix`·`test_v242_audit` program 시험.
4. **4단계 — 라우트(Handler)**: `server.py` `Handler.do_GET/do_POST` 의 각 `elif u.path == ...` 블록을 기능별(record / program / settings / hyperdeck / xdcam / upload / update / misc)로 잘라 `app2/routes/*.py` 의 `handle_xxx(handler, u, q)` 로 옮긴다. `do_GET/do_POST` 는 위임만 남긴다. 기존 시험이 `server.py` 소스에서 라우트 문자열을 찾으므로, 이 단계에서 해당 시험들을 새 파일 기준으로 고치는 작업을 함께 한다.
5. **5단계 — 정리**: `server.py` 는 파사드+`main()` 만 남기고, `docs/ARCHITECTURE.md` 갱신. 각 단계 뒤 `git diff 90a4a68..HEAD` 에 PII·시크릿 0건 확인.

---

## 진행 결과 (v2.4.2, 브랜치 `fix/v2.4.2-audit`)

### #19 — (a) 스텁 삭제 + Broadcast OS 엔진 보존·문서 표기 · 완료
- 삭제: 빈 스텁 12개 모듈(`app/api/routes.py` · `app/recording/recording_manager.py` ·
  `app/streaming/streaming_manager.py` · `app/devices/{hyperdeck,xdcam}.py` ·
  `app/monitoring/{log_manager,performance,watchdog}.py` · `app/storage/{data_manager,settings}.py` ·
  `app/core/recovery_manager.py`)와 빈 패키지 `__init__.py` 6개(api·recording·streaming·devices·
  monitoring·storage). 삭제 전 서버·앱·시험에서 import 0건 재확인.
- `app/core/__init__.py`: Phase 6 골격 언급 정리 — 실경로는 `HardwareLockManager` 뿐임을 명시.
- `docs/ARCHITECTURE.md`: `app/playback`·`app/media`·`app/preview`·`app/output`·`app/core` 는
  **관찰·시험 전용(실송출 경로 아님)** 으로 표기. 실제 경로는 `server.py` · `app2/`.
- 시험 영향 0 (601 passed / 3 skipped).

### #20 — `server.py` 분리 1~5단계 · 완료 (`server.py` 13,729줄 → 2,329줄)
| 단계 | 커밋 | 옮긴 것 |
| --- | --- | --- |
| 1 | `ea748da` | `app2/updater.py` — Updater·UPDATE_* 상수·자산 선택·update_busy_reason/guard_reason |
| 2 | `3d6745b` | `app2/recorder.py`(Recorder·FeedBroker·리먹스) · `app2/media_args.py`(FFmpeg 인자·오디오/영상 헬퍼) |
| 3 | `f57dba5` | `app2/program_bus.py` · `app2/program_player.py` · `app2/program_out.py` |
| 4 | `f2b1888` | `app2/routes/*.py` — Handler.do_GET/do_POST 의 elif 체인을 기능별 위임으로 |
| 5 | `a587d4a` · `443ab1a` · `050ee6b` · `797a567` | `streaming` · `hyperdeck` · `xdcam` · `transfer` · `streamdeck` · `output_control` · `clips` · `broadcast_bridge` · `runtime` + server.py 정리(docstring·불필요 import) |
| 번들 | `06b6e59` | Windows·macOS PyInstaller spec 의 hiddenimports 에 `collect_submodules("app2")` |

- **동작 무변경 원칙**: `server.py` 가 모든 공개 이름을 re-export 하고, 옮긴 모듈은 server 전역을
  `app2._server_ns.S` 프록시로 호출 시점에 읽는다 → 기존 `server.X` 참조·`monkeypatch.setattr(server, "X", …)`·
  2×2 상태 머신·무블랙 전환·립싱크·v2.4.2 #1~#18 수정이 그대로 유지된다.
- 라우트 이전 검사 순서 유지(더 구체 경로 먼저), 미처리 경로는 기존과 같은 404 JSON.
- 시험: 문자열 검사 위주 27건을 새 파일 기준으로 갱신하고, `tests/backend_bundle.py`
  (server.py + app2 묶음) 도우미와 app2 번들 검사 시험을 추가.
- `#15 E-VCR 8780 토큰` 은 사용자 결정으로 **별도 작업** — 이번 브랜치에서 손대지 않았다.
