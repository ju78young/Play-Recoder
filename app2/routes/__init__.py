"""HTTP 라우트 — v2.4.2 #20: server.py ``Handler.do_GET``/``do_POST`` 의 elif 체인을
기능별 모듈로 나눈 것.

각 모듈은 ``handle_get(handler, u, q)`` · ``handle_post(handler, u)`` 를 갖고,
자기 담당 경로면 요청을 처리하고 ``True`` 를, 아니면 ``False`` 를 돌려준다.
``handler`` 는 server.Handler 인스턴스다. 처리되지 않으면 Handler 가 404 JSON 을 보낸다.

- static · program · record · stream · settings · hyperdeck · xdcam · upload · update · misc
"""
from . import (
    static,
    program,
    record,
    stream,
    settings,
    hyperdeck,
    xdcam,
    upload,
    update,
    misc,
)

# 경로가 겹치는 조건(예: /api/program/preview/info ↔ /api/program/preview)은 각 모듈 안에서
# 원래 순서를 지키고, 모듈 사이에는 겹치는 경로가 없다.
_GET_MODULES = (static, misc, program, record, stream, settings, hyperdeck, xdcam, upload, update)
_POST_MODULES = (misc, program, record, stream, settings, hyperdeck, xdcam, upload, update)


def dispatch_get(handler, u, q):
    """GET 라우트 — 처리한 모듈이 있으면 True."""
    for mod in _GET_MODULES:
        if mod.handle_get(handler, u, q):
            return True
    return False


def dispatch_post(handler, u):
    """POST 라우트 — 처리한 모듈이 있으면 True."""
    for mod in _POST_MODULES:
        if mod.handle_post(handler, u):
            return True
    return False
