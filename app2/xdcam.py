"""소니 XDCAM FTP — 목록 · 가져오기(다운로드) · 디스크별 백업 · 보내기 (v2.4.2 #20: server.py 에서 분리).

설정값·FFMPEG·probe 등 server.py 전역은 ``S.<이름>`` 으로 호출 시점에 읽는다.
XDCAM 싱글턴은 이 모듈에서 만들고 server.py 가 re-export 한다.
"""
from ._server_ns import S
XDCAM_FTP_PORT = int(S.os.environ.get("PLAYRECODER_XDCAM_FTP_PORT", "21"))


XDCAM_MODELS = ("pdw-hd1500", "pdw-f1600")


class XdcamManager:
    """소니 XDCAM 1대: FTP 연결·클립 목록·가져오기·전체 백업·보내기."""

    def __init__(self):
        self.connected = False
        self.ip = ""
        self.model = "pdw-hd1500"
        self.user = "admin"
        self._password = ""        # 메모리에만 둔다 (설정 파일에 저장 안 함)
        self.error = ""
        self.clip_count = None
        self.jobs = []
        self.jobs_lock = S.threading.Lock()
        self._job_seq = 0

    def status(self):
        with self.jobs_lock:
            jobs = [dict(j) for j in self.jobs[-10:]]
        return {"xdcam": {"connected": self.connected, "ip": self.ip,
                          "model": self.model, "user": self.user,
                          "error": self.error,
                          "clip_count": self.clip_count},
                "xdcam_jobs": jobs}

    def _credentials(self):
        """(아이디, 비밀번호). 비밀번호를 비우면 모델명이 기본값이다."""
        return (self.user or "admin"), (self._password or self.model)

    def _apply_settings(self):
        st = S.load_settings()
        self.ip = str(st.get("xdcam_ip") or "").strip()
        model = str(st.get("xdcam_model") or "pdw-hd1500").strip().lower()
        self.model = model if model in S.XDCAM_MODELS else "pdw-hd1500"
        self.user = str(st.get("xdcam_user") or "admin").strip() or "admin"

    def _ftp(self):
        if not self.ip:
            self._apply_settings()
        host, port = S.parse_hyperdeck_host(self.ip)
        if not host:
            raise ConnectionError("XDCAM IP가 없습니다. 먼저 IP를 넣고 연결하세요.")
        if port == S.HYPERDECK_CONTROL_PORT:
            port = S.XDCAM_FTP_PORT
        ftp = S.ftplib.FTP()
        ftp.connect(host, port, timeout=10)
        user, password = self._credentials()
        ftp.login(user, password)
        ftp.set_pasv(True)
        return ftp

    @staticmethod
    def _close(ftp):
        try:
            ftp.quit()
        except Exception:
            try:
                ftp.close()
            except Exception:
                pass

    def _list_clips(self, ftp):
        """디스크 Clip 폴더의 MXF 목록 [{name, size, path}]."""
        for folder in ("Clip", "/Clip", ""):
            try:
                if folder:
                    ftp.cwd(folder)
            except Exception:
                continue
            files = []
            try:
                for name, facts in ftp.mlsd():
                    base = S.Path(name).name
                    if facts.get("type") == "dir":
                        continue
                    if S.Path(base).suffix.lower() == ".mxf":
                        files.append({"name": base,
                                      "size": int(facts.get("size") or 0),
                                      "path": f"{folder}/{base}" if folder
                                              else base})
            except Exception:
                files = []
                for name in ftp.nlst():
                    base = S.Path(name).name
                    if S.Path(base).suffix.lower() != ".mxf":
                        continue
                    size = 0
                    try:
                        size = ftp.size(name) or 0
                    except Exception:
                        pass
                    files.append({"name": base, "size": size,
                                  "path": f"{folder}/{base}" if folder
                                          else base})
            if files or folder == "":
                files.sort(key=lambda x: x["name"])
                return files
        return []

    def connect(self, ip, model="", user="", password=""):
        ip = (ip or "").strip()
        if not ip:
            return False, "XDCAM IP를 넣어 주세요."
        self.ip = ip
        model = (model or "").strip().lower()
        if model in S.XDCAM_MODELS:
            self.model = model
        self.user = (user or "").strip() or "admin"
        self._password = password or ""
        try:
            ftp = self._ftp()
            try:
                clips = self._list_clips(ftp)
            finally:
                self._close(ftp)
        except Exception as e:
            self.connected = False
            self.error = (f"XDCAM 연결 실패: {e} "
                          "(디스크가 들어 있고 정지 상태인지, IP·비밀번호를 확인하세요)")
            return False, self.error
        self.connected = True
        self.error = ""
        self.clip_count = len(clips)
        S.save_settings({"xdcam_ip": self.ip, "xdcam_model": self.model,
                       "xdcam_user": self.user})
        return True, f"XDCAM에 연결했습니다. 클립 {len(clips)}개가 있습니다."

    def disconnect(self):
        self.connected = False
        self.clip_count = None
        self.error = ""
        return True, "XDCAM 연결을 해제했습니다."

    def _ensure(self):
        if self.connected:
            return ""
        if not self.ip:
            self._apply_settings()
        ok, msg = self.connect(self.ip, self.model, self.user, self._password)
        return "" if ok else msg

    def list_files(self):
        err = self._ensure()
        if err:
            return False, err, []
        try:
            ftp = self._ftp()
            try:
                files = self._list_clips(ftp)
            finally:
                self._close(ftp)
        except Exception as e:
            self.connected = False
            self.error = f"클립 목록 조회 실패: {e}"
            return False, self.error, []
        self.clip_count = len(files)
        return True, f"XDCAM 클립 {len(files)}개", files

    # -- 전송 작업 -----------------------------------------------------------
    def _new_job(self, direction, name):
        with self.jobs_lock:
            self._job_seq += 1
            job = {"id": self._job_seq, "direction": direction, "name": name,
                   "phase": "준비 중", "progress": 0, "state": "진행 중",
                   "error": "", "result": ""}
            self.jobs.append(job)
            self.jobs = self.jobs[-20:]
            return job

    def _update_job(self, job, **kw):
        with self.jobs_lock:
            job.update(kw)

    @staticmethod
    def _dest_dir(folder, default_name):
        dest = S.Path(folder or "").expanduser() if folder else S.APP_DATA / default_name
        if not dest.is_absolute():
            dest = S.APP_DATA / dest
        return dest

    @staticmethod
    def _check_space(dest_dir, total_bytes):
        """저장 폴더 남은 용량 확인. 부족하면 거부 메시지, 충분하면 "".

        클립 총 크기 + 5GB 여유(녹화 중이면 +20GB 여유)보다 남은
        용량이 작으면 시작을 거부한다.
        """
        try:
            recording = any(r.status()["recording"]
                            for r in S.RECORDERS.values())
        except Exception:
            recording = False
        reserve = (20 if recording else 5) * 1000 ** 3
        need = int(total_bytes or 0) + reserve
        probe = S.Path(dest_dir)
        while not probe.exists() and probe.parent != probe:
            probe = probe.parent
        try:
            free = S.shutil.disk_usage(probe).free
        except OSError:
            return ""
        if free < need:
            return (f"저장 공간이 부족합니다 "
                    f"(필요 {need / 1000 ** 3:.1f} GB, "
                    f"남음 {free / 1000 ** 3:.1f} GB)")
        return ""

    def _fetch_one(self, ftp, clip, dest, on_bytes):
        """클립 하나를 임시 이름으로 받아 최종 이름으로 바꾼다."""
        tmp = dest.parent / (".part_" + dest.name)
        got = [0]
        with open(tmp, "wb") as f:
            def _cb(chunk):
                f.write(chunk)
                got[0] += len(chunk)
                on_bytes(len(chunk))
            ftp.retrbinary(f"RETR {clip['path']}", _cb, blocksize=262144)
        S.os.replace(tmp, dest)
        return got[0]

    def start_download(self, name, folder=""):
        base = S.Path(name or "").name
        if not base:
            return False, "가져올 클립을 고르세요.", None
        err = self._ensure()
        if err:
            return False, err, None
        dest_dir = self._dest_dir(folder, "recordings")
        job = self._new_job("download", base)
        S.threading.Thread(target=self._download_worker,
                         args=(base, dest_dir, job), daemon=True).start()
        return True, f"XDCAM에서 {base} 가져옵니다.", dict(job)

    def _download_worker(self, name, dest_dir, job):
        tmp = None
        try:
            dest_dir.mkdir(parents=True, exist_ok=True)
            stem, suffix = S.Path(name).stem, S.Path(name).suffix
            dest = dest_dir / name
            counter = 2
            while dest.exists():      # 기존 파일은 덮어쓰지 않는다
                dest = dest_dir / f"{stem} ({counter}){suffix}"
                counter += 1
            tmp = dest_dir / (".part_" + dest.name)
            self._update_job(job, phase="XDCAM에서 가져오는 중", progress=0,
                             name=dest.name)
            ftp = self._ftp()
            try:
                clips = {c["name"]: c for c in self._list_clips(ftp)}
                clip = clips.get(name) or {"name": name, "size": 0,
                                           "path": f"Clip/{name}"}
                total = clip["size"]
                space_err = self._check_space(dest_dir, total)
                if space_err:
                    raise OSError(space_err)
                got = [0]
                def _on(n):
                    got[0] += n
                    if total:
                        self._update_job(
                            job, progress=min(99, int(got[0] / total * 100)))
                self._fetch_one(ftp, clip, dest, _on)
            finally:
                self._close(ftp)
            self._update_job(job, phase="가져오기 완료", progress=100,
                             state="완료", result=str(dest))
        except Exception as e:
            try:
                if tmp is not None and tmp.exists():
                    tmp.unlink()
            except OSError:
                pass
            self._update_job(job, phase="실패", state="실패", error=str(e))

    def start_backup(self, folder=""):
        err = self._ensure()
        if err:
            return False, err, None
        dest_dir = self._dest_dir(folder, "xdcam_backup")
        job = self._new_job("backup", "디스크 전체 백업")
        S.threading.Thread(target=self._backup_worker,
                         args=(dest_dir, job), daemon=True).start()
        return True, f"XDCAM 디스크 전체를 {dest_dir}에 백업합니다.", dict(job)

    @staticmethod
    def _disc_key(clips):
        """디스크 식별자 — 디스크 안 클립 이름·크기 목록의 해시 (12자리).

        XDCAM FTP 는 디스크 번호를 주지 않으므로 클립 묶음으로 구분한다.
        다른 디스크에 같은 이름 클립이 있어도 각자 다른 폴더로 백업돼
        덮어쓰거나 같은 크기라고 건너뛰는 일이 없다. 같은 디스크를 다시
        백업하면 같은 폴더에 이어받는다(이미 받은 같은 크기 파일은 건너뜀).
        """
        h = S.hashlib.sha256()
        for c in sorted(clips, key=lambda x: str(x.get("name", ""))):
            h.update(f"{c.get('name', '')}:{int(c.get('size') or 0)}\n"
                     .encode("utf-8"))
        return h.hexdigest()[:12]

    def _backup_worker(self, dest_dir, job):
        """디스크 클립 전체를 디스크별 폴더(dest_dir/disc_<키>)로 복사한다."""
        disc_dir = None
        try:
            dest_dir.mkdir(parents=True, exist_ok=True)
            ftp = self._ftp()
            try:
                clips = self._list_clips(ftp)
                # v2.4.2: 디스크별 폴더 — 다른 디스크의 같은 이름 클립을 덮지 않는다
                disc_dir = S.Path(dest_dir) / ("disc_" + self._disc_key(clips))
                disc_dir.mkdir(parents=True, exist_ok=True)
                total = sum(c["size"] for c in clips) or 1
                need_bytes = sum(
                    c["size"] for c in clips
                    if not ((disc_dir / c["name"]).exists() and c["size"]
                            and (disc_dir / c["name"]).stat().st_size
                            == c["size"]))
                space_err = self._check_space(dest_dir, need_bytes)
                if space_err:
                    raise OSError(space_err)
                done_bytes = [0]
                copied = skipped = 0
                for i, clip in enumerate(clips, 1):
                    dest = disc_dir / clip["name"]
                    if dest.exists() and clip["size"] and \
                            dest.stat().st_size == clip["size"]:
                        skipped += 1
                        done_bytes[0] += clip["size"]
                        self._update_job(
                            job, phase=f"백업 중 {i}/{len(clips)} "
                                       f"{clip['name']} (이미 있어 건너뜀)",
                            progress=min(99, int(done_bytes[0] / total * 100)))
                        continue
                    self._update_job(
                        job, phase=f"백업 중 {i}/{len(clips)} {clip['name']}",
                        progress=min(99, int(done_bytes[0] / total * 100)))
                    def _on(n):
                        done_bytes[0] += n
                        self._update_job(
                            job, progress=min(99, int(done_bytes[0] / total * 100)))
                    self._fetch_one(ftp, clip, dest, _on)
                    copied += 1
            finally:
                self._close(ftp)
            self._update_job(
                job, phase=f"백업 완료 · 복사 {copied}개 · 건너뜀 {skipped}개",
                progress=100, state="완료", result=str(disc_dir))
        except Exception as e:
            # 실패하면 남은 .part_* 임시 파일을 지운다 (디스크 폴더 포함)
            try:
                base = disc_dir if disc_dir is not None else S.Path(dest_dir)
                for part in list(base.glob(".part_*")) + \
                        list(S.Path(dest_dir).glob(".part_*")):
                    try:
                        part.unlink()
                    except OSError:
                        pass
            except OSError:
                pass
            self._update_job(job, phase="실패", state="실패", error=str(e))

    def start_upload(self, path):
        src = S.Path(path or "").expanduser()
        if src.suffix.lower() != ".mxf":
            return False, "XDCAM 디스크에는 HD422 MXF 파일만 보낼 수 있습니다.", None
        if not src.is_file():
            return False, "보낼 파일을 찾을 수 없습니다. PC 경로를 넣어 주세요.", None
        err = self._ensure()
        if err:
            return False, err, None
        job = self._new_job("upload", src.name)
        S.threading.Thread(target=self._upload_worker, args=(src, job),
                         daemon=True).start()
        return True, f"{src.name}을 XDCAM 디스크로 보냅니다.", dict(job)

    def _upload_worker(self, src, job):
        try:
            total = src.stat().st_size
            sent = [0]
            self._update_job(job, phase="XDCAM 디스크로 보내는 중", progress=0)
            ftp = self._ftp()
            try:
                def _cb(chunk):
                    sent[0] += len(chunk)
                    if total:
                        self._update_job(
                            job, progress=min(99, int(sent[0] / total * 100)))
                with open(src, "rb") as f:
                    ftp.storbinary(f"STOR Clip/{src.name}", f,
                                   blocksize=262144, callback=_cb)
            finally:
                self._close(ftp)
            self._update_job(job, phase="보내기 완료", progress=100,
                             state="완료", result=src.name)
        except Exception as e:
            self._update_job(job, phase="실패", state="실패", error=str(e))


XDCAM = XdcamManager()
