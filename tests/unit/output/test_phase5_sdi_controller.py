"""Phase 5 단위 시험 — SDIController(OutputOwnership 1:1·PGM/PVW·confirm·recovery·fail-closed)."""
import json

from app.core.event_bus import EventBus
from app.core.output_ownership import OutputOwnership
from app.output import (
    DeckLinkAdapter,
    DeviceManager,
    EVENT_OUTPUT_SDI_FAILED,
    EVENT_OUTPUT_SDI_RECOVERY,
    EVENT_OUTPUT_SDI_STARTED,
    EVENT_OUTPUT_SDI_STOPPED,
    NullDeckLinkAdapter,
    SDIController,
    SimulatedDeckLinkAdapter,
)

DUO2 = [
    {"name": "DeckLink Duo 2 (1)", "input": True, "output": True, "numbered": True},
    {"name": "DeckLink Duo 2 (2)", "input": True, "output": True, "numbered": True},
    {"name": "DeckLink Duo 2 (3)", "input": True, "output": True, "numbered": True},
    {"name": "DeckLink Duo 2 (4)", "input": True, "output": True, "numbered": True},
]
PWV_PORT_SETTINGS = {"decklink_ports": [
    {"port": 1, "role": "pgm_out", "device": "DeckLink Duo 2 (1)"},
    {"port": 2, "role": "rec_in", "device": "DeckLink Duo 2 (2)"},
    {"port": 3, "role": "passthrough_out", "device": "DeckLink Duo 2 (3)"},
    {"port": 4, "role": "pvw_out", "device": "DeckLink Duo 2 (4)"},
]}


def _make(adapter=None, devices=None, settings=None, ownership=None, bus=None):
    bus = bus if bus is not None else EventBus()
    own = ownership if ownership is not None else OutputOwnership(event_bus=bus)
    dm = DeviceManager(event_bus=bus,
                       devices=DUO2 if devices is None else devices,
                       settings=settings)
    ad = adapter if adapter is not None else SimulatedDeckLinkAdapter(event_bus=bus)
    ctrl = SDIController(event_bus=bus, output_ownership=own, device_manager=dm,
                         adapter=ad)
    return ctrl, own, dm, ad, bus


def _give_pgm(own, owner="playout"):
    assert own.acquire("pgm_video", owner, engine="playout")["ok"]
    assert own.acquire("pgm_audio", owner, engine="playout")["ok"]


def _events(bus, name):
    return [e for e in bus.history(limit=200) if e["event"] == name]


def test_start_pgm_requires_single_pgm_ownership():
    ctrl, own, dm, ad, bus = _make()
    ok, reason = ctrl.start_pgm(item_id="clip_1")
    assert ok is False and reason == "pgm_ownership_missing"
    assert ctrl.snapshot()["active"] is False
    assert own.owners()["pgm_video"] is None
    # 영상만 소유하고 오디오가 없으면 여전히 거부
    assert own.acquire("pgm_video", "playout", engine="playout")["ok"]
    ok, reason = ctrl.start_pgm()
    assert ok is False and reason == "pgm_ownership_missing"
    assert ad.snapshot()["outputs"] == {}
    assert ctrl.snapshot()["counters"]["start_failed"] == 2


def test_start_confirm_pairing_and_stop_1to1():
    ctrl, own, dm, ad, bus = _make()
    _give_pgm(own)
    ok, _ = ctrl.start_pgm(item_id="clip_1", generation=3, request_id="r1")
    assert ok is True
    snap = ctrl.snapshot()
    assert snap["phase"] == "phase5-output"
    assert snap["active"] is True
    assert snap["pgm"]["consumer_id"] == "playout"
    assert snap["pgm"]["device"] == "DeckLink Duo 2 (1)"
    assert snap["pgm"]["adapter_alive"] is True
    assert snap["pairing"] == {"owner": "playout", "paired": True, "reason": ""}
    assert snap["adapter"]["active_roles"] == ["pgm_out"]     # 단일 출력 싱크
    assert snap["hardware_required"] is False
    assert snap["hardware_verified"] is False                 # 시뮬레이션
    # 소유권은 playout 1명 그대로
    owners = own.owners()
    assert owners["pgm_video"]["consumer_id"] == "playout"
    assert owners["pgm_audio"]["consumer_id"] == "playout"

    assert ctrl.confirm_output() == (True, "")
    assert ctrl.confirm_output({"command_name": "PLAY"}) == (True, "")
    assert ctrl.sync_with_ownership()["paired"] is True
    # 같은 소유자 재시작 요청은 idempotent
    assert ctrl.start_pgm() == (True, "already_started")
    assert _events(bus, EVENT_OUTPUT_SDI_STARTED)
    assert _events(bus, EVENT_OUTPUT_SDI_STARTED)[0]["engine"] == "output"

    # 다른 소유자는 정지 못 시킴
    assert ctrl.stop_pgm(owner="other") == (False, "not_owner")
    assert ctrl.snapshot()["active"] is True
    assert ctrl.stop_pgm(reason="stop") == (True, "")
    assert ctrl.snapshot()["active"] is False
    assert ctrl.confirm_stopped() == (True, "")
    assert ctrl.confirm_output() == (False, "output_not_started")
    assert ad.confirm_output("pgm_out") == (False, "output_not_started")
    assert _events(bus, EVENT_OUTPUT_SDI_STOPPED)
    json.dumps(ctrl.snapshot())


def test_ownership_mismatch_blocks_confirm_and_recovery():
    ctrl, own, dm, ad, bus = _make()
    _give_pgm(own, "playout")
    assert ctrl.start_pgm()[0] is True
    # 소유권이 다른 소유자로 바뀐 상황을 만든다
    own.release("pgm_video", "playout")
    own.release("pgm_audio", "playout")
    _give_pgm(own, "other")
    ok, reason = ctrl.confirm_output()
    assert ok is False and reason == "output_pgm_owner_mismatch"
    assert ctrl.sync_with_ownership()["paired"] is False
    # 다른 소유자로 start_pgm 요청 → 기존 싱크 미해제로 차단
    assert ctrl.start_pgm(owner="other") == (False, "existing_owner_not_released")
    # 소유권이 없는데 복구로 임의로 다시 잡지 않는다
    ok, reason = ctrl.recover()
    assert ok is False and reason == "output_pgm_owner_mismatch"
    assert own.owners()["pgm_video"]["consumer_id"] == "other"
    assert own.owners()["pgm_audio"]["consumer_id"] == "other"


def test_recovery_after_adapter_death_keeps_same_owner_and_device():
    ad = SimulatedDeckLinkAdapter(die_after_frames=1)
    ctrl, own, dm, _, bus = _make(adapter=ad)
    _give_pgm(own)
    assert ctrl.start_pgm(item_id="a")[0] is True
    assert ad.publish("pgm_out", b"f" * 16, b"a" * 8)[0] is True
    assert ctrl.confirm_output() == (False, "output_not_alive")
    assert ctrl.recover_if_needed() == (True, "")
    assert ctrl.confirm_output() == (True, "")
    snap = ctrl.snapshot()
    assert snap["counters"]["recovery"] == 1
    assert snap["last_recovery"]["ok"] is True
    assert snap["pgm"]["device"] == "DeckLink Duo 2 (1)"
    assert snap["pgm"]["consumer_id"] == "playout"
    assert own.owners()["pgm_video"]["consumer_id"] == "playout"
    assert _events(bus, EVENT_OUTPUT_SDI_RECOVERY)
    # 건강하면 헬스체크는 복구를 하지 않는다
    assert ctrl.recover_if_needed() == (True, "healthy")
    assert ctrl.snapshot()["counters"]["recovery"] == 1


def test_recovery_failure_is_isolated_and_recorded():
    class DeadAfterStart(SimulatedDeckLinkAdapter):
        def recover(self, role="pgm_out"):
            return False, "output_recovery_failed"

    ctrl, own, dm, _, bus = _make(adapter=DeadAfterStart())
    _give_pgm(own)
    assert ctrl.start_pgm()[0] is True
    ok, reason = ctrl.recover()
    assert ok is False and reason == "output_recovery_failed"
    snap = ctrl.snapshot()
    assert snap["counters"]["recovery_failed"] == 1
    assert snap["last_recovery"]["ok"] is False
    assert _events(bus, EVENT_OUTPUT_SDI_FAILED)


def test_pvw_screen_preview_is_independent_of_pgm():
    ctrl, own, dm, ad, bus = _make()
    _give_pgm(own, "playout")
    assert ctrl.start_pgm()[0] is True
    pgm_before = {k: own.owners()[k] for k in ("pgm_video", "pgm_audio")}
    assert ctrl.start_pvw(item_id="next", mode="screen_preview") == (True, "")
    dev = dm.device_for("pvw_out")
    if dev:
        # Duo 2 기본 배정에는 pvw_out 이 없다 → 화면 PVW
        pass
    snap = ctrl.snapshot()
    assert snap["pvw"]["mode"] == "screen_preview"
    assert snap["pvw"]["consumer_id"] == "preview"
    owners = own.owners()
    assert owners["pvw_video"]["consumer_id"] == "preview"
    assert owners["pvw_audio"]["consumer_id"] == "preview"
    for k, v in pgm_before.items():
        assert owners[k] == v                       # PGM 소유권 무변경
    assert ctrl.confirm_output() == (True, "")
    assert ctrl.confirm_pvw() == (True, "")
    assert ad.snapshot()["active_roles"] == ["pgm_out"]   # 물리 PVW 출력 없음

    assert ctrl.stop_pvw() == (True, "")
    owners = own.owners()
    assert owners["pvw_video"] is None and owners["pvw_audio"] is None
    assert owners["pgm_video"]["consumer_id"] == "playout"
    assert ctrl.confirm_output() == (True, "")


def test_pvw_sdi_output_when_pvw_port_assigned():
    ctrl, own, dm, ad, bus = _make(settings=PWV_PORT_SETTINGS)
    _give_pgm(own)
    assert ctrl.start_pgm()[0] is True
    assert ctrl.start_pvw(item_id="next", mode="auto") == (True, "")
    snap = ctrl.snapshot()
    assert snap["pvw"]["mode"] == "sdi"
    assert snap["pvw"]["device"] == "DeckLink Duo 2 (4)"
    assert set(snap["adapter"]["active_roles"]) == {"pgm_out", "pvw_out"}
    assert ctrl.confirm_pvw() == (True, "")
    assert ctrl.confirm_output() == (True, "")
    # PVW 정지는 PGM 에 영향 없음
    assert ctrl.stop_pvw() == (True, "")
    assert ad.confirm_output("pvw_out") == (False, "output_not_started")
    assert ad.confirm_output("pgm_out") == (True, "")
    assert own.owners()["pgm_video"]["consumer_id"] == "playout"


def test_pvw_rejects_pgm_and_pvw_explicit_sdi_without_device():
    ctrl, own, dm, ad, bus = _make(adapter=NullDeckLinkAdapter(), devices=[])
    # 물리 pvw_out 장치가 없으면 명시적 sdi PVW 는 HARDWARE_REQUIRED
    ok, reason = ctrl.start_pvw(mode="sdi")
    assert ok is False and "HARDWARE_REQUIRED" in reason
    assert own.owners()["pvw_video"] is None


def test_null_adapter_and_no_device_fail_closed_hardware_required():
    ctrl, own, dm, ad, bus = _make(adapter=NullDeckLinkAdapter(), devices=[])
    _give_pgm(own)
    ok, reason = ctrl.start_pgm()
    assert ok is False and "HARDWARE_REQUIRED" in reason
    snap = ctrl.snapshot()
    assert snap["active"] is False
    assert snap["hardware_required"] is True
    assert snap["hardware_verified"] is False
    assert snap["counters"]["hardware_required_blocks"] >= 1
    assert _events(bus, EVENT_OUTPUT_SDI_FAILED)
    # 소유권은 그대로 남는다(컨트롤러가 소유권을 빼앗거나 지우지 않는다)
    assert own.owners()["pgm_video"]["consumer_id"] == "playout"
    assert ctrl.confirm_output() == (False, "output_not_started")


def test_real_adapter_without_devices_fails_closed():
    ad = DeckLinkAdapter()      # runner 없음
    ctrl, own, dm, _, bus = _make(adapter=ad, devices=[])
    _give_pgm(own)
    ok, reason = ctrl.start_pgm()
    assert ok is False and "HARDWARE_REQUIRED" in reason
    assert ctrl.snapshot()["hardware_required"] is True


def test_simulated_adapter_without_device_manager_uses_sim_device():
    ctrl, own, dm, ad, bus = _make(devices=[])
    _give_pgm(own)
    ok, _ = ctrl.start_pgm()
    assert ok is True
    assert ctrl.snapshot()["pgm"]["device"] == "SIM-PGM"
    assert ctrl.confirm_output() == (True, "")
    # 실제 adapter(시뮬레이션 아님)로 바꾸면 장치 없음으로 차단
    ctrl2, own2, _, _, _ = _make(adapter=DeckLinkAdapter(runner=None), devices=[])
    _give_pgm(own2)
    assert ctrl2.start_pgm()[0] is False
