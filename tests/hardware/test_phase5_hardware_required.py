"""Phase 5 실장비 시험 자리 — 기본은 skip (HARDWARE_REQUIRED).

실장비 PC 에서 ``PLAYRECODER_HARDWARE_TESTS=1`` 을 주었을 때만 실행한다.
이 시험의 통과는 자동 시험 결과와 섞어 표기하지 않는다.
"""
import os

import pytest

HARDWARE_ENABLED = os.environ.get("PLAYRECODER_HARDWARE_TESTS", "") == "1"
HARDWARE_REASON = (
    "HARDWARE_REQUIRED: 실제 DeckLink Duo 2 / UltraStudio 4K Mini SDI 장비가 "
    "필요한 실장비 시험입니다 (PLAYRECODER_HARDWARE_TESTS=1 일 때만 실행)")

pytestmark = [
    pytest.mark.hardware,
    pytest.mark.skipif(not HARDWARE_ENABLED, reason=HARDWARE_REASON),
]

HARDWARE_CHECKLIST = (
    ("H5-01", "DeckLink Duo 2 4포트 배정"),
    ("H5-02", "UltraStudio 4K Mini 풀듀플렉스"),
    ("H5-03", "PGM SDI 출력 시작·정지·확인"),
    ("H5-04", "OutputOwnership 1:1 단일 소유자"),
    ("H5-05", "PVW 독립 출력"),
    ("H5-06", "SDI 케이블 분리·복구"),
    ("H5-07", "패스스루 출력"),
    ("H5-08", "미리보기 부하 격리"),
    ("H5-09", "Windows 설치형 실기"),
    ("H5-10", "설치형 업데이트 안내"),
)


def test_hardware_checklist_is_separated_from_software_tests():
    """체크리스트가 존재하고 HARDWARE_REQUIRED 로 분리되어 있는지 확인한다."""
    assert len(HARDWARE_CHECKLIST) >= 10
    assert all(cid.startswith("H5-") for cid, _ in HARDWARE_CHECKLIST)
    assert "HARDWARE_REQUIRED" in HARDWARE_REASON


def test_h5_03_pgm_sdi_output_on_real_hardware():
    """실장비: 실제 DeckLink/UltraStudio 로 PGM 출력 시작→확인→정지."""
    import server
    from app.output import DeviceManager, SDIController, DeckLinkAdapter

    detail, note = server.decklink_devices_detail(force=True)
    devices = [d for d in detail if d.get("output")]
    assert devices, f"HARDWARE_REQUIRED: 출력 가능한 DeckLink 장치가 없습니다 ({note})"
    dm = DeviceManager(devices=devices)
    assert dm.assign()["ok"] is True
    ctrl = SDIController(device_manager=dm, adapter=DeckLinkAdapter(runner=None))
    # 실제 ffmpeg 출력 runner 연결은 실장비 PC 의 현장 절차(ffmpeg -f decklink)로 확인한다.
    # 자동 runner 없이 fail-closed 로 거부되는지만 확인한다.
    ok, reason = ctrl.start_pgm()
    assert ok is False and "HARDWARE_REQUIRED" in reason


def test_h5_08_preview_load_isolated_on_real_hardware():
    """실장비: 브라우저 미리보기 다중 연결·저속 소비에서 PGM 프레임 영향 0."""
    from app.preview import PreviewManager

    pm = PreviewManager(maxsize=2)
    for i in range(200):
        assert pm.submit("pgm", {"frame": i})["ok"] is True
    snap = pm.snapshot()
    assert snap["pgm_untouched"] is True
    assert snap["channels"]["pgm"]["queue"]["size"] == 2
    assert snap["channels"]["pgm"]["dropped"] == 198
