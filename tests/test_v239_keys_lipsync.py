"""v2.3.9: 송출 ON/OFF는 버튼 전용, 송출 립싱크 유지."""
import threading
import server


def test_cue_does_not_turn_output_on(monkeypatch):
    started = []
    monkeypatch.setattr(server.PROGRAM, "standby", lambda index=None: (True, "cue"))
    monkeypatch.setattr(server.PROGRAM, "_cue_pvw_async", lambda *a, **k: None)
    monkeypatch.setattr(server, "pgm_output_start",
                        lambda: (started.append(1), (True, ""))[1])
    assert server.cue_pgm(0)[0] and not started


def test_late_audio_is_dropped_so_sync_returns():
    dec = server.RawDecoder("t", [], server.program_standard())
    dec._run = True
    dec.audio_buf += b"\x01" * 40
    assert len(dec.take_audio(20, timeout=0)) == 80   # 40바이트는 무음
    dec.audio_buf += b"\x02" * 40 + b"\x03" * 80     # 늦은 40 + 다음 80
    assert dec.take_audio(20, timeout=0) == b"\x03" * 80


def test_congested_output_keeps_pair_counts_equal():
    bus = server.ProgramBus()
    out = server.ProgramOut(bus, "PGM", "port_pgm_out")
    out._run = True
    t = threading.Thread(target=out._feed, daemon=True)
    t.start()
    for i in range(30):                  # 아무도 꺼내지 않는다 = 출력 정체
        bus.publish(b"f", b"a")
        threading.Event().wait(0.01)
    out._run = False
    t.join(2)
    assert out._frame_q.qsize() == out._audio_q.qsize() == 4
    assert not out._pair_state.get("audio_debt")
