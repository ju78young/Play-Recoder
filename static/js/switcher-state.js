/*!
 * Play-Recoder — switcher-state.js (v2.4.0 · v2.4.1 · v2.4.2 · v2.4.3 · v2.4.4 유지)
 *
 * 2 × 2 스위처 상태 머신 — 규칙의 단일 원천(single source of truth).
 * DOM·브라우저 API를 전혀 쓰지 않는 순수 함수만 담는다 (단독 단위 시험 가능).
 *
 *   재생 모드 \ 출력(스탠바이)   ON(덱링크 출력)        OFF(미리보기)
 *   ────────────────────────────────────────────────────────────────
 *   전체 홀드 (Hold ON)          ── 규칙은 출력과 무관하게 100% 같다 ──
 *     · 재생 중 Space(TAKE)      다음 클립 PGM 첫 화면 정지    (동일)
 *     · 클립 자동 종료           다음 클립 PGM 첫 화면 정지    (동일)
 *     · PGM 스탠바이에서 Space   재생 시작 + 그다음 PVW 스탠바이 (동일)
 *   전체 연속 (Hold OFF)
 *     · 재생 중 Space(TAKE)      다음 클립 즉시 재생 + 그다음 PVW 스탠바이 (동일)
 *     · 클립 자동 종료           다음 클립 즉시 재생 + 그다음 PVW 스탠바이 (동일)
 *     · PGM 스탠바이에서 Space   재생 시작 + 그다음 PVW 스탠바이 (동일)
 *
 * output(덱링크 출력 ON/OFF)은 "덱링크로 내보내는지"만 정한다. 어떤 규칙
 * 계산에도 output을 읽지 않으므로 두 값의 결과는 항상 같다.
 */
(function (root, factory) {
  "use strict";
  var api = factory();
  if (typeof module === "object" && module.exports) module.exports = api;
  root.PRSwitcherState = api;
})(typeof globalThis !== "undefined" ? globalThis : this, function () {
  "use strict";

  var PLAY_MODE = { HOLD: "hold", CONTINUOUS: "next" };
  var PHASE = {
    PLAYING: "playing",
    STANDBY: "standby",   // PGM 첫 화면에서 정지(스탠바이)
    PAUSED: "paused",
    ENDED: "ended",
    STOPPED: "stopped"
  };

  /* 항목 끝 동작: hold=끝나면 다음 클립 첫 화면 대기 / next=연속 자동 재생.
     명시가 없으면 Hold가 기본이다 (endActionOf()와 같은 규칙). */
  function itemEndAction(it){
    if (!it) return PLAY_MODE.HOLD;
    if (it.endAction === "hold" || it.endAction === "next") return it.endAction;
    if (it.stopAfter) return PLAY_MODE.HOLD;
    return PLAY_MODE.HOLD;
  }

  function isPlayableItem(it){
    if (!it) return false;
    if (it.excluded) return false;
    if (it.empty && !it.path) return false;   // E-VCR 빈 슬롯은 재생 대상이 아니다
    return true;
  }

  /* 재생 모드(2): 재생 가능한 항목이 모두 Hold → "hold"(전체 홀드 ON).
     하나라도 연속(next)이면 "next"(전체 연속, Hold OFF). 항목이 없으면 Hold. */
  function playModeOf(items){
    var list = (items && items.length) ? items : [];
    for (var i = 0; i < list.length; i++) {
      if (!isPlayableItem(list[i])) continue;
      if (itemEndAction(list[i]) === PLAY_MODE.CONTINUOUS) return PLAY_MODE.CONTINUOUS;
    }
    return PLAY_MODE.HOLD;
  }

  function isHoldMode(items){
    return playModeOf(items) === PLAY_MODE.HOLD;
  }

  function normalizeState(s){
    s = s || {};
    var phase = s.phase;
    if (phase !== PHASE.PLAYING && phase !== PHASE.STANDBY && phase !== PHASE.PAUSED
        && phase !== PHASE.ENDED && phase !== PHASE.STOPPED) {
      phase = PHASE.STOPPED;
    }
    var pvwIndex = Number.isInteger(s.pvwIndex) ? s.pvwIndex : (s.pvwReady ? 0 : -1);
    return {
      hold: s.hold !== false,                      // 기본값: 전체 홀드 ON
      output: s.output === undefined ? true : !!s.output,   // 규칙 계산에는 쓰지 않는다
      phase: phase,
      pvwReady: !!s.pvwReady,
      pvwIndex: pvwIndex,
      manualWait: !!s.manualWait                   // 옛 '수동 넘김' 대기(기본 off)
    };
  }

  /* TAKE 버튼/스페이스가 TAKE를 할 수 있는가 — PVW에 다음 항목이 준비됐는지만 본다.
     덱링크 출력(스탠바이 ON/OFF)과는 무관하다. */
  function canTake(state){
    var st = normalizeState(state);
    return !!(st.pvwReady && st.pvwIndex >= 0);
  }

  /* TAKE 결과(2가지 재생 모드).
     hold=true  → 다음 클립은 PGM 첫 화면 스탠바이(정지). 자동 재생 금지.
     hold=false → 다음 클립 즉시 재생.
     어느 경우에도 그다음 클립은 PVW에 자동 스탠바이한다. */
  function computeTakeOutcome(state){
    var st = normalizeState(state);
    return {
      hold: st.hold,
      mode: st.hold ? "standby" : "play",
      keepPaused: st.hold,
      autoPlay: !st.hold,
      cuePvwNext: true
    };
  }

  /* 클립이 끝까지 재생됐을 때(자동 종료)의 결과 — TAKE와 같은 2가지 규칙. */
  function computeEndOutcome(state){
    return computeTakeOutcome(state);
  }

  /* 스페이스바 한 번의 동작.
     - 수동 넘김 대기(옛 기능) → 다음 아이템 스탠바이
     - PGM 스탠바이(첫 화면 정지) → 재생 시작 + 그다음 PVW 스탠바이
     - 재생 중 → TAKE (홀드면 다음 클립 스탠바이 / 연속이면 즉시 재생)
     - 그 밖(일시정지·정지·끝) → 재생 */
  function computeSpaceAction(state){
    var st = normalizeState(state);
    if (st.manualWait) {
      return { action: "standby-next", reason: "manual-hold-wait", hold: st.hold };
    }
    if (st.phase === PHASE.STANDBY) {
      return {
        action: "play", playStandby: true, cuePvwNext: true,
        mode: "play", hold: st.hold, output: st.output
      };
    }
    if (st.phase === PHASE.PLAYING) {
      var o = computeTakeOutcome(st);
      return {
        action: "take",
        canTake: canTake(st),
        nextMode: o.mode,
        keepPaused: o.keepPaused,
        autoPlay: o.autoPlay,
        cuePvwNext: true,
        hold: st.hold,
        output: st.output
      };
    }
    return {
      action: "play", playStandby: false, cuePvwNext: true,
      mode: "play", hold: st.hold, output: st.output
    };
  }

  /* 2×2 표의 한 칸 (문서·시험용). */
  function cell(state){
    var st = normalizeState(state);
    return {
      hold: st.hold,
      output: st.output,
      spaceWhilePlaying: st.hold ? "take-standby" : "take-play",
      autoEnd: st.hold ? "standby" : "play",
      spaceWhileStandby: "play",
      decklinkOutput: st.output
    };
  }

  /* 2×2 = 4칸 전체. */
  function matrix(){
    var out = [];
    [true, false].forEach(function (hold) {
      [true, false].forEach(function (output) {
        out.push(cell({ hold: hold, output: output, phase: PHASE.PLAYING,
                        pvwReady: true, pvwIndex: 1 }));
      });
    });
    return out;
  }

  return {
    PLAY_MODE: PLAY_MODE,
    PHASE: PHASE,
    itemEndAction: itemEndAction,
    isPlayableItem: isPlayableItem,
    playModeOf: playModeOf,
    isHoldMode: isHoldMode,
    normalizeState: normalizeState,
    canTake: canTake,
    computeTakeOutcome: computeTakeOutcome,
    computeEndOutcome: computeEndOutcome,
    computeSpaceAction: computeSpaceAction,
    cell: cell,
    matrix: matrix
  };
});
