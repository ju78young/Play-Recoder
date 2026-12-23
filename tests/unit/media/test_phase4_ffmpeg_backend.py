"""Phase 4 단위 시험 — FFmpeg 명령 빌더·경로 어댑터(fail-closed)와 v2.2.8 회귀."""
import pytest

import server
from app.media import ffmpeg_backend as fb

STD = fb.program_standard("1080i59.94")


def _raw_decoder(std, info, has_audio, audio_mode="auto", port=0,
                 input_args=None, deinterlace=False):
    raw = server.RawDecoder(
        "test", input_args or ["-threads", "2", "-i", "/x.mp4"], std,
        has_audio=has_audio, info=info, audio_mode=audio_mode)
    raw.deinterlace = deinterlace
    raw.audio_port = port
    return raw


def test_program_standards_match_server_values():
    assert fb.PROGRAM_STANDARDS == server.PROGRAM_STANDARDS
    for name, std in fb.PROGRAM_STANDARDS.items():
        assert fb.program_standard(name) == server.program_standard(name)
        assert fb.program_frame_bytes(std) == server.program_frame_bytes(std)
    assert fb.program_frame_bytes(STD) == 4147200
    assert fb.AUDIO_RATE == server.AUDIO_RATE == 48000
    assert fb.AUDIO_TRACK_MODES == server.AUDIO_TRACK_MODES


def test_program_samples_and_audio_samples_to_send_match_server():
    sstd = server.program_standard("1080i59.94")
    sent_server = 0
    sent_media = 0
    for n in list(range(0, 300)) + [1000, 5000, 17981, 17982]:
        assert fb.program_samples(STD, n) == server.program_samples(sstd, n)
        assert fb.program_samples(STD, n) in (1601, 1602)
    for n in range(0, 600):
        cs, sent_server = server.audio_samples_to_send(sstd, n, sent_server)
        cm, sent_media = fb.audio_samples_to_send(STD, n, sent_media)
        assert (cm, sent_media) == (cs, sent_server)
        assert cm in (1601, 1602)


def test_audio_filter_chain_matches_server():
    cases = [
        ({}, "auto"),
        ({"audio_tracks": []}, "auto"),
        ({"audio_tracks": [{"channels": 2}]}, "auto"),
        ({"audio_tracks": [{"channels": 1}, {"channels": 1}]}, "auto"),
        ({"audio_tracks": [{"channels": 1}, {"channels": 1}]}, "mono12"),
        ({"audio_tracks": [{"channels": 1}, {"channels": 1}]}, "downmix"),
        ({"audio_tracks": [{"channels": 1}, {"channels": 2}]}, "auto"),
    ]
    for info, mode in cases:
        assert fb.audio_filter_chain(info, mode) == \
            server.audio_filter_chain(info, mode)
    assert fb.audio_filter_chain(
        {"audio_tracks": [{"channels": 1}, {"channels": 1}]},
        "auto") == ("[0:a:0][0:a:1]amerge=inputs=2", True)


def test_video_filter_chain_matches_server():
    sstd = server.program_standard("1080i59.94")
    cases = [
        ({}, False),
        ({"field_order": "progressive", "width": 1280, "height": 720}, False),
        ({"field_order": "tt", "width": 1920, "height": 1080,
          "fps": "30000/1001"}, False),
        ({"field_order": "bb", "width": 1440, "height": 1080,
          "fps": "30000/1001"}, False),
        ({"field_order": "tt", "width": 1920, "height": 1080,
          "fps": "30000/1001"}, True),
        ({"field_order": "tt", "width": 1280, "height": 720,
          "fps": "60/1"}, False),
    ]
    for info, deint in cases:
        raw = _raw_decoder(sstd, info, False, deinterlace=deint)
        assert fb.video_filter_chain(STD, info, deinterlace=deint) == \
            raw.video_filter()
    # 1080i ↔ 1080i 같은 필드레이트는 디인터레이스 없이 통과
    assert fb.is_interlaced_passthrough(
        STD, {"field_order": "tt", "fps": "30000/1001"}) is True
    assert fb.should_deinterlace_source(
        STD, {"field_order": "tt", "fps": "30000/1001"}) is False
    assert fb.should_deinterlace_source(
        STD, {"field_order": "tt", "fps": "25/1"}) is True


def test_raw_decoder_command_matches_server_command():
    sstd = server.program_standard("1080i59.94")
    input_args = fb.clip_decoder_args("/clips/a.mxf", 2.5, 10.0)
    cases = [
        ({"audio_tracks": [{"channels": 1}, {"channels": 1}],
          "field_order": "tt", "width": 1920, "height": 1080,
          "fps": "30000/1001"}, True, "auto", False),
        ({"field_order": "progressive", "width": 1280, "height": 720},
         True, "auto", True),
        ({}, True, "downmix", False),
        ({"field_order": "progressive"}, False, "auto", False),
    ]
    for info, has_audio, mode, deint in cases:
        raw = _raw_decoder(sstd, info, has_audio, audio_mode=mode,
                           port=45678, input_args=input_args,
                           deinterlace=deint)
        expected = raw.build_cmd()
        got = fb.build_raw_decoder_cmd(
            server.FFMPEG, input_args, STD, info=info, has_audio=has_audio,
            audio_mode=mode, audio_port=45678, deinterlace=deint)
        assert got == expected
        assert got[0] == server.FFMPEG
        assert got[-1] == "pipe:1" or "tcp://127.0.0.1:45678" in got
    # 오디오 있음(amerge) → 영상 파이프 + 소리 TCP 두 출력
    cmd = fb.build_raw_decoder_cmd(
        "ffmpeg", input_args, STD,
        info={"audio_tracks": [{"channels": 1}, {"channels": 1}]},
        has_audio=True, audio_port=9999)
    assert "tcp://127.0.0.1:9999" in cmd and "amerge=inputs=2" in \
        cmd[cmd.index("-filter_complex") + 1]


def test_clip_decoder_args_match_server():
    cases = [("/a.mp4", 0.0, None), ("/a.mp4", 0.0, 5.0),
             ("/a.mp4", 2.0, 5.0), ("/a.mp4", 1.234, 1.2341),
             ("/a.mp4", 12.5, 10.0)]
    for path, start, end in cases:
        assert fb.clip_decoder_args(path, start, end) == \
            server.clip_decoder_args(path, start, end)


def test_ffmpeg_backend_available_and_fail_closed(tmp_path):
    ok = fb.FFmpegBackend(which=lambda name: True)
    assert ok.available() is True
    assert ok.require_available() is True
    st = ok.status()
    assert st["available"] is True and st["hardware_required"] is False

    missing = fb.FFmpegBackend(which=lambda name: False)
    assert missing.available() is False
    with pytest.raises(fb.FFmpegUnavailableError) as exc:
        missing.require_available()
    assert "HARDWARE_REQUIRED" in str(exc.value)
    st2 = missing.status()
    assert st2["available"] is False and st2["hardware_required"] is True
    assert "HARDWARE_REQUIRED" in st2["message"]

    # 빈 문자열·없는 경로도 실패(예외 없이)로 처리한다
    assert fb.FFmpegBackend(ffmpeg="", which=lambda n: True).available() is False
    assert fb.FFmpegBackend(ffmpeg=str(tmp_path / "no-ffmpeg"),
                            which=lambda n: True).available() is False
    # 실제 파일 경로는 존재 여부로 판단
    fake = tmp_path / "ffmpeg"
    fake.write_bytes(b"x")
    probe = tmp_path / "ffprobe"
    probe.write_bytes(b"x")
    by_path = fb.FFmpegBackend(ffmpeg=str(fake), ffprobe=str(probe))
    assert by_path.available() is True


def test_ffmpeg_backend_probe_and_which_exception_is_isolated(tmp_path):
    def boom(_name):
        raise RuntimeError("which 실패")

    b = fb.FFmpegBackend(which=boom)
    assert b.available() is False

    b2 = fb.FFmpegBackend(which=lambda n: True,
                          probe_fn=lambda path: {"path": str(path)})
    assert b2.probe("/x.mp4") == {"path": "/x.mp4"}
    b3 = fb.FFmpegBackend(which=lambda n: True,
                          probe_fn=lambda path: (_ for _ in ()).throw(
                              RuntimeError("probe 실패")))
    assert b3.probe("/x.mp4") is None
    assert fb.FFmpegBackend(which=lambda n: True).probe("/x.mp4") is None


def test_parse_frame_rate_matches_server():
    for value in ("30000/1001", "60/1", "25", "", None, "0/0", "bad"):
        assert fb.parse_frame_rate(value) == server.parse_frame_rate(value)
