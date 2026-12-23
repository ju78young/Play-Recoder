"""pytest 공통 설정: 저장소 루트를 sys.path 에 넣어 ``app`` 패키지를 import 가능하게 한다."""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
