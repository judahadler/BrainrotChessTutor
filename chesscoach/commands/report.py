"""``python -m chesscoach report`` — deterministic markdown coach report.

Reads ``data/patterns/summary.json`` (and the history snapshots for the trend
block) and writes ``data/reports/coach-report.md``. No LLM prose: tables and
terse sentences, with an ``n`` beside every number. Claude narrates on top of
this file; it never has to re-derive a figure from it.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any, Sequence

from .. import paths
from ..jsonio import read_json

COLORS = ("white", "black")
DASH = "—"


def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--out", default=None,
                        help="output path (default data/reports/coach-report.md)")
    parser.add_argument("--summary", default=None, help="override summary.json path")


# ------------------------------------------------------------------ formatting


def pct(value: Any, nd: int = 0) -> str:
    if value is None:
        return DASH
    return f"{float(value) * 100:.{nd}f}%"


def num(value: Any, nd: int = 2) -> str:
    if value is None:
        return DASH
    return f"{float(value):.{nd}f}"


def secs(value: Any) -> str:
    return DASH if value is None else f"{float(value):.1f}s"


def signed(value: Any, nd: int = 1) -> str:
    if value is None:
        return DASH
    return f"{float(value):+.{nd}f}"


def rate_cell(r: dict[str, Any] | None, nd: int = 0) -> str:
    """``45% (9/20)`` — a rate never appears without its n."""
    if not r or r.get("rate") is None:
        return DASH
    return f"{pct(r['rate'], nd)} ({r['n']}/{r['d']})"


def esc(cell: Any) -> str:
    """Escape pipes so a cell can never break out of its markdown column."""
    return str(cell).replace("|", "\\|")


def table(headers: Sequence[str], rows: Sequence[Sequence[str]]) -> list[str]:
    if not rows:
        return []
    out = ["| " + " | ".join(esc(h) for h in headers) + " |",
           "|" + "|".join("---" for _ in headers) + "|"]
    out += ["| " + " | ".join(esc(c) for c in row) + " |" for row in rows]
    out.append("")
    return out


# ------------------------------------------------------------------- sections


def _header(summary: dict[str, Any]) -> list[str]:
    m = summary.get("meta", {})
    dr = m.get("date_range") or {}
    return [
        f"# Coach report — {m.get('username') or 'unknown'}",
        "",
        f"- generated: `{m.get('generated_at') or '?'}`",
        f"- games: **{m.get('games', 0)}** ({m.get('games_analyzed', 0)} engine-analyzed, "
        f"{m.get('user_moves', 0)} of your moves)",
        f"- range: {dr.get('from') or '?'} → {dr.get('to') or '?'}"
        f"  ·  colors: white {m.get('by_color', {}).get('white', 0)} / "
        f"black {m.get('by_color', {}).get('black', 0)}",
        f"- rating band: {m.get('rating_band')}  ·  time controls: "
        f"{', '.join(m.get('time_controls') or []) or '?'}",
        f"- engine: `{m.get('engine') or 'not analyzed'}`",
        "",
    ]


def _trend(summary: dict[str, Any], n_snapshots: int) -> list[str]:
    t = summary.get("trend")
    if not t or n_snapshots < 2:
        return []
    out = ["## Trend — did the last targets move?", "",
           f"Baseline snapshot `{t.get('baseline_date')}` "
           f"({t.get('baseline_games')} games). "
           f"{t.get('games_since_baseline', 0)} games played since.", ""]
    rows = []
    for color in (*COLORS, "global"):
        for leak in (t.get("leaks") or {}).get(color, []):
            basis = {"since_baseline": "games since baseline",
                     "overall": "ALL games (not isolated to games since baseline)",
                     "not_measured": "no longer measurable"}.get(leak.get("basis"), "?")
            delta = leak.get("delta")
            arrow = DASH
            if delta is not None:
                arrow = "better ↓" if delta < 0 else ("worse ↑" if delta > 0 else "flat")
            rows.append([
                color, leak.get("title") or leak.get("leak_id"),
                num(leak.get("baseline_rate"), 3),
                num(leak.get("current_rate"), 3),
                f"{signed(delta, 3)} {arrow}" if delta is not None else DASH,
                f"n={leak.get('current_n') or 0}", basis,
            ])
    out += table(["color", "leak", "then", "now", "delta", "n", "measured on"], rows)
    if not rows:
        out += ["No leaks were targeted in the baseline snapshot.", ""]
    return out


def _sufficiency(summary: dict[str, Any]) -> list[str]:
    m = summary.get("meta", {})
    suppressed = m.get("sections_suppressed") or []
    if m.get("games", 0) >= 100 and not suppressed:
        return []
    out = ["> **Data sufficiency warning**", ">"]
    if m.get("games", 0) < 100:
        out.append(f"> - only {m.get('games', 0)} games indexed "
                   f"({m.get('games_analyzed', 0)} analyzed); rates below are noisy. "
                   "100+ games makes them worth acting on.")
    for s in suppressed:
        out.append(f"> - suppressed: {s}")
    out.append("")
    return out


LOSS_LABELS = {
    "checkmated": "checkmated",
    "resigned_lost": "resigned (was lost, ≤ -3.00)",
    "resigned_notlost": "resigned (was NOT lost)",
    "flagged_losing": "flagged while losing (≤ -1.00)",
    "flagged_equal": "flagged while equal (|eval| < 1.00)",
    "flagged_better": "flagged while better (+1.00 … +2.99)",
    "flagged_winning": "flagged while winning (≥ +3.00)",
    "loss_unanalyzed": "not engine-analyzed",
    "other": "other",
}


def _loss_causes(summary: dict[str, Any]) -> list[str]:
    lc = summary.get("loss_causes") or {}
    out = ["## Why you lose", "",
           f"Population: {lc.get('population', 'all indexed games')}.", ""]
    for color in COLORS:
        c = lc.get(color) or {}
        if not c.get("n_losses"):
            out += [f"### As {color}", "", "No losses recorded.", ""]
            continue
        out += [f"### As {color} — {c['n_losses']} losses in {c['n_games']} games "
                f"({pct((c.get('loss_share_of_games') or {}).get('rate'))})", ""]
        rows = [[LOSS_LABELS.get(k, k), str(v["n"]), pct(v["rate"])]
                for k, v in (c.get("buckets") or {}).items()]
        out += table(["cause", "n", "share of losses"], rows)
        out.append(f"**The clock ended {rate_cell(c.get('clock_share_raw'))} of your "
                   f"losses as {color}** (timeout + abandoned, counted across ALL games).")
        ab = c.get("abandoned_share") or {}
        if (ab.get("rate") or 0) >= 0.10:
            out += ["", f"⚠ {ab['n']} of those ({pct(ab['rate'])} of losses) were "
                        "**abandoned** games — leaving counts as a loss on the clock."]
        fs = c.get("flag_share") or {}
        if fs.get("d"):
            out += ["", f"Eval split when flagged (from the {fs['d']} engine-analyzed "
                        f"losses): see table above."]
        if (c.get("buckets") or {}).get("loss_unanalyzed"):
            raw = ", ".join(f"{k} {v}" for k, v in (c.get("raw_causes") or {}).items())
            out += ["", f"Raw chess.com causes (all {c['n_losses']} losses, "
                        f"no engine needed): {raw}. "
                        f"{c['n_losses'] - c['n_losses_analyzed']} loss(es) are not "
                        "analyzed, so their bucket is unknown."]
        out.append("")
    return out


def _leak_lines(leaks: list[dict[str, Any]]) -> list[str]:
    out: list[str] = []
    for i, leak in enumerate(leaks, 1):
        bits = [f"n={leak.get('n')}", f"rate={num(leak.get('rate'), 3)}"]
        if leak.get("punish_rate") is not None:
            bits.append(f"punished={pct(leak['punish_rate'])}")
        if leak.get("peer_multiple") is not None:
            bits.append(f"vs opposition={num(leak['peer_multiple'])}x")
        out += [f"**{i}. {leak.get('title')}** — {', '.join(bits)}",
                "",
                f"> Habit: {leak.get('habit')}",
                "",
                f"Drill categories: `{'`, `'.join(leak.get('drill_categories') or [])}`  ·  "
                f"id: `{leak.get('leak_id')}`",
                ""]
    return out


def _leaks(summary: dict[str, Any]) -> list[str]:
    out = ["## Top 3 leaks", ""]
    top = summary.get("top_leaks") or {}
    for color in COLORS:
        leaks = top.get(color) or []
        out += [f"### As {color}", ""]
        if not leaks:
            out += ["Not enough data to name a leak.", ""]
            continue
        out += _leak_lines(leaks)
    # colorless leaks (session tilt, premove discipline) are measured over the
    # whole dataset, so they get their own subsection instead of being printed
    # once per color with identical numbers
    glob = top.get("global") or []
    if glob:
        out += ["### Across both colors", "",
                "Measured over every game, not per color.", ""]
        out += _leak_lines(glob)
    return out


def _time(summary: dict[str, Any]) -> list[str]:
    tu = summary.get("time_usage") or {}
    if not tu.get("n_games"):
        return []
    out = ["## Clock", "", f"Population: analyzed games (n={tu['n_games']}).", ""]
    curve = tu.get("per_move_curve") or []
    out += table(["moves", "median seconds/move", "n plies"],
                 [[c["bucket"], secs(c["median_elapsed"]), str(c["n"])] for c in curve])
    diff = tu.get("clock_diff_curve") or []
    if diff:
        out += ["Clock differential (you minus opponent, once you have both made "
                "that many moves). Split by color: white's opening moves are "
                "pre-decided and black's are reactions, so the two colors are not "
                "comparable and the pooled median averages them away.", ""]
        out += table(["by move", "as white", "n", "as black", "n", "pooled"],
                     [[str(d["move"]),
                       signed(((d.get("by_color") or {}).get("white") or {}).get("median_diff")),
                       str(((d.get("by_color") or {}).get("white") or {}).get("n", 0)),
                       signed(((d.get("by_color") or {}).get("black") or {}).get("median_diff")),
                       str(((d.get("by_color") or {}).get("black") or {}).get("n", 0)),
                       signed(d["median_diff"])] for d in diff])
    m10 = tu.get("move10_diff_vs_result") or {}
    if m10:
        out += ["Result by move-10 clock (per color — being ahead on the clock at "
                "move 10 is mostly a function of playing white):", ""]
        rows = []
        for color in (*COLORS, None):
            src = m10 if color is None else ((m10.get("by_color") or {}).get(color) or {})
            for label, key in (("clock ahead", "clock_ahead"), ("clock behind", "clock_behind")):
                blk = src.get(key) or {}
                rows.append([color or "pooled", label, pct(blk.get("score"), 1),
                             pct(blk.get("win_rate"), 1), str(blk.get("n", 0))])
        out += table(["as", "at move 10", "score", "win rate", "n games"], rows)
    sinks = tu.get("time_sinks") or []
    if sinks:
        out += ["Time sinks (repertoire holes — where the next move costs you most):", ""]
        out += table(["line", "median next move", "worst", "n games", "usual reply"],
                     [[f"`{s['node_san_line']}`", secs(s["median_next_elapsed"]),
                       secs(s["max_next_elapsed"]), str(s["n_games"]), s["common_next_san"]]
                      for s in sinks])
    fw = tu.get("forced_move_waste") or {}
    if fw.get("n_forced_moves"):
        out += [f"Forced moves ({fw['definition']}): "
                f"**{num(fw.get('total_seconds'), 1)}s** wasted over {fw.get('n')} moves "
                f"(avg {secs(fw.get('avg_seconds'))}), out of "
                f"{fw['n_forced_moves']} forced moves total.", ""]
    return out


def _sessions(summary: dict[str, Any]) -> list[str]:
    s = summary.get("sessions") or {}
    if not s.get("n_games"):
        return []
    out = ["## Sessions & tilt", "",
           f"{s['n_sessions']} sessions over {s['n_games']} games "
           f"(gap ≥ {s.get('gap_seconds', 1200) // 60} min starts a new one; "
           f"avg {s.get('avg_games_per_session')} games/session).", ""]
    out += table(["game # in session", "n games", "score", "blunders/100 moves", "n moves"],
                 [[b["bucket"], str(b["n_games"]), pct(b["score"], 1),
                   num(b["blunder_rate_per_100_moves"], 2), str(b["n_user_moves"])]
                  for b in s.get("by_index_in_session") or []])
    al, aw, rm = s.get("after_loss") or {}, s.get("after_win") or {}, s.get("rematch") or {}
    out += [f"- after a loss: score {pct(al.get('score'), 1)} (n={al.get('n', 0)})  ·  "
            f"after a win: score {pct(aw.get('score'), 1)} (n={aw.get('n', 0)})",
            f"- immediate rematches: {rm.get('wins', 0)}W-{rm.get('losses', 0)}L-"
            f"{rm.get('draws', 0)}D, score {pct(rm.get('score'), 1)} (n={rm.get('n', 0)})"]
    stop = s.get("stop_rule")
    out += [f"- **stop rule: {stop['rule']}**" if stop
            else "- stop rule: not derivable (needs 30+ games and a tail that scores "
                 "materially below your own early-session baseline)", ""]
    return out


def _premoves(summary: dict[str, Any]) -> list[str]:
    p = summary.get("premoves") or {}
    if not p.get("n_user_moves"):
        return []
    mp = p.get("missed_premove_time_wasted") or {}
    return [
        "## Premoves", "",
        f"- premove rate: {rate_cell(p.get('rate'), 1)} of your moves",
        f"- premove blunder rate: {rate_cell(p.get('premove_blunder_rate'), 1)} "
        f"vs non-premove {rate_cell(p.get('non_premove_blunder_rate'), 1)}",
        f"- unsafe premoves: {rate_cell(p.get('unsafe_premove_rate'), 1)} of premoves — "
        f"{p.get('unsafe_premove_definition', '')}",
        f"- time burned on moves you could have premoved: "
        f"{num(mp.get('total_seconds'), 1)}s over {mp.get('n', 0)} moves "
        f"(avg {secs(mp.get('avg_seconds'))})",
        "",
    ]


def _categories(summary: dict[str, Any]) -> list[str]:
    c = summary.get("categories") or {}
    out = ["## Mistake categories", "",
           f"Only tags with n ≥ {c.get('min_n', 20)} are shown "
           "(tier-2 confirmed mistakes and blunders).", ""]
    any_rows = False
    for color in COLORS:
        rows = c.get(color) or []
        moves = (c.get("n_user_moves") or {}).get(color, 0)
        out += [f"### As {color} ({moves} moves)", ""]
        if not rows:
            dropped = (c.get("suppressed_below_min_n") or {}).get(color) or []
            out += [f"No tag reached n ≥ {c.get('min_n', 20)}."
                    + (f" Below support: " + ", ".join(f"{d['tag']} (n={d['n']})"
                                                       for d in dropped[:6]) if dropped else ""),
                    ""]
            continue
        any_rows = True
        out += table(["tag", "n", "per 100 moves", "punished", "vs opposition"],
                     [[r["tag"], str(r["n"]), num(r["rate_per_100_moves"], 2),
                       pct(r["punish_rate"], 1),
                       (f"{num(r['peer_multiple'])}x" if r.get("peer_multiple") is not None
                        else f"{DASH} (peer n={r.get('peer_n', 0)})")]
                      for r in rows])
    if not any_rows:
        out += ["_Play more games (or analyze more) before trusting category rates._", ""]
    return out


def _openings(summary: dict[str, Any]) -> list[str]:
    o = summary.get("openings") or {}
    out = ["## Your opening tree", "",
           f"Nodes with ≥ {o.get('min_games', 5)} games, worst score first.", ""]
    for color in COLORS:
        rows = o.get(color) or []
        depth = (o.get("depth_plies") or {}).get(color)
        out += [f"### As {color}" + (f" (first {depth} plies)" if depth else ""), ""]
        if not rows:
            out += ["No line reached the minimum game count.", ""]
            continue
        out += table(["line", "eco", "games", "score", "clock on reaching",
                      "blunders/game, plies 9-16"],
                     [[f"`{r['node_san_line']}`", r.get("eco") or DASH, str(r["n_games"]),
                       pct(r["score"], 1), secs(r["avg_clock_to_reach"]),
                       num(r["post_book_blunder_rate"], 2)] for r in rows])
    return out


def _recurrence(summary: dict[str, Any]) -> list[str]:
    rows = summary.get("recurrence") or []
    if not rows:
        return []
    out = ["## Positions you keep getting wrong", "",
           "Same position (FEN fields 1-4) seen ≥ 3 times with ≥ 2 mistakes.", ""]
    out += table(["position (fen 1-4)", "seen", "errors", "move you keep playing", "example"],
                 [[f"`{r['fen_class']}`", str(r["n_seen"]), str(r["n_errors"]),
                   r.get("repeated_san") or DASH,
                   (f"[game]({r['example_game_urls'][0]})" if r.get("example_game_urls")
                    else DASH)] for r in rows])
    return out


def _conversion(summary: dict[str, Any]) -> list[str]:
    c = summary.get("conversion") or {}
    if not c:
        return []
    clk = c.get("avg_clock_at_plus3") or {}
    return [
        "## Conversion & defense", "",
        f"- won after reaching +3.00: {rate_cell(c.get('win_from_plus3'), 1)}",
        f"- saved (≥ draw) after reaching -3.00: {rate_cell(c.get('save_from_minus3'), 1)}",
        f"- average clock when you first reached +3.00: {secs(clk.get('seconds'))} "
        f"(n={clk.get('n', 0)})",
        "",
    ]


def _footer() -> list[str]:
    return [
        "---", "",
        "Every number above is engine- or rule-derived from your own games. "
        "Rates without an `n` do not exist in this file by design; where a section "
        "is missing, it did not clear its minimum support.", "",
    ]


# ----------------------------------------------------------------------- main


def render(summary: dict[str, Any], n_snapshots: int = 0) -> str:
    lines: list[str] = []
    lines += _header(summary)
    lines += _trend(summary, n_snapshots)
    lines += _sufficiency(summary)
    lines += _loss_causes(summary)
    lines += _leaks(summary)
    lines += _time(summary)
    lines += _sessions(summary)
    lines += _premoves(summary)
    lines += _categories(summary)
    lines += _openings(summary)
    lines += _recurrence(summary)
    lines += _conversion(summary)
    lines += _footer()
    return "\n".join(lines).rstrip() + "\n"


def main(args: argparse.Namespace) -> int:
    summary_path = Path(getattr(args, "summary", None) or paths.SUMMARY_PATH)
    summary = read_json(summary_path, default=None)
    if not summary:
        print(
            f"error: {paths.rel(summary_path)} not found.\n"
            "  run: python -m chesscoach patterns",
            file=sys.stderr,
        )
        return 2

    n_snapshots = 0
    if paths.PATTERNS_HISTORY_DIR.exists():
        n_snapshots = len(list(paths.PATTERNS_HISTORY_DIR.glob("*.json")))

    out_path = Path(getattr(args, "out", None) or paths.REPORT_PATH)
    paths.ensure_parent(out_path)
    text = render(summary, n_snapshots)
    out_path.write_text(text, encoding="utf-8")
    print(f"wrote {paths.rel(out_path)} ({len(text.splitlines())} lines, "
          f"{len(text) / 1024:.1f} KB)")
    if n_snapshots < 2:
        print("  (no trend block yet — needs 2 patterns snapshots)")
    return 0
