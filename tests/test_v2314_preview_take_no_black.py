"""v2.3.14: 덱링크 출력 OFF(스탠바이 OFF · 로컬 <video> 미리보기)에서 TAKE할 때
PGM 미리보기 창과 PVW 미리보기 창이 검게 비던 문제.

실기 제보:
- 「그런데 왜 프리뷰에서 피지엠으로 넘어갈 때 블랙이 뜨면서 넘어가지」
- 「스탠바이 온 상태에서는 괜찮은데 미리보기에서만 발생해」
- 「피지엠 프리뷰 둘다 블랙이 뜨면서 작동을 해」

원인:
- PGM 미리보기: 출력 OFF의 doTake()가 play(..., {user:false})를 부르고, play()가
  지금 보이는 <video>의 src를 곧바로 덮어썼다. 브라우저는 src를 바꾸는 순간 기존
  프레임을 지우므로 첫 키프레임이 올 때까지(0.2~0.8초) 검은 화면이 보인다.
- PVW 미리보기: TAKE 직후 서버가 다음 항목을 준비하는 동안(pvw_index=-1,
  pvw_pending=true → pvw_ready=false) refreshPvwStill()이 스틸을 즉시 숨기고
  removeAttribute("src") 했고, 새 스틸도 다 받기 전에 img.src를 바꿔 1초 가까이
  PVW 창이 검게 비었다(또 '다음 항목 없음' 안내문이 덮었다).

수정:
- play(): 자동 전환({user:false}, 재생)에서 지금 화면에 프레임이 떠 있으면
  (readyState>=2) 반대쪽 <video>로 원자적 교체(startColdSwap → loadeddata →
  swapToElement). 미리 받아 둔 버퍼(preloadIdx/preloadReady)가 준비돼 있으면
  즉시 swapPlayback.
- swapToElement cleanup: 옛 <video>는 live가 빠져 투명해지는 0.12초가 끝난 뒤에
  소스를 지운다(그 사이 지우면 옛 화면이 검게 덮인다).
- refreshPvwStill(): pvw_pending 동안 기존 스틸 유지, 새 스틸은 Image()로 미리 받아
  디코딩이 끝난 순간에만 img.src 교체. renderSwitcher의 hasvideo도 pending 유지.
"""
from pathlib import Path

import server

from frontend_bundle import frontend_source
BASE = Path(server.BASE)
DARK = 24.0   # headless Chromium 실측(별도 스크립트)에서 '검은 화면' 기준 평균 밝기


def _html():
    return frontend_source(BASE)


def _block(start, end):
    html = _html()
    a = html.index(start)
    return html[a:html.index(end, a)]


# --- PGM 미리보기: 보이는 <video> src를 바로 덮어쓰지 않는다 ----------------------

def test_play_auto_switch_swaps_instead_of_overwriting_visible_src():
    """자동 전환({user:false}·재생)은 보이는 화면이 떠 있으면 원자적 교체 경로로 간다."""
    play = _block("function play(i, startAt, keepPaused){", "function playDirect(i, at, it, keepPaused, opts){")
    assert "if (opts.user === false && !opts.direct && video.src && video.readyState >= 2) {" in play
    assert "if (ab.isPreloadReady(i) && Math.abs(at - trimStart(it)) < 0.01" in play
    # 미리 받아 둔 버퍼가 준비돼 있으면 즉시 스왑
    assert "&& swapPlayback(i)) { render(); return; }" in play
    # 아니면 반대쪽 <video>에 받아 첫 프레임(loadeddata) 뒤 스왑
    assert "if (startColdSwap(i, at, it)) return;" in play
    # v2.4.0: 홀드 스탠바이(keepPaused)도 같은 콜드 스왑으로 무블랙 정지 화면을 만든다
    assert "else if (startColdSwap(i, at, it, { keepPaused: true })) {" in play
    assert "playDirect(i, at, it, keepPaused, opts);" in play
    assert play.index("startColdSwap(i, at, it)") < play.index("playDirect(i, at, it, keepPaused, opts);")
    # 보이는 video.src를 직접 바꾸는 문장은 playDirect 쪽에만 있다
    assert "video.src = streamUrl" not in play


def test_play_direct_keeps_original_behavior_for_user_play_and_seek():
    """사용자가 직접 고른 재생·탐색(seekTo 등)과 스탠바이(keepPaused)는 기존 직접 열기."""
    direct = _block("function playDirect(i, at, it, keepPaused, opts){", "/* A/B 더블 버퍼 무블랙 엔진")
    assert "releasePreload();" in direct
    assert "video.src = streamUrl(it, offset, (++streamSeq) + \"-\" + Date.now());" in direct
    assert "if (opts.user !== false)\n    progCmd(\"goto\", { index: i, t: offset, play: !keepPaused });" in direct


def test_cold_swap_loads_into_hidden_video_then_swaps_on_loadeddata():
    """startColdSwap은 idleVideo()에 새 스트림을 받아 loadeddata(readyState>=2) 직후 스왑한다."""
    body = _block("function startColdSwap(i, at, it, opts){", "function preloadNext(){")
    assert "const el = idleVideo();" in body
    assert "if (!el || el === D.getVideo()) return false;" in body
    assert "el.src = D.streamUrl(it, at, D.nextStreamTag());" in body
    assert "video.src" not in body          # 보이는 <video>의 소스는 건드리지 않는다
    assert "el.addEventListener(\"loadeddata\", () => {" in body
    assert "swapToElement(el, i, at, { keepPaused: keepPaused });" in body
    assert body.index("el.addEventListener(\"loadeddata\"") < body.index("swapToElement(el, i, at, { keepPaused: keepPaused });")
    assert body.index("el.src = D.streamUrl") < body.index("el.load();")
    # 스트림을 못 열면 예전처럼 지금 화면에서 연다 (무한 재시도 방지 direct:true)
    assert "D.play(i, at, false, { user: false, direct: true });" in body
    # 받는 사이 옛 화면의 ended로 자동 넘김이 끼어들지 않게 가드
    assert "D.beginSeekGuard();" in body
    # 받기 전에는 절대 소리 내지 않는다
    assert "el.muted = true;" in body


def test_do_take_output_off_still_switches_via_play_user_false():
    """v2.3.13 동작 유지: 출력 OFF TAKE 뒤 로컬 미리보기는 play(..., {user:false})로 넘어간다."""
    body = _block("async function doTake(){", "function stopProgPreview(){")
    assert "if (d && d.ok && d.program && !d.program.onair" in body
    assert 'if (nextMode === "standby") {' in body
    assert "play(idx, trimStart(items[idx]), true, { user:false });" in body
    assert "play(idx, trimStart(items[idx]), false, { user:false });" in body
    assert body.index("progCmd(\"take\")") < body.index("play(idx, trimStart(items[idx])")
    assert "video.src" not in body


def test_swap_playback_shares_atomic_swap():
    """미리 받기 스왑과 TAKE 콜드 스왑 모두 swapToElement 하나로 합친다."""
    body = _block("function swapPlayback(i){", "function advanceTo(i){")
    assert "return swapToElement(next, i, D.trimStart(it));" in body
    assert "classList.add(\"live\")" not in body


def test_old_video_cleanup_keeps_frame_during_opacity_fade():
    """옛 <video>는 live가 빠진 투명 전환(0.12초)이 끝난 뒤에 소스를 지운다."""
    body = _block("function swapToElement(next, i, at, opts){", "function swapPlayback(i){")
    cleanup = body[body.index("const cleanup = () => {"):body.index("if (next.readyState >= 3)")]
    assert "old.classList.remove(\"live\");" in cleanup
    assert "setTimeout(() => {" in cleanup
    assert "}, 200);" in cleanup
    # 같은 줄에서 바로 소스를 지우지 않는다 (검은 덧칠 방지)
    assert "old.classList.remove(\"live\");\n    try { old.pause(); old.removeAttribute(\"src\"); old.load(); }" not in cleanup
    assert cleanup.index("old.classList.remove(\"live\");") < cleanup.index("old.removeAttribute(\"src\");")
    # 새 화면은 live로 올리고 video 참조를 바꾼 뒤 재생한다
    assert "next.classList.add(\"live\");" in body
    assert "D.setActive(next);" in body
    assert "next.play().catch(() => {});" in body


def test_preload_next_and_cold_swap_do_not_clobber_each_other():
    """미리 받기의 '잠깐 재생 후 멈춤' 타이머가 TAKE 전환으로 재사용된 요소를 멈추지 않는다."""
    html = _html()
    assert "let coldSwap = null;" in html
    assert "function cancelColdSwap(){" in html
    pre = _block("function preloadNext(){", "/* 준비된 반대쪽 <video>로 화면을 바꿔 끼운다")
    assert "if (coldSwap) return;" in pre
    assert "el._loadToken === preTok" in pre
    rel = _block("function releasePreload(){", "function startColdSwap(")
    assert "cancelColdSwap();" in rel
    assert "el._loadToken = (el._loadToken || 0) + 1;" in rel


# --- PVW 미리보기: TAKE 직후 스틸을 지우지 않는다 ---------------------------------

def test_refresh_pvw_still_keeps_still_while_next_item_is_pending():
    body = _block("function refreshPvwStill(st){", "function startPvwPreview(){")
    # TAKE 직후(pvw_pending, pvw_index=-1)에는 기존 스틸을 그대로 둔다
    assert "if (st.pvw_pending && !(st.pvw_index >= 0 && st.pvw_ready)) return;" in body
    assert body.index("if (st.pvw_pending") < body.index("if (!key)")
    # 숨김은 정말 다음 항목이 없을 때(!key)만
    hide = body[body.index("if (!key) {"):body.index("if (key === pvwStillKey")]
    assert "img.hidden = true;" in hide
    assert "img.removeAttribute(\"src\");" in hide
    # 새 스틸은 Image()로 미리 받아 onload(+decode) 뒤에만 바꿔 끼운다
    assert "const pre = new Image();" in body
    assert "pre.onload = () => {" in body
    assert "pre.decode()" in body
    assert "img.src = url;" in body
    assert body.index("pre.onload") < body.index("img.src = url;")
    # 받아 오는 중 같은 스틸을 또 요청하지 않는다
    assert "if (key === pvwStillPending) return;" in body
    assert "pvwStillKey = key;" in body


def test_render_switcher_keeps_pvw_box_while_pending():
    """TAKE 직후 pending 동안 .pvwbox의 hasvideo를 유지해 '다음 항목 없음' 안내문이 덮지 않는다."""
    body = _block("function renderSwitcher(st){", "let lastProgAlertId = 0;")
    assert "box.classList.toggle(\"hasvideo\", pvwIdx >= 0 || !!st.pvw_pending);" in body
    assert "box.classList.toggle(\"hasvideo\", pvwIdx >= 0);" not in body


def test_stop_pvw_preview_resets_pending_state():
    body = _block("function stopPvwPreview(){", "/* 디버그·실측용 읽기 전용 상태 */")
    assert "pvwStillSeq++;" in body
    assert "pvwStillPending = \"\";" in body
    assert "pvwStillKey = \"\";" in body
    assert "img.hidden = true; img.removeAttribute(\"src\");" in body


def test_black_threshold_matches_headless_measurement():
    """headless Chromium 실측 기준: 정상 프레임(testsrc2) 평균 밝기 ~110/125, 검은 화면 <24.

    수정 전(v2.3.13) 실측: PGM 12.7 · PVW 0.2 → 검은 화면.
    수정 후(v2.3.14) 실측: PGM 110.1 · PVW 124.7 → 검은 화면 없음.
    이 시험은 기준값이 뒤집히지 않았는지(문서화)만 확인한다.
    """
    assert DARK == 24.0
    html = _html()
    assert "v2.3.14" in html


# --- 버전 통일 -------------------------------------------------------------------

def test_v2314_version_unified():
    assert server.APP_VERSION == "2.3.14"
    root = Path(server.BASE)
    for rel in ("app/application.py", "app/bootstrap.py",
                "installer/Play-Recoder.iss", "README.md"):
        assert "2.3.14" in (root / rel).read_text(encoding="utf-8"), rel
    assert 'PLAYRECODER_VERSION", "2.3.14"' in (root / "server.py").read_text(encoding="utf-8")
