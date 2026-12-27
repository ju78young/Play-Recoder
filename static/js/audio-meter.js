/*!
 * Play-Recoder — audio-meter.js (v2.4.0)
 *
 * 오디오 레벨미터 & 음소거/게인 컨트롤러.
 *
 * 규칙: 소리는 딱 하나만 난다.
 *   - 활성 <video> 만 소리(사용자 음소거 OFF일 때) — 비활성 요소는 늘 muted + gain 0.
 *   - 미리보기 음소거 ON 이면 활성 요소도 muted + gain 0.
 *   - 화면 잠금(다른 창이 주인)이면 모두 muted + gain 0.
 *   - 덱링크 송출 ON이면 자체 스피커는 음소거 (v2.4.0에서 규칙 정리).
 *
 * 레벨미터는 <video> 마다 한 번만 만드는 MediaElementSource → AnalyserNode →
 * GainNode → destination 경로로 잰다. createMediaElementSource 는 요소당 한 번만
 * 만들 수 있으므로 playMeters/playMeterGains(WeakMap)에 기억해 둔다.
 * A/B 더블 버퍼로 활성 요소가 바뀌어도 startMeter() 루프가 매 프레임 지금 활성
 * 요소를 다시 읽고, 아직 미터가 없는 새 요소면 그 자리에서 ensurePlayMeter()로
 * 연결한다 (v2.4.0: 번갈아 레벨미터가 죽던 문제의 단일 수정 지점).
 */
(function (root) {
  "use strict";

  /* 자체 스피커로 나갈 게인(0 또는 1) — 순수 함수(단독 시험용).
     - 덱링크 송출 ON(onAir)이면 음소거 버튼 상태와 무관하게 무조건 0 (자체 스피커 완전 음소거)
       — AnalyserNode 는 GainNode 앞(src→an→g→destination)이라 게인 0이어도 레벨미터는 그대로 잰다.
     - 그 밖에는 활성 <video> 만 1, 비활성 요소는 늘 0 (소리 겹침 없음). */
  function computeGain(opts){
    var o = opts || {};
    if (o.locked || o.previewMuted || o.onAir || o.pgmAudible) return 0;
    return o.isActive ? 1 : 0;
  }

  function computeMuted(opts){
    return computeGain(opts) === 0;
  }

  function create(D){
    var playMeters = new WeakMap();      // el -> AnalyserNode
    var playMeterGains = new WeakMap();  // el -> GainNode (스피커행)
    var meterCtx = null;
    var meterStarted = false;

    function audioContext(){
      if (!meterCtx) {
        meterCtx = new (window.AudioContext || window.webkitAudioContext)();
      }
      if (meterCtx.state === "suspended") meterCtx.resume().catch(function () {});
      return meterCtx;
    }

    /* 지금 활성 요소 하나의 미터를 연결한다. 요소당 한 번만 만든다. */
    function ensurePlayMeter(el){
      if (!el || playMeters.has(el)) return;
      try {
        var ctx = audioContext();
        var src = ctx.createMediaElementSource(el);
        var an = ctx.createAnalyser(); an.fftSize = 256;
        /* v2.1.6: 스피커로는 게인을 거쳐 보낸다. muted만으로는 이 WebAudio
           경로의 소리가 안 꺼질 수 있어, 음소거·비활성 요소는 게인 0으로 막는다. */
        var g = ctx.createGain();
        src.connect(an); an.connect(g); g.connect(ctx.destination);
        playMeters.set(el, an);
        playMeterGains.set(el, g);
        applyPreviewAudio();   // 새 요소의 게인을 지금 규칙으로 즉시 맞춘다
      } catch (e) { /* 미터 실패해도 재생 유지 */ }
    }

    /* 모든 로컬 <video> 의 muted·게인을 한 곳에서 정한다 (소리 겹침·하울링 차단).
       v2.4.0: 덱링크 송출 ON(onAir)이면 활성·비활성 모두 muted + gain 0 — 자체 스피커 무조건 음소거.
       송출 OFF로 돌아오면 활성 요소만 사용자 음소거 설정(0/1)을 따른다. */
    function applyPreviewAudio(){
      var onAir = !!D.isOnAir();
      var pgmAudible = !!D.isPgmAudible();
      D.getVideos().forEach(function (el) {
        if (!el) return;
        var gv = computeGain({
          locked: D.isLocked(), previewMuted: D.isPreviewMuted(),
          onAir: onAir, pgmAudible: pgmAudible, isActive: el === D.getActive()
        });
        el.muted = gv === 0;
        var g = playMeterGains.get(el);
        if (g) g.gain.value = gv;
      });
      var pp = D.getProgramPreviewEl();
      /* PGM 미리보기 소리도 송출 중(onAir)에는 자체 스피커로 내보내지 않는다 */
      if (pp) pp.muted = D.isLocked() || D.isPreviewMuted() || onAir || !pgmAudible;
    }

    /* 레벨미터 그리기 시작 (한 번만 rAF 루프를 만든다). */
    function startMeter(){
      ensurePlayMeter(D.getActive());
      if (meterStarted) return;
      meterStarted = true;
      var data = new Uint8Array(128);
      (function loop(){
        var active = D.getActive();
        if (active && !playMeters.has(active)) ensurePlayMeter(active);
        var an = playMeters.get(active);
        var ht = "0%";
        if (an) {
          if (data.length !== an.frequencyBinCount) return requestAnimationFrame(loop);
          an.getByteTimeDomainData(data);
          var peak = 0;
          for (var i = 0; i < data.length; i++) {
            peak = Math.max(peak, Math.abs(data[i] - 128) / 128);
          }
          ht = Math.min(100, peak * 140) + "%";
        }
        if (!D.isOnAir()) D.setMeterBars(ht);   // 송출 중에는 서버 PGM 미터가 그린다
        requestAnimationFrame(loop);
      })();
    }

    return {
      playMeters: playMeters,
      playMeterGains: playMeterGains,
      ensurePlayMeter: ensurePlayMeter,
      applyPreviewAudio: applyPreviewAudio,
      startMeter: startMeter,
      analyserOf: function (el) { return playMeters.get(el) || null; },
      gainOf: function (el) { return playMeterGains.get(el) || null; },
      hasMeter: function (el) { return playMeters.has(el); }
    };
  }

  root.PRAudioMeter = { computeGain: computeGain, computeMuted: computeMuted, create: create };
})(typeof window !== "undefined" ? window : globalThis);
