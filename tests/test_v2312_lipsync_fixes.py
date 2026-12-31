"""v2.3.12: 립싱크 핵심 4종 수정 회귀 시험.

1) 영상 필터에 setpts=PTS-STARTPTS (progressive·interlaced 통과·BFF·yadif 모두)
2) RawDecoder._audio_late 락 보호·초기화(clear_audio/flush)
3) _read_audio(수신 스레드) 버퍼 초과 드롭 바이트 누적 추적
4) audio_delay_ms(±200ms) 설정·클램핑·0ms 무변동·±적용 + av_offset_ms·audio_late_ms·
   audio_dropped_bytes 상태 노출
"""
import array
import json
import os
import subprocess
import sys
import threading
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

import server
from frontend_bundle import frontend_source
from app.media import ffmpeg_backend as fb


# ---------------------------------------------------------------- 1) setpts
def test_video_filter_has_setpts_in_progressive_and_interlaced():
    std = server.program_standard("1080i59.94")
    prog = {"field_order": "progressive", "width": 1280, "height": 720,
            "fps": "30000/1001"}
    dec = server.RawDecoder("t", ["-i", "x"], std, has_audio=False, info=prog)
    vf = dec.video_filter()
    assert vf.startswith("setpts=PTS-STARTPTS,")
    assert vf.index("setpts=PTS-STARTPTS") < vf.index("fps=30000/1001")
    # 기존 필터는 그대로 남는다
    assert "scale=1920:1080" in vf and "pad=1920:1080" in vf
    assert "setsar=1" in vf and "format=uyvy422" in vf

    # 1080i 통과(TFF): yadif 없이 setpts + setsar + format
    inter = {"field_order": "tt", "width": 1920, "height": 1080,
             "fps": "30000/1001", "audio_tracks": []}
    dec_i = server.RawDecoder("t", ["-i", "x"], std, has_audio=False, info=inter)
    vf_i = dec_i.video_filter()
    assert vf_i.startswith("setpts=PTS-STARTPTS,")
    assert "yadif" not in vf_i and "setsar=1" in vf_i

    # BFF: setfield=bff,fieldorder=tff 보다 앞에 setpts
    bff = dict(inter, field_order="bb")
    dec_b = server.RawDecoder("t", ["-i", "x"], std, has_audio=False, info=bff)
    vf_b = dec_b.video_filter()
    assert vf_b.startswith("setpts=PTS-STARTPTS,setfield=bff,fieldorder=tff,")

    # 디인터레이스(yadif) 분기에도 setpts 가 맨 앞
    dec_y = server.RawDecoder("t", ["-i", "x"], std, has_audio=False,
                              info=dict(inter, fps="25/1"))
    dec_y.deinterlace = True
    vf_y = dec_y.video_filter()
    assert vf_y.startswith("setpts=PTS-STARTPTS,yadif=0:-1:0,")

    # filter_complex(영상+소리) 와 -vf(소리 없음) 양쪽 명령에 들어간다
    dec_av = server.RawDecoder("t", ["-i", "x"], std, has_audio=True,
                               info=dict(prog, audio_tracks=[{"channels": 2}]))
    dec_av.audio_port = 45678
    cmd = dec_av.build_cmd()
    fc = cmd[cmd.index("-filter_complex") + 1]
    assert "[0:v]setpts=PTS-STARTPTS," in fc
    assert "asetpts=PTS-STARTPTS[a]" in fc
    dec_v = server.RawDecoder("t", ["-i", "x"], std, has_audio=False, info=prog)
    vcmd = dec_v.build_cmd()
    assert vcmd[vcmd.index("-vf") + 1].startswith("setpts=PTS-STARTPTS,")

    # app/media 의 같은 필터 사슬도 서버와 똑같이 맞춘다
    assert fb.video_filter_chain(std, prog) == vf
    assert fb.video_filter_chain(std, inter) == vf_i
    assert fb.video_filter_chain(std, bff) == vf_b
    assert fb.video_filter_chain(std, dict(inter, fps="25/1"), deinterlace=True) == vf_y


# ------------------------------------------------- 2) _audio_late 락·리셋
class _TrackCond(threading.Condition):
    """락을 잡은 깊이를 세는 조건변수 (락 밖 갱신을 잡아낸다)."""

    def __init__(self, lock=None):
        super().__init__(lock)
        self.depth = 0

    def __enter__(self):
        result = super().__enter__()
        self.depth += 1
        return result

    def __exit__(self, *args):
        self.depth -= 1
        return super().__exit__(*args)


class _CheckedDecoder(server.RawDecoder):
    @property
    def _audio_late(self):
        return self.__dict__.get("_late_val", 0)

    @_audio_late.setter
    def _audio_late(self, value):
        cond = self.__dict__.get("cond")
        if isinstance(cond, _TrackCond):
            assert cond.depth > 0, "_audio_late 가 self.cond 락 밖에서 바뀌었다"
        self.__dict__["_late_val"] = value


def test_audio_late_is_initialized_locked_and_reset():
    dec = _CheckedDecoder("t", [], server.program_standard())
    assert dec._audio_late == 0                     # __init__ 명시 초기화

    dec.cond = _TrackCond(dec.cond._lock)           # 이제부터 락 보호 검사
    dec._run = True
    dec.eof = False
    # 소리가 모자라 무음으로 때우는 순간: _audio_late 증가가 락 안이어야 한다
    assert len(dec.take_audio(20, timeout=0)) == 80
    assert dec._audio_late == 80

    # clear_audio 는 버퍼와 함께 _audio_late 도 0으로 되돌린다
    dec.clear_audio()
    assert dec._audio_late == 0 and len(dec.audio_buf) == 0

    # flush 도 0으로 되돌린다
    with dec.cond:
        dec._audio_late = 50
    dec.flush()
    assert dec._audio_late == 0

    # 늦게 온 소리는 보정분만큼 버려 다음 구간이 맞는다 (기존 동작 유지)
    dec2 = server.RawDecoder("t2", [], server.program_standard())
    dec2._run = True
    dec2.audio_buf += b"\x01" * 40
    assert len(dec2.take_audio(20, timeout=0)) == 80
    assert dec2._audio_late == 40
    dec2.audio_buf += b"\x02" * 40 + b"\x03" * 80
    assert dec2.take_audio(20, timeout=0) == b"\x03" * 80
    assert dec2._audio_late == 0


# --------------------------------------- 3) 버퍼 초과 드롭 추적
class _FakeConn:
    def __init__(self, chunks):
        self.chunks = list(chunks)
        self.timeout = None
        self.closed = False

    def settimeout(self, t):
        self.timeout = t

    def recv(self, n):
        return self.chunks.pop(0) if self.chunks else b""

    def close(self):
        self.closed = True


class _FakeSrv:
    def __init__(self, conn):
        self.conn = conn

    def accept(self):
        return self.conn, ("127.0.0.1", 0)


def test_audio_overflow_drop_bytes_accumulate_and_show_in_stats():
    dec = server.RawDecoder("t", [], server.program_standard(), has_audio=True)
    dec._run = True
    limit = server.AUDIO_RATE * 4 * 4             # 4초치 (768,000바이트)
    chunk = 65536
    dec._srv = _FakeSrv(_FakeConn([b"\x01" * chunk] * 12 + [b""]))
    dec._accept_audio()                           # b"" 받을 때까지 동기 실행
    dropped = 12 * chunk - limit
    assert dropped == 18432
    assert len(dec.audio_buf) == limit
    assert dec._audio_dropped_bytes == dropped
    st = dec.audio_stats()
    assert st["audio_dropped_bytes"] == dropped
    assert st["audio_dropped_ms"] == round(dropped / 192.0, 1)      # 96.0ms
    assert st["av_offset_ms"] == -st["audio_dropped_ms"]            # 버린 만큼 소리가 앞섬

    # 또 밀리면 누적된다
    dec._srv = _FakeSrv(_FakeConn([b"\x02" * 32768, b""]))
    dec._accept_audio()
    assert dec._audio_dropped_bytes == dropped + 32768
    assert dec.audio_stats()["audio_dropped_bytes"] == dropped + 32768


# ------------------------------- 4) audio_delay_ms 설정·적용·무변동
def _use_settings(monkeypatch, tmp_path):
    monkeypatch.setattr(server, "SETTINGS_FILE", tmp_path / "settings.json")
    monkeypatch.setattr(server, "_LIVE_AUDIO_DELAY_MS", 0)


def test_audio_delay_setting_default_and_clamping(tmp_path, monkeypatch):
    _use_settings(monkeypatch, tmp_path)
    assert server.DEFAULT_SETTINGS["audio_delay_ms"] == 0
    assert server.load_settings()["audio_delay_ms"] == 0
    cases = ((999, 200), (-999, -200), (50, 50), (-50, -50), ("-50", -50),
             (12.6, 13), ("abc", 0), (None, 0), (float("nan"), 0))
    for raw, expected in cases:
        assert server.clamp_audio_delay_ms(raw) == expected, raw
    assert server.save_settings({"audio_delay_ms": 500})["audio_delay_ms"] == 200
    assert server.load_settings()["audio_delay_ms"] == 200
    assert server.current_audio_delay_ms() == 200
    assert server.save_settings({"audio_delay_ms": -500})["audio_delay_ms"] == -200
    assert server.load_settings()["audio_delay_ms"] == -200
    assert server.save_settings({"audio_delay_ms": 0})["audio_delay_ms"] == 0
    assert server.load_settings()["audio_delay_ms"] == 0


def test_settings_api_clamps_audio_delay(tmp_path, monkeypatch):
    _use_settings(monkeypatch, tmp_path)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
    port = srv.server_address[1]
    monkeypatch.setattr(server, "PORT", port)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        def post(payload):
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/settings",
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json",
                         "X-Session-Token": server.SESSION_TOKEN}, method="POST")
            return json.loads(urllib.request.urlopen(req, timeout=5).read())

        d = post({"audio_delay_ms": 9999})
        assert d["ok"] is True and d["audio_delay_ms"] == 200
        d = post({"audio_delay_ms": -9999})
        assert d["ok"] is True and d["audio_delay_ms"] == -200
        g = json.loads(urllib.request.urlopen(
            f"http://127.0.0.1:{port}/api/settings", timeout=5).read())
        assert g["audio_delay_ms"] == -200
        d = post({"audio_delay_ms": "abc"})
        assert d["ok"] is True and d["audio_delay_ms"] == 0
    finally:
        srv.shutdown()
        srv.server_close()


def test_take_audio_delay_0_positive_negative(tmp_path, monkeypatch):
    _use_settings(monkeypatch, tmp_path)
    std = server.program_standard("1080i59.94")
    pat = bytes(range(256)) * 4                 # 1024바이트 무늬

    # --- 0ms: 바이트·흐름이 예전 그대로 (앞 무음·스킵 없음)
    server.save_settings({"audio_delay_ms": 0})
    dec0 = server.RawDecoder("t0", [], std)
    dec0._run = True
    dec0.eof = False
    dec0.audio_buf += pat[:400]
    assert dec0.take_audio(100, timeout=0) == pat[:400]
    assert dec0._audio_delay_prime == 0 and dec0._audio_delay_skip == 0
    assert dec0._frame_capacity() == dec0.buffer_max
    assert dec0.audio_stats()["av_offset_ms"] == 0.0

    # --- +50ms: 50ms = 2400샘플 = 9600바이트 무음을 앞에 채운다
    server.save_settings({"audio_delay_ms": 50})
    dec = server.RawDecoder("tp", [], std)
    dec._run = True
    dec.eof = False
    dec.audio_buf += pat * 4
    first24 = [dec.take_audio(100, timeout=0) for _ in range(24)]   # 24*400=9600
    assert all(c == b"\x00" * 400 for c in first24)
    assert dec.take_audio(100, timeout=0) == (pat * 4)[:400]
    st = dec.audio_stats()
    assert st["audio_delay_ms"] == 50 and st["av_offset_ms"] == 50.0
    assert dec._frame_capacity() == dec.buffer_max          # 양수는 버퍼 그대로

    # --- -50ms: 스트림 앞 9600바이트를 버리고 그 다음부터 낸다
    server.save_settings({"audio_delay_ms": -50})
    decm = server.RawDecoder("tn", [], std)
    decm._run = True
    decm.eof = False
    buf = pat * 40                                            # 40960바이트
    decm.audio_buf += buf
    assert decm.take_audio(100, timeout=0) == buf[9600:10000]
    assert decm._audio_delay_skip == 0
    stm = decm.audio_stats()
    assert stm["audio_delay_ms"] == -50 and stm["av_offset_ms"] == -50.0
    # 음수일 때만 디코더가 그만큼 프레임을 미리 읽는다 (ceil(50/33.37)+1 = 3)
    assert decm._frame_capacity() == decm.buffer_max + 3

    # --- 재생 도중 값 변경: 다음 take_audio 부터 새 값 적용
    server.save_settings({"audio_delay_ms": 100})
    decm.audio_buf += buf
    out = decm.take_audio(100, timeout=0)
    assert out == b"\x00" * 400                              # +100ms 앞 무음 시작
    assert decm.audio_stats()["audio_delay_ms"] == 100
    assert decm._audio_delay_skip == 0


def test_stream_cmd_audio_delay_only_when_nonzero(tmp_path, monkeypatch):
    _use_settings(monkeypatch, tmp_path)
    missing = str(tmp_path / "nofile.mp4")
    server.save_settings({"audio_delay_ms": 0})
    cmd0 = " ".join(server.stream_cmd(missing, 0))
    assert "adelay" not in cmd0 and "atrim=" not in cmd0
    server.save_settings({"audio_delay_ms": 50})
    cmd_p = " ".join(server.stream_cmd(missing, 0))
    assert "adelay=50:all=1" in cmd_p
    server.save_settings({"audio_delay_ms": -50})
    cmd_m = " ".join(server.stream_cmd(missing, 0))
    assert "atrim=start_sample=2400,asetpts=PTS-STARTPTS" in cmd_m


# ------------------------------------- 상태 API 노출
class _StatsDec:
    def audio_stats(self):
        return {"audio_delay_ms": 25, "audio_late_bytes": 960, "audio_late_ms": 5.0,
                "audio_dropped_bytes": 1920, "audio_dropped_ms": 10.0,
                "av_offset_ms": 20.0, "audio_buffered_ms": 33.4, "frames_queued": 1}


def test_program_status_and_os_media_expose_lipsync_metrics(monkeypatch):
    prog = server.ProgramPlayer()
    old_bus = prog.bus
    with prog.lock:
        prog.decoders = {"A": _StatsDec(), "B": None}
        prog.active = "A"
    try:
        st = prog.status()
        assert st["av_offset_ms"] == 20.0
        assert st["audio_late_ms"] == 5.0
        assert st["audio_dropped_bytes"] == 1920
        assert st["audio_delay_ms"] == 25
        assert st["lipsync"]["audio_dropped_ms"] == 10.0
        assert st["lipsync"]["audio_late_bytes"] == 960
    finally:
        prog.bus = old_bus

    # 계측을 못 하는 디코더·디코더 없음도 상태 조회는 0으로 정상
    with prog.lock:
        prog.decoders = {"A": object(), "B": None}
    st2 = prog.status()
    assert st2["av_offset_ms"] == 0.0 and st2["audio_late_ms"] == 0.0
    assert st2["audio_dropped_bytes"] == 0 and st2["lipsync"]["audio_late_bytes"] == 0
    with prog.lock:
        prog.decoders = {"A": None, "B": None}
    st3 = prog.status()
    assert st3["av_offset_ms"] == 0.0 and st3["audio_dropped_bytes"] == 0

    # /api/os/status media.legacy 에도 같은 값이 보인다
    old_decs, old_active = server.PROGRAM.decoders, server.PROGRAM.active
    try:
        with server.PROGRAM.lock:
            server.PROGRAM.decoders = {"A": _StatsDec(), "B": None}
            server.PROGRAM.active = "A"
        media = server._program_media_status()
        assert media["av_offset_ms"] == 20.0
        assert media["audio_late_ms"] == 5.0
        assert media["audio_dropped_bytes"] == 1920
        assert media["audio_delay_ms"] == 25
    finally:
        with server.PROGRAM.lock:
            server.PROGRAM.decoders = old_decs
            server.PROGRAM.active = old_active


def test_settings_ui_has_audio_delay_control():
    html = frontend_source(Path(server.BASE))
    assert 'id="audioDelayMs"' in html and 'id="audioDelayRange"' in html
    assert 'id="btnAudioDelaySave"' in html
    assert 'min="-200" max="200"' in html
    assert "audio_delay_ms:($(\"audioDelayMs\")" in html
    assert "audio_delay_ms: v" in html
    assert "$(\"audioDelayMs\").value = d.audio_delay_ms || 0;" in html
    assert "$(\"audioDelayRange\").value = d.audio_delay_ms || 0;" in html


# ------------------------- 실제 FFmpeg 합성 클립 실측 (회귀)
def _ffmpeg_ready():
    for tool in (server.FFMPEG, server.FFPROBE):
        if not tool:
            return False
        if not (os.path.exists(tool) or server.shutil.which(tool)):
            return False
    return True


def _make_flash_beep_clip(folder):
    """1.0~1.2초 흰 플래시(영상) + 1kHz 비프(소리)가 같은 시각인 3.5초 클립.

    두 번째 클립은 영상 스트림만 +100ms 늦게 시작하는 MKV 다.
    """
    base = folder / "base.mp4"
    subprocess.run([
        server.FFMPEG, "-hide_banner", "-loglevel", "error", "-y",
        "-f", "lavfi", "-i",
        "color=c=black:s=320x180:r=30000/1001:d=3.5,"
        "drawbox=x=0:y=0:w=iw:h=ih:color=white:t=fill:enable='between(t,1.0,1.19)'",
        "-f", "lavfi", "-i",
        "aevalsrc='0.8*sin(2*PI*1000*t)*gte(t,1.0)*lt(t,1.2)':s=48000:d=3.5:c=stereo",
        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
        "-g", "15", "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2",
        str(base)], check=True, timeout=120)
    off = folder / "video_plus100.mkv"
    subprocess.run([
        server.FFMPEG, "-hide_banner", "-loglevel", "error", "-y",
        "-i", str(base), "-itsoffset", "0.1", "-i", str(base),
        "-map", "0:a", "-map", "1:v", "-c", "copy", str(off)], check=True, timeout=120)
    return str(base), str(off)


def _mean_luma_uyvy(frame):
    """UYVY 프레임의 두 번째 바이트(Y) 평균 — numpy 없이 표준 라이브러리만 쓴다(CI는 pytest만 설치)."""
    luma = bytes(frame)[1::2]
    return sum(luma) / len(luma) if luma else 0.0


def _first_loud_left_sample_ms(pcm, threshold=3000, sample_rate=48000):
    """스테레오 16-bit little-endian PCM에서 왼쪽 채널 |값|이 문턱을 넘는 첫 샘플 시각(ms)."""
    data = bytes(pcm)
    samples = array.array("h")
    samples.frombytes(data[: len(data) & ~1])
    if sys.byteorder == "big":
        samples.byteswap()
    for i in range(0, len(samples) - 1, 2):
        v = samples[i]
        if v > threshold or v < -threshold:
            return (i // 2) / float(sample_rate) * 1000.0
    return None


def _measure_first_flash_beep(clip):
    """RawDecoder 로 실제 디코딩한 첫 플래시 프레임/첫 비프 샘플 위치(ms)."""
    std = {"w": 320, "h": 180, "num": 30000, "den": 1001, "setfield": "prog",
           "label": "test"}
    info = server.probe(clip)
    assert info and info.get("audio") and info.get("fps") == "30000/1001"
    dec = server.RawDecoder("probe", server.clip_decoder_args(clip, 0.0, None),
                            std, has_audio=True, info=info)
    dec.deinterlace = server.should_deinterlace_source(std, info)
    ok, err = dec.start()
    assert ok, err
    frames, audio, n = [], bytearray(), 0
    try:
        while n < 200:
            fr = dec.take_frame(0.5)
            if fr is None:
                if dec.eof:
                    break
                continue
            frames.append(_mean_luma_uyvy(fr))
            audio += dec.take_audio(server.program_samples(std, n), timeout=2.0)
            n += 1
        stats = dec.audio_stats()
    finally:
        dec.stop()
    bright = [i for i, m in enumerate(frames) if m > 128]
    assert bright, "플래시 프레임을 찾지 못했습니다"
    flash_ms = bright[0] * (std["den"] / std["num"]) * 1000.0
    beep_ms = _first_loud_left_sample_ms(audio, threshold=3000)
    assert beep_ms is not None, "비프를 찾지 못했습니다"
    return flash_ms, beep_ms, len(frames), stats


def test_ffmpeg_clip_initial_offset_removed_and_delay_shifts(tmp_path, monkeypatch):
    if not _ffmpeg_ready():
        pytest.skip("ffmpeg/ffprobe가 없습니다")
    _use_settings(monkeypatch, tmp_path)
    clips = tmp_path / "clips"
    clips.mkdir()
    base, off = _make_flash_beep_clip(clips)

    # 정상 클립: 플래시와 비프가 같은 시각 (프레임 1장 = 33.4ms 안)
    server.save_settings({"audio_delay_ms": 0})
    f0, b0, n0, _ = _measure_first_flash_beep(base)
    assert abs(f0 - b0) <= 34.0, (f0, b0)

    # 영상이 +100ms 늦게 시작하는 클립: setpts=PTS-STARTPTS 로 초기 오프셋 제거
    # (수정 전에는 플래시가 100ms 뒤 = diff +101ms 였다)
    f1, b1, n1, _ = _measure_first_flash_beep(off)
    assert abs(f1 - b1) <= 34.0, (f1, b1)
    assert abs(n1 - n0) <= 1, (n1, n0)

    # +50ms 딜레이: 비프가 플래시보다 50ms 늦게 (한 프레임 33.4ms 이내 오차)
    server.save_settings({"audio_delay_ms": 50})
    fp, bp, np_, stp = _measure_first_flash_beep(base)
    assert 50.0 - 34.0 <= (bp - fp) <= 50.0 + 34.0, (fp, bp)
    assert stp["audio_delay_ms"] == 50 and stp["av_offset_ms"] == 50.0

    # -50ms 딜레이: 비프가 플래시보다 50ms 빠르게
    server.save_settings({"audio_delay_ms": -50})
    fm, bm, nm, stm = _measure_first_flash_beep(base)
    assert -50.0 - 34.0 <= (bm - fm) <= -50.0 + 34.0, (fm, bm)
    assert stm["audio_delay_ms"] == -50 and stm["av_offset_ms"] == -50.0
