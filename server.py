#!/usr/bin/env python3
"""플레이리스트 플레이어 + 덱링크 녹화 서버.

Python 표준 라이브러리만 사용한다. 재생/녹화는 ffmpeg가 담당한다.
- 재생: XDCAM HD422(MXF MPEG-2 4:2:2) 등을 ffmpeg으로 실시간 변환해
  조각난 MP4(fMP4)로 브라우저 <video>에 흘려보낸다. 시간 이동은
  시작 지점을 바꿔 스트림을 다시 여는 방식이다.
- 녹화: ffmpeg decklink 입력 장치로 SDI를 받아 H.264 MP4 또는
  XDCAM HD422 MXF로 저장한다. 덱링크가 없으면 안내만 하고 죽지 않는다.
"""
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

BASE = Path(__file__).resolve().parent
STATIC = BASE / "static"
UPLOAD_DIR = BASE / "uploads"
VIDEO_EXTS = {".mxf", ".mp4", ".mov", ".mkv", ".ts", ".m2ts", ".avi", ".wmv", ".mpg", ".mpeg"}
PORT = int(os.environ.get("PLAYLIST_PORT", "8090"))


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



RESOLUTIONS = {"sd": (720, 480), "hd": (1920, 1080), "4k": (3840, 2160)}
GPU_ENCODERS = {"nvenc": "h264_nvenc", "qsv": "h264_qsv",
                "videotoolbox": "h264_videotoolbox"}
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
    found = {}
    for k, v in GPU_ENCODERS.items():
        if v not in text:
            found[k] = False
            continue
        # 목록에 있어도 실제 GPU가 없으면 실패하므로 짧게 시험 인코딩
        try:
            r = subprocess.run(
                [FFMPEG, "-hide_banner", "-loglevel", "error", "-f", "lavfi",
                 "-i", "testsrc2=size=640x360:rate=30", "-t", "0.2",
                 "-c:v", v, "-pix_fmt", "yuv420p", "-f", "null", "-"],
                capture_output=True, text=True, timeout=25)
            found[k] = r.returncode == 0
        except Exception:
            found[k] = False
    # 플랫폼 기본값: 맥은 VideoToolbox, 그 외 NVENC > QuickSync 순
    order = (["videotoolbox", "nvenc", "qsv"] if sys.platform == "darwin"
             else ["nvenc", "qsv", "videotoolbox"])
    auto = next((k for k in order if found.get(k)), "cpu")
    _gpu_cache = {"available": found, "auto": auto}
    return _gpu_cache


def h264_encoder_args(gpu, bitrate="25M", realtime=False):
    """선택한 GPU 가속으로 H.264 인코더 인자를 만든다. 없으면 CPU 폴백."""
    info = detect_gpu()
    if gpu == "cpu":
        choice = "cpu"
    else:
        choice = gpu if gpu in GPU_ENCODERS else info["auto"]
    if choice in GPU_ENCODERS and info["available"].get(choice):
        enc = GPU_ENCODERS[choice]
        if choice == "nvenc":
            args = ["-c:v", enc, "-preset", "p4", "-rc", "cbr"]
        elif choice == "qsv":
            args = ["-c:v", enc, "-preset", "veryfast"]
        else:
            args = ["-c:v", enc, "-realtime", "1" if realtime else "0"]
        return args + ["-b:v", bitrate, "-maxrate", bitrate,
                       "-bufsize", bitrate, "-pix_fmt", "yuv420p"], choice
    preset = "ultrafast" if realtime else "veryfast"
    return (["-c:v", "libx264", "-preset", preset, "-b:v", bitrate,
             "-maxrate", bitrate, "-bufsize", bitrate,
             "-pix_fmt", "yuv420p"], "cpu")


class Recorder:
    def __init__(self):
        self.proc = None
        self.started = 0.0
        self.outfile = ""
        self.codec = ""
        self.error = ""
        self.lock = threading.Lock()

    def status(self):
        with self.lock:
            running = self.proc is not None and self.proc.poll() is None
            return {
                "recording": running,
                "elapsed": (time.time() - self.started) if running else 0,
                "outfile": self.outfile,
                "codec": self.codec,
                "error": self.error,
            }

    def start(self, device, codec, folder, name, resolution="hd", gpu="auto"):
        with self.lock:
            if self.proc is not None and self.proc.poll() is None:
                return False, "이미 녹화 중입니다."
            folder_p = Path(folder).expanduser()
            try:
                folder_p.mkdir(parents=True, exist_ok=True)
            except Exception as e:
                return False, f"저장 폴더를 만들 수 없습니다: {e}"
            stamp = time.strftime("%Y%m%d_%H%M%S")
            base = re.sub(r'[\\/:*?"<>|]', "_", (name or "").strip()) or f"REC_{stamp}"
            ext = ".mxf" if codec == "xdcam" else ".mp4"
            outfile = folder_p / (base + ext)
            n = 1
            while outfile.exists():
                outfile = folder_p / f"{base}_{n}{ext}"
                n += 1

            if device == "__test__":
                # 덱링크 없이 코덱 경로를 확인하는 테스트 신호
                w, h = RESOLUTIONS.get(resolution, RESOLUTIONS["hd"])
                src = ["-f", "lavfi", "-i",
                       f"testsrc2=size={w}x{h}:rate=30000/1001,format=yuv422p",
                       "-f", "lavfi", "-i", "sine=frequency=1000:sample_rate=48000",
                       "-shortest"]
                # lavfi 두 입력은 -shortest로 끝나지 않으므로 정지 명령으로 끝낸다
                src = src[:-1]
            else:
                src = ["-f", "decklink", "-i", device]

            w, h = RESOLUTIONS.get(resolution, RESOLUTIONS["hd"])
            scale = ["-vf", f"scale={w}:{h}"] if device != "__test__" else []
            if codec == "xdcam":
                # XDCAM HD422는 HD 규격이라 4K 선택 시에도 1920x1080으로 저장
                scale = ["-vf", "scale=1920:1080"] if device != "__test__" else []
                enc = ["-c:v", "mpeg2video", "-pix_fmt", "yuv422p",
                       "-b:v", "50M", "-minrate", "50M", "-maxrate", "50M",
                       "-bufsize", "17825792", "-g", "15", "-bf", "2",
                       "-flags", "+ildct+ilme", "-top", "1",
                       "-c:a", "pcm_s24le", "-ar", "48000", "-ac", "2",
                       "-f", "mxf"]
            else:
                bitrate = {"sd": "8M", "hd": "25M", "4k": "80M"}.get(resolution, "25M")
                venc, used_gpu = h264_encoder_args(gpu, bitrate)
                enc = [*venc, "-g", "60",
                       "-c:a", "aac", "-b:a", "192k", "-ar", "48000",
                       "-movflags", "+faststart", "-f", "mp4"]
            cmd = [FFMPEG, "-hide_banner", "-y", *src, *scale, *enc, str(outfile)]
            try:
                self.proc = subprocess.Popen(
                    cmd, stdin=subprocess.PIPE,
                    stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
            except Exception as e:
                return False, f"ffmpeg 실행 실패: {e}"
            self.started = time.time()
            self.outfile = str(outfile)
            self.codec = codec
            self.error = ""
            threading.Thread(target=self._watch, args=(self.proc,), daemon=True).start()
            # 바로 죽었는지 짧게 확인
            time.sleep(0.8)
            if self.proc.poll() is not None:
                err = self.error.strip().splitlines()
                return False, "녹화 시작 실패: " + (err[-1] if err else "알 수 없는 오류")
            return True, str(outfile)

    def _watch(self, proc):
        tail = []
        try:
            for line in proc.stderr:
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
            return False, "녹화 중이 아닙니다.", outfile
        try:
            proc.stdin.write("q")
            proc.stdin.flush()
        except Exception:
            proc.terminate()
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill()
        return True, "녹화를 마쳤습니다.", outfile


RECORDER = Recorder()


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
        elif u.path == "/api/gpu":
            self._json(detect_gpu())
        elif u.path == "/api/record/status":
            self._json(RECORDER.status())
        elif u.path == "/api/settings":
            self._json(load_settings())
        elif u.path == "/api/output/status":
            self._json(OUTPUTTER.status())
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

    def _preview(self, q):
        device = q.get("device", ["__test__"])[0]
        if device == "__test__":
            src = ["-f", "lavfi", "-i",
                   "testsrc2=size=1280x720:rate=30000/1001",
                   "-f", "lavfi", "-i", "sine=frequency=1000:sample_rate=48000"]
        else:
            src = ["-f", "decklink", "-i", device]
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
            ok, msg = RECORDER.start(d.get("device", ""), d.get("codec", "h264"),
                                     d.get("folder", ""), d.get("name", ""),
                                     d.get("resolution", st["resolution"]),
                                     d.get("gpu", st["gpu"]))
            self._json({"ok": ok, "message": msg,
                        "outfile": RECORDER.outfile if ok else ""})
        elif u.path == "/api/record/stop":
            self._body_json()
            ok, msg, outfile = RECORDER.stop()
            info = probe(outfile) if ok and outfile and Path(outfile).exists() else None
            uploaded = False
            if ok and outfile and load_settings()["drive_enabled"]:
                UPLOADER.enqueue(outfile)
                uploaded = True
            self._json({"ok": ok, "message": msg, "outfile": outfile,
                        "info": info, "upload_queued": uploaded})
        elif u.path == "/api/settings":
            d = self._body_json()
            allowed = {k: d[k] for k in DEFAULT_SETTINGS if k in d}
            merged = {**load_settings(), **allowed}
            problem = validate_ports(merged)
            if problem:
                self._json({"ok": False, "message": problem, **load_settings()})
                return
            self._json({"ok": True, **save_settings(allowed)})
        elif u.path == "/api/output/start":
            d = self._body_json()
            settings = load_settings()
            kind = d.get("kind", "play")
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
            ok, msg = OUTPUTTER.stop(d.get("kind", "play"))
            self._json({"ok": ok, "message": msg})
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
    # 덱링크 포트 배정 (Duo 2 기준 4포트 중 3개 사용)
    "port_record_in": "",     # 녹화 입력 1
    "port_play_out": "",      # 재생 출력 1
    "port_monitor_out": "",   # 모니터 출력 1
    "monitor_source": "play",  # play=재생 화면, record=녹화 입력
    "resolution": "hd",       # sd / hd / 4k
    "gpu": "auto",            # auto / nvenc / qsv / videotoolbox / cpu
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
    labels = {"port_record_in": "녹화 입력", "port_play_out": "재생 출력",
              "port_monitor_out": "모니터 출력"}
    for key, label in labels.items():
        dev = (settings.get(key) or "").strip()
        if not dev or dev == "__test__":
            continue
        if dev in used:
            return f"{used[dev]}와 {label}에 같은 포트가 배정됐습니다: {dev}"
        used[dev] = label
    return ""


UPLOADER = Uploader()


if __name__ == "__main__":
    main()
