"""``python -m chesscoach patterns`` — aggregate analysis into summary.json.

Pure aggregation: reads ``data/games/index.json`` plus every available
``data/analysis/games/{uuid}.json`` and writes ``data/patterns/summary.json``
(< 50 KB, every rate carrying its ``n``), plus a dated snapshot under
``data/patterns/history/`` unless ``--no-snapshot``.

No engine, no network. Safe to re-run at any time.
"""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any

from .. import aggregate, config as config_mod, paths
from ..jsonio import read_json, utc_now_iso, write_json_atomic

#: docs/DESIGN.md: summary.json is hard-capped below this.
SIZE_CAP_BYTES = 50 * 1024


def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--no-snapshot", action="store_true",
                        help="skip the data/patterns/history write")
    parser.add_argument("--out", default=None, help="override the summary.json path")


def _latest_snapshot(today: str = "") -> tuple[dict[str, Any] | None, str | None]:
    """Newest snapshot strictly older than *today* (so re-running is a no-op)."""
    d = paths.PATTERNS_HISTORY_DIR
    if not d.exists():
        return None, None
    files = sorted(p for p in d.glob("*.json") if p.is_file() and p.stem != today)
    if not files:
        return None, None
    newest = files[-1]
    try:
        return read_json(newest, default=None), newest.stem
    except Exception:
        return None, None


def main(args: argparse.Namespace) -> int:
    cfg = config_mod.load()

    index = read_json(paths.INDEX_PATH, default=None)
    if not index or not index.get("games"):
        print(
            f"error: no games in {paths.rel(paths.INDEX_PATH)}.\n"
            "  run: python -m chesscoach download",
            file=sys.stderr,
        )
        return 2

    games = aggregate.load_dataset(index)
    analyzed = [g for g in games if g.analyzed]
    if not analyzed:
        print(
            "warning: no analysis files found — engine-dependent sections will be "
            "empty. run: python -m chesscoach analyze",
            file=sys.stderr,
        )

    generated_at = utc_now_iso()
    summary, candidates = aggregate.build_summary(games, cfg, generated_at=generated_at)

    baseline, baseline_date = _latest_snapshot(today=generated_at[:10])
    trend = aggregate.build_trend(games, cfg, baseline, baseline_date, candidates)
    if trend:
        summary["trend"] = trend

    summary["meta"]["sections_suppressed"] = _suppressed_sections(summary)

    out_path = paths.SUMMARY_PATH if not getattr(args, "out", None) else args.out
    # measure exactly what will land on disk (write_json_atomic indents by 2)
    blob = json.dumps(summary, ensure_ascii=False, indent=2)
    if len(blob.encode("utf-8")) > SIZE_CAP_BYTES:
        summary = _shrink(summary)
        blob = json.dumps(summary, ensure_ascii=False, indent=2)
    write_json_atomic(out_path, summary)
    size = len(blob.encode("utf-8"))

    snap_path = None
    if not getattr(args, "no_snapshot", False):
        day = generated_at[:10]
        snap_path = paths.patterns_snapshot_path(day)
        write_json_atomic(snap_path, summary)

    _print_report(summary, out_path, size, snap_path, verbose=getattr(args, "verbose", False))
    return 0


def _suppressed_sections(summary: dict[str, Any]) -> list[str]:
    out = []
    cats = summary.get("categories", {})
    for color in ("white", "black"):
        if not cats.get(color) and cats.get("suppressed_below_min_n", {}).get(color):
            out.append(f"categories.{color} (all tags below n>={aggregate.MIN_CATEGORY_N})")
        if not summary.get("openings", {}).get(color):
            out.append(f"openings.{color} (no node with >={aggregate.MIN_OPENING_GAMES} games)")
        lines = summary.get("opening_lines", {}).get(color) or []
        if not lines:
            out.append(f"opening_lines.{color} "
                       f"(no line with >={aggregate.MIN_OPENING_GAMES} games)")
        elif not any(r.get("trigger") for r in lines):
            out.append(f"opening_lines.{color}[].trigger "
                       f"(no opponent move faced >={aggregate.MIN_TRIGGER_N}x with errors after it)")
    if not summary.get("time_usage", {}).get("time_sinks"):
        out.append(f"time_usage.time_sinks (no node with >={aggregate.MIN_SINK_GAMES} games)")
    if not summary.get("recurrence"):
        out.append("recurrence (no position repeated with >=2 errors)")
    if summary.get("sessions", {}).get("stop_rule") is None:
        out.append(f"sessions.stop_rule (needs >={aggregate.MIN_STOP_RULE_GAMES} games)")
    return out


def _shrink(summary: dict[str, Any]) -> dict[str, Any]:
    """Last-resort trim so summary.json always fits under the cap."""
    # opening_lines' example_urls go first: they are the bulkiest field in the
    # newest section and the only one a reader can live without (the counts, the
    # trigger and the line itself are the finding).
    for color in ("white", "black"):
        for row in summary.get("opening_lines", {}).get(color, []):
            row["example_urls"] = row.get("example_urls", [])[:1]
            if row.get("trigger"):
                row["trigger"]["example_urls"] = row["trigger"].get("example_urls", [])[:1]
    summary["recurrence"] = summary.get("recurrence", [])[:5]
    for color in ("white", "black"):
        summary.get("categories", {})[color] = summary.get("categories", {}).get(color, [])[:8]
        summary.get("openings", {})[color] = summary.get("openings", {}).get(color, [])[:4]
        summary.get("opening_lines", {})[color] = \
            summary.get("opening_lines", {}).get(color, [])[:3]
    summary["time_usage"]["time_sinks"] = summary["time_usage"].get("time_sinks", [])[:3]
    summary["meta"]["trimmed"] = True
    return summary


def _print_panic_point(summary: dict[str, Any], color: str) -> None:
    """One line naming this color's worst opening panic point, if any."""
    rows = (summary.get("opening_lines") or {}).get(color) or []
    if not rows:
        return
    row = rows[0]
    label = row.get("name") or row.get("eco") or row.get("line_san")
    trig = row.get("trigger")
    if trig:
        print(f"    opening: {label} ({row['n_games']} games) — "
              f"you go wrong after {trig['san']} "
              f"{trig['n_errors']}/{trig['n_after']} times")
    else:
        print(f"    opening: {label} ({row['n_games']} games) — no opponent move "
              f"faced >={aggregate.MIN_TRIGGER_N}x stands out; no panic point named")


def _print_report(summary, out_path, size, snap_path, *, verbose: bool) -> None:
    meta = summary["meta"]
    print(f"patterns: {meta['games']} games "
          f"({meta['games_analyzed']} analyzed, {meta['user_moves']} user moves)")
    for color in ("white", "black"):
        lc = summary["loss_causes"][color]
        n = lc["n_losses"]
        if n:
            # abandoned and flagged are reported apart everywhere else, so the
            # console banner may not re-merge them
            raw = lc.get("raw_causes") or {}
            flagged = raw.get("timeout", 0) + raw.get("timevsinsufficient", 0)
            abandoned = (lc.get("abandoned_share") or {}).get("n", 0)
            print(f"  {color}: {n} losses, {flagged / n:.0%} flagged, "
                  f"{abandoned / n:.0%} abandoned")
        for leak in summary["top_leaks"][color]:
            print(f"    leak: {leak['title']} (n={leak['n']})")
        _print_panic_point(summary, color)
    for leak in summary["top_leaks"].get("global") or []:
        print(f"  both colors: {leak['title']} (n={leak['n']})")
    if summary.get("trend"):
        t = summary["trend"]
        print(f"  trend baseline {t['baseline_date']} "
              f"({t['games_since_baseline']} games since)")
    if meta.get("sections_suppressed") and verbose:
        for s in meta["sections_suppressed"]:
            print(f"  suppressed: {s}")
    print(f"wrote {paths.rel(out_path) if hasattr(out_path, 'parent') else out_path} "
          f"({size / 1024:.1f} KB)")
    if snap_path:
        print(f"snapshot {paths.rel(snap_path)}")
