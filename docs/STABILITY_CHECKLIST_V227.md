# v2.2.7 안정성 개선 — 자동 검증 결과와 실기 수동 검증 체크리스트

이 문서는 **Play-Recoder v2.2.7** 안정성·버그 수정 7항목에 대해

1. 자동 테스트로 확인한 범위,
2. Windows 실기에서 확인해야 할 항목,
3. macOS 실기에서 확인해야 할 항목,
4. 자동으로 확인하지 못한 항목

을 나눠 정리한 것입니다. 자동 테스트 환경은 **Linux + 일반 FFmpeg(DeckLink 없음)** 이라
DeckLink 카드·UltraStudio·유튜브 실송출·실제 `.exe`/`.app` 교체는 실기 확인이 필요합니다.

---

## 1. 자동 테스트로 확인한 것

기존 자동 테스트 전체(`tests/test_server.py`)와 아래 신규 회귀 테스트를 실행했습니다.

| 항목 | 확인 내용 | 신규 테스트 |
|---|---|---|
| 1. 업데이트 중 방송 작업 보호 | 녹화·유튜브 송출·PGM/PVW/패스스루/모니터 SDI 출력·재생(뉴스 모드 포함) 상태를 `update_busy_reason()`이 감지, apply/restart와 방송 시작이 같은 잠금으로 직렬화, `schedule_server_shutdown`이 재시작 직전 재확인 후 방송 중이면 취소(ready 복귀), 업데이트 중 신규 방송 시작 차단 | `test_v227_update_busy_reason_covers_broadcast_states`, `test_v227_updater_blocks_apply_and_restart_when_busy`, `test_v227_update_guard_blocks_new_broadcast_while_updating`, `test_v227_shutdown_rechecks_busy_and_keeps_app_on_air` |
| 2. 업데이트 상태 경합 방지 | 확인 중 다운로드 차단·다운로드 중 확인 차단·중복 요청 무시, 세대 번호(`_gen`)로 지연된 확인·다운로드 결과 폐기, 다운로드 실패 후 재시도 | `test_v227_updater_check_and_download_do_not_overlap`, `test_v227_updater_stale_results_do_not_overwrite_current_state`, `test_v227_updater_download_failure_can_retry` |
| 3. macOS 업데이트 복구 | 교체 전 새 앱 무결성(Info.plist·번들 버전·실행 파일)·`codesign`(ad-hoc/verify) 확인, 실패 시 옛 앱 유지, `/api/health` 정상 기동 확인까지 `.app.old` 보관 후 삭제, 실패/중단 시 롤백·시작 시 복구, 설정·플레이리스트 경로 미접촉 (`sh -n` 문법 검사 포함) | `test_v227_mac_updater_script_verifies_and_keeps_old_until_healthy`, `test_v227_mac_recover_interrupted_update` |
| 4. 업데이트 파일 선택 | Windows/macOS 파일 구분, CPU 아키텍처(arm64/x64) 일치 파일만 선택, 적합한 파일이 없으면 임의 ZIP 폴백 없이 `None`, 다운로드 직전 재확인 | `test_update_version_compare_and_asset_pick`(확장), `test_mac_updater_asset_pick_and_app_script` |
| 5. DeckLink 환경 확인 | 시작 시 FFmpeg DeckLink 지원·장치 확인, 미지원/장치 없음/입력 전용/준비 상태 구분(`state`), 설정 화면 표시용 `/api/decklink/status`, 미지원 FFmpeg·장치 미연결 시 미리보기(PGM 널 출력)로 동작하며 일반 재생·화면 미리보기 유지 | `test_v227_decklink_environment_states`, `test_v227_program_onair_preview_only_keeps_playback` |
| 6. 재생/뉴스 모드 안정성 | 모드 전환 시 이전 세대 PVW·프리로드 작업 폐기·재예약, 정지/모드 전환 뒤 오래된 비동기 PVW 작업이 결과를 붙이지 않음, 연속 키 입력·빠른 모드 전환에도 단일 엔진·PGM 소리만 출력 | `test_v227_stale_pvw_workers_are_discarded_after_stop_and_mode_switch`, `test_v227_stale_async_cue_is_dropped_after_stop`, `test_v227_rapid_keys_and_mode_switches_keep_single_engine` |
| 7. SDI 출력 및 성능 | 상태에 실제 장비(`hardware`) vs 화면 미리보기(`preview`) vs 브라우저 미리보기 피드 구분, 장치 끊김 시 점점 긴 간격(0.5→1→2→4→최대 5초)으로 계속 재시도·재연결 복구(PGM·PVW), 프레임 처리 지연(`frame_process_ms`)·출력 대기(`output_wait_ms`)·쓰기 시간 계측 | `test_v227_sdi_output_state_distinguishes_hardware_and_preview`, `test_v227_sdi_watchdog_recovers_after_disconnect_and_retries_with_backoff`, `test_v227_frame_latency_and_output_wait_are_measured` |

> 참고: 이 작업 환경은 프로세스/스레드 한도(`RLIMIT_NPROC=256`)가 낮아, FFmpeg을 많이
> 띄우는 테스트를 한 프로세스에서 200개 연속 실행하면 누적 스레드로 `can't start new thread`·ffmpeg
> `pthread_create()` 실패가 나 기존 테스트에서도 간헐 실패가 생깁니다(수정 전 기준 버전도 동일).
> 테스트는 구간(파일 앞/뒤 또는 관련 테스트 묶음)을 나눠 각각 새 프로세스로 실행해 확인합니다.

---

## 2. Windows 실기 수동 검증

준비: `Play-Recoder.exe` + `Play-Recoder-windows.zip` 업데이트 테스트용 이전 버전, DeckLink(예: Duo 2)와 Desktop Video, DeckLink용 FFmpeg(있으면).

### 2-1. 업데이트 중 방송 작업 보호
- [ ] 녹화 중에 **업데이트 확인 → 지금 업데이트** → "녹화 중에는 업데이트할 수 없습니다" 안내, 다운로드 시작 안 됨
- [ ] 재생 탭에서 SDI PGM 출력 켜기(또는 재생·스탠바이 상태) → 업데이트 적용 차단 문구 확인
- [ ] 유튜브 송출 중에도 같은 차단 확인
- [ ] 모든 방송 작업을 멈춘 뒤 업데이트 → 정상 다운로드·준비(`ready`)
- [ ] 다운로드 중·설치 중에 재생/녹화/송출/출력 시작 버튼이 "업데이트 … 시작할 수 없습니다"로 거부되는지 확인
- [ ] 방송 중(예: 녹화·출력 켜 둔 상태) 앱을 강제로 종료하지 않는지: 업데이트 재시작 직전 취소되거나, 업데이터 창이 `fail busy`만 남기고 옛 앱을 유지하는지 확인
- [ ] 업데이트 완료 후 정상 재시작·새 버전 표시·설정/플레이리스트 유지

### 2-2. 업데이트 상태 경합
- [ ] 업데이트 확인 버튼 연타 → 확인 요청 1회만 진행
- [ ] 다운로드 중 확인 버튼/다운로드 버튼 다시 누르기 → 무시(중복 다운로드 없음)
- [ ] 네트워크를 끊어 다운로드 실패 → "업데이트 실패" 표시, 연결 후 다시 눌러 정상 완료
- [ ] 오프라인에서 확인 → 오류 알림만 뜨고 프로그램 사용은 그대로

### 2-3. 업데이트 파일 선택
- [ ] 릴리즈 자산이 여러 개일 때 `Play-Recoder-windows.zip`만 받는지(진행 표시의 파일 이름 확인)
- [ ] Windows가 아닌 파일·다른 아키텍처 파일을 받지 않는지

### 2-4. DeckLink 환경 확인
- [ ] ⚙ 설정 › **DeckLink 환경** 박스에 현재 **FFmpeg 경로·버전**, DeckLink 입력/출력 지원, **장치 인식 상태(이름/개수)**, 드라이버, SDI 장비 출력 가능 여부 표시
- [ ] 일반 FFmpeg(DeckLink 미지원)로 실행 → "입력 없음 · 출력 없음", "불가 — 화면 미리보기 전용", 재생 탭 상태가 **미리보기 전용 (SDI 장치 없음)** 으로 표시되고 재생·화면 미리보기는 정상 동작
- [ ] DeckLink용 FFmpeg 경로로 바꾸고 저장 → 박스·재생 탭 상태 갱신
- [ ] 장치를 뺀 상태에서도 재생·미리보기 정상, 장치를 꽂고 **🔄 DeckLink 다시 확인** → 장치 목록 표시
- [ ] 카드와 드라이버가 정상일 때 "SDI 장비 출력 가능"과 재생 탭 **● PGM 송출 중** 표시

### 2-5. 재생/뉴스 모드
- [ ] 재생 중 스페이스바·TAKE·다음·정지·모드 전환을 빠르게 연타 → 소리·화면 중복 없음
- [ ] 정지 직후 바로 재생/전환 → 이전 재생이 뒤늦게 살아나지 않음
- [ ] PVW 준비 중 정지·모드 전환 → 준비 작업이 정리되고 다음 TAKE 가능

### 2-6. SDI 출력·성능
- [ ] SDI 송출 끄기/켜기 상태 문구가 **송출 꺼짐 / PGM 송출 중 / 미리보기 전용**으로 구분되는지
- [ ] 송출 중 SDI 케이블 분리 → "출력 연결이 끊겼습니다… 자동으로 다시 연결합니다" 표시, 화면은 유지 시도
- [ ] 다시 연결 → "다시 연결되었습니다/다시 켰습니다 (재연결 N번째)" 표시 후 실제 수신 화면 복구
- [ ] `/api/program/status`의 `latency`(`frame_process_ms`, `output_wait_ms`, `output_latency_ms`)에 수치가 쌓이는지
- [ ] 출력 프레임레이트(1080i59.94 등)와 오디오 립싱크가 이전 버전과 동일한지(수신 모니터로 확인)

---

## 3. macOS 실기 수동 검증

준비: `/Applications/Play-Recoder.app`, UltraStudio 4K Mini(또는 1포트 장치·Duo 2), Desktop Video, DeckLink용 FFmpeg(`ffmpeg-dl` 등).

### 3-1. 업데이트 복구
- [ ] 자동 업데이트(`Play-Recoder-macos-arm64.zip`) → 재시작 → `.app` 교체 후 새 버전이 `/api/health`로 응답하고 그 뒤 `.app.old`가 지워지는지
- [ ] 업데이트 직후 설정·플레이리스트(`~/Library/Application Support/Play-Recoder`) 그대로 유지
- [ ] 서명 실패·복사 실패를 유도(또는 손상된 새 zip)했을 때 기존 앱이 유지·재실행되고 결과 파일에 `fail sign`/`fail copy`가 남는지
- [ ] 새 버전이 정상 기동하지 못하면 옛 앱으로 되돌아가고 재실행되는지 (`fail boot`)
- [ ] 업데이트 도중 강제 종료 후 다시 실행 → `.app.old`에서 복구되거나 정리되는지
- [ ] 방송 중(녹화·SDI 출력·재생) 업데이트 재시작 시도 → 취소되고 앱이 계속 방송을 유지하는지

### 3-2. 업데이트 파일 선택
- [ ] Apple Silicon 맥에서 `Play-Recoder-macos-arm64.zip`(또는 `.dmg`)만 받는지, Windows/다른 아키텍처 자산은 선택되지 않는지
- [ ] 적합한 macOS 자산이 없는 릴리즈에서는 "업데이트 파일을 찾지 못했습니다"로 멈추는지

### 3-3. DeckLink 환경 확인
- [ ] ⚙ 설정 › DeckLink 환경에 ffmpeg 경로(`ffmpeg-dl` 등)·버전, DeckLink 지원, 장치 인식(UltraStudio 이름), SDI 장비 출력 가능 여부 표시
- [ ] 장치를 분리한 뒤 실행 → 미리보기 전용 표시, 일반 재생·미리보기 정상
- [ ] 장치를 다시 연결하고 다시 확인 → 장치 인식·SDI 가능 표시

### 3-4. 재생/뉴스 모드·SDI
- [ ] 재생/뉴스 모드 연속 키 입력·빠른 전환에도 소리·화면 중복 없음
- [ ] UltraStudio PGM/PVW 출력 중 케이블 분리 → 끊김 알림·자동 재연결 재시도, 재연결 시 복구
- [ ] 상태의 장비(hardware) vs 화면 미리보기(preview) 구분 표시, `latency` 수치 확인
- [ ] 출력 프레임레이트·립싱크가 이전 버전과 동일

---

## 4. 자동으로 검증하지 못한 항목 (실기 확인 필요)

- **실제 DeckLink/UltraStudio 하드웨어**에서의 SDI 출력·입력·재연결(카드·드라이버·케이블 필요)
- **Windows `.exe` 실제 업데이트 사이클**(PowerShell 스크립트 실행·잠긴 exe 교체·재실행) — 스크립트 문구와 상태 전이만 자동 검증
- **macOS `.app` 실제 교체**: `ditto`/`hdiutil`/`codesign`/`open`/`PlistBuddy`/`curl` 실행과 `/api/health` 부팅 확인, 롤백·복구 — 스크립트 문법(`sh -n`)과 텍스트, 복구 함수만 자동 검증
- **유튜브 실제 송출**(RTMP·키·OAuth)
- **실제 GPU 인코더·오디오 장치의 립싱크와 29.97fps 유지**(측정 계측치와 기존 단위 시험으로만 확인)
- Windows/macOS 각각의 **설정 화면 UI 배치**(브라우저 렌더링은 코드·문구 검사만)
