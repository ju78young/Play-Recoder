"""Phase 4 단위 시험 — 영상 파이프라인(프레임 크기 검증·소유권·fallback)."""
import pytest

import server
from app.media.ffmpeg_backend import program_frame_bytes, program_standard
from app.media.video_pipeline import VideoPipeline

STD = program_standard("1080i59.94")


def test_frame_geometry_and_black_frame_match_v22_8_baseline():
    assert program_frame_bytes(STD) == server.program_frame_bytes(
        server.program_standard("1080i59.94")) == 4147200
    pipe = VideoPipeline(STD)
    black = pipe.black_frame()
    assert len(black) == pipe.frame_bytes == 4147200
    assert black == server._black_frame(server.program_standard("1080i59.94"))
    assert pipe.validate_frame(black) == (True, "")
    ok, reason = pipe.validate_frame(b"\x00" * 10)
    assert ok is False and reason.startswith("invalid_frame_size")
    assert pipe.validate_frame(None) == (False, "missing_frame")


def test_publish_validates_frame_size_and_fails_closed():
    sink = []
    pipe = VideoPipeline(STD, sink=lambda frame, audio: sink.append((frame, audio)))
    blocked = pipe.publish(0, pipe.black_frame())
    assert blocked["ok"] is False and blocked["reason"] == "video_not_prepared"
    assert pipe.prepare("playout") == (True, "")
    r0 = pipe.publish(0, pipe.black_frame(), audio=b"aud")
    assert r0["ok"] and r0["bytes"] == 4147200 and r0["published"] is True
    assert len(sink) == 1 and sink[0][1] == b"aud"
    # 크기가 다른 프레임은 게시 급지(fail-closed)
    bad = pipe.publish(1, b"short-frame", audio=b"x")
    assert bad["ok"] is False and bad["reason"].startswith("invalid_frame_size")
    assert bad["published"] is False
    assert len(sink) == 1
    assert pipe._counters["invalid_frames"] == 1
    assert pipe._counters["frames_published"] == 1
    assert pipe.validate_frame(b"short-frame")[0] is False
    # 다음 정상 프레임은 이어서 게시된다
    assert pipe.publish(1, pipe.black_frame())["ok"] is True
    assert len(sink) == 2


def test_video_single_ownership_and_duplicate_index_blocked():
    pipe = VideoPipeline(STD)
    pipe.prepare("playout")
    ok, reason = pipe.prepare("intruder")
    assert ok is False and reason == "video_owner_conflict"
    assert pipe.publish(0, pipe.black_frame(), owner="intruder")["reason"] == \
        "not_video_owner"
    assert pipe.stop("intruder") == (False, "not_video_owner")
    assert pipe.publish(0, pipe.black_frame())["ok"] is True
    dup = pipe.publish(0, pipe.black_frame())
    assert dup["ok"] is False and dup["reason"] == "duplicate_frame"
    old = pipe.publish(-1, pipe.black_frame())
    assert old["ok"] is False and old["reason"] == "out_of_order_frame"
    assert pipe.owns_video("playout") and not pipe.owns_video("intruder")
    assert pipe.stop("playout") == (True, "")
    assert pipe.publish(1, pipe.black_frame())["reason"] == "video_not_prepared"
    assert pipe._counters["duplicate_blocked"] == 2


def test_pull_frame_source_hold_black_and_eof_fallback():
    frame_a = b"\xa5" * program_frame_bytes(STD)
    frame_bad = b"\x00" * 10

    class Source:
        def __init__(self):
            self.out = []
            self.eof = False
            self.alive = True

        def take_frame(self, timeout=0.02):
            if not self.out:
                return None
            return self.out.pop(0)

    pipe = VideoPipeline(STD)
    src = Source()
    # 처음에는 hold 도 없어 black
    frame, info = pipe.pull_frame(0, source=src)
    assert frame is pipe.black_frame() and info["from"] == "black"
    # 정상 프레임 → hold 에 보관
    src.out.append(frame_a)
    frame, info = pipe.pull_frame(1, source=src)
    assert frame is frame_a and info["from"] == "source"
    assert pipe.hold_frame is frame_a
    # 소스가 비면 마지막 정상 프레임(hold) 유지
    frame, info = pipe.pull_frame(2, source=src)
    assert frame is frame_a and info["from"] == "hold"
    # 크기가 잘못된 프레임은 버리고 hold/black 유지
    src.out.append(frame_bad)
    frame, info = pipe.pull_frame(3, source=src)
    assert frame is frame_a and info["from"] == "hold"
    assert pipe._counters["invalid_frames"] == 1
    # EOF 표시
    src.eof = True
    frame, info = pipe.pull_frame(4, source=src)
    assert frame is frame_a and info["from"] == "eof"
    assert pipe._counters["eof_frames"] == 1
    # 소스 예외도 격리
    class Boom:
        eof = False

        def take_frame(self, timeout=0.02):
            raise RuntimeError("디코더 오류")

    frame, info = pipe.pull_frame(5, source=Boom())
    assert frame is frame_a and info["ok"] is True


def test_sink_object_and_sink_error_is_fail_closed():
    class Bus:
        def __init__(self):
            self.pack = None

        def publish(self, frame, audio):
            self.pack = (frame, audio)

    bus = Bus()
    pipe = VideoPipeline(STD, sink=bus)
    pipe.prepare("playout")
    r = pipe.publish(0, pipe.black_frame(), audio=b"a")
    assert r["ok"] and r["published"] is True
    assert bus.pack[1] == b"a" and bus.pack[0] is pipe.black_frame()

    class BrokenSink:
        def publish(self, frame, audio):
            raise RuntimeError("bus 오류")

    pipe2 = VideoPipeline(STD, sink=BrokenSink())
    pipe2.prepare("playout")
    bad = pipe2.publish(0, pipe2.black_frame())
    assert bad["ok"] is False and bad["reason"].startswith("sink_error")
    assert pipe2._counters["sink_errors"] == 1
    # 게시 실패 프레임은 마지막 프레임으로 기록하지 않는다
    assert pipe2._counters["frames_published"] == 0


def test_video_snapshot_is_json_serializable():
    import json
    clock = lambda: 10.0
    pipe = VideoPipeline(STD, clock=clock)
    pipe.prepare("playout", generation=3)
    pipe.publish(0, pipe.black_frame(), audio=b"x")
    snap = pipe.snapshot()
    json.dumps(snap)
    assert snap["name"] == "video_pipeline"
    assert snap["owner"] == "playout" and snap["generation"] == 3
    assert snap["frame_bytes"] == 4147200
    assert snap["fps"] == "30000/1001"
    assert snap["counters"]["frames_published"] == 1
    assert snap["has_hold_frame"] is True
    pipe.reset_session()
    assert pipe.snapshot()["has_hold_frame"] is False
