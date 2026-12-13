"""Make repository modules available to direct and unittest discovery runs."""
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
for directory in (ROOT / "scripts", ROOT / "skills/buct-pan/scripts", ROOT / "tests"):
    if str(directory) not in sys.path:
        sys.path.insert(0, str(directory))
