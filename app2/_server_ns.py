"""server.py 전역을 호출 시점에 읽고 쓰는 프록시 ``S``.

v2.4.2 #20: server.py 에서 옮겨 온 모듈은 server.py 의 전역(설정값·FFMPEG/FFPROBE
경로·싱글턴 PROGRAM/RECORDERS/UPDATER·log_event·probe 같은 함수)을 자기 모듈
이름으로 import 해 두면, 시험의 ``monkeypatch.setattr(server, "X", ...)`` 나 런타임
중 갱신(``refresh_ffmpeg``)을 보지 못한다. 그래서 옮긴 코드는 이름을 직접 쓰지 않고
``S.X`` 로 **접근하는 순간** server 모듈의 속성을 읽는다.
"""
import sys


def _host():
    """지금 살아 있는 server 모듈. ``python server.py`` 로 띄우면 ``__main__`` 이다."""
    mod = sys.modules.get("server")
    if mod is not None:
        return mod
    return sys.modules.get("__main__")


class _ServerNS:
    __slots__ = ()

    def __getattr__(self, name):
        mod = _host()
        if mod is None:
            raise AttributeError(name)
        try:
            return getattr(mod, name)
        except AttributeError:
            raise AttributeError(f"server.{name} 가 없습니다") from None

    def __setattr__(self, name, value):
        mod = _host()
        if mod is None:
            raise AttributeError(name)
        setattr(mod, name, value)

    def __delattr__(self, name):
        delattr(_host(), name)

    def __repr__(self):
        return "<server namespace proxy>"


S = _ServerNS()
