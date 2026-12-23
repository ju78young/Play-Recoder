# Broadcast OS 시험 계획 (TEST PLAN)

> 이 프로젝트는 "실행되는지" 만 확인하지 않는다. 자동 테스트와 실물 장비 테스트를 **명확히 구분**하며, 둘 중 하나만 통과해서는 정식 방송용 릴리즈로 판단하지 않는다.

---

## 1. 시험 레벨

| 레벨 | 위치 | 대상 | 실행 환경 |
| --- | --- | --- | --- |
| 단위 시험 | `tests/unit/` | Core 4대 모듈·Phase 3 Playout/Scheduler·Phase 4 미디어 파이프라인(FFmpeg 빌더·디코더 어댑터·오디오/영상·MediaPipeline)·Phase 5 Output Controller/Preview Engine·Windows 설치형 구조 | 장비 없음, 순수 Python |
| 통합 시험 | `tests/integration/` | Core 조립(`app.bootstrap`→`application`), `GET /api/os/status` 브리지, Phase 3 Playout 라우팅, Phase 4 MediaPipeline ↔ PlayoutEngine ↔ `confirm_output`, Phase 5 OutputController ↔ MediaPipeline ↔ PlayoutEngine, 기존 API와 공존 | 장비 없음, 로컬 HTTP/임시 포트 |
| 회귀 시험 | `tests/test_server.py` (+ `tests/regression/`) | 기존 v2.2.8 기능 208개 — API·설정·플레이리스트·재생 로직·업데이트·UI 마크업 | 장비 없음(mock·임시 폴더) |
| 실장비 시험 | `tests/hardware/` (HARDWARE_REQUIRED) | DeckLink/SDI/UltraStudio/HyperDeck/XDCAM/Windows·macOS 실기 (Phase 5 H5-01~H5-10) | 실장비 필수 — 기본 skip(`pytest -m hardware`, `PLAYRECODER_HARDWARE_TESTS=1`) |

### 자동 테스트 vs 실물 장비 테스트

- **자동 테스트**: 소프트웨어 로직, 상태 전환, 이벤트, FFmpeg 프로세스, 데이터 처리 검증.
- **실제 장비 테스트(HARDWARE_REQUIRED)**: DeckLink, SDI 신호, 오디오 싱크, 실제 출력 프레임, 장치 재연결 검증.
- 이 컨테이너 환경에는 방송 장비가 없으므로 아래 "HARDWARE_REQUIRED 목록"은 통과했다고 표기하지 않는다.

---

## 2. Phase 2 신규 자동 시험

### 2.1 단위 시험 (`tests/unit/core/`)

| 파일 | 대상 | 주요 검증 |
| --- | --- | --- |
| `test_event_bus.py` | `EventBus` | 구독/해제, 이벤트 필터, 발행 페이로드 필수 키(`event/engine/state/item_id/timestamp`), `timestamp` 단조 시계, 이력 링버퍼 크기·순서, 구독자 예외 격리(한 구독자 오류가 다른 구독자·발행자에게 전파되지 않음), 구독 중 변경 안전성, 스냅샷 |
| `test_state_manager.py` | `StateManager` | 8개 상태·전이 표 검증, 명령→상태 매핑, 8단계 파이프라인 순서, `request_id` 중복 무시, 세대 번호(stale/future/증가), **출력 확인 없으면 `ON_AIR` 차단**, `confirm_output` 실패 시 상태 유지, `STOPPING`→`IDLE` 정지 완료 확인, cleanup→executor 순서, resource_check/허용 source 거부, executor 실패 시 `ERROR`, `fail()`, `is_current()` 낡은 비동기 결과 폐기, 스냅샷, 스레드 안전 |
| `test_output_ownership.py` | `OutputOwnership` | PGM 영상/오디오 단일 소유자, 기존 소유자 미종료 시 신규 PGM 권한 차단(`existing_owner_not_released`), release 후 인수, release 콜백 확인·거부, **PVW 의 PGM 변경 차단**(`pvw_cannot_change_pgm`), PVW 독립(획득·해제가 PGM 소유자에 영향 없음), PGM 영상·오디오 독립, REC/STREAM 승인 경로 소비자 등록·검증·충돌·비승인 경로, 소비자의 PGM 소유 차단, 7단계 전환 기록, confirm 실패 롤백, 이벤트 페이로드 |
| `test_resource_manager.py` | `ResourceManager` | CPU/RAM/디스크/GPU 샘플링(주입 프로브), psutil 미설치 시 표준 라이브러리 폴백, 임계치 경고(CPU·RAM), 디스크 경고/차단 가드(`check_disk_guard`·`can_record`), GPU 과부하 시 CPU 경로 폴백 권고 이벤트(`RESOURCE_GPU_FALLBACK_RECOMMENDED`), 경고 중복 발행 방지, 논리 예약(배타 충돌·공유·TTL 만료·해제·조회), 스냅샷 |

### 2.2 통합 시험 (`tests/integration/`)

| 파일 | 검증 |
| --- | --- |
| `test_os_status_bridge.py` | `app.bootstrap.init_application()` 싱글턴·`app.application.BroadcastApplication.status_snapshot()` 구조, `server.broadcast_os_status()` 응답, 실제 HTTP `GET /api/os/status`(임시 포트·Host 검증 포함) 읽기 전용 응답, 기존 `/api/health` 응답 형식이 그대로인지 확인 |

### 2.3 Phase 3 신규 자동 시험

| 파일 | 대상 | 주요 검증 |
| --- | --- | --- |
| `tests/unit/core/test_scheduler.py` | `Scheduler` | 단조 시계 예약·실행, `StateManager` 명령 제출, 낡은 세대(`stale_generation`) 폐기, 취소/전체취소·세대 증가, 일시정지/재개(남은 시간), 콜백 예외 격리, 반복 예약 새 request_id, 선택적 감시 스레드 |
| `tests/unit/playback/test_playlist.py` | `PlaylistManager` | 기존 항목 필드 호환 정규화, `item_policy`(hold/auto_next/loop/news_cue) 유도·변경, 제외 항목 탐색·전체 반복, 선택·순서 이동·insert/remove, 뉴스 큐시트 기본값, `{"name","paths","items"}` 저장 호환 |
| `tests/unit/playback/test_cue_manager.py` | `CueManager` | PVW 큐잉·준비·TAKE A/B 슬롯 교체, PGM 동일 항목 큐잉 차단, 낡은 토큰 폐기, 어댑터 실패 시 상태 불변, 동기화·스냅샷 |
| `tests/unit/playback/test_transition.py` | `TransitionManager` | hold/auto_next/loop/news_cue/수동 넘김/끝 판정, 다음 항목 없음, 전체 반복, 이벤트·스냅샷 |
| `tests/unit/playback/test_playout_engine.py` | `PlayoutEngine` | 단일 엔진 조율·공유 버스, 전체 흐름(ON_AIR·PAUSED·TAKE·STOP), `confirm_output` fail-closed, PGM 소유권 단일성, PVW 침범 차단, legacy 라우팅 결과 보존·폴백·재정렬, 항목 정책 적용, Scheduler 연동, 낡은 큐 결과 폐기, 타임라인 단조 시계 |
| `tests/integration/test_phase3_playout_routing.py` | 통합 | 모드/정책 전환 **100회** 무충돌·중복 재생 0, PVW→TAKE 소유권 전환, 뉴스 큐시트 정책 단일 엔진, v2.2.8 `/api/program/status`·`/api/os/status` HTTP 호환, 서버 명령 라우팅·폴백 |

### 2.5 Phase 4 신규 자동 시험 (`tests/unit/media/`, `tests/integration/test_phase4_media_pipeline.py`) — 45개

| 파일 | 대상 | 주요 검증 |
| --- | --- | --- |
| `tests/unit/media/test_phase4_ffmpeg_backend.py` (9) | `FFmpegBackend`·명령 빌더 | `PROGRAM_STANDARDS`·`program_frame_bytes`(4,147,200)·`program_samples`·`audio_samples_to_send` 가 `server.py` 와 값 일치, `audio_filter_chain`·`video_filter_chain`·`build_raw_decoder_cmd`·`clip_decoder_args` 가 `server` 함수와 문자열 단위 일치, ffmpeg 없음 시 `FFmpegUnavailableError`/`HARDWARE_REQUIRED`, `which`/`probe` 예외 격리 |
| `tests/unit/media/test_phase4_audio_pipeline.py` (9) | `AudioSampleClock`·`LipsyncTracker`·`AudioPipeline` | 29.97fps·48000Hz **10분(17,982프레임)×2 시뮬레이션** 누적 드리프트 0~1샘플(±0.5 이내)·보정 없음 대비 차이 확인, 17,982프레임 `publish_frame` 실제 바이트 수(샘플×4)·립싱크 최대 오프셋, 중복/역순 프레임 차단, 단일 소유권(`audio_owner_conflict`·`not_audio_owner`), 짧은/긴 조각 패딩·절단, 소스 예외 시 무음 계속, 단조 시계·타임스탬프 단조성·오프셋 계측, `silence`·`audio_peak_dbfs`·`audio_peak`·`crossfade_audio` v2.2.8 일치 |
| `tests/unit/media/test_phase4_video_pipeline.py` (6) | `VideoPipeline` | 프레임 바이트·검정 프레임 v2.2.8 일치, 크기 불일치 게시 차단(fail-closed), 단일 소유권·중복 프레임 번호 차단, 소스→hold→black→EOF 대체, sink 객체·sink 오류 격리, 스냅샷 직렬화 |
| `tests/unit/media/test_phase4_decoder.py` (7) | `LegacyDecoderAdapter`·`FailedDecoderAdapter`·`NullDecoder`·`open_decoder` | `RawDecoder` 대역 래핑·`FrameSource`/`AudioSource` 프로토콜 충족, `start()` 실패·중도 읽기 예외 격리(fail-closed), 팩토리 예외·None 반환·잘못된 팩토리 격리, `NullDecoder` 시뮬레이션(최대 프레임·정확한 샘플 수) |
| `tests/unit/media/test_phase4_media_pipeline_unit.py` (7) | `MediaPipeline` | `begin`→`step`(프레임 4,147,200·샘플 1601/1602·립싱크)→`confirm_output`→`pause`/`resume`→`stop`/`confirm_stopped`, 하드웨어·FFmpeg 없음 시 `HARDWARE_REQUIRED`·`confirm_output` 차단, 팩토리 실패·디코더 미생존(`media_decoder_not_alive`) 차단, 오디오 단일 소유·중복 차단, `legacy` 관찰자(읽기 전용·예외 격리), 스냅샷 키·직렬화 |
| `tests/integration/test_phase4_media_pipeline.py` (7) | PlayoutEngine·Application·HTTP 통합 | 명령→StateManager→PlayoutEngine→MediaPipeline→`confirm_output` 전체 단방향 흐름(8단계 steps·PGM 소유권·드리프트 계측·PAUSE/재개/STOP), 하드웨어 없음 `HARDWARE_REQUIRED` 시 `ON_AIR` 차단·소유권 회수·`PLAYOUT_MEDIA_FAILED`, 디코더 미생존 시 `media_decoder_not_alive` 차단, 온에어 중 오디오 단일 소유·중복 0건, `media_pipeline` 미연결 시 Phase 3 동작 보존 + `/api/os/status` `phase4`/`media` 읽기 전용 노출(서버 HTTP `legacy` 관찰 포함), 기존 `ProgramPlayer` 어댑터 + 미디어 관문 흐름 |

Phase 4 시험은 소프트웨어 논리·수치(시뮬레이션)만 검증한다. 실제 DeckLink SDI 출력 프레임·오디오 싱크·실시간 10분 립싱크·A/B 디코더 TAKE 무블랙은 HARDWARE_REQUIRED 로 남긴다.

### 2.6 Phase 5 신규 자동 시험 (`tests/unit/output/`, `tests/integration/test_phase5_output_controller.py`) — 38개

| 파일 | 대상 | 주요 검증 |
| --- | --- | --- |
| `tests/unit/output/test_phase5_device_manager.py` (7) | `DeviceManager` | 프로브 없음 fail-closed `HARDWARE_REQUIRED`, DeckLink Duo 2 4포트 기본 배정(1=pgm_out·2=rec_in·3=passthrough_out·4=none), UltraStudio 4K Mini 1포트 풀듀플렉스 자동 배정·화면 PVW, 입력/출력 전용 장치, `duplex_conflict`·방향 미지원·없는 장치 차단, 프로브 예외 격리, GPU·오디오 프로브 |
| `tests/unit/output/test_phase5_decklink_adapter.py` (7) | `DeckLinkAdapter`·`Simulated`·`Null`·`Passthrough` | `Null`/runner 없음 fail-closed, runner·쓰기 예외 격리, 시작·송출·확인·정지·복구, 시뮬레이션 `hardware_verified=false`, 시작 실패, 패스스루 fail-closed·시뮬레이션 |
| `tests/unit/output/test_phase5_sdi_controller.py` (11) | `SDIController` | PGM 소유권 없음/불일치 거부, 소유자 1:1 연결·확인, 다른 소유자 차단, 어댑터 사망 후 `recover`, 소유권 상실 시 복구 거부, PVW 화면/SDI 독립(소유권·PGM 무변경), HARDWARE_REQUIRED fail-closed, 시뮬레이션 장치 |
| `tests/unit/output/test_phase5_preview_engine.py` (5) | `FrameQueue`·`PreviewRenderer`·`PreviewManager` | drop-oldest 정확한 버림 수·비차단(500/1000회), 렌더 콜백 예외 격리, 큰 프레임 거부, PGM 소유권 불침범·`preview_cannot_change_pgm`·PVW 독립, 미리보기 부하에서 생산자 무영향 |
| `tests/integration/test_phase5_output_controller.py` (6) | PlayoutEngine·Application·HTTP 통합 | `MediaPipeline.confirm_output()` → `OutputController.confirm_output()` 순서, 전체 LOAD/READY/PLAY/PAUSE/재개/STOP·소유권 1:1, 출력 HARDWARE_REQUIRED/확인 실패 시 ON_AIR 차단·미디어·SDI·소유권 회수, legacy 경로, 기본 조립 Phase 3 호환 + `phase5`/`output`/`preview` 읽기 전용, `/api/os/status` HTTP 노출 |
| `tests/unit/installer/test_windows_installer.py` (9) | Windows 설치형 준비 | `installer/Play-Recoder.iss` 설정(설치 경로·권한·아이콘 작업·데이터 보존)·onedir spec·워크플로 초안·`is_installed_build`·설치형 업데이트 안내·바탕화면 해제 표식 |
| `tests/hardware/test_phase5_hardware_required.py` (3, 기본 skip) | HARDWARE_REQUIRED 체크리스트 | H5-01~H5-10 분리, `pytest.mark.hardware`, `PLAYRECODER_HARDWARE_TESTS=1` 일 때만 실행 |

Phase 5 시험은 시뮬레이션 어댑터·소프트웨어 큐 논리만 검증한다. 실제 SDI 신호·DeckLink 포트 전환·장치 분리/복구·미리보기 다중 부하는 HARDWARE_REQUIRED(`tests/hardware/README.md`)로 남긴다.

### 2.4 회귀 기준선 (`tests/test_server.py`, 208개)

Phase 1 에서 v2.2.8 기준선 **208 passed / 0 failed / 0 skipped** 를 확인했다. Phase 2·3·4 이후에도 208개 전원 통과를 유지해야 한다.

컨테이너 `RLIMIT_NPROC=256` 플레이크를 피하려면 **구간 실행**을 권장한다:

```bash
python3 -m pytest --collect-only -q tests/test_server.py | grep '::' > /tmp/nodes.txt
python3 -m pytest -q $(sed -n '1,52p' /tmp/nodes.txt)
python3 -m pytest -q $(sed -n '53,104p' /tmp/nodes.txt)
python3 -m pytest -q $(sed -n '105,156p' /tmp/nodes.txt)
python3 -m pytest -q $(sed -n '157,208p' /tmp/nodes.txt)
```

신규 시험:

```bash
python3 -m pytest -q tests/unit tests/integration
# 또는 개별
python3 -m pytest -q tests/unit/core/test_state_manager.py
python3 -m pytest -q tests/unit/core/test_event_bus.py
python3 -m pytest -q tests/unit/core/test_output_ownership.py
python3 -m pytest -q tests/unit/core/test_resource_manager.py
python3 -m pytest -q tests/integration/test_os_status_bridge.py
python3 -m pytest -q tests/unit/media tests/integration/test_phase4_media_pipeline.py
python3 -m pytest -q tests/unit/output tests/integration/test_phase5_output_controller.py
python3 -m pytest -q tests/unit/installer
python3 -m pytest -q tests/hardware          # 기본 skip (HARDWARE_REQUIRED)
```

Phase 4 완료 시 실측: `tests/unit` + `tests/integration` **170 passed**(Phase 2 80 + Phase 3 45 + Phase 4 45), `tests/test_server.py` 52개×4구간 **208 passed**.

Phase 5 + 설치형 완료 시 실측: `tests/unit` + `tests/integration` **217 passed**(Phase 2 80 + Phase 3 45 + Phase 4 45 + Phase 5 38 + 설치형 9), `tests/hardware` **3 skipped(HARDWARE_REQUIRED)**, `tests/test_server.py` 52개×4구간 **208 passed**.

---

## 3. 필수 안정성 11항목

아래 11개는 방송 현장 투입 전 반드시 확인하는 필수 검증 항목이다. 자동화 가능한 항목은 자동 테스트로, 장비·장시간이 필요한 항목은 실장비(HARDWARE_REQUIRED)로 분리한다.

| # | 항목 | 검증 내용 | 절차 요약 | 합격 기준 | 구분 / 현재 상태 |
| --- | --- | --- | --- | --- | --- |
| 1 | **모드 전환 100회** | 상태 충돌·중복 재생·이전 비동기 작업 잔류 | 재생/뉴스(Hold·연속·simple/news) 전환을 100회 연속 수행하며 세대 토큰·오디오 중복 확인 | 100회 모두 상태 일관, 중복 오디오 0회, 잔류 디코더 0 | 소프트웨어 자동화 대상(TODO: 통합/부하 시험) / 현재 Core 단위 시험으로 상태 전이·세대 폐기 검증 |
| 2 | **연속 TAKE** | 프레임 누락·전환 오류·오디오 끊김 | PVW 에 다음 항목을 큐잉한 상태로 TAKE 를 연속(단발·연타) 실행 | 프레임 누락/검은 화면 없음, 상태·출력 소유자 1개 유지 | 소프트웨어 로직은 OutputOwnership 단위 시험·기존 v2.2.8 회귀 일부 / SDI 실기 HARDWARE_REQUIRED |
| 3 | **10분 립싱크** | 누적 오디오·영상 오차 | 29.97fps 10분(17,982프레임) 재생 시 누적 오디오 샘플·영상 프레임 오차 측정 | 누적 샘플 오차 ±1 이내, 영상·오디오 드리프트 기준 이내 | 소프트웨어 수치 시험 통과(Phase 4 `AudioSampleClock`·`AudioPipeline` 17,982프레임 시뮬레이션, 오프셋 ≤0.05ms) / 10분 실시간 재생·FFmpeg 디코더 실측은 **HARDWARE_REQUIRED** |
| 4 | **2시간 송출** | 메모리 누수·스레드 증가·안정성 | 2시간 이상 연속 송출(모드 전환·TAKE 포함)하며 RSS·스레드·FFmpeg 프로세스 수 추적 | 메모리·스레드 증가 추세 없음, 출력 단절 0회 | 장시간 시험(자동화 스크립트 가능) + SDI 실기 HARDWARE_REQUIRED — Phase 7 |
| 5 | **미리보기 부하** | PGM 프레임 유지·지연 격리 | 브라우저 미리보기를 다수 연결·저속 클라이언트로 부하를 주며 PGM 출력 프레임 유지·지연 측정 | PGM 프레임 누락·지연 전파 없음(drop-oldest 큐가 미리보기만 버림) | 소프트웨어: ProgramFeed 회귀 + Phase 5 `PreviewManager` 단위 시험(drop-oldest·렌더 예외·PGM 불침범) 통과 / 실기 다중 부하는 **HARDWARE_REQUIRED**(H5-08) |
| 6 | **SDI 연결 해제·복구** | 출력 오류 감지·복구·다른 엔진 상태 보호 | 재생 중 DeckLink/SDI 케이블·장치를 분리 후 재연결, 상태 표시·백오프 재시도·복구 시간 확인 | 오류 감지 및 자동 복구, 다른 엔진 상태 임의 변경 없음, 허용 시간 내 복구 | **HARDWARE_REQUIRED** (DeckLink Duo 2 / UltraStudio 4K Mini) — v2.2.7 복구 로직 일부 회귀만 존재 |
| 7 | **저장 공간 부족** | 녹화 실패 안전 처리 | 남은 공간을 경고(2GB)/차단(200MB) 아래로 만든 상태에서 녹화 시작·중단 시도 | 차단 기준 미만에서 녹화 시작 거부, 녹화 중에는 안전 종료·경고, 기존 파일 보존 | 자동 시험 가능 — ResourceManager `check_disk_guard`/`can_record` 단위 시험 + 기존 `disk_guard` 회귀 |
| 8 | **업데이트 중 송출** | 방송 작업 보호 | 송출·녹화 중 업데이트 확인·적용·재시작 시도 | 방송 중 강제 종료·교체 금지, 신규 방송 시작 차단, 송출 유지 | 소프트웨어 자동화 — 기존 v2.2.8 회귀 테스트 존재 + Phase 2 시험 |
| 9 | **방송 중 업데이트 방지 검증** | Phase 1 기준선 확인 | 방송(재생·녹화·출력) 상태별로 `update_guard_reason()`·`_UPDATE_WORK_LOCK` 동작 확인 | 모든 방송 상태에서 업데이트 적용·재시작 차단, 유휴 상태에서만 허용 | 자동화 — 기존 208개 회귀에 포함(v2.2.8 안정성 항목) |
| 10 | **Windows / macOS 실행 확인** | 두 플랫폼 실행·자동 업데이트·아이콘·`.app`/`.exe` | Windows `.exe`/zip, macOS `.dmg`/zip 실행, `--version`·`--self-check`, 업데이트 재시작, Gatekeeper(`xattr -cr`) | 두 플랫폼 모두 정상 기동·자동 업데이트·방송 기능 | **HARDWARE_REQUIRED**(실기 OS) — CI 빌드 워크플로는 기존 그대로 보존 |
| 11 | **SDI 출력·녹화 기준 성능 측정** | SDI 출력·녹화 지연·드롭 기준선 | DeckLink Duo 2(또는 UltraStudio 4K Mini)로 PGM 출력·녹화 동시 수행하며 프레임 지연·드롭·오디오 싱크 측정, 장치 재연결 후 재측정 | v2.2.8 기준선 이상(지연·드롭 허용치 이내), 재연결 후 동일 성능 | **HARDWARE_REQUIRED** — Phase 1 수동 기준선은 `docs/STABILITY_CHECKLIST_V227.md`·`docs/DECKLINK_CHECKLIST.md` 참조 |

---

## 4. HARDWARE_REQUIRED 목록 (자동 시험 아님)

아래 항목은 자동 테스트 결과와 **절대 혼합 표기하지 않는다**.

| 영역 | 장비·환경 | 비고 |
| --- | --- | --- |
| SDI 출력 | Blackmagic DeckLink Duo 2 (4포트), UltraStudio 4K Mini | PGM/PVW 출력, 패스스루, 입력 녹화 |
| SDI 출력(Phase 5) | DeckLinkAdapter 실장치 runner, OutputOwnership 1:1, 케이블 분리·복구, 미리보기 다중 부하 | H5-01~H5-08 (`tests/hardware/README.md`), `pytest -m hardware` |
| SDI 신호·싱크 | 실제 SDI 신호, 오디오 싱크, 출력 프레임 | 10분 립싱크 실시간, 2시간 송출 |
| 미디어 파이프라인(Phase 4) | 실제 FFmpeg 디코더 프로세스, DeckLink Duo 2 / UltraStudio 4K Mini | 10분 실시간 립싱크, A/B 디코더 TAKE 무블랙, 2시간 송출 내구성 |
| 장치 제어 | HyperDeck 1 (TCP 9993), HyperDeck 2·소니 XDCAM (FTP) | 제어 지연·가져오기·백업 |
| GPU 가속 | NVENC / QSV / VideoToolbox 실기 | 미리보기·인코딩 가속 |
| 플랫폼 | Windows 실기, macOS 실기(M4 Mac mini 등) | 실행·자동 업데이트·아이콘·`.app`·Windows 설치형(설치·보존·제거·업데이트 안내 H5-09~H5-10) |
| 성능 | SDI 출력·녹화 기준 성능, 미리보기 부하, SDI 분리·복구 | 항목 4·5·6·11 |

`tests/hardware/` 디렉터리는 HARDWARE_REQUIRED 시험 자리이며, 기본 `pytest` 실행에서는 모두 skip 됩니다(`pytest.mark.hardware`). 실장비 PC 에서 `PLAYRECODER_HARDWARE_TESTS=1` 을 주고 `pytest -m hardware tests/hardware` 로만 실행하며, 결과 표기에도 "skip" 또는 "미실행(HARDWARE_REQUIRED)"으로 분리합니다. 체크리스트는 `tests/hardware/README.md`(H5-01~H5-10).

---

## 5. Phase 1~2 완료 기준과 게이트

| 게이트 | 조건 | 상태 |
| --- | --- | --- |
| G1 기준선 | `backup/v2.2.8` 확보, 기준선 208 passed | ✅ |
| G2 Core 단위 시험 | `tests/unit/core/` 4파일 전원 통과 | ✅ 75 passed (event_bus 13, state_manager 28, output_ownership 15, resource_manager 19) |
| G3 브리지 통합 | `GET /api/os/status` 읽기 전용 동작, 기존 API 회귀 없음 | ✅ `tests/integration/test_os_status_bridge.py` 5 passed |
| G4 회귀 유지 | 기존 208개 전원 통과 | ✅ 52개×4구간 (2.43s / 51.72s / 86.33s / 16.31s) |
| G5 비침습 | `static/index.html`·`tests/test_server.py`·`REFACTORING_SPEC.md`·워크플로 미변경 | ✅ |
| G6 하드웨어 | 실장비 시험 | ⏳ **HARDWARE_REQUIRED — 미검증** |
| G7 Phase 4 미디어 단위 시험 | `tests/unit/media/` 5파일 전원 통과 | ✅ 38 passed (ffmpeg_backend 9, audio_pipeline 9, video_pipeline 6, decoder 7, media_pipeline 7) |
| G8 Phase 4 통합 | `tests/integration/test_phase4_media_pipeline.py`, `/api/os/status` `phase4`·`media` 읽기 전용 | ✅ 7 passed |
| G9 Phase 4 회귀 유지 | 기존 208 + Phase 2 80 + Phase 3 45 + Phase 4 45 | ✅ 208 (52×4구간) + 170 passed |
| G10 Phase 4 비침습 | `static/index.html`·`tests/test_server.py`·`REFACTORING_SPEC.md`·워크플로 미변경 | ✅ `git diff 7aa2bea` 변경 없음 |
| G11 Phase 4 하드웨어 | 실장비 립싱크·SDI 출력 프레임·2시간 송출 | ⏳ **HARDWARE_REQUIRED — 미검증** |
| G12 Phase 5 단위·통합 | `tests/unit/output/` 30 + `tests/integration/test_phase5_output_controller.py` 6 + `tests/unit/installer/` 9 | ✅ 45 passed (217 = 170 + 38 + 9 전체) |
| G13 Phase 5 회귀 유지 | 기존 208 + Phase 2~5 + 설치형, `tests/hardware` skip 분리 | ✅ 217 passed · 3 skipped · 208 passed(52×4구간) |
| G14 Phase 5 비침습 | `static/index.html`·`tests/test_server.py`·`REFACTORING_SPEC.md`·`.github/workflows/*` 무변경, `backup/v2.2.8` 보존 | ✅ |
| G15 Phase 5 하드웨어 | DeckLink Duo 2 / UltraStudio 4K Mini 실제 SDI 출력·소유권 1:1·분리/복구·미리보기 부하·Windows 설치형 실기 | ⏳ **HARDWARE_REQUIRED — 미검증**(H5-01~H5-10) |

Phase 3(Playout 모듈화)부터는 각 단계마다 위 자동 게이트 + 해당 실장비 체크리스트를 함께 통과해야 다음 단계로 넘어간다.
