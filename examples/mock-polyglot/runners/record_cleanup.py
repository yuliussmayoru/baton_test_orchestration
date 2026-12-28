"""Cross-OS helper appending a line to a cleanup log file for LIFO Saga verification."""

from __future__ import annotations

import sys
from pathlib import Path

if __name__ == "__main__":
    log_path = Path(sys.argv[1])
    entry = sys.argv[2]
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("a", encoding="utf-8") as fh:
        fh.write(entry + "\n")
