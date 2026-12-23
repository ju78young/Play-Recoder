"""Phase 5 단위 시험 — DeckLinkAdapter / Simulated / Null · Passthrough."""
import json

from app.output import (
    DeckLinkAdapter,
    NullDeckLinkAdapter,
    Passthrough,
    SimulatedDeckLinkAdapter,
    SimulatedPassthrough,
)


class FakeHandle:
    def __init__(self, *, alive=True, fail_write=False):
        self.alive = alive
        self.fail_write = fail_write
        self.writes = []

    def write(self, frame, audio):
        if self.fail_write:
            raise OSError("sdi write failed")
        self.writes.append((frame, audio))

    def stop(self):
        self.alive = False


def test_null_adapter_fails_closed_hardware_required():
    ad = NullDeckLinkAdapter()
    assert ad.available() is False
    ok, reason = ad.start("pgm_out", "DeckLink Duo 2 (1)")
    assert ok is False and "HARDWARE_REQUIRED" in reason
    assert ad.confirm_output("pgm_out") == (False, "output_not_started")
    assert ad.confirm_stopped() == (True, "")
    snap = ad.snapshot()
    assert snap["simulated"] is False
    assert snap["hardware_required"] is True
    assert snap["hardware_verified"] is False
    assert "HARDWARE_REQUIRED" in snap["hardware_note"]
    assert snap["counters"]["hardware_required_blocks"] == 1


def test_real_adapter_without_runner_is_fail_closed():
    ad = DeckLinkAdapter()
    assert ad.available() is False
    ok, reason = ad.start("pgm_out", "DeckLink Duo 2 (1)")
    assert ok is False and "HARDWARE_REQUIRED" in reason
    assert ad.snapshot()["hardware_required"] is True


def test_runner_exception_is_isolated_into_state():
    def bad_runner(role, device, std):
        raise RuntimeError("decklink open failed")

    ad = DeckLinkAdapter(runner=bad_runner)
    assert ad.available() is True
    ok, reason = ad.start("pgm_out", "DeckLink Duo 2 (1)")
    assert ok is False and "output_adapter_error" in reason
    snap = ad.snapshot()
    assert snap["counters"]["errors"] == 1
    assert "decklink open failed" in snap["last_error"]
    assert snap["outputs"] == {}


def test_real_adapter_runner_start_publish_confirm_and_stop():
    handles = []

    def runner(role, device, std):
        h = FakeHandle()
        handles.append((role, device, std, h))
        return h

    ad = DeckLinkAdapter(runner=runner)
    assert ad.available() is True
    ok, _ = ad.start("pgm_out", "DeckLink Duo 2 (1)", owner="playout")
    assert ok is True
    assert handles[0][0] == "pgm_out" and handles[0][1] == "DeckLink Duo 2 (1)"
    assert ad.confirm_output("pgm_out") == (True, "")
    ok, _ = ad.publish("pgm_out", frame=b"f" * 100, audio=b"a" * 40)
    assert ok is True
    snap = ad.snapshot()
    assert snap["outputs"]["pgm_out"]["frames"] == 1
    assert snap["outputs"]["pgm_out"]["bytes"] == 140
    assert snap["active_roles"] == ["pgm_out"]
    # 같은 장치 재요청은 idempotent
    assert ad.start("pgm_out", "DeckLink Duo 2 (1)") == (True, "already_running")
    assert len(handles) == 1

    # 쓰기 예외 격리
    handles[0][3].fail_write = True
    ok, reason = ad.publish("pgm_out", frame=b"x")
    assert ok is False and "output_write_error" in reason
    assert ad.snapshot()["counters"]["errors"] == 1

    assert ad.stop("pgm_out") == (True, "")
    assert ad.confirm_stopped("pgm_out") == (True, "")
    assert ad.confirm_output("pgm_out") == (False, "output_not_started")


def test_simulated_adapter_flow_death_and_recovery():
    ad = SimulatedDeckLinkAdapter(die_after_frames=2)
    snap = ad.snapshot()
    assert snap["simulated"] is True
    assert snap["hardware_required"] is False
    assert snap["hardware_verified"] is False       # 시뮬레이션은 실장비 검증 아님

    assert ad.start("pgm_out", "SIM-PGM", owner="playout")[0] is True
    assert ad.publish("pgm_out", b"f" * 10, b"a" * 4)[0] is True
    assert ad.confirm_output("pgm_out") == (True, "")
    assert ad.publish("pgm_out", b"f" * 10, b"a" * 4)[0] is True
    # 두 프레임 뒤 시뮬레이션 장치가 죽는다
    assert ad.confirm_output("pgm_out") == (False, "output_not_alive")
    ok, _ = ad.recover("pgm_out")
    assert ok is True
    assert ad.confirm_output("pgm_out") == (True, "")
    assert ad.snapshot()["counters"]["restarts"] == 1
    ad.stop("pgm_out")
    assert ad.confirm_stopped("pgm_out") == (True, "")


def test_simulated_adapter_start_failure():
    ad = SimulatedDeckLinkAdapter(fail_start=True)
    ok, reason = ad.start("pgm_out", "SIM-PGM")
    assert ok is False and reason
    assert ad.confirm_output("pgm_out") == (False, "output_not_started")


def test_passthrough_fail_closed_and_simulated_flow():
    p = Passthrough()
    assert p.available() is False
    ok, reason = p.start("DeckLink Duo 2 (2)", "DeckLink Duo 2 (3)")
    assert ok is False and "HARDWARE_REQUIRED" in reason
    snap = p.snapshot()
    assert snap["hardware_required"] is True
    assert snap["hardware_verified"] is False

    sp = SimulatedPassthrough()
    assert sp.start("", "DeckLink Duo 2 (3)") == (False, "passthrough_device_missing")
    ok, _ = sp.start("DeckLink Duo 2 (2)", "DeckLink Duo 2 (3)")
    assert ok is True
    assert sp.start("DeckLink Duo 2 (2)", "DeckLink Duo 2 (3)") == (True, "already_running")
    assert sp.confirm_output() == (True, "")
    assert sp.publish(b"ts" * 50)[0] is True
    snap = sp.snapshot()
    assert snap["active"]["frames"] == 1
    assert snap["active"]["bytes"] == 100
    assert snap["active"]["input_device"] == "DeckLink Duo 2 (2)"
    assert snap["simulated"] is True and snap["hardware_verified"] is False
    assert sp.recover()[0] is True
    assert sp.snapshot()["counters"]["restarts"] == 1
    assert sp.stop() == (True, "")
    assert sp.confirm_stopped() == (True, "")
    json.dumps(snap)


def test_passthrough_runner_exception_isolated():
    def bad_runner(inp, out, std):
        raise OSError("input port busy")

    p = Passthrough(runner=bad_runner)
    ok, reason = p.start("in", "out")
    assert ok is False and "passthrough_adapter_error" in reason
    assert p.snapshot()["counters"]["errors"] == 1
