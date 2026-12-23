"""Decoder — 디코더 인터페이스와 어댑터 (Phase 4).

역할
----
- 기존 ``server.py`` 의 ``RawDecoder``(영상 rawvideo 파이프 + 소리 s16le TCP)를
  건드리지 않고, 공통 인터페이스(:class:`DecoderAdapter`) 뒤로 감싼다.
- 상위 :class:`~app.media.video_pipeline.VideoPipeline` /
  :class:`~app.media.audio_pipeline.AudioPipeline` 은 :class:`FrameSource` /
  :class:`AudioSource` 인터페이스만 본다.
- **실패 격리(fail-closed)**: 디코더 팩토리 생성·``start()``·프레임/소리 읽기에서
  예외가 나면 밖으로 던지지 않고 어댑터를 ``failed`` 상태로 만들고 ``None``/빈
  바이트를 돌려준다. 상위 파이프라인은 이를 출력 확인 실패로 처리한다.
- ``NullDecoder`` 는 FFmpeg·장비 없이 29.97fps·48000Hz 수치만으로 파이프라인을
  시뮬레이션하는 소프트웨어 전용 디코더다(하드웨어 검증이 아님).
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Optional, Protocol, runtime_checkable

from .ffmpeg_backend import (
    AUDIO_BYTES_PER_SAMPLE,
    AUDIO_RATE,
    program_frame_bytes,
    program_samples,
)


@runtime_checkable
class FrameSource(Protocol):
    """영상 프레임 공급자 인터페이스."""

    def take_frame(self, timeout: float = 0.02) -> Optional[bytes]:
        ...


@runtime_checkable
class AudioSource(Protocol):
    """오디오 PCM(s16le 스테레오) 공급자 인터페이스."""

    def take_audio(self, samples: int, timeout: float = 0.025) -> bytes:
        ...

    def clear_audio(self) -> None:
        ...


class DecoderError(RuntimeError):
    """디코더 어댑터 오류."""


@dataclass
class DecoderSpec:
    """디코더 생성에 필요한 명세(기존 ``_build_decoder`` 인자와 같은 값)."""

    name: str = "decoder"
    input_args: list = field(default_factory=list)
    std: dict = field(default_factory=dict)
    has_audio: bool = True
    buffer_max: int = 2
    info: dict = field(default_factory=dict)
    audio_mode: Optional[str] = None
    deinterlace: bool = False
    path: str = ""
    start: float = 0.0
    end: Optional[float] = None
    live: bool = False


class LegacyDecoderAdapter:
    """``server.RawDecoder`` 와 같은 기존 디코더를 공통 인터페이스로 감싼다.

    기존 객체의 메서드만 호출하며 내부를 바꾸지 않는다. 모든 호출은
    try/except 로 격리해 실패를 상태(``failed``/``error``)로 남긴다.
    """

    name = "legacy_decoder"
    is_adapter = True

    def __init__(self, decoder, spec: Optional[DecoderSpec] = None):
        self.decoder = decoder
        self.spec = spec
        self.name = str(getattr(decoder, "name", "") or
                        (spec.name if spec is not None else "legacy_decoder"))
        self._lock = threading.RLock()
        self.started = False
        self.stopped = False
        self.failed = False
        self.error = ""
        self._started_at = None
        self._taken_frames = 0
        self._taken_audio_samples = 0

    # ---- 생명주기 -------------------------------------------------------
    def start(self):
        with self._lock:
            if self.failed:
                return False, self.error or "decoder_failed"
            if self.started:
                return True, ""
            try:
                res = self.decoder.start()
                if isinstance(res, tuple):
                    ok = bool(res[0]) if res else False
                    msg = str(res[1]) if len(res) > 1 and res[1] else ""
                else:
                    ok, msg = bool(res), ""
            except Exception as exc:  # fail-closed
                return self._fail(exc)
            if not ok:
                self.failed = True
                self.error = msg or "decoder_start_failed"
                return False, self.error
            self.started = True
            self.stopped = False
            self._started_at = time.monotonic()
            return True, ""

    def stop(self):
        with self._lock:
            if self.stopped:
                return True
            self.stopped = True
            self.started = False
            try:
                self.decoder.stop()
            except Exception as exc:
                self._fail(exc)
            return True

    # ---- 읽기 -----------------------------------------------------------
    def take_frame(self, timeout: float = 0.02):
        with self._lock:
            if not self.started or self.failed or self.stopped:
                return None
            try:
                frame = self.decoder.take_frame(timeout)
            except Exception as exc:
                self._fail(exc)
                return None
            if frame:
                self._taken_frames += 1
            return frame

    def take_audio(self, samples: int, timeout: float = 0.025) -> bytes:
        need = max(0, int(samples)) * AUDIO_BYTES_PER_SAMPLE
        with self._lock:
            if not self.started or self.failed or self.stopped:
                return b""
            try:
                data = self.decoder.take_audio(int(samples), timeout)
            except Exception as exc:
                self._fail(exc)
                return b""
            if not data:
                return b""
            data = bytes(data[:need])
            self._taken_audio_samples += len(data) // AUDIO_BYTES_PER_SAMPLE
            return data

    def clear_audio(self):
        with self._lock:
            if self.failed or self.stopped:
                return
            try:
                self.decoder.clear_audio()
            except Exception as exc:
                self._fail(exc)

    def flush(self):
        with self._lock:
            if self.failed or self.stopped:
                return
            try:
                self.decoder.flush()
            except Exception as exc:
                self._fail(exc)

    # ---- 상태 -----------------------------------------------------------
    @property
    def alive(self):
        if self.failed or self.stopped or not self.started:
            return False
        try:
            alive = self.decoder.alive
        except Exception:
            return False
        return bool(alive)

    @property
    def eof(self):
        try:
            return bool(self.decoder.eof)
        except Exception:
            return True

    def status(self):
        with self._lock:
            frames_buffered = 0
            audio_buffered = 0
            try:
                frames_buffered = len(getattr(self.decoder, "frames", ()) or ())
                audio_buffered = len(getattr(self.decoder, "audio_buf", b"") or b"")
            except Exception:
                pass
            return {
                "name": self.name,
                "type": "LegacyDecoderAdapter",
                "started": bool(self.started),
                "stopped": bool(self.stopped),
                "alive": self.alive,
                "eof": self.eof,
                "failed": bool(self.failed),
                "error": self.error,
                "frame_bytes": int(getattr(self.decoder, "frame_bytes", 0) or 0),
                "frames_taken": self._taken_frames,
                "audio_samples_taken": self._taken_audio_samples,
                "frames_buffered": frames_buffered,
                "audio_buffered_bytes": audio_buffered,
                "started_at": self._started_at,
            }

    def _fail(self, exc):
        self.failed = True
        self.error = f"{type(exc).__name__}: {exc}"
        return False, self.error


class FailedDecoderAdapter:
    """생성·시작에 실패한 디코더 자리(모든 호출이 fail-closed)."""

    name = "failed_decoder"
    is_adapter = True

    def __init__(self, error: str, name: str = "failed_decoder"):
        self.name = name or "failed_decoder"
        self.error = str(error or "decoder_failed")
        self.failed = True
        self.started = False
        self.stopped = True

    def start(self):
        return False, self.error

    def stop(self):
        return True

    def take_frame(self, timeout: float = 0.02):
        return None

    def take_audio(self, samples: int, timeout: float = 0.025) -> bytes:
        return b""

    def clear_audio(self):
        return None

    def flush(self):
        return None

    @property
    def alive(self):
        return False

    @property
    def eof(self):
        return True

    def status(self):
        return {
            "name": self.name,
            "type": "FailedDecoderAdapter",
            "started": False,
            "stopped": True,
            "alive": False,
            "eof": True,
            "failed": True,
            "error": self.error,
            "frame_bytes": 0,
            "frames_taken": 0,
            "audio_samples_taken": 0,
            "frames_buffered": 0,
            "audio_buffered_bytes": 0,
            "started_at": None,
        }


class NullDecoder:
    """FFmpeg·장비 없는 소프트웨어 시뮬레이션 디코더 (하드웨어 검증 아님).

    검정 uyvy422 프레임과 정확히 요청한 샘플 수만큼의 무음 PCM 을 돌려준다.
    ``max_frames`` 를 주면 그 프레임 뒤 ``eof`` 가 된다.
    """

    name = "null_decoder"
    is_adapter = True

    def __init__(self, name: str = "null", std: Optional[dict] = None,
                 has_audio: bool = True, max_frames: Optional[int] = None,
                 clock=time.monotonic):
        self.name = str(name or "null")
        self.std = dict(std or {"w": 1920, "h": 1080, "num": 30000,
                                "den": 1001})
        self.has_audio = bool(has_audio)
        self.max_frames = max_frames
        self._clock = clock
        self._lock = threading.RLock()
        self._frame_bytes = program_frame_bytes(self.std)
        self._black = bytes([128, 16, 128, 16]) * (self.std["w"] * self.std["h"] // 2)
        self._run = False
        self.started = False
        self.stopped = False
        self.failed = False
        self.error = ""
        self._eof = False
        self._started_at = None
        self._frames_taken = 0
        self._audio_samples_taken = 0
        self._flushes = 0

    @property
    def frame_bytes(self):
        return self._frame_bytes

    def start(self):
        with self._lock:
            self._run = True
            self.started = True
            self.stopped = False
            self._eof = False
            self._started_at = self._clock()
            return True, ""

    def stop(self):
        with self._lock:
            self._run = False
            self.stopped = True
            self.started = False
            return True

    def take_frame(self, timeout: float = 0.02):
        with self._lock:
            if not self._run or self._eof:
                return None
            if self.max_frames is not None and self._frames_taken >= self.max_frames:
                self._eof = True
                return None
            self._frames_taken += 1
            return self._black

    def take_audio(self, samples: int, timeout: float = 0.025) -> bytes:
        n = max(0, int(samples))
        with self._lock:
            if not self._run or self.failed:
                return b""
            self._audio_samples_taken += n
            return b"\x00\x00\x00\x00" * n

    def clear_audio(self):
        return None

    def flush(self):
        with self._lock:
            self._flushes += 1

    @property
    def alive(self):
        return bool(self._run and self.started and not self.failed)

    @property
    def eof(self):
        return bool(self._eof)

    def status(self):
        with self._lock:
            return {
                "name": self.name,
                "type": "NullDecoder",
                "started": bool(self.started),
                "stopped": bool(self.stopped),
                "alive": self.alive,
                "eof": self.eof,
                "failed": False,
                "error": self.error,
                "frame_bytes": self._frame_bytes,
                "frames_taken": self._frames_taken,
                "audio_samples_taken": self._audio_samples_taken,
                "frames_buffered": 0,
                "audio_buffered_bytes": 0,
                "started_at": self._started_at,
                "flushes": self._flushes,
                "simulated": True,
            }


class CallableDecoderFactory:
    """``spec -> 원시 디코더`` 콜백을 디코더 팩토리로 감싼다."""

    name = "callable_factory"

    def __init__(self, factory, name: str = "callable_factory"):
        self._factory = factory
        self.name = name

    def create(self, spec: DecoderSpec):
        return self._factory(spec)


class NullDecoderFactory:
    """``NullDecoder`` 를 만들어 주는 시뮬레이션 팩토리."""

    name = "null_decoder_factory"

    def __init__(self, max_frames: Optional[int] = None, clock=time.monotonic):
        self.max_frames = max_frames
        self._clock = clock

    def create(self, spec: DecoderSpec):
        return NullDecoder(spec.name if spec is not None else "null",
                           std=spec.std if spec is not None else None,
                           has_audio=spec.has_audio if spec is not None else True,
                           max_frames=self.max_frames, clock=self._clock)


def open_decoder(factory, spec: Optional[DecoderSpec] = None):
    """팩토리로 디코더를 만들고 어댑터로 감싼다. 예외는 격리해 실패 어댑터로.

    반환: ``(adapter, error)`` — 실패해도 예외를 던지지 않는다(fail-closed).
    """
    spec = spec if spec is not None else DecoderSpec()
    if factory is None:
        msg = "decoder_factory_missing"
        return FailedDecoderAdapter(msg, spec.name), msg
    try:
        if hasattr(factory, "create") and callable(factory.create):
            raw = factory.create(spec)
        elif callable(factory):
            raw = factory(spec)
        else:
            raise TypeError("invalid_decoder_factory")
    except Exception as exc:
        msg = f"decoder_factory_error: {type(exc).__name__}: {exc}"
        return FailedDecoderAdapter(msg, spec.name), msg
    if raw is None:
        msg = "decoder_factory_returned_none"
        return FailedDecoderAdapter(msg, spec.name), msg
    if isinstance(raw, (LegacyDecoderAdapter, FailedDecoderAdapter, NullDecoder)) \
            or getattr(raw, "is_adapter", False):
        return raw, ""
    return LegacyDecoderAdapter(raw, spec), ""


__all__ = [
    "FrameSource",
    "AudioSource",
    "DecoderError",
    "DecoderSpec",
    "LegacyDecoderAdapter",
    "FailedDecoderAdapter",
    "NullDecoder",
    "CallableDecoderFactory",
    "NullDecoderFactory",
    "open_decoder",
]
