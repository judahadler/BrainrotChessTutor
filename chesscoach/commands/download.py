"""``download`` — monthly archives -> ``data/raw/YYYY-MM.json`` -> ``data/games/index.json``.

Raw month JSON is kept verbatim (PGN alone loses uuid/time_class/rules/url).
ETags are cached per month in ``data/raw/etags.json``; only the **last two**
months are revalidated on each run (chess.com removes fair-play-closed accounts'
games retroactively), everything older is skipped without a request.

The index is rebuilt from **every** raw month on disk, applying the filters from
docs/DESIGN.md: ``rules == "chess"``, no ``initial_setup``, ``pgn`` present, and
``time_control`` in the configured list. The histogram is printed over the raw
data so you can see what the filter is throwing away.
"""

from __future__ import annotations

import argparse
import re
import sys
from collections import Counter
from typing import Any, Iterable

from .. import api as api_mod
from .. import config as config_mod
from .. import paths
from ..jsonio import read_json, utc_now_iso, write_json_atomic

#: Raw chess.com result strings that mean a draw (docs/SCHEMAS.md).
DRAW_RESULTS = frozenset(
    {"agreed", "repetition", "stalemate", "insufficient", "50move", "timevsinsufficient"}
)
WIN_RESULT = "win"

#: Number of trailing months revalidated with a conditional GET.
REVALIDATE_MONTHS = 2

#: chess.com sends ``initial_setup`` on *every* game, holding the start FEN.
#: Only a value differing from the standard array means a custom position.
STANDARD_SETUP = "rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq - 0 1"

_ECO_RE = re.compile(r'^\[ECO\s+"([^"]*)"\]', re.MULTILINE)
_ECO_URL_RE = re.compile(r'^\[ECOUrl\s+"([^"]*)"\]', re.MULTILINE)


def add_arguments(parser: argparse.ArgumentParser) -> None:  # pragma: no cover
    """Baseline flags (--max-months, --force) live in __main__.py."""


# ------------------------------------------------------------- classification


def classify_result(raw_result: str | None) -> tuple[str, str | None]:
    """Raw chess.com result -> ``(result_class, loss_cause)``.

    >>> classify_result("win")
    ('win', None)
    >>> classify_result("repetition")
    ('draw', None)
    >>> classify_result("timeout")
    ('loss', 'timeout')
    >>> classify_result("bughousepartnerlose")
    ('loss', 'bughousepartnerlose')
    >>> classify_result(None)
    ('loss', None)
    """
    if raw_result == WIN_RESULT:
        return "win", None
    if raw_result in DRAW_RESULTS:
        return "draw", None
    return "loss", raw_result


def passes_filters(game: dict[str, Any], time_controls: Iterable[str]) -> tuple[bool, str]:
    """Return ``(kept, reason)``; *reason* names the first failing filter.

    >>> tcs = ["60", "60+1"]
    >>> g = {"rules": "chess", "pgn": "1. e4", "time_control": "60",
    ...      "initial_setup": STANDARD_SETUP}
    >>> passes_filters(g, tcs)
    (True, '')
    >>> passes_filters({**g, "initial_setup": "8/8/8/8/8/8/8/K6k w - - 0 1"}, tcs)
    (False, 'initial_setup')
    >>> passes_filters({**g, "rules": "chess960"}, tcs)
    (False, 'rules')
    >>> passes_filters({**g, "time_control": "180"}, tcs)
    (False, 'time_control')
    """
    if game.get("rules") != "chess":
        return False, "rules"
    setup = game.get("initial_setup")
    if setup and str(setup) != STANDARD_SETUP:
        return False, "initial_setup"
    if not game.get("pgn"):
        return False, "no_pgn"
    if str(game.get("time_control")) not in set(time_controls):
        return False, "time_control"
    return True, ""


def index_entry(game: dict[str, Any], username: str, month: str) -> dict[str, Any] | None:
    """Build one ``data/games/index.json`` record, or ``None`` if the user isn't in it."""
    white = game.get("white") or {}
    black = game.get("black") or {}
    if str(white.get("username", "")).casefold() == username:
        user, opp, color = white, black, "white"
    elif str(black.get("username", "")).casefold() == username:
        user, opp, color = black, white, "black"
    else:
        return None

    user_result = user.get("result")
    result_class, loss_cause = classify_result(user_result)
    pgn = game.get("pgn") or ""
    eco_match = _ECO_RE.search(pgn)
    eco_url_match = _ECO_URL_RE.search(pgn)

    return {
        "uuid": game.get("uuid"),
        "url": game.get("url"),
        "end_time": game.get("end_time"),
        "time_control": str(game.get("time_control")),
        "time_class": game.get("time_class"),
        "rated": bool(game.get("rated")),
        "rules": game.get("rules"),
        "user_color": color,
        "user_rating": user.get("rating"),
        "opp_rating": opp.get("rating"),
        "opp_username": opp.get("username"),
        "user_result": user_result,
        "result_class": result_class,
        "loss_cause": loss_cause,
        "eco": eco_match.group(1) if eco_match else None,
        "eco_url": eco_url_match.group(1) if eco_url_match else game.get("eco"),
        "pgn_month": month,
    }


# ------------------------------------------------------------------ fetching


def sync_archives(
    api: api_mod.ChessComAPI,
    username: str,
    *,
    max_months: int | None = None,
    force: bool = False,
    verbose: bool = False,
) -> list[str]:
    """Download/revalidate monthly archives. Returns the month keys handled."""
    months = api.list_archive_months(username)
    if not months:
        print("this account has no game archives.")
        return []
    if max_months:
        months = months[-max_months:]
        print(f"limiting to the most recent {len(months)} month(s) (--max-months)")

    etags = api_mod.load_etags()
    revalidate_from = len(months) - REVALIDATE_MONTHS
    handled: list[str] = []

    for i, (month, url) in enumerate(months):
        raw_path = paths.raw_month_path(month)
        cached = raw_path.exists()
        recent = i >= revalidate_from

        if cached and not recent and not force:
            if verbose:
                print(f"  {month}: cached (older than the revalidation window)")
            handled.append(month)
            continue

        use_etag = cached and not force
        payload, status = api.fetch_month(
            username, month, etags, url=url, force=not use_etag
        )
        if status == "unchanged":
            print(f"  {month}: unchanged (304)")
        else:
            n = len(api_mod.iter_games(payload))
            write_json_atomic(raw_path, payload)
            print(f"  {month}: fetched {n} games -> {paths.rel(raw_path)}")
        handled.append(month)

    api_mod.save_etags(etags)
    return handled


def load_raw_months() -> list[tuple[str, dict[str, Any]]]:
    """Every ``data/raw/YYYY-MM.json`` on disk, oldest first."""
    out: list[tuple[str, dict[str, Any]]] = []
    if not paths.RAW_DIR.exists():
        return out
    for path in sorted(paths.RAW_DIR.glob("*.json")):
        if path.name == paths.ETAGS_PATH.name:
            continue
        month = path.stem
        try:
            payload = read_json(path, default=None)
        except Exception as exc:  # noqa: BLE001
            print(f"  warning: skipping unreadable {paths.rel(path)}: {exc}")
            continue
        if payload:
            out.append((month, payload))
    return out


# ------------------------------------------------------------------- index


def build_index(
    username: str, time_controls: list[str]
) -> tuple[dict[str, Any], Counter]:
    """Rebuild the index from all raw months; prints the histogram + kept counts.

    Returns ``(index, time_control_histogram)`` — the histogram is over the RAW
    games (before any filter), so an empty index can be explained back to the
    user in terms of what their account actually contains.
    """
    tc_hist: Counter[str] = Counter()
    tc_kept: Counter[str] = Counter()
    drop_reasons: Counter[str] = Counter()
    total_raw = 0
    not_user = 0
    entries: list[dict[str, Any]] = []
    seen: set[str] = set()

    for month, payload in load_raw_months():
        for game in api_mod.iter_games(payload):
            total_raw += 1
            tc_hist[str(game.get("time_control"))] += 1
            kept, reason = passes_filters(game, time_controls)
            if not kept:
                drop_reasons[reason] += 1
                continue
            entry = index_entry(game, username, month)
            if entry is None:
                not_user += 1
                continue
            uuid = entry.get("uuid") or entry.get("url")
            if not uuid or uuid in seen:
                continue
            seen.add(uuid)
            tc_kept[entry["time_control"]] += 1
            entries.append(entry)

    entries.sort(key=lambda e: (e.get("end_time") or 0, e.get("uuid") or ""))

    _print_histogram(tc_hist, tc_kept, total_raw, drop_reasons, not_user, time_controls)

    return {
        "generated_at": utc_now_iso(),
        "username": username,
        "games": entries,
    }, tc_hist


def _print_histogram(
    tc_hist: Counter,
    tc_kept: Counter,
    total_raw: int,
    drop_reasons: Counter,
    not_user: int,
    time_controls: list[str],
) -> None:
    print(f"\ntime-control histogram over {total_raw} raw games:")
    configured = set(time_controls)
    for tc, n in tc_hist.most_common(20):
        mark = "KEPT" if tc in configured else "    "
        pct = 100.0 * n / total_raw if total_raw else 0.0
        kept_n = tc_kept.get(tc, 0)
        suffix = f" -> {kept_n} indexed" if tc in configured else ""
        print(f"  {mark} {tc:>12}  {n:>6}  ({pct:4.1f}%){suffix}")
    if len(tc_hist) > 20:
        print(f"  ... and {len(tc_hist) - 20} more time controls")

    if drop_reasons or not_user:
        parts = [f"{reason}={n}" for reason, n in drop_reasons.most_common()]
        if not_user:
            parts.append(f"user_not_in_game={not_user}")
        print("filtered out: " + ", ".join(parts))


# ------------------------------------------------------- empty-index remedy


def raw_time_control_histogram() -> Counter:
    """Time-control histogram over every raw game on disk (no filters).

    Used when the index came out empty and by ``doctor``, which has no
    histogram of its own but still owes the user the exact fix.
    """
    hist: Counter[str] = Counter()
    for _month, payload in load_raw_months():
        for game in api_mod.iter_games(payload):
            hist[str(game.get("time_control"))] += 1
    return hist


def empty_index_lines(
    tc_hist: Counter, user: str, time_controls: list[str], *, top: int = 5
) -> list[str]:
    """The blocking dead-end message: what was observed, and the exact fix.

    An empty index is the one failure the whole pipeline cannot recover from, so
    it never degrades to a warning — it names the account's real time controls
    and prints the command that reconfigures for the dominant one.

    >>> lines = empty_index_lines(Counter({"180": 40, "60": 3}), "bob", ["999"])
    >>> lines[0]
    'error: 0 games indexed — your configured time controls matched nothing.'
    >>> [l for l in lines if l.startswith('  python -m chesscoach init')]
    ['  python -m chesscoach init --user bob --time-controls 180 --force']
    """
    common = tc_hist.most_common(top)
    total = sum(tc_hist.values())
    out = [
        "error: 0 games indexed — your configured time controls matched nothing.",
        f"  configured: {', '.join(time_controls) or '(none)'}",
    ]
    if not common:
        out += [
            "  observed:   nothing — no raw archives on disk for this account.",
            "  fix: check the username, then re-run:",
            "  python -m chesscoach download --force",
        ]
        return out
    out.append(f"  observed in your {total} downloaded games (top {len(common)}):")
    for tc, n in common:
        pctv = 100.0 * n / total if total else 0.0
        out.append(f"    {tc:>12}  {n:>6}  ({pctv:4.1f}%)")
    dominant = common[0][0]
    out += [
        f"  fix: reconfigure for your dominant control ({dominant}) and download again:",
        f"  python -m chesscoach init --user {user} --time-controls {dominant} --force",
        "  python -m chesscoach download",
        "  (--time-controls takes a comma-separated list, e.g. "
        + ",".join(tc for tc, _ in common[:2])
        + ")",
    ]
    return out


# --------------------------------------------------------------------- main


def main(args: argparse.Namespace) -> int:
    cfg = config_mod.load()
    username = str(cfg["username"]).casefold()
    time_controls = [str(t) for t in cfg.get("time_controls", [])]
    paths.ensure_dirs()

    print(f"downloading archives for {cfg.get('display_username') or username}")
    api = api_mod.ChessComAPI()
    try:
        sync_archives(
            api,
            username,
            max_months=getattr(args, "max_months", None),
            force=getattr(args, "force", False),
            verbose=getattr(args, "verbose", False),
        )
    except api_mod.ApiError as exc:
        print(f"error: {exc}")
        return 1

    index, tc_hist = build_index(username, time_controls)
    write_json_atomic(paths.INDEX_PATH, index)

    games = index["games"]
    print(f"\nwrote {paths.rel(paths.INDEX_PATH)}: {len(games)} games")
    if games:
        by_class = Counter(g["result_class"] for g in games)
        span = f"{_date(games[0]['end_time'])} .. {_date(games[-1]['end_time'])}"
        print(f"  {span}")
        print(
            "  "
            + "  ".join(f"{k}={by_class.get(k, 0)}" for k in ("win", "loss", "draw"))
        )
        losses = Counter(g["loss_cause"] for g in games if g["result_class"] == "loss")
        if losses:
            print("  loss causes: " + ", ".join(f"{k}={v}" for k, v in losses.most_common()))
    else:
        print()
        for line in empty_index_lines(
            tc_hist, cfg.get("display_username") or username, time_controls
        ):
            print(line, file=sys.stderr)
        return 2
    return 0


def _date(end_time: int | None) -> str:
    if not end_time:
        return "?"
    from datetime import datetime, timezone

    return datetime.fromtimestamp(end_time, timezone.utc).strftime("%Y-%m-%d")
