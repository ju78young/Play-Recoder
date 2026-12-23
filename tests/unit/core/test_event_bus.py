"""EventBus 단위 시험 — 발행·구독·단조 시각·이력 링버퍼·예외 격리."""
import threading
import time

from app.core.event_bus import (
    EVENT_STATE_CHANGED,
    REQUIRED_FIELDS,
    EventBus,
)
from app.core.state_manager import State


def test_publish_payload_has_required_fields_and_monotonic_timestamp():
    bus = EventBus()
    got = []
    bus.subscribe(got.append)

    before = time.monotonic()
    payload = bus.publish("TEST_EVENT", engine="playout", state=State.ON_AIR,
                          item_id="clip_1", request_id="req-1")
    after = time.monotonic()

    assert len(got) == 1
    delivered = got[0]
    for key in REQUIRED_FIELDS:
        assert key in delivered, key
    assert delivered["event"] == "TEST_EVENT"
    assert delivered["engine"] == "playout"
    assert delivered["state"] == "ON_AIR"  # Enum 은 값(str)으로 정규화
    assert delivered["item_id"] == "clip_1"
    assert isinstance(delivered["timestamp"], float)
    assert before <= delivered["timestamp"] <= after
    assert isinstance(delivered["iso_time"], str) and delivered["iso_time"]
    assert payload["seq"] == 1
    # 이력에도 같은 페이로드가 남는다
    assert bus.history()[-1]["event"] == "TEST_EVENT"


def test_explicit_timestamp_is_preserved():
    bus = EventBus()
    bus.publish("T", timestamp=123.5)
    assert bus.history()[-1]["timestamp"] == 123.5


def test_timestamps_are_monotonic_across_events():
    bus = EventBus()
    bus.publish("A")
    bus.publish("B")
    bus.publish("C")
    stamps = [e["timestamp"] for e in bus.history()]
    assert stamps == sorted(stamps)
    assert stamps[0] <= stamps[1] <= stamps[2]


def test_history_ring_buffer_keeps_last_events_in_order():
    bus = EventBus(history_size=3)
    for i in range(5):
        bus.publish(f"E{i}")
    hist = bus.history()
    assert [e["event"] for e in hist] == ["E2", "E3", "E4"]
    assert bus.stats()["history_len"] == 3
    assert bus.stats()["history_maxlen"] == 3
    assert [e["event"] for e in bus.history(limit=2)] == ["E3", "E4"]
    assert [e["event"] for e in bus.history(event="E3")] == ["E3"]


def test_event_filter_and_unsubscribe():
    bus = EventBus()
    only_a = []
    everything = []
    tok_a = bus.subscribe(only_a.append, event="EVENT_A")
    bus.subscribe(everything.append)  # 와일드카드

    bus.publish("EVENT_A")
    bus.publish("EVENT_B")
    assert [e["event"] for e in only_a] == ["EVENT_A"]
    assert [e["event"] for e in everything] == ["EVENT_A", "EVENT_B"]
    assert bus.subscriber_count() == 2
    assert bus.subscriber_count("EVENT_A") == 2

    assert bus.unsubscribe(tok_a) is True
    assert bus.unsubscribe(tok_a) is False
    bus.publish("EVENT_A")
    assert [e["event"] for e in only_a] == ["EVENT_A"]
    assert len(everything) == 3


def test_subscribe_accepts_event_collection():
    bus = EventBus()
    seen = []
    bus.subscribe(seen.append, event=["A", "B"])
    bus.publish("A")
    bus.publish("B")
    bus.publish("C")
    assert [e["event"] for e in seen] == ["A", "B"]


def test_subscriber_exception_is_isolated():
    bus = EventBus()
    after = []

    def bad(_event):
        raise RuntimeError("boom")

    bus.subscribe(bad)
    bus.subscribe(after.append)

    # 예외가 발행자에게 전파되지 않고 다른 구독자는 계속 받는다
    payload = bus.publish(EVENT_STATE_CHANGED, engine="core",
                          state="ON_AIR", item_id="clip_1")
    assert payload["event"] == EVENT_STATE_CHANGED
    assert len(after) == 1
    errors = bus.subscriber_errors()
    assert len(errors) == 1
    assert errors[0]["event"] == EVENT_STATE_CHANGED
    assert "boom" in errors[0]["error"]
    # 이력·발행 계수는 정상 기록된다
    assert bus.history()[-1]["event"] == EVENT_STATE_CHANGED
    assert bus.stats()["published"] == 1


def test_subscriber_mutating_payload_cannot_corrupt_history():
    bus = EventBus()

    def mutator(event):
        event["state"] = "MUTATED"
        event["extra"] = 1

    bus.subscribe(mutator)
    bus.publish("X", state="IDLE", item_id="i1")
    hist = bus.history()[-1]
    assert hist["state"] == "IDLE"
    assert "extra" not in hist


def test_subscribe_and_publish_during_dispatch_is_safe():
    bus = EventBus()
    received = []

    def first(event):
        received.append(("first", event["event"]))
        if event["event"] == "OUTER":
            # 발행 중 구독자 목록 변경 시도
            bus.subscribe(lambda e: received.append(("late", e["event"])))
            bus.publish("NESTED")

    bus.subscribe(first)
    bus.publish("OUTER")
    assert received == [("first", "OUTER"),
                        ("first", "NESTED"),
                        ("late", "NESTED")]
    assert len(bus.history()) == 2


def test_publish_dict_payload_and_copy():
    bus = EventBus()
    got = []
    bus.subscribe(got.append)
    bus.publish({"event": "FROM_DICT", "engine": "engine1",
                 "state": "HOLD", "item_id": "clip_9"})
    delivered = got[0]
    for key in REQUIRED_FIELDS:
        assert key in delivered
    assert delivered["event"] == "FROM_DICT"
    assert isinstance(delivered["timestamp"], float)


def test_snapshot_and_clear_history():
    bus = EventBus(history_size=10)
    bus.subscribe(lambda e: None)
    bus.publish("A")
    snap = bus.snapshot(limit=5)
    assert snap["published"] == 1
    assert snap["subscribers"] == 1
    assert snap["history"][-1]["event"] == "A"
    bus.clear_history()
    assert bus.history() == []
    assert bus.subscriber_errors() == []


def test_concurrent_publish_thread_safe():
    bus = EventBus(history_size=500)
    got = []
    lock = threading.Lock()

    def handler(event):
        with lock:
            got.append(event["seq"])

    bus.subscribe(handler)
    threads = [threading.Thread(target=lambda n=n: [bus.publish(f"T{n}") for _ in range(25)])
               for n in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert bus.stats()["published"] == 100
    assert len(got) == 100
    assert sorted(got) == list(range(1, 101))
    assert len(bus.history()) == 100
    stamps = [e["timestamp"] for e in bus.history()]
    assert stamps == sorted(stamps)


def test_subscribe_rejects_non_callable():
    bus = EventBus()
    try:
        bus.subscribe(None)
    except TypeError:
        pass
    else:
        raise AssertionError("TypeError expected")
