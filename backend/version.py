import re
from pathlib import Path

RELEASE = "1.1.0"
_revision_file = Path(__file__).resolve().parent.parent / "REVISION"
REVISION = _revision_file.read_text().strip() if _revision_file.is_file() else "dev"


def version(revision=REVISION):
    suffix = f"+{revision[:7]}" if re.fullmatch(r"[0-9a-f]{40}", revision) else "-dev"
    return f"v{RELEASE}{suffix}"
