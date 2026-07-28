"""``init`` — write ``data/config.json``.

Normalizes the username once against the chess.com player endpoint (so every
later comparison can casefold against a known-good value), auto-detects
Stockfish, and picks a rating band from the account's bullet rating when one
exists.
"""

from __future__ import annotations

import argparse
import shutil

from .. import api as api_mod
from .. import config as config_mod
from .. import paths

#: Where to look for Stockfish when --engine-path isn't given.
ENGINE_CANDIDATES = ("stockfish", "stockfish.exe")


def add_arguments(parser: argparse.ArgumentParser) -> None:  # pragma: no cover
    """Baseline flags already live in __main__.py; nothing extra needed."""


def detect_engine(explicit: str | None = None) -> str:
    """Resolve an engine path: explicit > PATH lookup > empty string."""
    if explicit:
        return explicit
    for name in ENGINE_CANDIDATES:
        found = shutil.which(name)
        if found:
            return found
    return ""


def parse_time_controls(raw: str | None, default: list[str]) -> list[str]:
    """``"60,60+1"`` -> ``["60", "60+1"]``.

    >>> parse_time_controls("60, 60+1", ["60"])
    ['60', '60+1']
    >>> parse_time_controls(None, ["60"])
    ['60']
    """
    if not raw:
        return list(default)
    items = [t.strip() for t in raw.split(",")]
    return [t for t in items if t]


def rating_band_from_stats(stats: dict, time_controls: list[str]) -> int | None:
    """Nearest-100 band from the account's rating for the relevant time class.

    Returns ``None`` when the account has no games in that class yet, so the
    caller can leave the config default in place.
    """
    keys = _stat_keys_for(time_controls)
    for key in keys:
        record = stats.get(key)
        if isinstance(record, dict):
            rating = (record.get("last") or {}).get("rating")
            if isinstance(rating, int) and rating > 0:
                return int(round(rating / 100.0) * 100)
    return None


def _stat_keys_for(time_controls: list[str]) -> list[str]:
    """Map configured base seconds to chess.com stats keys, bullet first."""
    bases: list[int] = []
    for tc in time_controls:
        head = str(tc).split("+")[0].strip()
        if head.isdigit():
            bases.append(int(head))
    keys: list[str] = []
    if any(b < 180 for b in bases):
        keys.append("chess_bullet")
    if any(180 <= b < 600 for b in bases):
        keys.append("chess_blitz")
    if any(b >= 600 for b in bases):
        keys.append("chess_rapid")
    for fallback in ("chess_bullet", "chess_blitz", "chess_rapid"):
        if fallback not in keys:
            keys.append(fallback)
    return keys


def main(args: argparse.Namespace) -> int:
    paths.ensure_dirs()

    # keep any hand-tuned knobs unless --force asks for a clean slate
    if getattr(args, "force", False):
        cfg = config_mod.default_config()
    else:
        cfg = config_mod.load(required=False)  # defaults when the file is absent

    api = api_mod.ChessComAPI()
    print(f"resolving chess.com user {args.user!r} ...")
    try:
        username, display = api.normalize_username(args.user)
    except api_mod.UserNotFound as exc:
        print(f"error: {exc}")
        return 1
    cfg["username"] = username
    cfg["display_username"] = display
    print(f"  -> {display} (canonical: {username})")

    cfg["time_controls"] = parse_time_controls(
        getattr(args, "time_controls", None), cfg["time_controls"]
    )

    engine = detect_engine(getattr(args, "engine_path", None) or cfg.get("engine_path"))
    cfg["engine_path"] = engine
    if engine:
        print(f"  engine: {engine}")
    else:
        print("  engine: NOT FOUND — run `python -m chesscoach doctor` for install hints")

    override = getattr(args, "rating_band", None)
    if override:
        cfg["rating_band"] = int(override)
        print(f"  rating band: {cfg['rating_band']} (override)")
    else:
        try:
            stats = api.get_stats(username)
        except api_mod.ApiError:
            stats = {}
        band = rating_band_from_stats(stats, cfg["time_controls"])
        if band:
            cfg["rating_band"] = band
            print(f"  rating band: {band} (auto-detected)")
        else:
            print(f"  rating band: {cfg['rating_band']} (default — no rated games found)")

    config_mod.save(cfg)
    print(f"wrote {paths.rel(paths.CONFIG_PATH)}")
    print(f"  time controls: {', '.join(cfg['time_controls'])}")
    print("next: python -m chesscoach doctor && python -m chesscoach download")
    return 0
