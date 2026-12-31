"""FFmpeg 입력/인코더 인자와 오디오·영상 헬퍼 (v2.4.2 #20: server.py 에서 분리).

- 소스 입력 인자(source_input_args)·해상도/코덱 한도(RESOLUTIONS·CODEC_*_MBPS·
  NVENC_LIMIT_HINTS)·인코더 인자(h264_encoder_args·encoder_limit_error)
- 오디오 필터·송출 명령(stream_cmd·audio_filter_chain·clean_trim)
- 방송 표준(PROGRAM_STANDARDS)·프레임/오디오 샘플 수 계산·오디오 보정(peak·silence·
  crossfade_audio)·정지 화면(_black_frame·program_still)

실시간 상태(_LIVE_AUDIO_DELAY_MS·_STILL_CACHE·_STILL_CACHE_LOCK)와 FFMPEG 경로 등
server.py 전역은 ``S.<이름>`` 으로 호출 시점에 읽는다.
"""
from ._server_ns import S
SOURCE_KINDS = ("decklink", "ndi", "url", "test")


URL_SCHEMES = ("http", "https", "rtsp", "rtmp", "rtmps", "srt", "udp")


def source_input_args(kind, device="", url="", channel=1, resolution="hd",
                      preview=False):
    """소스 종류별 ffmpeg 입력 인자. (인자 목록, 오류 메시지) 반환.

    OBS처럼 채널마다 소스 종류를 고른다:
    decklink=SDI 입력 포트, ndi=NDI 소스 이름, url=인터넷 스트림 주소,
    test=테스트 신호. device가 '__test__'면 예전 방식 호환으로 test로 본다.
    """
    if device == "__test__":
        kind = "test"
    if kind not in S.SOURCE_KINDS:
        kind = "decklink"
    if kind == "test":
        # 실제 입력처럼 실시간 속도로 나오게 -re를 붙인다
        if preview:
            return (["-re", "-f", "lavfi", "-i",
                     "testsrc2=size=1280x720:rate=30000/1001",
                     "-re", "-f", "lavfi", "-i",
                     "sine=frequency=1000:sample_rate=48000"], "")
        w, h = S.RESOLUTIONS.get(resolution, S.RESOLUTIONS["hd"])
        return (["-re", "-f", "lavfi", "-i",
                 f"testsrc2=size={w}x{h}:rate=30000/1001,format=yuv422p",
                 "-re", "-f", "lavfi", "-i",
                 f"sine=frequency={1000 if channel == 1 else 660}"
                 ":sample_rate=48000"], "")
    if kind == "decklink":
        if not device:
            return None, "덱링크 입력 포트를 골라 주세요."
        return S.decklink_input_args(device), ""
    if kind == "ndi":
        if not S.ndi_available():
            return None, S.NDI_UNAVAILABLE_MSG
        name = (device or "").strip()
        if not name:
            return None, "NDI 소스 이름을 넣어 주세요. 예: PC이름 (OBS)"
        return ["-f", "libndi_newtek", "-i", name], ""
    # url: 인터넷 스트림 (HLS/RTSP/RTMP/SRT 등)
    addr = (url or "").strip()
    scheme = addr.split("://", 1)[0].lower() if "://" in addr else ""
    if scheme not in S.URL_SCHEMES:
        return None, ("스트림 주소를 넣어 주세요. "
                      "예: https://…/index.m3u8, rtsp://…, srt://…")
    pre = []
    if scheme in ("http", "https"):
        pre = ["-reconnect", "1", "-reconnect_streamed", "1",
               "-reconnect_delay_max", "5"]
    elif scheme == "rtsp":
        pre = ["-rtsp_transport", "tcp"]
    return [*pre, "-i", addr], ""


RESOLUTIONS = {"sd": (720, 480), "hd": (1920, 1080), "4k": (3840, 2160)}


GPU_ENCODERS = {"nvenc": "h264_nvenc", "qsv": "h264_qsv",
                "videotoolbox": "h264_videotoolbox"}


GPU_ENCODERS_H265 = {"nvenc": "hevc_nvenc", "qsv": "hevc_qsv",
                     "videotoolbox": "hevc_videotoolbox"}


CODEC_VIDEO_MBPS = {
    "h264": {"sd": 8.0, "hd": 25.0, "4k": 80.0},
    "h265": {"sd": 4.0, "hd": 13.0, "4k": 40.0},
    "xdcam": {"sd": 50.0, "hd": 50.0, "4k": 50.0},  # HD 규격, 해상도 무관
}


CODEC_AUDIO_MBPS = {"h264": 0.192, "h265": 0.192, "xdcam": 2.304}  # AAC 192k / PCM 24bit 스테레오


NVENC_LIMIT_HINTS = (
    "opencodesessionex failed", "no capable devices found",
    "cannot load nvcuda", "out of memory", "too many concurrent sessions",
    "session limit", "initialization failed", "device busy",
)


def encoder_limit_error(text):
    """GPU 인코더 세션 한도(또는 GPU 초기화 실패)로 보이는 오류인지."""
    low = (text or "").lower()
    return any(hint in low for hint in S.NVENC_LIMIT_HINTS)


def h264_encoder_args(gpu, bitrate="25M", realtime=False, codec="h264"):
    """선택한 GPU 가속으로 H.264/H.265 인코더 인자를 만든다. 없으면 CPU 폴백."""
    info = S.detect_gpu()
    encoders = S.GPU_ENCODERS_H265 if codec == "h265" else S.GPU_ENCODERS
    if gpu == "cpu":
        choice = "cpu"
    else:
        choice = gpu if gpu in encoders else info["auto"]
    avail = info.get("available_h265" if codec == "h265" else "available", {})
    if choice in encoders and avail.get(choice):
        enc = encoders[choice]
        if choice == "nvenc":
            args = ["-c:v", enc, "-preset", "p4", "-rc", "cbr"]
        elif choice == "qsv":
            args = ["-c:v", enc, "-preset", "veryfast"]
        else:
            # VideoToolbox(맥): 실시간이면 realtime 1, 하드웨어가 없으면 소프트웨어 폴백 허용
            args = ["-c:v", enc, "-realtime", "1" if realtime else "0",
                    "-allow_sw", "1"]
        return args + ["-b:v", bitrate, "-maxrate", bitrate,
                       "-bufsize", bitrate, "-pix_fmt", "yuv420p"], choice
    preset = "ultrafast" if realtime else "veryfast"
    cpu_enc = "libx265" if codec == "h265" else "libx264"
    return (["-c:v", cpu_enc, "-preset", preset, "-b:v", bitrate,
             "-maxrate", bitrate, "-bufsize", bitrate,
             "-pix_fmt", "yuv420p"], "cpu")


AUDIO_TRACK_MODES = ("auto", "mono12", "downmix")


def audio_filter_chain(info, mode="auto"):
    """filter_complex에 넣을 오디오 사슬. (사슬, 오디오 있음) 반환.

    방송용 MXF는 오디오가 모노 트랙 여러 개로 들어 있는 경우가 많다
    (1번=왼쪽, 2번=오른쪽). 예전에는 첫 트랙만 매핑해 L/R에 같은 소리가 났다.
    auto/mono12: 모노 트랙이 2개 이상이면 1·2번을 L/R로 합친다(amerge).
    downmix: 첫 트랙만 스테레오로 내보낸다(예전 방식).
    """
    tracks = (info or {}).get("audio_tracks") or []
    if not tracks:
        return "", False
    if mode not in S.AUDIO_TRACK_MODES:
        mode = "auto"
    mono12 = (mode != "downmix" and len(tracks) >= 2
              and int(tracks[0].get("channels") or 0) == 1
              and int(tracks[1].get("channels") or 0) == 1)
    if mono12:
        return "[0:a:0][0:a:1]amerge=inputs=2", True
    return "[0:a:0]", True


def stream_cmd(path, start, resolution="hd", gpu="auto", end=None):
    info = S.probe(path) or {}
    vf = []
    if info.get("field_order") in ("tt", "bb", "tb", "bt"):
        vf.append("yadif=0:-1:0")
    maxw = S.RESOLUTIONS.get(resolution, S.RESOLUTIONS["hd"])[0]
    vf.append(f"scale='min({maxw},iw)':-2")
    vf.append("setpts=PTS-STARTPTS")
    # v2.3.12: 설정 오디오 딜레이(±ms). 0이면 명령이 예전과 똑같다.
    audio_delay_ms = S.clamp_audio_delay_ms(S.load_settings().get("audio_delay_ms", 0))
    venc, _used = S.h264_encoder_args(gpu, "25M", realtime=True)
    mode = S.load_settings().get("audio_tracks", "auto")
    if info:
        achain, has_audio = S.audio_filter_chain(info, mode)
    else:
        # 파일 정보를 못 읽었으면 소리가 있다고 보고 시도한다 (없으면 브라우저가
        # 영상만 받는다 — 예전 동작과 같게)
        achain, has_audio = "[0:a:0]", True
    vchain = ",".join(vf)
    if has_audio:
        adel = ""
        if audio_delay_ms > 0:
            adel = f",adelay={audio_delay_ms}:all=1"          # 소리를 그만큼 늦춘다
        elif audio_delay_ms < 0:
            skip_samples = abs(audio_delay_ms) * S.AUDIO_RATE // 1000  # 1ms = 48샘플
            adel = f",atrim=start_sample={skip_samples},asetpts=PTS-STARTPTS"  # 소리를 앞당긴다
        fcomplex = (f"[0:v]{vchain}[v];{achain}aresample=48000:async=1:first_pts=0,"
                    f"asetpts=PTS-STARTPTS{adel}[a]")
        maps = ["-map", "[v]", "-map", "[a]"]
    else:
        fcomplex = f"[0:v]{vchain}[v]"
        maps = ["-map", "[v]"]
    cmd = [S.FFMPEG, "-hide_banner", "-loglevel", "error"]
    if start > 0:
        cmd += ["-ss", f"{start:.3f}"]
    cmd += ["-i", str(path)]
    if end is not None and end > start:
        # 구간 끝에서 정확히 멈추게 길이를 제한한다 (ended 발생 보장)
        cmd += ["-t", f"{end - start:.3f}"]
    cmd += ["-filter_complex", fcomplex, *maps, *venc,
            "-g", "50", "-sc_threshold", "0"]
    if has_audio:
        cmd += ["-ac", "2", "-c:a", "aac", "-b:a", "192k", "-ar", "48000"]
    cmd += [
            # 시간 이동(-ss) 뒤에도 출력 타임스탬프가 0부터 시작하게 고정하고,
            # 조각을 1초 단위로 내보내 이동 후 첫 화면이 빨리 뜨게 한다
            "-avoid_negative_ts", "make_zero",
            "-f", "mp4",
            "-movflags", "frag_keyframe+empty_moov+default_base_moof",
            "-frag_duration", "1000000",
            "pipe:1"]
    return cmd


def clean_trim(start, end, duration):
    """구간 시작/끝(초)을 파일 길이 안으로 정리. 전체 재생이면 (0, None)."""
    try:
        start = max(0.0, float(start or 0))
    except (TypeError, ValueError):
        start = 0.0
    try:
        end = float(end) if end not in (None, "") else None
    except (TypeError, ValueError):
        end = None
    if duration:
        start = min(start, max(0.0, duration - 0.1))
        if end is not None:
            end = min(end, duration)
    if end is not None and end <= start + 0.05:
        end = None
    if start <= 0.01:
        start = 0.0
    if end is not None and duration and end >= duration - 0.01:
        end = None
    return start, end


AUDIO_RATE = 48000


AUDIO_DELAY_LIMIT_MS = 200      # 설정 audio_delay_ms 허용 범위 (-200 ~ +200)


AUDIO_BYTES_PER_SAMPLE = 4      # 스테레오 s16le = 샘플당 4바이트


LIVE_SOURCES = ("hyperdeck1",)


def clamp_audio_delay_ms(value):
    """오디오 딜레이(ms)를 -200..+200 정수로 맞춘다. 숫자가 아니면 0."""
    try:
        ms = float(value)
    except (TypeError, ValueError):
        return 0
    if ms != ms or ms in (float("inf"), float("-inf")):
        return 0
    return max(-S.AUDIO_DELAY_LIMIT_MS, min(S.AUDIO_DELAY_LIMIT_MS, int(round(ms))))


def current_audio_delay_ms():
    """지금 적용할 오디오 딜레이(ms) 설정값."""
    return S._LIVE_AUDIO_DELAY_MS


def is_live_item(item):
    return bool(item and str(item.get("source") or "") in S.LIVE_SOURCES)


PROGRAM_STANDARDS = {
    "1080i59.94": {"w": 1920, "h": 1080, "num": 30000, "den": 1001,
                   "setfield": "tff", "label": "1080i59.94 (방송 표준)"},
    "1080p29.97": {"w": 1920, "h": 1080, "num": 30000, "den": 1001,
                   "setfield": "prog", "label": "1080p29.97"},
    "1080p59.94": {"w": 1920, "h": 1080, "num": 60000, "den": 1001,
                   "setfield": "prog", "label": "1080p59.94 (3G-SDI)"},
    "720p59.94": {"w": 1280, "h": 720, "num": 60000, "den": 1001,
                  "setfield": "prog", "label": "720p59.94"},
    # UltraStudio 4K Mini(12G-SDI) 같은 4K 장치용. 2160p29.97 UHD.
    "2160p29.97": {"w": 3840, "h": 2160, "num": 30000, "den": 1001,
                   "setfield": "prog", "label": "2160p29.97 (4K UHD)"},
}


DEFAULT_STANDARD = "1080i59.94"


PROGRAM_PREVIEW_W, PROGRAM_PREVIEW_H = 960, 540


BLACK_YUV = 16


INTERLACED_FIELD_ORDERS = ("tt", "bb", "tb", "bt")


BFF_FIELD_ORDERS = ("bb", "tb")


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


def is_interlaced_info(info):
    return (info or {}).get("field_order") in S.INTERLACED_FIELD_ORDERS


def is_interlaced_passthrough(std, info):
    """출력이 1080i59.94이고 소스가 같은 프레임레이트의 인터레이스인가.

    이 경우 디인터레이스하지 않고 필드를 그대로 통과시킨다. 프로그레시브
    출력 규격이거나 프레임레이트가 다르면 변환이 필요하므로 False(디인터레이스).
    """
    if not std or std.get("setfield") != "tff":
        return False
    if not S.is_interlaced_info(info):
        return False
    try:
        out_fps = std["num"] / std["den"]
    except (KeyError, TypeError, ZeroDivisionError):
        return False
    src_fps = S.parse_frame_rate((info or {}).get("fps", ""))
    if src_fps <= 0:
        return False
    return abs(src_fps - out_fps) <= 0.05


def should_deinterlace_source(std, info):
    """ProgramPlayer가 RawDecoder에 디인터레이스를 맡길지 판단한다."""
    return S.is_interlaced_info(info) and not S.is_interlaced_passthrough(std, info)


def program_standard(name=None):
    """설정에 저장된 방송 표준(없으면 1080i59.94)."""
    if name is None:
        try:
            name = S.load_settings().get("program_standard")
        except Exception:
            name = None
    return S.PROGRAM_STANDARDS.get(name, S.PROGRAM_STANDARDS[S.DEFAULT_STANDARD])


def program_frame_bytes(std):
    return std["w"] * std["h"] * 2          # uyvy422 = 픽셀당 2바이트


def program_samples(std, n):
    """n번째 프레임에 넣을 오디오 샘플 수.

    48000 / 29.97 = 1601.6 이라 프레임마다 1601·1602개를 번갈아 넣어야
    누적 오차가 없다 (초당 정확히 48000개).
    """
    num, den = std["num"], std["den"]
    return (S.AUDIO_RATE * (n + 1) * den) // num - (S.AUDIO_RATE * n * den) // num


def audio_samples_to_send(std, frame_idx, sent_samples):
    """이번 프레임에 보낼 샘플 수와 누적값 (29.97/59.94 립싱크 드리프트 방지).

    고정 샘플 수를 보내면 48000/29.97=1601.6 때문에 시간이 갈수록
    소리가 밀린다. 누적 이론값과의 차이만 보내 오차를 ±1 샘플 안에 둔다.
    """
    target_total = round((frame_idx + 1) * S.AUDIO_RATE * std["den"] / std["num"])
    count = target_total - sent_samples
    return count, sent_samples + count


def audio_peak_dbfs(chunk, channels=2, floor_db=-60.0):
    """s16le PCM 한 덩어리의 채널별 peak dBFS [L, R] (-60 ~ 0).

    PGM 출력과 REC 입력(하이퍼덱) 미터가 같은 계산을 쓴다 (모드별 분기 없음).
    """
    import math
    if not chunk or channels <= 0:
        return [floor_db] * channels
    n = len(chunk) // 2
    if n < channels:
        return [floor_db] * channels
    arr = memoryview(chunk[:n * 2]).cast("h")
    peaks = [0] * channels
    frames = n // channels
    step = max(1, frames // 800)
    for f in range(0, frames, step):
        for c in range(channels):
            v = arr[f * channels + c]
            if v < 0:
                v = -v
            if v > peaks[c]:
                peaks[c] = v
    out = []
    for peak in peaks:
        ratio = peak / 32768.0
        db = 20.0 * math.log10(ratio) if ratio > 1e-6 else floor_db
        out.append(round(max(floor_db, min(0.0, db)), 1))
    return out


def silence(samples):
    return b"\x00\x00\x00\x00" * max(0, samples)


def audio_peak(chunk):
    """s16le 스테레오 한 덩어리의 최대 진폭(0.0~1.0). 레벨 미터용."""
    if not chunk:
        return 0.0
    try:
        data = memoryview(chunk)
        # 2바이트 정렬이 안 맞는 조각도 있어 짝수 길이로 자른다
        n = len(data) // 2
        if n <= 0:
            return 0.0
        big = 32768.0
        peak = 0
        arr = memoryview(data[:n * 2]).cast("h")
        step = max(1, n // 800)          # 800샘플만 보면 충분하다(속도)
        for i in range(0, n, step):
            v = arr[i]
            if v < 0:
                v = -v
            if v > peak:
                peak = v
        return min(1.0, peak / big)
    except Exception:
        return 0.0


def crossfade_audio(old, new, fade_ms=20):
    """TAKE 순간 소리를 20ms 크로스페이드해 '툭' 소리(팝 노이즈)를 막는다.

    영상은 프레임 경계에서 한 번에 바뀌지만, 소리는 파형이 끊기면
    스피커에서 딱 소리가 난다. 바뀍 자리만 이전 소리에서 새 소리로
    부드럽게 넘긴다.
    """
    if not old or not new or old == new:
        return new
    fade = int(S.AUDIO_RATE * fade_ms / 1000) * 4     # 스테레오 s16 = 4바이트
    n = min(len(old), len(new), fade) // 4
    if n <= 0:
        return new
    try:
        from array import array
        a = array("h")
        a.frombytes(old[:n * 4])
        b = array("h")
        b.frombytes(new[:n * 4])
        out = array("h")
        for i in range(n):
            w = i / max(1, n - 1)          # 0 → 1
            out.append(int(a[2 * i] * (1 - w) + b[2 * i] * w))
            out.append(int(a[2 * i + 1] * (1 - w) + b[2 * i + 1] * w))
        return out.tobytes() + new[n * 4:]
    except Exception:
        return new


def _black_frame(std):
    """정지(블랙) 화면 한 장. 매 프레임 새로 만들지 않고 재사용한다.

    ⚠︎ uyvy422는 픽셀 두 개가 [U, Y0, V, Y1] 순서다. 검정은 Y=16, U=V=128
    이므로 바이트 순서가 [128, 16, 128, 16] 이어야 한다. 예전처럼 [16, 128]을
    반복하면 U=16(색차 0)이 되어 **초록 화면**이 나간다.
    """
    return bytes([128, 16, 128, 16]) * (std["w"] * std["h"] // 2)


def program_still(which="pvw", width=960):
    """그 버스에 지금 나가고 있는 화면 한 장을 JPEG로 만든다.

    PVW는 다음 항목 첫 화면 스틸을 계속 내보내므로 브라우저에도 같은
    한 장을 보여 주면 된다. 영상을 계속 인코딩하는 것보다 가볍고,
    PC가 느리거나 화면이 막혀도 그림이 사라지지 않는다.
    """
    bus = S.PROGRAM.pvw_bus if which == "pvw" else S.PROGRAM.bus
    seq, frame, _audio = bus.peek()
    if not frame:
        return b""
    key = (which, seq)
    with S._STILL_CACHE_LOCK:
        if S._STILL_CACHE["key"] == key and S._STILL_CACHE["data"]:
            return S._STILL_CACHE["data"]
    std = S.PROGRAM.std
    cmd = [S.FFMPEG, "-hide_banner", "-loglevel", "error",
           "-f", "rawvideo", "-pix_fmt", "uyvy422",
           "-s", f"{std['w']}x{std['h']}", "-i", "pipe:0",
           "-frames:v", "1", "-vf", f"scale={width}:-2",
           "-f", "mjpeg", "-q:v", "4", "pipe:1"]
    try:
        proc = S._run_hidden(cmd, input=frame, capture_output=True,
                              timeout=15)
        data = proc.stdout or b""
    except Exception:
        data = b""
    if data:
        with S._STILL_CACHE_LOCK:
            S._STILL_CACHE["key"] = key
            S._STILL_CACHE["data"] = data
    return data
