# Broadcast OS Output Policy — 출력 소유권 정책

> 구현: `app/core/output_ownership.py` (`OutputOwnership`, `OutputChannel`)
> 시험: `tests/unit/core/test_output_ownership.py`

---

## 1. 출력 소유권 구조

```text
              Output Ownership Controller
              (출력 권한의 단일 관리자)
       ┌──────────────┬──────────────┬─────────────────────┐
       │              │              │                     │
   PGM Video      PGM Audio      PVW (독립)        REC / STREAM
  활성 소유자 1개  활성 소유자 1개  미리보기 전용      별도 출력·입력 경로
   (pgm_video)    (pgm_audio)   pvw_video/pvw_audio  승인된 경로 소비자
```

- **PGM 비디오**(`pgm_video`)와 **PGM 오디오**(`pgm_audio`)는 각각 **활성 소유자 정확히 1명**만 가진다. 두 채널은 서로 독립적으로 관리된다(다른 소유자가 각각 소유 가능).
- **PVW**(`pvw_video`, `pvw_audio`)는 독립 모니터링 채널이다. PVW 의 획득·해제는 PGM 상태를 임의로 바꾸지 못한다.
- **REC / STREAM** 은 PGM 의 소유자가 아니다. 승인된 출력 경로를 가진 **소비자(consumer)** 로만 등록·검증된다.
- PGM 출력은 중앙 Output Controller(이 소유권 관리자)만 변경할 수 있다. 다른 재생 엔진이 임의로 PGM 에 접근하면 안 된다.

---

## 2. 불변 규칙

1. PGM 채널에는 **동시에 소유자 1명**만 활성화된다.
2. **기존 소유자가 아직 종료/해제되지 않았으면** 신규 소유자에게 PGM 권한을 주지 않는다(fail-closed, `existing_owner_not_released`).
3. **PVW 엔진(preview/pvw)은 PGM 채널을 요청할 수 없다**(`pvw_cannot_change_pgm`).
4. PVW 채널(`pvw_video`/`pvw_audio`) 획득·해제는 PGM 영상·오디오의 소유자·상태를 바꾸지 않는다.
5. PGM 영상 채널과 PGM 오디오 채널은 독립이다 — 한쪽 소유권 변경이 다른 쪽을 바꾸지 않는다.
6. **REC/STREAM 소비자는 PGM 소유자가 될 수 없다**(`consumer_not_owner`). 승인된 경로(`approved_path`)로만 검증된다.
7. 모든 전환·차단·해제는 EventBus 로 단조 시각(`time.monotonic()`)과 함께 이벤트가 발행된다.
8. 장치가 끊겨도 다른 엔진의 상태를 임의로 바꾸지 않는다.

---

## 3. 7단계 출력 전환 규칙 (`acquire`)

```text
① 신규 요청
    ↓
② 기존 소유자 확인
    ↓
③ 신규 준비 (prepare_output)
    ↓
④ 기존 소유자 종료/해제 확인   ← 아직 살아 있으면 여기서 차단
    ↓
⑤ 신규 소유권 할당
    ↓
⑥ 정상 확인 (confirm_output)
    ↓
⑦ 이벤트 발행
```

| 단계 | 기록 이름 | 내용 | 차단·실패 사유 |
| --- | --- | --- | --- |
| 1 | `request` | 요청 ID·채널·소비자 기록. PVW 가 PGM 요청 시 즉시 차단, REC/STREAM 소비자 소유 요청 차단 | `invalid_channel`, `consumer_required`, `pvw_cannot_change_pgm`, `consumer_not_owner` |
| 2 | `check_existing` | 현재 소유자 확인. 같은 소비자의 재요청은 `already_owner` 로 idempotent | — |
| 3 | `prepare_new` | `prepare_output(claim, context)` 콜백으로 신규 출력 준비 | `prepare_failed` |
| 4 | `confirm_old_released` | 기존 소유자 종료/해제 확인. `release_existing(old, context)` 콜백이 끝났음을 확인하거나(또는 콜백 안에서 `release()` 호출), 이미 `release()` 로 비워져 있어야 통과 | `existing_owner_not_released` |
| 5 | `assign` | 신규 소유권 할당(`pending_confirm`) | — |
| 6 | `confirm_output` | `confirm_output(claim, context)` 콜백으로 정상 확인. 실패 시 할당을 롤백 | `output_confirm_failed` |
| 7 | `publish_event` | `OUTPUT_OWNER_CHANGED` 발행 후 `active` 확정 | — |

### 4단계 상세 — 기존 소유자 미종료 차단

- `release_existing` 콜백이 **없으면** 기존 소유자를 직접 `ownership.release(channel, old_consumer_id)` 로 해제한 뒤에만 신규 소유권을 받을 수 있다. 해제되지 않은 기존 소유자는 그대로 유지되고 신규 요청은 차단된다.
- `release_existing` 콜백이 `True`(또는 `(True, ...)`, `{"ok": true}`)를 돌려주면 기존 소유자가 종료됐다고 확인한다. 콜백 안에서 `release()` 를 호출했든, 밖에서 확인해 줬든 동일하게 처리한다.
- 콜백이 `False`·`None`·예외이거나 기존 소유자가 여전히 활성이면 `OUTPUT_TRANSITION_BLOCKED` 이벤트를 내고, **기존 소유자는 그대로**, 신규 소유권은 부여되지 않는다.

### 6단계 상세 — 정상 확인

- `confirm_output` 콜백이 `False`/예외를 내면 소유권 할당을 롤백(해당 채널 소유자 없음)하고 `OUTPUT_CONFIRM_FAILED` 이벤트를 발행한다.
- 콜백이 없으면 할당 자체를 정상으로 본다(소유권은 논리 자원이므로).

### `release(channel, consumer_id)`

- 현재 소유자만 자기 채널을 해제할 수 있다. 소유자가 아니면 `not_owner`, 이미 비었으면 `already_free`.
- 해제 시 `OUTPUT_RELEASED` 이벤트 발행, `released` 이력에 남긴다.

---

## 4. REC / STREAM 승인 경로 소비자

REC(녹화)와 STREAM(송출)은 PGM 을 소유하지 않고, **승인된 경로**를 통해서만 PGM 복제(탭) 또는 자체 입력·출력을 쓴다.

| 종류 (`kind`) | 승인된 경로 (`approved_path`) | 설명 |
| --- | --- | --- |
| `recording` | `record_input` | 별도 SDI/NDI 입력으로 녹화 |
| `recording` | `pgm_video` | PGM 영상 복제(탭) |
| `recording` | `pgm_audio` | PGM 오디오 복제(탭) |
| `streaming` | `stream_output` | 별도 RTMP 송출 출력 |
| `streaming` | `pgm_video` | PGM 영상 복제(탭) |
| `streaming` | `pgm_audio` | PGM 오디오 복제(탭) |

- `register_consumer(consumer_id, kind, approved_path, engine="")`: 종류가 `recording`/`streaming` 이 아니면 `invalid_consumer_kind`, 표에 없는 경로면 `unapproved_output_path`. 같은 ID 에 다른 종류·경로로 재등록하면 `consumer_conflict`. 같은 내용 재등록은 idempotent.
- `validate_consumer(consumer_id, channel)` / `can_consume(consumer_id, channel)`: 등록된 소비자인지, 해당 채널을 소비할 승인 경로인지 검증한다. `pgm_video` 채널은 `approved_path="pgm_video"` 인 소비자만, `pgm_audio` 채널은 `pgm_audio` 인 소비자만 통과한다.
- 소비자는 **소유자가 아니다** — `acquire()` 로 PGM 을 요청하면 `consumer_not_owner` 로 차단된다.

---

## 5. 이벤트

| 이벤트 | 발생 시점 | 주요 필드 |
| --- | --- | --- |
| `OUTPUT_OWNER_CHANGED` | 7단계 완료 | `channel`, `consumer_id`, `engine`, `item_id`, `request_id`, `generation`, `previous_owner`, `owner`, `timestamp` |
| `OUTPUT_TRANSITION_BLOCKED` | 1·3·4단계 차단 | `channel`, `consumer_id`, `reason`, `engine`, `item_id`, `timestamp` |
| `OUTPUT_CONFIRM_FAILED` | 6단계 확인 실패 | `channel`, `consumer_id`, `reason` |
| `OUTPUT_RELEASED` | `release()` 또는 교체 해제 | `channel`, `consumer_id`, `reason` |
| `CONSUMER_REGISTERED` | REC/STREAM 소비자 등록 | `consumer_id`, `kind`, `approved_path` |

이벤트 페이로드의 `timestamp` 는 `time.monotonic()` 단조 시계이며, 표시용 월클락은 `iso_time` 별도 필드다.

---

## 6. 스냅샷 (`OutputOwnership.snapshot()`)

```json
{
  "owners": {
    "pgm_video": {"channel": "pgm_video", "consumer_id": "playout", "engine": "playout", "item_id": "clip_001", "state": "active"},
    "pgm_audio": null,
    "pvw_video": {"channel": "pvw_video", "consumer_id": "preview", "engine": "preview_engine", "state": "active"},
    "pvw_audio": null
  },
  "pgm_video": { "...": "현재 PGM 영상 소유자 또는 null" },
  "pgm_audio": null,
  "pvw_video": { "...": "PVW 영상 소유자" },
  "pvw_audio": null,
  "consumers": {
    "rec_ch1": {"consumer_id": "rec_ch1", "kind": "recording", "approved_path": "record_input", "engine": "recording"}
  },
  "released": [],
  "recent_transitions": [
    {"id": 1, "channel": "pgm_video", "consumer_id": "playout", "ok": true, "reason": "acquired",
     "steps": ["request", "check_existing", "prepare_new", "confirm_old_released", "assign", "confirm_output", "publish_event"]}
  ]
}
```

`GET /api/os/status` 의 `ownership` 필드에서 이 스냅샷을 읽기 전용으로 조회할 수 있다.

---

## 7. Phase 2 범위와 한계

- Phase 2 의 `OutputOwnership` 은 **논리 소유권 관리자**다. 실제 DeckLink SDI 출력 프로세스(`ProgramOut`)를 아직 이 관리자 밑으로 옮기지 않았다 — 기존 `server.py` 의 출력 흐름은 그대로 동작하며, Phase 5 에서 `app/output/*` 어댑터와 함께 연결한다.
- 따라서 실제 SDI 신호의 전환·무블랙 TAKE·오디오 동기·장치 분리/복구는 이 단계에서 **HARDWARE_REQUIRED** 로 남는다(DeckLink Duo 2, UltraStudio 4K Mini, HyperDeck TCP 9993, XDCAM FTP, Windows/macOS 실기).
- 현재 `server.py` 의 `GET /api/os/status` 는 소유권 스냅샷을 읽기만 하며, 기존 프로그램 명령(`/api/program/*`)을 OutputOwnership 에 강제로 연결하지 않는다(기존 동작 100% 보존).

---

## 8. Phase 4 미디어 파이프라인 출력 소유권·확인 규칙

Phase 4 에서는 영상·오디오 파이프라인(`app/media/video_pipeline.py`, `app/media/audio_pipeline.py`)도 각자 소유자 1명을 관리한다. OutputOwnership 의 논리 소유권과 미디어 파이프라인의 실제 송출 권한을 **이중으로** 확인해 중복 송출을 구조적으로 막는다.

### 단일 소유권 규칙

1. `AudioPipeline.prepare(owner)` / `VideoPipeline.prepare(owner)` 는 **한 번에 소유자 1명**만 허용한다. 다른 소유자가 살아 있으면 `audio_owner_conflict` / `video_owner_conflict` 로 거부한다(fail-closed).
2. 소유자가 아닌 주체의 `publish_frame` / `publish` 는 `not_audio_owner` / `not_video_owner` 로 차단된다. `stop(owner)` 도 현재 소유자만 호출할 수 있다.
3. `MediaPipeline.confirm_output()` 은 영상·오디오 소유자가 **모두 존재하고 같은 소유자**인지 확인한다(`media_ownership_missing`, `media_owner_mismatch`).
4. PlayoutEngine 은 `MediaPipeline.begin()` 전에 `OutputOwnership` 의 `pgm_video`·`pgm_audio` 를 `playout` 소유자로 획득한다. PVW·preview 등 다른 엔진은 PGM 소유권을 요청할 수 없다(`pvw_cannot_change_pgm`, 기존 규칙 그대로).
5. 소유권은 `MediaPipeline` 안에서 `AudioPipeline.owner` / `VideoPipeline.owner`, 밖에서 `OutputOwnership.owners()` 로 읽기 전용 조회된다(`GET /api/os/status` 의 `media.audio.owner`, `media.video.owner`, `ownership.owners`).

### 오디오 중복 송출 0건·샘플 누적 보정

- 같은 프레임 번호의 오디오 재송출은 `duplicate_frame`, 지난 프레임 번호는 `out_of_order_frame` 으로 차단한다. 성공한 `frames` 수와 실제 송출 프레임 수가 일치한다.
- 프레임당 샘플 수는 `AudioSampleClock` 이 `round((frame_idx+1) × 48000 × 1001 / 30000) − 이전 누적` 으로 계산한다(1601·1602 샘플 교대, 누적 오차 ±0.5샘플). 출력 바이트는 항상 `샘플 수 × 4`(스테레오 s16le)와 정확히 같다. 짧으면 무음 패딩, 길면 절단하며 각각 카운터(`short_padded`, `trimmed`)로 남긴다.
- `LipsyncTracker` 는 `time.monotonic()` 시각과 누적 샘플 수만으로 프레임별 영상·오디오 타임스탬프, `offset_ms`, `drift_samples` 를 기록한다(월클락 사용 금지).

### `confirm_output` 단계에서의 출력 확인

```text
PLAY / TAKE / RESUME
  StateManager(상태·세대 검증)
    → PlayoutEngine executor
        → OutputOwnership.acquire(pgm_video/pgm_audio, owner="playout")
        → MediaPipeline.begin(item) (또는 resume())
             디코더 준비·시작, 영상·오디오 파이프라인 prepare(owner)
    → confirm_output
        ├ 기존 어댑터(ProgramPlayer) confirm_on_air
        ├ OutputOwnership PGM 소유자 확인
        └ MediaPipeline.confirm_output()
             state==playing · 디코더 생존 · 영상/오디오 소유자 1명 일치 · hardware_required 아님
    → 모두 통과한 경우에만 ON_AIR
```

- 어느 하나라도 실패하면 `ON_AIR` 로 전이하지 않는다(상태 유지). 미디어 측 실패(`media_decoder_not_alive`, `media_hardware_required`, `media_error` 등) 시 미디어 세션을 정지하고 획득했던 PGM 영상·오디오 소유권을 회수하며 `PLAYOUT_MEDIA_FAILED` 이벤트를 낸다.
- `STOP` 은 executor 에서 `MediaPipeline.stop(owner)` 로 영상·오디오 소유권을 해제하고, `confirm_output(mode="stop_complete")` 이 기존 어댑터의 `confirm_stopped`, `OutputOwnership` 해제, `MediaPipeline.confirm_stopped()` 를 모두 확인해야 `IDLE` 로 완성된다.
- `PAUSE`/`HOLD` 중에는 `confirm_output()` 이 `media_not_playing` 으로 실패한다. `PLAY`(재개)·`RESUME` 은 `MediaPipeline.resume()` 으로 이어가며 새 디코더를 만들지 않는다.

### 기존 서버 동작 보존

- 기본 서버 조립(`BroadcastApplication()` + `_ProgramPlayoutAdapter`)에서는 `MediaPipeline` 이 `media.attached=false` 인 **상태 노출용**으로만 존재하며 Phase 3 경로와 동일하게 동작한다.
- `server.py` 의 `_program_media_status()` 는 `PROGRAM`·FFmpeg 상태를 읽기 전용으로 요약해 `media.legacy` 에만 싣는다. 기존 `/api/program/*`·`ProgramOut`·DeckLink 출력 흐름은 바꾸지 않는다.

### Phase 4 HARDWARE_REQUIRED

- 실제 SDI 출력(PGM/PVW)·오디오 싱크와 파이프라인 소유권이 1:1로 맞는지 실장비에서 확인해야 한다(DeckLink Duo 2, UltraStudio 4K Mini).
- 실제 FFmpeg 디코더 프로세스의 A/B 슬롯 TAKE 무블랙·10분 실시간 립싱크·2시간 송출 내구성은 자동 시험의 수치 시뮬레이션과 별개로 판정한다.

---

## 9. Phase 5 Output Controller — SDI 출력 소유권 1:1 연결 (2026-12-24 로컬 완료)

Phase 5 에서는 SDI 로 나가는 유일한 통제자를 `app/output/sdi_controller.py` 의
`SDIController`(`OutputController` 별칭)로 모았다. 기존 `ProgramOut`/`PassthroughOut`
코드는 그대로 보존하며, 기본 조립에서는 읽기 전용 상태 노출(`output.attached=false`)만 한다.

### 1:1 연결 규칙

1. `SDIController.start_pgm()` 은 `OutputOwnership` 의 `pgm_video`·`pgm_audio` 소유자가 **정확히 1명**이고 `state="active"` 인지 확인한다. 없으면 `pgm_ownership_missing`, 둘이 다르거나 요청 소유자와 다르면 `pgm_owner_mismatch` 로 거부한다(fail-closed).
2. 통과하면 `DeviceManager` 배정 장치(또는 시뮬레이션 장치)로 `DeckLinkAdapter.start("pgm_out", …)` 를 호출하고, 컨트롤러의 활성 PGM 싱크 1개를 소유자와 묶는다. 이미 다른 소유자의 싱크가 있으면 `existing_owner_not_released` 로 차단한다.
3. `SDIController.confirm_output()` 은 (a) 소유권이 그대로 1명·활성인지, (b) `DeckLinkAdapter.confirm_output("pgm_out")` 이 살아 있는지 확인한다. 소유권이 바뀌면 `output_pgm_owner_mismatch`, 어댑터가 죽었으면 `output_not_alive` 등으로 실패한다.
4. `StateManager` → `PlayoutEngine` 의 `confirm_output` 단계는 `MediaPipeline.confirm_output()` **다음에** `OutputController.confirm_output()` 을 확인한다(단방향). 어느 하나라도 실패하면 `ON_AIR` 로 전이하지 않고 미디어 세션·SDI 출력·PGM 소유권을 회수한다(`PLAYOUT_OUTPUT_FAILED`).
5. `stop_pgm()` 은 현재 소유자만 호출할 수 있고, `confirm_stopped()` 가 컨트롤러 비활성 + 어댑터 정지를 확인해야 `IDLE` 로 완성된다.
6. `OutputController.recover()` 는 연결된 소유권이 그대로일 때만 같은 소유자·같은 장치로 재시작한다. 소유권이 사라졌으면 `output_pgm_ownership_missing` 으로 거부하며 소유권을 임의로 다시 잡지 않는다(불변 규칙 8 — 장치가 끊겨도 다른 엔진 상태를 바꾸지 않는다).

### PVW · Preview Engine 격리

- `SDIController.start_pvw()` 는 `OutputOwnership` 의 `pvw_video`/`pvw_audio` 만 획득·해제하며 `pgm_video`/`pgm_audio` 를 절대 건드리지 않는다. 물리 `pvw_out` 장치가 없거나 어댑터가 없으면 `mode="screen_preview"`(화면 PVW)로 동작하고, `mode="sdi"` 를 명시했는데 장치가 없으면 `HARDWARE_REQUIRED` 로 거부한다.
- `app/preview/PreviewManager` 는 `pgm`/`pvw` 채널별 `FrameQueue`(drop-oldest, 비차단 `put`)를 사용한다. `pgm` 은 PGM 화면을 복사해 보여 주는 탭이며 소유권을 건드리지 않고, PGM 소유권 요청은 `preview_cannot_change_pgm` 으로 거부한다. 느린 소비자·렌더 예외는 미리보기 프레임만 버리거나 오류 카운터로 남기며 PGM 에 전파되지 않는다.

### 장치 배정 · fail-closed

- `DeviceManager`: DeckLink Duo 2 4포트는 기본 1=`pgm_out`·2=`rec_in`·3=`passthrough_out`·4=`none`. UltraStudio 4K Mini(1포트 풀듀플렉스)는 `pgm_out`·`rec_in` 을 같은 장치로 자동 배정하고 `screen_pvw=true`. 입·출력 방향 미지원·Duo 2 포트 한 장치 입출력 동시 사용(`duplex_conflict`)·없는 장치를 차단한다.
- 프로브·장치가 없으면 `available=false`, `hardware_required=true`, `require_hardware()`/`start_pgm()` 은 `HARDWARE_REQUIRED` 로 거부한다. `NullDeckLinkAdapter` 는 항상 `HARDWARE_REQUIRED`, `SimulatedDeckLinkAdapter` 는 시험용이며 `hardware_verified=false` 로 표시한다(실장비 검증 아님).
- `Passthrough` 는 입력 SDI → 출력 SDI 패스스루 어댑터 인터페이스로 PGM 소유권과 분리된다. runner 가 없으면 `HARDWARE_REQUIRED`.

### 출력 이벤트

| 이벤트 | 발생 시점 | 주요 필드 |
| --- | --- | --- |
| `OUTPUT_SDI_STARTED` | PGM SDI 시작 | `owner`, `consumer_id`, `device`, `item_id`, `generation`, `request_id` |
| `OUTPUT_SDI_STOPPED` | PGM SDI 정지 | `owner`, `device`, `item_id`, `reason` |
| `OUTPUT_SDI_RECOVERY` | 어댑터 복구 성공 | `owner`, `device`, `trigger` |
| `OUTPUT_SDI_FAILED` | 시작·복구 실패 | `owner`, `reason`, `trigger` |
| `PLAYOUT_OUTPUT_FAILED` | PlayoutEngine 관문에서 출력 시작·확인 실패 | `command`, `reason`, `item_id` |

모든 이벤트 `timestamp` 는 `time.monotonic()` 단조 시계이며, `engine="output"`(컨트롤러) 또는 `"playback"`(엔진)로 발행된다.

### `GET /api/os/status` Phase 5 읽기 전용 필드

- `phase5`: `"phase5-output"` (기존 `phase`/`phase3`/`phase4` 유지)
- `output`: `active`, `pgm`(소유자·장치·`adapter_alive`·`paired`), `pvw`, `pairing`, `adapter`, `passthrough`, `devices`, `hardware_required`, `hardware_verified`, `counters`, `last_confirm`, `last_recovery`, `attached`
- `preview`: `pgm_untouched`, `blocking:false`, `drop_oldest:true`, 채널별 큐(`size`/`maxsize`/`counters`), `ownership_linked`, `pvw_paired`
- `playout.phase5`, `playout.output`

### Phase 5 HARDWARE_REQUIRED

- DeckLink Duo 2 · UltraStudio 4K Mini 실제 SDI PGM/PVW 출력·오디오 싱크·패스스루와 소유권 1:1 일치
- SDI 케이블·장치 분리 시 `confirm_output` 차단·같은 소유자 복구
- 미리보기 다중 연결·저속 클라이언트에서 PGM 프레임·지연 영향 0
- 실장비 체크리스트: `tests/hardware/README.md` (H5-01~H5-10)
