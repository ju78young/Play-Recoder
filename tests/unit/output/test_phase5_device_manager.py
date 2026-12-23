"""Phase 5 단위 시험 — DeviceManager(장치 탐지·포트 배정·fail-closed HARDWARE_REQUIRED)."""
import json

from app.output import (
    DeviceManager,
    HARDWARE_REQUIRED_MESSAGE,
    PHASE5_PHASE,
)

DUO2 = [
    {"name": "DeckLink Duo 2 (1)", "input": True, "output": True, "numbered": True},
    {"name": "DeckLink Duo 2 (2)", "input": True, "output": True, "numbered": True},
    {"name": "DeckLink Duo 2 (3)", "input": True, "output": True, "numbered": True},
    {"name": "DeckLink Duo 2 (4)", "input": True, "output": True, "numbered": True},
]
ULTRASTUDIO_4K_MINI = [
    {"name": "Blackmagic UltraStudio 4K Mini", "input": True, "output": True},
]
MINI_RECORDER = [
    {"name": "Blackmagic UltraStudio Mini Recorder", "input": True, "output": False},
]
MINI_MONITOR = [
    {"name": "Blackmagic UltraStudio Mini Monitor", "input": False, "output": True},
]


def test_no_probe_fails_closed_hardware_required():
    dm = DeviceManager()
    assert dm.devices() == []
    assert dm.hardware_available() is False
    ok, reason = dm.require_hardware("pgm_out")
    assert ok is False and "HARDWARE_REQUIRED" in reason
    snap = dm.snapshot()
    assert snap["phase"] == PHASE5_PHASE
    assert snap["available"] is False
    assert snap["hardware_required"] is True
    assert "HARDWARE_REQUIRED" in snap["hardware_note"]
    assert snap["clock"] == "time.monotonic"
    assert snap["counters"]["hardware_required"] >= 1
    json.dumps(snap)


def test_duo2_four_port_default_assignment():
    dm = DeviceManager(devices=DUO2)
    assert dm.output_available() is True and dm.input_available() is True
    a = dm.assign()
    assert a["ok"] is True and a["reason"] == ""
    assert a["full_duplex"] is False
    assert a["screen_pvw"] is True
    assert a["roles"] == {
        "pgm_out": "DeckLink Duo 2 (1)",
        "rec_in": "DeckLink Duo 2 (2)",
        "passthrough_out": "DeckLink Duo 2 (3)",
    }
    assert dm.port_for("pgm_out") == 1
    assert dm.port_for("rec_in") == 2
    assert dm.port_for("passthrough_out") == 3
    assert dm.port_for("none") == 4
    assert dm.require_hardware("pgm_out") == (True, "")
    assert dm.hardware_available() is True
    snap = dm.snapshot()
    assert snap["available"] is True and snap["hardware_required"] is False
    assert len(snap["outputs"]) == 4 and len(snap["inputs"]) == 4


def test_ultrastudio_4k_mini_full_duplex_auto_assignment():
    dm = DeviceManager(devices=ULTRASTUDIO_4K_MINI)
    a = dm.assign()
    assert a["ok"] is True
    assert a["full_duplex"] is True
    assert a["roles"]["pgm_out"] == "Blackmagic UltraStudio 4K Mini"
    assert a["roles"]["rec_in"] == "Blackmagic UltraStudio 4K Mini"
    assert a["screen_pvw"] is True
    # 1포트 장치에서 pvw_out 은 물리 출력 없이 화면 PVW 허용
    assert dm.require_hardware("pvw_out") == (True, "")
    assert dm.require_hardware("pgm_out") == (True, "")


def test_input_only_output_only_devices_and_missing_role_fail_closed():
    rec = DeviceManager(devices=MINI_RECORDER)
    assert rec.output_available() is False
    assert rec.require_hardware("pgm_out")[0] is False
    assert "HARDWARE_REQUIRED" in rec.require_hardware("pgm_out")[1]

    mon = DeviceManager(devices=MINI_MONITOR)
    assert mon.input_available() is False
    assert mon.require_hardware("rec_in")[0] is False
    assert "HARDWARE_REQUIRED" in mon.require_hardware("rec_in")[1]
    assert mon.assign()["roles"].get("pgm_out") == "Blackmagic UltraStudio Mini Monitor"


def test_duplex_conflict_and_capability_checks_block_assignment():
    # full-duplex 가 아닌 Duo 2 포트 하나를 입·출력에 동시에 쓰려 하면 차단
    ports = [
        {"port": 1, "role": "pgm_out", "device": "DeckLink Duo 2 (2)"},
        {"port": 2, "role": "rec_in", "device": "DeckLink Duo 2 (2)"},
        {"port": 3, "role": "passthrough_out", "device": "DeckLink Duo 2 (3)"},
        {"port": 4, "role": "none", "device": ""},
    ]
    dm = DeviceManager(devices=DUO2)
    a = dm.assign(ports=ports)
    assert a["ok"] is False
    assert "duplex_conflict" in a["reason"]

    # 출력 전용 장치에 입력 역할을 주면 차단
    dm2 = DeviceManager(devices=MINI_MONITOR)
    ports2 = [
        {"port": 1, "role": "rec_in", "device": "Blackmagic UltraStudio Mini Monitor"},
        {"port": 2, "role": "pgm_out", "device": "Blackmagic UltraStudio Mini Monitor"},
        {"port": 3, "role": "none", "device": ""},
        {"port": 4, "role": "none", "device": ""},
    ]
    a2 = dm2.assign(ports=ports2)
    assert a2["ok"] is False
    assert "device_cannot_input" in a2["reason"]

    # 없는 장치 이름
    a3 = dm.assign(ports=[
        {"port": 1, "role": "pgm_out", "device": "없는 장치"},
        {"port": 2, "role": "none", "device": ""},
        {"port": 3, "role": "none", "device": ""},
        {"port": 4, "role": "none", "device": ""},
    ])
    assert a3["ok"] is False and "device_not_found" in a3["reason"]


def test_probe_exception_is_isolated_and_gpu_audio_probes():
    calls = {"n": 0}

    def bad_probe(force=False):
        calls["n"] += 1
        raise RuntimeError("ffmpeg missing")

    dm = DeviceManager(probe=bad_probe,
                       gpu_probe=lambda: {"available": True, "name": "RTX 4070"},
                       audio_probe=lambda: {"inputs": 2, "outputs": 4})
    assert dm.devices() == []
    assert calls["n"] == 1
    snap = dm.snapshot()
    assert snap["available"] is False
    assert "ffmpeg missing" in snap["discovery_error"]
    assert snap["gpu"]["available"] is True
    assert snap["gpu"]["name"] == "RTX 4070"
    assert snap["audio"]["available"] is True
    assert snap["audio"]["outputs"] == 4
    # 프로브 없음 기본값은 GPU·오디오도 미검증으로 둔다
    base = DeviceManager().snapshot()
    assert base["gpu"]["available"] is False
    assert base["gpu"]["hardware_required"] is True
    assert base["audio"]["available"] is False


def test_probe_devices_are_normalized():
    dm = DeviceManager(probe=lambda force=False: [
        {"name": "DeckLink Duo 2 (1)", "input": True, "output": True},
        {"name": "UltraStudio 4K Mini", "input": True, "output": True},
    ])
    names = [d["name"] for d in dm.devices()]
    assert names == ["DeckLink Duo 2 (1)", "UltraStudio 4K Mini"]
    infos = {d["name"]: d for d in dm.devices()}
    assert infos["DeckLink Duo 2 (1)"]["kind"] == "duplex"
    assert infos["DeckLink Duo 2 (1)"]["numbered"] is True
    assert infos["UltraStudio 4K Mini"]["kind"] == "full_duplex"
    assert infos["UltraStudio 4K Mini"]["full_duplex"] is True
