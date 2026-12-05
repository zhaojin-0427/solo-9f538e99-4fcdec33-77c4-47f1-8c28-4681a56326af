"""pytest 引导：把仓库根目录加入 sys.path。

这样无论用 `pytest tests/`（控制台脚本）还是 `python -m pytest tests/`，
测试模块都能 import 到根目录下的 `app` 包。
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
