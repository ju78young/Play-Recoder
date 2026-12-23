"""Output Controller 패키지 — Phase 5 SDI 출력 분리.

- ``device_manager.py``   : :class:`DeviceManager` — DeckLink Duo 2 / UltraStudio 4K Mini /
  GPU / 오디오 포트 배정 (실장치 없으면 fail-closed ``HARDWARE_REQUIRED``)
- ``decklink_adapter.py`` : :class:`DeckLinkAdapter` — SDI 출력 인터페이스 래퍼(예외 격리),
  :class:`SimulatedDeckLinkAdapter`(시험 시뮬레이션), :class:`NullDeckLinkAdapter`(기본 fail-closed)
- ``sdi_controller.py``   : :class:`SDIController`(별칭 :data:`OutputController`) — PGM/PVW
  시작·정지·복구, ``OutputOwnership`` 1:1 연결, ``confirm_output`` 확인
- ``passthrough.py``      : :class:`Passthrough` — 입력 SDI 패스스루 어댑터 인터페이스
"""
from .device_manager import (
    HARDWARE_REQUIRED,
    HARDWARE_REQUIRED_MESSAGE,
    PHASE5_PHASE,
    PORT_ROLES,
    DeviceManager,
)
from .decklink_adapter import (
    DeckLinkAdapter,
    HARDWARE_REQUIRED_OUTPUT_MESSAGE,
    NullDeckLinkAdapter,
    SimulatedDeckLinkAdapter,
)
from .passthrough import Passthrough, SimulatedPassthrough
from .sdi_controller import (
    EVENT_OUTPUT_SDI_FAILED,
    EVENT_OUTPUT_SDI_RECOVERY,
    EVENT_OUTPUT_SDI_STARTED,
    EVENT_OUTPUT_SDI_STOPPED,
    OutputController,
    SDIController,
)

__all__ = [
    "PHASE5_PHASE",
    "HARDWARE_REQUIRED",
    "HARDWARE_REQUIRED_MESSAGE",
    "HARDWARE_REQUIRED_OUTPUT_MESSAGE",
    "PORT_ROLES",
    "DeviceManager",
    "DeckLinkAdapter",
    "SimulatedDeckLinkAdapter",
    "NullDeckLinkAdapter",
    "SDIController",
    "OutputController",
    "Passthrough",
    "SimulatedPassthrough",
    "EVENT_OUTPUT_SDI_STARTED",
    "EVENT_OUTPUT_SDI_STOPPED",
    "EVENT_OUTPUT_SDI_RECOVERY",
    "EVENT_OUTPUT_SDI_FAILED",
]
