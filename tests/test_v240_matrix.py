"""v2.4.0: 구조 분리(static/js) · 2×2 상태 머신 · A/B 레벨미터 · 송출 중 음소거 · 불러오기.

표준 라이브러리만 쓴다 (numpy 미사용).
- 2×2 상태 머신(switcher-state.js)과 게인 규칙(audio-meter.js)은 headless Chromium 이
  있으면 실제 JS 를 그대로 실행해 단독 시험한다 (없으면 skip).
- 서버 쪽 ProgramPlayer.take()/_advance() 가 같은 규칙인지, static/js 가 서빙·번들에
  포함되는지, 불러오기가 endAction 을 복원하는지도 함께 본다.
"""
import glob
import json
import os
import re
import shutil
import subprocess
import threading
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

import server
from frontend_bundle import frontend_source
from backend_bundle import module_source, backend_source

BASE = Path(server.BASE)
MODULES = ("switcher-state.js", "preview-ab.js", "audio-meter.js")


def _js(name):
    return (BASE / "static" / "js" / name).read_text(encoding="utf-8")


def _index_only():
    return (BASE / "static" / "index.html").read_text(encoding="utf-8")


# --- 1) 모듈 분리 구조 ---------------------------------------------------------

def test_static_js_modules_exist_and_index_loads_them():
    for name in MODULES:
        p = BASE / "static" / "js" / name
        assert p.is_file(), name
        assert p.stat().st_size > 1500, name
    idx = _index_only()
    # index.html 이 모듈 스크립트를 먼저(본문 스크립트보다 앞서) 불러온다 — 빌드 단계 없음
    main = idx.index("<script>\nconst $ = id => document.getElementById(id);")
    for name in MODULES:
        tag = f'<script src="/static/js/{name}"></script>'
        assert tag in idx, tag
        assert idx.index(tag) < main, name
    assert idx.index('src="/static/js/switcher-state.js"') < idx.index('src="/static/js/audio-meter.js"')
    assert idx.index('src="/static/js/audio-meter.js"') < idx.index('src="/static/js/preview-ab.js"')


def test_moved_logic_lives_only_in_modules():
    """index.html 안에 옛 정의가 남아 있지 않고, 모듈이 단일 원천이다."""
    idx = _index_only()
    for gone in ("function swapToElement(", "function startColdSwap(", "function preloadNext(",
                 "function swapPlayback(", "function advanceTo(", "function cancelColdSwap(",
                 "function releasePreload(", "function refreshPvwStill(", "function stopPvwPreview(",
                 "function ensurePlayMeter(", "function startMeter()", "function applyPreviewAudio(",
                 "let coldSwap = null;", "let preloadIdx = -1;", "const playMeters = new WeakMap();",
                 "const playMeterGains = new WeakMap();"):
        assert gone not in idx, gone
    # 모듈 안에 각각 한 번씩 있다
    ab = _js("preview-ab.js")
    for fn in ("function swapToElement(", "function startColdSwap(", "function preloadNext(",
               "function swapPlayback(", "function advanceTo(", "function cancelColdSwap(",
               "function releasePreload(", "function refreshPvwStill(", "function stopPvwPreview(",
               "function idleVideo()", "coldSwap", "_loadToken"):
        assert fn in ab, fn
    am = _js("audio-meter.js")
    for fn in ("function ensurePlayMeter(", "function applyPreviewAudio(", "function startMeter()",
               "playMeters", "playMeterGains", "computeGain", "ensurePlayMeter"):
        assert fn in am, fn
    # index.html 은 배선과 호출만 한다
    for use in ("PRPreviewAB.create(", "PRAudioMeter.create({", "PRSwitcherState.computeSpaceAction(",
                "PRSwitcherState.computeTakeOutcome(", "PRSwitcherState.computeEndOutcome(",
                "PRSwitcherState.canTake(", "PRSwitcherState.isHoldMode(items)"):
        assert use in idx, use


def test_switcher_state_module_is_dom_free():
    src = _js("switcher-state.js")
    assert "document" not in src
    assert "window." not in src
    assert "addEventListener" not in src
    for fn in ("function computeSpaceAction(", "function computeTakeOutcome(",
               "function computeEndOutcome(", "function canTake(", "function playModeOf(",
               "function isHoldMode(", "function matrix("):
        assert fn in src, fn
    # UMD: 브라우저 전역 + 단독(module.exports)
    assert "root.PRSwitcherState = api;" in src
    assert "module.exports = api;" in src


def test_preview_and_meter_modules_do_not_touch_each_other():
    """preview-ab.js 는 오디오 모듈/레벨미터를 모르고, audio-meter.js 는 스왑을 모른다."""
    ab = _js("preview-ab.js")
    assert "playMeters" not in ab and "playMeterGains" not in ab and "ensurePlayMeter" not in ab
    assert "AudioContext" not in ab
    am = _js("audio-meter.js")
    assert "swapToElement" not in am and "preloadNext" not in am and "coldSwap" not in am
    assert "startColdSwap" not in am


# --- 2) 2×2 상태 머신 단독 시험 (headless Chromium 에서 실제 JS 실행) ------------

def _chromium():
    env = os.environ.get("PLAYRECODER_CHROMIUM") or os.environ.get("CHROMIUM")
    cands = [env] if env else []
    for name in ("chromium", "chromium-browser", "google-chrome", "chrome", "chrome-headless-shell"):
        w = shutil.which(name)
        if w:
            cands.append(w)
    pats = ("/workspace/.cache/ms-playwright/chromium_headless_shell-*/chrome-headless-shell-linux64/chrome-headless-shell",
            "/workspace/.cache/ms-playwright/chromium-*/chrome-linux64/chrome",
            str(Path.home() / ".cache/ms-playwright/chromium_headless_shell-*/chrome-headless-shell-linux64/chrome-headless-shell"),
            str(Path.home() / ".cache/ms-playwright/chromium-*/chrome-linux64/chrome"))
    for pat in pats:
        cands += sorted(glob.glob(pat))
    for c in cands:
        if c and os.path.isfile(c) and os.access(c, os.X_OK):
            return c
    return None


def _run_js_modules(script_body, tmp_path):
    """static/js/switcher-state.js · audio-meter.js 를 실제로 불러 script_body 실행."""
    chrome = _chromium()
    if not chrome:
        pytest.skip("headless Chromium 없음 — JS 상태 머신 실행 시험 생략")
    html = tmp_path / "v240_harness.html"
    srcs = "\n".join(
        f'<script src="{(BASE / "static" / "js" / n).as_uri()}"></script>'
        for n in ("switcher-state.js", "audio-meter.js"))
    html.write_text(
        "<!doctype html><meta charset='utf-8'><pre id='out'>pending</pre>\n" + srcs +
        "\n<script>\ntry {\n" + script_body +
        "\n} catch (e) { document.getElementById('out').textContent = 'ERR:' + (e && e.stack || e); }\n"
        "</script>\n", encoding="utf-8")
    env = dict(os.environ)
    pwlibs = "/workspace/.pwlibs/root/usr/lib/x86_64-linux-gnu"
    if os.path.isdir(pwlibs):
        env["LD_LIBRARY_PATH"] = pwlibs + ":" + env.get("LD_LIBRARY_PATH", "")
    # chrome-headless-shell 은 그 자체가 headless 지만, CI 우분투에 깔린 google-chrome 은
    # DISPLAY 가 없으면 "The platform failed to initialize" 로 죽는다 — --headless=new 필수.
    is_headless_shell = "headless-shell" in os.path.basename(chrome).lower()
    cmd = [chrome]
    if not is_headless_shell:
        cmd.append("--headless=new")
    cmd += ["--no-sandbox", "--disable-gpu", "--disable-dev-shm-usage",
            "--user-data-dir=" + str(tmp_path / "chrome-profile"),
            "--allow-file-access-from-files",
            "--virtual-time-budget=3000", "--dump-dom", html.as_uri()]
    proc = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=60)
    m = re.search(r"<pre id=['\"]out['\"]>(.*?)</pre>", proc.stdout, re.S)
    assert m, ("harness 결과 없음", proc.returncode, proc.stderr[-400:])
    body = m.group(1)
    assert not body.startswith("ERR:"), body[:500]
    return json.loads(body.replace("&quot;", '"').replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">"))


def _matrix_harness_body():
    return r"""
const S = window.PRSwitcherState, M = window.PRAudioMeter;
const phases = ["playing", "standby", "paused", "ended", "stopped"];
const out = {outputDiff: [], space: {}, take: {}, end: {}, canTake: {}, matrix: S.matrix()};
for (const hold of [true, false]) {
  for (const phase of phases) {
    for (const pvwReady of [true, false]) {
      const base = {hold, phase, pvwReady, pvwIndex: pvwReady ? 1 : -1};
      const on = S.computeSpaceAction(Object.assign({output: true}, base));
      const off = S.computeSpaceAction(Object.assign({output: false}, base));
      const norm = o => JSON.stringify(Object.assign({}, o, {output: undefined, canTake: undefined}) );
      if (norm(on) !== norm(off)) out.outputDiff.push([hold, phase, pvwReady]);
      out.space[hold + "|" + phase + "|" + pvwReady] = off;
    }
    out.take[hold + "|" + phase] = S.computeTakeOutcome({hold, output: false, phase, pvwReady: true, pvwIndex: 1});
    out.end[hold + "|" + phase] = S.computeEndOutcome({hold, output: true, phase, pvwReady: true, pvwIndex: 1});
  }
  out.canTake[hold] = [S.canTake({hold, output: true, pvwReady: true, pvwIndex: 1}),
                       S.canTake({hold, output: false, pvwReady: false, pvwIndex: -1}),
                       S.canTake({hold, output: false, pvwReady: true, pvwIndex: -1})];
}
out.modes = {
  allHold: S.playModeOf([{endAction: "hold"}, {endAction: "hold"}]),
  defaultItems: S.playModeOf([{path: "a.mp4"}, {path: "b.mp4"}]),
  anyNext: S.playModeOf([{endAction: "hold"}, {endAction: "next"}]),
  stopAfterOnly: S.playModeOf([{stopAfter: true}, {}]),
  excludedNext: S.playModeOf([{endAction: "hold"}, {endAction: "next", excluded: true}]),
  emptyNextSlot: S.playModeOf([{endAction: "hold"}, {endAction: "next", empty: true, path: ""}]),
  allNext: S.playModeOf([{endAction: "next", stopAfter: false}, {endAction: "next", stopAfter: false}]),
  empty: S.playModeOf([]),
};
out.holdFlag = [S.isHoldMode([{}]), S.isHoldMode([{endAction: "next"}])];
out.gains = [
  M.computeGain({onAir: true, isActive: true}),
  M.computeGain({onAir: true, isActive: false}),
  M.computeGain({onAir: false, isActive: true}),
  M.computeGain({onAir: false, isActive: false}),
  M.computeGain({onAir: false, isActive: true, previewMuted: true}),
  M.computeGain({onAir: false, isActive: true, locked: true}),
  M.computeGain({onAir: false, isActive: true, pgmAudible: true}),
  M.computeMuted({onAir: true, isActive: true}),
  M.computeMuted({onAir: false, isActive: false}),
];
let encoded = JSON.stringify(out);
document.getElementById('out').textContent = encoded;
"""


def test_switcher_state_2x2_matrix_in_chromium(tmp_path):
    r = _run_js_modules(_matrix_harness_body(), tmp_path)
    # 덱링크 출력 ON/OFF 는 규칙을 바꾸지 않는다 (100% 동일)
    assert r["outputDiff"] == []
    # 전체 홀드(Hold ON): 재생 중 Space → TAKE → 다음 클립 PGM 첫 화면 정지(스탠바이)
    for key, res in r["space"].items():
        hold, phase, ready = key.split("|")
        hold = (hold == "true"); ready = (ready == "true")
        if phase == "playing":
            assert res["action"] == "take", key
            assert res["canTake"] is ready, key
            assert res["nextMode"] == ("standby" if hold else "play"), key
            assert res["keepPaused"] is hold and res["autoPlay"] is (not hold), key
            assert res["cuePvwNext"] is True
        elif phase == "standby":
            assert res["action"] == "play" and res["playStandby"] is True, key
            assert res["cuePvwNext"] is True
        else:
            assert res["action"] == "play", key
    # TAKE 결과 · 자동 종료 결과 둘 다 같은 2×2 규칙
    for hold in (True, False):
        t = r["take"][f"{str(hold).lower()}|playing"]
        e = r["end"][f"{str(hold).lower()}|playing"]
        assert t == e
        assert t["mode"] == ("standby" if hold else "play")
        assert t["keepPaused"] is hold and t["autoPlay"] is (not hold)
        assert t["cuePvwNext"] is True
    # canTake 는 PVW 준비 여부만 본다
    for hold in ("true", "false"):
        assert r["canTake"][hold] == [True, False, False]
    # 2×2 표 4칸
    cells = {(c["hold"], c["output"]): c for c in r["matrix"]}
    assert len(cells) == 4
    for (hold, output), c in cells.items():
        assert c["spaceWhilePlaying"] == ("take-standby" if hold else "take-play")
        assert c["autoEnd"] == ("standby" if hold else "play")
        assert c["spaceWhileStandby"] == "play"
        assert c["decklinkOutput"] is output
    # 전체 홀드/전체 연속 판정 (재생 제외·빈 슬롯은 무시)
    m = r["modes"]
    assert m["allHold"] == "hold" and m["defaultItems"] == "hold"
    assert m["stopAfterOnly"] == "hold"
    assert m["anyNext"] == "next" and m["allNext"] == "next"
    assert m["excludedNext"] == "hold" and m["emptyNextSlot"] == "hold"
    assert m["empty"] == "hold"
    assert r["holdFlag"] == [True, False]
    # 게인 규칙: 송출 ON(onAir)이면 활성·비활성 모두 0, OFF면 활성만 1, 음소거·잠금·PGM이면 0
    assert r["gains"] == [0, 0, 1, 0, 0, 0, 0, True, True]


# --- 3) 서빙 경로 · PyInstaller/Inno 포함 --------------------------------------

def test_server_serves_static_js_modules(monkeypatch):
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
    port = httpd.server_address[1]
    monkeypatch.setattr(server, "PORT", port)   # Origin/Host 검사는 실제 포트를 본다
    th = threading.Thread(target=httpd.serve_forever, daemon=True)
    th.start()
    try:
        for name in MODULES:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/static/js/{name}", timeout=5) as r:
                assert r.status == 200
                assert "javascript" in (r.headers.get("Content-Type") or "")
                body = r.read().decode("utf-8")
                assert len(body) > 1500
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=5) as r:
            page = r.read().decode("utf-8")
        for name in MODULES:
            assert f'<script src="/static/js/{name}"></script>' in page
        # 파일 이름만 허용 — 경로 탈출·다른 확장자 거부
        import http.client
        for bad in ("/static/js/../server.py", "/static/js/..%2fserver.py",
                    "/static/js/switcher-state.txt", "/static/js/no-such.js"):
            c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            c.request("GET", bad)
            rr = c.getresponse()
            rr.read()
            assert rr.status == 404, bad
            c.close()
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_pyinstaller_spec_and_iss_include_static_js():
    for spec in ("Play-Recoder-windows.spec", "Play-Recoder-mac.spec"):
        src = (BASE / spec).read_text(encoding="utf-8")
        assert 'datas.append((str(static_dir), "static"))' in src, spec
        assert 'js_dir = static_dir / "js"' in src, spec
        assert 'datas.append((str(js_dir), "static/js"))' in src, spec
    iss = (BASE / "installer" / "Play-Recoder.iss").read_text(encoding="utf-8")
    assert r'_internal\*"; DestDir: "{app}\_internal"; Flags: ignoreversion recursesubdirs' in iss
    assert r'Source: "{#SourceDir}\_internal\static\js\*"; DestDir: "{app}\_internal\static\js"' in iss


# --- 4) 서버 take() × 홀드/연속 (2×2 서버 쪽) ----------------------------------

class _FakeDec:
    eof = False
    error = ""
    pgm_started = False

    def __init__(self, tag=0x11):
        self.tag = tag
        self.frames = [bytes([tag]) * 64 for _ in range(500)]
        self.audio_calls = 0

    def take_frame(self, timeout=0.0):
        return self.frames.pop(0) if self.frames else None

    def take_audio(self, samples, timeout=0.0):
        self.audio_calls += 1
        return bytes([self.tag]) * (samples * 4)

    def clear_audio(self):
        pass

    def stop(self):
        pass


def _take_prog(end_action, names=("a.mp4", "b.mp4", "c.mp4")):
    prog = server.ProgramPlayer()
    prog.items = [{"path": "/none/" + n, "name": n, "duration": 5,
                   "endAction": end_action, "stopAfter": end_action == "hold"}
                  for n in names]
    prog.current = 0
    prog.position = 30
    prog.mode = "play"
    prog.active = "A"
    prog.decoders = {"A": _FakeDec(0x22), "B": _FakeDec(0x33)}
    prog.pvw_index = 1
    prog.pvw_ready = True
    prog.pvw_hold = b"\x33" * 64
    prog.start_clock = lambda: None          # 프레임 시계 스레드는 띄우지 않는다
    prog._cue_pvw_async = lambda *a, **k: None
    return prog


def test_server_take_hold_on_puts_next_clip_on_first_frame_standby():
    prog = _take_prog("hold")
    assert prog.hold_mode() is True
    ok, msg = prog.take()
    assert ok and "TAKE" in msg and "스탠바이" in msg
    assert prog.mode == "standby"          # 즉시 재생 금지 — 첫 화면 정지
    assert prog.current == 1 and prog.position == 0
    assert prog.hold == b"\x33" * 64        # 첫 화면 유지
    assert prog.pvw_index == -1 and prog.pvw_pending is True   # PVW는 그다음 클립 준비
    assert prog._take_pack is None
    # 그 상태에서 Space(play) → 재생 시작
    ok2, msg2 = prog.play()
    assert ok2 and prog.mode == "play" and prog.current == 1
    assert "재생" in msg2


def test_server_take_hold_off_plays_next_clip_immediately():
    prog = _take_prog("next")
    assert prog.hold_mode() is False
    ok, msg = prog.take()
    assert ok and "TAKE" in msg and "스탠바이" not in msg
    assert prog.mode == "play" and prog.current == 1 and prog.position == 1
    assert prog._take_pack is not None      # 꺼낸 첫 프레임·소리를 다음 틱에 그대로 내보낸다


def test_server_take_rule_does_not_depend_on_output_or_excluded_items():
    # v2.4.2 #20: ProgramPlayer 는 app2/program_player.py 로 옮겼다.
    src = module_source(server.BASE, "app2/program_player.py")
    take_src = src[src.index("    def take(self):"):src.index("    def _switch_to_pvw(")]
    assert "onair" not in take_src and "PROGRAM_OUT" not in take_src
    # 제외된 next 항목은 전체 홀드 판정에서 빠진다
    prog = server.ProgramPlayer()
    prog.items = [{"path": "/none/a.mp4", "name": "a.mp4"},
                  {"path": "/none/b.mp4", "name": "b.mp4", "endAction": "next", "excluded": True}]
    assert prog.hold_mode() is True
    prog.items[1]["excluded"] = False
    assert prog.hold_mode() is False


def test_server_advance_uses_same_2x2_rule():
    # 전체 홀드: 자동 종료 → 다음 클립 첫 화면 스탠바이
    prog = _take_prog("hold")
    prog.pvw_index = 1
    prog.pvw_ready = True
    prog.pvw_hold = b"\x33" * 64
    prog._advance()
    assert prog.mode == "standby" and prog.current == 1 and prog.position == 0
    # 전체 연속: 자동 종료 → 다음 클립 즉시 재생
    prog = _take_prog("next")
    prog.pvw_index = 1
    prog.pvw_ready = True
    prog.pvw_hold = b"\x33" * 64
    prog._advance()
    assert prog.mode == "play" and prog.current == 1


def test_status_reports_hold_mode():
    prog = _take_prog("hold")
    assert prog.status()["hold_mode"] is True
    prog.items[1]["endAction"] = "next"
    prog.items[1]["stopAfter"] = False
    assert prog.status()["hold_mode"] is False


# --- 5) 불러오기: endAction 복원 + 플레이리스트 목록 채우기 -----------------------

def test_playlist_load_restores_end_action(tmp_path, monkeypatch):
    pl_dir = tmp_path / "playlists"
    pl_dir.mkdir()
    clips = []
    for n in ("a.mp4", "b.mp4", "c.mp4"):
        p = tmp_path / n
        p.write_bytes(b"x")
        clips.append(str(p))
    (pl_dir / "mixed.json").write_text(json.dumps({
        "name": "mixed", "paths": clips,
        "items": [{"path": clips[0], "stopAfter": False, "endAction": "next"},
                  {"path": clips[1], "stopAfter": True, "endAction": "hold"},
                  {"path": clips[2], "stopAfter": False, "endAction": "next"}]}),
        encoding="utf-8")
    monkeypatch.setattr(server, "PLAYLIST_DIR", pl_dir)
    monkeypatch.setattr(server, "LEGACY_PLAYLIST_DIR", tmp_path / "legacy")
    monkeypatch.setattr(server, "probe", lambda path: {
        "path": str(path), "name": Path(path).name, "duration": 5.0,
        "codec": "h264", "width": 640, "height": 360})
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
    port = httpd.server_address[1]
    monkeypatch.setattr(server, "PORT", port)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/playlist/load?name=mixed",
                                    timeout=5) as r:
            d = json.loads(r.read().decode("utf-8"))
        assert d["missing"] == []
        assert [f["endAction"] for f in d["files"]] == ["next", "hold", "next"]
        assert [f["stopAfter"] for f in d["files"]] == [False, True, False]
    finally:
        httpd.shutdown()
        httpd.server_close()
    idx = _index_only()
    # 불러오기: 목록을 통째로 채우고 옛 스트림·대기 자리를 정리한다
    assert "items = Array.isArray(d.files) ? d.files : [];" in idx
    assert "standbyIdx = -1; pendingManualIdx = -1;" in idx
    assert "scrollListTo(0);" in idx


# --- 6) 유지 필수 기능: sticky 헤더·종료·Setup 자동 업데이트 ---------------------

def test_sticky_header_quit_and_installed_updater_regressions():
    html = frontend_source(BASE)
    assert ".topwrap{position:sticky;top:0;z-index:60" in html
    for token in ('id="btnQuit"', 'id="btnUpdateCheck"', 'id="pillVersion"',
                  'fetch("/api/quit"', "updateAutoInstall", "function startUpdateInstall()",
                  'd.state === "ready"', "doUpdateRestart()"):
        assert token in html, token
    src = backend_source(BASE)   # v2.4.2 #20: 종료·업데이트 라우트는 app2/routes/
    assert 'u.path == "/api/quit":' in src and "schedule_server_shutdown()" in src
    assert "installed_by_setup" in src or ".installed-by-setup" in src
    # v2.4.2 #20: 설치형 자산 이름(Updater)은 app2/updater.py 로 옮겼다.
    upd = (BASE / "app2" / "updater.py").read_text(encoding="utf-8")
    assert "Play-Recoder-Setup-v" in upd


# --- 7) 버전 통일 ---------------------------------------------------------------

def test_version_2_4_0_unified():
    assert server.APP_VERSION == "2.4.2"
    root = Path(server.BASE)
    for rel in ("app/application.py", "app/bootstrap.py",
                "installer/Play-Recoder.iss", "README.md"):
        assert "2.4.2" in (root / rel).read_text(encoding="utf-8"), rel
    assert 'PLAYRECODER_VERSION", "2.4.2"' in (root / "server.py").read_text(encoding="utf-8")
    assert "2.4.2" in _index_only()
    assert "2.4.2" in _js("switcher-state.js")
