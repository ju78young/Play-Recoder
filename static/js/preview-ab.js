/*!
 * Play-Recoder — preview-ab.js (v2.4.0)
 *
 * A/B 더블 버퍼 무블랙 엔진 (PGM <video> 두 개 스왑 + PVW #pvwStill).
 *
 * 화면에 보이는 <video> 는 하나(활성). 다음 클립은 반대쪽 <video>에 미리
 * 받아 두었다가(또는 TAKE 때 몰래 받아 첫 프레임이 준비된 순간) 원자적으로
 * 바꿔 끼운다 → 소스를 바꾸느라 생기는 검은 화면이 없다.
 *   - coldSwap  : 보이는 화면(이전 프레임)은 그대로 둔 채 반대쪽에 새 스트림을
 *                 받아 loadeddata(첫 프레임) 뒤 swapToElement 로 교체.
 *   - _loadToken: 요소를 다시 쓰는 순간 늘려, 늦게 오는 loadeddata·'잠깐 재생 후
 *                 멈춤' 예약이 새 주인을 건드리지 못하게 한다.
 *   - preloadNext: 끝나기 전(남은 시간 8초 이하) 다음 클립을 반대쪽에 미리 받기.
 *   - PVW #pvwStill: TAKE 직후 서버가 다음 항목을 준비하는 동안(pvw_pending)에는
 *                 방금 스틸을 그대로 두고, 새 스틸은 Image()로 미리 받아
 *                 onload(+decode)가 끝난 순간에만 바꿔 끼운다.
 *
 * 앱 상태(items·current·offset·video 포인터 등)와는 D(의존성 객체)로만 이야기한다.
 * 이 파일이 요소·버퍼의 주인이고, 앱은 D.getVideo()/D.setActive() 로만 접근한다.
 */
(function (root) {
  "use strict";

  function create(D){
    let preloadIdx = -1;       // 반대쪽 <video>에 미리 받아 둔 항목 번호
    let preloadReady = false;  // 그 스트림이 첫 화면을 그릴 만큼 받아졌는지
    let preloadSeq = 0;
    let coldSwap = null;       // 보이는 화면은 그대로 둔 채 반대쪽 <video>에 새 스트림을 받아 바꿔 끼우는 중

    function idleVideo(){
      return D.getVideo() === D.videoA ? D.videoB : D.videoA;
    }

    /* ---- 다음 클립 미리 열기 (A/B 두 영상) ---- */

    function cancelColdSwap(){
      if (!coldSwap) return;
      const h = coldSwap;
      coldSwap = null;
      h.el._loadToken = (h.el._loadToken || 0) + 1;   /* 늦게 오는 loadeddata 무시 */
      try { h.el.pause(); } catch (e) {}
    }

    function releasePreload(){
      cancelColdSwap();
      const el = idleVideo();
      preloadIdx = -1;
      preloadReady = false;
      el._loadToken = (el._loadToken || 0) + 1;   /* 미리 받기 '잠깐 재생 후 멈춤' 예약 무효 */
      try { el.pause(); el.removeAttribute("src"); el.load(); } catch (e) {}
    }

    /* 보이는 화면(이전 프레임)은 그대로 둔 채 반대쪽 <video>에 새 스트림을 받아
       첫 프레임(loadeddata)이 준비된 순간 바꿔 끼운다. 그때까지 지금 화면이 계속 보여
       검은 화면이 끼지 않는다 (TAKE 직후 PGM 미리보기 창).
       opts.keepPaused=true 면 첫 화면에서 정지한 스탠바이로 바꿔 끼운다 (전체 홀드 TAKE). */
    function startColdSwap(i, at, it, opts){
      const keepPaused = !!(opts && opts.keepPaused);
      const el = idleVideo();
      if (!el || el === D.getVideo()) return false;
      cancelColdSwap();
      preloadIdx = -1;
      preloadReady = false;      /* 반대쪽 <video>는 이제 이 스트림이 쓴다 (미리 받기 상태만 버림) */
      el._loadToken = (el._loadToken || 0) + 1;
      const token = el._loadToken;
      try { el.pause(); } catch (e) {}
      el._base = 0;
      el.muted = true;           /* 바뀌기 전에는 절대 소리 내지 않는다 */
      el.playbackRate = D.speed() || 1;
      D.applyPreviewAudio();
      D.beginSeekGuard();        /* 받는 사이 옛 화면이 끝나도 자동 넘김이 끼어들지 않게 */
      const h = { i: i, at: at, el: el, token: token, keepPaused: keepPaused };
      coldSwap = h;
      el.addEventListener("loadeddata", () => {
        if (coldSwap !== h) return;
        if (el._loadToken !== token || D.getItem(i) !== it || el !== idleVideo()) { coldSwap = null; return; }
        coldSwap = null;
        swapToElement(el, i, at, { keepPaused: keepPaused });     /* 첫 프레임 준비 완료 → 원자적 교체 */
      }, { once: true });
      el.addEventListener("error", () => {
        if (coldSwap !== h) return;
        coldSwap = null;
        D.endSeekGuard();
        if (D.getItem(i) === it && !D.isOnAir())
          D.play(i, at, false, { user: false, direct: true });   /* 못 열면 예전처럼 지금 화면에서 연다 */
      }, { once: true });
      el.src = D.streamUrl(it, at, D.nextStreamTag());
      el.load();
      /* 첫 화면을 디코딩해 두려고 숨은 채로 재생을 시작한다 (음소거).
         keepPaused(스탠바이)면 swapToElement 가 첫 프레임에서 바로 멈춘다. */
      el.play().catch(() => {});
      D.render();
      return true;
    }

    function preloadNext(){
      const it = D.cur();
      const video = D.getVideo();
      if (!it || !video.src || video.paused || video.ended) return;
      if (coldSwap) return;   /* TAKE 전환을 받는 중에는 미리 받기로 덮지 않는다 */
      const nxt = D.nextPlayable(D.getCurrent());
      if (nxt < 0) return;
      const target = D.getItem(nxt);
      if (!target || D.isExcluded(target)) return;
      if (preloadIdx === nxt) return;
      /* 길이가 0인 파일은 미리[:0] 부터 열면 안 되므로 길이를 먼저 읽는다 */
      D.ensureDuration(target);
      const el = idleVideo();
      if (el === video) return;
      releasePreload();
      preloadIdx = nxt;
      preloadReady = false;
      el._base = 0;
      el.muted = true;   /* 미리 받는 쪽은 절대 소리 내지 않는다 */
      D.applyPreviewAudio();
      el.playbackRate = D.speed() || 1;
      const preTok = (el._loadToken = (el._loadToken || 0) + 1);
      el.src = D.streamUrl(target, D.trimStart(target), (++preloadSeq) + "p" + Date.now());
      el.addEventListener("loadeddata", () => {
        if (preloadIdx !== nxt) return;
        if (el.currentTime > 1.5) el._base = el.currentTime;
        preloadReady = true;
      }, { once: true });
      el.load();
      /* 첫 화면을 디코딩해 두려고 잠깐 재생했다가 멈춘다 (화면에 보이지 않음).
         그 사이 이 요소를 TAKE 전환 등이 다시 쓰면(_loadToken이 바뀌면) 멈추지 않는다. */
      el.play().then(() => setTimeout(() => {
        if (el !== D.getVideo() && el._loadToken === preTok) el.pause();
      }, 120)).catch(() => {});
    }

    /* 준비된 반대쪽 <video>로 화면을 바꿔 끼운다 (화면 전환 · 검은 화면 없음).
       지금 화면은 새 화면의 첫 프레임이 준비된 지금까지 그대로 보였고, 'live'가 빠진
       뒤에도 투명 전환(0.12초)이 끝날 때까지 프레임을 유지한 다음 소스를 지운다. */
    function swapToElement(next, i, at, opts){
      const keepPaused = !!(opts && opts.keepPaused);
      const it = D.getItem(i);
      if (!it || next === D.getVideo() || !next.src) return false;
      const old = D.getVideo();
      D.setCurrent(i);
      D.setStandbyIdx(keepPaused ? i : -1);
      D.setOffset(at);
      D.setStreamEnd(null);
      D.setStreamBase(next._base || 0);
      D.setNowTitle(it);
      D.ensureDuration(it);
      next._holdKey = 0;
      next.muted = true;   /* 활성으로 바뀐 뒤 applyPreviewAudio가 소리를 정한다 */
      next.playbackRate = D.speed() || 1;
      next.classList.add("live");     /* 새 화면을 위로 올린다 */
      D.setActive(next);              /* 이후 상태·조작은 새 요소 기준 */
      D.applyPreviewAudio();          /* 옛 화면은 이 순간 음소거 — 겹쳐 울리지 않게 */
      preloadIdx = -1;
      preloadReady = false;
      D.endSeekGuard();
      if (keepPaused) {
        /* 전체 홀드 TAKE: PGM 첫 화면에서 정지(스탠바이). 재생은 스페이스바로. */
        try { next.pause(); } catch (e) {}
      } else {
        next.play().catch(() => {});
      }
      D.updateTimeDisplays();
      D.render();
      /* 이전 화면은 새 화면이 첫 프레임을 그린 뒤에 정리한다. 'live'가 빠진 옛 화면은
         0.12초 동안 투명해지는데, 그 사이 소스를 지우면 그 순간 검게 덮이므로
         소스는 투명 전환이 끝난 뒤에 지운다. */
      const cleanup = () => {
        if (D.getVideo() === old) return;
        old.classList.remove("live");
        try { old.pause(); } catch (e) {}
        setTimeout(() => {
          if (D.getVideo() === old) return;
          try { old.removeAttribute("src"); old.load(); } catch (e) {}
        }, 200);
      };
      if (next.readyState >= 3) setTimeout(cleanup, 300);
      else next.addEventListener("playing", () => setTimeout(cleanup, 300), { once: true });
      return true;
    }

    /* 미리 받아 둔 영상으로 바로 넘어감 (화면 전환) */
    function swapPlayback(i){
      const it = D.getItem(i);
      if (!it) return false;
      const next = idleVideo();
      if (next === D.getVideo() || !next.src) return false;
      return swapToElement(next, i, D.trimStart(it));
    }

    /* 다음 항목으로 넘어가기: 미리 받아 둔 것이 있으면 검은 화면 없이 바꿔 끼우고,
       아니면 평소처럼 새로 연다. 재생에서 제외한 항목으로는 절대 넘어가지 않는다. */
    function advanceTo(i){
      const items = D.getItems();
      if (i < 0 || i >= items.length) return false;
      if (D.isExcluded(items[i])) return false;
      if (preloadIdx === i && preloadReady && swapPlayback(i)) return true;
      D.play(i, null, false, { user: false });   /* 자동 넘김은 goto를 보내지 않는다 */
      return true;
    }

    function isPreloadReady(i){
      return preloadIdx === i && preloadReady;
    }

    /* ---- PVW 미리보기 스틸 (#pvwStill) ----
       PVW는 '다음 항목 첫 화면 한 장'이므로 영상 대신 그 순간의 스틸(JPEG)을 받아 보여 준다.
       TAKE 직후 서버가 다음 항목을 준비하는 동안(pvw_pending)에는 방금 올린 스틸을
       그대로 두고, 새 스틸은 Image()로 미리 받아 다 받은 순간에만 바꿔 끼운다.
       (img.hidden=true · removeAttribute("src")로 바로 지우면 PVW 창이 1초 가까이 검게 빈다) */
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

    function startPvwPreview(){ /* 스틸 그림이라 따로 시작할 것이 없다 */ }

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
        preloadIdx: preloadIdx,
        preloadReady: preloadReady,
        coldSwap: !!coldSwap,
        coldSwapKeepPaused: !!(coldSwap && coldSwap.keepPaused),
        pvwStillKey: pvwStillKey,
        pvwStillPending: pvwStillPending
      };
    }

    return {
      idleVideo: idleVideo,
      cancelColdSwap: cancelColdSwap,
      releasePreload: releasePreload,
      startColdSwap: startColdSwap,
      preloadNext: preloadNext,
      swapToElement: swapToElement,
      swapPlayback: swapPlayback,
      advanceTo: advanceTo,
      isPreloadReady: isPreloadReady,
      refreshPvwStill: refreshPvwStill,
      startPvwPreview: startPvwPreview,
      stopPvwPreview: stopPvwPreview,
      snapshot: snapshot
    };
  }

  root.PRPreviewAB = { create: create };
})(typeof window !== "undefined" ? window : globalThis);
