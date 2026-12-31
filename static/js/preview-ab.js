/*!
 * Play-Recoder — preview-ab.js (v2.4.3)
 *
 * PVW 미리보기 스틸 (#pvwStill).
 *
 * v2.4.3 단일 엔진: 브라우저는 프로그램을 직접 재생하지 않는다.
 * 재생 엔진(PGM·PVW)은 서버 하나뿐이고, 이 모듈은 서버가 준비한 PVW 다음 항목의
 * 첫 화면 한 장(JPEG 스틸)만 받아 보여 준다.
 *   - TAKE 직후 서버가 다음 항목을 준비하는 동안(pvw_pending)에는 방금 올린 스틸을
 *     그대로 두고, 새 스틸은 Image()로 미리 받아 onload(+decode)가 끝난 순간에만
 *     바꿔 끼운다 (img.hidden=true · removeAttribute("src")로 바로 지우면 PVW 창이
 *     한동안 검게 빈다).
 * 옛 A/B 로컬 <video> 재생·콜드 스왑·미리 받기 코드는 제거했다.
 */
(function (root) {
  "use strict";

  function create(D){
    let pvwStillKey = "";
    let pvwStillPending = "";
    let pvwStillSeq = 0;

    function refreshPvwStill(st){
      const img = D.getEl("pvwStill");
      if (!img) return;
      /* TAKE 직후처럼 서버가 다음 항목 첫 화면을 준비하는 동안은 지금 스틸을 유지한다 */
      if (st.pvw_pending && !(st.pvw_index >= 0 && st.pvw_ready)) return;
      const key = (st.pvw_index >= 0 && st.pvw_ready)
        ? (st.pvw_index + ":" + (st.pvw_path || st.pvw_item || "")) : "";
      if (!key) {
        pvwStillSeq++;
        pvwStillPending = "";
        pvwStillKey = "";
        img.hidden = true; img.removeAttribute("src");
        return;
      }
      if (key === pvwStillKey && img.complete && img.naturalWidth) return;
      if (key === pvwStillPending) return;    /* 같은 스틸을 받아 오는 중 */
      pvwStillPending = key;
      const seq = ++pvwStillSeq;
      const url = "/api/program/still?bus=pvw&t=" + Date.now();
      const pre = new Image();
      pre.onload = () => {
        if (seq !== pvwStillSeq) return;     /* 그 사이 다른 스틸 요청이 나갔다 */
        const show = () => {
          if (seq !== pvwStillSeq) return;
          pvwStillPending = "";
          pvwStillKey = key;
          img.src = url;                     /* 이미 받아 둔 그림이라 그려질 때까지 기다리지 않는다 */
          img.hidden = false;
        };
        if (pre.decode) pre.decode().then(show).catch(show); else show();
      };
      pre.onerror = () => { if (seq === pvwStillSeq) pvwStillPending = ""; };
      pre.src = url;
    }

    function stopPvwPreview(){
      const img = D.getEl("pvwStill");
      pvwStillSeq++;
      pvwStillPending = "";
      pvwStillKey = "";
      if (img) { img.hidden = true; img.removeAttribute("src"); }
    }

    /* 디버그·실측용 읽기 전용 상태 */
    function snapshot(){
      return {
        pvwStillKey: pvwStillKey,
        pvwStillPending: pvwStillPending
      };
    }

    return {
      refreshPvwStill: refreshPvwStill,
      stopPvwPreview: stopPvwPreview,
      snapshot: snapshot
    };
  }

  root.PRPreviewAB = { create: create };
})(typeof window !== "undefined" ? window : globalThis);
