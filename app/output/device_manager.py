"""DeckLink 포트 역할 상수 — 실운용 경로가 쓰는 단일 원천.

- 기본 포트 역할은 이 모듈의 :data:`DEFAULT_PORT_ROLES` 가 **단일 원천**이다.
  ``server.py`` 의 ``DEFAULT_SETTINGS``·``normalize_decklink_ports`` 도 같은
  상수를 쓰므로 두 곳의 기본값이 어긋나지 않는다.
  (v2.0.0 스위처 개조 때의 ``1·2 입력 / 3 PGM / 4 PVW`` 배치는
  ``decklink_ports`` 설정으로 그대로 지정할 수 있으며, v2.0.6 부터의
  기본값은 ``1 PGM / 2 하이퍼덱 입력 / 3 패스스루 / 4 예비`` 이다.)

v2.4.3: 관찰·시험 전용이던 Phase 5 장치 배정(DeviceManager)·SDI 어댑터·
컨트롤러·미리보기 엔진(app/output/*·app/preview/*)을 삭제하고, 실경로가
쓰는 포트 역할 상수와 정규화 함수만 남겼다.
"""
from __future__ import annotations

PORT_ROLES = ("pgm_out", "rec_in", "passthrough_out", "pvw_out", "monitor_out", "none")
OUTPUT_ROLES = frozenset({"pgm_out", "pvw_out", "passthrough_out", "monitor_out"})
_INPUT_ROLES = frozenset({"rec_in"})
ROLE_ALIASES = {"input": "rec_in", "output": "pgm_out", "passthrough": "passthrough_out",
                "spare": "none"}
# v2.4.1: 기본 포트 역할의 단일 원천 (server.py 도 이 상수를 가져다 쓴다)
DEFAULT_PORT_ROLES = {1: "pgm_out", 2: "rec_in", 3: "passthrough_out", 4: "none"}
# 하위 호환(기존 이름)
_OUTPUT_ROLES = OUTPUT_ROLES
_ROLE_ALIASES = ROLE_ALIASES
_DEFAULT_PORT_ROLES = DEFAULT_PORT_ROLES


def normalize_port_role(port, raw_role=""):
    """포트(1~4)의 역할을 하나의 규칙으로 정규화한다.

    빈 값이나 알 수 없는 역할은 :data:`DEFAULT_PORT_ROLES` 의 기본값으로 돌아간다.
    """
    try:
        num = int(port)
    except (TypeError, ValueError):
        num = 0
    default = DEFAULT_PORT_ROLES.get(num, "none")
    role = str(raw_role or "").strip()
    if not role:
        return default
    role = ROLE_ALIASES.get(role, role)
    return role if role in PORT_ROLES else default
