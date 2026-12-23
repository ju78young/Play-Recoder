"""Phase 4 단위 시험 — 디코더 인터페이스·어댑터 실패 격리(fail-closed)."""
from app.media import decoder as dec
from app.media.ffmpeg_backend import program_frame_bytes, program_standard

STD = program_standard("1080i59.94")


class FakeRawDecoder:
    """server.RawDecoder 대역(최소 인터페이스)."""

    def __init__(self, *, start=(True, ""), start_raises=False,
                 frame_raises=False, audio_raises=False, frames=None,
                 audio=b"", alive=True):
        self.name = "fake:0"
        self.eof = False
        self.frame_bytes = program_frame_bytes(STD)
        self.frames = list(frames if frames is not None
                           else [b"\x01" * self.frame_bytes])
        self.audio_buf = bytearray(audio)
        self._start = start
        self._start_raises = start_raises
        self._frame_raises = frame_raises
        self._audio_raises = audio_raises
        self._alive = alive
        self.start_calls = 0
        self.stop_calls = 0
        self.flush_calls = 0
        self.clear_calls = 0

    def start(self):
        self.start_calls += 1
        if self._start_raises:
            raise RuntimeError("시작 실패")
        return self._start

    def stop(self):
        self.stop_calls += 1
        self._alive = False

    def take_frame(self, timeout=0.02):
        if self._frame_raises:
            raise RuntimeError("프레임 읽기 실패")
        if not self.frames:
            self.eof = True
            return None
        return self.frames.pop(0)

    def take_audio(self, samples, timeout=0.025):
        if self._audio_raises:
            raise RuntimeError("오디오 읽기 실패")
        need = samples * 4
        data = bytes(self.audio_buf[:need])
        del self.audio_buf[:need]
        if len(data) < need:
            data += b"\x00" * (need - len(data))
        return data

    def clear_audio(self):
        self.clear_calls += 1
        self.audio_buf = bytearray()

    def flush(self):
        self.flush_calls += 1
        self.frames.clear()
        self.audio_buf = bytearray()

    @property
    def alive(self):
        return self._alive


def test_legacy_decoder_adapter_wraps_raw_decoder_interface():
    raw = FakeRawDecoder(audio=b"\x07\x00" * 2000)
    adapter = dec.LegacyDecoderAdapter(raw, dec.DecoderSpec(name="clip"))
    assert adapter.start() == (True, "")
    assert adapter.started and adapter.alive is True
    assert isinstance(adapter, dec.FrameSource)
    assert isinstance(adapter, dec.AudioSource)
    frame = adapter.take_frame()
    assert len(frame) == raw.frame_bytes
    assert adapter.take_frame() is None and adapter.eof is True
    audio = adapter.take_audio(1602)
    assert len(audio) == 1602 * 4 and audio[:2] == b"\x07\x00"
    assert adapter.take_audio(0) == b""
    adapter.flush()
    assert raw.flush_calls == 1
    adapter.clear_audio()
    assert raw.clear_calls == 1
    st = adapter.status()
    assert st["type"] == "LegacyDecoderAdapter"
    assert st["frames_taken"] == 1
    assert st["audio_samples_taken"] == 1602
    assert st["failed"] is False and st["error"] == ""
    assert adapter.stop() == True
    assert raw.stop_calls == 1
    assert adapter.alive is False
    # stop 뒤 읽기는 None/빈 값 (예외 없음)
    assert adapter.take_frame() is None and adapter.take_audio(10) == b""


def test_legacy_decoder_adapter_isolates_start_failure():
    raw = FakeRawDecoder(start_raises=True)
    adapter = dec.LegacyDecoderAdapter(raw)
    ok, msg = adapter.start()
    assert ok is False and "시작 실패" in msg
    assert adapter.failed is True and adapter.error == msg
    assert adapter.alive is False
    assert adapter.take_frame() is None
    assert adapter.take_audio(100) == b""
    # 다시 시작해도 실패(fail-closed 상태 유지)
    assert adapter.start()[0] is False
    st = adapter.status()
    assert st["failed"] is True and st["alive"] is False


def test_legacy_decoder_adapter_returns_false_when_start_reports_failure():
    adapter = dec.LegacyDecoderAdapter(FakeRawDecoder(start=(False, "ffmpeg 없음")))
    ok, msg = adapter.start()
    assert (ok, msg) == (False, "ffmpeg 없음")
    assert adapter.status()["failed"] is True


def test_legacy_decoder_adapter_isolates_midstream_read_errors():
    raw = FakeRawDecoder(frame_raises=True)
    adapter = dec.LegacyDecoderAdapter(raw)
    adapter.start()
    assert adapter.take_frame() is None
    assert adapter.failed is True
    assert "프레임 읽기 실패" in adapter.error
    assert adapter.alive is False
    assert adapter.status()["failed"] is True

    raw2 = FakeRawDecoder(audio_raises=True)
    adapter2 = dec.LegacyDecoderAdapter(raw2)
    adapter2.start()
    assert adapter2.take_audio(1602) == b""
    assert adapter2.failed is True and "오디오 읽기 실패" in adapter2.error


def test_open_decoder_factory_failure_isolation():
    class BoomFactory:
        def create(self, spec):
            raise RuntimeError("팩토리 고장")

    adapter, err = dec.open_decoder(BoomFactory(), dec.DecoderSpec(name="a.mp4"))
    assert isinstance(adapter, dec.FailedDecoderAdapter)
    assert adapter.failed is True and adapter.alive is False
    assert "팩토리 고장" in err and "decoder_factory_error" in err
    assert adapter.start()[0] is False
    assert adapter.take_frame() is None and adapter.take_audio(10) == b""
    adapter.flush()
    adapter.clear_audio()
    assert adapter.stop() is True
    st = adapter.status()
    assert st["failed"] is True and st["alive"] is False
    assert adapter.error == err

    a2, e2 = dec.open_decoder(None, dec.DecoderSpec(name="b"))
    assert isinstance(a2, dec.FailedDecoderAdapter) and e2 == "decoder_factory_missing"
    a3, e3 = dec.open_decoder(lambda spec: None, dec.DecoderSpec(name="c"))
    assert isinstance(a3, dec.FailedDecoderAdapter) and e3 == "decoder_factory_returned_none"
    a4, e4 = dec.open_decoder("not-callable", dec.DecoderSpec(name="d"))
    assert isinstance(a4, dec.FailedDecoderAdapter) and e4.startswith("decoder_factory_error")


def test_open_decoder_wraps_raw_and_passes_through_adapters():
    raw = FakeRawDecoder()
    factory = dec.CallableDecoderFactory(lambda spec: raw, name="fake")
    adapter, err = dec.open_decoder(factory, dec.DecoderSpec(name="clip.mp4",
                                                           std=STD))
    assert err == ""
    assert isinstance(adapter, dec.LegacyDecoderAdapter)
    assert adapter.spec.name == "clip.mp4"
    assert adapter.start() == (True, "")
    nd = dec.NullDecoderFactory(max_frames=3)
    a2, e2 = dec.open_decoder(nd, dec.DecoderSpec(name="null", std=STD))
    assert e2 == "" and isinstance(a2, dec.NullDecoder)


def test_null_decoder_simulates_frames_and_exact_audio_samples():
    d = dec.NullDecoder("sim", std=STD, max_frames=2)
    assert d.start() == (True, "")
    assert d.alive is True
    f = d.take_frame()
    assert len(f) == 4147200 and d.take_frame() is not None
    assert d.take_frame() is None and d.eof is True
    audio = d.take_audio(1602)
    assert len(audio) == 1602 * 4 and audio == b"\x00" * (1602 * 4)
    st = d.status()
    assert st["type"] == "NullDecoder"
    assert st["simulated"] is True and st["frames_taken"] == 2
    assert st["audio_samples_taken"] == 1602
    d.stop()
    assert d.alive is False and d.take_frame() is None
    assert d.take_audio(10) == b""
