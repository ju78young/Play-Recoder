# Play-Recoder Broadcast OS 아키텍처

> 목표: 기존 Play-Recoder(v2.2.8)를 새로 만드는 것이 아니라 **방송용 미니 운영체제(Broadcast OS)** 로 진화시킨다.
> 가장 중요한 설계 원칙: **사용자 인터페이스는 하나지만, 내부 엔진은 독립적으로 실행하고, 실제 방송 출력은 중앙 시스템이 통제한다.**
> 이 문서는 Phase 1~5 기준의 구현 상태와 최종 목표 구조를 함께 적는다.

---

## 1. 핵심 불변 원칙 — 7단계 단방향 제어 흐름

UI·API 는 Playout Engine·Audio/Video Pipeline·Output Controller·SDI 를 **직접 호출하지 않는다**. 모든 명령은 반드시 **State Manager 의 명령 유효성 검증**을 거쳐 아래 7단계 단방향 흐름으로만 내려간다.

```text
사용자 명령
    ↓
State Manager
    ↓
명령 유효성 확인
    ↓
Playout Engine
    ↓
Audio / Video Pipeline
    ↓
Output Controller
    ↓
SDI
```

- 이 흐름은 `app/core/state_manager.py` 모듈 docstring 과 `docs/STATE_MACHINE.md` 에도 핵심 불변 원칙으로 명시되어 있다.
- 버튼 클릭(UI 요청)과 실제 송출 상태를 같다고 가정하지 않는다. `ON_AIR` 전이는 **실제 출력 확인(`confirm_output`)이 통과한 경우에만** 일어난다.
- PGM 출력(영상·오디오)은 중앙 Output Ownership·Output Controller 만 변경할 수 있다.
- PVW 는 PGM 의 재생 상태를 임의로 변경할 수 없다.
- 모든 비동기 작업에는 세대 번호(`generation`/`epoch`)를 붙이고, 이전 세대의 늦은 작업 결과는 폐기한다.

### 엔진 간 통신 규칙

엔진끼리 서로의 내부 함수를 직접 호출하지 않고, 공통 **명령(command)** 과 **이벤트(event)** 로 통신한다.

**명령 페이로드 스키마**

```json
{
  "command": "TAKE",
  "source": "playlist",
  "item_id": "clip_001",
  "request_id": "unique-request-id",
  "generation": 12
}
```

| 필드 | 의미 |
| --- | --- |
| `command` | 명령 이름 (`LOAD`, `PREPARE`, `READY`, `TAKE`, `PLAY`, `PAUSE`, `RESUME`, `HOLD`, `STOP`, `RESET`, `ERROR` …) |
| `source` | 명령 출처 (`playlist`, `ui`, `streamdeck`, `scheduler` …) |
| `item_id` | 대상 항목 ID |
| `request_id` | 요청 고유 ID. 같은 ID 재전송은 중복으로 무시 |
| `generation` (`epoch` 별칭) | 상태 세대 번호. 현재 세대보다 낡으면 `ignored_stale` 로 무시 |

**이벤트 페이로드 스키마**

```json
{
  "event": "STATE_CHANGED",
  "engine": "core",
  "state": "ON_AIR",
  "item_id": "clip_001",
  "timestamp": 123456.789
}
```

| 필드 | 의미 |
| --- | --- |
| `event` | 이벤트 이름 (`STATE_CHANGED`, `OUTPUT_OWNER_CHANGED`, `COMMAND_REJECTED`, `RESOURCE_WARNING` …) |
| `engine` | 이벤트를 낸 엔진 (`core`, `playout`, `preview`, `recording`, `resource_manager` …) |
| `state` | 관련 상태 또는 상태 값 |
| `item_id` | 관련 항목 ID |
| `timestamp` | **단조 증가 시계(`time.monotonic()`)** 값. 순서·지연 계산에만 사용 |
| `iso_time` (별도) | 사람이 읽는 표시용 ISO 시각. 순서·지연 계산에 쓰지 않는다 |
| `request_id`, `generation` (선택) | 명령 추적용 |

> **월클락(`time.time()`/`datetime.now()`)으로 이벤트 순서나 지연을 계산하지 않는다.** 표시용 ISO 시각은 반드시 별도 필드(`iso_time`)로 분리한다.

---

## 2. 전체 아키텍처 (최종 목표)

```text
PLAY-RECODER — Broadcast Operating System
┌─────────────────────────────────────────────────────────────┐
│ 01. Control Center (UI 하나)                                 │
│     Main UI · Cue Sheet · Settings · Remote Control ·        │
│     Status Panel · Profiles                                 │
├─────────────────────────────────────────────────────────────┤
│ 02. Broadcast OS Core                                      │
│     State Manager · Event Bus · Resource Manager ·          │
│     Scheduler(예정) · Output Ownership · Recovery Manager(예정) │
├─────────────────────────────────────────────────────────────┤
│ 03. Independent Engines                                     │
│     Playback Engine(Playout) · Audio Engine · Video Engine · │
│     Preview Engine · Recording Engine · Streaming Engine    │
│     (뉴스는 별도 엔진이 아니라 Playlist/Cue + Scheduler +    │
│      Item Policy 로 처리 — 재생·뉴스 분기 없이 단일 Playout) │
├─────────────────────────────────────────────────────────────┤
│ 04. Hardware Abstraction Layer                              │
│     DeckLink · GPU · Audio I/O · FFmpeg · Display · Storage │
├─────────────────────────────────────────────────────────────┤
│ 05. Hardware / OS                                           │
│     Windows · macOS · CPU · GPU · SDI · 오디오 장치 · 저장장치 │
└─────────────────────────────────────────────────────────────┘
```

Core 는 모든 엔진을 직접 실행하는 거대한 프로그램이 아니라, **엔진들의 상태·명령·자원·출력을 통제하는 관리자**다.

### 구현 방식: Python 단일 프로세스 모듈형 모놀리스

- 당장은 마이크로서비스나 엔진별 별도 프로세스로 분리하지 않는다.
- **Python 단일 프로세스 기반 모듈형 모놀리스**로 출발하며, **FFmpeg 프로세스와 하드웨어(DeckLink/SDI 등) 접근만 필요한 범위에서 독립**시킨다.
- 이유: 방송 출력의 안정성이 코드 청결보다 우선이며, 프로세스 간 통신·동기화 지연이 새 장애 원인이 되는 것을 막기 위해서다.
- 기존 `server.py`(10,622줄)는 한 번에 쪼개지 않고, 기존 동작을 보존한 채 Phase 별로 책임을 옮긴다.

---

## 3. 디렉터리 구조와 역할

```text
Play-Recoder/
├── server.py                 # 실행 진입점 + 공유 상태(싱글턴·경로·설정) + app2 파사드 (v2.4.2 #20)
├── app2/                     # v2.4.2 #20: 실제 동작 모듈 (아래 §11)
│   ├── _server_ns.py         #   S 프록시 — server 전역을 호출 시점에 읽고 쓴다(monkeypatch 호환)
│   ├── routes/               #   HTTP 라우트(기능별 위임) — static·program·record·stream·settings·
│   │                         #   hyperdeck·xdcam·upload·update·misc
│   ├── runtime.py            #   FFmpeg 탐색·로그·probe·장치 탐지(DeckLink/NDI/GPU/디스크)
│   ├── media_args.py         #   FFmpeg 인자·방송 표준·오디오/영상 헬퍼
│   ├── recorder.py           #   녹화(Recorder·FeedBroker·리먹스)
│   ├── program_bus.py        #   ProgramBus·RawDecoder
│   ├── program_player.py     #   ProgramPlayer(타임라인·A/B 디코더·2×2)
│   ├── program_out.py        #   ProgramOut·ProgramFeed·MonitorOut·PassthroughOut·ProgramOutputs
│   ├── output_control.py     #   명령 게이트·방송 상태·출력 시작/정지·스탠바이/TAKE
│   ├── streamdeck.py         #   Stream Deck 명령 큐
│   ├── streaming.py          #   유튜브 송출·OAuth
│   ├── hyperdeck.py          #   HyperDeck(TCP 9993)·HyperDeckManager
│   ├── xdcam.py              #   소니 XDCAM FTP
│   ├── transfer.py           #   Uploader(드라이브)·Outputter
│   ├── clips.py              #   E-VCR 클립·Auto-News 연동·ClipsHandler(8780)
│   ├── broadcast_bridge.py   #   app/ Broadcast OS 브리지·실장비 잠금 연결·종료 정리
│   └── updater.py            #   자동 업데이트
├── app/
│   ├── bootstrap.py          # 시스템 초기화 진입점 — Core + Playout 인스턴스 초기화/연결
│   ├── application.py        # 서비스 조립 컨테이너 — Core 4대 모듈 + Phase 3 Playout + Phase 4 MediaPipeline + Phase 5 OutputController/Preview 조립 + status_snapshot()
│   ├── core/
│   │   ├── state_manager.py      # [구현] 중앙 상태·명령 파이프라인
│   │   ├── event_bus.py          # [구현] 이벤트 발행/구독·이력 링버퍼
│   │   ├── output_ownership.py   # [구현] PGM/PVW/REC/STREAM 출력 소유권
│   │   ├── resource_manager.py   # [구현] 자원 감시·가드·논리 예약
│   │   ├── scheduler.py          # [구현] Phase 3 — 단조 시계 예약·세대 토큰·취소/일시정지·콜백 예외 격리
│   │   └── hardware_lock.py      # [구현] 실장비 자원 배타 잠금·임대 — server.py 실경로가 쓴다
│   ├── playback/             # [Phase 3 구현] playout_engine.py, playlist.py, cue_manager.py, transition.py, timeline.py
│   ├── media/                # [Phase 4 구현] ffmpeg_backend.py, decoder.py, audio_pipeline.py, video_pipeline.py, pipeline.py
│   ├── output/               # [Phase 5 구현] device_manager.py, decklink_adapter.py, sdi_controller.py, passthrough.py
│   └── preview/              # [Phase 5 구현] preview_manager.py, frame_queue.py, renderer.py
├── static/
│   ├── index.html            # 기존 UI 유지 (Phase 1~2 수정 없음)
│   ├── css/                  # [골격 .gitkeep]
│   └── js/                   # [골격 .gitkeep]
├── tests/
│   ├── unit/core/            # Phase 2 Core 단위 시험 4종
│   ├── unit/media/           # Phase 4 미디어 파이프라인 단위 시험 5종
│   ├── unit/output/          # Phase 5 Output Controller·Preview Engine 단위 시험
│   ├── integration/          # /api/os/status 브리지·Phase 3~5 통합 시험
│   ├── hardware/             # HARDWARE_REQUIRED 실장비 체크리스트(기본 skip, pytest -m hardware)
│   └── regression/           # 기존 208개 회귀 기준선 보존
├── docs/
│   ├── ARCHITECTURE.md       # 이 문서
│   ├── STATE_MACHINE.md      # 상태·전이·명령 파이프라인·세대
│   ├── OUTPUT_POLICY.md      # 출력 소유권 정책
│   ├── TEST_PLAN.md          # 자동 시험 전략·필수 안정성 11항목
│   └── BROADCAST_OS_BASELINE_V228.md  # v2.2.8 기준선 스냅샷
└── .github/workflows/        # 기존 CI 워크플로 그대로 보존 (수정 금지)
```

### 패키지별 역할과 이관 대상

| 새 위치 | 기존 v2.2.8 위치 | 이관 방침 | 현재 상태 |
| --- | --- | --- | --- |
| `app/core/state_manager.py` | `ProgramPlayer._epoch`, 모드 전환 가드, `Handler` 분기 | 상태 전이·세대 검증을 중앙화 | Phase 2 구현 |
| `app/core/event_bus.py` | 없음(로그·폴링 분산) | 공통 이벤트 버스·이력 링버퍼 신설 | Phase 2 구현 |
| `app/core/output_ownership.py` | `PROGRAM_OUT`/`PVW_OUT`/`PROGRAM_OUTPUTS`/`program_onair` | PGM 영상·오디오 단일 소유권, PVW 독립 | Phase 2 구현(논리) |
| `app/core/resource_manager.py` | `disk_guard`, `record_capacity`, `detect_gpu` | 자원 감시·경고·가드 | Phase 2 구현(읽기·논리) |
| `app/core/scheduler.py` | `PLAY`/뉴스 예약 없음 | 큐시트 자동 진행 | Phase 3 구현 — **v2.4.3 삭제(관찰 전용)** |
| `app/core/recovery_manager.py` | 업데이트·SDI 복구 일부 | 통합 복구 정책 | v2.4.2 #19 삭제(빈 골격) |
| `app/playback/*` | `ProgramPlayer`, `RawDecoder`, `ProgramBus`, 플레이리스트 API | 단일 Playout Engine 유지하며 분리 | Phase 3 구현(호환 추출·어댑터) — **관찰·시험 전용(실송출 경로 아님)** |
| `app/media/*` | FFmpeg 명령·디코더·오디오 보정 | FFmpeg 어댑터·파이프라인 분리(기존 코드 보존형) | Phase 4 구현 — **v2.4.3 삭제(관찰·시험 전용)** |
| `app/output/*` | `ProgramOut`, `PassthroughOut`, DeckLink 탐지 | 장치·SDI 어댑터 분리 | Phase 5 구현 — **v2.4.3 삭제(관찰·시험 전용)**. 포트 역할 상수·`normalize_port_role` (device_manager.py) 은 실경로라 유지 |
| `app/preview/*` | `ProgramFeed`, `FeedBroker` | drop-oldest 큐 유지·SDI 경로 격리 | Phase 5 구현(Preview Engine) — **v2.4.3 삭제(관찰·시험 전용)** |
| `app/recording/*` · `app/streaming/*` · `app/devices/*` · `app/monitoring/*` · `app/storage/*` · `app/api/*` | `Recorder`, `StreamManager`, `HyperDeck*`/`XdcamManager`, `log_event`, `load_settings`/`save_settings`, `Handler.do_GET/do_POST` | — | v2.4.2 #19 삭제(빈 스텁 12개 모듈 + 패키지 `__init__` 6개). 실제 구현은 `server.py`·`app2/` 에 있다 |

> **중요 (v2.4.2 #19 기준)**: `app/playback`·`app/media`·`app/preview`·`app/output`·`app/core` 의 Broadcast OS 엔진은 `BroadcastApplication` 이 조립해 `GET /api/os/status` 스냅샷과 단위 시험에만 쓰는 **관찰·시험 전용(실송출 경로 아님)** 자산이다. 실제 송출·녹화·재생·업데이트 경로는 `server.py` 와 `app2/`(v2.4.2 #20 분리)가 담당하며, `app/` 중 실경로가 쓰는 것은 `app/core/hardware_lock.py`(실장비 잠금)·`app/output/device_manager.py` 의 포트 역할 상수·`app/bootstrap.py`(브리지) 뿐이다.
>
> **v2.4.3 정리**: 관찰·시험 전용이던 `app/media/*`·`app/preview/*`·`app/output/{sdi_controller,decklink_adapter,passthrough}.py`·`DeviceManager` 클래스·`app/core/scheduler.py`·`app/playback/transition.py` 를 삭제했다. 실경로가 쓰는 `app/core/hardware_lock.py`·Core 4모듈·`app/playback`(PlayoutEngine·Playlist·Cue·Timeline)·`app/output/device_manager.py` 상수부·`app/bootstrap.py`·`app/application.py` 최소 조립부만 남았고, `GET /api/os/status` 도 `locks`·`device_roles`·`playout` 등 최소 실상태만 돌려준다. `app/` 에서 약 5,240줄을 삭제했다.
>
> Phase 2 에서 새로 구현한 Core 4대 모듈은 기존 재생·녹화·송출 경로를 바꾸지 않는다. `server.py` 는 `app.bootstrap → app.application` 으로 인스턴스를 만들고 `GET /api/os/status` 를 노출한다.
> Phase 3 에서는 `Handler._program_post_locked` 의 핵심 명령(`play`·`take`·`pause`·`stop`)을 `_program_command → PlayoutEngine.submit_command → StateManager.submit` 경로로 연결했다. 기존 `ProgramPlayer` 는 어댑터(`_ProgramPlayoutAdapter`)로 결과·상태를 그대로 보존하며, 상태가 맞지 않으면 기존 동작으로 폴백한다. 자세한 내용은 §7 참조.

---

## 4. v2.2.8 기준선 요약

자세한 스냅샷은 `docs/BROADCAST_OS_BASELINE_V228.md` 참조.

| 항목 | v2.2.8 기준선 |
| --- | --- |
| 기준 커밋 / 태그 | `da98193` / `v2.2.8` (origin/main 동일) |
| 백업 브랜치 | `backup/v2.2.8` |
| 실행 진입점 | `server.py` (10,622줄 / 462,611바이트) |
| 화면 | `static/index.html` (6,955줄 / 369,129바이트, 인라인 JS 함수 199개·fetch 61곳) |
| 회귀 시험 | `tests/test_server.py` 208개 — 기준선 208 passed (52개×4구간 실행) |
| 기존 명세 | `REFACTORING_SPEC.md` (v2.1, 그대로 보존) |
| 서버 클래스 | 18개 (`Recorder`, `ProgramPlayer`(62 메서드), `Updater`(26), `XdcamManager`(24), `HyperDeckManager`(22) 등) |
| 전역 인스턴스 | `PROGRAM`, `PROGRAM_OUT`, `PVW_OUT`, `PROGRAM_FEED`, `PVW_FEED`, `MONITOR`, `PASSTHROUGH_OUT`, `PROGRAM_OUTPUTS`, `RECORDERS[1|2]`, `STREAMER`, `HYPERDECKS`, `XDCAM`, `UPLOADER`, `UPDATER`, `OUTPUTTER` 등 |
| API | GET 경로 37개(정적 포함) + POST 경로 33개(프로그램 명령 22종 포함) — 형식 100% 유지 |
| 외부 의존 | FFmpeg/FFprobe(참조 41/9곳), DeckLink(146곳), HyperDeck TCP 9993, XDCAM FTP, rclone, GitHub 업데이트 |
| 플랫폼 | Windows / macOS(UltraStudio 4K Mini 지원) |
| Phase 1~2 변경 | `server.py` 37줄 추가(import 1 + 브리지 함수 + GET 분기 1 + main 초기화 1) 외 기존 코드 변경 없음 |

이미 v2.1~v2.2.8 에서 확보한 Broadcast OS 성향의 자산(그대로 유지):
단일 재생 엔진(재생/뉴스 분기 제거), 비동기 작업 세대 토큰(`_epoch`), 미리보기 drop-oldest 프레임 큐 분리, 오디오 샘플 누적 보정, DeckLink 포트별 역할 설정, HyperDeck 제어, 오디오 레벨 미터, 업데이트 중 방송 작업 보호, SDI 재연결·지연 계측.

**뉴스 엔진에 대한 결정**: 재생 모드와 뉴스 모드를 다시 분리하지 않는다. 뉴스 큐시트는 플레이리스트 데이터, 뉴스 재생은 기존 Playout Engine, 뉴스 자동 진행은 Scheduler, 뉴스별 전환 규칙은 Item Policy 로 취급한다. 두 엔진의 오디오 중복 출력 문제를 구조적으로 막기 위해서다.

---

## 5. Phase 로드맵과 버전·브랜치 전략

### 단계별 버전 로드맵

| 버전 | 목표 | 주요 내용 | 상태 |
| --- | --- | --- | --- |
| **2.2.8** | 기존 안정화 기준선 | 태그 `v2.2.8` / `backup/v2.2.8`, 회귀 208개 | ✅ 기준선 확보 |
| **2.3.0** | Broadcast Core 도입 | StateManager·EventBus·OutputOwnership·ResourceManager, `app/` 골격, `/api/os/status`, 단위 시험 | ✅ Phase 1~2 로컬 완료(미배포) |
| **2.4.0** | 엔진 모듈화 | Phase 3: Playout Engine·Playlist·Cue·Transition·Timeline, 뉴스 큐시트/일반 플레이리스트 통합, Scheduler | ✅ Phase 3 로컬 완료(미배포) |
| **2.5.0** | 오디오·미리보기 독립화 | Phase 4: Audio/Video Pipeline 분리(로컬 완료) → Phase 5: Output Controller / DeckLink·UltraStudio 분리, Preview Engine 격리(drop-oldest 유지) | Phase 4·5 ✅ 로컬 완료(미배포) |
| **2.6.0** | 통합 모니터링 | Phase 6: Monitoring(log·performance·watchdog)·RecoveryManager·통합 상태 패널 | 예정 |
| **3.0.0** | Broadcast OS 정식화 | Phase 7: 통합 검증(자동 + 실장비), 방송 현장 투입 판정 | 예정 |

> 버전 숫자는 기능이 완성되지 않은 상태에서 올리지 않는다. 모든 단계에서 기존 208개 회귀 테스트와 신규 테스트를 통과해야 하며, 실제 SDI 장비 검증 없이 방송 안정성을 보장했다고 판단하지 않는다.

### 브랜치 전략

| 브랜치 | 용도 |
| --- | --- |
| `main` | 안정화된 배포 버전 (직접 작업 금지, 태그·릴리즈 기준) |
| `develop` | 통합 개발 (단계 완료분 병합) |
| `feature/broadcast-core` | 중앙 관리 시스템 (Core 4대 모듈) |
| `feature/audio-manager` | 오디오 분리 (Phase 4) |
| `feature/preview-engine` | 미리보기 독립화 (Phase 5) |
| `feature/device-manager` | SDI 장치 관리 (Phase 5) |

- 이번 Phase 1~2 작업은 위 `feature/broadcast-core` 역할의 로컬 브랜치 **`feat/broadcast-os-v3`** 에서 진행했으며, `main`·`origin` 에는 병합·푸시하지 않았다.
- 백업 태그 `v2.2.8` 과 백업 브랜치 `backup/v2.2.8` 이 기준선을 보호한다.

---

## 6. Phase 2 Core 모듈 요약

| 모듈 | 클래스 | 핵심 책임 | 관련 문서 |
| --- | --- | --- | --- |
| `app/core/state_manager.py` | `State`(Enum 8종), `StateManager`, `Command` | 전이 표 검증, request_id·generation 검증, 8단계 파이프라인, `confirm_output` 없으면 `ON_AIR`/정지 완료 차단, `RLock`, `snapshot()` | `STATE_MACHINE.md` |
| `app/core/event_bus.py` | `EventBus` | 구독/해제, 발행, 단조 시각, 이력 링버퍼, 구독자 예외 격리 | 이 문서 §1 |
| `app/core/output_ownership.py` | `OutputOwnership`, `OutputChannel` | PGM 영상/오디오 단일 소유권, PVW 독립·PGM 변경 차단, REC/STREAM 승인 소비자 검증, 7단계 전환 | `OUTPUT_POLICY.md` |
| `app/core/resource_manager.py` | `ResourceManager`, `ResourceThresholds` | CPU/RAM/디스크/GPU 샘플링(psutil 선택·표준 폴백), 임계치 경고·디스크 가드·GPU CPU 폴백 권고, 논리 예약(배타/공유/TTL) | `TEST_PLAN.md` |
| `app/application.py` | `BroadcastApplication` | Core 조립, `status_snapshot()` | 이 문서 §3 |
| `app/bootstrap.py` | `init_application` 등 | 프로세스 전역 Core 초기화(스레드·장치 없음) | 이 문서 §3 |

### `GET /api/os/status` (읽기 전용 브리지)

기존 API·동작을 한 바이트도 바꾸지 않고 추가한 조회 전용 엔드포인트다.

```json
{
  "ok": true,
  "app": "play-recoder-broadcast-os",
  "version": "2.2.8",
  "phase": "phase2-core",
  "phase3": "phase3-playout",
  "phase4": "phase4-media",
  "phase5": "phase5-output",
  "ownership": { "owners": {"pgm_video": null, "pgm_audio": null, "pvw_video": null, "pvw_audio": null}, "consumers": {} },
  "resources": { "cpu_percent": 12.0, "ram_percent": 48.0, "disk": {}, "gpu": null, "warnings": [] },
  "playout": { "engine": "single", "phase": "phase3-playout", "phase4": "phase4-media", "phase5": "phase5-output", "adapter": "ProgramPlayer", "playlist": {}, "cue": {}, "timeline": {}, "scheduler": {}, "media": null, "output": null },
  "scheduler": { "generation": 0, "pending": [], "pending_count": 0, "next_due": null, "counters": {} },
  "media": { "phase": "phase4-media", "attached": false, "state": "idle", "available": false, "hardware_required": true, "video": {}, "audio": {}, "lipsync": {}, "drift": {}, "backend": {}, "legacy": { "source": "ProgramPlayer" }, "clock": "time.monotonic" },
  "output": { "phase": "phase5-output", "name": "SDIController", "attached": false, "active": false, "hardware_required": true, "hardware_verified": false, "pairing": {}, "adapter": {}, "passthrough": {}, "clock": "time.monotonic" },
  "preview": { "phase": "phase5-output", "name": "PreviewManager", "pgm_untouched": true, "blocking": false, "drop_oldest": true, "channels": {}, "clock": "time.monotonic" },
  "events": []
}
```

- Phase 2 통합 시험 호환을 위해 `phase` 값은 `"phase2-core"` 를 유지하고, Phase 3 범위는 `phase3`·`playout.phase`, Phase 4 범위는 `phase4`(`"phase4-media"`)·`media`, Phase 5 범위는 `phase5`(`"phase5-output"`)·`output`·`preview` 로 알린다.
- Core 초기화·조회가 실패해도 기존 서버 기능에는 영향이 없고 응답만 `{"ok": false, "message": ...}` 로 돌아온다.

---

## 7. Phase 3 Playout 모듈화·명령 라우팅 (2026-12-24 로컬 완료)

Phase 3 은 기존 단일 재생 엔진(`ProgramPlayer`)을 한 번에 재작성하지 않고, 호환 파사드를 유지한 채 책임이 명확한 모듈로 추출했다.

| 모듈 | 클래스 | 핵심 책임 |
| --- | --- | --- |
| `app/core/scheduler.py` | `Scheduler`, `ScheduledTask` | 단조 시계(`time.monotonic()`) 예약, `StateManager.is_current(generation=)` 세대 검증 후 낡은 예약 폐기, 취소/일시정지/재개, 콜백 예외 격리, 선택적 감시 스레드(기본 꺼짐) |
| `app/playback/playlist.py` | `PlaylistManager` | 플레이리스트·뉴스 큐시트 데이터 정규화(`trimStart/trimEnd/stopAfter/endAction/loop/excluded` 호환), 선택·순서 이동, 항목 정책 `item_policy`(`hold`/`auto_next`/`loop`/`news_cue`), 저장 형식 `{"name","paths","items"}` 호환 |
| `app/playback/cue_manager.py` | `CueManager` | PVW 큐잉·대기 항목, A/B 슬롯 역할 교체(TAKE), 준비 토큰(낡은 비동기 결과 폐기), PGM 과 같은 항목 PVW 큐잉 차단(PGM 불침범). 실제 디코더는 어댑터 위임 |
| `app/playback/transition.py` | `TransitionManager`, `TransitionDecision` | `hold`(첫 화면 대기)·`auto_next`(연속)·`loop`(같은 항목 반복)·`news_cue`(PVW 에만 큐잉 후 TAKE 대기)·수동 넘김(`hold_wait`)·끝(`end_hold`) 판정 |
| `app/playback/timeline.py` | `TimelineTracker` | 구간(trim)·프레임레이트(30000/1001) 길이, 단조 시계 기반 위치·남은 시간·경과 계산, 일시정지 시 위치 유지 |
| `app/playback/playout_engine.py` | `PlayoutEngine`, `NullPlayoutAdapter` | Core 4대 모듈 + Scheduler + Playlist/Cue/Transition/Timeline 을 조율하는 **단일 재생 엔진**. `StateManager` executor/`confirm_output` 연결, PGM 영상·오디오 `OutputOwnership` 획득/해제, 항목 끝 전환 적용, `legacy_call` 어댑터 경로 |
| `app/application.py` | `BroadcastApplication` | Phase 3 모듈 조립, `status_snapshot()` 에 `playout`·`scheduler`·`phase3` 추가(기존 키·`phase` 값 유지) |

### 명령 라우팅 연결 지점 (`server.py`)

```text
POST /api/program/{play,take,pause,stop}
    ↓ Handler._program_post_locked
_program_command(action, PROGRAM.<method>)
    ↓ PlayoutEngine.submit_command(command, legacy_call=...)
1) _reconcile_from_adapter() — 기존 PROGRAM 실제 모드/ PVW 상태를 StateManager 에 비침습 동기화
2) StateManager.submit() — 8단계 파이프라인(상태표·세대·자원 검증)
    ├ executor: legacy_call() 실행(정확히 1회) → (ok, msg) 그대로 보관
    │           ON_AIR 성공 시 OutputOwnership PGM 영상·오디오 획득(소유자 playout)
    │           STOP 성공 시 PGM 소유권 해제
    └ confirm_output: 어댑터(_ProgramPlayoutAdapter.confirm_on_air/stopped)의 실제 상태와
                      PGM 소유권 확인 — 통과한 경우에만 ON_AIR / 정지 완료(IDLE)
3) 응답은 기존 ProgramPlayer 결과 (ok, message) 를 한 글자도 바꾸지 않는다
   - 상태표상 받을 수 없거나 검증 단계에서 거부되면 legacy_call 을 직접 실행하고 폴백(동작 100% 보존)
   - 기존 명령이 실패하면 결과 문구를 그대로 돌려주고 StateManager 상태를 실제에 재정렬
```

- Scheduler 명령도 `StateManager.submit()` 만 거친다. 직접 Playout/Output/SDI 를 호출하지 않는다.
- 뉴스 모드는 별도 엔진을 만들지 않았다. 뉴스 큐시트는 `PlaylistManager(kind="news_cue")` + `item_policy` 데이터이고, 같은 `PlayoutEngine` 의 `TransitionManager` 가 `hold`/`auto_next`/`news_cue` 를 판정하며, `Scheduler` 가 정해진 시각의 명령을 제출한다.
- 기존 `ProgramPlayer`(62 메서드)·`ProgramOut`·FFmpeg 디코더 스레드·A/B 디코더 내부는 건드리지 않았다.

### Phase 3 시험

- `tests/unit/core/test_scheduler.py` — 단조 시계·세대 폐기·취소/일시정지·콜백 예외 격리·반복 예약
- `tests/unit/playback/test_playlist.py`, `test_cue_manager.py`, `test_transition.py`, `test_playout_engine.py` — 정규화/정책/슬롯/전환/엔진·소유권·fail-closed
- `tests/integration/test_phase3_playout_routing.py` — 모드·정책 전환 100회 무충돌, PVW→TAKE 단일 소유권, 뉴스 항목 정책, v2.2.8 `/api/program/status` 응답 키 호환, 서버 명령 라우팅·폴백 결과 보존

### 다음 단계 후보 — Phase 4: 오디오/영상 파이프라인 분리

- `app/media/` 의 FFmpeg 명령·디코더·오디오 보정을 어댑터 뒤로 분리하되, 기존 `RawDecoder`/`ProgramBus`/오디오 샘플 누적 보정(29.97fps·48000Hz)의 동작을 회귀 기준으로 고정한다.
- `PlayoutEngine` 의 어댑터 경계를 실제 디코더·출력 어댑터로 확장해 출력 확인까지 한 흐름으로 연결한다.
- 오디오 중복 출력 0건·립싱크 기준은 소프트웨어 시험과 실장비(HARDWARE_REQUIRED) 시험을 분리해 판정한다.

---

## 8. Phase 4 오디오·영상 파이프라인 분리 (2026-12-24 로컬 완료)

Phase 4 는 기존 `server.py` 의 `RawDecoder`·`ProgramBus`·`ProgramPlayer`·FFmpeg 디코더 스레드·A/B 디코더를 **한 줄도 바꾸지 않고** 그 동작·수치를 회귀 기준으로 고정한 뒤, 그 앞에 교체 가능한 미디어 파이프라인 어댑터 계층(`app/media/`)을 두었다.

### 모듈 구성

| 모듈 | 클래스·함수 | 핵심 책임 |
| --- | --- | --- |
| `app/media/ffmpeg_backend.py` | `FFmpegBackend`, `FFmpegUnavailableError`, `program_samples`, `audio_samples_to_send`, `program_frame_bytes`, `video_filter_chain`, `audio_filter_chain`, `build_raw_decoder_cmd`, `clip_decoder_args`, `program_standard`, `parse_frame_rate` | FFmpeg 명령·인수 빌더(기존 `RawDecoder.build_cmd`·`clip_decoder_args`·필터 사슬과 동일 값), 오디오 샘플 누적 보정 수식, 경로/가용성 확인(fail-closed) |
| `app/media/decoder.py` | `FrameSource`·`AudioSource` 프로토콜, `LegacyDecoderAdapter`, `FailedDecoderAdapter`, `NullDecoder`, `CallableDecoderFactory`, `NullDecoderFactory`, `open_decoder` | 기존 `RawDecoder` 를 공통 인터페이스로 감싸기, 생성·시작·읽기 예외 격리(fail-closed), 소프트웨어 시뮬레이션 디코더 |
| `app/media/audio_pipeline.py` | `AudioSampleClock`, `LipsyncTracker`, `AudioPipeline`, `silence`, `audio_peak_dbfs`, `audio_peak`, `crossfade_audio` | 프레임당 정확한 오디오 샘플 수 누적 보정, 단조 시계(`time.monotonic`) 립싱크 계측, 단일 소유권·중복 프레임 차단 |
| `app/media/video_pipeline.py` | `VideoPipeline` | 프레임 크기 검증(`4,147,200`바이트, 1080i), hold/black 유지, 단일 소유권, sink 게시 |
| `app/media/pipeline.py` | `MediaPipeline`, `PHASE4_PHASE`, `HARDWARE_REQUIRED_MESSAGE` | 영상·오디오·디코더를 묶는 미디어 파이프라인 어댑터. `begin`/`resume`/`pause`/`stop`/`confirm_output`/`confirm_stopped`/`step`/`snapshot`/`drift_report` |
| `app/application.py` | `BroadcastApplication` | `media_pipeline` 조립, `status_snapshot()` 에 `phase4`·`media` 추가(기존 `phase`·`phase3` 키 유지) |

### 회귀 기준으로 고정한 수치 (v2.2.8 동일)

- 표준: `1080i59.94` = `1920×1080`, `30000/1001` fps, uyvy422 프레임 `4,147,200`바이트, 검정 프레임 `[128,16,128,16]` 반복
- 오디오: `48000Hz`, 스테레오 s16le(4바이트/샘플). 29.97fps 에서 `48000/29.97 = 1601.6` 샘플/프레임 → 프레임마다 **1601·1602 샘플을 교대**해 누적 오차 ±0.5샘플 이내
- 10분(17,982프레임) 시뮬레이션: 누적 28,799,971 샘플(이상값 28,799,971.2), 드리프트 −0.2샘플(반올림 목표 대비 0샘플). 보정 없이 1601 고정 시 약 10,777샘플(≈0.22초) 밀림
- 명령 빌더: `build_raw_decoder_cmd`·`clip_decoder_args`·필터 사슬 출력이 `server.RawDecoder.build_cmd`·`server.clip_decoder_args`·`server.audio_filter_chain`·`video_filter` 와 문자열 단위로 같음(시험으로 고정)

### 단방향 제어 흐름 연결 (PlayEngine → MediaPipeline → confirm_output)

```text
사용자 명령 → StateManager(유효성·세대·상태 검증)
    → PlayoutEngine executor(legacy_call 또는 내부 어댑터 호출)
        → PGM 소유권 획득(OutputOwnership pgm_video/pgm_audio)
        → MediaPipeline.begin(item) / resume()
              ├ VideoPipeline.prepare(owner)  → 프레임 크기 검증·sink 게시
              ├ AudioPipeline.prepare(owner)  → 샘플 누적 보정·중복 차단
              └ DecoderAdapter.start()        → LegacyDecoderAdapter 또는 NullDecoder
    → confirm_output: 어댑터 실제 상태 + OutputOwnership + MediaPipeline.confirm_output()
        (디코더 생존·영상/오디오 소유자 1명 일치·hardware_required 아님)
    → 통과한 경우에만 ON_AIR, 아니면 상태 유지 + 미디어 세션·PGM 소유권 회수(fail-closed)
```

- `STOP` 은 executor 에서 `MediaPipeline.stop(owner)` 로 영상·오디오 소유권을 해제하고, `confirm_output(mode="stop_complete")` 이 `MediaPipeline.confirm_stopped()` 까지 확인해야 `IDLE` 로 완성된다.
- `PAUSE`·`HOLD`·항목 끝 `hold_wait`/`end_hold` 는 파이프라인을 일시정지 상태로 두며, 일시정지 중 `confirm_output()` 은 `media_not_playing` 으로 실패한다. `PLAY`(재개)·`RESUME` 은 새 디코더를 만들지 않고 `resume()` 으로 이어간다.
- 항목 끝 전환(`loop_same`·`auto_next`)도 새 항목의 `MediaPipeline.begin()` 을 거친다.
- `BroadcastApplication` 기본 조립(`media_pipeline=None`)에서는 미디어 파이프라인이 **상태 노출용**(`media.attached=false`)으로만 존재하고 Phase 3 동작(미디어 관문 없음)을 그대로 보존한다. `BroadcastApplication(media_pipeline=…)` 또는 `set_media_pipeline()` 로 명시 연결한 경우에만 관문이 동작한다.
- 기존 `server.py` 는 `broadcast_os()` 에서 `_attach_media_observer()` → `_program_media_status()` 로 기존 `PROGRAM`·FFmpeg 상태를 **읽기 전용**으로 비춰 `media.legacy` 에 싣는다(재생 동작 변경 없음).

### 실패 격리(fail-closed) 규칙

| 상황 | 결과 |
| --- | --- |
| 디코더 어댑터 미연결 / ffmpeg 없음 | `state="hardware_required"`, `begin()` 실패(`HARDWARE_REQUIRED`), `confirm_output()` → `media_hardware_required` |
| 디코더 팩토리·`start()`·`take_frame`·`take_audio` 예외 | `FailedDecoderAdapter` / `LegacyDecoderAdapter.failed=True`, 예외를 밖으로 던지지 않음, `confirm_output()` → `media_decoder_unavailable`/`media_decoder_not_alive` |
| 프레임 크기 불일치 | `VideoPipeline.publish` → `invalid_frame_size`, 게시하지 않음 |
| 같은 프레임 번호 오디오 재송출 | `AudioPipeline.publish_frame` → `duplicate_frame` (오디오 중복 송출 0건) |
| 다른 소유자의 오디오·영상 준비/송출 | `audio_owner_conflict`/`video_owner_conflict`/`not_audio_owner`/`not_video_owner` |
| `confirm_output` 실패 | `ON_AIR` 전이 차단, 상태 유지, 미디어 세션·PGM 소유권 회수, `PLAYOUT_MEDIA_FAILED` 이벤트 |

### `GET /api/os/status` Phase 4 필드 (읽기 전용)

- `phase4`: `"phase4-media"`
- `media`: `MediaPipeline.snapshot()` + `attached`(엔진 관문 연결 여부) + `phase`
  - `state`, `available`, `hardware_required`, `hardware_note`, `error`, `owner`
  - `backend`(FFmpeg 경로·가용성), `video`, `audio`, `decoder`
  - `drift`: `{samples_sent, last_frame, drift_samples, rounded_drift_samples, frames, rate, num, den}`
  - `lipsync`: `{clock:"time.monotonic", measurements, max_abs_offset_ms, max_abs_drift_samples, last, history}`
  - `legacy`: `{source:"ProgramPlayer", mode, standard, width, height, current, item, decoders_alive:{A,B}, frames_out, dropped, audio_rate, ffmpeg, clock}` (서버 브리지 관찰값)
- `playout.phase4`: `"phase4-media"`, `playout.media`: 엔진에 연결된 미디어 스냅샷(또는 `null`)
- 기존 Phase 2/3 호환 키(`phase:"phase2-core"`, `phase3:"phase3-playout"`, `state`·`ownership`·`playout`·`scheduler`·`events`)는 그대로 유지한다.

### Phase 4 HARDWARE_REQUIRED (자동 시험 아님)

- 실제 FFmpeg 디코더 프로세스로 10분 실시간 재생 시 영상·오디오 립싱크(소프트웨어 시험은 17,982프레임 수치 시뮬레이션)
- DeckLink Duo 2 / UltraStudio 4K Mini SDI PGM·PVW 출력 프레임·오디오 싱크
- 두 디코더 슬롯(A/B) 동시 디코딩 시 CPU·스레드·메모리 한계와 TAKE 순간 무블랙 전환
- 2시간 연속 송출 시 메모리·스레드·FFmpeg 프로세스 증가 추이

### Phase 5 연결 — §9 참조

Phase 5 의 구현 결과·단방향 제어 흐름·검증 항목은 아래 §9 에 정리한다. Phase 4 기본 조립(`media_pipeline=None`, `output_controller=None`)에서는 기존 동작이 그대로 보존된다.

---

## 9. Phase 5 Output Controller / DeckLink·UltraStudio 분리·Preview Engine (2026-12-24 로컬 완료)

기존 `ProgramOut`·`PassthroughOut`·`ProgramFeed` 는 한 줄도 바꾸지 않고, 그 앞에 교체 가능한 **Output Controller**(`app/output/`)와 **Preview Engine**(`app/preview/`) 계층을 두었다. 기본 조립에서는 상태 노출용(`attached=false`)으로만 존재하고, `BroadcastApplication(output_controller=…)` 또는 `set_output_controller()` 로 명시 연결한 경우에만 `confirm_output` 관문이 동작한다.

### 모듈 구성

| 모듈 | 클래스 | 핵심 책임 |
| --- | --- | --- |
| `app/output/device_manager.py` | `DeviceManager` | DeckLink Duo 2 4포트(1=pgm_out·2=rec_in·3=passthrough_out·4=none), UltraStudio 4K Mini 1포트 풀듀플렉스(pgm_out·rec_in 자동 배정, 물리 PVW 없이 화면 PVW), GPU·오디오 상태. 장치·프로브가 없으면 `available=false`·`hardware_required=true`, `require_hardware()`/`start_pgm()` 은 `HARDWARE_REQUIRED` 로 **fail-closed**. 포트 충돌(`duplex_conflict`·중복 출력·미지원 방향) 차단 |
| `app/output/decklink_adapter.py` | `DeckLinkAdapter`, `SimulatedDeckLinkAdapter`, `NullDeckLinkAdapter` | SDI 출력 하드웨어 인터페이스 래퍼(`runner(role, device, std) → handle`). 공개 메서드 예외 격리, `start`/`publish`/`confirm_output`/`recover`/`stop`/`confirm_stopped`. 시뮬레이션은 `hardware_verified=false`. `Null` 은 항상 `HARDWARE_REQUIRED` |
| `app/output/sdi_controller.py` | `SDIController` (`OutputController` 별칭) | SDI 로 나가는 **유일한 통제자**. `start_pgm` 이 `OutputOwnership` 의 `pgm_video`·`pgm_audio` 소유자 1명과 활성 출력 싱크를 **1:1** 로 연결. `confirm_output` = 소유권 1:1 유지 + 어댑터 생존. `stop_pgm`/`confirm_stopped`, PVW 독립(`start_pvw`/`confirm_pvw`/`stop_pvw`), `recover`(같은 소유자·같은 장치로만 재시작, 소유권을 빼앗지 않음), 이벤트(`OUTPUT_SDI_STARTED/STOPPED/RECOVERY/FAILED`) |
| `app/output/passthrough.py` | `Passthrough`, `SimulatedPassthrough` | 입력 SDI → 출력 SDI 패스스루 어댑터 인터페이스(PGM 소유권과 분리, fail-closed) |
| `app/preview/frame_queue.py` | `FrameQueue` | drop-oldest 비차단 유한 큐. `put` 은 절대 블록하지 않고 가득 차면 가장 오래된 프레임을 버리며 `drops` 를 정확히 센다(단조 시계) |
| `app/preview/renderer.py` | `PreviewRenderer` | 큐 소비·렌더 콜백 어댑터. 콜백 예외 격리, 채널별 큐 |
| `app/preview/preview_manager.py` | `PreviewManager` | Preview Engine. 채널(`pgm`/`pvw`)별 drop-oldest. `pgm` 탭은 `OutputOwnership` 을 건드리지 않고 PGM 소유권 요청을 거부(`preview_cannot_change_pgm`). `pvw_video`/`pvw_audio` 만 독립 획득·해제 |
| `app/playback/playout_engine.py` | `PlayoutEngine` | `output_controller=`/`set_output_controller()`, `_output_start`/`_output_stop`, `confirm_output` 에서 `MediaPipeline.confirm_output()` **다음에** `OutputController.confirm_output()` 확인. 실패 시 미디어·SDI 출력·PGM 소유권 회수 + `PLAYOUT_OUTPUT_FAILED` |
| `app/application.py` | `BroadcastApplication` | `device_manager`·`output_controller`·`preview_manager` 조립, `set_output_controller()`, `status_snapshot()` 에 `phase5`·`output`·`preview` 추가(기존 `phase`·`phase3`·`phase4` 유지) |

### 단방향 제어·확인 흐름

```text
사용자 명령 → StateManager(유효성·세대·상태 검증)
    → PlayoutEngine executor
        → OutputOwnership.acquire(pgm_video/pgm_audio, owner="playout")
        → MediaPipeline.begin(item) / resume()
        → OutputController.start_pgm(item_id, generation, request_id, owner)
              └ OutputOwnership PGM 소유자 1:1 확인 → DeviceManager 배정 → DeckLinkAdapter.start
    → confirm_output
        1) legacy 어댑터 confirm_on_air
        2) OutputOwnership PGM 소유자 확인
        3) MediaPipeline.confirm_output()
        4) OutputController.confirm_output()   ← 소유권 1:1 유지 + SDI 어댑터 생존
    → 모두 통과한 경우에만 ON_AIR
```

- 어느 단계든 실패하면 `ON_AIR` 로 전이하지 않고, 미디어 세션·SDI 출력·PGM 소유권을 회수한다(fail-closed).
- `STOP` 은 `_output_stop` → `_media_stop` → PGM 소유권 해제 순으로 진행하고, `confirm_output(mode="stop_complete")` 이 `OutputController.confirm_stopped()` 까지 확인해야 `IDLE` 로 완성된다.
- `PAUSE`/`HOLD` 중 PGM SDI 출력은 유지되며(정지 화면), 미디어 확인(`media_not_playing`)이 `ON_AIR` 재전이를 막는다.
- 항목 끝 전환(`loop_same`·`auto_next`)도 `MediaPipeline.begin()` 뒤 `OutputController.start_pgm()` 을 거친다(같은 소유자면 `already_started`).
- `OutputController.recover()` 는 연결된 소유권이 그대로일 때만 같은 장치로 재시작하며, 소유권이 사라졌으면 `output_pgm_ownership_missing` 으로 거부한다(다른 엔진 상태·소유권을 바꾸지 않는다).

### `GET /api/os/status` Phase 5 필드 (읽기 전용)

- `phase5`: `"phase5-output"` (기존 `phase:"phase2-core"`, `phase3`, `phase4` 유지)
- `output`: `SDIController.snapshot()` + `attached`(엔진 관문 연결 여부) + `phase`
  - `active`, `pgm`(`consumer_id`, `device`, `item_id`, `generation`, `request_id`, `adapter_alive`, `paired`), `pvw`(`mode`: `sdi`/`screen_preview`, `device`), `pairing`, `adapter`, `passthrough`, `devices`, `hardware_required`, `hardware_verified`, `hardware_note`, `counters`, `last_confirm`, `last_recovery`, `clock`
- `preview`: `PreviewManager.snapshot()` — `pgm_untouched: true`, `blocking: false`, `drop_oldest: true`, 채널별 큐(`size`/`maxsize`/`counters`), `ownership_linked`, `counters`, `clock`
- `playout.phase5`: `"phase5-output"`, `playout.output`: 엔진에 연결된 컨트롤러 스냅샷(또는 `null`)
- 기본 서버 조립에서는 `output.attached=false`, `hardware_required=true`, `hardware_verified=false` 로 읽기 전용 노출만 한다(기존 동작 100% 보존).

### Phase 5 시험

- `tests/unit/output/test_phase5_device_manager.py` — 장치 없음 fail-closed, Duo 2 4포트, UltraStudio 4K Mini 풀듀플렉스, 입력/출력 전용, 충돌·방향 검증, 프로브 예외 격리, GPU·오디오 프로브
- `tests/unit/output/test_phase5_decklink_adapter.py` — Null/실어댑터/시뮬레이션, 시작·송출·확인·정지·복구, runner/쓰기 예외 격리, Passthrough
- `tests/unit/output/test_phase5_sdi_controller.py` — PGM 소유권 1:1, 소유자 불일치 차단, 어댑터 사망 복구, PVW 독립(화면 PVW·SDI PVW), HARDWARE_REQUIRED fail-closed
- `tests/unit/output/test_phase5_preview_engine.py` — drop-oldest 비차단, 렌더 예외 격리, PGM 불침범·PVW 독립, 대량 미리보기 부하에서 생산자 무영향
- `tests/integration/test_phase5_output_controller.py` — MediaPipeline → OutputController 확인 순서, 전체 PLAY/PAUSE/재개/STOP, HARDWARE_REQUIRED·확인 실패 시 ON_AIR 차단·회수, legacy 경로, 기본 조립 호환, `/api/os/status` `phase5` 읽기 전용 노출
- `tests/hardware/README.md` + `test_phase5_hardware_required.py` — HARDWARE_REQUIRED 수동 체크리스트(H5-01~H5-10), `pytest -m hardware`·`PLAYRECODER_HARDWARE_TESTS=1` 일 때만 실행, 기본 skip

### Phase 5 HARDWARE_REQUIRED (자동 시험 아님)

- DeckLink Duo 2 · UltraStudio 4K Mini 실제 SDI PGM/PVW 출력·오디오 싱크·패스스루
- OutputOwnership 소유자 1명과 실제 SDI 출력 싱크 1:1 일치(실장비에서 확인)
- SDI 케이블·장치 분리 시 `confirm_output` 차단과 같은 소유자·장치 복구
- 미리보기 다중 연결·저속 클라이언트에서 PGM 프레임·지연 영향 0
- Windows 설치형 실기(설치·덮어 설치·제거·업데이트 안내) — `docs/WINDOWS_INSTALLER.md`

---

## 10. 하드웨어 미검증(HARDWARE_REQUIRED) 원칙

이 컨테이너 환경에는 실제 방송 장비가 없으므로 다음은 자동 테스트로 검증되지 않는다. 문서·보고에서 항상 **HARDWARE_REQUIRED** 로 분리한다.

Phase 3 의 Playout 모듈·라우팅 시험, Phase 4 의 미디어 파이프라인 시험, Phase 5 의 Output Controller·Preview Engine 시험은 소프트웨어 논리만 검증한다. 실제 SDI 신호·DeckLink 포트 전환·오디오 싱크·FFmpeg 출력 프레임 확인·실시간 10분 립싱크·장치 분리/복구는 아래 HARDWARE_REQUIRED 에 포함된다.

- Blackmagic DeckLink Duo 2 실보드 포트 배정·입출력(PGM/PVW 출력, 녹화 입력, 패스스루)
- Blackmagic UltraStudio 4K Mini / Mini Recorder·Monitor (macOS)
- SDI 신호 실제 출력 프레임·오디오 싱크·장치 분리/복구
- HyperDeck 1 TCP 9993 제어 지연, HyperDeck 2·소니 XDCAM FTP 가져오기/백업
- Windows / macOS 실기에서의 GPU 가속(NVENC/QSV/VideoToolbox)·자동 업데이트·앱 아이콘
- 2시간 송출·10분 립싱크의 실장비 기준 성능(소프트웨어 로직 시험과 별개)

---

## 11. v2.4.2 #20 — server.py 분리 (실행 진입점 + 공유 상태 + 파사드)

v2.4.1 까지 `server.py` 한 파일(13,729줄)에 실행 진입점·공유 상태·실제 동작이 모두 있었다.
v2.4.2 #20 은 **동작을 바꾸지 않고** 실제 동작을 `app2/` 로 옮기고, `server.py` 에는 실행 좌표·
공유 상태·설정·main()·re-export 파사드만 남겼다.

| 파일 | 역할 | 줄 수 |
| --- | --- | --- |
| `server.py` | 실행 진입점 · 상수/경로 · 공유 싱글턴 · 설정·포트 배정 · Handler 골격(Origin·세션 검사) · 데스크톱/브라우저 · main() · app2 re-export | **2,329** (13,729 → 2,329) |
| `app2/runtime.py` | FFmpeg/FFprobe 탐색·로그·probe·썸네일·폴더 탐색·DeckLink/NDI/GPU/디스크 탐지·장치 보고 | 1,182 |
| `app2/updater.py` | GitHub 릴리즈 확인·자산 선택·zip/설치형 교체·재시작 스크립트 | 1,294 |
| `app2/recorder.py` | Recorder(CH1·CH2)·FeedBroker·fMP4 펌프·MKV→MP4 리먹스 | 873 |
| `app2/program_bus.py` | ProgramBus(프레임 배포)·RawDecoder(ffmpeg 원본 프레임/오디오) | 462 |
| `app2/program_player.py` | ProgramPlayer — 타임라인·시계·A/B 디코더·2×2 상태 머신 | 1,971 |
| `app2/program_out.py` | ProgramOut(PGM SDI)·ProgramFeed(브라우저)·MonitorOut·PassthroughOut·ProgramOutputs | 1,829 |
| `app2/output_control.py` | BroadcastCommandGate·broadcast_state·PGM/PVW/모니터/패스스루 시작·정지·스탠바이·TAKE | 380 |
| `app2/streamdeck.py` | Stream Deck 명령 큐·토큰·info/poll/command | 140 |
| `app2/streaming.py` | StreamManager(유튜브 RTMP)·스트림 키 보관·구글 OAuth | 317 |
| `app2/hyperdeck.py` | HyperDeck(TCP 9993)·HyperDeckManager·FTP 가져오기/보내기 | 830 |
| `app2/xdcam.py` | XdcamManager — 목록·가져오기·디스크별 백업·보내기 | 409 |
| `app2/transfer.py` | Uploader(rclone 드라이브) · Outputter | 197 |
| `app2/clips.py` | E-VCR 클립 목록/매칭·Auto-News 연동·ClipsHandler(8780)·파일 위치 열기 | 412 |
| `app2/broadcast_bridge.py` | app/ Broadcast OS 브리지·실장비 잠금 연결·PlayoutEngine 어댑터·stop_all_media·종료 예약 | 654 |
| `app2/media_args.py` | FFmpeg 입력/인코더 인자·방송 표준·오디오/영상 헬퍼 | 503 |
| `app2/routes/*.py` (11개) | HTTP 라우트 위임 — 각 `handle_get`/`handle_post` | 1,066 (합계) |
| `app2/_server_ns.py` · `app2/__init__.py` | S 프록시·패키지 설명 | 75 |

합계: `server.py` 2,329 + `app2/` 12,636 = 14,965줄 (리팩터링 전 `server.py` 13,729 + 부가 모듈).

### 지켜야 할 규칙 (다음 사람이 고칠 때)

1. **`S` 프록시로만 server 전역에 접근한다.** `app2` 모듈은 `from app2._server_ns import S` 뒤
   `S.PROGRAM`·`S.load_settings()`·`S.FFMPEG` 처럼 **호출 시점에** 읽는다. 이름을 모듈 상단에서
   `from server import X` 로 붙잡으면 시험의 `monkeypatch.setattr(server, "X", …)` 와 런타임 갱신
   (`refresh_ffmpeg` 등)이 반영되지 않는다. 같은 모듈 안에서 함께 옮긴 이름도 `S.` 로 읽는다
   (예: `app2/broadcast_bridge.stop_all_media` → `S.stop_all_media()`), 그래야 server 쪽 교체가 산다.
2. **module 수준 전역 대입은 `S.X = …`.** 옮긴 코드가 상태(캐시·FFMPEG 등)를 바꿀 때는
   `global X; X = …` 대신 `S.X = …` 를 쓴다. `server.X` 가 단일 원천이다.
3. **`server.py` 는 공개 이름을 그대로 re-export 한다.** 옮긴 이름을 새로 추가/이름 변경하면
   `server.py` 의 `from app2.… import (…)` 도 같이 고친다(tests 의 `server.X` 참조가 여기에 기댄다).
4. **라우트는 `app2/routes/` 의 담당 모듈에만 추가한다.** `Handler.do_GET/do_POST` 는 Origin·세션
   검사 뒤 `dispatch_get/dispatch_post` 로 넘기고, 아무 모듈도 처리하지 않으면 404 JSON 이다.
   경로가 겹치는 조건(예: `/api/program/preview` ↔ `/api/program/preview/info`)은 같은 모듈 안에서
   더 구체적인 경로를 먼저 검사한다.
5. **번들 포함**: `Play-Recoder-windows.spec`·`Play-Recoder-mac.spec` 이 `collect_submodules("app2")` 로
   app2 전체를 hiddenimports 에 넣는다(시험 `test_v242_specs_bundle_app2_package`). 새 하위 패키지를
   만들면 이 시험이 잡아 준다.
6. **`app/` 과 `app2/` 는 역할이 다르다.** `app/` = Broadcast OS 관찰·시험 전용(실송출 경로 아님,
   `/api/os/status` 스냅샷·단위 시험). `app2/` = 실제 송출·녹화·재생·업데이트·라우트 경로.
