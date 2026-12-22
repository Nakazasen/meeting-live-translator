"""Direct console-free launcher for standalone Live Mic (2-way JP <-> VI) mode."""

from pathlib import Path
import sys

PROJECT_DIR = Path(__file__).resolve().parent
if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))

sys.argv = [sys.argv[0], "--mic"]
from main import main

if __name__ == "__main__":
    raise SystemExit(main())
