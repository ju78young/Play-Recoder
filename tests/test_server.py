"""서버 핵심 기능 시험. 실행: python3 -m pytest tests/ 또는 python3 tests/test_server.py"""
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import server  # noqa: E402


def test_settings_roundtrip(tmp=None):
    old = server.SETTINGS_FILE
    with tempfile.TemporaryDirectory() as d:
        server.SETTINGS_FILE = Path(d) / "settings.json"
        try:
            assert server.load_settings()["drive_enabled"] is False
            server.save_settings({"drive_enabled": True, "rclone_remote": "gdrive:"})
            s = server.load_settings()
            assert s["drive_enabled"] is True
            assert s["rclone_remote"] == "gdrive:"
        finally:
            server.SETTINGS_FILE = old


def test_decklink_missing_is_graceful():
    devices, note = server.list_decklink_devices()
    assert isinstance(devices, list)
    if not devices:
        assert note  # 없으면 이유를 알려준다


def test_uploader_local_copy():
    with tempfile.TemporaryDirectory() as d:
        src = Path(d) / "a.mp4"
        src.write_bytes(b"x" * 1000)
        dest = str(Path(d) / "drive" / "폴더")
        ok, err = server.UPLOADER._upload_once(str(src), dest)
        assert ok, err
        assert (Path(dest) / "a.mp4").exists()


def test_uploader_no_rclone_drive_error():
    ok, err = server.UPLOADER._upload_once("/tmp/nonexistent.mp4", "gdrive:/폴더")
    if not server.shutil.which("rclone"):
        assert not ok and "rclone" in err


if __name__ == "__main__":
    test_settings_roundtrip()
    test_decklink_missing_is_graceful()
    test_uploader_local_copy()
    test_uploader_no_rclone_drive_error()
    print("all tests passed")


def test_validate_ports():
    assert server.validate_ports({"port_record_in": "A", "port_play_out": "B",
                                  "port_monitor_out": "C"}) == ""
    assert "같은 포트" in server.validate_ports(
        {"port_record_in": "A", "port_play_out": "A", "port_monitor_out": ""})
    assert server.validate_ports({"port_record_in": "", "port_play_out": "",
                                  "port_monitor_out": ""}) == ""


def test_monitor_select_not_recording():
    ok, msg = server.MONITOR.start(1, "__test__")
    assert not ok and "녹화 중이 아닙니다" in msg
    assert server.MONITOR.status()["running"] is False


def test_record_capacity():
    with tempfile.TemporaryDirectory() as d:
        hd264 = server.record_capacity("h264", "hd", d)
        assert hd264["total_mbps"] == 25.192
        assert hd264["bytes_per_hour"] == int(25.192e6 / 8 * 3600)
        assert hd264["disk_free"] > 0
        assert hd264["seconds_2ch"] == hd264["seconds_1ch"] // 2 or \
            abs(hd264["seconds_1ch"] - hd264["seconds_2ch"] * 2) <= 1
        # H.265는 H.264보다 오래, XDCAM은 해상도와 무관하게 같은 비트레이트
        assert server.record_capacity("h265", "hd", d)["seconds_1ch"] > hd264["seconds_1ch"]
        assert server.record_capacity("xdcam", "4k", d)["total_mbps"] == \
            server.record_capacity("xdcam", "hd", d)["total_mbps"] == 52.304
        # 없는 폴더는 상위 폴더 디스크로 계산
        assert server.record_capacity("h264", "hd", str(Path(d) / "없는폴더"))["disk_free"] > 0


def test_validate_ports_two_record_inputs():
    base = {"port_record_in": "A", "port_record_in2": "B",
            "port_play_out": "C", "port_monitor_out": "D"}
    assert server.validate_ports(base) == ""
    dup = {**base, "port_record_in2": "A"}
    assert "녹화 입력 2" in server.validate_ports(dup)


def test_stream_requires_recording_and_hides_key():
    ok, msg = server.STREAMER.start(1, "secret-key-123", False, 6000)
    assert not ok and "녹화를 먼저" in msg
    assert "secret-key-123" not in msg
    assert "secret-key-123" not in str(server.STREAMER.status())
    ok, msg = server.STREAMER.start(1, "k", False, 1234)
    assert not ok and "비트레이트" in msg


def test_stream_key_saved_separately_not_in_settings():
    old_key, old_settings = server.STREAM_KEY_FILE, server.SETTINGS_FILE
    with tempfile.TemporaryDirectory() as d:
        server.STREAM_KEY_FILE = Path(d) / "stream_key.txt"
        server.SETTINGS_FILE = Path(d) / "settings.json"
        try:
            server.save_stream_key("abcd-1234")
            assert server.load_saved_stream_key() == "abcd-1234"
            if os.name != "nt":
                assert oct(server.STREAM_KEY_FILE.stat().st_mode)[-3:] == "600"
            server.save_settings({"stream_channel": 2, "stream_bitrate": 9000})
            assert "abcd-1234" not in server.SETTINGS_FILE.read_text(encoding="utf-8")
            assert server.STREAMER.status()["has_saved_key"] is True
            assert "abcd-1234" not in str(server.STREAMER.status())
            server.clear_saved_stream_key()
            assert server.load_saved_stream_key() == ""
        finally:
            server.STREAM_KEY_FILE, server.SETTINGS_FILE = old_key, old_settings

def test_list_storage_devices():
    devs = server.list_storage_devices()
    assert devs and all(d["free"] >= 0 and d["total"] > 0 for d in devs)
    assert all(d["path"] and d["label"] for d in devs)
