"""Phase 4 단위 시험 — MediaPipeline(준비/시작/확인/정지·fail-closed·HARDWARE_REQUIRED)."""
import json

from app.media import (
    FFmpegBackend,
    MediaPipeline,
    NullDecoderFactory,
    NullDecoder,
)
from app.media.decoder import CallableDecoderFactory, DecoderSpec
from app.media.ffmpeg_backend import program_frame_bytes, program_standard

STD = program_standard("1080i59.94")
AVAILABLE = lambda: FFmpegBackend(which=lambda name: True)  # noqa: E731


class FakeClock:
    def __init__(self, t=10.0):
        self.t = float(t)

    def __call__(self):
        return self.t

    def advance(self, delta):
        self.t += float(delta)
        return self.t


def _good_pipeline(**kwargs):
    return MediaPipeline(
        decoder_factory=kwargs.pop("decoder_factory", NullDecoderFactory()),
        backend=kwargs.pop("backend", AVAILABLE()),
        **kwargs)


def test_media_pipeline_prepare_start_step_confirm_and_stop():
    clock = FakeClock()
    sink = []
    mp = _good_pipeline(clock=clock,
                        sink=lambda frame, audio: sink.append((frame, audio)))
    assert mp.available() is True
    assert mp.snapshot()["hardware_required"] is False

    ok, msg = mp.begin({"path": "/v/a.mp4", "name": "a.mp4"}, generation=7,
                       item_id="a.mp4")
    assert (ok, msg) == (True, "")
    assert mp.state == "playing"
    assert mp.video.owner == mp.audio.owner == "playout"
    assert mp.snapshot()["decoder"]["type"] == "NullDecoder"
    assert mp.confirm_output() == (True, "")

    total = 0
    for i in range(30):
        clock.advance(STD["den"] / STD["num"])
        res = mp.step()
        assert res["ok"], (i, res)
        assert res["frame_idx"] == i
        assert res["frame_bytes"] == program_frame_bytes(STD) == 4147200
        assert res["samples"] in (1601, 1602)
        assert res["audio_bytes"] == res["samples"] * 4
        assert res["published"] is True
        assert res["lipsync"]["timestamp"] == clock.t
        total += res["samples"]
    assert total == round(30 * 48000 * 1001 / 30000)
    assert len(sink) == 30
    assert len(sink[0][0]) == 4147200
    assert len(sink[0][1]) == 1602 * 4
    assert mp._counters["frames_out"] == 30

    # 드리프트·립싱크 계측 (단조 시계)
    rep = mp.drift_report()
    assert rep["clock"] == "time.monotonic"
    assert abs(rep["drift"]["drift_samples"]) <= 1.0
    assert rep["drift"]["rounded_drift_samples"] == 0
    assert rep["lipsync"]["clock"] == "time.monotonic"
    assert rep["lipsync"]["measurements"] == 30
    assert rep["lipsync"]["max_abs_offset_ms"] <= 0.05
    assert rep["lipsync"]["max_abs_drift_samples"] <= 1.0

    # 일시정지 중에는 출력 확인이 통과하지 않는다
    assert mp.pause() == (True, "")
    assert mp.state == "paused"
    assert mp.confirm_output() == (False, "media_not_playing")
    paused_step = mp.step()
    assert paused_step["ok"] and paused_step["video_from"] == "hold"
    assert mp.resume() == (True, "")
    assert mp.confirm_output()[0] is True

    ok, _ = mp.stop(owner="playout", reason="stop")
    assert ok is True
    assert mp.state == "stopped"
    assert mp.video.owner is None and mp.audio.owner is None
    assert mp.confirm_stopped() == (True, "")
    # 정지 뒤에는 step·confirm_output 모두 차단
    assert mp.step()["ok"] is False
    assert mp.confirm_output() == (False, "media_stopped")

    snap = mp.snapshot()
    json.dumps(snap)
    for key in ("phase", "available", "hardware_required", "hardware_note",
                "state", "decoder", "video", "audio", "lipsync", "drift",
                "backend", "counters", "clock"):
        assert key in snap
    assert snap["phase"] == "phase4-media"
    assert snap["clock"] == "time.monotonic"
    assert "HARDWARE_REQUIRED" in snap["hardware_note"]


def test_media_pipeline_hardware_required_blocks_confirm_fail_closed():
    """디코더 어댑터·FFmpeg 없음 → HARDWARE_REQUIRED, confirm_output 차단."""
    mp = MediaPipeline()          # decoder_factory 없음
    assert mp.available() is False
    ok, msg = mp.begin({"path": "/v/a.mp4", "name": "a.mp4"})
    assert ok is False and "HARDWARE_REQUIRED" in msg
    assert mp.state == "hardware_required"
    assert mp.confirm_output() == (False, "media_hardware_required")
    assert mp.start() [0] is False
    assert mp.confirm_stopped() == (True, "")
    snap = mp.snapshot()
    assert snap["phase"] == "phase4-media"
    assert snap["hardware_required"] is True
    assert snap["available"] is False
    assert snap["state"] == "hardware_required"
    assert "HARDWARE_REQUIRED" in snap["error"]
    assert snap["counters"]["hardware_required_blocks"] >= 1
    assert snap["counters"]["prepare_failed"] >= 1


def test_media_pipeline_ffmpeg_missing_is_hardware_required():
    mp = MediaPipeline(decoder_factory=NullDecoderFactory(),
                       backend=FFmpegBackend(which=lambda name: False))
    assert mp.available() is False
    ok, msg = mp.begin({"path": "/v/a.mp4"})
    assert ok is False and "HARDWARE_REQUIRED" in msg
    assert mp.confirm_output() == (False, "media_hardware_required")
    assert mp.snapshot()["backend"]["available"] is False
    assert mp.snapshot()["backend"]["hardware_required"] is True


def test_media_pipeline_decoder_factory_failure_is_isolated():
    class BoomFactory:
        def create(self, spec):
            raise RuntimeError("팩토리 고장")

    mp = MediaPipeline(decoder_factory=BoomFactory(), backend=AVAILABLE())
    assert mp.available() is True
    ok, msg = mp.prepare({"path": "/v/a.mp4"})
    assert ok is False and "팩토리 고장" in msg
    assert mp.state == "error"
    assert mp.confirm_output() == (False, "media_error")
    snap = mp.snapshot()
    assert snap["decoder"]["failed"] is True
    assert snap["decoder"]["type"] == "FailedDecoderAdapter"
    assert snap["counters"]["decoder_failures"] == 1
    assert mp._counters["prepare_failed"] == 1


def test_media_pipeline_dead_decoder_blocks_confirm_output():
    class DeadDecoder:
        name = "dead"
        eof = False
        frame_bytes = program_frame_bytes(STD)
        frames = []
        audio_buf = bytearray()
        alive = False

        def start(self):
            return True, ""

        def stop(self):
            return None

        def take_frame(self, timeout=0.02):
            return None

        def take_audio(self, samples, timeout=0.025):
            return b"\x00" * (samples * 4)

        def clear_audio(self):
            return None

        def flush(self):
            return None

    mp = MediaPipeline(
        decoder_factory=CallableDecoderFactory(lambda spec: DeadDecoder()),
        backend=AVAILABLE())
    ok, _ = mp.prepare({"path": "/v/a.mp4"})
    assert ok is True
    assert mp.start() == (True, "")
    assert mp.state == "playing"
    assert mp.confirm_output() == (False, "media_decoder_not_alive")
    assert mp._counters["confirm_failed"] == 1
    assert mp.snapshot()["decoder"]["alive"] is False


def test_media_pipeline_audio_single_owner_prevents_second_session():
    mp = _good_pipeline()
    assert mp.begin({"path": "/v/a.mp4"}, item_id="a")[0] is True
    # 이미 오디오·영상 소유자가 있으면 다른 소유자는 거부된다(중복 송출 차단)
    assert mp.audio.prepare("preview") == (False, "audio_owner_conflict")
    assert mp.video.prepare("preview") == (False, "video_owner_conflict")
    assert mp.video.publish(0, mp.video.black_frame(),
                            owner="preview")["reason"] == "not_video_owner"
    assert mp.audio.publish_frame(0, owner="preview")["reason"] == "not_audio_owner"
    assert mp.confirm_output() == (True, "")
    # 같은 프레임 재송출 차단
    assert mp.step()["ok"] is True
    dup = mp.audio.publish_frame(0)
    assert dup["ok"] is False and dup["reason"] == "duplicate_frame"
    assert mp._counters["audio_failures"] == 0
    assert mp.audio._counters["frames"] == 1


def test_media_pipeline_start_without_prepare_and_legacy_observer():
    mp = _good_pipeline()
    ok, _ = mp.start(item=None)
    assert ok is True and mp.state == "playing"
    assert mp.snapshot()["decoder"]["alive"] is True
    assert mp.confirm_output()[0] is True
    mp.stop()
    assert mp.snapshot()["legacy"] is None

    mp2 = MediaPipeline(legacy_observer=lambda: {"source": "ProgramPlayer",
                                                "mode": "stop"})
    assert mp2.snapshot()["legacy"] == {"source": "ProgramPlayer",
                                        "mode": "stop"}

    def boom():
        raise RuntimeError("관찰 실패")

    mp2.set_legacy_observer(boom)
    assert "관찰 실패" in mp2.snapshot()["legacy"]["error"]
    mp2.set_legacy_observer(None)
    assert mp2.snapshot()["legacy"] is None
