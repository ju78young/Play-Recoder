"""OutputOwnership 단위 시험 — PGM 단일 소유권·PVW 독립·REC/STREAM 승인·7단계 전환."""
import time

from app.core.event_bus import EventBus
from app.core.output_ownership import (
    ALL_CHANNELS,
    APPROVED_CONSUMER_PATHS,
    OutputChannel,
    OutputOwnership,
    PGM_CHANNELS,
    PVW_CHANNELS,
    TRANSITION_STEPS,
)


def test_acquire_pgm_video_and_7_step_record():
    bus = EventBus()
    oo = OutputOwnership(bus)
    before = time.monotonic()
    r = oo.acquire("pgm_video", "playout", engine="playout",
                   item_id="clip_001", request_id="req-1", generation=3)
    after = time.monotonic()
    assert r["ok"] is True
    assert r["reason"] == "acquired"
    assert r["channel"] == "pgm_video"
    assert r["owner"]["consumer_id"] == "playout"
    assert r["owner"]["state"] == "active"
    owner = oo.owner("pgm_video")
    assert owner["item_id"] == "clip_001"
    assert owner["request_id"] == "req-1"
    assert owner["generation"] == 3

    trans = oo.recent_transitions(limit=1)[0]
    assert trans["steps"] == list(TRANSITION_STEPS)
    assert trans["ok"] is True

    changed = bus.history(event="OUTPUT_OWNER_CHANGED")
    assert len(changed) == 1
    ev = changed[0]
    assert ev["engine"] == "playout"
    assert ev["state"] == "active"
    assert ev["item_id"] == "clip_001"
    assert ev["channel"] == "pgm_video"
    assert ev["owner"]["consumer_id"] == "playout"
    assert ev["previous_owner"] is None
    assert before <= ev["timestamp"] <= after


def test_existing_owner_not_released_blocks_pgm_takeover():
    bus = EventBus()
    oo = OutputOwnership(bus)
    assert oo.acquire("pgm_video", "playout", engine="playout")["ok"] is True
    r = oo.acquire("pgm_video", "playout2", engine="playout", item_id="clip_002")
    assert r["ok"] is False
    assert r["reason"] == "existing_owner_not_released"
    # 기존 소유자는 그대로, 신규 소유권은 부여되지 않는다
    assert oo.owner("pgm_video")["consumer_id"] == "playout"
    blocked = bus.history(event="OUTPUT_TRANSITION_BLOCKED")
    assert blocked and blocked[-1]["reason"] == "existing_owner_not_released"
    assert blocked[-1]["channel"] == "pgm_video"


def test_release_then_acquire_new_owner():
    bus = EventBus()
    oo = OutputOwnership(bus)
    oo.acquire("pgm_video", "playout", engine="playout")
    # 남의 채널은 해제할 수 없다
    r_wrong = oo.release("pgm_video", "playout2")
    assert r_wrong["ok"] is False and r_wrong["reason"] == "not_owner"
    assert oo.owner("pgm_video")["consumer_id"] == "playout"
    # 본인 해제
    r_rel = oo.release("pgm_video", "playout")
    assert r_rel["ok"] is True
    assert oo.owner("pgm_video") is None
    assert bus.history(event="OUTPUT_RELEASED")
    # 이제 신규 소유자 인수
    r_new = oo.acquire("pgm_video", "playout2", engine="playout")
    assert r_new["ok"] is True
    assert oo.owner("pgm_video")["consumer_id"] == "playout2"
    assert r_new["previous_owner"] is None
    # 신규 소유자의 전환 기록에도 7단계가 남는다
    assert oo.recent_transitions(limit=1)[0]["steps"] == list(TRANSITION_STEPS)


def test_release_callback_confirming_old_owner_allows_takeover():
    bus = EventBus()
    oo = OutputOwnership(bus)
    assert oo.acquire("pgm_video", "playout", engine="playout")["ok"] is True

    def release_existing(old, ctx):
        # 콜백 안에서 기존 소유자를 직접 해제한다
        return oo.release(old["channel"], old["consumer_id"])["ok"]

    oo.configure(release_existing=release_existing)
    r = oo.acquire("pgm_video", "playout2", engine="playout", item_id="clip_002")
    assert r["ok"] is True
    assert r["reason"] == "acquired"
    assert r["previous_owner"] == "playout"
    assert oo.owner("pgm_video")["consumer_id"] == "playout2"
    changed = bus.history(event="OUTPUT_OWNER_CHANGED")[-1]
    assert changed["previous_owner"] == "playout"
    assert changed["owner"]["consumer_id"] == "playout2"


def test_release_callback_returning_true_marks_old_owner_ended():
    bus = EventBus()
    oo = OutputOwnership(bus)
    oo.acquire("pgm_audio", "playout", engine="playout")
    oo.configure(release_existing=lambda old, ctx: True)
    r = oo.acquire("pgm_audio", "playout2", engine="playout")
    assert r["ok"] is True
    assert oo.owner("pgm_audio")["consumer_id"] == "playout2"
    released = oo.snapshot()["released"]
    assert released and released[-1]["consumer_id"] == "playout"
    assert released[-1]["release_reason"] == "replaced"


def test_release_callback_false_or_error_blocks_takeover():
    bus = EventBus()
    oo = OutputOwnership(bus)
    oo.acquire("pgm_video", "playout", engine="playout")
    oo.configure(release_existing=lambda old, ctx: False)
    r = oo.acquire("pgm_video", "playout2", engine="playout")
    assert r["ok"] is False
    assert r["reason"] == "existing_owner_not_released"
    assert oo.owner("pgm_video")["consumer_id"] == "playout"

    oo.configure(release_existing=lambda old, ctx: (_ for _ in ()).throw(RuntimeError("stop fail")))
    r2 = oo.acquire("pgm_video", "playout2", engine="playout")
    assert r2["ok"] is False
    assert r2["reason"].startswith("release_callback_error")
    assert oo.owner("pgm_video")["consumer_id"] == "playout"


def test_pgm_video_and_audio_are_independent_single_owners():
    bus = EventBus()
    oo = OutputOwnership(bus)
    r_v = oo.acquire("pgm_video", "playout", engine="playout")
    r_a = oo.acquire("pgm_audio", "audio_engine", engine="audio")
    assert r_v["ok"] and r_a["ok"]
    assert oo.owner("pgm_video")["consumer_id"] == "playout"
    assert oo.owner("pgm_audio")["consumer_id"] == "audio_engine"
    # 다른 소유자가 오디오를 못 가져온다
    assert oo.acquire("pgm_audio", "playout2", engine="playout")["reason"] == \
        "existing_owner_not_released"
    # 영상 해제가 오디오에 영향을 주지 않는다
    oo.release("pgm_video", "playout")
    assert oo.owner("pgm_video") is None
    assert oo.owner("pgm_audio")["consumer_id"] == "audio_engine"
    assert set(PGM_CHANNELS) == {OutputChannel.PGM_VIDEO, OutputChannel.PGM_AUDIO}


def test_pvw_cannot_acquire_or_change_pgm():
    bus = EventBus()
    oo = OutputOwnership(bus)
    assert oo.acquire("pgm_video", "playout", engine="playout")["ok"] is True

    # PVW 엔진/이름은 PGM 을 요청할 수 없다
    for consumer_id, engine in (("pvw", "preview"),
                                ("preview", "pvw"),
                                ("playout", "preview_engine"),
                                ("preview_bus", "")):
        r = oo.acquire("pgm_video", consumer_id, engine=engine)
        assert r["ok"] is False
        assert r["reason"] == "pvw_cannot_change_pgm"
    assert oo.acquire("pgm_audio", "preview", engine="preview")["reason"] == \
        "pvw_cannot_change_pgm"
    # PGM 소유자는 그대로
    assert oo.owner("pgm_video")["consumer_id"] == "playout"

    # PVW 채널은 독립적으로 획득·해제 가능하고 PGM 에 영향이 없다
    r_pvw = oo.acquire("pvw_video", "preview", engine="preview",
                       item_id="next_clip")
    assert r_pvw["ok"] is True
    assert oo.owner("pvw_video")["consumer_id"] == "preview"
    assert oo.owner("pgm_video")["consumer_id"] == "playout"
    assert oo.owner("pvw_audio") is None

    r_rel = oo.release("pvw_video", "preview")
    assert r_rel["ok"] is True
    assert oo.owner("pvw_video") is None
    assert oo.owner("pgm_video")["consumer_id"] == "playout"
    assert set(PVW_CHANNELS) == {OutputChannel.PVW_VIDEO, OutputChannel.PVW_AUDIO}


def test_consumer_registration_and_validation():
    bus = EventBus()
    oo = OutputOwnership(bus)
    r1 = oo.register_consumer("rec_ch1", "recording", "record_input", engine="recording")
    assert r1["ok"] is True
    r2 = oo.register_consumer("rec_ch2", "recording", "pgm_audio")
    assert r2["ok"] is True
    r3 = oo.register_consumer("yt_live", "streaming", "stream_output", engine="streaming")
    assert r3["ok"] is True
    r4 = oo.register_consumer("yt_tap", "streaming", "pgm_video")
    assert r4["ok"] is True
    assert oo.validate_consumer("rec_ch1") is True
    assert oo.validate_consumer("rec_ch1", "pgm_audio") is False
    assert oo.validate_consumer("rec_ch1", "record_input") is False  # 소유 채널은 PGM/PVW 뿐
    assert oo.validate_consumer("rec_ch2", "pgm_audio") is True
    assert oo.can_consume("rec_ch2", "pgm_audio") is True
    assert oo.validate_consumer("rec_ch2", "pgm_video") is False
    assert oo.validate_consumer("yt_tap", "pgm_video") is True
    assert oo.validate_consumer("yt_tap", "pgm_audio") is False
    assert oo.validate_consumer("unknown") is False
    assert oo.validate_consumer("unknown", "pgm_audio") is False

    # 잘못된 등록
    assert oo.register_consumer("x", "playout", "record_input")["reason"] == "invalid_consumer_kind"
    assert oo.register_consumer("x", "recording", "stream_output")["reason"] == "unapproved_output_path"
    assert oo.register_consumer("x", "streaming", "record_input")["reason"] == "unapproved_output_path"
    assert oo.register_consumer("", "recording", "record_input")["reason"] == "consumer_required"
    # 같은 ID 다른 내용 → 충돌, 같은 내용 → idempotent
    assert oo.register_consumer("rec_ch1", "streaming", "stream_output")["reason"] == "consumer_conflict"
    assert oo.register_consumer("rec_ch1", "recording", "record_input")["ok"] is True
    assert "rec_ch1" in oo.consumers()
    assert bus.history(event="CONSUMER_REGISTERED")
    # 승인 경로 표
    assert APPROVED_CONSUMER_PATHS["recording"] == {"record_input", "pgm_video", "pgm_audio"}
    assert APPROVED_CONSUMER_PATHS["streaming"] == {"stream_output", "pgm_video", "pgm_audio"}


def test_consumer_cannot_own_pgm():
    bus = EventBus()
    oo = OutputOwnership(bus)
    oo.register_consumer("rec_ch1", "recording", "record_input")
    oo.register_consumer("yt_live", "streaming", "pgm_audio")
    r = oo.acquire("pgm_video", "rec_ch1", engine="recording")
    assert r["ok"] is False
    assert r["reason"] == "consumer_not_owner"
    r2 = oo.acquire("pgm_audio", "yt_live", engine="streaming")
    assert r2["ok"] is False and r2["reason"] == "consumer_not_owner"
    assert oo.owner("pgm_video") is None and oo.owner("pgm_audio") is None


def test_prepare_failure_blocks_transition():
    bus = EventBus()
    oo = OutputOwnership(bus)
    oo.configure(prepare_output=lambda claim, ctx: (False, "codec_not_ready"))
    r = oo.acquire("pgm_video", "playout", engine="playout")
    assert r["ok"] is False
    assert r["reason"] == "codec_not_ready"
    assert oo.owner("pgm_video") is None
    assert bus.history(event="OUTPUT_TRANSITION_BLOCKED")[-1]["reason"] == "codec_not_ready"


def test_confirm_failure_rolls_back_assignment():
    bus = EventBus()
    oo = OutputOwnership(bus, confirm_output=lambda claim, ctx: (False, "no_sdi_signal"))
    r = oo.acquire("pgm_video", "playout", engine="playout")
    assert r["ok"] is False
    assert r["reason"] == "no_sdi_signal"
    assert oo.owner("pgm_video") is None
    assert bus.history(event="OUTPUT_CONFIRM_FAILED")[-1]["reason"] == "no_sdi_signal"
    # 정상 확인이면 활성
    oo.configure(confirm_output=lambda claim, ctx: {"ok": True})
    r2 = oo.acquire("pgm_video", "playout", engine="playout")
    assert r2["ok"] is True
    assert oo.owner("pgm_video")["consumer_id"] == "playout"


def test_same_owner_reacquire_is_idempotent():
    bus = EventBus()
    oo = OutputOwnership(bus)
    assert oo.acquire("pgm_video", "playout", engine="playout")["ok"]
    r = oo.acquire("pgm_video", "playout", engine="playout")
    assert r["ok"] is True
    assert r["reason"] == "already_owner"
    assert oo.owner("pgm_video")["consumer_id"] == "playout"


def test_invalid_channel_and_missing_consumer():
    oo = OutputOwnership()
    assert oo.acquire("hdmi_out", "playout")["reason"] == "invalid_channel"
    assert oo.acquire("pgm_video", "")["reason"] == "consumer_required"
    assert oo.owner("nope") is None
    assert oo.release("nope", "playout")["reason"] == "invalid_channel"
    assert oo.release("pgm_video", "playout")["reason"] == "already_free"


def test_snapshot_shape():
    bus = EventBus()
    oo = OutputOwnership(bus)
    oo.acquire("pgm_video", "playout", engine="playout", item_id="clip_1")
    oo.acquire("pvw_video", "preview", engine="preview")
    oo.register_consumer("rec_ch1", "recording", "record_input")
    snap = oo.snapshot()
    for key in ("owners", "pgm_video", "pgm_audio", "pvw_video", "pvw_audio",
                "consumers", "released", "recent_transitions"):
        assert key in snap
    assert set(snap["owners"]) == {ch.value for ch in ALL_CHANNELS}
    assert snap["pgm_video"]["consumer_id"] == "playout"
    assert snap["pgm_audio"] is None
    assert snap["pvw_video"]["consumer_id"] == "preview"
    assert "rec_ch1" in snap["consumers"]
    assert snap["recent_transitions"][-1]["steps"] == list(TRANSITION_STEPS)
