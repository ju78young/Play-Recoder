/*!
 * Play-Recoder — audio-meter.js (v2.4.3)
 *
 * 미리보기 소리(PC 모니터링) 제어.
 *
 * v2.4.3 단일 엔진: 브라우저에 프로그램용 로컬 <video> 가 없다. 소리를 내는 요소는
 * 서버 PGM 미리보기(#progPreview) 하나뿐이고, 이 모듈은 그 요소의 음소거만 정한다.
 *   - 화면 잠금(다른 창이 주인)이면 무음
 *   - 사용자가 미리보기 음소거를 켜면 무음
 *   - 덱링크 출력 ON(SDI 송출 중)이면 자체 스피커 무음
 * SDI 송출 신호와 이 소리는 무관하다 (PC 모니터링만 끈다).
 * 옛 A/B <video> 레벨미터(WebAudio MediaElementSource/GainNode) 코드는 제거했다.
 */
(function (root) {
  "use strict";

  function create(D){
    function previewMutedNow(){
      return !!(D.isLocked() || D.isPreviewMuted() || D.isSdiOn());
    }

    function applyPreviewAudio(){
      var pp = D.getProgramPreviewEl();
      if (pp) pp.muted = previewMutedNow();
    }

    return {
      applyPreviewAudio: applyPreviewAudio,
      previewMutedNow: previewMutedNow
    };
  }

  root.PRAudioMeter = { create: create };
})(typeof window !== "undefined" ? window : globalThis);
