"""v2.4.0: 프론트엔드 소스 묶음(static/index.html + static/js/*.js)을 읽는 시험 도우미.

핵심 방송 제어 로직(2×2 상태 머신·A/B 무블랙 엔진·오디오 레벨미터)이
static/js/ 모듈로 나뉘었으므로, 화면 소스에 대한 문자열 시험은 index.html 뒤에
모듈들을 이어 붙인 글을 본다. (index.html 만의 규칙은 index_html_only 로 본다.)
"""
from pathlib import Path


def frontend_source(base):
    static = Path(base) / "static"
    parts = [(static / "index.html").read_text(encoding="utf-8")]
    js = static / "js"
    if js.is_dir():
        parts += [p.read_text(encoding="utf-8") for p in sorted(js.glob("*.js"))]
    return "\n".join(parts)


def index_html_only(base):
    return (Path(base) / "static" / "index.html").read_text(encoding="utf-8")
