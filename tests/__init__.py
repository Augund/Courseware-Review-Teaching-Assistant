"""tests package: Phase 1 acceptance tests.

How to run (from the project root):
    python -m tests.test_database
    python -m tests.test_storage
"""

import sys
from pathlib import Path

# Allow `python tests/test_database.py` to be run directly
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
