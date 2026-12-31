"""v2.4.2 #20: 백엔드 소스 묶음(server.py + app2/**/*.py)을 읽는 시험 도우미.

server.py 의 업데이트·녹화·프로그램 재생/출력·라우트가 app2/ 패키지로 나뉘었으므로,
"이 동작이 소스에 이렇게 들어 있다" 를 보는 문자열 시험은 server.py 뒤에 app2 모듈을
이어 붙인 글을 본다. (server.py 만의 규칙은 server_source, 특정 모듈만은 module_source.)
"""
from pathlib import Path


def server_source(base):
    return (Path(base) / "server.py").read_text(encoding="utf-8")


def module_source(base, rel):
    return (Path(base) / rel).read_text(encoding="utf-8")


def backend_files(base):
    """백엔드 파이썬 파일 목록(server.py + app2/**/*.py)."""
    base = Path(base)
    files = [base / "server.py"]
    app2 = base / "app2"
    if app2.is_dir():
        files += sorted(app2.rglob("*.py"))
    return files


def routes_source(base):
    """HTTP 라우트 모듈(app2/routes/*.py)만 이어 붙인 글."""
    base = Path(base)
    rdir = base / "app2" / "routes"
    if not rdir.is_dir():
        return ""
    return "\n".join(p.read_text(encoding="utf-8") for p in sorted(rdir.glob("*.py")))


def backend_source(base):
    base = Path(base)
    parts = [(base / "server.py").read_text(encoding="utf-8")]
    app2 = base / "app2"
    if app2.is_dir():
        for p in sorted(app2.rglob("*.py")):
            parts.append(f"\n# ---- {p.relative_to(base).as_posix()} ----\n")
            parts.append(p.read_text(encoding="utf-8"))
    return "\n".join(parts)
