"""ResourceManager 단위 시험 — 샘플링·임계치 경고·디스크 가드·GPU 폴백·논리 예약."""
import time
from types import SimpleNamespace

from app.core.event_bus import (
    EVENT_GPU_FALLBACK_RECOMMENDED,
    EVENT_RESOURCE_WARNING,
    EventBus,
)
from app.core.resource_manager import (
    DEFAULT_DISK_CRITICAL_BYTES,
    DEFAULT_DISK_WARN_BYTES,
    GB,
    ResourceManager,
    ResourceThresholds,
)


def _disk(free_bytes):
    total = 1000 * GB
    used = total - free_bytes
    return {"path": "/fake", "total_bytes": total, "used_bytes": used,
            "free_bytes": free_bytes,
            "percent": round(used / total * 100.0, 2)}


def make_rm(bus=None, cpu=10.0, ram=20.0, free=500 * GB, gpu=None,
            thresholds=None, clock=None, psutil_module=False):
    return ResourceManager(
        bus,
        thresholds=thresholds,
        psutil_module=psutil_module,
        cpu_probe=lambda: cpu,
        ram_probe=lambda: {"percent": ram, "total_bytes": 8 * GB,
                           "available_bytes": int(8 * GB * (1 - ram / 100.0))},
        disk_probe=lambda path=None: _disk(free),
        gpu_probe=lambda: gpu,
        clock=clock,
    )


def test_sample_fields_and_monotonic_timestamp():
    rm = make_rm(cpu=12.5, ram=33.0, free=500 * GB)
    before = time.monotonic()
    sample = rm.sample()
    after = time.monotonic()
    for key in ("timestamp", "iso_time", "source", "cpu_percent", "cpu_count",
                "ram_percent", "ram_total_bytes", "ram_available_bytes",
                "disk", "gpu", "errors", "warnings"):
        assert key in sample
    assert before <= sample["timestamp"] <= after
    assert sample["source"] == "stdlib"
    assert sample["cpu_percent"] == 12.5
    assert sample["ram_percent"] == 33.0
    assert sample["disk"]["free_bytes"] == 500 * GB
    assert sample["gpu"] is None
    assert sample["errors"] == []


def test_sample_uses_injected_clock():
    rm = make_rm(clock=lambda: 777.25)
    assert rm.sample()["timestamp"] == 777.25


def test_sample_with_psutil_module():
    fake = SimpleNamespace(
        cpu_percent=lambda interval=None: 42.5,
        virtual_memory=lambda: SimpleNamespace(percent=55.0, total=8 * GB,
                                               available=3 * GB),
    )
    rm = ResourceManager(psutil_module=fake, disk_probe=lambda path=None: _disk(500 * GB),
                         gpu_probe=lambda: None)
    sample = rm.sample()
    assert sample["source"] == "psutil"
    assert sample["cpu_percent"] == 42.5
    assert sample["ram_percent"] == 55.0
    assert sample["ram_total_bytes"] == 8 * GB


def test_stdlib_fallback_without_psutil():
    rm = ResourceManager(psutil_module=False, disk_probe=lambda path=None: _disk(500 * GB),
                         gpu_probe=lambda: None)
    sample = rm.sample()
    assert sample["source"] == "stdlib"
    # 표준 라이브러리 폴백이 예외 없이 값을 시도한다
    assert sample["cpu_percent"] is None or isinstance(sample["cpu_percent"], float)
    assert "ram_percent" in sample and "disk" in sample


def test_disk_unavailable_is_reported_not_raised():
    rm = ResourceManager(psutil_module=False, cpu_probe=lambda: 1.0,
                         ram_probe=lambda: {"percent": 1.0},
                         disk_probe=lambda path=None: None,
                         gpu_probe=lambda: None)
    sample = rm.sample()
    assert "disk_unavailable" in sample["errors"]
    assert sample["disk"]["error"] == "unavailable"


def test_cpu_threshold_warning_event():
    bus = EventBus()
    rm = make_rm(bus, cpu=90.0, thresholds=ResourceThresholds(cpu_warn_percent=80.0))
    sample = rm.poll()
    kinds = [w["kind"] for w in sample["warnings"]]
    assert "cpu" in kinds
    warn = [w for w in sample["warnings"] if w["kind"] == "cpu"][0]
    assert warn["level"] == "warning"
    events = bus.history(event=EVENT_RESOURCE_WARNING)
    assert len(events) == 1
    ev = events[0]
    assert ev["engine"] == "resource_manager"
    assert ev["kind"] == "cpu"
    assert ev["level"] == "warning"
    assert "engine" in ev and "state" in ev and "item_id" in ev
    assert isinstance(ev["timestamp"], float)


def test_below_thresholds_emits_no_warning():
    bus = EventBus()
    rm = make_rm(bus, cpu=10.0, ram=20.0, free=500 * GB,
                 thresholds=ResourceThresholds(cpu_warn_percent=85.0,
                                               ram_warn_percent=85.0))
    sample = rm.poll()
    assert sample["warnings"] == []
    assert bus.history(event=EVENT_RESOURCE_WARNING) == []


def test_ram_threshold_warning():
    bus = EventBus()
    rm = make_rm(bus, ram=91.0, thresholds=ResourceThresholds(ram_warn_percent=85.0))
    sample = rm.poll()
    assert any(w["kind"] == "ram" and w["level"] == "warning"
               for w in sample["warnings"])
    ev = bus.history(event=EVENT_RESOURCE_WARNING)[-1]
    assert ev["kind"] == "ram"
    assert ev["value"] == 91.0


def test_disk_critical_blocks_recording():
    bus = EventBus()
    rm = make_rm(bus, free=DEFAULT_DISK_CRITICAL_BYTES - 1)
    sample = rm.poll()
    disk_warn = [w for w in sample["warnings"] if w["kind"] == "disk"]
    assert disk_warn and disk_warn[0]["level"] == "critical"
    assert disk_warn[0]["action"] == "block_recording"

    guard = rm.check_disk_guard()
    assert guard["ok"] is False
    assert guard["level"] == "critical"
    ok, msg = rm.can_record()
    assert ok is False
    assert "저장 공간" in msg


def test_disk_warning_level_still_allows_recording():
    bus = EventBus()
    rm = make_rm(bus, free=DEFAULT_DISK_WARN_BYTES - 1)
    sample = rm.poll()
    disk_warn = [w for w in sample["warnings"] if w["kind"] == "disk"]
    assert disk_warn and disk_warn[0]["level"] == "warning"
    assert disk_warn[0]["action"] == "warn_storage"
    guard = rm.check_disk_guard()
    assert guard["ok"] is True
    assert guard["level"] == "warning"
    ok, _msg = rm.can_record()
    assert ok is True


def test_disk_ok_and_required_bytes_guard():
    rm = make_rm(free=500 * GB)
    assert rm.check_disk_guard()["level"] == "ok"
    # 필요한 용량보다 남은 공간이 적으면 차단
    verdict = rm.check_disk_guard(required_bytes=600 * GB)
    assert verdict["ok"] is False
    assert verdict["level"] == "critical"
    ok, _msg = rm.can_record(required_bytes=600 * GB)
    assert ok is False
    # 공간 확인 불가 → fail-closed
    rm_bad = ResourceManager(psutil_module=False, cpu_probe=lambda: 1.0,
                             ram_probe=lambda: {"percent": 1.0},
                             disk_probe=lambda path=None: None,
                             gpu_probe=lambda: None)
    verdict_bad = rm_bad.check_disk_guard()
    assert verdict_bad["ok"] is False
    assert "확인할 수 없" in verdict_bad["message"]


def test_gpu_overload_emits_cpu_fallback_recommendation():
    bus = EventBus()
    gpu = {"name": "RTX", "utilization_percent": 97.0, "memory_used_mb": 4000,
           "memory_total_mb": 16000}
    rm = make_rm(bus, gpu=gpu,
                 thresholds=ResourceThresholds(gpu_warn_percent=85.0,
                                               gpu_fallback_percent=95.0))
    sample = rm.poll()
    gpu_warn = [w for w in sample["warnings"] if w["kind"] == "gpu"]
    assert gpu_warn
    assert gpu_warn[0]["level"] == "critical"
    assert gpu_warn[0]["action"] == "cpu_fallback"
    assert gpu_warn[0]["recommendation"] == "switch_to_cpu_path"

    warnings = bus.history(event=EVENT_RESOURCE_WARNING)
    assert any(e["kind"] == "gpu" and e["action"] == "cpu_fallback" for e in warnings)
    fallback = bus.history(event=EVENT_GPU_FALLBACK_RECOMMENDED)
    assert len(fallback) == 1
    assert fallback[0]["recommendation"] == "switch_to_cpu_path"
    assert fallback[0]["gpu_percent"] == 97.0


def test_gpu_high_but_not_overloaded_is_warning_only():
    bus = EventBus()
    rm = make_rm(bus, gpu={"name": "RTX", "utilization_percent": 88.0})
    sample = rm.poll()
    gpu_warn = [w for w in sample["warnings"] if w["kind"] == "gpu"]
    assert gpu_warn and gpu_warn[0]["level"] == "warning"
    assert gpu_warn[0]["action"] == "cpu_fallback_consider"
    assert bus.history(event=EVENT_GPU_FALLBACK_RECOMMENDED) == []


def test_warning_deduplication_until_state_changes():
    bus = EventBus()
    state = {"cpu": 90.0}
    rm = make_rm(bus, thresholds=ResourceThresholds(cpu_warn_percent=80.0))
    rm._cpu_probe = lambda: state["cpu"]
    rm.poll()
    rm.poll()
    rm.poll()
    # 같은 경고가 반복돼도 이벤트는 한 번만
    assert len(bus.history(event=EVENT_RESOURCE_WARNING)) == 1
    # 정상으로 돌아갔다가 다시 경고 → 새 이벤트
    state["cpu"] = 10.0
    rm.poll()
    state["cpu"] = 92.0
    rm.poll()
    assert len(bus.history(event=EVENT_RESOURCE_WARNING)) == 2
    # 경고 이력은 매 샘플 누적 기록된다
    assert len(rm.snapshot()["warnings"]) >= 1
    assert rm.snapshot()["sample_count"] == 5


def test_poll_max_age_reuses_cached_sample():
    clock = {"now": 100.0}
    rm = make_rm(clock=lambda: clock["now"])
    first = rm.poll()
    clock["now"] = 101.0
    cached = rm.poll(max_age=5.0)
    assert cached["timestamp"] == first["timestamp"]
    assert rm.snapshot()["sample_count"] == 1
    # 캐시 만료 후 새 샘플
    clock["now"] = 110.0
    fresh = rm.poll(max_age=5.0)
    assert fresh["timestamp"] == 110.0
    assert rm.snapshot()["sample_count"] == 2


def test_reservations_exclusive_and_shared():
    rm = make_rm()
    r1 = rm.reserve("decklink_pgm_out", "playout", amount=1.0)
    assert r1["ok"] is True
    assert rm.is_reserved("decklink_pgm_out") is True
    # 다른 소유자의 배타 요청은 거부
    r2 = rm.reserve("decklink_pgm_out", "playout2")
    assert r2["ok"] is False
    assert r2["reason"] == "resource_busy"
    assert r2["holders"] == ["playout"]
    # 같은 소유자 재예약은 갱신(허용)
    assert rm.reserve("decklink_pgm_out", "playout", amount=2.0)["ok"] is True
    assert rm.reservations("decklink_pgm_out")["playout"]["amount"] == 2.0
    # 공유 요청도 기존 배타와 충돌
    assert rm.reserve("decklink_pgm_out", "preview", exclusive=False)["reason"] == "resource_busy"
    # 해제 후에는 다른 소유자가 획득
    assert rm.release("decklink_pgm_out", "playout") is True
    assert rm.release("decklink_pgm_out", "playout") is False
    assert rm.is_reserved("decklink_pgm_out") is False
    assert rm.reserve("decklink_pgm_out", "preview", exclusive=False)["ok"] is True
    assert rm.reserve("decklink_pgm_out", "monitor", exclusive=False)["ok"] is True
    # 공유가 있는데 배타 요청은 거부
    assert rm.reserve("decklink_pgm_out", "playout3", exclusive=True)["reason"] == "resource_busy"
    # 소유자 단위 일괄 해제
    rm.reserve("disk", "preview", amount=10.0)
    assert rm.release_owner("preview") == 2
    assert rm.reservations("decklink_pgm_out") == {"monitor": rm.reservations("decklink_pgm_out")["monitor"]}
    assert rm.release_owner("monitor") == 1
    assert rm.reservations() == {}


def test_reservation_ttl_expiry_uses_monotonic_clock():
    now = {"t": 10.0}
    rm = make_rm(clock=lambda: now["t"])
    assert rm.reserve("encoder", "streamer", ttl=5.0)["ok"] is True
    now["t"] = 12.0
    assert rm.is_reserved("encoder") is True
    now["t"] = 15.0  # expires_at == now → 만료
    assert rm.is_reserved("encoder") is False
    assert rm.reserve("encoder", "other")["ok"] is True


def test_invalid_reservation():
    rm = make_rm()
    assert rm.reserve("", "owner")["reason"] == "invalid_reservation"
    assert rm.reserve("disk", "")["reason"] == "invalid_reservation"


def test_snapshot_shape():
    rm = make_rm()
    rm.poll()
    rm.reserve("disk", "recorder", amount=1.0)
    snap = rm.snapshot()
    for key in ("last_sample", "thresholds", "warnings", "reservations", "sample_count"):
        assert key in snap
    for key in ("cpu_warn_percent", "ram_warn_percent", "disk_warn_bytes",
                "disk_critical_bytes", "gpu_warn_percent", "gpu_fallback_percent"):
        assert key in snap["thresholds"]
    assert snap["reservations"]["disk"]["recorder"]["owner"] == "recorder"
    assert snap["sample_count"] == 1
