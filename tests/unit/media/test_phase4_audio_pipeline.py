"""Phase 4 단위 시험 — 오디오 샘플 누적 보정·립싱크 계측·단일 소유권·중복 차단."""
import struct

import server
from app.media import audio_pipeline as ap

from app.media.ffmpeg_backend import program_standard

STD = program_standard("1080i59.94")
AUDIO_RATE = 48000
BYTES_PER_SAMPLE = 4


class FakeClock:
    def __init__(self, t=100.0):
        self.t = float(t)

    def __call__(self):
        return self.t

    def advance(self, delta):
        self.t += float(delta)
        return self.t


def test_ten_minute_2997fps_sample_accumulation_drift_within_one_sample():
    """29.97fps(30000/1001)·48000Hz 10분(17,982프레임)×2 시뮬레이션 드리프트."""
    clock = ap.AudioSampleClock(STD)
    frames = 17982 * 2
    total = 0
    counts = set()
    for i in range(frames):
        count, ok, reason = clock.next_frame(i)
        assert ok, (i, reason)
        assert count in (1601, 1602)
        counts.add(count)
        total += count
        if i % 1000 == 0 or i == frames - 1:
            # 누적 오차 0~1샘플 이내 (반올림 보정이라 실제로는 ±0.5 이내)
            assert abs(clock.drift_samples()) <= 1.0, (i, clock.drift_samples())
            assert clock.rounded_drift_samples() == 0
    assert counts == {1601, 1602}
    ideal = frames * AUDIO_RATE * STD["den"] / STD["num"]
    assert abs(total - ideal) <= 1.0
    assert total == round(ideal)
    assert clock.sent_samples == total
    # 보정 없이 매 프레임 1601 샘플로 고정했을 때와 비교(보정이 실제로 일하는지)
    naive = frames * 1601
    assert abs(naive - ideal) > 10000
    snap = clock.snapshot()
    assert snap["clock"] == "time.monotonic"
    assert snap["frames"] == frames
    assert snap["samples_sent"] == total
    assert abs(snap["drift_samples"]) <= 1.0
    assert snap["last_frame_samples"] in (1601, 1602)


def test_ten_minute_audio_pipeline_publish_frame_drift_and_lipsync():
    """AudioPipeline 으로 17,982프레임 실제 게시: 정확한 바이트 수·립싱크."""
    clock = FakeClock()
    pipe = ap.AudioPipeline(STD, clock=clock)
    ok, reason = pipe.prepare("playout")
    assert ok, reason
    big = b"\x01\x02\x00\x00" * 1602
    total = 0
    for i in range(17982):
        clock.advance(STD["den"] / STD["num"])
        res = pipe.publish_frame(i, chunk=big)
        assert res["ok"], (i, res)
        assert res["samples"] in (1601, 1602)
        assert len(res["data"]) == res["samples"] * BYTES_PER_SAMPLE
        assert res["bytes"] == len(res["data"])
        total += res["samples"]
    ideal = 17982 * AUDIO_RATE * STD["den"] / STD["num"]
    assert abs(total - ideal) <= 1.0
    assert total == 28799971
    drift = pipe.drift_snapshot()
    assert abs(drift["drift_samples"]) <= 1.0
    assert drift["rounded_drift_samples"] == 0
    assert drift["samples_sent"] == total
    ls = pipe.lipsync.snapshot()
    assert ls["clock"] == "time.monotonic"
    assert ls["measurements"] == 17982
    assert ls["max_abs_drift_samples"] <= 1.0
    assert ls["max_abs_offset_ms"] <= 0.05
    assert pipe._counters["frames"] == 17982
    # 단조 시계 타임스탬프가 증가했다
    assert ls["last"]["timestamp"] > ls["history"][0]["timestamp"] - 1e-9


def test_audio_clock_blocks_duplicate_and_out_of_order_frames():
    clock = ap.AudioSampleClock(STD)
    assert clock.next_frame(0)[0] == 1602
    cnt, ok, reason = clock.next_frame(0)
    assert (cnt, ok, reason) == (0, False, "duplicate_frame")
    cnt, ok, reason = clock.next_frame(-1)
    assert (cnt, ok, reason) == (0, False, "out_of_order_frame")
    assert clock.next_frame(1) [0] == 1601
    cnt, ok, reason = clock.next_frame(1)
    assert (cnt, ok, reason) == (0, False, "duplicate_frame")
    snap = clock.snapshot()
    assert snap["counters"]["duplicate_blocked"] == 2
    assert snap["counters"]["out_of_order_blocked"] == 1
    assert clock.sent_samples == 3203


def test_audio_pipeline_exact_sample_bytes_padding_and_trimming():
    pipe = ap.AudioPipeline(STD)
    assert pipe.prepare("playout") == (True, "")
    # 0번 프레임: 1602 샘플 × 4바이트 = 6408바이트. 짧게 주면 무음으로 채운다.
    r0 = pipe.publish_frame(0, b"\x01\x00" * 10)
    assert r0["ok"] and r0["samples"] == 1602
    assert len(r0["data"]) == 1602 * 4 == 6408
    assert r0["data"][:20] == b"\x01\x00" * 10
    assert r0["data"][20:] == b"\x00" * (6408 - 20)
    # 1번 프레임: 1601 샘플 = 6404바이트. 길게 주면 정확히 잘라낸다.
    r1 = pipe.publish_frame(1, b"\x02" * 9000)
    assert r1["ok"] and r1["samples"] == 1601
    assert len(r1["data"]) == 6404 and r1["data"] == b"\x02" * 6404
    # 2번 프레임: 소스가 없으면 무음으로 채운다.
    r2 = pipe.publish_frame(2, None)
    assert r2["ok"] and r2["samples"] in (1601, 1602)
    assert r2["data"] == b"\x00" * (r2["samples"] * 4)
    c = pipe._counters
    assert c["short_padded"] == 1 and c["trimmed"] == 1
    assert c["silence_frames"] == 1
    assert c["samples"] == 1602 + 1601 + r2["samples"]


def test_audio_pipeline_single_ownership_and_duplicate_output_blocked():
    """오디오 단일 소유권·중복 송출 0건·소유자만 해제."""
    pipe = ap.AudioPipeline(STD)
    # 준비 전에는 아무도 송출할 수 없다(fail-closed)
    blocked = pipe.publish_frame(0)
    assert blocked["ok"] is False and blocked["reason"] == "audio_not_prepared"
    assert pipe.prepare("playout") == (True, "")
    assert pipe.owns_audio("playout") and pipe.owns_audio("intruder") is False
    # 두 번째 소유자는 거부된다
    ok, reason = pipe.prepare("intruder")
    assert ok is False and reason == "audio_owner_conflict"
    assert pipe.publish_frame(0, owner="intruder")["reason"] == "not_audio_owner"
    assert pipe.stop("intruder") == (False, "not_audio_owner")
    assert pipe.owner == "playout"
    # 정상 송출 1건
    r0 = pipe.publish_frame(0)
    assert r0["ok"]
    # 같은 프레임 재송출은 차단(오디오 중복 송출 0건)
    dup = pipe.publish_frame(0)
    assert dup["ok"] is False and dup["reason"] == "duplicate_frame"
    assert pipe.publish_frame(0, owner="playout")["reason"] == "duplicate_frame"
    r1 = pipe.publish_frame(1)
    assert r1["ok"]
    old = pipe.publish_frame(0)
    assert old["ok"] is False and old["reason"] == "out_of_order_frame"
    c = pipe._counters
    assert c["frames"] == 2
    assert c["duplicate_blocked"] == 2
    assert c["out_of_order_blocked"] == 1
    assert c["owner_conflicts"] == 1
    assert c["not_owner_blocked"] == 2
    assert pipe.drift_snapshot()["samples_sent"] == r0["samples"] + r1["samples"]
    # 해제 후에는 새 소유자가 받을 수 있고, 기존 소유자는 더 못 보낸다
    assert pipe.stop("playout") == (True, "")
    assert pipe.owner is None
    assert pipe.publish_frame(2)["reason"] == "audio_not_prepared"
    assert pipe.prepare("intruder") == (True, "")
    assert pipe.owns_audio("intruder")
    assert pipe.publish_frame(2, owner="playout")["reason"] == "not_audio_owner"


def test_audio_pipeline_reads_source_adapter_with_fail_closed_padding():
    class Source:
        def __init__(self, fail=False):
            self.calls = []
            self.fail = fail

        def take_audio(self, samples, timeout=0.025):
            self.calls.append(samples)
            if self.fail:
                raise RuntimeError("디코더 끊김")
            return b"\x05\x00" * 4        # 턱없이 짧은 조각

    pipe = ap.AudioPipeline(STD)
    src = Source()
    pipe.set_source(src)
    pipe.prepare("playout")
    r = pipe.publish_frame(0)
    assert r["ok"] and r["samples"] == 1602
    assert len(r["data"]) == 1602 * 4
    assert src.calls == [1602]
    assert pipe._counters["source_reads"] == 1
    assert pipe._counters["short_padded"] == 1
    # 소스 예외는 밖으로 던지지 않고 무음으로 이어간다(fail-closed)
    pipe.set_source(Source(fail=True))
    r2 = pipe.publish_frame(1)
    assert r2["ok"] and len(r2["data"]) == r2["samples"] * 4
    assert r2["data"] == b"\x00" * (r2["samples"] * 4)


def test_lipsync_tracker_uses_monotonic_clock_and_measures_offset():
    clock = FakeClock(500.0)
    tr = ap.LipsyncTracker(STD, clock=clock, history_limit=4)
    rec0 = tr.note(0, 1602)
    assert rec0["timestamp"] == 500.0
    assert abs(rec0["drift_samples"]) <= 0.5
    assert abs(rec0["offset_ms"]) <= 0.02
    clock.advance(0.033367)
    rec1 = tr.note(1, 3203)
    assert rec1["timestamp"] == clock.t
    assert rec1["timestamp"] > rec0["timestamp"]
    assert abs(rec1["drift_samples"]) <= 0.5
    assert abs(rec1["offset_ms"]) <= 0.02
    # 오디오가 1샘플 부족하게 도착하면 오프셋·드리프트로 잡힌다
    clock.advance(0.033367)
    rec2 = tr.note(2, 4804)
    assert rec2["drift_samples"] < 0 and abs(rec2["drift_samples"]) <= 1.0
    assert rec2["offset_ms"] < 0
    snap = tr.snapshot()
    assert snap["clock"] == "time.monotonic"
    assert snap["measurements"] == 3
    assert snap["max_abs_drift_samples"] <= 1.0
    assert snap["max_abs_offset_ms"] <= 0.05
    # 시계가 거꾸로 가도 타임스탬프는 단조(감소하지 않음)
    rec3 = tr.note(3, 6405, timestamp=100.0)
    assert rec3["timestamp"] == rec2["timestamp"]
    # history_limit 적용
    assert len(tr.snapshot()["history"]) == 4
    tr.reset()
    assert tr.snapshot()["measurements"] == 0 and tr.snapshot()["last"] is None


def test_audio_pipeline_snapshot_is_json_serializable_and_reports_clock():
    import json
    clock = FakeClock()
    pipe = ap.AudioPipeline(STD, clock=clock)
    pipe.prepare("playout")
    for i in range(5):
        clock.advance(STD["den"] / STD["num"])
        pipe.publish_frame(i)
    snap = pipe.snapshot()
    json.dumps(snap)
    assert snap["clock"] == "time.monotonic"
    assert snap["owner"] == "playout" and snap["active"] is True
    assert snap["lipsync"]["clock"] == "time.monotonic"
    assert snap["drift"]["samples_sent"] == 5 * 1601 + 3   # 1602 3번, 1601 2번
    assert snap["drift"]["rounded_drift_samples"] == 0


def test_audio_helpers_match_server_v22_8():
    pcm = b"".join(struct.pack("<hh", 1000 * (i % 5), -2000 * (i % 3))
                   for i in range(4000))
    assert ap.silence(10) == server.silence(10)
    assert ap.audio_peak_dbfs(pcm) == server.audio_peak_dbfs(pcm)
    assert ap.audio_peak(pcm) == server.audio_peak(pcm)
    assert ap.audio_peak_dbfs(b"") == server.audio_peak_dbfs(b"")
    old = b"\x10\x00" * 8000
    new = b"\x20\x00" * 8000
    assert ap.crossfade_audio(old, new) == server.crossfade_audio(old, new)
    assert ap.crossfade_audio(b"", new) == server.crossfade_audio(b"", new)
