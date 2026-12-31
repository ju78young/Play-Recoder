"""v2.3.13: 종료·업데이트 확인 버튼이 있는 헤더가 스크롤해도 항상 보인다.

실기 제보: 「지금껀 종료버튼도 아예없어.. 그냥 인터넷 브라우저 닫기 기능말곤」
헤더(#btnQuit·#btnUpdateCheck·버전 배지)가 탭 줄 위에 있는데, 화면이 낮거나 조금만
스크롤하면 헤더가 화면 위로 숨어 버렸다.

- 헤더와 탭 줄을 `.topwrap` 한 묶음으로 감싸 `position: sticky; top: 0` 으로 고정한다
  (모달 z-index 80 · 우클릭 메뉴 200 아래인 z-index 60).
- 종료 버튼은 그대로 `/api/quit` → 미디어 정리 → 서버·프로세스 종료(schedule_server_shutdown).
- id 중복 없이 한 곳에만 둔다.
"""
from pathlib import Path

import server

from frontend_bundle import frontend_source
BASE = Path(server.BASE)


def _html():
    return frontend_source(BASE)


def test_topwrap_is_sticky_and_contains_header_and_tabs():
    html = _html()
    assert ".topwrap{position:sticky;top:0;z-index:60;background:#eef1f7}" in html
    i_wrap = html.index('<div class="topwrap" id="topWrap">')
    i_header = html.index("<header>", i_wrap)
    i_tabs = html.index('<div class="tabs">', i_wrap)
    i_alert = html.index('<div class="alertbar" id="alertBar"')
    # 헤더·탭 줄이 topwrap 안에, 알림·업데이트 띠는 그 밖에 있다
    assert i_wrap < i_header < i_tabs < i_alert
    wrap_html = html[i_wrap:i_alert]
    assert 'id="btnQuit"' in wrap_html
    assert 'id="btnUpdateCheck"' in wrap_html
    assert 'id="pillVersion"' in wrap_html
    assert 'id="tabSettings"' in wrap_html
    # 묶음이 닫히기 전에 헤더와 탭 줄이 다 들어 있다 (</header> 뒤에 </div> 가 두 번: tabs 닫기·topwrap 닫기)
    end_wrap = html.index("</div>\n</div>\n<div class=\"alertbar\"", i_wrap)
    assert html.index("</header>", i_wrap) < end_wrap


def test_quit_and_update_buttons_not_duplicated():
    html = _html()
    for ident in ('id="btnQuit"', 'id="btnUpdateCheck"', 'id="pillVersion"'):
        assert html.count(ident) == 1, ident
    # 종료 버튼: 확인 → /api/quit
    start = html.index('if ($("btnQuit")) $("btnQuit").onclick')
    body = html[start:html.index('let updateAutoInstall = false;', start)]
    assert 'fetch("/api/quit", { method:"POST"' in body
    assert "document.body.innerHTML" in body


def test_quit_endpoint_shuts_down_process():
    # v2.4.2 #20: 종료 라우트는 app2/routes/update.py 로 옮겼다.
    src = (BASE / "app2" / "routes" / "update.py").read_text(encoding="utf-8")
    i = src.index('u.path == "/api/quit":')
    seg = src[i:i + 1600]          # v2.4.2: 녹화·저장 확인 문구가 늘어 범위 확대
    assert "schedule_server_shutdown()" in seg


def test_sticky_header_keeps_modals_above():
    html = _html()
    # 모달(.hdmodal z-index 80)·우클릭 메뉴(200)·잠금(9999)이 sticky 묶음보다 위에 그려져야 한다
    assert ".hdmodal{position:fixed;inset:0;background:rgba(15,23,42,.55);display:none;z-index:80;" in html
    assert "#ctxMenu{position:fixed;z-index:200;" in html
    assert "z-index:9999" in html
