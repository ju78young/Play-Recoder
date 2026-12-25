"""Broadcast OS 시스템 초기화 진입점.

``server.py`` 는 이 모듈의 :func:`init_application` 만 호출해 Phase 2 Core
인스턴스를 얻는다. 초기화는 가볍고 부작용이 없어야 하며(스레드·장치 열기 없음),
기존 재생·녹화·송출 흐름을 전혀 건드리지 않는다.

Phase 2 범위:
- Core 4대 모듈(StateManager, EventBus, OutputOwnership, ResourceManager) 생성·조립
- 읽기 전용 상태 스냅샷 제공
- 엔진/장치 연결(콜백 등록)은 Phase 3 이후 bootstrap 에서 단계적으로 추가한다.
"""
from __future__ import annotations

import os
import threading

from .application import BroadcastApplication

_LOCK = threading.RLock()
_APP = None

DEFAULT_VERSION = "2.3.11"


def create_application(app_version=None, disk_path=None, event_bus=None):
    """새 :class:`BroadcastApplication` 인스턴스를 만든다 (싱글턴에 등록하지 않음)."""
    version = app_version or os.environ.get("PLAYRECODER_VERSION", DEFAULT_VERSION)
    return BroadcastApplication(
        app_version=str(version),
        disk_path=disk_path,
        event_bus=event_bus,
    )


def init_application(app_version=None, disk_path=None, event_bus=None, force=False):
    """프로세스 전역 Broadcast OS Core 인스턴스를 초기화하고 반환한다.

    여러 번 호출해도 같은 인스턴스를 돌려준다(``force=True`` 면 새로 만든다).
    """
    global _APP
    with _LOCK:
        if _APP is None or force:
            _APP = create_application(
                app_version=app_version,
                disk_path=disk_path,
                event_bus=event_bus,
            )
        return _APP


def get_application():
    """이미 초기화된 인스턴스를 반환하고, 없으면 초기화한다."""
    return init_application()


def is_initialized():
    with _LOCK:
        return _APP is not None


def reset_application():
    """테스트용: 전역 인스턴스를 버린다."""
    global _APP
    with _LOCK:
        _APP = None
