"""Small JSON helpers shared by every command.

``write_json_atomic`` is the write-temp-then-rename primitive that docs/DESIGN.md
requires for per-game analysis files ("presence = done", no partial files).
"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any


def read_json(path: str | Path, default: Any = None) -> Any:
    """Read JSON from *path*; return *default* if the file is missing/empty.

    Corrupt JSON raises (silently swallowing it would hide real bugs).
    """
    p = Path(path)
    if not p.exists() or p.stat().st_size == 0:
        return default
    with p.open("r", encoding="utf-8") as fh:
        return json.load(fh)


def write_json_atomic(path: str | Path, obj: Any, *, indent: int | None = 2) -> Path:
    """Serialize *obj* to *path* via a temp file in the same dir + ``os.replace``."""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(p.parent), prefix=p.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(obj, fh, indent=indent, ensure_ascii=False)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, p)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return p


def utc_now_iso() -> str:
    """Current UTC time as an ISO-8601 string (used for ``generated_at``)."""
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
