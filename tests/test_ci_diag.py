"""CI 진단용 임시 시험: ffmpeg 8(Ubuntu)에서 ProgramOut 명령이 느려지는 원인 찾기."""
import shutil
import socket
import subprocess
import threading
import time

FFMPEG = shutil.which("ffmpeg") or "ffmpeg"
W, H = 1920, 1080
FRAME = bytes(W * H * 2)


def run_variant(name, in_opts, out_opts=(), use_audio=True, seconds=3.0):
    srv = None
    port = 0
    if use_audio:
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        srv.settimeout(5)
        port = srv.getsockname()[1]
    cmd = [FFMPEG, "-hide_banner", "-loglevel", "error", *in_opts,
           "-f", "rawvideo", "-pix_fmt", "uyvy422",
           "-s", f"{W}x{H}", "-r", "30000/1001", "-i", "pipe:0"]
    if use_audio:
        cmd += ["-f", "s16le", "-ar", "48000", "-ac", "2",
                "-i", f"tcp://127.0.0.1:{port}",
                "-map", "0:v:0", "-map", "1:a:0"]
    cmd += ["-vf", "setfield=tff", *out_opts, "-f", "null", "-"]
    p = subprocess.Popen(cmd, stdin=subprocess.PIPE,
                         stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    stop = {"v": False}
    state = {"n": 0, "err": ""}

    def audio():
        try:
            c, _ = srv.accept()
            while not stop["v"]:
                c.sendall(b"\x00" * 6404)
                time.sleep(0.033)
        except Exception as e:
            state["err"] += f" audio:{e!r}"

    def feed():
        try:
            while not stop["v"]:
                p.stdin.write(FRAME)
                state["n"] += 1
        except Exception as e:
            state["err"] += f" feed:{e!r}"

    if use_audio:
        threading.Thread(target=audio, daemon=True).start()
    threading.Thread(target=feed, daemon=True).start()
    time.sleep(seconds)
    stop["v"] = True
    poll = p.poll()
    try:
        p.kill()
    except Exception:
        pass
    err = b""
    try:
        err = p.stderr.read() or b""
    except Exception:
        pass
    if srv is not None:
        try:
            srv.close()
        except Exception:
            pass
    return f"{name}: frames={state['n']} poll={poll} err={err.decode('utf-8','replace')[-200:]!r}{state['err']}"


def test_ci_diag_ffmpeg_out_variants():
    ver = subprocess.run([FFMPEG, "-version"], capture_output=True, text=True).stdout.splitlines()[0]
    rows = [ver]
    rows.append(run_variant("A current (-filter_threads 1 -threads 1)",
                            ["-filter_threads", "1", "-threads", "1"]))
    rows.append(run_variant("B no flags", []))
    rows.append(run_variant("C only -filter_threads 1", ["-filter_threads", "1"]))
    rows.append(run_variant("D only -threads 1", ["-threads", "1"]))
    rows.append(run_variant("E no flags, no audio", [], use_audio=False))
    rows.append(run_variant("F current, no audio", ["-filter_threads", "1", "-threads", "1"], use_audio=False))
    assert False, "\n".join(rows)
