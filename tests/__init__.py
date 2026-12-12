"""tests 包：第一阶段验收测试。

运行方式（项目根目录）：
    python -m tests.test_database
    python -m tests.test_storage
"""

import sys
from pathlib import Path

# 允许 `python tests/test_database.py` 直接运行
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
