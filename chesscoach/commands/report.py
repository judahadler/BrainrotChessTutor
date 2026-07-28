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
#: below this many immediate rematches the "record" is noise, so it isn't printed.
MIN_REMATCH_N = 5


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


def plural(n: Any, one: str, many: str | None = None) -> str:
    """``1 loss`` / ``3 losses`` — "1 losses" is the tell of a generated report.

    >>> plural(1, "loss", "losses"), plural(3, "loss", "losses")
    ('1 loss', '3 losses')
    >>> plural(1, "game"), plural(0, "game")
    ('1 game', '0 games')
    """
    return f"{n} {one}" if n == 1 else f"{n} {many or one + 's'}"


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
        out += [f"### As {color} — {plural(c['n_losses'], 'loss', 'losses')} in "
                f"{plural(c['n_games'], 'game')} "
                f"({pct((c.get('loss_share_of_games') or {}).get('rate'))})", ""]
        rows = [[LOSS_LABELS.get(k, k), str(v["n"]), pct(v["rate"])]
                for k, v in (c.get("buckets") or {}).items()]
        out += table(["cause", "n", "share of losses"], rows)
        # the two halves of "the clock ended it" are different problems with
        # different fixes, so they are never summed into one headline
        ab = c.get("abandoned_share") or {}
        raw = c.get("raw_causes") or {}
        flagged_n = int(raw.get("timeout", 0)) + int(raw.get("timevsinsufficient", 0))
        n_losses = c["n_losses"]
        out.append(
            f"**Clock-ended losses as {color}, split** (counted across ALL games): "
            f"**{flagged_n}/{n_losses} ({pct(flagged_n / n_losses if n_losses else None)}) "
            f"ran out of time** while you were still playing; "
            f"**{ab.get('n', 0)}/{n_losses} ({pct(ab.get('rate'))}) were abandoned** — "
            "you left the board. Only the first is time management."
        )
        if (ab.get("rate") or 0) >= 0.10:
            out += ["", f"⚠ Abandonment is {pct(ab['rate'])} of your losses as {color}. "
                        "No drill fixes that one: finish the games you start."]
        fs = c.get("flag_share") or {}
        if fs.get("d"):
            out += ["", f"Eval split when flagged (from the {fs['d']} engine-analyzed "
                        f"losses): see table above."]
        if (c.get("buckets") or {}).get("loss_unanalyzed"):
            raw = ", ".join(f"{k} {v}" for k, v in (c.get("raw_causes") or {}).items())
            out += ["", f"Raw chess.com causes (all "
                        f"{plural(c['n_losses'], 'loss', 'losses')}, "
                        f"no engine needed): {raw}. "
                        f"{plural(c['n_losses'] - c['n_losses_analyzed'], 'loss', 'losses')} "
                        "not analyzed, so their bucket is unknown."]
        out.append("")
    return out


def leak_rate_cell(leak: dict[str, Any]) -> str:
    """Render a leak's ``rate`` **with its unit**, which differs per leak family.

    The same bare number meant three different things depending on the leak —
    5.26 blunders per 100 moves, a 0.82 *share* of losses, 3.4 *seconds* burned
    on a repertoire node — and printing them all as ``rate=…`` invited the
    reader to compare them. Each family now says what it is.
    """
    lid = str(leak.get("leak_id") or "")
    r = leak.get("rate")
    if r is None:
        return "rate=" + DASH
    if lid.startswith(("abandonment_", "clock_flagging_")):
        return f"share={pct(r)} of your losses"
    if lid == "conversion":
        return f"conversion={pct(r)} of won positions"
    if lid == "session_tilt":
        return f"score={pct(r)} from there on"
    if lid == "premove_discipline":
        return f"rate={num(r, 2)}/100 premoves"
    if lid.startswith("time_sink_"):
        return f"cost={secs(r)} on the next move"
    if lid.startswith("cat_"):
        return f"rate={num(r, 2)}/100 moves"
    return f"rate={num(r, 3)}"


def _leak_lines(leaks: list[dict[str, Any]]) -> list[str]:
    out: list[str] = []
    for i, leak in enumerate(leaks, 1):
        bits = [f"n={leak.get('n')}", leak_rate_cell(leak)]
        if leak.get("punish_rate") is not None:
            bits.append(f"punished={pct(leak['punish_rate'])}")
        if leak.get("peer_multiple") is not None:
            bits.append(f"vs opposition={num(leak['peer_multiple'])}x")
        out += [f"**{i}. {leak.get('title')}** — {', '.join(bits)}", ""]
        out += _leak_detail(leak)
        drills = leak.get("drill_categories") or []
        out += [f"> Habit: {leak.get('habit')}",
                "",
                (f"Drill categories: `{'`, `'.join(drills)}`" if drills
                 else "Drill categories: none — this one is a decision, not a skill")
                + f"  ·  id: `{leak.get('leak_id')}`",
                ""]
    return out


def _leak_detail(leak: dict[str, Any]) -> list[str]:
    """One extra sentence for the leaks whose number needs a caveat or a split."""
    lid = str(leak.get("leak_id") or "")
    d = leak.get("detail") or {}
    if lid.startswith("clock_flagging_"):
        n_an = d.get("eval_split_from_analyzed_losses") or 0
        if not n_an:
            return []
        return [f"Of the {n_an} flagged losses that were engine-analyzed: "
                f"{d.get('flagged_losing', 0)} were already losing, "
                f"{d.get('flagged_equal', 0)} equal, "
                f"{d.get('flagged_ahead_or_winning', 0)} better or winning.", ""]
    if lid == "conversion":
        clk = d.get("avg_clock_at_plus3_seconds")
        m10 = d.get("move10_clock_ahead_score") or {}
        parts = [f"Won {d.get('won', 0)} of {d.get('reached_plus3', 0)} positions "
                 f"that reached +3.00."]
        if clk is not None:
            parts.append(f"Average clock when you first got there: {secs(clk)} "
                         f"(n={d.get('avg_clock_at_plus3_n', 0)}).")
        scores = [f"{c} {pct(v, 1)}" for c, v in m10.items() if v is not None]
        if scores:
            parts.append("Score when ahead on the clock at move 10, by color: "
                         + ", ".join(scores) + ".")
        return [" ".join(parts), ""]
    return []


def _leaks(summary: dict[str, Any]) -> list[str]:
    out = ["## Top leaks", ""]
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
           f"{plural(s['n_sessions'], 'session')} over {plural(s['n_games'], 'game')} "
           f"(gap ≥ {s.get('gap_seconds', 1200) // 60} min starts a new one; "
           f"avg {s.get('avg_games_per_session')} games/session).", ""]
    out += table(["game # in session", "n games", "score", "blunders/100 moves", "n moves"],
                 [[b["bucket"], str(b["n_games"]), pct(b["score"], 1),
                   num(b["blunder_rate_per_100_moves"], 2), str(b["n_user_moves"])]
                  for b in s.get("by_index_in_session") or []])
    al, aw, rm = s.get("after_loss") or {}, s.get("after_win") or {}, s.get("rematch") or {}
    out += [f"- after a loss: score {pct(al.get('score'), 1)} (n={al.get('n', 0)})  ·  "
            f"after a win: score {pct(aw.get('score'), 1)} (n={aw.get('n', 0)})"]
    # a rematch "record" off two games is a coin flip with a percent sign on it
    if (rm.get("n") or 0) >= MIN_REMATCH_N:
        out += [f"- immediate rematches: {rm.get('wins', 0)}W-{rm.get('losses', 0)}L-"
                f"{rm.get('draws', 0)}D, score {pct(rm.get('score'), 1)} (n={rm.get('n', 0)})"]
    elif rm.get("n"):
        out += [f"- immediate rematches: only {plural(rm['n'], 'game')} — "
                "not enough to report a record."]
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
        "  - caveat: premoved moves are mostly forced recaptures, so this gap is "
        "**selection, not safety** — the easy moves are the ones you premove.",
        f"- unsafe premoves: {rate_cell(p.get('unsafe_premove_rate'), 1)} of premoves — "
        f"{p.get('unsafe_premove_definition', '')}",
        f"- time you could have premoved away: the "
        f"{num(mp.get('total_seconds'), 1)}s over {mp.get('n', 0)} forced moves "
        "counted under **Clock → forced moves** above is the same seconds, "
        "seen from the premove side.",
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


def _line_sentence(color: str, row: dict[str, Any], min_trigger_n: int = 5) -> str:
    """One narrated sentence for an ``opening_lines`` entry.

    The user asked for prose, not another table: "you typically play X, but you
    panic when they play abc — N times". Everything in the sentence is a stored
    count; nothing is rounded into a claim the data doesn't carry.
    """
    label = row.get("name") or row.get("eco") or "this line"
    bits = [f"As {color} you play the **{label}**"]
    if row.get("eco") and row.get("name"):
        bits[0] += f" ({row['eco']})"
    tail = f" ({plural(row['n_games'], 'game')}"
    if row.get("score") is not None:
        tail += f", scoring {pct(row['score'])}"
    bits.append(tail + ").")
    trig = row.get("trigger")
    if trig:
        # n_after is the games in which the opponent actually played the trigger,
        # which is often fewer than n_games — saying "4 of 30" there would be a
        # different (and wrong) claim, so the denominator is spelled out.
        where = ("" if trig["n_after"] >= row["n_games"]
                 else f" — {trig['n_after']} of those games")
        bits.append(
            f" Your trouble starts when they play **{trig['san']}**{where}: "
            f"you've gone wrong within the next few moves "
            f"{trig['n_errors']} of {trig['n_after']} times "
            f"({pct(trig['error_rate'])})."
        )
        urls = trig.get("example_urls") or []
    elif not row.get("n_errors"):
        bits.append(
            " No panic point here: you don't go wrong within a few moves of "
            "this line in any of these games."
        )
        urls = []
    else:
        bits.append(
            f" You go wrong within a few moves of leaving this line in "
            f"{row['n_errors']} of {row['n_games']} games, but no single opponent "
            f"move you faced {min_trigger_n}+ times explains it — so none is named."
        )
        urls = row.get("example_urls") or []
    if urls:
        links = ", ".join(f"[game {i + 1}]({u})" for i, u in enumerate(urls[:3]))
        bits.append(f" Example games: {links}.")
    return "".join(bits)


def _opening_lines(summary: dict[str, Any]) -> list[str]:
    """The narrative "Your openings" subsection — sentences first, table after."""
    o = summary.get("opening_lines") or {}
    min_trigger_n = o.get("min_trigger_n", 5)
    rows_by_color = {c: (o.get(c) or []) for c in COLORS}
    if not any(rows_by_color.values()):
        return []
    window = o.get("error_window_plies", 8)
    out = [
        "## Your openings", "",
        f"Your own most-played lines (≥ {o.get('min_games', 5)} games), worst first. "
        f"A *panic point* is the opponent move after which your own mistake/blunder "
        f"rate over the next {window} plies is highest; it is only named when you "
        f"faced it at least {o.get('min_trigger_n', 5)} times.", "",
    ]
    for color in COLORS:
        rows = rows_by_color[color]
        if not rows:
            out += [f"*No {color} line reached {o.get('min_games', 5)} games.*", ""]
            continue
        for row in rows:
            out += [f"- {_line_sentence(color, row, min_trigger_n)}", ""]
    table_rows = []
    for color in COLORS:
        for row in rows_by_color[color]:
            trig = row.get("trigger") or {}
            table_rows.append([
                color, f"`{row['line_san']}`", row.get("eco") or DASH,
                str(row["n_games"]), pct(row.get("score"), 1),
                secs(row.get("avg_clock_after")),
                trig.get("san") or DASH,
                (f"{trig['n_errors']}/{trig['n_after']} ({pct(trig['error_rate'])})"
                 if trig else DASH),
            ])
    out += table(["color", "line", "eco", "games", "score", "clock after line",
                  "panic point", "went wrong"], table_rows)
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
    lines += _opening_lines(summary)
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
