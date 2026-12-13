"""Version and Python requirements for both repository and installed use."""
from pathlib import Path
import re
import sys

MIN_PYTHON = (3, 11)
PYTHON_REQUIREMENT = ">=3.11"


def python_supported():
    return sys.version_info >= MIN_PYTHON


def release_info():
    skill = Path(__file__).resolve().parents[1]
    candidates = [(skill / "VERSION", "skill")]
    repository = skill.parent.parent
    if skill == repository / "skills/buct-pan":
        candidates.append((repository / "VERSION", "repository"))
    for path, source in candidates:
        if not path.exists():
            continue
        try:
            value = path.read_text(encoding="utf-8").strip()
        except (OSError, ValueError):
            return {"version": "unknown", "source": "unreadable"}
        if re.fullmatch(r"\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?", value):
            return {"version": value, "source": source}
        return {"version": "unknown", "source": "invalid"}
    return {"version": "unknown", "source": "missing"}


def auth_install_command():
    requirements = Path(__file__).resolve().parents[1] / "requirements-auth.txt"
    return 'python -m pip install -r "' + str(requirements) + '"'
