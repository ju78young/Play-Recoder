"""v2.3.5 긴급 수정: 스탠바이 처리 중 멈춤(교착) 재현·회귀.

실기에서 v2.3.4가 '스탠바이 처리 중…'에 멈췄다. 원인: 명령 스레드는
COMMAND_GATE를 잡은 채 PROGRAM.lock을 기다리고, 상태 조회 스레드는
PROGRAM.lock을 잡은 채 COMMAND_GATE.status()의 잠금을 기다리는
잠금 순서 역전. 상태 조회는 명령 실행 중에도 막히면 안 된다.
"""
import sys
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import server  # noqa: E402


def test_status_does_not_deadlock_with_gated_command():
    gate_held = threading.Event()
    proceed = threading.Event()
    done = {}

    def command():
        def _run():
            gate_held.set()
            proceed.wait(5)
            with server.PROGRAM.lock:
                done["command"] = True
            return True, "ok"
        done["result"] = server.COMMAND_GATE.execute("standby_on", _run)

    def poll_status():
        done["status"] = server.PROGRAM.status()

    cmd_thread = threading.Thread(target=command, daemon=True)
    cmd_thread.start()
    assert gate_held.wait(5), "명령이 게이트를 잡지 못했습니다"

    status_thread = threading.Thread(target=poll_status, daemon=True)
    status_thread.start()
    # 상태 조회가 PROGRAM.lock을 잡고 게이트를 기다리는 상황을 만든다
    status_thread.join(0.5)
    proceed.set()

    cmd_thread.join(5)
    status_thread.join(5)
    assert not cmd_thread.is_alive(), "스탠바이 명령이 교착으로 멈췄습니다"
    assert not status_thread.is_alive(), "상태 조회가 교착으로 멈췄습니다"
    assert done.get("command") is True
    assert done["status"]["broadcast"]["command"]["busy"] in (True, False)


def test_gate_status_is_nonblocking_while_command_runs():
    gate_held = threading.Event()
    release = threading.Event()

    def command():
        def _run():
            gate_held.set()
            release.wait(5)
            return True, "ok"
        server.COMMAND_GATE.execute("standby_on", _run)

    t = threading.Thread(target=command, daemon=True)
    t.start()
    assert gate_held.wait(5)
    try:
        st = {}
        poller = threading.Thread(
            target=lambda: st.update(server.COMMAND_GATE.status()),
            daemon=True)
        poller.start()
        poller.join(2)
        assert not poller.is_alive(), "게이트 상태 조회가 명령을 기다리며 막혔습니다"
        assert st["busy"] is True
        assert st["active"] == "standby_on"
    finally:
        release.set()
        t.join(5)
