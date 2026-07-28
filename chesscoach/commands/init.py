"""``init`` — write ``data/config.json``.

Normalizes the username once against the chess.com player endpoint (so every
later comparison can casefold against a known-good value), auto-detects
Stockfish, and picks a rating band from the account's bullet rating when one
exists.
"""

from __future__ import annotations

import argparse
import shutil
from collections import Counter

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


def peek_recent_month(api: api_mod.ChessComAPI, username: str) -> list[dict]:
    """The user's games from the most recent archive month — **one** request.

    The stats endpoint gives ratings but no per-time-control counts, so the only
    cheap way to learn "what does this person actually play" is to look at one
    month of games. Any failure (no archives, network, malformed payload) is
    swallowed: this is advisory, and ``init`` must never fail because of it.
    """
    try:
        months = api.list_archive_months(username)
        if not months:
            return []
        _month, url = months[-1]
        payload, _status = api.fetch_month(username, _month, None, url=url, force=True)
        return [g for g in api_mod.iter_games(payload) if isinstance(g, dict)]
    except Exception:  # noqa: BLE001 — advisory only
        return []


def time_control_warning(games: list[dict], configured: list[str]) -> list[str]:
    """Advisory lines when the account's real games don't match *configured*.

    Two separate complaints, because they have different fixes:
    the dominant **time class** isn't bullet (this tool is bullet-native), or it
    is bullet but the dominant bullet **control** isn't in the config (so
    ``download`` would index nothing).

    >>> g = lambda tc, cls: {"time_control": tc, "time_class": cls}
    >>> time_control_warning([g("180", "blitz")] * 9 + [g("60", "bullet")], ["60"])[0]
    'warning: 90% of your most recent month is blitz, not bullet.'
    >>> time_control_warning([g("60+1", "bullet")] * 10, ["60"])[0]
    'warning: your most common bullet control is 60+1, which is not configured.'
    >>> time_control_warning([g("60", "bullet")] * 10, ["60"])
    []
    >>> time_control_warning([], ["60"])
    []
    """
    if not games:
        return []
    classes = Counter(str(g.get("time_class") or "?") for g in games)
    total = sum(classes.values())
    dominant_class, class_n = classes.most_common(1)[0]
    out: list[str] = []
    if dominant_class != "bullet":
        out.append(
            f"warning: {100 * class_n // total}% of your most recent month is "
            f"{dominant_class}, not bullet."
        )
    bullet = Counter(
        str(g.get("time_control")) for g in games if g.get("time_class") == "bullet"
    )
    if bullet:
        dominant_tc, _n = bullet.most_common(1)[0]
        if dominant_tc not in set(configured):
            out.append(
                f"warning: your most common bullet control is {dominant_tc}, "
                "which is not configured."
            )
    if out:
        controls = Counter(str(g.get("time_control")) for g in games)
        top = ", ".join(f"{tc} x{n}" for tc, n in controls.most_common(4))
        out.append(f"  most recent month: {top}")
        out.append(f"  configured: {', '.join(configured) or '(none)'}")
        out.append(
            "  BrainrotChessTutor is built for bullet; other controls work but the "
            "clock metrics are calibrated for 1-minute games."
        )
        out.append(
            "  to change: python -m chesscoach init --user NAME "
            "--time-controls <list> --force"
        )
    return out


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

    # one extra request: does this account actually play what we just configured?
    for line in time_control_warning(
        peek_recent_month(api, username), cfg["time_controls"]
    ):
        print(line)

    print("next: python -m chesscoach doctor && python -m chesscoach download")
    return 0
