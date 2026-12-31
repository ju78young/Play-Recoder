"""파일 전송 — Uploader(녹화 파일 구글 드라이브 올리기·재시도 큐) · Outputter(출력 장치 목록·상태) (v2.4.2 #20: server.py 에서 분리).

UPLOADER/OUTPUTTER 싱글턴은 이 모듈에서 만들고 server.py 가 re-export 한다.
"""
from ._server_ns import S
class Uploader:
    """녹화 파일을 구글 드라이브로 올린다. 인증은 rclone 설정(사용자 계정)에 맡긴다."""

    def __init__(self):
        self.jobs = []          # {file,state,error,attempts}
        self.lock = S.threading.Lock()
        self.q = S._queue.Queue()
        S.threading.Thread(target=self._worker, daemon=True).start()

    def enqueue(self, path):
        job = {"file": str(path), "name": S.Path(path).name,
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
            settings = S.load_settings()
            dest = settings["rclone_remote"].rstrip("/") + "/" + settings["drive_folder"].strip("/")
            job["state"] = "업로드 중"
            ok, err = False, ""
            for attempt in range(1, 4):
                job["attempts"] = attempt
                ok, err = self._upload_once(job["file"], dest)
                if ok:
                    break
                S.time.sleep(2 * attempt)
            job["state"] = "완료" if ok else "실패"
            job["error"] = "" if ok else err

    def _upload_once(self, path, dest):
        rclone = S.shutil.which("rclone") or (
            str(S.APP_DATA / ("rclone.exe" if S.os.name == "nt" else "rclone"))
            if (S.APP_DATA / ("rclone.exe" if S.os.name == "nt" else "rclone")).exists() else None)
        if rclone:
            try:
                r = S._run_hidden([rclone, "copy", path, dest, "--progress=false"],
                                   capture_output=True, text=True, timeout=3600)
                if r.returncode == 0:
                    return True, ""
                return False, (r.stderr or r.stdout).strip().splitlines()[-1:] and \
                    (r.stderr or r.stdout).strip().splitlines()[-1] or "rclone 오류"
            except Exception as e:
                return False, str(e)
        # rclone이 없을 때: 목적지가 로컬 경로면 복사로 동작(시험·백업용),
        # 드라이브 원격(gdrive: 등)이면 설치 안내를 오류로 남긴다.
        if ":" not in dest.split("/")[0] or S.os.name == "nt" and len(dest) > 2 and dest[1] == ":":
            try:
                S.Path(dest).mkdir(parents=True, exist_ok=True)
                S.shutil.copy2(path, S.Path(dest) / S.Path(path).name)
                return True, ""
            except Exception as e:
                return False, str(e)
        return False, "rclone이 설치되어 있지 않습니다. rclone 설치 후 'rclone config'로 구글 드라이브를 연결하세요."


class Outputter:
    """덱링크 출력(재생 출력/모니터 출력). ffmpeg decklink 출력 장치 사용.

    v1.9.0부터 1번 포트(재생 출력)는 ProgramOut, 2번 포트(모니터 출력)는
    MonitorOut이 상시 프로세스로 맡는다. 이 클래스는 예전 방식(파일 하나를
    한 번 내보내는 출력)이 필요한 경우를 위해 남겨 둔다.
    """

    def __init__(self):
        self.procs = {}   # kind -> {proc, device, source, error}
        self.lock = S.threading.Lock()

    def _cmd(self, device, source_kind, path, start, record_device):
        if source_kind == "record":
            src = S.decklink_input_args(record_device)
        else:
            src = []
            if start > 0:
                src += ["-ss", f"{start:.3f}"]
            src += ["-i", str(path)]
        if device == "__test__":
            # 하드웨어 없이 출력 경로를 확인하는 널 출력
            return [S.FFMPEG, "-hide_banner", "-loglevel", "error", "-re",
                    *src, "-f", "null", "-"]
        return [S.FFMPEG, "-hide_banner", "-loglevel", "error", *src,
                "-vf", "setfield=tff", "-r", "30000/1001",
                "-c:v", "rawvideo", "-pix_fmt", "uyvy422",
                "-c:a", "pcm_s16le", "-ar", "48000", "-ac", "2",
                *S.decklink_output_tail(device)]

    def start(self, kind, device, source_kind, path="", start=0.0,
              record_device=""):
        """출력을 시작한다.

        예전에는 성공 확인 전에 procs[kind]에 넣어서, 실패해도 죽은 항목이
        남아 '출력 중'으로 보였다. 이제는 확인이 끝난 뒤에만 넣는다.
        """
        if not device:
            return False, "출력 포트가 선택되지 않았습니다."
        if source_kind == "play" and (not path or not S.Path(path).exists()):
            return False, "출력할 재생 파일이 없습니다. 먼저 파일을 재생하세요."
        if source_kind == "record" and not record_device:
            return False, "녹화 입력 포트가 선택되지 않았습니다."
        self.stop(kind)
        cmd = self._cmd(device, source_kind, path, start, record_device)
        try:
            proc = S._popen_hidden(cmd, stdin=S.subprocess.PIPE,
                                    stdout=S.subprocess.DEVNULL,
                                    stderr=S.subprocess.PIPE, text=True)
        except Exception as e:
            return False, f"ffmpeg 실행 실패: {e}"
        entry = {"proc": proc, "device": device,
                 "source": source_kind, "error": ""}
        S.threading.Thread(target=self._watch, args=(entry, proc),
                         daemon=True).start()
        # lock 없이 바로 죽었는지 확인한다
        end = S.time.time() + 0.9
        while S.time.time() < end and proc.poll() is None:
            S.time.sleep(0.05)
        if proc.poll() is not None:
            reason = (entry["error"] or "").strip().splitlines()
            return False, "출력 시작 실패: " + (
                reason[-1] if reason else "장치를 확인하세요.")
        with self.lock:
            self.procs[kind] = entry
        return True, f"{kind} 출력 시작: {device}"

    def _watch(self, entry, proc):
        tail = []
        try:
            for line in proc.stderr:
                tail.append(line.rstrip())
                tail = tail[-10:]
                entry["error"] = "\n".join(tail)
        except Exception:
            pass
        if tail:
            S.log_event(f"out-{entry.get('source', '')}", "\n".join(tail[-3:]))

    def _take_locked(self, kind):
        return self.procs.pop(kind, None)

    @staticmethod
    def _end(info):
        if info is None:
            return
        proc = info.get("proc")
        if proc is None or proc.poll() is not None:
            return
        try:
            proc.stdin.write("q")
            proc.stdin.flush()
            proc.wait(timeout=5)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass

    def stop(self, kind):
        with self.lock:
            info = self._take_locked(kind)
        self._end(info)      # lock 없이 기다린다
        return True, f"{kind} 출력을 멈췄습니다."

    def status(self):
        with self.lock:
            items = list(self.procs.items())
        out = {}
        for k, v in items:
            running = v["proc"].poll() is None
            out[k] = {"running": running, "device": v["device"],
                      "source": v["source"], "error": v["error"]}
        return out


OUTPUTTER = Outputter()


UPLOADER = Uploader()
