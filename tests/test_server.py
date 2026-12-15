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


def test_validate_ports_two_record_inputs():
    base = {"port_record_in": "A", "port_record_in2": "B",
            "port_play_out": "C", "port_monitor_out": "D"}
    assert server.validate_ports(base) == ""
    dup = {**base, "port_record_in2": "A"}
    assert "녹화 입력 2" in server.validate_ports(dup)
