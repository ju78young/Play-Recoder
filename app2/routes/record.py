"""녹화·출력 라우트 — /api/record/* · /api/monitor/select · /api/output/* (v2.4.2 #20: server.py Handler.do_GET/do_POST 에서 위임).

handler 는 server.Handler 인스턴스다. server.py 전역은 ``S.<이름>`` 으로 호출 시점에 읽는다.
"""
from .._server_ns import S


def handle_get(handler, u, q):
    """GET — 이 모듈 담당 경로면 처리하고 True."""
    if u.path == "/api/record/capacity":
        handler._json(S.record_capacity(q.get("codec", ["h264"])[0],
                                   q.get("resolution", ["hd"])[0],
                                   q.get("folder", [""])[0]))
        return True
    if u.path == "/api/record/status":
        channels = {str(ch): r.status() for ch, r in S.RECORDERS.items()}
        running = [c for c in channels.values() if c["recording"]]
        alerts = [c["alert"] for c in channels.values() if c.get("alert")]
        handler._json({
            "channels": channels,
            "recording": bool(running),
            "saving": any(c["saving"] for c in channels.values()),
            "elapsed": max((c["elapsed"] for c in running), default=0),
            # 녹화 중 ffmpeg가 멈추면 화면에 띄우고 소리로 알린다 (1단계)
            "alerts": alerts,
            "hyperdecks": S.hyperdeck_summary(),
            "monitor": S.MONITOR.status(),
            "stream": S.STREAMER.status(),
        })
        return True
    if u.path == "/api/output/status":
        status = S.OUTPUTTER.status()
        mon = S.MONITOR.status()
        status["monitor"] = {
            "running": mon["running"], "device": mon["device"],
            "source": mon["source"], "channel": mon["channel"],
            "error": mon["error"]}
        status["program"] = S.PROGRAM_OUT.status()
        status["pvw"] = S.PVW_OUT.status()
        status["passthrough"] = S.PASSTHROUGH_OUT.status()
        status["broadcast"] = S.broadcast_state()
        handler._json(status)
        return True
    return False


def handle_post(handler, u):
    """POST — 이 모듈 담당 경로면 처리하고 True."""
    if u.path == "/api/record/start":
        d = handler._body_json()
        st = S.load_settings()
        ch = d.get("channel", 1)
        rec = S.RECORDERS.get(ch)
        if rec is None:
            handler._json({"ok": False, "message": "채널은 1 또는 2입니다."})
            return True
        # 입력 포트가 비어 있으면 기본 배정을 쓴다 (1번 PGM, 2번 하이퍼덱 입력, 3번 패스스루, 4번 예비)
        device = d.get("device", "")
        if not device and (d.get("source_kind", "decklink") == "decklink"):
            defaults = S.load_settings()
            device = (defaults.get("port_record_in") if ch == 1
                      else defaults.get("port_record_in2")) or ""
            if not device:
                d1, d2 = S.default_decklink_inputs()
                device = d1 if ch == 1 else d2
        ok, msg = False, ""
        with S._UPDATE_WORK_LOCK:
            blocked = S.update_guard_reason()
            if blocked:
                handler._json({"ok": False, "message": blocked, "channel": ch})
                return True
            ok, msg = rec.start(device, d.get("codec", "h264"),
                                d.get("folder", ""), d.get("name", ""),
                                d.get("resolution", st["resolution"]),
                                d.get("gpu", st["gpu"]),
                                d.get("source_kind", "decklink"),
                                d.get("source_url", ""),
                                monitor_device=st.get("port_monitor_out", ""))
        mon_ok, mon_msg = (False, "")
        hd_ok, hd_msg = (True, "")
        together = d.get("hyperdeck_together")
        if together is None:
            together = st.get(f"hyperdeck{ch}_record_together", False)
        if ok:
            S.OUTPUTTER.stop("monitor")  # 수동 모니터와 포트 충돌 방지
            mon_ok, mon_msg = S.MONITOR.on_record_start(
                ch, st.get("port_monitor_out", ""))
            S.save_settings({"monitor_channel": S.MONITOR.selected,
                           f"hyperdeck{ch}_record_together": bool(together)})
            if together:
                # 같은 번호 하이퍼덱(CH1→하이퍼덱 1)도 같이 녹화
                hd_ok, hd_msg = S.HYPERDECKS.record_together(ch)
        mon = S.MONITOR.status()
        payload = {"ok": ok, "message": msg, "channel": ch,
                   "outfile": rec.outfile if ok else "",
                   "device": device,
                   "port_warning": S.record_port_warning(device, st),
                   "monitor_active": mon["running"],
                   "monitor_channel": mon["channel"],
                   "monitor_device": mon["device"],
                   "monitor_error": "" if mon_ok else mon_msg,
                   "hyperdeck_ok": hd_ok,
                   "hyperdeck_message": hd_msg}
        conflict = (None if ok else
                    S._lock_conflict_dict(getattr(rec, "last_lock_conflict", None)))
        if conflict is not None:
            handler._json(S._with_lock_conflict(payload, conflict), 409)
        else:
            handler._json(payload)
        return True
    if u.path == "/api/record/stop":
        d = handler._body_json()
        ch = d.get("channel", 1)
        rec = S.RECORDERS.get(ch)
        if rec is None:
            handler._json({"ok": False, "message": "채널은 1 또는 2입니다."})
            return True
        ok, msg, outfile = rec.stop()
        hd_ok, hd_msg = (True, "")
        if ok:
            hd_ok, hd_msg = S.HYPERDECKS.stop_together(ch)
            S.STREAMER.on_record_stop(ch)
            # 모니터로 나가던 채널이면 다른 채널로 넘기거나 출력 정지
            S.MONITOR.on_record_stop(
                ch, S.load_settings().get("port_monitor_out", ""))
            S.save_settings({"monitor_channel": S.MONITOR.selected})
        info = S.probe(outfile) if ok and outfile and S.Path(outfile).exists() else None
        if info:
            info["channel"] = ch
        uploaded = False
        if ok and outfile and S.load_settings()["drive_enabled"]:
            S.UPLOADER.enqueue(outfile)
            uploaded = True
        handler._json({"ok": ok, "message": msg, "channel": ch,
                    "outfile": outfile,
                    "info": info, "upload_queued": uploaded,
                    "hyperdeck_ok": hd_ok,
                    "hyperdeck_message": hd_msg})
        return True
    if u.path == "/api/monitor/select":
        d = handler._body_json()
        ch = d.get("channel", 1)
        if ch not in S.RECORDERS:
            handler._json({"ok": False, "message": "채널은 1 또는 2입니다.",
                        "monitor": S.MONITOR.status()})
            return True
        with S._UPDATE_WORK_LOCK:
            blocked = S.update_guard_reason()
            if blocked:
                handler._json({"ok": False, "message": blocked,
                            "monitor": S.MONITOR.status()})
                return True
            S.save_settings({"monitor_channel": ch})
            S.OUTPUTTER.stop("monitor")
            ok, msg = S.MONITOR.start(
                ch, S.load_settings().get("port_monitor_out", ""))
        mon_conflict = (None if ok else
                        S._lock_conflict_dict(getattr(S.MONITOR, "last_lock_conflict", None)))
        mon_payload = {"ok": ok, "message": msg, "monitor": S.MONITOR.status()}
        if mon_conflict is not None:
            handler._json(S._with_lock_conflict(mon_payload, mon_conflict), 409)
        else:
            handler._json(mon_payload)
        return True
    if u.path == "/api/output/start":
        d = handler._body_json()
        settings = S.load_settings()
        kind = d.get("kind", "play")
        with S._UPDATE_WORK_LOCK:
            blocked = S.update_guard_reason()
            if blocked:
                handler._json({"ok": False, "message": blocked})
                return True
            if kind == "monitor":
                # 녹화 중이면 모니터 출력이 이미 나가고 있다 (같은 포트 중복 방지)
                mon = S.MONITOR.status()
                if mon["running"]:
                    handler._json({"ok": True, "message":
                                f"{mon['source']} 신호가 모니터 출력 "
                                f"({mon['device']})으로 나가고 있습니다. "
                                "소스 전환은 재생 탭에서 하세요."})
                    return True
                ok, msg = S.MONITOR.start(None, settings["port_monitor_out"])
                mon_conflict = (None if ok else S._lock_conflict_dict(
                    getattr(S.MONITOR, "last_lock_conflict", None)))
                if mon_conflict is not None:
                    handler._json(S._with_lock_conflict({"ok": ok, "message": msg},
                                                   mon_conflict), 409)
                else:
                    handler._json({"ok": ok, "message": msg})
                return True
            # v2.3.4: 출력별 독립 시작. kind=play/all은 옛 전체 켜기 호환.
            starters = {"pgm": S.pgm_output_start, "pvw": S.pvw_output_start,
                        "passthrough": S.passthrough_output_start}
            if kind in starters:
                ok, msg = starters[kind]()
            elif kind in ("play", "all"):
                ok, msg = S.program_onair(True)
            else:
                ok, msg = False, "알 수 없는 출력 종류입니다."
        conflict = None
        if not ok:
            target = {"pgm": S.PROGRAM_OUT, "pvw": S.PVW_OUT,
                      "passthrough": S.PASSTHROUGH_OUT,
                      "play": S.PROGRAM_OUT, "all": S.PROGRAM_OUT}.get(kind)
            if target is not None:
                conflict = S._lock_conflict_dict(
                    getattr(target, "last_lock_conflict", None))
        out_payload = {"ok": ok, "message": msg,
                       "broadcast": S.broadcast_state()}
        if conflict is not None:
            handler._json(S._with_lock_conflict(out_payload, conflict), 409)
        else:
            handler._json(out_payload)
        return True
    if u.path == "/api/output/stop":
        d = handler._body_json()
        kind = d.get("kind", "play")
        if kind == "monitor":
            ok, msg = S.MONITOR.stop()
        elif kind == "pgm":
            ok, msg = S.pgm_output_stop(d.get("mode") or "disable")
        elif kind == "pvw":
            ok, msg = S.pvw_output_stop()
        elif kind == "passthrough":
            ok, msg = S.passthrough_output_stop()
        elif kind in ("play", "all"):
            ok, msg = S.program_onair(False)
        else:
            ok, msg = False, "알 수 없는 출력 종류입니다."
        handler._json({"ok": ok, "message": msg,
                    "broadcast": S.broadcast_state()})
        return True
    return False
