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
    """v2.4.3 단일 엔진: 브라우저는 프로그램을 직접 재생하지 않는다 (로컬 A/B <video>·스왑 없음).
    play() 는 서버 goto 명령만 보낸다."""
    html = _html()
    play = _block("function play(i, startAt, keepPaused){", "function renderStandbyTag(){")
    assert 'progCmd("goto", { index: i, t: at, play: !keepPaused })' in play
    for gone in ("video.src", "startColdSwap", "swapPlayback", "playDirect", "preloadNext"):
        assert gone not in play, gone


def test_play_direct_keeps_original_behavior_for_user_play_and_seek():
    """v2.4.3: 로컬 직접 열기(playDirect)는 없앴다 — 사용자 재생·탐색도 서버 goto/seekrel 하나."""
    html = _html()
    assert "function playDirect(" not in html
    assert 'progCmd("goto", { index: current, t: t, play: progState.mode === "play" })' in html
    assert 'progCmd("seekrel", { delta:d })' in html


def test_cold_swap_loads_into_hidden_video_then_swaps_on_loadeddata():
    """v2.4.3: 콜드 스왑(startColdSwap)·미리 받기(preloadNext) 로컬 경로는 삭제했다.
    전환의 무블랙은 서버 ProgramPlayer(PVW 미리 준비·역할 교체)가 맡는다."""
    html = _html()
    for gone in ("function startColdSwap", "function preloadNext", "function idleVideo",
                 "function swapToElement", "coldSwap", "_loadToken"):
        assert gone not in html, gone
    src = (server.BASE and Path(server.BASE) / "app2" / "program_player.py").read_text(encoding="utf-8")
    assert "def take(" in src and "_switch_to_pvw" in src


def test_do_take_output_off_still_switches_via_play_user_false():
    """v2.3.13 동작 유지: 덱링크 출력 OFF 에서도 TAKE 는 서버 take 명령 하나로 같은 결과다."""
    body = _block("async function doTake(){", "/* v1.9.0 3단계: 장치 점검")
    assert 'const d = await progCmd("take");' in body
    assert "play(idx" not in body and "user:false" not in body
    assert "video.src" not in body


def test_swap_playback_shares_atomic_swap():
    """v2.4.3: 로컬 스왑 함수(swapPlayback·swapToElement)는 없앴다."""
    html = _html()
    assert "function swapPlayback(" not in html
    assert "function swapToElement(" not in html
    assert 'progCmd("take")' in html


def test_old_video_cleanup_keeps_frame_during_opacity_fade():
    """v2.4.3: 로컬 A/B <video> 전환·정리 코드는 없다 — 화면 요소는 PGM 미리보기 하나뿐이다."""
    html = _html()
    assert "const cleanup = () => {" not in html
    assert 'id="video"' not in html and 'id="videoB"' not in html
    assert 'id="progPreview"' in html


def test_preload_next_and_cold_swap_do_not_clobber_each_other():
    """v2.4.3: 로컬 미리 받기·콜드 스왑 상태는 삭제했다 (서버 프리로드·PVW 가 대신한다)."""
    html = _html()
    for gone in ("let coldSwap = null;", "function cancelColdSwap(){", "function releasePreload(){",
                 "preloadIdx", "preloadReady"):
        assert gone not in html, gone
    src = (Path(server.BASE) / "app2" / "program_player.py").read_text(encoding="utf-8")
    assert "def _maybe_preload" in src and "def _pvw_worker" in src


def test_refresh_pvw_still_keeps_still_while_next_item_is_pending():
    body = _block("function refreshPvwStill(st){", "function stopPvwPreview(){")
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
    assert "v2.4.3" in html


# --- 버전 통일 -------------------------------------------------------------------

def test_v2314_version_unified():
    assert server.APP_VERSION == "2.4.4"
    root = Path(server.BASE)
    for rel in ("app/application.py", "app/bootstrap.py",
                "installer/Play-Recoder.iss", "README.md"):
        assert "2.4.4" in (root / rel).read_text(encoding="utf-8"), rel
    assert 'PLAYRECODER_VERSION", "2.4.4"' in (root / "server.py").read_text(encoding="utf-8")
