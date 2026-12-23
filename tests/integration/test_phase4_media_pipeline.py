"""통합 시험 — Phase 4 미디어 파이프라인 ↔ PlayoutEngine ↔ confirm_output."""
import json
import threading
import urllib.request
from http.server import ThreadingHTTPServer

import server
from app.application import BroadcastApplication
from app.bootstrap import reset_application
from app.core.state_manager import State
from app.media import FFmpegBackend, MediaPipeline, NullDecoderFactory
from app.media.decoder import CallableDecoderFactory
from app.media.ffmpeg_backend import program_frame_bytes, program_standard
from app.playback.playout_engine import (
    EVENT_PLAYOUT_MEDIA_FAILED,
    EVENT_PLAYOUT_MEDIA_PREPARED,
    NullPlayoutAdapter,
)

STD = program_standard("1080i59.94")
ITEMS = [
    {"path": "/v/a.mp4", "name": "a.mp4", "duration": 4.0, "item_policy": "hold"},
    {"path": "/v/b.mp4", "name": "b.mp4", "duration": 4.0,
     "item_policy": "auto_next"},
    {"path": "/v/c.mp4", "name": "c.mp4", "duration": 4.0,
     "item_policy": "news_cue"},
]


def _good_media(**kwargs):
    return MediaPipeline(
        decoder_factory=kwargs.pop("decoder_factory", NullDecoderFactory()),
        backend=kwargs.pop("backend", FFmpegBackend(which=lambda n: True)),
        **kwargs)


def _events(app, name):
    return [e for e in app.event_bus.history(limit=200) if e["event"] == name]


def test_playout_engine_media_pipeline_full_flow_through_confirm_output():
    """사용자 명령 → StateManager → PlayoutEngine → MediaPipeline → confirm_output."""
    media = _good_media()
    app = BroadcastApplication(playout_adapter=NullPlayoutAdapter(),
                               media_pipeline=media)
    eng = app.playout_engine
    sm = app.state_manager
    own = app.output_ownership
    assert eng.media_pipeline is media
    eng.load_items(ITEMS)

    snap = app.status_snapshot(sample_resources=False, event_limit=5)
    assert snap["phase"] == "phase2-core"          # Phase 2 호환 값 유지
    assert snap["phase3"] == "phase3-playout"
    assert snap["phase4"] == "phase4-media"
    assert snap["media"]["phase"] == "phase4-media"
    assert snap["media"]["attached"] is True
    assert snap["playout"]["phase4"] == "phase4-media"
    assert snap["playout"]["media"]["phase"] == "phase4-media"

    assert eng.submit_command("LOAD")["routed"] is True
    assert sm.state is State.PREPARING
    assert eng.submit_command("READY")["routed"] is True
    assert sm.state is State.PREVIEW_READY
    assert media.state == "idle"                   # 아직 미디어 준비 전

    res = eng.submit_command("PLAY")
    assert res["routed"] is True and res["fallback"] is False
    assert res["sm"]["ok"] is True
    assert res["sm"]["steps"] == ["receive", "validate_id_generation",
                                  "validate_state", "check_resources",
                                  "cleanup_existing", "execute_command",
                                  "confirm_output", "publish_event"]
    assert sm.state is State.ON_AIR
    assert media.state == "playing"
    assert media.video.owner == media.audio.owner == "playout" == eng.consumer_id
    owners = own.owners()
    assert owners["pgm_video"]["consumer_id"] == "playout"
    assert owners["pgm_audio"]["consumer_id"] == "playout"
    assert eng._counters["media_prepared"] == 1
    assert eng._counters["media_failed"] == 0
    assert _events(app, EVENT_PLAYOUT_MEDIA_PREPARED)

    # 파이프라인으로 프레임을 흘리며 오디오 누적 보정·립싱크 확인
    total = 0
    for i in range(10):
        step = media.step()
        assert step["ok"], step
        assert step["frame_idx"] == i
        assert step["frame_bytes"] == program_frame_bytes(STD)
        assert step["samples"] in (1601, 1602)
        total += step["samples"]
    assert total == round(10 * 48000 * 1001 / 30000)
    drift = media.drift_report()
    assert abs(drift["drift"]["drift_samples"]) <= 1.0
    assert drift["drift"]["rounded_drift_samples"] == 0
    assert drift["lipsync"]["measurements"] == 10
    assert drift["lipsync"]["max_abs_offset_ms"] <= 0.05

    # PAUSE → PAUSED, 미디어도 일시정지(확인은 실패해야 정상)
    res = eng.submit_command("PAUSE")
    assert res["routed"] is True
    assert sm.state is State.PAUSED
    assert media.state == "paused"
    assert media.confirm_output() == (False, "media_not_playing")

    # PLAY(재개) → 미디어 resume 후 다시 ON_AIR
    res = eng.submit_command("PLAY")
    assert res["routed"] is True and sm.state is State.ON_AIR
    assert media.state == "playing"
    assert media.confirm_output()[0] is True

    # STOP → 미디어 정지 + 소유권 해제 확인 후 IDLE
    res = eng.submit_command("STOP")
    assert res["routed"] is True and res["sm"]["ok"] is True
    assert sm.state is State.IDLE
    assert media.state == "stopped"
    assert media.video.owner is None and media.audio.owner is None
    assert media.confirm_stopped() == (True, "")
    owners = own.owners()
    assert owners["pgm_video"] is None and owners["pgm_audio"] is None
    assert not _events(app, EVENT_PLAYOUT_MEDIA_FAILED)


def test_media_hardware_required_blocks_on_air_fail_closed():
    """하드웨어/FFmpeg 없음 → HARDWARE_REQUIRED, ON_AIR 전이 차단·소유권 회수."""
    media = MediaPipeline()                        # 디코더 어댑터 미연결
    app = BroadcastApplication(playout_adapter=NullPlayoutAdapter(),
                               media_pipeline=media)
    eng = app.playout_engine
    sm = app.state_manager
    own = app.output_ownership
    eng.load_items(ITEMS)
    assert eng.submit_command("LOAD")["routed"] is True
    assert eng.submit_command("READY")["routed"] is True
    assert sm.state is State.PREVIEW_READY

    res = eng.submit_command("PLAY")
    assert res["routed"] is False
    assert res["sm"]["ok"] is False
    assert "HARDWARE_REQUIRED" in res["sm"]["reason"]
    assert sm.state is State.PREVIEW_READY     # ON_AIR 로 전이되지 않는다
    assert media.state == "hardware_required"
    assert media.confirm_output() == (False, "media_hardware_required")
    # PGM 소유권은 회수되어 남지 않는다
    assert own.owner("pgm_video") is None and own.owner("pgm_audio") is None
    assert eng._counters["media_hardware_required"] == 1
    assert eng._counters["media_failed"] == 1
    assert _events(app, EVENT_PLAYOUT_MEDIA_FAILED)

    snap = app.status_snapshot(sample_resources=False, event_limit=5)
    assert snap["media"]["attached"] is True
    assert snap["media"]["hardware_required"] is True
    assert snap["media"]["available"] is False
    assert snap["media"]["state"] == "hardware_required"
    assert "HARDWARE_REQUIRED" in snap["media"]["hardware_note"]


def test_media_confirm_failure_when_decoder_dead_blocks_on_air():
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

    media = MediaPipeline(
        decoder_factory=CallableDecoderFactory(lambda spec: DeadDecoder()),
        backend=FFmpegBackend(which=lambda n: True))
    app = BroadcastApplication(playout_adapter=NullPlayoutAdapter(),
                               media_pipeline=media)
    eng = app.playout_engine
    sm = app.state_manager
    own = app.output_ownership
    eng.load_items(ITEMS)
    eng.submit_command("LOAD")
    eng.submit_command("READY")

    res = eng.submit_command("PLAY")
    assert res["routed"] is False
    assert sm.state is State.PREVIEW_READY
    assert sm.snapshot()["last_error"] == "media_decoder_not_alive"
    assert own.owner("pgm_video") is None and own.owner("pgm_audio") is None
    assert eng._counters["media_confirm_failed"] == 1
    # 미디어 실행(executor)은 통과했고 confirm_output 에서 차단됐다
    assert eng._counters["media_prepared"] == 1
    assert _events(app, EVENT_PLAYOUT_MEDIA_PREPARED)


def test_phase4_audio_single_owner_and_zero_duplicate_output_on_air():
    media = _good_media()
    app = BroadcastApplication(playout_adapter=NullPlayoutAdapter(),
                               media_pipeline=media)
    eng = app.playout_engine
    sm = app.state_manager
    eng.load_items(ITEMS)
    eng.submit_command("LOAD")
    eng.submit_command("READY")
    assert eng.submit_command("PLAY")["routed"] is True
    assert sm.state is State.ON_AIR

    for _ in range(5):
        assert media.step()["ok"] is True
    assert media._counters["frames_out"] == 5
    assert media._counters["audio_failures"] == 0
    assert media.audio._counters["frames"] == 5
    assert media.audio._counters["samples"] == round(5 * 48000 * 1001 / 30000)

    # 같은 프레임 재송출 0건 · 다른 소유자(미리보기 등) 오디오/영상 진입 차단
    dup = media.audio.publish_frame(4)
    assert dup["ok"] is False and dup["reason"] == "duplicate_frame"
    assert media.audio.prepare("preview") == (False, "audio_owner_conflict")
    assert media.video.prepare("preview") == (False, "video_owner_conflict")
    assert media.audio._counters["frames"] == 5
    # PGM 오디오 소유자는 단일(playout) 유지
    owners = app.output_ownership.owners()
    assert owners["pgm_audio"]["consumer_id"] == "playout"
    assert owners["pgm_video"]["consumer_id"] == "playout"
    assert media.confirm_output()[0] is True
    # 미리보기 소유권 시도가 PGM 을 바꾸지 못한다
    blocked = app.output_ownership.acquire("pgm_audio", "preview",
                                           engine="preview")
    assert blocked["ok"] is False
    assert app.output_ownership.owners()["pgm_audio"]["consumer_id"] == "playout"


def test_phase3_compat_without_media_pipeline_and_phase4_status_read_only():
    app = BroadcastApplication(playout_adapter=NullPlayoutAdapter())
    eng = app.playout_engine
    sm = app.state_manager
    assert eng.media_pipeline is None          # 기본 조립은 Phase 3 동작 그대로
    eng.load_items(ITEMS)
    eng.submit_command("LOAD")
    eng.submit_command("READY")
    assert eng.submit_command("PLAY")["routed"] is True
    assert sm.state is State.ON_AIR            # 미디어 관문 없이 Phase 3 동작 보존
    assert eng.submit_command("STOP")["routed"] is True
    assert sm.state is State.IDLE

    snap = app.status_snapshot(sample_resources=False, event_limit=5)
    assert snap["phase"] == "phase2-core"
    assert snap["phase3"] == "phase3-playout"
    assert snap["phase4"] == "phase4-media"
    media = snap["media"]
    assert media["phase"] == "phase4-media"
    assert media["attached"] is False
    assert media["hardware_required"] is True
    assert media["available"] is False
    assert "HARDWARE_REQUIRED" in media["hardware_note"]
    json.dumps(snap)                            # /api/os/status 직렬화 가능


class FakeLegacyPlayer:
    """server._ProgramPlayoutAdapter 가 감싸는 최소 ProgramPlayer 대역."""

    def __init__(self):
        self.lock = threading.RLock()
        self.mode = "stop"
        self.items = [{"id": "a", "path": "/v/a.mp4", "name": "a.mp4",
                       "duration": 4.0}]
        self.current = 0
        self.position = 0.0
        self.std = {"num": 30000, "den": 1001}
        self.pvw_index = 0
        self.pvw_ready = True
        self.pvw_pending = False
        self.pvw_error = ""
        self.loop = "off"
        self.play_calls = 0
        self.stop_calls = 0

    def current_item(self):
        with self.lock:
            if 0 <= self.current < len(self.items):
                return self.items[self.current]
            return None

    def item_frames(self, item):
        return int(round(float(item.get("duration") or 1) * 30000 / 1001))

    def play(self):
        with self.lock:
            self.play_calls += 1
            self.mode = "play"
            return True, "재생: a.mp4"

    def stop(self):
        with self.lock:
            self.stop_calls += 1
            self.mode = "stop"
            return True, "정지했습니다"


def test_legacy_program_player_with_media_pipeline_confirm_flow():
    """기존 ProgramPlayer 어댑터 + 미디어 파이프라인: 폴백 없이 confirm_output 통과."""
    fake = FakeLegacyPlayer()
    adapter = server._ProgramPlayoutAdapter(lambda: fake)
    media = _good_media()
    app = BroadcastApplication(playout_adapter=adapter, media_pipeline=media)
    eng = app.playout_engine
    sm = app.state_manager
    eng.load_items(ITEMS)

    res = eng.submit_command("PLAY", legacy_call=fake.play, source="ui")
    assert res["routed"] is True and res["fallback"] is False
    assert res["legacy"] == {"ok": True, "message": "재생: a.mp4"}
    assert fake.play_calls == 1
    assert sm.state is State.ON_AIR
    assert media.state == "playing"
    assert media.audio.owner == "playout"
    assert media.confirm_output()[0] is True
    assert eng._counters["media_prepared"] == 1

    res = eng.submit_command("PAUSE", legacy_call=lambda: (fake.__setattr__(
        "mode", "pause") or (True, "일시정지")))
    # 계약: legacy_call 이 실제 상태를 바꾸므로 결과는 보존되고 미디어도 멈춘다
    assert res["legacy"]["ok"] is True
    assert media.state == "paused"
    assert sm.state is State.PAUSED

    res = eng.submit_command("STOP", legacy_call=fake.stop, source="ui")
    assert res["routed"] is True and res["legacy"]["ok"] is True
    assert fake.stop_calls == 1
    assert sm.state is State.IDLE
    assert media.state == "stopped"
    assert media.confirm_stopped() == (True, "")


def test_server_os_status_http_exposes_phase4_media_read_only():
    old_port = server.PORT
    old_app = server._BROADCAST_OS
    old_err = server._BROADCAST_OS_ERROR
    server._BROADCAST_OS = None
    server._BROADCAST_OS_ERROR = ""
    reset_application()
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
    port = httpd.server_address[1]
    server.PORT = port
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        with urllib.request.urlopen(
                f"http://127.0.0.1:{port}/api/os/status", timeout=5) as r:
            assert r.status == 200
            body = json.loads(r.read().decode("utf-8"))
        # 기존 Phase 2/3 호환 필드 유지
        assert body["ok"] is True
        assert body["phase"] == "phase2-core"
        assert body["phase3"] == "phase3-playout"
        assert body["playout"]["engine"] == "single"
        assert body["playout"]["adapter"] == "ProgramPlayer"
        assert set(body["ownership"]["owners"]) == {
            "pgm_video", "pgm_audio", "pvw_video", "pvw_audio"}
        # Phase 4 읽기 전용 노출
        assert body["phase4"] == "phase4-media"
        media = body["media"]
        assert media["phase"] == "phase4-media"
        assert media["attached"] is False            # 서버는 읽기 전용 관찰만
        assert media["clock"] == "time.monotonic"
        assert media["video"]["name"] == "video_pipeline"
        assert media["audio"]["name"] == "audio_pipeline"
        assert media["audio"]["lipsync"]["clock"] == "time.monotonic"
        assert media["drift"]["rate"] == 48000
        assert media["drift"]["num"] == 30000 and media["drift"]["den"] == 1001
        assert media["hardware_required"] is True
        assert "HARDWARE_REQUIRED" in media["hardware_note"]
        legacy = media["legacy"]
        assert legacy["source"] == "ProgramPlayer"
        assert legacy["mode"] == "stop"
        assert legacy["standard"] == "30000/1001"
        assert set(legacy["decoders_alive"]) == {"A", "B"}
        assert legacy["audio_rate"] == 48000
        assert "ok" in legacy["ffmpeg"]
        # 같은 조회를 다시 해도 상태·기존 PROGRAM 동작을 바꾸지 않는다
        with urllib.request.urlopen(
                f"http://127.0.0.1:{port}/api/os/status", timeout=5) as r2:
            body2 = json.loads(r2.read().decode("utf-8"))
        assert body2["state"]["state"] == "IDLE"
        assert server.PROGRAM is not None
        app = server.broadcast_os()
        assert app is server.broadcast_os()
        assert app.playout_engine.media_pipeline is None
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=3)
        server.PORT = old_port
        server._BROADCAST_OS = old_app
        server._BROADCAST_OS_ERROR = old_err
        reset_application()
        try:
            server.PROGRAM.stop_clock()
        except Exception:
            pass
