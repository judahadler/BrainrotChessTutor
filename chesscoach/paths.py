"""Filesystem layout for BrainrotChessTutor.

The repo root is the directory *containing* the ``chesscoach`` package, so the
whole tree works from a clone regardless of the current working directory.

All paths here are the authoritative locations named in docs/SCHEMAS.md. No other
module should hard-code a path under ``data/``.
"""

from __future__ import annotations

from pathlib import Path

# ---------------------------------------------------------------- roots

PACKAGE_DIR: Path = Path(__file__).resolve().parent
REPO_ROOT: Path = PACKAGE_DIR.parent

DATA: Path = REPO_ROOT / "data"
VIEWER: Path = REPO_ROOT / "viewer"
DOCS: Path = REPO_ROOT / "docs"

# ---------------------------------------------------------------- data/

CONFIG_PATH: Path = DATA / "config.json"

RAW_DIR: Path = DATA / "raw"
ETAGS_PATH: Path = RAW_DIR / "etags.json"

GAMES_DIR: Path = DATA / "games"
INDEX_PATH: Path = GAMES_DIR / "index.json"

ANALYSIS_DIR: Path = DATA / "analysis"
ANALYSIS_GAMES_DIR: Path = ANALYSIS_DIR / "games"

PATTERNS_DIR: Path = DATA / "patterns"
SUMMARY_PATH: Path = PATTERNS_DIR / "summary.json"
PATTERNS_HISTORY_DIR: Path = PATTERNS_DIR / "history"

DRILLS_DIR: Path = DATA / "drills"
DRILLS_PATH: Path = DRILLS_DIR / "drills.json"
EXPLANATIONS_PATH: Path = DRILLS_DIR / "explanations.json"
PROGRESS_PATH: Path = DRILLS_DIR / "progress.json"

REPORTS_DIR: Path = DATA / "reports"
REPORT_PATH: Path = REPORTS_DIR / "coach-report.md"

# ---------------------------------------------------------------- viewer/

VIEWER_DRILLS_JS: Path = VIEWER / "drills.js"

#: Every directory the pipeline expects to exist.
ALL_DIRS: tuple[Path, ...] = (
    DATA,
    RAW_DIR,
    GAMES_DIR,
    ANALYSIS_DIR,
    ANALYSIS_GAMES_DIR,
    PATTERNS_DIR,
    PATTERNS_HISTORY_DIR,
    DRILLS_DIR,
    REPORTS_DIR,
)


# ---------------------------------------------------------------- helpers


def ensure_dirs(*dirs: Path) -> None:
    """mkdir -p the given directories (defaults to :data:`ALL_DIRS`)."""
    for d in dirs or ALL_DIRS:
        d.mkdir(parents=True, exist_ok=True)


def ensure_parent(path: Path) -> Path:
    """mkdir -p ``path.parent`` and return ``path``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def raw_month_path(month: str) -> Path:
    """``data/raw/YYYY-MM.json`` for a month key like ``"2024-01"``."""
    return RAW_DIR / f"{month}.json"


def analysis_game_path(uuid: str) -> Path:
    """``data/analysis/games/{uuid}.json``."""
    return ANALYSIS_GAMES_DIR / f"{uuid}.json"


def patterns_snapshot_path(date_str: str) -> Path:
    """``data/patterns/history/YYYY-MM-DD.json``."""
    return PATTERNS_HISTORY_DIR / f"{date_str}.json"


def rel(path: Path) -> str:
    """Path relative to the repo root, for tidy log lines."""
    try:
        return str(Path(path).resolve().relative_to(REPO_ROOT))
    except ValueError:
        return str(path)
