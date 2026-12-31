"""v2.4.1 통합 시험 — 실경로 자원 잠금 연결 · 장치 레지스트리 · 충돌/동시성.

가상/모의 장치(가짜 TCP HyperDeck, __test__ 널 출력, 가짜 시계)로 소프트웨어
동작을 검증한다. 실제 DeckLink Duo 2·HyperDeck TCP 9993·Windows/macOS 실기
검증은 HARDWARE_REQUIRED 로 남아 있다.
"""
import json
import socket
import tempfile
import threading
import time
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

import server
from app.core.event_bus import (
    EVENT_RESOURCE_LOCK_ACQUIRED,
    EVENT_RESOURCE_LOCK_CONFLICT,
    EVENT_RESOURCE_LOCK_RELEASED,
    EVENT_RESOURCE_LEASE_EXPIRED,
    EventBus,
)
from app.core.hardware_lock import (
    LEASE_MISMATCH,
    PRIORITY_EMERGENCY,
    PRIORITY_MONITORING,
    PRIORITY_PGM,
    PRIORITY_PREVIEW,
    PRIORITY_RECORD,
    RESOURCE_LOCKED,
    HardwareLockManager,
)
from app.core.resource_manager import ResourceManager
from app.output.device_manager import (
    DEFAULT_PORT_ROLES,
    PORT_ROLES,
    DeviceManager,
)

DUO2 = [
    {"name": "DeckLink Duo 2 (1)", "input": True, "output": True, "numbered": True},
    {"name": "DeckLink Duo 2 (2)", "input": True, "output": True, "numbered": True},
    {"name": "DeckLink Duo 2 (3)", "input": True, "output": True, "numbered": True},
    {"name": "DeckLink Duo 2 (4)", "input": True, "output": True, "numbered": True},
]


def _reset_outputs():
    """전역 출력을 모두 끄고 잡아 둔 잠금·소유권을 정리한다."""
    for stop in (lambda: server.PROGRAM_OUT.stop(),
                 lambda: server.PVW_OUT.stop(),
                 lambda: server.PASSTHROUGH_OUT.stop(),
                 lambda: server.MONITOR.stop(),
                 lambda: server.PROGRAM.stop(),
                 lambda: server.PROGRAM.stop_clock()):
        try:
            stop()
        except Exception:
            pass
    for rec in server.RECORDERS.values():
        try:
            rec._release_hw_lock(reason="test_reset")
            with rec.lock:
                rec.state = "idle"
        except Exception:
            pass
    for obj in (server.PROGRAM_OUT, server.PVW_OUT, server.PASSTHROUGH_OUT,
                server.MONITOR):
        try:
            obj.last_lock_conflict = None
        except Exception:
            pass


class FakeHyperDeck:
    """가짜 HyperDeck TCP 9993 텍스트 서버 (시험용)."""

    def __init__(self, auto_state=True):
        self.auto_state = bool(auto_state)
        self.status = "stopped"
        self.received = []
        self._lock = threading.Lock()
        self._conns = []
        self.sock = socket.socket()
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        self.sock.listen(5)
        self._stop = False
        threading.Thread(target=self._accept_loop, daemon=True).start()

    @property
    def address(self):
        return f"127.0.0.1:{self.port}"

    def transport_commands(self):
        with self._lock:
            return [c for c in self.received if c in ("play", "record", "stop")]

    def _accept_loop(self):
        while not self._stop:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            with self._lock:
                self._conns.append(conn)
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def _handle(self, conn):
        try:
            conn.sendall(b"500 connection info:\nprotocol version: 1.11\n"
                         b"model: HyperDeck Studio Pro\n\n")
            f = conn.makefile("r", encoding="utf-8", newline="\n")
            for line in f:
                cmd = line.strip()
                with self._lock:
                    self.received.append(cmd)
                    if cmd in ("record", "play", "stop"):
                        if self.auto_state:
                            self.status = {"record": "record", "play": "play",
                                           "stop": "stopped"}[cmd]
                        body = "200 ok\n\n"
                    elif cmd == "transport info":
                        body = (f"208 transport info:\nstatus: {self.status}\n"
                                "speed: 100\nslot id: 1\nclip id: 1\n"
                                "display timecode: 01:00:00:00\n\n")
                    elif cmd == "slot info":
                        body = ("202 slot info:\nslot id: 1\nstatus: mounted\n"
                                "volume name: SSD1\nrecording time: 3600\n"
                                "video format: 1080i59.94\n\n")
                    else:
                        body = "200 ok\n\n"
                conn.sendall(body.encode())
        except Exception:
            pass
        finally:
            try:
                conn.close()
            except Exception:
                pass

    def close(self):
        self._stop = True
        try:
            self.sock.close()
        except Exception:
            pass
        with self._lock:
            conns = list(self._conns)
        for c in conns:
            try:
                c.close()
            except Exception:
                pass


# 1. 포트 역할 단일 원천 -----------------------------------------------------
def test_single_source_of_truth_default_port_roles():
    # 기본 포트 역할의 단일 원천은 app/output/device_manager.py 의 상수 하나뿐이다
    assert server._DECKLINK_DEFAULT_PORT_ROLES is DEFAULT_PORT_ROLES
    assert server.PORT_ROLES is PORT_ROLES
    expected = ["pgm_out", "rec_in", "passthrough_out", "none"]
    assert [DEFAULT_PORT_ROLES[i] for i in (1, 2, 3, 4)] == expected
    # server.py 기본 설정·정규화
    assert [e["role"] for e in server.DEFAULT_SETTINGS["decklink_ports"]] == expected
    assert [e["role"] for e in server.normalize_decklink_ports({})] == expected
    # DeviceManager 자동 배정도 같은 기본값을 따른다
    dm = DeviceManager(devices=DUO2)
    a = dm.assign()
    assert a["ok"] is True
    assert a["roles"] == {
        "pgm_out": "DeckLink Duo 2 (1)",
        "rec_in": "DeckLink Duo 2 (2)",
        "passthrough_out": "DeckLink Duo 2 (3)",
    }
    for port, role in DEFAULT_PORT_ROLES.items():
        assert dm.port_for(role) == port
    # v2.0.0 UBC 스위처 배치(1·2 입력 / 3 PGM / 4 PVW)는 설정으로 그대로 지정 가능
    ubc_ports = [
        {"port": 1, "role": "rec_in", "device": "DeckLink Duo 2 (1)"},
        {"port": 2, "role": "rec_in", "device": "DeckLink Duo 2 (2)"},
        {"port": 3, "role": "pgm_out", "device": "DeckLink Duo 2 (3)"},
        {"port": 4, "role": "pvw_out", "device": "DeckLink Duo 2 (4)"},
    ]
    norm = server.normalize_decklink_ports({"decklink_ports": ubc_ports})
    assert [e["role"] for e in norm] == ["rec_in", "rec_in", "pgm_out", "pvw_out"]
    dm_ubc = DeviceManager(devices=DUO2)
    a_ubc = dm_ubc.assign(ports=ubc_ports)
    assert a_ubc["ok"] is True
    assert a_ubc["roles"]["pgm_out"] == "DeckLink Duo 2 (3)"
    assert a_ubc["roles"]["pvw_out"] == "DeckLink Duo 2 (4)"
    assert a_ubc["screen_pvw"] is False


# 2. 잠금 단위 — 중복 PGM 거절·우선순위 보호·이벤트 -------------------------
def test_lock_manager_duplicate_pgm_rejected_with_event_and_priority_protection():
    bus = EventBus()
    lm = HardwareLockManager(bus)
    # 유휴 상태에서도 PGM 역할 자원은 미리보기/낮은 우선순위가 열 수 없다
    idle = lm.acquire("decklink.role:pgm_out", "preview",
                      priority=PRIORITY_PREVIEW, engine="preview_engine")
    assert idle["ok"] is False
    assert idle["code"] == RESOURCE_LOCKED
    assert idle["reason"] == "priority_protected"
    assert lm.owner_of("decklink.role:pgm_out") is None

    first = lm.acquire("decklink.role:pgm_out", "playout",
                       priority=PRIORITY_PGM, engine="playout")
    assert first["ok"] is True and first["reason"] == "acquired"
    lease_id = first["lease_id"]
    before = lm.owner_of("decklink.role:pgm_out")
    assert before["owner"] == "playout" and before["priority"] == PRIORITY_PGM

    # 미리보기의 중복 PGM 출력 요청 → RESOURCE_LOCKED, 1차 소유자 무변경
    dup = lm.acquire("decklink.role:pgm_out", "preview",
                     priority=PRIORITY_PREVIEW, engine="preview_engine")
    assert dup["ok"] is False
    assert dup["code"] == RESOURCE_LOCKED
    assert dup["owner"] == "playout"
    assert dup["lease_id"] == lease_id
    assert dup["reason"] == "priority_protected"
    after = lm.owner_of("decklink.role:pgm_out")
    assert after["lease_id"] == lease_id and after["owner"] == "playout"
    # P0 긴급 요청도 살아 있는 잠금을 강제로 빼앗지 못한다(설계 원칙)
    steal = lm.acquire("decklink.role:pgm_out", "emergency",
                       priority=PRIORITY_EMERGENCY)
    assert steal["ok"] is False and steal["code"] == RESOURCE_LOCKED
    assert lm.owner_of("decklink.role:pgm_out")["owner"] == "playout"

    conflicts = lm.conflicts()
    assert conflicts and conflicts[-1]["code"] == RESOURCE_LOCKED
    assert conflicts[-1]["owner"] == "playout"
    assert conflicts[-1]["requester"] == "emergency"
    ev_conf = bus.history(event=EVENT_RESOURCE_LOCK_CONFLICT)
    assert ev_conf and ev_conf[-1]["owner"] == "playout"
    assert ev_conf[-1]["requester"] == "emergency"
    assert ev_conf[-1]["code"] == RESOURCE_LOCKED
    ev_acq = bus.history(event=EVENT_RESOURCE_LOCK_ACQUIRED)
    assert len(ev_acq) == 1 and ev_acq[0]["lease_id"] == lease_id

    done = lm.release("decklink.role:pgm_out", owner="playout", lease_id=lease_id)
    assert done["ok"] is True and done["reason"] == "released"
    assert lm.owner_of("decklink.role:pgm_out") is None
    ev_rel = bus.history(event=EVENT_RESOURCE_LOCK_RELEASED)
    assert ev_rel and ev_rel[-1]["lease_id"] == lease_id


def test_lock_release_requires_owner_and_lease_token():
    lm = HardwareLockManager(EventBus())
    r = lm.acquire("decklink.device:DeckLink Duo 2 (3)", "passthrough",
                   priority=PRIORITY_MONITORING)
    token = r["lease_id"]
    # 남의 이름 + 맞는 토큰 / 같은 이름 + 틀린 토큰 / 토큰 없음 모두 거절
    bad_owner = lm.release("decklink.device:DeckLink Duo 2 (3)",
                           owner="preview", lease_id=token)
    assert bad_owner["ok"] is False and bad_owner["code"] == LEASE_MISMATCH
    bad_token = lm.release("decklink.device:DeckLink Duo 2 (3)",
                           owner="passthrough", lease_id="wrong-token")
    assert bad_token["ok"] is False and bad_token["code"] == LEASE_MISMATCH
    no_token = lm.release("decklink.device:DeckLink Duo 2 (3)",
                          owner="passthrough")
    assert no_token["ok"] is False and no_token["code"] == LEASE_MISMATCH
    still = lm.owner_of("decklink.device:DeckLink Duo 2 (3)")
    assert still["lease_id"] == token and still["owner"] == "passthrough"

    # 갱신도 토큰 확인
    assert lm.renew("decklink.device:DeckLink Duo 2 (3)", "wrong", ttl=5)["ok"] is False
    ren = lm.renew("decklink.device:DeckLink Duo 2 (3)", token, ttl=30)
    assert ren["ok"] is True and ren["expires_at"] is not None

    ok = lm.release("decklink.device:DeckLink Duo 2 (3)",
                    owner="passthrough", lease_id=token)
    assert ok["ok"] is True
    assert lm.owner_of("decklink.device:DeckLink Duo 2 (3)") is None
    # 이미 풀린 잠금은 멱등
    again = lm.release("decklink.device:DeckLink Duo 2 (3)",
                       owner="passthrough", lease_id=token)
    assert again["ok"] is True and again["reason"] == "already_free"


def test_stale_lease_ttl_expiry_reclaim_and_resource_manager_sync():
    now = {"t": 100.0}
    clock = lambda: now["t"]
    bus = EventBus()
    rm = ResourceManager(bus, clock=clock, psutil_module=None,
                         cpu_probe=lambda: 1.0, ram_probe=lambda: 1.0,
                         disk_probe=lambda path=None: {
                             "path": str(path), "total_bytes": 10 ** 9,
                             "used_bytes": 10 ** 8, "free_bytes": 9 * 10 ** 8,
                             "percent": 10.0},
                         gpu_probe=lambda: None)
    lm = HardwareLockManager(bus, resource_manager=rm, clock=clock)

    a = lm.acquire("decklink.role:pvw_out", "preview_once",
                   priority=PRIORITY_MONITORING, ttl=5.0)
    assert a["ok"] is True
    assert "preview_once" in rm.reservations("decklink.role:pvw_out")

    # 아직 살아 있는 소유자는 못 뺏는다
    now["t"] = 103.0
    blocked = lm.acquire("decklink.role:pvw_out", "other",
                         priority=PRIORITY_PGM)
    assert blocked["ok"] is False and blocked["code"] == RESOURCE_LOCKED
    assert blocked["owner"] == "preview_once"

    # 갱신하면 만료가 미뤄진다
    assert lm.renew("decklink.role:pvw_out", a["lease_id"], ttl=5.0)["ok"] is True
    now["t"] = 106.0
    assert lm.acquire("decklink.role:pvw_out", "other")["ok"] is False

    # TTL 만료 → 죽은 소유자의 잠금을 안전하게 회수하고 새 소유자가 획득
    now["t"] = 110.0
    b = lm.acquire("decklink.role:pvw_out", "preview_two",
                   priority=PRIORITY_MONITORING)
    assert b["ok"] is True and b["reason"] == "acquired"
    assert b["owner"] == "preview_two"
    snap = lm.snapshot()
    assert snap["expired"] and snap["expired"][-1]["owner"] == "preview_once"
    assert snap["expired"][-1]["release_reason"] == "expired"
    assert snap["counters"]["expired"] >= 1
    ev = bus.history(event=EVENT_RESOURCE_LEASE_EXPIRED)
    assert ev and ev[-1]["owner"] == "preview_once"
    # ResourceManager 예약 원장도 새 소유자만 남는다
    holders = rm.reservations("decklink.role:pvw_out")
    assert list(holders) == ["preview_two"]
    # 옛 소유자는 이제 남의 잠금을 토큰으로도 풀 수 없다
    old_try = lm.release("decklink.role:pvw_out", owner="preview_once",
                         lease_id=a["lease_id"])
    assert old_try["ok"] is False and old_try["code"] == LEASE_MISMATCH
    assert lm.owner_of("decklink.role:pvw_out")["lease_id"] == b["lease_id"]

    # 살아 있는 새 소유자도 우선순위로 뺏기지 않는다
    steal = lm.acquire("decklink.role:pvw_out", "emergency",
                       priority=PRIORITY_EMERGENCY)
    assert steal["ok"] is False and steal["code"] == RESOURCE_LOCKED
    assert lm.owner_of("decklink.role:pvw_out")["owner"] == "preview_two"


def test_acquire_many_is_atomic():
    lm = HardwareLockManager(EventBus())
    first = lm.acquire_many(["decklink.device:A", "decklink.device:B"],
                            "passthrough", priority=PRIORITY_MONITORING)
    assert first["ok"] is True
    assert set(first["leases"]) == {"decklink.device:A", "decklink.device:B"}
    # 두 번째 요청은 B 충돌 → 새로 잡으려던 C 도 남지 않는다(전부 아니면 전무)
    second = lm.acquire_many(["decklink.device:C", "decklink.device:B"],
                             "other_owner", priority=PRIORITY_MONITORING)
    assert second["ok"] is False and second["code"] == RESOURCE_LOCKED
    assert second["resource"] == "decklink.device:B"
    assert lm.owner_of("decklink.device:C") is None
    assert lm.owner_of("decklink.device:A")["owner"] == "passthrough"
    assert lm.owner_of("decklink.device:B")["owner"] == "passthrough"


# 3. server.py 실경로 — ProgramOut(PGM/PVW) ---------------------------------
def test_runtime_program_out_duplicate_pgm_rejected_and_first_owner_unaffected():
    _reset_outputs()
    try:
        app = server.broadcast_os()
        lm = app.hardware_locks
        ok, msg = server.PROGRAM_OUT.start("__test__")
        assert ok, msg
        lease = lm.owner_of("decklink.role:pgm_out")
        assert lease is not None
        assert lease["owner"] == "playout"
        assert lease["priority"] == PRIORITY_PGM
        assert app.output_ownership.owner("pgm_video")["consumer_id"] == "playout"
        assert app.output_ownership.owner("pgm_audio")["consumer_id"] == "playout"

        # 두 번째 PGM 출력 요청(다른 소유자) → RESOURCE_LOCKED 로 거절
        out2 = server.ProgramOut(server.PROGRAM.bus, "PGM", "port_pgm_out",
                                 owner="secondary_playout")
        ok2, msg2 = out2.start("__test__")
        assert ok2 is False
        assert "RESOURCE_LOCKED" in msg2
        assert out2.last_lock_conflict["code"] == RESOURCE_LOCKED
        assert out2.last_lock_conflict["owner"] == "playout"
        # 1차 소유자는 그대로 살아 있고 잠금 토큰도 바뀌지 않는다
        assert server.PROGRAM_OUT.running is True
        same = lm.owner_of("decklink.role:pgm_out")
        assert same["lease_id"] == lease["lease_id"]
        assert same["owner"] == "playout"
        assert any(e["event"] == EVENT_RESOURCE_LOCK_CONFLICT
                   and e.get("requester") == "secondary_playout"
                   for e in app.event_bus.history())
        # 다른 소유자·틀린 토큰으로는 이 잠금을 풀 수 없다
        wrong = lm.release("decklink.role:pgm_out", owner="preview",
                           lease_id=lease["lease_id"])
        assert wrong["ok"] is False and wrong["code"] == LEASE_MISMATCH
        assert lm.owner_of("decklink.role:pgm_out")["lease_id"] == lease["lease_id"]
        assert server.PROGRAM_OUT.running is True
    finally:
        _reset_outputs()
    app = server.broadcast_os()
    assert app.hardware_locks.owner_of("decklink.role:pgm_out") is None
    assert app.output_ownership.owner("pgm_video") is None


def test_preview_request_while_pgm_active_keeps_pgm_untouched():
    _reset_outputs()
    try:
        app = server.broadcast_os()
        lm = app.hardware_locks
        assert server.PROGRAM_OUT.start("__test__")[0]
        pgm_lease = lm.owner_of("decklink.role:pgm_out")
        assert pgm_lease["owner"] == "playout"

        # 미리보기(PVW 출력)가 켜져도 PGM 잠금·송출은 그대로
        ok, msg = server.PVW_OUT.start("__test__")
        assert ok, msg
        pvw_lease = lm.owner_of("decklink.role:pvw_out")
        assert pvw_lease["owner"] == "preview"
        assert pvw_lease["priority"] == PRIORITY_MONITORING
        assert pvw_lease["lease_id"] != pgm_lease["lease_id"]
        assert lm.owner_of("decklink.role:pgm_out")["lease_id"] == pgm_lease["lease_id"]
        assert server.PROGRAM_OUT.running is True
        assert app.output_ownership.owner("pvw_video")["consumer_id"] == "preview"
        assert app.output_ownership.owner("pgm_video")["consumer_id"] == "playout"

        # 미리보기 경로가 PGM 자원/채널을 직접 요청하면 fail-closed 로 거절
        r = lm.acquire("decklink.role:pgm_out", "preview",
                       priority=PRIORITY_PREVIEW)
        assert r["ok"] is False and r["code"] == RESOURCE_LOCKED
        oo_deny = app.output_ownership.acquire("pgm_video", "preview",
                                               engine="preview_engine")
        assert oo_deny["ok"] is False
        assert oo_deny["reason"] == "pvw_cannot_change_pgm"
        assert app.preview_manager.request_pgm_ownership()[0] is False
        assert app.preview_manager.pgm_untouched() is True
        # 미리보기 화면 프레임 제출은 소유권을 건드리지 않는다
        app.preview_manager.submit("pgm", b"frame")
        assert app.output_ownership.owner("pgm_video")["consumer_id"] == "playout"
        assert lm.owner_of("decklink.role:pgm_out")["lease_id"] == pgm_lease["lease_id"]
        assert server.PROGRAM_OUT.running is True
    finally:
        _reset_outputs()
    app = server.broadcast_os()
    assert app.hardware_locks.owner_of("decklink.role:pgm_out") is None
    assert app.hardware_locks.owner_of("decklink.role:pvw_out") is None


# 4. server.py 실경로 — Recorder 입력 잠금 ----------------------------------
def test_recorder_lock_blocks_conflict_and_releases_on_error(monkeypatch):
    _reset_outputs()
    app = server.broadcast_os()
    lm = app.hardware_locks
    rec = server.RECORDERS[1]
    device = "DeckLink Duo 2 (9)"
    held = lm.acquire(f"decklink.device:{device}", "preview",
                      priority=PRIORITY_PREVIEW)
    assert held["ok"] is True
    try:
        with tempfile.TemporaryDirectory() as d:
            ok, msg = rec.start(device, "h264", d, "blocked", gpu="cpu")
            assert ok is False
            assert "RESOURCE_LOCKED" in msg
            assert rec.last_lock_conflict["code"] == RESOURCE_LOCKED
            assert rec.last_lock_conflict["owner"] == "preview"
            assert rec.status()["state"] == "idle"
            assert lm.owner_of(f"decklink.device:{device}")["owner"] == "preview"

            # 잠금이 비면 시작 단계로 들어가고, ffmpeg 실행 오류가 나도 잠금을 풀어 데드락 없음
            lm.release(f"decklink.device:{device}", owner="preview",
                       lease_id=held["lease_id"])
            monkeypatch.setattr(server, "disk_guard", lambda *a, **k: ("", ""))
            def _boom(*args, **kwargs):
                raise RuntimeError("ffmpeg missing")
            monkeypatch.setattr(server, "_popen_hidden", _boom)
            ok2, msg2 = rec.start("DeckLink Duo 2 (8)", "h264", d, "err",
                                  gpu="cpu")
            assert ok2 is False
            assert rec.status()["state"] == "idle"
            assert lm.owner_of("decklink.device:DeckLink Duo 2 (8)") is None
    finally:
        _reset_outputs()
        lm.release(f"decklink.device:{device}", owner="preview",
                   lease_id=held["lease_id"])


# 5. HyperDeck — 전송 잠금·동시성·확인 상태 정직성 ---------------------------
def test_hyperdeck_play_vs_record_lock_conflict_and_confirmation():
    fake = FakeHyperDeck(auto_state=True)
    mgr = server.HyperDeckManager()
    _reset_outputs()
    app = server.broadcast_os()
    lm = app.hardware_locks
    try:
        ok, msg = mgr.connect(1, fake.address)
        assert ok, msg
        ok, msg = mgr.command(1, "play")
        assert ok, msg
        conf = mgr.confirmation(1)
        assert conf["command_sent"] is True
        assert conf["acknowledged"] is True
        assert conf["state_confirmed"] is True
        assert conf["observed_state"] == "play"
        lease = lm.owner_of("hyperdeck:1")
        assert lease["owner"] == "playback"
        assert lease["priority"] == PRIORITY_PGM
        sent_before = fake.transport_commands()
        assert sent_before == ["play"]

        # 같은 덱에 녹화 명령 → 소유자 충돌로 차단, 장치에는 아무것도 안 감
        ok2, msg2 = mgr.command(1, "record")
        assert ok2 is False
        assert "RESOURCE_LOCKED" in msg2
        conf2 = mgr.confirmation(1)
        assert conf2["command_sent"] is False
        assert conf2["code"] == RESOURCE_LOCKED
        assert conf2["blocked_by"] == "playback"
        assert fake.transport_commands() == sent_before
        assert fake.status == "play"
        assert lm.owner_of("hyperdeck:1")["owner"] == "playback"

        # PVW 큐잉(보조)도 재생 중인 덱을 빼앗지 못한다
        ok3, msg3 = mgr.cue_for_preview(1, "clip1")
        assert ok3 is False and "RESOURCE_LOCKED" in msg3
        assert fake.transport_commands() == sent_before

        # 정지하면 잠금이 풀리고, 그 뒤에는 녹화가 가능하다
        ok4, msg4 = mgr.command(1, "stop")
        assert ok4, msg4
        assert mgr.confirmation(1)["state_confirmed"] is True
        assert lm.owner_of("hyperdeck:1") is None
        ok5, msg5 = mgr.command(1, "record")
        assert ok5, msg5
        assert lm.owner_of("hyperdeck:1")["owner"] == "recording"
        ok6, msg6 = mgr.command(1, "play")
        assert ok6 is False and "RESOURCE_LOCKED" in msg6
        assert fake.transport_commands()[-1] == "record"
        ok7, _ = mgr.command(1, "stop")
        assert ok7 and lm.owner_of("hyperdeck:1") is None
    finally:
        mgr.disconnect(1)
        fake.close()
        _reset_outputs()
    assert lm.owner_of("hyperdeck:1") is None


def test_hyperdeck_concurrent_play_record_only_one_wins():
    fake = FakeHyperDeck(auto_state=True)
    mgr = server.HyperDeckManager()
    _reset_outputs()
    app = server.broadcast_os()
    lm = app.hardware_locks
    try:
        ok, msg = mgr.connect(1, fake.address)
        assert ok, msg
        barrier = threading.Barrier(2)
        results = {}

        def run(action):
            barrier.wait(timeout=5)
            results[action] = mgr.command(1, action)

        t1 = threading.Thread(target=run, args=("play",))
        t2 = threading.Thread(target=run, args=("record",))
        t1.start(); t2.start()
        t1.join(timeout=10); t2.join(timeout=10)
        assert set(results) == {"play", "record"}
        winners = [a for a, (ok_, _m) in results.items() if ok_]
        losers = [a for a, (ok_, _m) in results.items() if not ok_]
        assert len(winners) == 1 and len(losers) == 1
        assert "RESOURCE_LOCKED" in results[losers[0]][1]
        assert fake.transport_commands() == [winners[0]]
        lease = lm.owner_of("hyperdeck:1")
        assert lease is not None
        assert lease["owner"] == ("playback" if winners[0] == "play" else "recording")
        # 동시에 들어온 패자는 충돌 기록을 남긴다
        assert any(c["code"] == RESOURCE_LOCKED and c["resource"] == "hyperdeck:1"
                   for c in lm.conflicts())
        ok_stop, _ = mgr.command(1, "stop")
        assert ok_stop and lm.owner_of("hyperdeck:1") is None
    finally:
        mgr.disconnect(1)
        fake.close()
        _reset_outputs()


def test_hyperdeck_ack_without_state_confirmation_and_offline_honesty():
    # 장치가 200 응답은 했지만 실제 transport 상태가 바뀌지 않은 경우
    fake = FakeHyperDeck(auto_state=False)
    mgr = server.HyperDeckManager()
    _reset_outputs()
    app = server.broadcast_os()
    lm = app.hardware_locks
    try:
        ok, msg = mgr.connect(1, fake.address)
        assert ok, msg
        ok, msg = mgr.command(1, "play")
        assert ok is True                    # 명령은 접수됨(ack)
        conf = mgr.confirmation(1)
        assert conf["command_sent"] is True
        assert conf["acknowledged"] is True
        assert conf["state_confirmed"] is False   # 장치 상태는 아직 stopped
        assert conf["observed_state"] == "stopped"
        assert "HARDWARE" not in msg
        # 장치가 정지로 확인되면 잠금도 남지 않는다
        assert lm.owner_of("hyperdeck:1") is None
    finally:
        mgr.disconnect(1)
        fake.close()

    # 오프라인: 명령 전송 없음·성공 가장 없음·잠금도 잡지 않음
    off = server.HyperDeckManager()
    ok, msg = off.command(1, "play")
    assert ok is False
    assert "연결되어 있지 않습니다" in msg
    conf = off.confirmation(1)
    assert conf["command_sent"] is False
    assert conf["acknowledged"] is False
    assert conf["state_confirmed"] is False
    assert conf["offline"] is True
    assert conf["hardware_required"] is True
    assert conf["code"] == "OFFLINE"
    assert lm.owner_of("hyperdeck:1") is None


# 6. /api/os/status · HTTP 409 구조화 오류 · 장치 레지스트리 -----------------
def test_os_status_exposes_live_owners_leases_conflicts_and_hyperdeck_registry(monkeypatch):
    _reset_outputs()
    fake = FakeHyperDeck(auto_state=True)
    old_settings = server.SETTINGS_FILE
    old_port = server.PORT
    tmp = tempfile.TemporaryDirectory()
    server.SETTINGS_FILE = Path(tmp.name) / "settings.json"
    server.save_settings({"hyperdeck1_ip": fake.address})
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
    port = httpd.server_address[1]
    server.PORT = port
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        ok, msg = server.HYPERDECKS.connect(1, fake.address)
        assert ok, msg

        def post(path, body):
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}{path}",
                data=json.dumps(body).encode("utf-8"),
                headers={"Content-Type": "application/json",
                         "X-Session-Token": server.SESSION_TOKEN})
            try:
                with urllib.request.urlopen(req, timeout=15) as resp:
                    return resp.status, json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as exc:
                return exc.code, json.loads(exc.read().decode("utf-8"))

        status, body = post("/api/hyperdeck/command",
                            {"deck": 1, "action": "play"})
        assert status == 200 and body["ok"] is True
        assert body["confirmation"]["command_sent"] is True
        assert body["confirmation"]["state_confirmed"] is True

        # 다른 소유자(녹화)의 충돌 요청 → HTTP 409 + 구조화 RESOURCE_LOCKED
        status, body = post("/api/hyperdeck/command",
                            {"deck": 1, "action": "record"})
        assert status == 409
        assert body["ok"] is False
        assert body["code"] == RESOURCE_LOCKED
        assert body["owner"] == "playback"
        assert body["resource"] == "hyperdeck:1"
        assert body["confirmation"]["command_sent"] is False
        assert body["confirmation"]["code"] == RESOURCE_LOCKED

        # PGM 출력도 켜서 실경로 활성 소유자를 /api/os/status 에서 확인
        assert server.PROGRAM_OUT.start("__test__")[0]
        with urllib.request.urlopen(
                f"http://127.0.0.1:{port}/api/os/status", timeout=15) as resp:
            assert resp.status == 200
            snap = json.loads(resp.read().decode("utf-8"))
        assert snap["ok"] is True
        # 활성 소유자 + 임대(lease) 상태
        locks = snap["locks"]
        assert locks["active"]["hyperdeck:1"]["owner"] == "playback"
        assert locks["active"]["hyperdeck:1"]["lease_id"]
        assert locks["active"]["hyperdeck:1"]["priority"] == PRIORITY_PGM
        assert locks["active"]["decklink.role:pgm_out"]["owner"] == "playout"
        assert locks["active"]["decklink.role:pgm_out"]["lease_id"]
        assert "expires_at" in locks["active"]["decklink.role:pgm_out"]
        # 최근 충돌 이벤트
        assert any(c["code"] == RESOURCE_LOCKED and c["resource"] == "hyperdeck:1"
                   and c["requester"] == "recording"
                   for c in locks["conflicts"])
        assert any(e["event"] == EVENT_RESOURCE_LOCK_CONFLICT
                   and e.get("resource") == "hyperdeck:1"
                   for e in snap["events"])
        # 통합 장치 레지스트리 — HyperDeck(type=hyperdeck) 과 현재 소유자·임대
        reg = {d["device_id"]: d for d in snap["device_registry"]}
        assert "hyperdeck:1" in reg and "hyperdeck:2" in reg
        hd1 = reg["hyperdeck:1"]
        assert hd1["device_type"] == "hyperdeck"
        assert hd1["host"] == "127.0.0.1" and hd1["port"] == fake.port
        assert hd1["capabilities"] == ["playback", "record"]
        assert hd1["status"] == "online" and hd1["connected"] is True
        assert hd1["hardware_required"] is False
        assert hd1["current_owner"] == "playback"
        assert hd1["lease_id"] == locks["active"]["hyperdeck:1"]["lease_id"]
        assert "lease_expires_at" in hd1 and hd1["locked"] is True
        hd2 = reg["hyperdeck:2"]
        assert hd2["device_type"] == "hyperdeck"
        assert hd2["status"] == "offline" and hd2["hardware_required"] is True

        # 충돌난 /api/output/start 도 409 + RESOURCE_LOCKED 구조로 응답
        server.PROGRAM_OUT.stop()
        lm = server.broadcast_os().hardware_locks
        holder = lm.acquire("decklink.role:pgm_out", "playout_alt",
                            priority=PRIORITY_PGM)
        assert holder["ok"] is True
        try:
            status, body = post("/api/output/start", {"kind": "pgm"})
            assert status == 409
            assert body["ok"] is False
            assert body["code"] == RESOURCE_LOCKED
            assert body["owner"] == "playout_alt"
            assert body["resource"] == "decklink.role:pgm_out"
        finally:
            lm.release("decklink.role:pgm_out", owner="playout_alt",
                       lease_id=holder["lease_id"])
    finally:
        try:
            server.HYPERDECKS.command(1, "stop")
        except Exception:
            pass
        try:
            server.HYPERDECKS.disconnect(1)
        except Exception:
            pass
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=3)
        server.PORT = old_port
        server.SETTINGS_FILE = old_settings
        fake.close()
        tmp.cleanup()
        _reset_outputs()
