# Broadcast OS State Machine — 상태·전이·명령 파이프라인

> 구현: `app/core/state_manager.py` (`State`, `StateManager`, `Command`)
> 시험: `tests/unit/core/test_state_manager.py`
> 관련: `docs/ARCHITECTURE.md` (7단계 단방향 제어 흐름·§7 Phase 3), `docs/OUTPUT_POLICY.md`
> Phase 3 연결: `app/playback/playout_engine.py` (`PlayoutEngine`), `app/core/scheduler.py` (`Scheduler`), `server.py` (`_program_command`)

---

## 1. 핵심 불변 원칙 — 7단계 단방향 제어 흐름

UI·API 는 Playout Engine·Audio/Video Pipeline·Output Controller·SDI 를 **직접 호출하지 않는다**. 모든 명령은 반드시 아래의 단방향 흐름으로 내려가며, **State Manager 의 명령 유효성 확인**을 통과해야 한다.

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

- 위 흐름은 `app/core/state_manager.py` 모듈 docstring 에도 핵심 불변 원칙으로 명시되어 있다.
- State Manager 는 하위 엔진을 직접 실행하지 않고, `executor` 콜백(= Playout Engine 이하로 넘기는 경계)에만 명령을 넘긴다. 하위 엔진은 State Manager 를 거치지 않고 상태를 바꾸지 않는다.
- **버튼 클릭(요청)만으로 `ON_AIR` 로 바뀌지 않는다.** 실제 출력 확인 콜백(`confirm_output`)이 통과한 경우에만 `ON_AIR` 로 전이한다.

---

## 2. 상태 8종

| 상태 | Enum | 설명 |
| --- | --- | --- |
| 대기 | `IDLE` | 아무 방송 작업이 없는 기본 상태 |
| 미디어 준비 | `PREPARING` | 항목을 불러오고 디코더·버퍼를 준비하는 중 |
| 미리보기 준비 완료 | `PREVIEW_READY` | 다음 항목이 PVW 에 첫 화면(스틸)으로 대기 중 |
| 실제 송출 | `ON_AIR` | PGM 출력이 실제로 확인된 송출 상태 |
| 일시정지 | `PAUSED` | 송출 중 일시정지 |
| 다음 콘텐츠 대기 | `HOLD` | 항목 종료 후 다음 항목의 첫 화면 대기(자동 진행 멈춤) |
| 정지 처리 중 | `STOPPING` | 정지 명령을 받아 오디오·영상 출력 정리를 확인하는 중 |
| 오류 | `ERROR` | 장치·엔진·실행 오류 |

---

## 3. 상태 전이 규칙

`ALLOWED_TRANSITIONS` 표에 없는 전이는 거부된다. **동일 상태 유지는 전이로 보지 않는다**(`can_transition(current, same)` 은 True 이지만 `transition_count` 는 늘지 않는다).

| 현재 상태 | 전이 가능한 상태 |
| --- | --- |
| `IDLE` | `PREPARING`, `ERROR` |
| `PREPARING` | `PREVIEW_READY`, `IDLE`, `STOPPING`, `ERROR` |
| `PREVIEW_READY` | `PREPARING`, `ON_AIR`, `IDLE`, `STOPPING`, `ERROR` |
| `ON_AIR` | `PAUSED`, `HOLD`, `PREVIEW_READY`, `STOPPING`, `ERROR` |
| `PAUSED` | `ON_AIR`, `STOPPING`, `ERROR` |
| `HOLD` | `PREVIEW_READY`, `ON_AIR`, `STOPPING`, `IDLE`, `ERROR` |
| `STOPPING` | `IDLE`, `ERROR` |
| `ERROR` | `IDLE`, `PREPARING` |

### 대표 흐름

- 일반 재생: `IDLE` → (`LOAD`) `PREPARING` → (`READY`) `PREVIEW_READY` → (`TAKE`, 출력 확인) `ON_AIR`
- 송출 중 전환: `ON_AIR` → (다음 항목 TAKE, 같은 상태 유지·출력 확인) `ON_AIR`
- 일시정지·재개: `ON_AIR` → (`PAUSE`) `PAUSED` → (`RESUME`, 출력 확인) `ON_AIR`
- 대기: `ON_AIR` → (`HOLD`) `HOLD` → (`TAKE`, 출력 확인) `ON_AIR`
- 정지: (어디서든) `STOPPING` → (출력 정리 확인 `confirm_output`) `IDLE`
- 오류: → `ERROR` → (`RESET`) `IDLE`

> **금지 예**: `IDLE` 에서 곧바로 `TAKE`(→ `ON_AIR`) 는 상태 표에 없어 거부된다. `PREVIEW_READY` 없이 `ON_AIR` 로 점프할 수 없다. `STOPPING` 은 확인 없이 `IDLE` 로 넘어가지 않는다.

---

## 4. 명령 → 목표 상태와 상태별 허용 명령

### 명령 매핑 (`COMMAND_TARGETS`)

| 명령 | 목표 상태 | 비고 |
| --- | --- | --- |
| `LOAD`, `PREPARE` | `PREPARING` | 항목 불러오기·준비 |
| `READY`, `PVW_READY`, `PVW`, `CUE` | `PREVIEW_READY` | PVW 첫 화면 준비 완료 |
| `TAKE`, `PLAY`, `RESUME` | `ON_AIR` | **출력 확인 필수** |
| `PAUSE` | `PAUSED` | |
| `HOLD` | `HOLD` | 다음 콘텐츠 대기 |
| `STOP` | `STOPPING` → (`confirm_output` 통과 시) `IDLE` | 정지 완료에 출력 정리 확인 필수 |
| `RESET` | `IDLE` | 오류·대기 복귀 |
| `ERROR`, `FAULT` | `ERROR` | 오류 상태 |

### 상태가 바뀌지 않아도 허용하는 명령 (`SAME_STATE_COMMANDS`)

| 상태 | 허용 명령 |
| --- | --- |
| `IDLE` | `RESET` |
| `PREPARING` | `LOAD`, `PREPARE` |
| `PREVIEW_READY` | `READY`, `PVW_READY`, `PVW`, `CUE` |
| `ON_AIR` | `TAKE`, `PLAY`, `RESUME` (송출 중 다음 항목 전환·재확인 — 출력 확인 필수) |
| `HOLD` | `HOLD` |
| `STOPPING` | `STOP` (정지 완료 확인 재시도) |
| `ERROR` | `ERROR`, `FAULT` |

`StateManager.allowed_commands(state)` 로 상태별 허용 명령 목록을 조회할 수 있다(전이 표 + 같은 상태 명령 표에서 계산).

---

## 5. 명령 페이로드와 8단계 처리 파이프라인

### 명령 페이로드

```json
{
  "command": "TAKE",
  "source": "playlist",
  "item_id": "clip_001",
  "request_id": "unique-request-id",
  "generation": 12
}
```

- `generation` 은 `epoch` 별칭으로도 받는다(`{"epoch": 12}`).
- `request_id` 가 없으면 State Manager 가 UUID 를 발급한다.
- 반환 결과 dict: `{ok, status, reason, request_id, generation, state, command, item_id, steps[]}`.
  `status` 값: `accepted`, `rejected`, `ignored_stale`, `ignored_duplicate`, `failed`.

### 8단계 파이프라인 (`PIPELINE_STEPS`)

| 단계 | 이름 | 하는 일 | 실패 시 |
| --- | --- | --- | --- |
| 1 | `receive` | 명령 페이로드 정규화, `request_id` 생성, `COMMAND_RECEIVED` 이벤트 | 잘못된 형식 → `invalid_command` |
| 2 | `validate_id_generation` | 명령 이름 확인, 중복 `request_id` 무시, 낡은 세대(`< generation`) 무시, 미래 세대 거부 | `unknown_command`, `ignored_duplicate`, `ignored_stale`, `generation_ahead` |
| 3 | `validate_state` | 상태 전이 표·상태별 허용 명령 검사 | `invalid_state_transition` |
| 4 | `check_resources` | `allowed_sources` 권한, `resource_check` 콜백 | `source_not_allowed`, `resource_denied` |
| 5 | `cleanup_existing` | 이전 작업 정리 콜백(재생 정지·버퍼 정리 등) | `cleanup_failed` → `ERROR` 전이 시도 |
| 6 | `execute_command` | 하위 엔진 실행 콜백(`executor`) | `execution_failed` → `ERROR` 전이 시도 |
| 7 | `confirm_output` | **실제 출력 확인**. `ON_AIR` 대상과 정지 완료(`STOPPING→IDLE`)에 필수 | `output_not_confirmed` / `stop_not_confirmed` — 상태 유지(또는 `STOPPING`) |
| 8 | `publish_event` | `STATE_CHANGED`·`COMMAND_COMPLETED` 등 이벤트 발행(단조 시각) | — |

> 세대 번호(`generation`)는 명령이 **접수된 직후**(4단계 통과 후) 1 증가한다. 거절·무시된 명령은 세대를 올리지 않는다.

### 세대 번호와 `request_id` 검증 규칙

1. **중복 `request_id`**: 이미 처리한 요청 ID 가 다시 오면 `status="ignored_duplicate"` 로 무시한다(실행하지 않음). 최근 1,024개를 기억한다.
2. **낡은 세대(stale)**: `generation < 현재 세대` 이면 `status="ignored_stale"`, `reason="stale_generation"` 으로 무시하고 실행 콜백을 부르지 않는다.
3. **현재 세대와 같은 값** 또는 `generation` 생략: 접수되어 세대가 +1 된다.
4. **미래 세대**(`generation > 현재 세대`): `generation_ahead` 로 거부한다.
5. **비동기 결과 폐기**: `StateManager.is_current(request_id, generation)` 가 `False` 면 이전 세대의 늦은 작업 결과이므로 버린다. (기존 `server.py` 의 `_epoch` 규칙을 중앙화한 것)

### `ON_AIR` 차단 규칙 (fail-closed)

- `target_state is ON_AIR` (`TAKE`·`PLAY`·`RESUME`, 송출 중 `TAKE` 포함) 이면 실행 콜백이 성공해도 **`confirm_output(context)` 이 참(True)을 돌려준 경우에만** `ON_AIR` 로 전이한다.
- `confirm_output` 이 `None`/미등록이거나 `False`·예외를 내면 전이는 차단되고 **이전 상태가 유지**된다. 결과는 `ok=False, status="failed", reason="output_not_confirmed"` 이며 `COMMAND_FAILED` 이벤트가 발행된다.
- `confirm_output` 이 받는 `context`: `command`, `command_name`, `source`, `item_id`, `request_id`, `generation`, `previous_state`, `target_state`, `mode`(정지 완료 확인 시 `"stop_complete"`).
- 확인 결과는 `bool`, `(bool, reason)`, `{"ok": bool, "reason": str}` 형식을 모두 받는다.

### 정지 완료 규칙

- `STOP` 명령은 먼저 `STOPPING` 으로 전이한다.
- 이어서 `confirm_output` 을 `target_state=IDLE, mode="stop_complete"` 로 호출해 **오디오·영상 출력 정리까지 확인**한다.
- 확인되지 않으면 상태는 `STOPPING` 에 남고 `ok=False, reason="stop_not_confirmed"`(또는 콜백이 준 사유)를 돌려준다.
- 확인되면 `STOPPING → IDLE` 로 완료된다.

---

## 6. 이벤트

모든 이벤트는 `EventBus` 를 통해 `{event, engine, state, item_id, timestamp}` 형식으로 발행되며 `timestamp` 는 `time.monotonic()` 단조 시계다(표시용 ISO 는 `iso_time` 별도 필드).

| 이벤트 | 발생 시점 | 주요 추가 필드 |
| --- | --- | --- |
| `COMMAND_RECEIVED` | 1단계 수신 | `request_id`, `generation`, `command`, `source` |
| `COMMAND_REJECTED` | 2~4단계 거부 | `reason`, `step` |
| `COMMAND_IGNORED` | 중복·낡은 세대 무시 | `reason` (`duplicate_request_id`, `stale_generation`) |
| `COMMAND_FAILED` | 5~7단계 실패 | `reason`, `step` |
| `STATE_CHANGED` | 상태 전이 | `previous_state`, `command`, `request_id`, `generation` |
| `COMMAND_COMPLETED` | 8단계 완료 | `command`, `source`, `request_id`, `generation` |

---

## 7. 스냅샷 (`StateManager.snapshot()` / `GET /api/os/status` 의 `state`)

```json
{
  "state": "PREVIEW_READY",
  "previous_state": "PREPARING",
  "generation": 2,
  "epoch": 2,
  "active_request_id": "r2",
  "item_id": "clip_001",
  "last_error": "",
  "updated_at": 123456.789,
  "updated_iso": "2026-12-24T00:00:00.000+00:00",
  "transition_count": 2,
  "counters": {
    "accepted": 2, "rejected": 0, "ignored_stale": 0,
    "ignored_duplicate": 0, "failed": 0, "confirmed": 0
  },
  "last_result": { "ok": true, "status": "accepted", "steps": ["..."] },
  "history": [ { "from": "IDLE", "to": "PREPARING", "command": "LOAD", "timestamp": 123456.1 } ],
  "allowed_commands": ["LOAD", "PREPARE", "READY", "PVW_READY", "PVW", "CUE", "TAKE", "PLAY", "RESUME", "STOP", "RESET", "ERROR", "FAULT"]
}
```

- `updated_at`·`history[].timestamp` 는 단조 시계, `updated_iso` 는 표시용 월클락이다.
- 스레드 안전: 모든 상태 변경·조회는 `threading.RLock` 으로 보호된다.
- 외부 장치 오류는 `StateManager.fail(reason)` 로 `ERROR` 전이(허용된 경우)와 `COMMAND_FAILED` 이벤트를 남긴다.
- Phase 2 에서는 `server.py` 가 Core 를 읽기 전용으로만 조회했다.
- **Phase 3 부터** `server.py` 의 핵심 `/api/program/*` 명령이 `StateManager.submit()` 경로를 거친다(§8). `/api/os/status` 의 `state` 키·형식은 그대로 유지된다.

---

## 8. Phase 3 명령 라우팅·Playout 연결 지점

### `server.py` `/api/program/*` → Broadcast OS Core

| 기존 action | State 명령 | 목표 상태 | 비고 |
| --- | --- | --- | --- |
| `play` | `PLAY` | `ON_AIR` | 일시정지 중이면 `PAUSED → ON_AIR`(재개). 실제 출력 확인 필수 |
| `take` | `TAKE` | `ON_AIR` | `PREVIEW_READY` 또는 `ON_AIR` 유지(같은 상태 명령). 실제 출력 확인 필수 |
| `pause` | `PAUSE` | `PAUSED` | 실행 전 실제 재생 상태를 미리 확인 |
| `stop` | `STOP` | `STOPPING → IDLE` | 정지 완료 확인(`mode=stop_complete`) 필수 |
| (`resume`·`hold`) | `RESUME`·`HOLD` | `ON_AIR`·`HOLD` | PlayoutEngine/Scheduler 경로에서 사용 가능(기존 HTTP action 에는 없음) |

1. `Handler._program_post_locked` 는 기존처럼 `PROGRAM.<method>` 를 직접 부르지 않고 `_program_command(action, PROGRAM.<method>)` 를 부른다.
2. `PlayoutEngine.submit_command(command, legacy_call=...)` 는 먼저 `_reconcile_from_adapter()` 로 기존 `ProgramPlayer` 의 실제 `mode`/`pvw_ready` 를 읽어 StateManager 상태를 비침습 동기화한다(`source="playback_sync"`).
3. 상태표(`allowed_commands`·`ALLOWED_TRANSITIONS`)상 받을 수 없으면 기존 메서드를 그대로 실행하고 `PLAYOUT_LEGACY_FALLBACK` 이벤트만 남긴다(동작 100% 보존).
4. 받을 수 있으면 `StateManager.submit()` → `executor` 가 `legacy_call` 을 정확히 한 번 실행하고 `(ok, message)` 를 보관한다.
   - 성공 시 `ON_AIR` 명령은 `OutputOwnership.acquire(pgm_video/pgm_audio, consumer="playout")`, `STOP` 은 `release()` 로 PGM 소유권을 단일하게 관리한다.
5. `confirm_output` 은 `_ProgramPlayoutAdapter.confirm_on_air()`/`confirm_stopped()` 로 **실제 ProgramPlayer 상태**와 PGM 소유권을 확인한다. 확인이 통과한 경우에만 `ON_AIR`·정지 완료(`IDLE`)로 전이한다(fail-closed).
6. 응답의 `(ok, message)` 는 기존 `ProgramPlayer` 결과를 한 글자도 바꾸지 않는다. 기존 명령이 실패하면 결과를 그대로 돌려주고 StateManager 상태를 실제에 재정렬한다.

### Scheduler·뉴스 정책

- `Scheduler.tick()` 은 실행 시각이 된 예약을 `StateManager.is_current(generation=...)` 로 확인한 뒤에만 `StateManager.submit()` 으로 제출한다. 낡은 세대 예약은 `SCHEDULER_TASK_SKIPPED(reason=stale_generation)` 으로 폐기된다.
- 뉴스 큐시트는 별도 엔진이 아니라 `PlaylistManager(kind="news_cue")` 의 항목 정책(`hold`/`auto_next`/`loop`/`news_cue`)과 `TransitionManager` 판정으로 같은 `PlayoutEngine` 위에서 처리한다. `news_cue` 항목이 끝나면 `news_standby` — 다음 항목을 PVW 에만 큐잉하고 운영자 `TAKE` 를 기다린다.
- `StateManager`·`EventBus`·`OutputOwnership`·`Scheduler`·`PlayoutEngine` 은 같은 `EventBus` 를 공유한다(이벤트 `engine`: `core`/`playback`/`scheduler`).

### 다음 단계

Phase 4(오디오/영상 파이프라인 분리)에서는 `legacy_call` 어댑터였던 경계를 실제 디코더/출력 어댑터로 넓히고, 기존 오디오 샘플 누적 보정·립싱크 계산을 회귀 기준으로 고정한다.
