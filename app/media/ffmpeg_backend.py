"""FFmpeg Backend — FFmpeg 명령·인수 빌더와 실행 어댑터 (Phase 4).

기존 ``server.py`` 의 ``RawDecoder.build_cmd``·``clip_decoder_args``·
``audio_filter_chain``·``video_filter`` 와 오디오 샘플 누적 보정 수식
(29.97fps = ``30000/1001``, 48000Hz)을 그대로 옮겨 온 순수 함수와 어댑터다.

- 기존 ``server.py`` 코드는 한 줄도 옮기거나 바꾸지 않는다(기존 코드 보존형).
  대신 이 모듈이 같은 명령·같은 수치를 만드는지 회귀 시험으로 고정한다.
- ``FFmpegBackend`` 는 바이너리 존재 확인과 실행 전 확인(fail-closed)만 담당한다.
  FFmpeg 가 없으면 :meth:`FFmpegBackend.require_available` 이
  :class:`FFmpegUnavailableError` 를 내고, 상위
  :class:`~app.media.pipeline.MediaPipeline` 은 ``HARDWARE_REQUIRED`` 로 표시해
  송출 확인(``confirm_output``)을 통과시키지 않는다.
"""
from __future__ import annotations

import os
import shutil
from pathlib import Path

# 기존 server.py 와 같은 값 (회귀 기준)
AUDIO_RATE = 48000
AUDIO_CHANNELS = 2
AUDIO_BYTES_PER_SAMPLE = 4          # 스테레오 s16 = 4바이트/프레임
AUDIO_TRACK_MODES = ("auto", "mono12", "downmix")

PROGRAM_STANDARDS = {
    "1080i59.94": {"w": 1920, "h": 1080, "num": 30000, "den": 1001,
                   "setfield": "tff", "label": "1080i59.94 (방송 표준)"},
    "1080p29.97": {"w": 1920, "h": 1080, "num": 30000, "den": 1001,
                   "setfield": "prog", "label": "1080p29.97"},
    "1080p59.94": {"w": 1920, "h": 1080, "num": 60000, "den": 1001,
                   "setfield": "prog", "label": "1080p59.94 (3G-SDI)"},
    "720p59.94": {"w": 1280, "h": 720, "num": 60000, "den": 1001,
                  "setfield": "prog", "label": "720p59.94"},
    "2160p29.97": {"w": 3840, "h": 2160, "num": 30000, "den": 1001,
                   "setfield": "prog", "label": "2160p29.97 (4K UHD)"},
}
DEFAULT_STANDARD = "1080i59.94"
INTERLACED_FIELD_ORDERS = ("tt", "bb", "tb", "bt")
BFF_FIELD_ORDERS = ("bb", "tb")


class FFmpegUnavailableError(RuntimeError):
    """FFmpeg/FFprobe 실행 파일이 없을 때 (fail-closed)."""


# ---- 표준·샘플 수식 (기존 server.py 와 동일) --------------------------------

def parse_frame_rate(value):
    """ffprobe의 '30000/1001' 형식이나 숫자 문자열을 초당 프레임으로."""
    try:
        text = str(value or "").strip()
        if not text:
            return 0.0
        if "/" in text:
            num, den = text.split("/", 1)
            den_f = float(den)
            return float(num) / den_f if den_f else 0.0
        return float(text)
    except (TypeError, ValueError, ZeroDivisionError):
        return 0.0


def program_standard(name=None, standards=None):
    """방송 표준 dict — 없으면 1080i59.94(방송 표준)."""
    table = standards if standards is not None else PROGRAM_STANDARDS
    return dict(table.get(name, table[DEFAULT_STANDARD]))


def program_frame_bytes(std):
    """한 프레임의 uyvy422 바이트 수 (1080i = 1920*1080*2 = 4,147,200)."""
    return std["w"] * std["h"] * 2


def program_samples(std, n):
    """n번째 프레임에 넣을 오디오 샘플 수 (1601·1602 교대, 누적 오차 0)."""
    num, den = std["num"], std["den"]
    return (AUDIO_RATE * (n + 1) * den) // num - (AUDIO_RATE * n * den) // num


def audio_samples_to_send(std, frame_idx, sent_samples):
    """이번 프레임에 보낼 샘플 수와 누적값 (29.97/59.94 립싱크 드리프트 방지).

    고정 샘플 수를 보내면 48000/29.97=1601.6 때문에 시간이 갈수록 소리가
    밀린다. 누적 이론값(round)과의 차이만 보내 오차를 ±1 샘플 안에 둔다.
    """
    target_total = round((frame_idx + 1) * AUDIO_RATE * std["den"] / std["num"])
    count = target_total - sent_samples
    return count, sent_samples + count


def ideal_audio_samples(std, frame_idx):
    """frame_idx 까지(포함)의 이론 누적 샘플 수 (반올림 전 실수값)."""
    return (frame_idx + 1) * AUDIO_RATE * std["den"] / std["num"]


# ---- 필터·명령 빌더 ---------------------------------------------------------

def is_interlaced_info(info):
    return (info or {}).get("field_order") in INTERLACED_FIELD_ORDERS


def is_interlaced_passthrough(std, info):
    """출력이 1080i59.94이고 소스가 같은 프레임레이트의 인터레이스인가."""
    if not std or std.get("setfield") != "tff":
        return False
    if not is_interlaced_info(info):
        return False
    try:
        out_fps = std["num"] / std["den"]
    except (KeyError, TypeError, ZeroDivisionError):
        return False
    src_fps = parse_frame_rate((info or {}).get("fps", ""))
    if src_fps <= 0:
        return False
    return abs(src_fps - out_fps) <= 0.05


def should_deinterlace_source(std, info):
    return is_interlaced_info(info) and not is_interlaced_passthrough(std, info)


def audio_filter_chain(info, mode="auto"):
    """filter_complex에 넣을 오디오 사슬. (사슬, 오디오 있음) 반환."""
    tracks = (info or {}).get("audio_tracks") or []
    if not tracks:
        return "", False
    if mode not in AUDIO_TRACK_MODES:
        mode = "auto"
    mono12 = (mode != "downmix" and len(tracks) >= 2
              and int(tracks[0].get("channels") or 0) == 1
              and int(tracks[1].get("channels") or 0) == 1)
    if mono12:
        return "[0:a:0][0:a:1]amerge=inputs=2", True
    return "[0:a:0]", True


def video_filter_chain(std, info=None, deinterlace=False):
    """RawDecoder.video_filter 와 같은 영상 필터 사슬."""
    info = info or {}
    # v2.3.12: 서버 RawDecoder.video_filter 와 같이 첫 프레임 PTS를 0으로 맞춘다
    parts = ["setpts=PTS-STARTPTS"]
    if deinterlace:
        parts.append("yadif=0:-1:0")
    elif is_interlaced_passthrough(std, info):
        if info.get("field_order") in BFF_FIELD_ORDERS:
            parts.extend(["setfield=bff", "fieldorder=tff"])
        sw = int(info.get("width") or 0)
        sh = int(info.get("height") or 0)
        if sw > 0 and sh > 0 and (sw != std["w"] or sh != std["h"]):
            parts.append(f"scale={std['w']}:{std['h']}:flags=bicubic:interl=1:"
                         "force_original_aspect_ratio=decrease")
            parts.append(f"pad={std['w']}:{std['h']}:(ow-iw)/2:(oh-ih)/2")
        parts.append("setsar=1")
        parts.append("format=uyvy422")
        return ",".join(parts)
    parts.append(f"fps={std['num']}/{std['den']}")
    parts.append(f"scale={std['w']}:{std['h']}:"
                 "force_original_aspect_ratio=decrease")
    parts.append(f"pad={std['w']}:{std['h']}:(ow-iw)/2:(oh-ih)/2")
    parts.append("setsar=1")
    parts.append("format=uyvy422")
    return ",".join(parts)


def build_raw_decoder_cmd(ffmpeg, input_args, std, *, info=None,
                          has_audio=True, audio_mode="auto", audio_port=0,
                          deinterlace=False):
    """RawDecoder.build_cmd 와 같은 ffmpeg 명령(argv)을 만든다.

    영상은 rawvideo 파이프(stdout), 소리는 로컬 TCP 로 내보낸다.
    """
    argv = [ffmpeg, "-hide_banner", "-loglevel", "error",
            "-filter_threads", "1", "-filter_complex_threads", "1",
            *list(input_args)]
    if not has_audio:
        argv += ["-f", "lavfi", "-i",
                 f"anullsrc=r={AUDIO_RATE}:cl=stereo"]
    achain, _has = audio_filter_chain(info, audio_mode)
    if not has_audio:
        achain = ""
    vchain = video_filter_chain(std, info, deinterlace=deinterlace)
    if achain:
        fcomplex = (f"[0:v]{vchain}[v];"
                    f"{achain}aresample={AUDIO_RATE}:async=1:first_pts=0,"
                    "asetpts=PTS-STARTPTS[a]")
        argv += ["-filter_complex", fcomplex,
                 "-map", "[v]", "-f", "rawvideo", "-pix_fmt", "uyvy422",
                 "pipe:1",
                 "-map", "[a]", "-ac", "2", "-f", "s16le",
                 "-ar", str(AUDIO_RATE),
                 f"tcp://127.0.0.1:{audio_port}"]
    else:
        argv += ["-map", "0:v:0", "-vf", vchain,
                 "-f", "rawvideo", "-pix_fmt", "uyvy422", "pipe:1"]
    return argv


def clip_decoder_args(path, start=0.0, end=None):
    """클립을 프레임 단위로 읽는 ffmpeg 입력 인자 (구간 시작·끝 반영).

    스레드는 2개로 묶고, 구간 끝(-t)은 입력 쪽에 둔다(영상·소리를 함께 끊는다).
    """
    args = ["-threads", "2"]
    if start and start > 0.02:
        args += ["-ss", f"{start:.3f}"]
    if end is not None and end > start:
        args += ["-t", f"{max(0.04, end - start):.3f}"]
    args += ["-i", str(path)]
    return args


# ---- FFmpeg 실행·경로 어댑터 ------------------------------------------------

class FFmpegBackend:
    """FFmpeg/FFprobe 경로 확인과 명령 빌드를 맡는 어댑터(부작용 없음).

    실제 프로세스는 기존 ``server.RawDecoder``(legacy)가 띄운다. 이 클래스는
    바이너리 유무 확인, 명령 빌드, 실패 시 fail-closed 판정만 담당한다.
    """

    name = "ffmpeg_backend"

    def __init__(self, ffmpeg="ffmpeg", ffprobe="ffprobe", which=None,
                 probe_fn=None):
        self.ffmpeg = "ffmpeg" if ffmpeg is None else str(ffmpeg)
        self.ffprobe = "ffprobe" if ffprobe is None else str(ffprobe)
        self._which = which
        self._probe_fn = probe_fn

    def _locate(self, name):
        if not name:
            return False
        if (os.sep in name or (os.altsep and os.altsep in name)
                or (len(name) > 1 and name[1] == ":")):
            try:
                return Path(name).exists()
            except OSError:
                return False
        if self._which is not None:
            try:
                return bool(self._which(name))
            except Exception:
                return False
        return bool(shutil.which(name))

    def available(self):
        return self._locate(self.ffmpeg) and self._locate(self.ffprobe)

    def require_available(self):
        if not self.available():
            raise FFmpegUnavailableError(
                "HARDWARE_REQUIRED: ffmpeg/ffprobe를 찾지 못했습니다 "
                f"(ffmpeg={self.ffmpeg!r}, ffprobe={self.ffprobe!r})")
        return True

    def status(self):
        ok = self.available()
        return {
            "name": self.name,
            "ffmpeg": self.ffmpeg,
            "ffprobe": self.ffprobe,
            "available": bool(ok),
            "hardware_required": not bool(ok),
            "message": "" if ok else (
                "HARDWARE_REQUIRED: ffmpeg/ffprobe를 찾지 못했습니다"),
        }

    def build_decoder_cmd(self, input_args, std, **kwargs):
        return build_raw_decoder_cmd(self.ffmpeg, input_args, std, **kwargs)

    def build_clip_input_args(self, path, start=0.0, end=None):
        return clip_decoder_args(path, start, end)

    def probe(self, path):
        """ffprobe 조회. 주입된 ``probe_fn`` 이 없으면 None(기존 probe 미이관)."""
        if callable(self._probe_fn):
            try:
                return self._probe_fn(path)
            except Exception:
                return None
        return None


__all__ = [
    "AUDIO_RATE",
    "AUDIO_CHANNELS",
    "AUDIO_BYTES_PER_SAMPLE",
    "AUDIO_TRACK_MODES",
    "PROGRAM_STANDARDS",
    "DEFAULT_STANDARD",
    "FFmpegUnavailableError",
    "FFmpegBackend",
    "parse_frame_rate",
    "program_standard",
    "program_frame_bytes",
    "program_samples",
    "audio_samples_to_send",
    "ideal_audio_samples",
    "is_interlaced_info",
    "is_interlaced_passthrough",
    "should_deinterlace_source",
    "audio_filter_chain",
    "video_filter_chain",
    "build_raw_decoder_cmd",
    "clip_decoder_args",
]
