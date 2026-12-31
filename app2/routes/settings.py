"""설정 라우트 — GET/POST /api/settings (v2.4.2 #20: server.py Handler.do_GET/do_POST 에서 위임).

handler 는 server.Handler 인스턴스다. server.py 전역은 ``S.<이름>`` 으로 호출 시점에 읽는다.
"""
from .._server_ns import S


def handle_get(handler, u, q):
    """GET — 이 모듈 담당 경로면 처리하고 True."""
    if u.path == "/api/settings":
        handler._json(S.load_settings())
        return True
    return False


def handle_post(handler, u):
    """POST — 이 모듈 담당 경로면 처리하고 True."""
    if u.path == "/api/settings":
        d = handler._body_json()
        allowed = {k: d[k] for k in S.DEFAULT_SETTINGS if k in d}
        ffmpeg_changed = False
        if "audio_delay_ms" in allowed:
            allowed["audio_delay_ms"] = S.clamp_audio_delay_ms(allowed["audio_delay_ms"])
        if "ffmpeg_path" in allowed:
            path = str(allowed["ffmpeg_path"] or "").strip()
            if path and not S.Path(path).expanduser().exists():
                handler._json({"ok": False,
                            "message": f"ffmpeg 경로를 찾을 수 없습니다: {path}",
                            **S.load_settings()})
                return True
            if path and S._path_inside_uploads(path):
                # 업로드 폴더에 올린 임의 파일을 ffmpeg 로 지정하면 원격 코드
                # 실행 통로가 된다 → 업로드 폴더 안은 ffmpeg 경로로 거부한다.
                handler._json({"ok": False,
                            "message": "업로드 폴더 안의 파일은 ffmpeg 경로로 "
                                       "지정할 수 없습니다. 별도 폴더의 ffmpeg를 "
                                       "골라 주세요.",
                            **S.load_settings()})
                return True
            old_path = str(S.load_settings().get("ffmpeg_path") or "")
            allowed["ffmpeg_path"] = path
            ffmpeg_changed = path != old_path
        merged = {**S.load_settings(), **allowed}
        problem = S.validate_ports(merged)
        if problem:
            handler._json({"ok": False, "message": problem, **S.load_settings()})
            return True
        warnings = S.port_warnings(merged)
        # v2.4.2: ffmpeg 경로는 먼저 저장한 뒤에 다시 찾는다 (저장 전에 부르면
        # 아직 옛 설정을 읽어 새 경로가 바로 적용되지 않는다).
        saved = S.save_settings(allowed)
        if ffmpeg_changed:
            S.refresh_ffmpeg()
        handler._json({"ok": True, **saved,
                    "warnings": warnings,
                    "warning": " ".join(warnings)})
        return True
    return False
