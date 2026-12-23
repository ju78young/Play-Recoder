"""Phase 5 단위 시험 — Preview Engine(drop-oldest 큐·PGM 영향 차단·예외 격리)."""
import json
import time

from app.core.event_bus import EventBus
from app.core.output_ownership import OutputOwnership
from app.preview import FrameQueue, PreviewManager, PreviewRenderer


class FakeClock:
    def __init__(self, t=100.0):
        self.t = float(t)

    def __call__(self):
        return self.t

    def advance(self, delta):
        self.t += float(delta)
        return self.t


def test_frame_queue_drops_oldest_without_blocking():
    clock = FakeClock()
    q = FrameQueue(maxsize=3, clock=clock)
    assert q.put("a") == {"ok": True, "dropped": False, "size": 1, "maxsize": 3}
    clock.advance(0.1)
    assert q.put("b")["dropped"] is False
    assert q.put("c")["dropped"] is False
    assert q.full() is True
    clock.advance(0.1)
    res = q.put("d")
    assert res == {"ok": True, "dropped": True, "size": 3, "maxsize": 3}
    assert q.qsize() == 3
    # 가장 오래된 "a" 가 버려지고 b,c,d 만 남는다
    assert q.drain() == ["b", "c", "d"]
    assert q.empty() is True
    snap = q.snapshot()
    assert snap["drop_oldest"] is True
    assert snap["blocking"] is False
    assert snap["counters"]["puts"] == 4
    assert snap["counters"]["drops"] == 1
    assert snap["counters"]["gets"] == 3
    assert snap["counters"]["peak"] == 3
    assert abs(snap["last_drop_at"] - 100.2) < 1e-9
    assert snap["clock"] == "time.monotonic"

    # 대량 투입에도 큐 크기는 maxsize 로 고정, 버린 수가 정확하다
    q2 = FrameQueue(maxsize=2)
    t0 = time.monotonic()
    for i in range(500):
        q2.put(i)
    elapsed = time.monotonic() - t0
    assert elapsed < 1.0                       # 소비자 없이도 즉시 반환(비차단)
    assert q2.qsize() == 2
    assert q2.drain() == [498, 499]
    assert q2.snapshot()["counters"]["drops"] == 498


def test_frame_queue_get_nowait_and_clear():
    q = FrameQueue(maxsize=2)
    assert q.get_nowait() is None
    q.put(1)
    q.put(2)
    assert q.get_nowait() == 1
    assert q.latest() == 2
    assert q.clear() == 1
    assert q.empty() is True


def test_preview_renderer_isolates_callback_errors():
    seen = []

    def bad_callback(frame):
        seen.append(frame)
        raise RuntimeError("browser writer died")

    r = PreviewRenderer(channel="pgm", maxsize=2, on_frame=bad_callback)
    assert r.submit("f1")["ok"] is True
    res = r.render_one()
    assert res["ok"] is False and res["reason"] == "render_error"
    assert "browser writer died" in res["error"]
    assert r.snapshot()["errors"] == 1
    # 큐는 계속 받는다 — 생산자 쪽은 예외를 모른다
    assert r.submit("f2")["ok"] is True
    assert r.submit("f3")["dropped"] is False
    assert r.submit("f4")["dropped"] is True
    assert r.snapshot()["dropped"] == 1

    good = []
    r2 = PreviewRenderer(channel="pvw", maxsize=4, on_frame=good.append)
    for i in range(3):
        r2.submit(i)
    done = r2.drain(limit=2)
    assert len(done) == 2 and all(d["rendered"] for d in done)
    assert good == [0, 1]
    assert r2.render_one()["rendered"] is True
    assert r2.render_one()["rendered"] is False       # 비었음
    assert r2.snapshot()["rendered"] == 3


def test_preview_renderer_rejects_oversized_frame():
    r = PreviewRenderer(maxsize=2, max_frame_bytes=4)
    res = r.submit(b"12345")
    assert res["ok"] is False and res["reason"] == "frame_too_large"
    assert r.submit(b"1234")["ok"] is True
    assert r.snapshot()["counters"]["rejected"] == 1


def test_preview_engine_pgm_untouched_and_pvw_independent():
    bus = EventBus()
    own = OutputOwnership(event_bus=bus)
    # PGM 소유자 등록 (다른 엔진이 이미 PGM 을 소유한 상황)
    assert own.acquire("pgm_video", "playout", engine="playout")["ok"]
    assert own.acquire("pgm_audio", "playout", engine="playout")["ok"]
    pgm_before = {k: own.owners()[k] for k in ("pgm_video", "pgm_audio")}

    pm = PreviewManager(event_bus=bus, output_ownership=own, maxsize=3)
    # 미리보기 프레임 수천 개를 넣어도 PGM 소유권은 그대로, 즉시 반환
    t0 = time.monotonic()
    for i in range(1000):
        res = pm.submit("pgm", {"frame": i})
        assert res["ok"] is True
    assert time.monotonic() - t0 < 1.0
    snap = pm.snapshot()
    assert snap["phase"] == "phase5-output"
    assert snap["pgm_untouched"] is True
    assert snap["blocking"] is False and snap["drop_oldest"] is True
    assert snap["channels"]["pgm"]["queue"]["size"] == 3
    assert snap["channels"]["pgm"]["dropped"] == 997
    assert snap["counters"]["drops"] == 997
    owners = own.owners()
    for k, v in pgm_before.items():
        assert owners[k] == v

    # 미리보기 경로는 PGM 소유권을 요청할 수 없다
    ok, reason = pm.request_pgm_ownership()
    assert ok is False and reason == "preview_cannot_change_pgm"
    assert pm.snapshot()["counters"]["blocked_pgm"] == 1
    blocked = own.acquire("pgm_video", "preview", engine="preview_engine")
    assert blocked["ok"] is False and blocked["reason"] == "pvw_cannot_change_pgm"
    assert own.owners()["pgm_video"]["consumer_id"] == "playout"

    # PVW 소유권은 독립(pvw_video/pvw_audio)이며 PGM 을 건드리지 않는다
    assert pm.acquire_pvw() == (True, "")
    owners = own.owners()
    assert owners["pvw_video"]["consumer_id"] == "preview"
    assert owners["pvw_audio"]["consumer_id"] == "preview"
    for k, v in pgm_before.items():
        assert owners[k] == v
    assert pm.snapshot()["pvw_paired"] is True
    assert pm.release_pvw() == (True, "")
    owners = own.owners()
    assert owners["pvw_video"] is None and owners["pvw_audio"] is None
    assert owners["pgm_video"]["consumer_id"] == "playout"
    json.dumps(pm.snapshot())


def test_preview_engine_slow_or_failing_consumer_does_not_block_producer():
    errors = []

    def slow_renderer_callback(frame):
        # 소비자가 아주 느린 대신 실제로는 여기서 예외가 나도 생산자는 모른다
        if frame % 2 == 0:
            raise RuntimeError("render failed")
        errors.append(frame)

    pm = PreviewManager(maxsize=2, on_frame={"pgm": slow_renderer_callback})

    for i in range(100):
        res = pm.submit("pgm", i)
        assert res["ok"] is True
    # 소비하지 않아도 생산자는 100번 모두 즉시 성공, 큐는 2개만 유지
    assert pm.snapshot()["channels"]["pgm"]["queue"]["size"] == 2
    assert pm.snapshot()["channels"]["pgm"]["dropped"] == 98
    # 소비 중 예외는 격리되고 계속 렌더한다
    rendered = pm.render("pgm", limit=1)        # 98 (짝수) → 예외
    assert rendered and rendered[0]["ok"] is False
    rendered = pm.render("pgm", limit=1)        # 99 (홀수) → 성공
    assert rendered and rendered[0]["rendered"] is True
    assert errors == [99]
    assert pm.snapshot()["channels"]["pgm"]["errors"] == 1
    # pvw 채널은 별도 큐
    assert pm.submit("pvw", "x")["ok"] is True
    assert pm.submit("unknown", "x")["ok"] is False
