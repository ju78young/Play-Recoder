"""app2 — v2.4.2 #20: ``server.py`` 에서 분리한 실제 동작(실송출 경로) 모듈.

``server.py`` 는 진입점·공유 상태· Bootstrap 을 담은 파사드로 남고, 여기 있는 모듈이
업데이트·녹화·프로그램 재생/출력·라우트를 맡는다.

- ``_server_ns.py`` — ``S`` 프록시. 옮겨 온 코드는 server.py 전역(설정·FFMPEG 경로·
  싱글턴 ``PROGRAM``/``RECORDERS``/``UPDATER``·``log_event`` 같은 함수)을 import 해
  두지 않고 ``S.<이름>`` 으로 **호출 시점에** 읽는다. 그래야 시험이나 런타임이
  ``server.X`` 를 바꿔도 그대로 반영된다(monkeypatch 호환).
- ``media_args.py`` — FFmpeg 입력/인코더 인자와 오디오·영상 헬퍼(program_standard 등)
- ``updater.py`` — 자동 업데이트(Updater)
- ``recorder.py`` — 녹화(Recorder·FeedBroker·리먹스)
- ``program_bus.py`` · ``program_player.py`` · ``program_out.py`` — 프로그램 재생·출력
- ``routes/`` — HTTP Handler 라우트(기능별 위임)

``app/`` (Broadcast OS 관찰·시험 전용 엔진)과는 별개다.
"""
