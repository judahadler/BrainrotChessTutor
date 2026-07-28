"""``doctor`` — environment check with per-OS fixes.

Checks Python version, the two dependencies, Stockfish (present *and* completing
a real UCI handshake), the config file, and the data directories. Exit code
reflects health: 0 = all good (warnings allowed), 1 = something is broken.
"""

from __future__ import annotations

import argparse
import platform
import shutil
import sys
from dataclasses import dataclass, field

from .. import paths

MIN_PYTHON = (3, 10)

STOCKFISH_HINTS = {
    "Darwin": [
        "brew install stockfish",
    ],
    "Linux": [
        "sudo apt install stockfish        # Debian/Ubuntu",
        "sudo dnf install stockfish        # Fedora",
        "sudo pacman -S stockfish          # Arch",
    ],
    "Windows": [
        "winget install stockfish",
        "choco install stockfish",
    ],
}
STOCKFISH_DOWNLOAD = "https://stockfishchess.org/download/"

OK, WARN, FAIL = "OK", "WARN", "FAIL"
_MARK = {OK: "[ ok ]", WARN: "[warn]", FAIL: "[FAIL]"}


@dataclass
class Check:
    name: str
    status: str
    detail: str = ""
    hints: list[str] = field(default_factory=list)


def add_arguments(parser: argparse.ArgumentParser) -> None:  # pragma: no cover
    """Baseline flags live in __main__.py."""


# ------------------------------------------------------------------- checks


def check_python() -> Check:
    v = sys.version_info
    version = f"{v.major}.{v.minor}.{v.micro}"
    if (v.major, v.minor) < MIN_PYTHON:
        return Check(
            "python", FAIL, f"{version} (need >= {MIN_PYTHON[0]}.{MIN_PYTHON[1]})",
            ["install a newer Python from https://python.org/downloads/"],
        )
    return Check("python", OK, f"{version} at {sys.executable}")


def check_module(module: str, pip_name: str | None = None) -> Check:
    pip_name = pip_name or module
    try:
        mod = __import__(module)
    except ImportError as exc:
        return Check(
            module, FAIL, str(exc),
            [f"{sys.executable} -m pip install -r requirements.txt",
             f"{sys.executable} -m pip install {pip_name}"],
        )
    version = getattr(mod, "__version__", "?")
    return Check(module, OK, f"version {version}")


def _stockfish_hints() -> list[str]:
    system = platform.system()
    hints = list(STOCKFISH_HINTS.get(system, []))
    if not hints:
        hints = [h for group in STOCKFISH_HINTS.values() for h in group]
    hints.append(f"or download a binary: {STOCKFISH_DOWNLOAD}")
    hints.append("then: python -m chesscoach init --user NAME --engine-path /path/to/stockfish")
    return hints


def check_engine(engine_path: str | None) -> Check:
    """Locate Stockfish and complete a UCI handshake through python-chess."""
    resolved = engine_path or shutil.which("stockfish") or shutil.which("stockfish.exe")
    if not resolved:
        return Check("stockfish", FAIL, "not found on PATH and not set in config",
                     _stockfish_hints())
    if not shutil.which(resolved) and not _is_file(resolved):
        return Check("stockfish", FAIL, f"configured path does not exist: {resolved}",
                     _stockfish_hints())
    try:
        import chess.engine
    except ImportError:
        return Check("stockfish", FAIL, "python-chess missing, cannot test the engine",
                     [f"{sys.executable} -m pip install -r requirements.txt"])
    try:
        engine = chess.engine.SimpleEngine.popen_uci(resolved)
    except Exception as exc:  # noqa: BLE001 — any launch failure is a FAIL
        return Check("stockfish", FAIL, f"failed UCI handshake at {resolved}: {exc}",
                     _stockfish_hints())
    try:
        engine_id = engine.id.get("name", "unknown")
        options = len(engine.options)
    finally:
        engine.quit()
    return Check("stockfish", OK, f"{engine_id} ({options} UCI options) at {resolved}")


def _is_file(path: str) -> bool:
    from pathlib import Path

    return Path(path).is_file()


def check_config() -> tuple[Check, dict]:
    from .. import config as config_mod

    if not config_mod.exists():
        return (
            Check("config", WARN, f"{paths.rel(paths.CONFIG_PATH)} missing",
                  ["python -m chesscoach init --user NAME"]),
            {},
        )
    try:
        cfg = config_mod.load()
    except config_mod.ConfigError as exc:
        return Check("config", FAIL, str(exc).splitlines()[0],
                     ["python -m chesscoach init --user NAME --force"]), {}
    detail = (
        f"user={cfg.get('display_username') or cfg.get('username')} "
        f"time_controls={','.join(cfg.get('time_controls', []))} "
        f"rating_band={cfg.get('rating_band')}"
    )
    return Check("config", OK, detail), cfg


def check_dirs() -> Check:
    missing = [paths.rel(d) for d in paths.ALL_DIRS if not d.exists()]
    if missing:
        return Check("data dirs", WARN, f"missing: {', '.join(missing)}",
                     ["they are created automatically by init/download"])
    return Check("data dirs", OK, f"{len(paths.ALL_DIRS)} directories under {paths.rel(paths.DATA)}/")


def _empty_index_hints(cfg: dict) -> list[str]:
    """The same remedy ``download`` prints, derived from the raw months on disk.

    An empty index with a config present is a dead end, not a "not run yet"
    state: every later command has nothing to work on and says so in its own
    dialect. Doctor owes the user the one command that fixes it.
    """
    user = cfg.get("display_username") or cfg.get("username") or "NAME"
    tcs = [str(t) for t in cfg.get("time_controls", [])]
    try:
        from . import download as download_mod

        hist = download_mod.raw_time_control_histogram()
    except Exception:  # noqa: BLE001 — a broken raw dir must not break doctor
        hist = None
    if hist:
        common = hist.most_common(3)
        total = sum(hist.values())
        observed = ", ".join(
            f"{tc} ({100.0 * n / total:.0f}%)" for tc, n in common
        )
        return [
            f"configured time controls: {', '.join(tcs) or '(none)'}",
            f"your archives are mostly: {observed}",
            f"python -m chesscoach init --user {user} "
            f"--time-controls {common[0][0]} --force",
            "python -m chesscoach download",
        ]
    return [
        f"configured time controls: {', '.join(tcs) or '(none)'} — nothing matched",
        "python -m chesscoach download --force   # re-fetch, then read the histogram",
        f"python -m chesscoach init --user {user} --time-controls <yours> --force",
    ]


def check_data(cfg: dict | None = None) -> Check:
    """How far through the pipeline this checkout is — and whether it is stuck.

    Zero indexed games while a config exists is a **FAIL**: the pipeline cannot
    move and the fix is a reconfiguration, not patience.
    """
    from ..jsonio import read_json

    cfg = cfg or {}
    if not paths.INDEX_PATH.exists():
        return Check("game index", WARN, "no data/games/index.json yet",
                     ["python -m chesscoach download"])
    try:
        index = read_json(paths.INDEX_PATH, default={}) or {}
    except Exception as exc:  # noqa: BLE001
        return Check("game index", FAIL, f"unreadable: {exc}",
                     ["python -m chesscoach download --force"])
    n_games = len(index.get("games") or [])
    if n_games == 0 and cfg:
        return Check(
            "game index", FAIL,
            "0 games indexed — your configured time controls matched nothing",
            _empty_index_hints(cfg),
        )
    n_analyzed = (
        len(list(paths.ANALYSIS_GAMES_DIR.glob("*.json")))
        if paths.ANALYSIS_GAMES_DIR.exists()
        else 0
    )
    return Check("game index", OK, f"{n_games} games indexed, {n_analyzed} analyzed")


# --------------------------------------------------------------------- main


def run_checks() -> list[Check]:
    checks = [check_python(), check_module("chess", "python-chess"), check_module("requests")]
    config_check, cfg = check_config()
    checks.append(check_engine(cfg.get("engine_path") or None))
    checks.append(config_check)
    checks.append(check_dirs())
    checks.append(check_data(cfg))
    return checks


def main(args: argparse.Namespace) -> int:
    quiet = getattr(args, "quiet", False)
    checks = run_checks()

    print(f"chesscoach doctor — {platform.system()} {platform.release()}")
    print(f"repo: {paths.REPO_ROOT}\n")

    for check in checks:
        if quiet and check.status == OK:
            continue
        print(f"{_MARK[check.status]} {check.name:<12} {check.detail}")
        if check.status != OK and check.hints:
            for hint in check.hints:
                print(f"           -> {hint}")

    n_fail = sum(1 for c in checks if c.status == FAIL)
    n_warn = sum(1 for c in checks if c.status == WARN)
    print()
    if n_fail:
        print(f"{n_fail} problem(s), {n_warn} warning(s) — fix the FAILs above.")
        return 1
    if n_warn:
        print(f"healthy, with {n_warn} warning(s) — the pipeline just hasn't been run yet.")
        return 0
    print("all good.")
    return 0
