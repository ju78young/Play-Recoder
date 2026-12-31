"""v2.3.7: 길이 -1초/+1초는 시간만 바꾸고 영상에 영향을 주면 안 된다.

원인: 디코더와 미리보기 스트림에 구간 끝(-t/end)을 넘겨서, 끝을 늘리면
디코더·스트림을 다시 열어야 했고 그때 화면이 끊겼다. +1초가 파일 끝에
닿으면 시작을 앞당겨 재생 위치까지 처음으로 돌아갔다.
구간 끝 종료는 시계(position>=item_frames)와 timeupdate 검사가 이미
처리하므로, 디코더·스트림에는 끝을 넘기지 않는다.
"""
import inspect

import server


def _html():
    return open(f"{server.BASE}/static/index.html", encoding="utf-8").read()


def test_decoder_built_without_trim_end():
    src = inspect.getsource(server.ProgramPlayer._build_decoder)
    assert "clip_decoder_args(item[\"path\"],\n                                                             offset, end)" not in src
    assert "offset, None)" in src


def test_trim_and_adjust_length_never_reopen_decoder():
    for fn in (server.ProgramPlayer.trim, server.ProgramPlayer.adjust_length):
        src = inspect.getsource(fn)
        assert "_open_decoder" not in src, fn.__name__
        assert "reopen" not in src, fn.__name__


def test_preview_stream_url_has_no_end():
    html = _html()
    # v2.4.3: 브라우저 로컬 미리보기 스트림(streamUrl)은 없앴다 — 서버 PGM 미리보기 하나
    assert "function streamUrl" not in html
    assert "/stream?path=" not in html
    # 길이 변경으로 스트림·디코더를 다시 열지 않는다
    j = html.index("function commitTrim")
    commit = html[j:html.index("async function stepLength", j)]
    assert "needReload" not in commit
    assert "play(current" not in commit


def test_step_length_never_moves_start():
    html = _html()
    i = html.index("async function stepLength")
    body = html[i:html.index("\n/* 파일 탐색기", i)]
    assert "st = Math.max(0, st - 1)" not in body
