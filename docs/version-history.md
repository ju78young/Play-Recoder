# Play-Recoder 버전 이력

## v2.4.4 — 2026-12-31
- **덱링크 출력 ON(OFF→ON) 순간 첫 항목 자동 PVW 스탠바이**
  - `decklink_output_on()` 이 OFF→ON 으로 바뀌는 순간 PGM 이 비어 있는 초기 대기 상태면 목록의 첫 재생 가능 항목(`first_playable` — 빈 슬롯·제외 건너뜀)을 PVW 에 자동으로 세운다.
  - 예전에는 정지 뒤 `current` 가 남아 있으면 다음 항목을 세우거나(마지막 항목이면 PVW 가 비었음) 첫 항목이 아니었다.
  - `ProgramPlayer.cue_first_pvw_if_idle()`: PGM 이 항목을 들고 있으면(play·standby·pause·end-hold) 기존 '다음 항목' 규칙 유지. 빈 목록·재생 가능 항목 없음은 오류 없이 대기 없음. 이미 ON 인 중복 호출은 기존 경로 그대로.
  - 회귀 시험: `tests/test_v244_sdi_on_first_standby.py` (11건).
- 유지: v2.4.3 PVW 경합 근본 수정·서버 단일 엔진·덱링크 출력 ON/OFF 게이트.

## v2.4.3 — 2026-12-31
- PVW 경합 근본 수정(F1~F7) · 서버 단일 엔진 · 덱링크 출력 ON/OFF 게이트 · 관찰용 `app/` 정리(약 5,240줄 삭제). 자세한 내용은 `README.md` 참고.

## v2.4.2 — 2026-12-30
- 보안·안정성 일괄 수정(CSRF 차단·세션 토큰·녹화 원본 보존·업로드 검증) 및 `server.py` → `app2/` 구조 분리. 자세한 내용은 `README.md` 참고.
