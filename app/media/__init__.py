"""Media Backend 패키지 — Phase 4 오디오·영상 파이프라인 분리.

모듈:
- ``ffmpeg_backend.py``  — FFmpeg 명령·인수 빌더(기존 RawDecoder·clip_decoder_args·
  필터 사슬과 동일 값) + FFmpeg 경로/가용성 어댑터(fail-closed)
- ``decoder.py``         — 디코더 인터페이스(FrameSource/AudioSource)·LegacyDecoderAdapter·
  NullDecoder(소프트웨어 시뮬레이션)·실패 격리 팩토리(open_decoder)
- ``audio_pipeline.py``  — 오디오 샘플 누적 보정(AudioSampleClock)·립싱크 계측
  (LipsyncTracker, 단조 시계)·단일 소유권·중복 차단(AudioPipeline)
- ``video_pipeline.py``  — 프레임 크기 검증·hold/black 유지·단일 소유권(VideoPipeline)
- ``pipeline.py``        — MediaPipeline: PlayoutEngine 이 연결하는 미디어 파이프라인
  어댑터(준비/시작/정지/출력 확인/드리프트 계측/상태 스냅샷)

기존 ``server.py`` 의 ``RawDecoder``·``ProgramBus``·``ProgramPlayer`` 는 그대로
보존하며, 이 패키지는 같은 명령·수치를 만드는지 회귀 시험으로 고정한다.
"""
from .ffmpeg_backend import FFmpegBackend, FFmpegUnavailableError
from .audio_pipeline import AudioPipeline, AudioSampleClock, LipsyncTracker
from .decoder import (
    CallableDecoderFactory,
    DecoderSpec,
    FailedDecoderAdapter,
    LegacyDecoderAdapter,
    NullDecoder,
    NullDecoderFactory,
    open_decoder,
)
from .video_pipeline import VideoPipeline
from .pipeline import PHASE4_PHASE, HARDWARE_REQUIRED_MESSAGE, MediaPipeline

__all__ = [
    "FFmpegBackend",
    "FFmpegUnavailableError",
    "AudioPipeline",
    "AudioSampleClock",
    "LipsyncTracker",
    "DecoderSpec",
    "LegacyDecoderAdapter",
    "FailedDecoderAdapter",
    "NullDecoder",
    "CallableDecoderFactory",
    "NullDecoderFactory",
    "open_decoder",
    "VideoPipeline",
    "MediaPipeline",
    "PHASE4_PHASE",
    "HARDWARE_REQUIRED_MESSAGE",
]
