"""Preview Engine 패키지 — Phase 5 미리보기 독립화.

- ``frame_queue.py``      : :class:`FrameQueue` — drop-oldest 비차단 큐
- ``renderer.py``         : :class:`PreviewRenderer` — 큐 소비·렌더 어댑터(예외 격리)
- ``preview_manager.py``  : :class:`PreviewManager` — 채널별 미리보기 총괄(PGM 침범 차단)
"""
from .frame_queue import FrameQueue
from .renderer import PreviewRenderer
from .preview_manager import CHANNELS, PreviewManager

__all__ = ["FrameQueue", "PreviewRenderer", "PreviewManager", "CHANNELS"]
