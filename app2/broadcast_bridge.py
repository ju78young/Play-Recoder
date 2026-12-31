"""Broadcast OS 브리지·잠금 연결·미디어 정리·서버 종료 예약 (v2.4.2 #20: server.py 에서 분리).

- ``broadcast_os()`` / ``broadcast_os_status()``: app/ Broadcast OS(관찰·시험 전용) 인스턴스 조회
- ``_hardware_locks``·``_acquire_ownership_channels``·``_hyperdeck_acquire`` 등 실장비 잠금 연결
- ``_ProgramPlayoutAdapter``·``_program_command``: /api/program 명령을 PlayoutEngine 경유로 보내되
  결과 문구는 기존 ProgramPlayer 응답 그대로 보존
- ``stop_all_media``·``schedule_server_shutdown``: 종료·업데이트 전 방송 작업 정리

출력 객체·설정·SERVER/_EXIT 등 server.py 전역은 ``S.<이름>`` 으로 읽고 쓴다.
"""
from ._server_ns import S
_BROADCAST_OS = None


_BROADCAST_OS_ERROR = ""


def broadcast_os():
    """Broadcast OS Core 인스턴스를 반환한다 (실패해도 기존 기능에는 영향 없음)."""
    if S._BROADCAST_OS is None:
        try:
            S._BROADCAST_OS = S._init_broadcast_os(app_version=S.APP_VERSION)
        except Exception as e:  # 방어용: Core 초기화 실패가 서버를 막지 않는다
            S._BROADCAST_OS_ERROR = str(e)
    if S._BROADCAST_OS is not None:
        try:
            S._attach_program_adapter(S._BROADCAST_OS)
        except Exception:
            pass
        try:
            S._attach_media_observer(S._BROADCAST_OS)
        except Exception:
            pass
        try:
            S._attach_hardware_wiring(S._BROADCAST_OS)
        except Exception:
            pass
    return S._BROADCAST_OS


_DL_OWNERSHIP_CHANNELS = {
    "pgm_out": (("pgm_video", "pgm_audio"), "playout"),
    "pvw_out": (("pvw_video", "pvw_audio"), "preview_engine"),
}


def _hardware_locks():
    """현재 Broadcast OS 앱의 HardwareLockManager (초기화 실패 시 None)."""
    try:
        app = S.broadcast_os()
    except Exception:
        app = None
    return getattr(app, "hardware_locks", None) if app is not None else None


def _output_ownership():
    try:
        app = S.broadcast_os()
    except Exception:
        app = None
    return getattr(app, "output_ownership", None) if app is not None else None


def _decklink_lock_resource(role, device, direction="out"):
    """역할·장치 → 실장비 잠금 자원 ID.

    실제 DeckLink/UltraStudio 장치는 물리 포트 자원 ``decklink.device:<장치>``.
    UltraStudio 4K Mini 같은 풀듀플렉스 장치는 방향을 나눠 ``:out``/``:in``
    으로 입력·출력 동시 사용을 허용한다. __test__·파일 출력은 역할 자원
    ``decklink.role:<역할>`` 을 쓴다.
    """
    dev = str(device or "").strip()
    if dev and dev != "__test__" and not dev.startswith("file:"):
        if S.is_full_duplex_device(dev):
            return f"decklink.device:{dev}:{direction}"
        return f"decklink.device:{dev}"
    return f"decklink.role:{role}"


def _preview_lease_still_held(lm, resource, lease_id):
    """미리보기가 잡은 입력 잠금이 아직 그대로인지 (녹화가 선점하면 False)."""
    try:
        held = lm.owner_of(resource)
    except Exception:
        return False
    return bool(held and held.get("owner") == S.PREVIEW_LOCK_OWNER
                and held.get("lease_id") == lease_id)


def _lock_conflict_dict(res):
    """HardwareLockManager 실패 결과를 일관된 충돌 응답 dict 로 정리한다."""
    if not isinstance(res, dict) or res.get("ok"):
        return None
    out = dict(res)
    out.setdefault("code", S.RESOURCE_LOCKED)
    if not out.get("message"):
        out["message"] = (f"{out['code']}: {out.get('resource', '')} 자원을 "
                          f"사용할 수 없습니다.")
    return out


def _with_lock_conflict(payload, conflict):
    """응답에 RESOURCE_LOCKED 구조 필드를 붙인다(409 응답용)."""
    conflict = S._lock_conflict_dict(conflict)
    if conflict is None:
        return dict(payload)
    out = dict(payload)
    out["ok"] = False
    out["code"] = conflict.get("code", S.RESOURCE_LOCKED)
    out["owner"] = conflict.get("owner")
    out["resource"] = conflict.get("resource")
    out["reason"] = conflict.get("reason")
    out["conflict"] = conflict
    if not out.get("message"):
        out["message"] = conflict.get("message", "")
    return out


def _acquire_ownership_channels(role, owner, item_id=""):
    """OutputOwnership 의 PGM/PVW 채널 소유권을 1:1 로 함께 잡는다(fail-closed).

    반환: ``(conflict_or_None, newly_acquired_channels)`` — 이미 같은 소유자
    (PlayoutEngine 등)가 갖고 있던 채널은 새로 얻은 것이 아니므로 해제 대상에서 뺀다.
    """
    spec = S._DL_OWNERSHIP_CHANNELS.get(role)
    oo = S._output_ownership()
    if spec is None or oo is None:
        return None, []
    channels, engine = spec
    newly = []
    for ch in channels:
        try:
            res = oo.acquire(ch, owner, engine=engine, item_id=str(item_id or ""))
        except Exception as exc:
            res = {"ok": False, "reason": f"ownership_error: {exc}"}
        if not res.get("ok") and res.get("reason") != "already_owner":
            for done in newly:
                try:
                    oo.release(done, owner, reason="acquire_rollback")
                except Exception:
                    pass
            cur = None
            try:
                cur = oo.owner(ch)
            except Exception:
                cur = None
            return {
                "ok": False, "code": S.RESOURCE_LOCKED,
                "reason": str(res.get("reason") or "ownership_conflict"),
                "resource": str(ch),
                "owner": (cur or {}).get("consumer_id"),
                "message": (f"RESOURCE_LOCKED: {ch} 출력 채널은 "
                            f"{(cur or {}).get('consumer_id') or '다른 소유자'} "
                            f"이(가) 사용 중입니다 "
                            f"({res.get('reason', 'ownership_conflict')})."),
                "conflict": True,
            }, newly
        if res.get("reason") == "acquired":
            newly.append(ch)
    return None, newly


def _release_ownership_channels(channels, owner, reason="released"):
    oo = S._output_ownership()
    if oo is None:
        return
    for ch in (channels or []):
        try:
            oo.release(ch, owner, reason=reason)
        except Exception:
            pass


def _attach_hardware_wiring(app):
    """Broadcast OS 앱의 DeviceManager 를 서버 실장비 목록·HyperDeck 레지스트리에 연결."""
    dm = getattr(app, "device_manager", None)
    if dm is not None and not getattr(dm, "_server_wired", False):
        try:
            dm.set_probes(probe=S._cached_decklink_probe, gpu_probe=S.detect_gpu)
            dm._server_wired = True
        except Exception:
            pass
    S._sync_hyperdeck_registry(app)


def _cached_decklink_probe(force=False):
    """서버 DeckLink 장치 캐시만 돌려준다 (상태 조회가 ffmpeg 를 새로 띄우지 않게)."""
    if force:
        detail, _note = S.decklink_devices_detail(force=True)
        return detail
    cache = S._DECKLINK_DETAIL_CACHE
    if cache.get("detail") is not None:
        return [dict(d) for d in cache["detail"]]
    return []


def _hyperdeck_registry_entries():
    entries = []
    try:
        settings = S.load_settings()
    except Exception:
        settings = {}
    for idx, deck in sorted(getattr(S.HYPERDECKS, "decks", {}).items()):
        try:
            st = deck.status(refresh=False)
        except Exception:
            st = {"connected": False, "state": "연결 안 됨"}
        ip_text = (getattr(deck, "ip_text", "") or
                   str(settings.get(f"hyperdeck{idx}_ip", "") or ""))
        host, port = S.parse_hyperdeck_host(ip_text)
        connected = bool(st.get("connected"))
        entries.append({
            "device_id": f"hyperdeck:{idx}",
            "device_type": "hyperdeck",
            "name": f"HyperDeck {idx}",
            "model": str(st.get("model") or getattr(deck, "model", "") or ""),
            "host": host, "port": port,
            "input_channels": 0, "output_channels": 1, "audio_channels": 2,
            "capabilities": ["playback", "record"],
            "resources": [f"hyperdeck:{idx}"],
            "status": "online" if connected else "offline",
            "device_status": ("connect" if connected else "offline"),
            "connected": connected,
            "current_mode": str(st.get("raw_status") or st.get("state") or ""),
            "hardware_required": not connected,
            "metadata": {
                "state": st.get("state", ""),
                "raw_status": st.get("raw_status", ""),
                "timecode": st.get("timecode", ""),
                "remaining": st.get("remaining"),
                "slot_status": st.get("slot_status", ""),
                "volume": st.get("volume", ""),
                "video_format": st.get("video_format", ""),
                "clip_name": st.get("clip_name", ""),
                "error": st.get("error", ""),
                "control_protocol": "tcp",
                "last_command": dict(getattr(deck, "last_command", {}) or {}),
            },
        })
    return entries


def _sync_hyperdeck_registry(app=None):
    app = app if app is not None else globals().get("_BROADCAST_OS")
    if app is None:
        return
    dm = getattr(app, "device_manager", None)
    if dm is None:
        return
    try:
        for entry in S._hyperdeck_registry_entries():
            dm.register_device(entry)
    except Exception:
        pass


def _sync_decklink_registry(detail=None):
    """DeckLink 상세 목록을 이미 떠 있는 Broadcast OS 레지스트리에 반영한다."""
    app = globals().get("_BROADCAST_OS")
    if app is None:
        return
    dm = getattr(app, "device_manager", None)
    if dm is None or detail is None:
        return
    try:
        dm.sync_decklink_detail(detail)
    except Exception:
        pass


def _hyperdeck_lock_owner(action):
    if action == "record":
        return "recording"
    if action == "play":
        return "playback"
    return None


_HD_EXPECTED_STATE = {"play": "play", "record": "record", "stop": "stopped"}


def _hyperdeck_acquire(deck, owner, action, priority=None):
    """HyperDeck 전송(재생/녹화) 잠금을 얻는다. 실패하면 충돌 dict."""
    try:
        resource = f"hyperdeck:{int(deck.index)}"
    except Exception:
        resource = f"hyperdeck:{deck.index}"
    lm = S._hardware_locks()
    if lm is None:      # Broadcast OS 초기화 실패: 기존 동작 보존
        return {"ok": True, "resource": resource, "lease_id": None,
                "owner": owner, "reason": "no_lock_manager"}
    if priority is None:
        priority = S.PRIORITY_RECORD if action == "record" else S.PRIORITY_PGM
    res = lm.acquire(resource, owner, priority=priority, ttl=None,
                     engine="hyperdeck",
                     meta={"action": action, "index": getattr(deck, "index", 0),
                           "host": getattr(deck, "host", ""),
                           "port": getattr(deck, "port", S.HYPERDECK_CONTROL_PORT)})
    if res.get("ok"):
        res["owner"] = owner
        return res
    return S._lock_conflict_dict(res) or res


def _hyperdeck_release(deck, owner=None, lease_id=None, reason="released"):
    lm = S._hardware_locks()
    if lm is None:
        return {"ok": True, "reason": "no_lock_manager"}
    resource = f"hyperdeck:{getattr(deck, 'index', '')}"
    try:
        return lm.release(resource, owner=owner, lease_id=lease_id, reason=reason)
    except Exception as exc:
        return {"ok": False, "reason": str(exc)}


_PROGRAM_OS_ROUTES = {
    "play": "PLAY",
    "take": "TAKE",
    "pause": "PAUSE",
    "stop": "STOP",
    "resume": "RESUME",
    "hold": "HOLD",
}


_PROGRAM_OS_ADAPTER = None


class _ProgramPlayoutAdapter:
    """PlayoutEngine ↔ 기존 PROGRAM(ProgramPlayer) 파사드 어댑터.

    실제 조작은 기존 ProgramPlayer 가 하고(legacy_call), 이 어댑터는
    confirm_output 확인과 읽기 전용 상태 관찰만 제공한다.
    """
    name = "ProgramPlayer"

    def __init__(self, player_getter):
        self._player_getter = player_getter

    @property
    def player(self):
        return self._player_getter()

    def confirm_on_air(self):
        p = self.player
        with p.lock:
            return p.mode == "play"

    def confirm_stopped(self):
        p = self.player
        with p.lock:
            return p.mode == "stop"

    def can_execute(self, command, context=None):
        p = self.player
        with p.lock:
            if command == "PAUSE":
                return p.mode == "play"
            if command == "RESUME":
                return p.mode == "pause"
        return True

    def status(self):
        """ProgramPlayer 상태를 읽기 전용 dict 로 요약한다(가벼운 복사)."""
        p = self.player
        with p.lock:
            item = p.current_item()
            std = p.std
            total = 0.0
            position = 0.0
            if item and not S.is_live_item(item):
                total = p.item_frames(item) * std["den"] / std["num"]
                position = round(p.position * std["den"] / std["num"], 3)
            return {
                "mode": p.mode,
                "current": p.current,
                "item": (item or {}).get("name", ""),
                "position": position,
                "duration": round(total, 3),
                "live": S.is_live_item(item),
                "pvw_index": p.pvw_index,
                "pvw_ready": bool(p.pvw_ready),
                "pvw_pending": bool(p.pvw_pending),
                "pvw_error": p.pvw_error,
                "loop": p.loop,
            }


def _program_playout_adapter():
    if S._PROGRAM_OS_ADAPTER is None:
        S._PROGRAM_OS_ADAPTER = _ProgramPlayoutAdapter(lambda: S.PROGRAM)
    return S._PROGRAM_OS_ADAPTER


def _attach_program_adapter(app):
    engine = getattr(app, "playout_engine", None)
    if engine is None:
        return
    adapter = S._program_playout_adapter()
    if getattr(engine, "adapter", None) is not adapter:
        try:
            app.set_playout_adapter(adapter)
        except Exception:
            set_adapter = getattr(engine, "set_adapter", None)
            if callable(set_adapter):
                set_adapter(adapter)


def _program_media_status():
    """기존 ProgramPlayer·FFmpeg 상태를 읽기 전용으로 요약한다(동작 변경 없음).

    Phase 4 미디어 파이프라인은 아직 실제 재생을 대체하지 않으므로,
    서버에서는 이 관찰값만 ``/api/os/status`` 의 ``media.legacy`` 로 노출한다.
    """
    p = S.PROGRAM
    ff = S.ffmpeg_status()
    with p.lock:
        std = dict(p.std or {})
        decs = getattr(p, "decoders", None) or {}
        decoders_alive = {}
        for slot in ("A", "B"):
            dec = decs.get(slot) if isinstance(decs, dict) else None
            try:
                decoders_alive[slot] = bool(dec is not None and dec.alive)
            except Exception:
                decoders_alive[slot] = False
        item = p.current_item()
        lipsync = S._decoder_audio_stats(
            decs.get(getattr(p, "active", "A")) if isinstance(decs, dict) else None)
        return {
            "source": "ProgramPlayer",
            "mode": p.mode,
            "standard": f"{std.get('num', 0)}/{std.get('den', 1)}",
            "width": std.get("w", 0),
            "height": std.get("h", 0),
            "current": p.current,
            "item": (item or {}).get("name", ""),
            "decoders_alive": decoders_alive,
            "frames_out": int(getattr(p, "frames_out", 0) or 0),
            "dropped": int(getattr(p, "dropped", 0) or 0),
            "audio_rate": S.AUDIO_RATE,
            "av_offset_ms": lipsync["av_offset_ms"],
            "audio_late_ms": lipsync["audio_late_ms"],
            "audio_dropped_bytes": lipsync["audio_dropped_bytes"],
            "audio_delay_ms": lipsync["audio_delay_ms"],
            "lipsync": lipsync,
            "ffmpeg": {"ok": bool(ff.get("ok")),
                        "path": ff.get("path", ""),
                        "message": ff.get("message", "")},
            "clock": "time.monotonic",
        }


def _attach_media_observer(app):
    """Phase 4 미디어 파이프라인에 읽기 전용 관찰자를 연결한다(관문 아님)."""
    mp = getattr(app, "media_pipeline", None)
    fn = getattr(mp, "set_legacy_observer", None)
    if callable(fn):
        fn(S._program_media_status)


def _program_command(action, legacy):
    """핵심 ProgramPlayer 조작을 Broadcast OS 경로로 보내고 기존 결과를 그대로 돌려준다.

    StateManager 상태표상 명령이 맞지 않거나 경로 오류가 나면 기존 동작을
    그대로 보존한다. 예외는 기존 Handler 와 같은 문구로 돌려준다.
    """
    try:
        app = S.broadcast_os()
    except Exception:
        app = None
    engine = getattr(app, "playout_engine", None) if app is not None else None
    command = S._PROGRAM_OS_ROUTES.get(str(action or "").lower())
    if engine is None or command is None or not hasattr(engine, "submit_command"):
        return legacy()
    try:
        result = engine.submit_command(command, source="ui",
                                       legacy_call=legacy,
                                       allow_fallback=True)
        legacy_res = result.get("legacy") or {}
        return bool(legacy_res.get("ok")), legacy_res.get("message", "")
    except Exception as e:  # 라우팅 오류가 기존 동작을 막지 않는다
        return False, f"프로그램 명령 실패: {e}"


def broadcast_os_status():
    """GET /api/os/status 응답: Core 상태·출력 소유권·자원 요약·잠금·장치 레지스트리·최근 이벤트."""
    try:
        app = S.broadcast_os()
        if app is None:
            return {"ok": False, "message": "Broadcast OS Core를 초기화하지 못했습니다.",
                    "error": S._BROADCAST_OS_ERROR}
        # v2.4.1: HyperDeck·DeckLink 장치 레지스트리를 최신으로 맞춘 뒤 읽기 전용 스냅샷
        S._sync_hyperdeck_registry(app)
        try:
            app.device_manager.discover()
        except Exception:
            pass
        snap = app.status_snapshot()
        return {"ok": True, **snap}
    except Exception as e:  # 방어용
        return {"ok": False, "message": f"Broadcast OS 상태 조회 실패: {e}"}


def stop_all_media(timeout=4.0, finalize_timeout=300.0):
    """녹화·미리보기·모니터·송출·출력 ffmpeg를 모두 끝낸다.

    업데이트 교체 전에 자식 프로세스가 남아 있으면 exe/ffmpeg 파일이 잠겨
    새 파일로 바꾸지 못하고 재시작이 멈춘 것처럼 보인다. 그래서 끄기 전에
    반드시 먼저 정리한다. 한 곳이 매달려도 전체가 늦어지지 않게 각각
    스레드에서 멈추고 정해진 시간까지만 기다린다.

    v2.4.2: 녹화 중(recording)이면 멈춰서 파일을 저장하게 하고, 이미 저장
    중(saving — MP4 마무리)인 채널도 끝날 때까지 기다린다 (finalize_timeout).
    """
    calls = []
    for rec in S.RECORDERS.values():
        def stop_rec(r=rec):
            try:
                st = r.status()
                # recording 일 때만 멈춘다. saving 은 이미 다른 스레드가
                # _finalize 를 돌리는 중이므로 아래에서 끝나기를 기다린다.
                if st.get("recording"):
                    r.stop()          # 녹화 중이면 q 신호 → _finalize 로 마무리
            except Exception:
                pass
        calls.append(stop_rec)
    calls.append(S.MONITOR.stop)
    calls.append(lambda: S.PROGRAM_OUT.stop())
    calls.append(lambda: S.PVW_OUT.stop())
    calls.append(lambda: S.PASSTHROUGH_OUT.stop())
    calls.append(lambda: S.PROGRAM_FEED.stop())
    calls.append(lambda: S.PVW_FEED.stop())
    calls.append(lambda: S.STREAMER.stop("업데이트 재시작으로 송출을 멈췄습니다."))
    for kind in list(S.OUTPUTTER.status().keys()):
        calls.append(lambda k=kind: S.OUTPUTTER.stop(k))

    threads = []
    for call in calls:
        def run(c=call):
            try:
                c()
            except Exception:
                pass
        t = S.threading.Thread(target=run, daemon=True)
        t.start()
        threads.append(t)
    end = S.time.time() + max(0.1, timeout)
    for t in threads:
        t.join(max(0.0, end - S.time.time()))
    # 녹화 파일 마무리(리먹스)는 오래 걸릴 수 있다 — 저장 중인 채널이 모두
    # 끝날 때까지 따로 기다린다. 여기서 기다리지 않고 프로세스를 끊으면
    # .remux.mp4 가 반쯤 쓰인 채로 남고 MP4 가 완성되지 않는다.
    fin_end = S.time.time() + max(0.0, float(finalize_timeout or 0))
    while True:
        busy = False
        for rec in S.RECORDERS.values():
            try:
                st = rec.status()
            except Exception:
                continue
            if st.get("recording") or st.get("saving"):
                busy = True
                break
        if not busy or S.time.time() >= fin_end:
            break
        S.time.sleep(0.1)
    # 그래도 살아 있는 ffmpeg는 강제로 끝낸다 (파일 잠금 해제)
    leftover = [getattr(rec, "proc", None) for rec in S.RECORDERS.values()]
    # v2.3.6: 출력·미리보기·모니터 ffmpeg도 남으면 강제 종료한다
    for obj in (S.PROGRAM_OUT, S.PVW_OUT, S.PASSTHROUGH_OUT,
                S.PROGRAM_FEED, S.PVW_FEED, S.MONITOR, S.STREAMER):
        leftover.append(getattr(obj, "proc", None))
    for dec in list(getattr(S.PROGRAM, "decoders", {}).values()):
        leftover.append(getattr(dec, "proc", None))
    for kind in list(S.OUTPUTTER.status().keys()):
        info = S.OUTPUTTER.procs.get(kind) if hasattr(S.OUTPUTTER, "procs") else None
        if info:
            leftover.append(info.get("proc"))
    for proc in leftover:
        try:
            if proc is not None and proc.poll() is None:
                proc.kill()
        except Exception:
            pass


def schedule_server_shutdown(delay=0.3):
    """응답을 보낸 뒤 서버를 확실히 끝낸다 (업데이터가 파일을 교체하고 다시 켠다).

    브라우저가 응답을 받을 짧은 시간만 기다린 뒤, 남은 ffmpeg를 정리하고
    os._exit로 프로세스를 즉시 끝낸다. shutdown()이 매달려도 영향이 없게
    별도 스레드에 맡기고 기다리지 않는다 (예전에는 여기서 멈춰 교체가
    시작되지 않는 일이 있었다).
    """
    def _stop():
        S.time.sleep(max(0.0, delay))
        # 실제 재시작 직전에 방송 작업 상태를 다시 확인한다 (방송 중이면 강제 종료하지 않는다)
        try:
            restarting = (getattr(S.UPDATER, "state", "") == "restarting")
        except Exception:
            restarting = False
        if restarting:
            reason = S.update_busy_reason()
            if reason:
                try:
                    S.UPDATER.abort_restart(reason)
                except Exception:
                    pass
                try:
                    S.log_event("update", "재시작 취소 — " + reason)
                except Exception:
                    pass
                return
        try:
            S.stop_all_media()
        except Exception:
            pass
        if restarting:
            # 미디어를 정리한 뒤에 업데이터 스크립트를 띄운다
            try:
                script = getattr(S.UPDATER, "script", None)
                ok, err = (S.UPDATER._launch_updater(script) if script
                           else (False, "업데이터 스크립트가 없습니다."))
            except Exception as e:
                ok, err = False, str(e)
            if not ok:
                try:
                    S.UPDATER.abort_restart(f"재시작을 시작하지 못했습니다: {err}")
                except Exception:
                    pass
                try:
                    S.log_event("update", f"재시작 실행 실패: {err}")
                except Exception:
                    pass
                return
        try:
            if S.SERVER is not None:
                S.threading.Thread(target=S.SERVER.shutdown, daemon=True).start()
                S.time.sleep(0.2)
                try:
                    S.SERVER.server_close()
                except Exception:
                    pass
        except Exception:
            pass
        for stream in (S.sys.stdout, S.sys.stderr):
            try:
                if stream:
                    stream.flush()
            except Exception:
                pass
        S._EXIT(0)
    S.threading.Thread(target=_stop, daemon=True).start()
