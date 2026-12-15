#!/usr/bin/env python3
"""플레이리스트 플레이어 + 덱링크 녹화 서버.

Python 표준 라이브러리만 사용한다. 재생/녹화는 ffmpeg가 담당한다.
- 재생: XDCAM HD422(MXF MPEG-2 4:2:2) 등을 ffmpeg으로 실시간 변환해
  조각난 MP4(fMP4)로 브라우저 <video>에 흘려보낸다. 시간 이동은
  시작 지점을 바꿔 스트림을 다시 여는 방식이다.
- 녹화: ffmpeg decklink 입력 장치로 SDI를 받아 H.264 MP4 또는
  XDCAM HD422 MXF로 저장한다. 덱링크가 없으면 안내만 하고 죽지 않는다.
"""
import ftplib
import json
import os
import queue
import re
import socket
import shutil
import subprocess
import sys
import threading
import time
import secrets
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import sys
if getattr(sys, "frozen", False):
    BASE = Path(sys.executable).resolve().parent
    STATIC = Path(getattr(sys, "_MEIPASS", BASE)) / "static"
else:
    BASE = Path(__file__).resolve().parent
    STATIC = BASE / "static"
UPLOAD_DIR = BASE / "uploads"
VIDEO_EXTS = {".mxf", ".mp4", ".mov", ".mkv", ".ts", ".m2ts", ".avi", ".wmv", ".mpg", ".mpeg"}
PORT = int(os.environ.get("PLAYLIST_PORT", "8090"))
# 채널별 모니터 피드 로컬 포트: 녹화 피드 수신 19101/19102,
# 모니터 출력 프로세스 연결 19201/19202 (둘 다 127.0.0.1 전용)
MONITOR_FEED_BASE = 19100
MONITOR_OUT_BASE = 19200
# 유튜브 RTMP 송출 주소. 시험 때는 환경변수로 null/파일 출력으로 바꿀 수 있다.
STREAM_RTMP_BASE = os.environ.get(
    "PLAYRECODER_STREAM_RTMP", "rtmp://a.rtmp.youtube.com/live2")
STREAM_KEY_FILE = BASE / "stream_key.txt"  # 설정 파일과 분리, 권한 600으로 저장
OAUTH_CLIENT_FILE = BASE / "oauth_client.json"  # 사용자가 넣는 OAuth 클라이언트, 권한 600
OAUTH_TOKEN_FILE = BASE / "oauth_token.json"    # 구글 로그인 토큰, 권한 600
OAUTH_SCOPE = "https://www.googleapis.com/auth/youtube.readonly"
STREAM_BITRATES_KBPS = (3000, 4500, 6000, 9000, 12000)


def find_ffmpeg(name):
    """앱 폴더에 같이 둔 ffmpeg를 먼저 찾고, 없으면 PATH에서 찾는다."""
    exe = name + (".exe" if os.name == "nt" else "")
    for cand in (BASE / exe, BASE / "ffmpeg" / exe):
        if cand.exists():
            return str(cand)
    return shutil.which(name) or name


FFMPEG = find_ffmpeg("ffmpeg")
FFPROBE = find_ffmpeg("ffprobe")


def probe(path):
    """ffprobe로 길이·코덱·인터레이스 여부를 읽는다."""
    try:
        out = subprocess.run(
            [FFPROBE, "-v", "quiet", "-print_format", "json",
             "-show_format", "-show_streams", str(path)],
            capture_output=True, text=True, timeout=30)
        data = json.loads(out.stdout or "{}")
    except Exception:
        return None
    fmt = data.get("format", {})
    v = next((s for s in data.get("streams", []) if s.get("codec_type") == "video"), {})
    a = next((s for s in data.get("streams", []) if s.get("codec_type") == "audio"), {})
    try:
        duration = float(fmt.get("duration") or v.get("duration") or 0)
    except (TypeError, ValueError):
        duration = 0.0
    return {
        "path": str(path),
        "name": Path(path).name,
        "duration": duration,
        "codec": v.get("codec_name", ""),
        "width": v.get("width", 0),
        "height": v.get("height", 0),
        "field_order": v.get("field_order", ""),
        "audio": a.get("codec_name", ""),
        "size": int(fmt.get("size") or 0),
    }


def list_decklink_devices():
    """ffmpeg decklink 입력 장치 목록. 없으면 빈 목록 + 사유."""
    try:
        r = subprocess.run(
            [FFMPEG, "-hide_banner", "-f", "decklink", "-list_devices", "1", "-i", "dummy"],
            capture_output=True, text=True, timeout=20)
        text = r.stderr + r.stdout
    except Exception as e:
        return [], f"장치 조회 실패: {e}"
    if "Unknown input format" in text or "decklink" not in text.lower():
        return [], "이 ffmpeg에 decklink 입력이 없습니다. 덱링크용 ffmpeg(Blackmagic Desktop Video 설치 + decklink 포함 빌드)가 필요합니다."
    devices = []
    in_list = False
    for line in text.splitlines():
        if "Blackmagic DeckLink devices" in line or "decklink devices" in line.lower():
            in_list = True
            continue
        m = re.search(r"^\s*\[decklink[^\]]*\]\s+'([^']+)'", line)
        if m:
            devices.append(m.group(1))
        elif in_list:
            m = re.search(r"^\s*\[\d+\]\s+'([^']+)'", line)
            if m:
                devices.append(m.group(1))
    if not devices:
        return [], "덱링크 장치가 보이지 않습니다. 카드와 드라이버(Desktop Video)를 확인하세요."
    return devices, ""


_decklink_out_cache = None


def decklink_output_available():
    """ffmpeg에 decklink 출력(muxer)이 있는지 확인한다 (결과 캐시)."""
    global _decklink_out_cache
    if _decklink_out_cache is None:
        try:
            r = subprocess.run([FFMPEG, "-hide_banner", "-muxers"],
                               capture_output=True, text=True, timeout=20)
            _decklink_out_cache = bool(
                re.search(r"^\s*\S+\s+decklink\s", r.stdout, re.M))
        except Exception:
            _decklink_out_cache = False
    return _decklink_out_cache


_ndi_cache = None


def ndi_available():
    """ffmpeg 빌드에 libndi_newtek 입력이 있는지 확인한다 (결과 캐시)."""
    global _ndi_cache
    if _ndi_cache is None:
        try:
            r = subprocess.run([FFMPEG, "-hide_banner", "-formats"],
                               capture_output=True, text=True, timeout=20)
            _ndi_cache = "libndi_newtek" in (r.stdout + r.stderr)
        except Exception:
            _ndi_cache = False
    return _ndi_cache


NDI_UNAVAILABLE_MSG = ("이 ffmpeg에 NDI(libndi) 입력이 없습니다. "
                       "libndi가 포함된 ffmpeg 빌드와 NDI Tools/런타임이 필요합니다.")


def list_ndi_sources():
    """NDI 소스 목록. libndi가 없으면 빈 목록 + 안내."""
    if not ndi_available():
        return [], NDI_UNAVAILABLE_MSG
    try:
        r = subprocess.run(
            [FFMPEG, "-hide_banner", "-f", "libndi_newtek",
             "-find_sources", "1", "-i", "dummy"],
            capture_output=True, text=True, timeout=20)
        text = r.stderr + r.stdout
    except Exception as e:
        return [], f"NDI 소스 조회 실패: {e}"
    sources = []
    for line in text.splitlines():
        m = re.search(r"'([^']+\([^']+\))'", line)
        if m and m.group(1) not in sources:
            sources.append(m.group(1))
    if not sources:
        return [], "보이는 NDI 소스가 없습니다. 같은 네트워크에서 NDI 송출이 켜져 있는지 확인하세요."
    return sources, ""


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
    if kind not in SOURCE_KINDS:
        kind = "decklink"
    if kind == "test":
        # 실제 입력처럼 실시간 속도로 나오게 -re를 붙인다
        if preview:
            return (["-re", "-f", "lavfi", "-i",
                     "testsrc2=size=1280x720:rate=30000/1001",
                     "-re", "-f", "lavfi", "-i",
                     "sine=frequency=1000:sample_rate=48000"], "")
        w, h = RESOLUTIONS.get(resolution, RESOLUTIONS["hd"])
        return (["-re", "-f", "lavfi", "-i",
                 f"testsrc2=size={w}x{h}:rate=30000/1001,format=yuv422p",
                 "-re", "-f", "lavfi", "-i",
                 f"sine=frequency={1000 if channel == 1 else 660}"
                 ":sample_rate=48000"], "")
    if kind == "decklink":
        if not device:
            return None, "덱링크 입력 포트를 골라 주세요."
        return ["-f", "decklink", "-i", device], ""
    if kind == "ndi":
        if not ndi_available():
            return None, NDI_UNAVAILABLE_MSG
        name = (device or "").strip()
        if not name:
            return None, "NDI 소스 이름을 넣어 주세요. 예: PC이름 (OBS)"
        return ["-f", "libndi_newtek", "-i", name], ""
    # url: 인터넷 스트림 (HLS/RTSP/RTMP/SRT 등)
    addr = (url or "").strip()
    scheme = addr.split("://", 1)[0].lower() if "://" in addr else ""
    if scheme not in URL_SCHEMES:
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
# 코덱·해상도별 영상 비트레이트(Mbps). 녹화 인코딩과 용량 계산이 같은 값을 쓴다.
CODEC_VIDEO_MBPS = {
    "h264": {"sd": 8.0, "hd": 25.0, "4k": 80.0},
    "h265": {"sd": 4.0, "hd": 13.0, "4k": 40.0},
    "xdcam": {"sd": 50.0, "hd": 50.0, "4k": 50.0},  # HD 규격, 해상도 무관
}
CODEC_AUDIO_MBPS = {"h264": 0.192, "h265": 0.192, "xdcam": 2.304}  # AAC 192k / PCM 24bit 스테레오


def record_capacity(codec, resolution, folder):
    """선택한 코덱·해상도의 시간당 용량과 저장 폴더 기준 녹화 가능 시간."""
    codec = codec if codec in CODEC_VIDEO_MBPS else "h264"
    resolution = resolution if resolution in RESOLUTIONS else "hd"
    video_mbps = CODEC_VIDEO_MBPS[codec][resolution]
    audio_mbps = CODEC_AUDIO_MBPS[codec]
    total_mbps = video_mbps + audio_mbps
    bytes_per_hour = total_mbps * 1_000_000 / 8 * 3600
    folder_p = Path(folder or "recordings").expanduser()
    if not folder_p.is_absolute():
        folder_p = BASE / folder_p
    # 폴더가 아직 없으면 가장 가까운 기존 상위 폴더의 디스크로 계산
    probe_p = folder_p
    while not probe_p.exists() and probe_p.parent != probe_p:
        probe_p = probe_p.parent
    try:
        usage = shutil.disk_usage(probe_p)
        free, total = usage.free, usage.total
        error = ""
    except Exception as e:
        free, total, error = 0, 0, f"디스크 용량을 확인할 수 없습니다: {e}"
    bps = total_mbps * 1_000_000 / 8
    return {
        "codec": codec, "resolution": resolution,
        "video_mbps": video_mbps, "audio_mbps": audio_mbps,
        "total_mbps": round(total_mbps, 3),
        "bytes_per_hour": int(bytes_per_hour),
        "folder": str(folder_p),
        "disk_free": free, "disk_total": total,
        "seconds_1ch": int(free / bps) if bps else 0,
        "seconds_2ch": int(free / (bps * 2)) if bps else 0,
        "error": error,
    }
_gpu_cache = None


def detect_gpu():
    """ffmpeg 인코더 목록에서 GPU 가속 가능 여부를 감지한다."""
    global _gpu_cache
    if _gpu_cache is not None:
        return _gpu_cache
    try:
        r = subprocess.run([FFMPEG, "-hide_banner", "-encoders"],
                           capture_output=True, text=True, timeout=20)
        text = r.stdout + r.stderr
    except Exception:
        text = ""
    def _test(enc):
        if enc not in text:
            return False
        # 목록에 있어도 실제 GPU가 없으면 실패하므로 짧게 시험 인코딩
        try:
            r = subprocess.run(
                [FFMPEG, "-hide_banner", "-loglevel", "error", "-f", "lavfi",
                 "-i", "testsrc2=size=640x360:rate=30", "-t", "0.2",
                 "-c:v", enc, "-pix_fmt", "yuv420p", "-f", "null", "-"],
                capture_output=True, text=True, timeout=25)
            return r.returncode == 0
        except Exception:
            return False
    found = {k: _test(v) for k, v in GPU_ENCODERS.items()}
    found_h265 = {k: (_test(GPU_ENCODERS_H265[k]) if found.get(k) else False)
                  for k in GPU_ENCODERS}
    # 플랫폼 기본값: 맥은 VideoToolbox, 그 외 NVENC > QuickSync 순
    order = (["videotoolbox", "nvenc", "qsv"] if sys.platform == "darwin"
             else ["nvenc", "qsv", "videotoolbox"])
    auto = next((k for k in order if found.get(k)), "cpu")
    _gpu_cache = {"available": found, "available_h265": found_h265,
                  "auto": auto}
    return _gpu_cache


def h264_encoder_args(gpu, bitrate="25M", realtime=False, codec="h264"):
    """선택한 GPU 가속으로 H.264/H.265 인코더 인자를 만든다. 없으면 CPU 폴백."""
    info = detect_gpu()
    encoders = GPU_ENCODERS_H265 if codec == "h265" else GPU_ENCODERS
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
            args = ["-c:v", enc, "-realtime", "1" if realtime else "0"]
        return args + ["-b:v", bitrate, "-maxrate", bitrate,
                       "-bufsize", bitrate, "-pix_fmt", "yuv420p"], choice
    preset = "ultrafast" if realtime else "veryfast"
    cpu_enc = "libx265" if codec == "h265" else "libx264"
    return (["-c:v", cpu_enc, "-preset", preset, "-b:v", bitrate,
             "-maxrate", bitrate, "-bufsize", bitrate,
             "-pix_fmt", "yuv420p"], "cpu")


def list_storage_devices():
    """녹화 저장 장치 목록: 내장 디스크 + 외장 하드/SSD.

    윈도우는 드라이브 문자, 맥은 /Volumes, 리눅스는 /media·/mnt 마운트를
    찾는다. 같은 장치(st_dev)는 한 번만 보여준다.
    """
    cands = []  # (경로, 이름)
    if os.name == "nt":
        import string
        for letter in string.ascii_uppercase:
            root = f"{letter}:\\"
            if os.path.exists(root):
                cands.append((root, f"{letter}: 드라이브"))
    elif sys.platform == "darwin":
        cands.append(("/", "내장 디스크"))
        vols = Path("/Volumes")
        if vols.is_dir():
            for v in sorted(vols.iterdir()):
                cands.append((str(v), v.name))
    else:
        cands.append(("/", "내장 디스크"))
        for base in ("/media", "/mnt", "/run/media"):
            bp = Path(base)
            if not bp.is_dir():
                continue
            for v in sorted(bp.rglob("*")):
                if v.is_dir() and len(v.parts) <= len(bp.parts) + 2:
                    cands.append((str(v), v.name))
    devices, seen = [], set()
    for path, label in cands:
        try:
            dev = os.stat(path).st_dev
            usage = shutil.disk_usage(path)
        except OSError:
            continue
        if dev in seen and path != "/":
            continue
        seen.add(dev)
        devices.append({"path": path, "label": label,
                        "free": usage.free, "total": usage.total})
    return devices


class Recorder:
    """채널 하나를 녹화한다. 2채널 동시 녹화는 Recorder 두 개로 한다.

    녹화 중에는 같은 ffmpeg 한 개가 입력을 한 번만 열어 세 갈래로 나눈다:
    녹화 파일 + 브라우저 미리보기(fMP4) + 덱링크 모니터 출력.
    같은 입력 포트를 미리보기/모니터용으로 또 열면 카드가 막으므로,
    반드시 한 파이프라인에서 갈라야 녹화 중에도 미리보기와 모니터가 산다.
    """

    def __init__(self, channel=1):
        self.channel = channel
        self.proc = None
        self.started = 0.0
        self.outfile = ""
        self.codec = ""
        self.device = ""
        self.source_kind = ""
        self.error = ""
        self.lock = threading.Lock()
        # 미리보기 구독자(브라우저 연결)들과 fMP4 초기화 세그먼트(ftyp+moov)
        self._subs = []
        self._subs_lock = threading.Lock()
        self._init_seg = b""
        self._init_ready = threading.Event()
        self.monitor_device = ""
        self.monitor_feed = False
        self.monitor_error = ""

    def status(self):
        with self.lock:
            running = self.proc is not None and self.proc.poll() is None
            return {
                "channel": self.channel,
                "recording": running,
                "elapsed": (time.time() - self.started) if running else 0,
                "outfile": self.outfile,
                "codec": self.codec,
                "device": self.device,
                "source_kind": self.source_kind,
                "error": self.error,
                "preview_clients": len(self._subs),
                "monitor_feed": bool(running and self.monitor_feed),
                "monitor_device": self.monitor_device if running else "",
                "monitor_error": self.monitor_error,
            }

    # --- 미리보기 스트림 구독 (녹화 중 미리보기) ---
    def subscribe_preview(self):
        """미리보기 연결 하나를 등록한다. (큐, 초기화 세그먼트) 반환."""
        q = queue.Queue(maxsize=300)
        with self._subs_lock:
            self._subs.append(q)
            init = self._init_seg
        return q, init

    def unsubscribe_preview(self, q):
        with self._subs_lock:
            if q in self._subs:
                self._subs.remove(q)

    def _broadcast_preview(self, chunk):
        with self._subs_lock:
            subs = list(self._subs)
        for q in subs:
            try:
                q.put_nowait(chunk)
            except queue.Full:
                # 느린 연결은 오래된 조각을 버리고 최신 화면을 따라간다
                try:
                    q.get_nowait()
                    q.put_nowait(chunk)
                except Exception:
                    pass

    def _preview_reader(self, proc):
        """ffmpeg stdout(fMP4)을 읽어 구독자들에게 나눠준다.

        늦게 붙은 브라우저도 재생할 수 있게 ftyp+moov(초기화 세그먼트)를
        따로 보관했다가 새 구독자에게 먼저 보낸다.
        """
        # MP4 박스 단위로 잘라 보낸다. 늦게 붙은 브라우저가 조각 중간부터
        # 받으면 재생을 못 하므로, 항상 박스 경계(moof 시작)부터 받게 한다.
        buf = bytearray()
        init_done = False
        try:
            while True:
                chunk = proc.stdout.read(65536)
                if not chunk:
                    break
                buf += chunk
                while len(buf) >= 8:
                    size = int.from_bytes(buf[0:4], "big")
                    typ = bytes(buf[4:8])
                    header = 8
                    if size == 1:
                        if len(buf) < 16:
                            break
                        size = int.from_bytes(buf[8:16], "big")
                        header = 16
                    elif size == 0:
                        size = len(buf)
                    if size < header:
                        # 박스 형식이 아니면 그냥 흘려보낸다 (녹화는 유지)
                        init_done = True
                        self._init_ready.set()
                        self._broadcast_preview(bytes(buf))
                        buf = bytearray()
                        break
                    if len(buf) < size:
                        break
                    box = bytes(buf[:size])
                    del buf[:size]
                    if not init_done:
                        with self._subs_lock:
                            self._init_seg += box
                        if typ == b"moov":
                            init_done = True
                            self._init_ready.set()
                        continue
                    self._broadcast_preview(box)
                if not init_done and len(buf) > 4 * 1024 * 1024:
                    init_done = True
                    self._init_ready.set()
                    self._broadcast_preview(bytes(buf))
                    buf = bytearray()
        except Exception:
            pass
        finally:
            self._init_ready.set()
            self._broadcast_preview(None)  # 연결 종료 신호

    def start(self, device, codec, folder, name, resolution="hd", gpu="auto",
              source_kind="decklink", source_url="", monitor_device=""):
        with self.lock:
            if self.proc is not None and self.proc.poll() is None:
                return False, f"채널 {self.channel}은 이미 녹화 중입니다."
            if device == "__test__":
                source_kind = "test"
            # 같은 덱링크 입력 포트를 두 채널이 동시에 열 수 없으므로 막는다
            # (NDI·인터넷 주소·테스트 신호는 같은 소스 동시 사용 허용)
            if source_kind == "decklink" and device:
                for other in RECORDERS.values():
                    if other is not self and other.device == device \
                            and getattr(other, "source_kind", "") == "decklink" \
                            and other.proc is not None \
                            and other.proc.poll() is None:
                        return False, (f"채널 {other.channel}이 같은 입력 포트로 "
                                       f"녹화 중입니다: {device}")
            src, src_err = source_input_args(
                source_kind, device, source_url, self.channel, resolution)
            if src_err:
                return False, src_err
            folder_p = Path(folder).expanduser()
            try:
                folder_p.mkdir(parents=True, exist_ok=True)
            except Exception as e:
                return False, f"저장 폴더를 만들 수 없습니다: {e}"
            stamp = time.strftime("%Y%m%d_%H%M%S")
            base = re.sub(r'[\\/:*?"<>|]', "_", (name or "").strip()) or f"REC_{stamp}"
            base = f"{base}_CH{self.channel}"  # 파일 이름에 채널 구분
            ext = ".mxf" if codec == "xdcam" else ".mp4"
            outfile = folder_p / (base + ext)
            n = 1
            while outfile.exists():
                outfile = folder_p / f"{base}_{n}{ext}"
                n += 1

            # 모니터 출력: 포트 배정(입력 CH1·CH2 / 모니터 출력 1 / 재생 출력 1)
            # 에서 모니터 출력이 배정돼 있으면, 각 채널은 자기 신호를 로컬
            # UDP 피드로 내보내고 모니터 출력 프로세스가 선택된 채널(CH1/CH2
            # 전환 가능)을 받아 덱링크 모니터 포트로 내보낸다. 채널 전환 시
            # 녹화 파이프라인은 건드리지 않고 모니터 프로세스만 갈아끼운다.
            monitor_device = (monitor_device or "").strip()
            monitor_error = ""
            # 피드는 모니터 출력과 유튜브 송출이 함께 쓴다. 송출을 녹화
            # 도중에 켤 수 있게 모니터 포트 배정과 무관하게 항상 만든다.
            monitor_feed = True
            ok_feed, feed_err = FEED_BROKERS[self.channel].ensure()
            if not ok_feed:
                monitor_feed = False
                monitor_error = feed_err

            w, h = RESOLUTIONS.get(resolution, RESOLUTIONS["hd"])
            if codec == "xdcam":
                # XDCAM HD422는 HD 규격이라 4K 선택 시에도 1920x1080으로 저장
                rec_scale = "scale=1920:1080"
                enc = ["-c:v", "mpeg2video", "-pix_fmt", "yuv422p",
                       "-b:v", "50M", "-minrate", "50M", "-maxrate", "50M",
                       "-bufsize", "17825792", "-g", "15", "-bf", "2",
                       "-flags", "+ildct+ilme", "-top", "1",
                       "-c:a", "pcm_s24le", "-ar", "48000", "-ac", "2",
                       "-f", "mxf"]
            else:
                rec_scale = f"scale={w}:{h}"
                mbps = CODEC_VIDEO_MBPS.get(codec, CODEC_VIDEO_MBPS["h264"]) \
                    .get(resolution, 25.0)
                bitrate = f"{mbps:g}M"
                venc, used_gpu = h264_encoder_args(gpu, bitrate, codec=codec)
                enc = [*venc, "-g", "60",
                       "-c:a", "aac", "-b:a", "192k", "-ar", "48000",
                       "-movflags", "+faststart", "-f", "mp4"]

            # 입력을 한 번만 열어 녹화/미리보기/모니터로 가른다.
            # 테스트 신호는 영상·소리가 따로 들어오므로 소리는 두 번째 입력.
            audio_in = "1:a" if source_kind == "test" else "0:a"
            branches = 3 if monitor_feed else 2
            vlabels = "".join(f"[v{i}]" for i in range(branches))
            alabels = "".join(f"[a{i}]" for i in range(branches))
            filt = (f"[0:v]split={branches}{vlabels};"
                    f"[{audio_in}]asplit={branches}{alabels};"
                    f"[v0]{rec_scale}[vrec];"
                    "[v1]scale='min(1280,iw)':-2[vprev]")
            if monitor_feed:
                filt += ";[v2]scale='min(1920,iw)':-2[vmon]"
            prev_enc, _u = h264_encoder_args(gpu, "8M", realtime=True)
            cmd = [FFMPEG, "-hide_banner", "-y", *src,
                   "-filter_complex", filt,
                   # 1) 녹화 파일
                   "-map", "[vrec]", "-map", "[a0]", *enc, str(outfile),
                   # 2) 브라우저 미리보기 (stdout fMP4)
                   "-map", "[vprev]", "-map", "[a1]", *prev_enc, "-g", "30",
                   "-sc_threshold", "0",
                   "-c:a", "aac", "-b:a", "128k", "-ar", "48000", "-ac", "2",
                   "-f", "mp4",
                   "-movflags",
                   "frag_keyframe+empty_moov+default_base_moof+faststart",
                   "pipe:1"]
            if monitor_feed:
                # 3) 모니터 피드: 선택된 채널만 모니터 출력 프로세스가 받아
                # 덱링크 모니터 포트로 내보낸다 (전환해도 녹화는 그대로)
                mon_enc, _u2 = h264_encoder_args(gpu, "12M", realtime=True)
                cmd += ["-map", "[vmon]", "-map", "[a2]", *mon_enc,
                        "-g", "30", "-sc_threshold", "0",
                        "-c:a", "aac", "-b:a", "128k", "-ar", "48000",
                        "-ac", "2", "-f", "mpegts",
                        f"tcp://127.0.0.1:{MONITOR_FEED_BASE + self.channel}"]
            with self._subs_lock:
                self._init_seg = b""
            self._init_ready.clear()
            try:
                self.proc = subprocess.Popen(
                    cmd, stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            except Exception as e:
                return False, f"ffmpeg 실행 실패: {e}"
            self.started = time.time()
            self.outfile = str(outfile)
            self.codec = codec
            self.device = device
            self.source_kind = source_kind
            self.error = ""
            self.monitor_device = monitor_device
            self.monitor_feed = monitor_feed
            self.monitor_error = monitor_error
            threading.Thread(target=self._watch, args=(self.proc,), daemon=True).start()
            threading.Thread(target=self._preview_reader,
                             args=(self.proc,), daemon=True).start()
            # 바로 죽었는지 짧게 확인
            time.sleep(0.8)
            if self.proc.poll() is not None:
                self.monitor_feed = False
                self.monitor_device = ""
                err = self.error.strip().splitlines()
                return False, "녹화 시작 실패: " + (err[-1] if err else "알 수 없는 오류")
            return True, str(outfile)

    def _watch(self, proc):
        tail = []
        try:
            for line in proc.stderr:
                if isinstance(line, bytes):
                    line = line.decode("utf-8", "replace")
                tail.append(line.rstrip())
                tail = tail[-20:]
        except Exception:
            pass
        with self.lock:
            if tail:
                self.error = "\n".join(tail)

    def stop(self):
        with self.lock:
            proc = self.proc
            outfile = self.outfile
        if proc is None or proc.poll() is not None:
            return False, f"채널 {self.channel}은 녹화 중이 아닙니다.", outfile
        try:
            proc.stdin.write(b"q")
            proc.stdin.flush()
        except Exception:
            proc.terminate()
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill()
        with self.lock:
            # 녹화가 끝나면 미리보기 스트림과 모니터 피드도 함께 끝난다
            self.monitor_feed = False
            self.monitor_device = ""
        return True, f"채널 {self.channel} 녹화를 마쳤습니다.", outfile


RECORDERS = {1: Recorder(1), 2: Recorder(2)}
RECORDER = RECORDERS[1]  # 기존 코드 호환용 (채널 1)

class FeedBroker:
    """채널 하나의 피드(모니터·송출 공용)를 중계한다.

    녹화 ffmpeg가 MPEG-TS 피드를 여기로 보내고, 모니터 출력 프로세스와
    유튜브 송출 프로세스가 각각 연결해 받아 간다. 받는 쪽이 느리거나
    없어도 녹화 쪽이 막히지 않게, 연결마다 큐를 두고 넘치면 버린다.
    """

    def __init__(self, channel):
        self.channel = channel
        self.in_sock = None
        self.out_sock = None
        self.clients = {}   # conn -> queue
        self.lock = threading.Lock()
        self.started = False

    def ensure(self):
        with self.lock:
            if self.started:
                return True, ""
            try:
                self.in_sock = self._listen(MONITOR_FEED_BASE + self.channel)
                self.out_sock = self._listen(MONITOR_OUT_BASE + self.channel)
            except OSError as e:
                return False, f"모니터 피드 포트를 열 수 없습니다: {e}"
            self.started = True
            threading.Thread(target=self._accept_feed, daemon=True).start()
            threading.Thread(target=self._accept_client, daemon=True).start()
            return True, ""

    @staticmethod
    def _listen(port):
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind(("127.0.0.1", port))
        s.listen(4)
        return s

    def _accept_feed(self):
        while True:
            try:
                conn, _ = self.in_sock.accept()
            except OSError:
                return
            threading.Thread(target=self._pump, args=(conn,),
                             daemon=True).start()

    def _accept_client(self):
        while True:
            try:
                conn, _ = self.out_sock.accept()
            except OSError:
                return
            conn.settimeout(5)
            q = queue.Queue(maxsize=200)
            with self.lock:
                self.clients[conn] = q
            threading.Thread(target=self._client_writer, args=(conn, q),
                             daemon=True).start()

    def _drop_client(self, conn):
        with self.lock:
            self.clients.pop(conn, None)
        try:
            conn.close()
        except OSError:
            pass

    def _client_writer(self, conn, q):
        try:
            while True:
                data = q.get(timeout=30)
                if data is None:
                    break
                conn.sendall(data)
        except Exception:
            pass
        finally:
            self._drop_client(conn)

    def _pump(self, conn):
        try:
            while True:
                data = conn.recv(65536)
                if not data:
                    break
                with self.lock:
                    queues = list(self.clients.values())
                for q in queues:
                    try:
                        q.put_nowait(data)
                    except queue.Full:
                        pass  # 느린 쪽은 버린다 (녹화·다른 쪽 보호)
        except OSError:
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass


FEED_BROKERS = {1: FeedBroker(1), 2: FeedBroker(2)}


class MonitorManager:
    """덱링크 모니터 출력 1개를 관리한다.

    포트 배정: 녹화 입력 CH1, 녹화 입력 CH2, 모니터 출력 1, 재생 출력 1.
    미리보기 2개는 화면에서 둘 다 보이고, 모니터 출력으로는 선택한
    채널(CH1/CH2 전환)의 신호만 나간다. 전환은 이 프로세스만 갈아끼우므로
    녹화 중인 두 채널 모두 끊기지 않는다.
    """

    def __init__(self):
        self.proc = None
        self.channel = 0          # 지금 모니터로 나가는 채널 (0=없음)
        self.selected = 1         # 사용자가 고른 채널
        self.device = ""
        self.error = ""
        self.lock = threading.Lock()

    def status(self):
        with self.lock:
            running = self.proc is not None and self.proc.poll() is None
            return {"running": running,
                    "channel": self.channel if running else 0,
                    "selected": self.selected,
                    "device": self.device if running else "",
                    "error": self.error}

    def _stop_locked(self):
        proc, self.proc = self.proc, None
        self.channel = 0
        self.device = ""
        if proc is not None and proc.poll() is None:
            try:
                proc.stdin.write(b"q")
                proc.stdin.flush()
                proc.wait(timeout=5)
            except Exception:
                proc.kill()

    def stop(self):
        with self.lock:
            self._stop_locked()
        return True, "모니터 출력을 멈췄습니다."

    def start(self, channel, device):
        """선택 채널의 피드를 받아 모니터 포트로 내보낸다."""
        with self.lock:
            self.selected = channel
            rec = RECORDERS.get(channel)
            if not device:
                self._stop_locked()
                self.error = "모니터 출력 포트가 배정되지 않았습니다."
                return False, self.error
            if rec is None or rec.proc is None or rec.proc.poll() is not None:
                self._stop_locked()
                self.error = f"채널 {channel}이 녹화 중이 아닙니다."
                return False, self.error
            if not rec.monitor_feed:
                self._stop_locked()
                self.error = ("녹화 시작 때 모니터 출력이 배정돼 있지 않아 "
                              "피드가 없습니다. 포트 배정 후 다시 녹화하세요.")
                return False, self.error
            if device != "__test__" and rec.source_kind == "decklink" \
                    and device == rec.device:
                self._stop_locked()
                self.error = "모니터 출력 포트가 녹화 입력과 같습니다."
                return False, self.error
            if device != "__test__" and not decklink_output_available():
                self._stop_locked()
                self.error = ("이 ffmpeg에 decklink 출력이 없어 모니터 출력을 "
                              "할 수 없습니다. 녹화와 미리보기는 계속됩니다.")
                return False, self.error
            if self.proc is not None and self.proc.poll() is None \
                    and self.channel == channel and self.device == device:
                return True, f"채널 {channel} 모니터 출력 중입니다."
            self._stop_locked()
            src = ["-fflags", "nobuffer", "-flags", "low_delay",
                   "-probesize", "1000000", "-analyzeduration", "1000000",
                   "-i", f"tcp://127.0.0.1:{MONITOR_OUT_BASE + channel}"]
            if device == "__test__":
                # 하드웨어 없이 모니터 출력 경로를 확인하는 널 출력
                cmd = [FFMPEG, "-hide_banner", "-loglevel", "error",
                       *src, "-f", "null", "-"]
            else:
                cmd = [FFMPEG, "-hide_banner", "-loglevel", "error",
                       *src, "-vf", "scale=1920:1080",
                       "-c:v", "rawvideo", "-pix_fmt", "uyvy422",
                       "-c:a", "pcm_s16le", "-ar", "48000", "-ac", "2",
                       "-f", "decklink", device]
            try:
                proc = subprocess.Popen(cmd, stdin=subprocess.PIPE,
                                        stdout=subprocess.DEVNULL,
                                        stderr=subprocess.PIPE)
            except Exception as e:
                self.error = f"ffmpeg 실행 실패: {e}"
                return False, self.error
            self.proc = proc
            self.channel = channel
            self.device = device
            self.error = ""
            threading.Thread(target=self._watch, args=(proc,),
                             daemon=True).start()
            time.sleep(0.8)
            if proc.poll() is not None:
                err = self.error.strip().splitlines()
                self._stop_locked()
                self.error = ("모니터 출력 시작 실패: "
                              + (err[-1] if err else "장치를 확인하세요."))
                return False, self.error
            return True, f"채널 {channel} 신호를 모니터 출력({device})으로 보냅니다."

    def _watch(self, proc):
        tail = []
        try:
            for line in proc.stderr:
                tail.append(line.decode("utf-8", "replace").rstrip())
                tail = tail[-10:]
        except Exception:
            pass
        with self.lock:
            if tail and self.proc is proc:
                self.error = "\n".join(tail)

    def on_record_start(self, channel, device):
        """녹화 시작 시 모니터 출력 자동 시작.

        모니터가 이미 다른 채널을 내보내는 중이면 그대로 두고,
        아니면 지금 시작한 채널로 맞춰 내보낸다.
        """
        st = self.status()
        if st["running"]:
            return True, f"모니터 출력은 채널 {st['channel']} 유지 중입니다."
        return self.start(channel, device)

    def on_record_stop(self, channel, device):
        """모니터로 나가던 채널이 멈추면 다른 녹화 채널로 넘기고, 없으면 정지."""
        st = self.status()
        if st["running"] and st["channel"] != channel:
            return True, "모니터 출력 유지 중입니다."
        for ch, rec in RECORDERS.items():
            if ch != channel and rec.proc is not None \
                    and rec.proc.poll() is None and rec.monitor_feed:
                return self.start(ch, device)
        return self.stop()


MONITOR = MonitorManager()


def load_saved_stream_key():
    try:
        return STREAM_KEY_FILE.read_text(encoding="utf-8").strip()
    except Exception:
        return ""


def save_stream_key(key):
    """스트림 키는 설정 파일에 넣지 않고 별도 파일에 권한 600으로 저장한다."""
    STREAM_KEY_FILE.write_text(key.strip() + "\n", encoding="utf-8")
    try:
        os.chmod(STREAM_KEY_FILE, 0o600)
    except OSError:
        pass


def clear_saved_stream_key():
    try:
        STREAM_KEY_FILE.unlink()
    except OSError:
        pass


def _save_private_json(path, data):
    path.write_text(json.dumps(data), encoding="utf-8")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _load_private_json(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def oauth_redirect_uri():
    return f"http://127.0.0.1:{PORT}/oauth/callback"


def oauth_status():
    """자격증명 값은 절대 내보내지 않고 설정 여부만 알린다."""
    client = _load_private_json(OAUTH_CLIENT_FILE)
    token = _load_private_json(OAUTH_TOKEN_FILE)
    return {"has_client": bool(client.get("client_id")
                               and client.get("client_secret")),
            "connected": bool(token.get("refresh_token")
                              or token.get("access_token")),
            "redirect_uri": oauth_redirect_uri()}


_OAUTH_STATES = set()


def oauth_auth_url():
    client = _load_private_json(OAUTH_CLIENT_FILE)
    if not client.get("client_id") or not client.get("client_secret"):
        return ""
    state = secrets.token_urlsafe(24)
    _OAUTH_STATES.add(state)
    q = urllib.parse.urlencode({
        "client_id": client["client_id"],
        "redirect_uri": oauth_redirect_uri(),
        "response_type": "code",
        "scope": OAUTH_SCOPE,
        "access_type": "offline",
        "prompt": "consent",
        "state": state})
    return "https://accounts.google.com/o/oauth2/v2/auth?" + q


def _oauth_token_request(form):
    data = urllib.parse.urlencode(form).encode()
    req = urllib.request.Request(
        "https://oauth2.googleapis.com/token", data=data,
        headers={"Content-Type": "application/x-www-form-urlencoded"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read().decode("utf-8"))


def oauth_exchange_code(code):
    client = _load_private_json(OAUTH_CLIENT_FILE)
    token = _oauth_token_request({
        "code": code, "client_id": client.get("client_id", ""),
        "client_secret": client.get("client_secret", ""),
        "redirect_uri": oauth_redirect_uri(),
        "grant_type": "authorization_code"})
    old = _load_private_json(OAUTH_TOKEN_FILE)
    if not token.get("refresh_token") and old.get("refresh_token"):
        token["refresh_token"] = old["refresh_token"]
    _save_private_json(OAUTH_TOKEN_FILE, token)
    return token


def oauth_access_token():
    token = _load_private_json(OAUTH_TOKEN_FILE)
    if token.get("access_token") and token.get("expires_at", 0) > time.time() + 60:
        return token["access_token"]
    if not token.get("refresh_token"):
        return token.get("access_token", "")
    client = _load_private_json(OAUTH_CLIENT_FILE)
    fresh = _oauth_token_request({
        "refresh_token": token["refresh_token"],
        "client_id": client.get("client_id", ""),
        "client_secret": client.get("client_secret", ""),
        "grant_type": "refresh_token"})
    token.update(fresh)
    token["expires_at"] = time.time() + int(fresh.get("expires_in", 3600))
    _save_private_json(OAUTH_TOKEN_FILE, token)
    return token.get("access_token", "")


def oauth_fetch_stream_key():
    """유튜브 liveStreams에서 스트림 키를 가져와 저장한다. 키 값은 반환하지 않는다."""
    access = oauth_access_token()
    if not access:
        return False, "구글 로그인이 필요합니다."
    q = urllib.parse.urlencode(
        {"part": "cdn,snippet,status", "mine": "true"})
    req = urllib.request.Request(
        "https://www.googleapis.com/youtube/v3/liveStreams?" + q,
        headers={"Authorization": "Bearer " + access})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            data = json.loads(r.read().decode("utf-8"))
    except Exception as e:
        return False, f"스트림 키를 가져오지 못했습니다: {e}"
    for item in data.get("items", []):
        key = (item.get("cdn", {}).get("ingestionInfo", {})
               .get("streamName", "")).strip()
        if key:
            save_stream_key(key)
            return True, "유튜브 스트림 키를 가져와 저장했습니다. (••••••••)"
    return False, ("유튜브 채널에 스트림이 없습니다. 유튜브 스튜디오에서 "
                   "라이브 스트림을 먼저 만들어 주세요.")


class StreamManager:
    """OBS처럼 녹화 중인 채널 신호를 나눠 유튜브로 RTMP 송출한다.

    입력을 다시 열지 않고 녹화 파이프라인 피드(FeedBroker)를 받아
    GPU 가속 H.264로 인코딩해 보낸다. 녹화 파일 인코딩과 분리돼 있어
    송출을 켜고 꺼도 녹화는 끊기지 않는다.
    스트림 키는 메모리에만 두고 상태·오류 메시지에 절대 내보내지 않는다.
    """

    def __init__(self):
        self.proc = None
        self.channel = 0
        self.bitrate_kbps = 6000
        self.started = 0.0
        self.error = ""
        self._key = ""
        self.lock = threading.Lock()

    def status(self):
        with self.lock:
            running = self.proc is not None and self.proc.poll() is None
            return {"streaming": running,
                    "channel": self.channel if running else 0,
                    "elapsed": (time.time() - self.started) if running else 0,
                    "bitrate_kbps": self.bitrate_kbps,
                    "has_saved_key": bool(load_saved_stream_key()),
                    "oauth": oauth_status(),
                    "error": self.error}

    def _sanitize(self, text):
        if self._key:
            text = text.replace(self._key, "***")
        return text

    def start(self, channel, stream_key="", save_key=False,
              bitrate_kbps=6000, gpu="auto"):
        with self.lock:
            if self.proc is not None and self.proc.poll() is None:
                return False, f"이미 채널 {self.channel} 송출 중입니다."
            if channel not in RECORDERS:
                return False, "채널은 1 또는 2입니다."
            try:
                bitrate_kbps = int(bitrate_kbps)
            except (TypeError, ValueError):
                bitrate_kbps = 6000
            if bitrate_kbps not in STREAM_BITRATES_KBPS:
                return False, "송출 비트레이트를 목록에서 골라 주세요."
            rec = RECORDERS[channel]
            if rec.proc is None or rec.proc.poll() is not None:
                return False, (f"채널 {channel} 녹화를 먼저 시작하세요. "
                               "녹화 중인 신호를 나눠 송출합니다.")
            if not rec.monitor_feed:
                return False, "송출 피드가 없습니다. 녹화를 다시 시작해 주세요."
            key = (stream_key or "").strip() or load_saved_stream_key()
            if not key:
                return False, "유튜브 스트림 키를 넣어 주세요."
            if save_key:
                save_stream_key(key)
            else:
                clear_saved_stream_key()
            self._key = key
            venc, _used = h264_encoder_args(
                gpu, f"{bitrate_kbps}k", realtime=True)
            src = ["-fflags", "nobuffer", "-flags", "low_delay",
                   "-probesize", "1000000", "-analyzeduration", "1000000",
                   "-i", f"tcp://127.0.0.1:{MONITOR_OUT_BASE + channel}"]
            base = STREAM_RTMP_BASE.strip()
            if base == "null":
                dest = ["-f", "null", "-"]          # 시험용 널 출력
            elif base.startswith("file:"):
                dest = ["-f", "flv", base[5:]]       # 시험용 파일 출력
            else:
                dest = ["-f", "flv", "-flvflags", "no_duration_filesize",
                        base.rstrip("/") + "/" + key]
            cmd = [FFMPEG, "-hide_banner", "-loglevel", "error", *src,
                   *venc, "-g", "60", "-keyint_min", "60",
                   "-sc_threshold", "0",
                   "-c:a", "aac", "-b:a", "160k", "-ar", "48000", "-ac", "2",
                   *dest]
            try:
                proc = subprocess.Popen(cmd, stdin=subprocess.PIPE,
                                        stdout=subprocess.DEVNULL,
                                        stderr=subprocess.PIPE)
            except Exception as e:
                return False, f"ffmpeg 실행 실패: {e}"
            self.proc = proc
            self.channel = channel
            self.bitrate_kbps = bitrate_kbps
            self.started = time.time()
            self.error = ""
            threading.Thread(target=self._watch, args=(proc,),
                             daemon=True).start()
            time.sleep(1.0)
            if proc.poll() is not None:
                err = self._sanitize(self.error).strip().splitlines()
                self.proc = None
                self.channel = 0
                return False, ("송출 시작 실패: "
                               + (err[-1] if err else
                                  "스트림 키와 인터넷 연결을 확인하세요."))
            return True, f"채널 {channel} 유튜브 송출을 시작했습니다."

    def stop(self, reason=""):
        with self.lock:
            proc, self.proc = self.proc, None
            channel, self.channel = self.channel, 0
            self._key = ""
        if proc is None or proc.poll() is not None:
            return False, "송출 중이 아닙니다."
        try:
            proc.stdin.write(b"q")
            proc.stdin.flush()
            proc.wait(timeout=8)
        except Exception:
            proc.kill()
        return True, reason or f"채널 {channel} 송출을 멈췄습니다."

    def on_record_stop(self, channel):
        st = self.status()
        if st["streaming"] and st["channel"] == channel:
            return self.stop(f"채널 {channel} 녹화가 끝나 송출도 멈췄습니다.")
        return False, ""

    def _watch(self, proc):
        tail = []
        try:
            for line in proc.stderr:
                tail.append(self._sanitize(
                    line.decode("utf-8", "replace")).rstrip())
                tail = tail[-10:]
        except Exception:
            pass
        with self.lock:
            if tail and self.proc is proc:
                self.error = "\n".join(tail)


STREAMER = StreamManager()


def stream_cmd(path, start, resolution="hd", gpu="auto"):
    info = probe(path) or {}
    vf = []
    if info.get("field_order") in ("tt", "bb", "tb", "bt"):
        vf.append("yadif=0:-1:0")
    maxw = RESOLUTIONS.get(resolution, RESOLUTIONS["hd"])[0]
    vf.append(f"scale='min({maxw},iw)':-2")
    venc, _used = h264_encoder_args(gpu, "25M", realtime=True)
    cmd = [FFMPEG, "-hide_banner", "-loglevel", "error"]
    if start > 0:
        cmd += ["-ss", f"{start:.3f}"]
    cmd += ["-i", str(path), "-vf", ",".join(vf), *venc,
            "-g", "50", "-sc_threshold", "0",
            "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2",
            "-f", "mp4",
            "-movflags", "frag_keyframe+empty_moov+default_base_moof+faststart",
            "pipe:1"]
    return cmd


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def _json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _body_json(self):
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n) if n else b"{}"
        try:
            return json.loads(raw.decode("utf-8"))
        except Exception:
            return {}

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(u.query)
        if u.path in ("/", "/index.html"):
            data = (STATIC / "index.html").read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        elif u.path == "/api/probe":
            path = q.get("path", [""])[0]
            info = probe(path) if path and Path(path).exists() else None
            self._json(info or {"error": "파일을 찾을 수 없습니다."}, 200 if info else 404)
        elif u.path == "/api/scan":
            folder = q.get("folder", [""])[0]
            p = Path(folder).expanduser()
            if not p.is_dir():
                self._json({"error": "폴더를 찾을 수 없습니다.", "files": []})
                return
            files = []
            for f in sorted(p.iterdir()):
                if f.is_file() and f.suffix.lower() in VIDEO_EXTS:
                    info = probe(f)
                    if info:
                        files.append(info)
            self._json({"files": files})
        elif u.path == "/api/decklink/devices":
            devices, note = list_decklink_devices()
            self._json({"devices": devices, "note": note})
        elif u.path == "/api/ndi/sources":
            sources, note = list_ndi_sources()
            self._json({"available": ndi_available(),
                        "sources": sources, "note": note})
        elif u.path == "/api/gpu":
            self._json(detect_gpu())
        elif u.path == "/api/storage/devices":
            self._json({"devices": list_storage_devices()})
        elif u.path == "/api/record/capacity":
            self._json(record_capacity(q.get("codec", ["h264"])[0],
                                       q.get("resolution", ["hd"])[0],
                                       q.get("folder", [""])[0]))
        elif u.path == "/api/record/status":
            channels = {str(ch): r.status() for ch, r in RECORDERS.items()}
            running = [c for c in channels.values() if c["recording"]]
            self._json({
                "channels": channels,
                "recording": bool(running),
                "elapsed": max((c["elapsed"] for c in running), default=0),
                "monitor": MONITOR.status(),
                "stream": STREAMER.status(),
            })
        elif u.path == "/api/settings":
            self._json(load_settings())
        elif u.path == "/api/hyperdeck/status":
            self._json(HYPERDECKS.status())
        elif u.path == "/api/hyperdeck/files":
            try:
                deck = int(q.get("deck", ["1"])[0])
            except ValueError:
                deck = 1
            ok, msg, files = HYPERDECKS.list_files(deck)
            self._json({"ok": ok, "message": msg, "files": files})
        elif u.path == "/api/stream/status":
            self._json(STREAMER.status())
        elif u.path == "/oauth/callback":
            code = q.get("code", [""])[0]
            state = q.get("state", [""])[0]
            if not code or state not in _OAUTH_STATES:
                text = "구글 로그인이 취소됐거나 상태가 맞지 않습니다. 창을 닫고 다시 시도해 주세요."
            else:
                _OAUTH_STATES.discard(state)
                try:
                    oauth_exchange_code(code)
                    ok, text = oauth_fetch_stream_key()
                    if ok:
                        text = ("구글 로그인 완료. 유튜브 스트림 키를 가져와 "
                                "저장했습니다. 이 창을 닫고 프로그램으로 돌아가세요.")
                except Exception as e:
                    text = f"구글 로그인 처리 실패: {e}"
            data = ("<!DOCTYPE html><html lang=\"ko\"><meta charset=\"utf-8\">"
                    "<title>유튜브 로그인</title>"
                    "<body style=\"font-family:sans-serif;padding:40px;"
                    "font-size:20px;line-height:1.6\"><h1>유튜브 로그인</h1><p>"
                    + text + "</p></body></html>").encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        elif u.path == "/api/output/status":
            status = OUTPUTTER.status()
            mon = MONITOR.status()
            if mon["running"]:
                status["monitor"] = {
                    "running": True, "device": mon["device"],
                    "source": f"record{mon['channel']}",
                    "channel": mon["channel"], "error": mon["error"]}
            self._json(status)
        elif u.path == "/api/upload/status":
            self._json({"jobs": UPLOADER.status(),
                        "rclone": bool(shutil.which("rclone"))})
        elif u.path == "/api/playlist/list":
            PLAYLIST_DIR.mkdir(parents=True, exist_ok=True)
            names = sorted(p.stem for p in PLAYLIST_DIR.glob("*.json"))
            self._json({"playlists": names})
        elif u.path == "/api/playlist/load":
            name = Path(q.get("name", [""])[0]).stem
            f = PLAYLIST_DIR / (name + ".json")
            if not f.exists():
                self._json({"error": "플레이리스트를 찾을 수 없습니다.", "files": []})
                return
            try:
                paths = json.loads(f.read_text(encoding="utf-8")).get("paths", [])
            except Exception:
                paths = []
            files, missing = [], []
            for p in paths:
                info = probe(p) if Path(p).exists() else None
                (files if info else missing).append(info or p)
            self._json({"files": files, "missing": missing})
        elif u.path == "/preview":
            self._preview(q)
        elif u.path == "/stream":
            self._stream(q)
        else:
            self._json({"error": "not found"}, 404)

    def _stream(self, q):
        path = q.get("path", [""])[0]
        try:
            start = max(0.0, float(q.get("t", ["0"])[0]))
        except ValueError:
            start = 0.0
        if not path or not Path(path).exists():
            self._json({"error": "파일을 찾을 수 없습니다."}, 404)
            return
        st = load_settings()
        proc = subprocess.Popen(stream_cmd(path, start, st["resolution"], st["gpu"]),
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        try:
            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            while True:
                chunk = proc.stdout.read(65536)
                if not chunk:
                    break
                self.wfile.write(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            try:
                proc.kill()
            except Exception:
                pass

    def _preview_from_recorder(self, rec):
        """녹화 중인 채널의 미리보기 스트림을 브라우저로 흘려보낸다."""
        q, init = rec.subscribe_preview()
        try:
            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            if not init:
                rec._init_ready.wait(timeout=10)
                with rec._subs_lock:
                    init = rec._init_seg
            if init:
                self.wfile.write(init)
            while True:
                try:
                    chunk = q.get(timeout=5)
                except queue.Empty:
                    if rec.proc is None or rec.proc.poll() is not None:
                        break
                    continue
                if chunk is None:
                    break
                self.wfile.write(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            rec.unsubscribe_preview(q)

    def _preview(self, q):
        device = q.get("device", ["__test__"])[0]
        kind = q.get("kind", ["decklink"])[0]
        url = q.get("url", [""])[0]
        try:
            channel = int(q.get("channel", ["1"])[0])
        except ValueError:
            channel = 1
        rec = RECORDERS.get(channel)
        if rec is not None and rec.proc is not None \
                and rec.proc.poll() is None:
            # 녹화 중: 입력을 또 열지 않고 녹화 파이프라인의 미리보기를 받는다
            self._preview_from_recorder(rec)
            return
        src, src_err = source_input_args(kind, device, url, channel,
                                         preview=True)
        if src_err:
            self._json({"ok": False, "message": src_err}, 400)
            return
        st = load_settings()
        venc, _u = h264_encoder_args(st["gpu"], "8M", realtime=True)
        cmd = [FFMPEG, "-hide_banner", "-loglevel", "error", *src,
               "-vf", "scale='min(1280,iw)':-2", *venc, "-g", "50",
               "-c:a", "aac", "-b:a", "128k", "-ar", "48000", "-ac", "2",
               "-f", "mp4",
               "-movflags", "frag_keyframe+empty_moov+default_base_moof+faststart",
               "pipe:1"]
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL)
        try:
            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            while True:
                chunk = proc.stdout.read(65536)
                if not chunk:
                    break
                self.wfile.write(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            try:
                proc.kill()
            except Exception:
                pass

    def do_POST(self):
        u = urllib.parse.urlparse(self.path)
        if u.path == "/api/record/start":
            d = self._body_json()
            st = load_settings()
            ch = d.get("channel", 1)
            rec = RECORDERS.get(ch)
            if rec is None:
                self._json({"ok": False, "message": "채널은 1 또는 2입니다."})
                return
            ok, msg = rec.start(d.get("device", ""), d.get("codec", "h264"),
                                d.get("folder", ""), d.get("name", ""),
                                d.get("resolution", st["resolution"]),
                                d.get("gpu", st["gpu"]),
                                d.get("source_kind", "decklink"),
                                d.get("source_url", ""),
                                monitor_device=st.get("port_monitor_out", ""))
            mon_ok, mon_msg = (False, "")
            if ok:
                OUTPUTTER.stop("monitor")  # 수동 모니터와 포트 충돌 방지
                mon_ok, mon_msg = MONITOR.on_record_start(
                    ch, st.get("port_monitor_out", ""))
                save_settings({"monitor_channel": MONITOR.selected})
            mon = MONITOR.status()
            self._json({"ok": ok, "message": msg, "channel": ch,
                        "outfile": rec.outfile if ok else "",
                        "monitor_active": mon["running"],
                        "monitor_channel": mon["channel"],
                        "monitor_device": mon["device"],
                        "monitor_error": "" if mon_ok else mon_msg})
        elif u.path == "/api/record/stop":
            d = self._body_json()
            ch = d.get("channel", 1)
            rec = RECORDERS.get(ch)
            if rec is None:
                self._json({"ok": False, "message": "채널은 1 또는 2입니다."})
                return
            ok, msg, outfile = rec.stop()
            if ok:
                STREAMER.on_record_stop(ch)
                # 모니터로 나가던 채널이면 다른 채널로 넘기거나 출력 정지
                MONITOR.on_record_stop(
                    ch, load_settings().get("port_monitor_out", ""))
                save_settings({"monitor_channel": MONITOR.selected})
            info = probe(outfile) if ok and outfile and Path(outfile).exists() else None
            if info:
                info["channel"] = ch
            uploaded = False
            if ok and outfile and load_settings()["drive_enabled"]:
                UPLOADER.enqueue(outfile)
                uploaded = True
            self._json({"ok": ok, "message": msg, "channel": ch,
                        "outfile": outfile,
                        "info": info, "upload_queued": uploaded})
        elif u.path == "/api/stream/start":
            d = self._body_json()
            st = load_settings()
            ch = d.get("channel", 1)
            ok, msg = STREAMER.start(
                ch, d.get("stream_key", ""), bool(d.get("save_key")),
                d.get("bitrate_kbps", 6000), d.get("gpu", st["gpu"]))
            if ok:
                save_settings({"stream_channel": ch,
                               "stream_bitrate": STREAMER.bitrate_kbps})
            self._json({"ok": ok, "message": msg,
                        "stream": STREAMER.status()})
        elif u.path == "/api/stream/stop":
            self._body_json()
            ok, msg = STREAMER.stop()
            self._json({"ok": ok, "message": msg,
                        "stream": STREAMER.status()})
        elif u.path == "/api/stream/key":
            d = self._body_json()
            if d.get("action") == "delete":
                clear_saved_stream_key()
                self._json({"ok": True, "message": "저장된 스트림 키를 삭제했습니다.",
                            "stream": STREAMER.status()})
            else:
                key = (d.get("stream_key") or "").strip()
                if not key:
                    self._json({"ok": False, "message": "스트림 키를 넣어 주세요.",
                                "stream": STREAMER.status()})
                else:
                    save_stream_key(key)
                    self._json({"ok": True,
                                "message": "스트림 키를 저장했습니다. (••••••••)",
                                "stream": STREAMER.status()})
        elif u.path == "/api/oauth/client":
            d = self._body_json()
            if d.get("action") == "delete":
                for f in (OAUTH_CLIENT_FILE, OAUTH_TOKEN_FILE):
                    try:
                        f.unlink()
                    except OSError:
                        pass
                self._json({"ok": True, "message": "OAuth 설정과 로그인을 지웠습니다.",
                            "stream": STREAMER.status()})
            else:
                cid = (d.get("client_id") or "").strip()
                secret = (d.get("client_secret") or "").strip()
                if not cid or not secret:
                    self._json({"ok": False,
                                "message": "OAuth 클라이언트 ID와 시크릿을 넣어 주세요.",
                                "stream": STREAMER.status()})
                else:
                    _save_private_json(OAUTH_CLIENT_FILE,
                                       {"client_id": cid,
                                        "client_secret": secret})
                    self._json({"ok": True, "message": "OAuth 클라이언트를 저장했습니다.",
                                "stream": STREAMER.status()})
        elif u.path == "/api/oauth/start":
            self._body_json()
            url = oauth_auth_url()
            if not url:
                self._json({"ok": False,
                            "message": "먼저 OAuth 클라이언트 ID와 시크릿을 저장해 주세요. "
                                       "안 되면 스트림 키 직접 입력을 쓰세요.",
                            "stream": STREAMER.status()})
            else:
                self._json({"ok": True, "auth_url": url,
                            "stream": STREAMER.status()})
        elif u.path == "/api/oauth/fetch":
            self._body_json()
            ok, msg = oauth_fetch_stream_key()
            self._json({"ok": ok, "message": msg,
                        "stream": STREAMER.status()})
        elif u.path == "/api/oauth/disconnect":
            self._body_json()
            try:
                OAUTH_TOKEN_FILE.unlink()
            except OSError:
                pass
            self._json({"ok": True, "message": "구글 로그인을 해제했습니다.",
                        "stream": STREAMER.status()})
        elif u.path == "/api/settings":
            d = self._body_json()
            allowed = {k: d[k] for k in DEFAULT_SETTINGS if k in d}
            merged = {**load_settings(), **allowed}
            problem = validate_ports(merged)
            if problem:
                self._json({"ok": False, "message": problem, **load_settings()})
                return
            self._json({"ok": True, **save_settings(allowed)})
        elif u.path == "/api/monitor/select":
            d = self._body_json()
            ch = d.get("channel", 1)
            if ch not in RECORDERS:
                self._json({"ok": False, "message": "채널은 1 또는 2입니다.",
                            "monitor": MONITOR.status()})
                return
            save_settings({"monitor_channel": ch})
            OUTPUTTER.stop("monitor")
            ok, msg = MONITOR.start(
                ch, load_settings().get("port_monitor_out", ""))
            self._json({"ok": ok, "message": msg,
                        "monitor": MONITOR.status()})
        elif u.path == "/api/output/start":
            d = self._body_json()
            settings = load_settings()
            kind = d.get("kind", "play")
            if kind == "monitor":
                # 녹화 중이면 모니터 출력이 이미 나가고 있다 (같은 포트 중복 방지)
                mon = MONITOR.status()
                if mon["running"]:
                    self._json({"ok": True, "message":
                                f"채널 {mon['channel']} 녹화 신호가 모니터 출력 "
                                f"({mon['device']})으로 나가고 있습니다. "
                                "채널 전환은 녹화 탭에서 하세요."})
                    return
            if kind == "play":
                device = settings["port_play_out"]
                source = "play"
            else:
                device = settings["port_monitor_out"]
                source = settings["monitor_source"]
            ok, msg = OUTPUTTER.start(
                kind, device, source, d.get("path", ""),
                float(d.get("t") or 0), settings["port_record_in"])
            self._json({"ok": ok, "message": msg})
        elif u.path == "/api/output/stop":
            d = self._body_json()
            if d.get("kind", "play") == "monitor":
                MONITOR.stop()
            ok, msg = OUTPUTTER.stop(d.get("kind", "play"))
            self._json({"ok": ok, "message": msg})
        elif u.path == "/api/hyperdeck/connect":
            d = self._body_json()
            deck = d.get("deck", 1)
            ip = (d.get("ip") or "").strip()
            if deck not in (1, 2) or not ip:
                self._json({"ok": False, "message": "하이퍼덱 번호와 IP를 넣어 주세요.",
                            **HYPERDECKS.status()})
                return
            save_settings({f"hyperdeck{deck}_ip": ip})
            ok, msg = HYPERDECKS.connect(deck, ip)
            self._json({"ok": ok, "message": msg, **HYPERDECKS.status()})
        elif u.path == "/api/hyperdeck/disconnect":
            d = self._body_json()
            ok, msg = HYPERDECKS.disconnect(d.get("deck", 1))
            self._json({"ok": ok, "message": msg, **HYPERDECKS.status()})
        elif u.path == "/api/hyperdeck/command":
            d = self._body_json()
            ok, msg = HYPERDECKS.command(d.get("deck", 1),
                                         d.get("action", ""))
            self._json({"ok": ok, "message": msg, **HYPERDECKS.status()})
        elif u.path == "/api/hyperdeck/upload":
            d = self._body_json()
            ok, msg, job = HYPERDECKS.start_upload(
                d.get("deck", 1), d.get("path", ""))
            self._json({"ok": ok, "message": msg, "job": job,
                        **HYPERDECKS.status()})
        elif u.path == "/api/hyperdeck/download":
            d = self._body_json()
            folder = (d.get("folder") or "").strip()
            if folder:
                save_settings({"hyperdeck_download_folder": folder})
            ok, msg, job = HYPERDECKS.start_download(
                d.get("deck", 1), d.get("name", ""), folder)
            self._json({"ok": ok, "message": msg, "job": job,
                        **HYPERDECKS.status()})
        elif u.path == "/api/upload/retry":
            self._body_json()
            self._json({"ok": True, "retried": UPLOADER.retry_failed()})
        elif u.path == "/api/playlist/save":
            d = self._body_json()
            name = re.sub(r'[\\/:*?"<>|]', "_", (d.get("name") or "").strip())
            if not name:
                self._json({"ok": False, "message": "이름을 넣어 주세요."})
                return
            PLAYLIST_DIR.mkdir(parents=True, exist_ok=True)
            (PLAYLIST_DIR / (name + ".json")).write_text(
                json.dumps({"name": name, "paths": d.get("paths", [])},
                           ensure_ascii=False, indent=2), encoding="utf-8")
            self._json({"ok": True, "message": f"'{name}' 플레이리스트를 저장했습니다."})
        elif u.path == "/api/upload":
            q = urllib.parse.parse_qs(u.query)
            name = Path(q.get("name", ["upload.mp4"])[0]).name
            UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
            dest = UPLOAD_DIR / name
            n = int(self.headers.get("Content-Length") or 0)
            with open(dest, "wb") as f:
                remaining = n
                while remaining > 0:
                    chunk = self.rfile.read(min(1 << 20, remaining))
                    if not chunk:
                        break
                    f.write(chunk)
                    remaining -= len(chunk)
            info = probe(dest)
            self._json({"ok": bool(info), "info": info})
        else:
            self._json({"error": "not found"}, 404)


def main():
    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    url = f"http://127.0.0.1:{PORT}/"
    print(f"플레이리스트 플레이어: {url}")
    print(f"ffmpeg: {FFMPEG}")
    if "--no-browser" not in sys.argv:
        try:
            import webbrowser
            webbrowser.open(url)
        except Exception:
            pass
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass



# --- 플레이리스트 저장/불러오기, 드라이브 업로드 (rclone) ---
import queue as _queue

PLAYLIST_DIR = BASE / "playlists"
SETTINGS_FILE = BASE / "settings.json"
DEFAULT_SETTINGS = {
    "drive_enabled": False,
    "rclone_remote": "gdrive:",   # rclone config로 사용자가 자기 계정 연결
    "drive_folder": "SDI녹화",
    # 덱링크 포트 배정 (Duo 2 기준 4포트: 녹화 입력 2 + 재생 출력 + 모니터 출력)
    "port_record_in": "",     # 녹화 입력 1 (채널 1)
    "port_record_in2": "",    # 녹화 입력 2 (채널 2)
    "port_play_out": "",      # 재생 출력 1
    "port_monitor_out": "",   # 모니터 출력 1
    "monitor_source": "play",  # play=재생 화면, record=녹화 입력
    "monitor_channel": 1,     # 모니터 출력으로 내보낼 녹화 채널 (1/2 전환)
    "resolution": "hd",       # sd / hd / 4k
    "gpu": "auto",            # auto / nvenc / qsv / videotoolbox / cpu
    # 채널별 입력 소스 (OBS식 소스 선택: decklink/ndi/url/test)
    "source1_kind": "decklink", "source1_ndi": "", "source1_url": "",
    "source2_kind": "decklink", "source2_ndi": "", "source2_url": "",
    "stream_channel": 1,      # 유튜브 송출 채널 (스트림 키는 여기 저장 안 함)
    "stream_bitrate": 6000,   # 송출 비트레이트 kbps
    "stream_record_together": False,  # 송출 시작 때 녹화도 같이 시작
    "storage_device": "",     # 선택한 저장 장치 (내장/외장 하드/외장 SSD)
    "hyperdeck1_ip": "192.168.100.11",  # 하이퍼덱 1 IP (같은 대역, 끝자리만 다르게)
    "hyperdeck2_ip": "192.168.100.12",  # 하이퍼덱 2 IP
    "hyperdeck_download_folder": "",     # 하이퍼덱에서 가져온 파일 저장 폴더
}


def load_settings():
    try:
        s = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
        return {**DEFAULT_SETTINGS, **s}
    except Exception:
        return dict(DEFAULT_SETTINGS)


def save_settings(s):
    merged = {**load_settings(), **s}
    SETTINGS_FILE.write_text(json.dumps(merged, ensure_ascii=False, indent=2),
                             encoding="utf-8")
    return merged


class Uploader:
    """녹화 파일을 구글 드라이브로 올린다. 인증은 rclone 설정(사용자 계정)에 맡긴다."""

    def __init__(self):
        self.jobs = []          # {file,state,error,attempts}
        self.lock = threading.Lock()
        self.q = _queue.Queue()
        threading.Thread(target=self._worker, daemon=True).start()

    def enqueue(self, path):
        job = {"file": str(path), "name": Path(path).name,
               "state": "대기", "error": "", "attempts": 0}
        with self.lock:
            self.jobs.append(job)
        self.q.put(job)
        return job

    def retry_failed(self):
        n = 0
        with self.lock:
            failed = [j for j in self.jobs if j["state"] == "실패"]
        for j in failed:
            j["state"] = "대기"; j["error"] = ""
            self.q.put(j); n += 1
        return n

    def status(self):
        with self.lock:
            return [dict(j) for j in self.jobs[-20:]]

    def _worker(self):
        while True:
            job = self.q.get()
            settings = load_settings()
            dest = settings["rclone_remote"].rstrip("/") + "/" + settings["drive_folder"].strip("/")
            job["state"] = "업로드 중"
            ok, err = False, ""
            for attempt in range(1, 4):
                job["attempts"] = attempt
                ok, err = self._upload_once(job["file"], dest)
                if ok:
                    break
                time.sleep(2 * attempt)
            job["state"] = "완료" if ok else "실패"
            job["error"] = "" if ok else err

    def _upload_once(self, path, dest):
        rclone = shutil.which("rclone") or (
            str(BASE / ("rclone.exe" if os.name == "nt" else "rclone"))
            if (BASE / ("rclone.exe" if os.name == "nt" else "rclone")).exists() else None)
        if rclone:
            try:
                r = subprocess.run([rclone, "copy", path, dest, "--progress=false"],
                                   capture_output=True, text=True, timeout=3600)
                if r.returncode == 0:
                    return True, ""
                return False, (r.stderr or r.stdout).strip().splitlines()[-1:] and \
                    (r.stderr or r.stdout).strip().splitlines()[-1] or "rclone 오류"
            except Exception as e:
                return False, str(e)
        # rclone이 없을 때: 목적지가 로컬 경로면 복사로 동작(시험·백업용),
        # 드라이브 원격(gdrive: 등)이면 설치 안내를 오류로 남긴다.
        if ":" not in dest.split("/")[0] or os.name == "nt" and len(dest) > 2 and dest[1] == ":":
            try:
                Path(dest).mkdir(parents=True, exist_ok=True)
                shutil.copy2(path, Path(dest) / Path(path).name)
                return True, ""
            except Exception as e:
                return False, str(e)
        return False, "rclone이 설치되어 있지 않습니다. rclone 설치 후 'rclone config'로 구글 드라이브를 연결하세요."



class Outputter:
    """덱링크 출력(재생 출력/모니터 출력). ffmpeg decklink 출력 장치 사용."""

    def __init__(self):
        self.procs = {}   # kind -> {proc, device, source}
        self.lock = threading.Lock()

    def _cmd(self, device, source_kind, path, start, record_device):
        if source_kind == "record":
            src = ["-f", "decklink", "-i", record_device]
        else:
            src = []
            if start > 0:
                src += ["-ss", f"{start:.3f}"]
            src += ["-i", str(path)]
        if device == "__test__":
            # 하드웨어 없이 출력 경로를 확인하는 널 출력
            return [FFMPEG, "-hide_banner", "-loglevel", "error", "-re",
                    *src, "-f", "null", "-"]
        return [FFMPEG, "-hide_banner", "-loglevel", "error", *src,
                "-c:v", "rawvideo", "-pix_fmt", "uyvy422",
                "-c:a", "pcm_s16le", "-ar", "48000", "-ac", "2",
                "-f", "decklink", device]

    def start(self, kind, device, source_kind, path="", start=0.0, record_device=""):
        with self.lock:
            if not device:
                return False, "출력 포트가 선택되지 않았습니다."
            if source_kind == "play" and (not path or not Path(path).exists()):
                return False, "출력할 재생 파일이 없습니다. 먼저 파일을 재생하세요."
            if source_kind == "record" and not record_device:
                return False, "녹화 입력 포트가 선택되지 않았습니다."
            self._stop_locked(kind)
            cmd = self._cmd(device, source_kind, path, start, record_device)
            try:
                proc = subprocess.Popen(cmd, stdin=subprocess.PIPE,
                                        stdout=subprocess.DEVNULL,
                                        stderr=subprocess.PIPE, text=True)
            except Exception as e:
                return False, f"ffmpeg 실행 실패: {e}"
            self.procs[kind] = {"proc": proc, "device": device,
                                "source": source_kind, "error": ""}
            threading.Thread(target=self._watch, args=(kind, proc), daemon=True).start()
            time.sleep(0.8)
            if proc.poll() is not None:
                err = self.procs.get(kind, {}).get("error", "")
                return False, "출력 시작 실패: " + (err.splitlines()[-1] if err else "장치를 확인하세요.")
            return True, f"{kind} 출력 시작: {device}"

    def _watch(self, kind, proc):
        tail = []
        try:
            for line in proc.stderr:
                tail.append(line.rstrip()); tail = tail[-10:]
        except Exception:
            pass
        with self.lock:
            if kind in self.procs and tail:
                self.procs[kind]["error"] = "\n".join(tail)

    def _stop_locked(self, kind):
        info = self.procs.pop(kind, None)
        if info and info["proc"].poll() is None:
            try:
                info["proc"].stdin.write("q"); info["proc"].stdin.flush()
                info["proc"].wait(timeout=5)
            except Exception:
                info["proc"].kill()

    def stop(self, kind):
        with self.lock:
            self._stop_locked(kind)
        return True, f"{kind} 출력을 멈췄습니다."

    def status(self):
        with self.lock:
            return {k: {"running": v["proc"].poll() is None,
                        "device": v["device"], "source": v["source"],
                        "error": v["error"]}
                    for k, v in self.procs.items()}


OUTPUTTER = Outputter()


def validate_ports(settings):
    """포트 중복 배정 검사. 빈 값(미사용)은 허용."""
    used = {}
    labels = {"port_record_in": "녹화 입력 1", "port_record_in2": "녹화 입력 2",
              "port_play_out": "재생 출력", "port_monitor_out": "모니터 출력"}
    for key, label in labels.items():
        dev = (settings.get(key) or "").strip()
        if not dev or dev == "__test__":
            continue
        if dev in used:
            return f"{used[dev]}와 {label}에 같은 포트가 배정됐습니다: {dev}"
        used[dev] = label
    return ""



# --- 하이퍼덱 원격 제어 (TCP 9993 텍스트 프로토콜) + FTP 파일 전송 ---
HYPERDECK_CONTROL_PORT = 9993
# FTP 포트는 기본 21. 시험(모의 장비)에서는 환경변수로 바꿀 수 있다.
HYPERDECK_FTP_PORT = int(os.environ.get("PLAYRECODER_HYPERDECK_FTP_PORT", "21"))
HYPERDECK_TMP_DIR = BASE / "hyperdeck_tmp"


def parse_hyperdeck_host(value):
    """'192.168.100.11' 또는 '192.168.100.11:9993' -> (호스트, 제어 포트)."""
    text = (value or "").strip()
    if not text:
        return "", HYPERDECK_CONTROL_PORT
    if ":" in text:
        host, _, port = text.rpartition(":")
        if host and port.isdigit():
            return host.strip(), int(port)
    return text, HYPERDECK_CONTROL_PORT


def _parse_protocol_block(lines):
    """하이퍼덱 응답 블록을 (코드, 제목, {키: 값}, 원문 줄들)로 나눈다."""
    if not lines:
        return 0, "", {}, []
    m = re.match(r"(\d{3})\s*(.*)", lines[0])
    code = int(m.group(1)) if m else 0
    title = (m.group(2) if m else lines[0]).rstrip(":").strip()
    fields = {}
    for line in lines[1:]:
        if ":" in line:
            k, _, v = line.partition(":")
            fields[k.strip().lower()] = v.strip()
    return code, title, fields, lines


class HyperDeck:
    """하이퍼덱 1대. TCP 9993으로 연결해 상태 조회와 녹화/재생/정지를 보낸다."""

    def __init__(self, index):
        self.index = index
        self.lock = threading.RLock()
        self.sock = None
        self.rfile = None
        self.host = ""
        self.port = HYPERDECK_CONTROL_PORT
        self.ip_text = ""
        self.model = ""
        self.connected = False
        self.error = ""
        self.state = "연결 안 됨"     # 녹화 중 / 재생 중 / 정지 / 연결 안 됨
        self.raw_status = ""
        self.timecode = ""
        self.remaining = None         # 남은 녹화 시간(초)
        self.slot_status = ""
        self.volume = ""
        self.video_format = ""
        self.clip_name = ""

    # -- 연결 ------------------------------------------------------------
    def _close_locked(self):
        for obj in (self.rfile, self.sock):
            try:
                if obj:
                    obj.close()
            except Exception:
                pass
        self.sock = self.rfile = None
        self.connected = False

    def connect(self, ip_text):
        host, port = parse_hyperdeck_host(ip_text)
        if not host:
            return False, "IP 주소를 넣어 주세요. 예: 192.168.100.11"
        with self.lock:
            self._close_locked()
            self.host, self.port, self.ip_text = host, port, ip_text.strip()
            try:
                self.sock = socket.create_connection((host, port), timeout=4)
                self.sock.settimeout(4)
                self.rfile = self.sock.makefile("r", encoding="utf-8",
                                                errors="replace", newline="\n")
                # 접속하면 500 connection info 블록이 먼저 온다
                code, _t, fields, _l = _parse_protocol_block(self._read_block_locked())
                self.model = fields.get("model", "")
                self.connected = True
                self.error = ""
                self._refresh_locked()
                return True, (f"하이퍼덱 {self.index} 연결됨: {host}"
                              + (f" ({self.model})" if self.model else ""))
            except Exception as e:
                self._close_locked()
                self.state = "연결 안 됨"
                self.error = (f"연결 실패: {e}. 랜선·허브 연결과 IP 대역"
                              "(PC와 같은 192.168.100.x, 끝자리만 다르게)을 확인하세요.")
                return False, self.error

    def disconnect(self):
        with self.lock:
            self._close_locked()
            self.state = "연결 안 됨"
            self.error = ""
        return True, f"하이퍼덱 {self.index} 연결을 끊었습니다."

    # -- 프로토콜 ----------------------------------------------------------
    def _read_block_locked(self):
        """빈 줄로 끝나는 응답 블록 한 개를 읽는다."""
        lines = []
        while True:
            line = self.rfile.readline()
            if not line:
                raise ConnectionError("하이퍼덱 연결이 끊겼습니다.")
            line = line.rstrip("\r\n")
            if line == "":
                if lines:
                    return lines
                continue
            lines.append(line)

    def _command_locked(self, command):
        """명령을 보내고 응답 블록을 받는다. 비동기 알림(5xx)은 건너뛴다."""
        if not self.connected or not self.sock:
            raise ConnectionError("하이퍼덱이 연결되어 있지 않습니다. 먼저 연결하세요.")
        self.sock.sendall((command + "\n").encode("utf-8"))
        for _ in range(20):
            code, title, fields, lines = _parse_protocol_block(
                self._read_block_locked())
            if 500 <= code < 600:
                continue  # transport/slot 변경 알림 등
            return code, title, fields, lines
        raise ConnectionError("하이퍼덱 응답을 받지 못했습니다.")

    def command(self, action):
        cmds = {"record": "record", "play": "play", "stop": "stop"}
        labels = {"record": "녹화", "play": "재생", "stop": "정지"}
        if action not in cmds:
            return False, "조작은 녹화/재생/정지 중 하나입니다."
        with self.lock:
            try:
                code, _t, _f, _l = self._command_locked(cmds[action])
                if code >= 400:
                    return False, f"하이퍼덱이 {labels[action]} 명령을 거부했습니다. (응답 {code})"
                time.sleep(0.2)
                self._refresh_locked()
                return True, f"하이퍼덱 {self.index} {labels[action]}"
            except Exception as e:
                self._close_locked()
                self.state = "연결 안 됨"
                self.error = str(e)
                return False, f"{labels[action]} 실패: {e}"

    def _refresh_locked(self):
        """transport info + slot info로 상태·타임코드·남은 시간을 갱신한다."""
        code, _t, f, _l = self._command_locked("transport info")
        if code < 400:
            raw = (f.get("status") or "").lower()
            self.raw_status = raw
            self.state = {"record": "녹화 중", "play": "재생 중",
                          "stopped": "정지", "preview": "정지",
                          "shuttle": "재생 중", "jog": "정지"}.get(raw, raw or "정지")
            self.timecode = (f.get("display timecode") or f.get("timecode")
                             or self.timecode)
            self.clip_name = f.get("clip name", self.clip_name)
        try:
            code, _t, f, _l = self._command_locked("slot info")
            if code < 400:
                self.slot_status = f.get("status", self.slot_status)
                self.volume = f.get("volume name", self.volume)
                self.video_format = f.get("video format", self.video_format)
                rec = f.get("recording time")
                if rec is not None and str(rec).strip().isdigit():
                    self.remaining = int(rec)
        except Exception:
            pass  # 슬롯 조회가 안 돼도 transport 상태는 유지

    def status(self, refresh=True):
        with self.lock:
            if self.connected and refresh:
                try:
                    self._refresh_locked()
                    self.error = ""
                except Exception as e:
                    self._close_locked()
                    self.state = "연결 안 됨"
                    self.error = f"연결이 끊겼습니다: {e}"
            return {
                "index": self.index, "ip": self.ip_text,
                "connected": self.connected, "model": self.model,
                "state": self.state, "raw_status": self.raw_status,
                "timecode": self.timecode, "remaining": self.remaining,
                "slot_status": self.slot_status, "volume": self.volume,
                "video_format": self.video_format,
                "clip_name": self.clip_name, "error": self.error,
            }


class HyperDeckManager:
    """하이퍼덱 2대 + 파일 전송 작업(변환 후 FTP 업로드 / FTP 다운로드)."""

    def __init__(self):
        self.decks = {1: HyperDeck(1), 2: HyperDeck(2)}
        self.jobs = []
        self.jobs_lock = threading.Lock()
        self._job_seq = 0

    def _deck(self, index):
        try:
            return self.decks.get(int(index))
        except (TypeError, ValueError):
            return None

    def status(self):
        with self.jobs_lock:
            jobs = [dict(j) for j in self.jobs[-10:]]
        return {"decks": {str(i): d.status() for i, d in self.decks.items()},
                "hyperdeck_jobs": jobs}

    def connect(self, index, ip):
        deck = self._deck(index)
        return deck.connect(ip) if deck else (False, "하이퍼덱은 1 또는 2입니다.")

    def disconnect(self, index):
        deck = self._deck(index)
        return deck.disconnect() if deck else (False, "하이퍼덱은 1 또는 2입니다.")

    def command(self, index, action):
        deck = self._deck(index)
        return deck.command(action) if deck else (False, "하이퍼덱은 1 또는 2입니다.")

    # -- FTP ---------------------------------------------------------------
    def _ftp(self, deck):
        host = deck.host
        if not host:
            settings = load_settings()
            host, _p = parse_hyperdeck_host(
                settings.get(f"hyperdeck{deck.index}_ip", ""))
        if not host:
            raise ConnectionError("하이퍼덱 IP가 없습니다. 먼저 IP를 넣고 연결하세요.")
        ftp = ftplib.FTP()
        ftp.connect(host, HYPERDECK_FTP_PORT, timeout=10)
        ftp.login()  # 익명 로그인 (아이디·비밀번호 없음)
        ftp.set_pasv(True)
        return ftp

    def list_files(self, index):
        deck = self._deck(index)
        if deck is None:
            return False, "하이퍼덱은 1 또는 2입니다.", []
        try:
            ftp = self._ftp(deck)
            try:
                files = []
                try:
                    for name, facts in ftp.mlsd():
                        if name in (".", ".."):
                            continue
                        if facts.get("type") == "dir":
                            continue
                        files.append({"name": name,
                                      "size": int(facts.get("size") or 0)})
                except Exception:
                    for name in ftp.nlst():
                        base = Path(name).name
                        if base in (".", ".."):
                            continue
                        size = 0
                        try:
                            size = ftp.size(name) or 0
                        except Exception:
                            pass
                        files.append({"name": base, "size": size})
                files.sort(key=lambda x: x["name"])
                return True, f"하이퍼덱 {index} 파일 {len(files)}개", files
            finally:
                try:
                    ftp.quit()
                except Exception:
                    ftp.close()
        except Exception as e:
            return False, f"파일 목록 조회 실패: {e}", []

    # -- 전송 작업 -----------------------------------------------------------
    def _new_job(self, deck_index, direction, name):
        with self.jobs_lock:
            self._job_seq += 1
            job = {"id": self._job_seq, "deck": deck_index,
                   "direction": direction, "name": name,
                   "phase": "준비 중", "progress": 0,
                   "state": "진행 중", "error": "", "result": ""}
            self.jobs.append(job)
            self.jobs = self.jobs[-20:]
            return job

    def _update_job(self, job, **kw):
        with self.jobs_lock:
            job.update(kw)

    def start_upload(self, index, path):
        deck = self._deck(index)
        if deck is None:
            return False, "하이퍼덱은 1 또는 2입니다.", None
        src = Path(path or "").expanduser()
        if not src.is_file():
            return False, "전송할 파일을 찾을 수 없습니다. 파일을 고르거나 PC 경로를 넣어 주세요.", None
        job = self._new_job(deck.index, "upload", src.name)
        threading.Thread(target=self._upload_worker, args=(deck, src, job),
                         daemon=True).start()
        return True, f"{src.name} 변환 후 하이퍼덱 {index}로 전송합니다.", dict(job)

    def _convert_h264(self, src, job):
        """하이퍼덱에서 재생되게 H.264 MP4로 변환한다. 진행률을 작업에 반영."""
        HYPERDECK_TMP_DIR.mkdir(parents=True, exist_ok=True)
        dest = HYPERDECK_TMP_DIR / (src.stem + ".mp4")
        info = probe(src) or {}
        duration = float(info.get("duration") or 0)
        enc_args, _choice = h264_encoder_args(
            load_settings().get("gpu", "auto"), "25M", realtime=False)
        cmd = [FFMPEG, "-hide_banner", "-loglevel", "error", "-y",
               "-i", str(src),
               "-vf", "scale='min(1920,iw)':'min(1080,ih)':"
                      "force_original_aspect_ratio=decrease,"
                      "pad=ceil(iw/2)*2:ceil(ih/2)*2,fps=30000/1001",
               *enc_args, "-profile:v", "high",
               "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2",
               "-movflags", "+faststart",
               "-progress", "pipe:1", "-nostats", str(dest)]
        self._update_job(job, phase="H.264 변환 중", progress=0)
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True)
        tail = []
        def _drain_err():
            for line in proc.stderr:
                tail.append(line.rstrip())
        threading.Thread(target=_drain_err, daemon=True).start()
        for line in proc.stdout:
            m = re.match(r"out_time_ms=(\d+)", line.strip())
            if m and duration > 0:
                pct = min(99, int(int(m.group(1)) / 1_000_000 / duration * 100))
                self._update_job(job, progress=pct)
        proc.wait()
        if proc.returncode != 0 or not dest.exists():
            raise RuntimeError("H.264 변환 실패: "
                               + (tail[-1] if tail else "ffmpeg 오류"))
        return dest

    def _upload_worker(self, deck, src, job):
        try:
            converted = self._convert_h264(src, job)
            total = converted.stat().st_size
            sent = [0]
            self._update_job(job, phase="하이퍼덱으로 전송 중", progress=0,
                             name=converted.name)
            ftp = self._ftp(deck)
            try:
                def _cb(chunk):
                    sent[0] += len(chunk)
                    if total:
                        self._update_job(
                            job, progress=min(99, int(sent[0] / total * 100)))
                with open(converted, "rb") as f:
                    ftp.storbinary(f"STOR {converted.name}", f,
                                   blocksize=262144, callback=_cb)
            finally:
                try:
                    ftp.quit()
                except Exception:
                    ftp.close()
            self._update_job(job, phase="전송 완료", progress=100,
                             state="완료", result=converted.name)
        except Exception as e:
            self._update_job(job, phase="실패", state="실패", error=str(e))

    def start_download(self, index, name, folder=""):
        deck = self._deck(index)
        if deck is None:
            return False, "하이퍼덱은 1 또는 2입니다.", None
        base = Path(name or "").name
        if not base:
            return False, "가져올 파일을 고르세요.", None
        dest_dir = Path(folder or "").expanduser() if folder else BASE / "recordings"
        if not dest_dir.is_absolute():
            dest_dir = BASE / dest_dir
        job = self._new_job(deck.index, "download", base)
        threading.Thread(target=self._download_worker,
                         args=(deck, base, dest_dir, job), daemon=True).start()
        return True, f"하이퍼덱 {index}에서 {base} 가져옵니다.", dict(job)

    def _download_worker(self, deck, name, dest_dir, job):
        try:
            dest_dir.mkdir(parents=True, exist_ok=True)
            dest = dest_dir / name
            self._update_job(job, phase="하이퍼덱에서 가져오는 중", progress=0)
            ftp = self._ftp(deck)
            try:
                total = 0
                try:
                    total = ftp.size(name) or 0
                except Exception:
                    pass
                got = [0]
                with open(dest, "wb") as f:
                    def _cb(chunk):
                        f.write(chunk)
                        got[0] += len(chunk)
                        if total:
                            self._update_job(
                                job, progress=min(99, int(got[0] / total * 100)))
                    ftp.retrbinary(f"RETR {name}", _cb, blocksize=262144)
            finally:
                try:
                    ftp.quit()
                except Exception:
                    ftp.close()
            self._update_job(job, phase="가져오기 완료", progress=100,
                             state="완료", result=str(dest))
        except Exception as e:
            self._update_job(job, phase="실패", state="실패", error=str(e))


HYPERDECKS = HyperDeckManager()



UPLOADER = Uploader()


if __name__ == "__main__":
    main()
