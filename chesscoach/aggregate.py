"""Pure aggregation helpers behind ``patterns`` (and read by ``report``).

Everything in here is deterministic and side-effect free: it takes the games
index plus the per-game analysis files and returns the ``summary.json`` dict
described in docs/SCHEMAS.md. No engine, no network, no writes.

Two populations are used, and every section says which one it drew from via its
``n``:

* **all indexed games** — ``loss_causes`` (raw buckets), ``sessions``.
* **analyzed games only** — everything engine- or clock-dependent
  (``time_usage``, ``premoves``, ``categories``, ``openings``, ``opening_lines``,
  ``recurrence``,
  ``conversion``).

Definitions chosen here (the schema left them open) are documented next to the
constant / function that implements them.
"""

from __future__ import annotations

import statistics
from collections import Counter, defaultdict
from typing import Any, Iterable, Sequence

from . import paths
from .evalutil import cp_scalar
from .jsonio import read_json

try:  # python-chess is a hard dep of the pipeline, but patterns degrades nicely
    import chess as _chess
except Exception:  # pragma: no cover
    _chess = None


# ------------------------------------------------------------------ constants

#: A category claim needs this many observations before we print a rate.
MIN_CATEGORY_N = 20
#: An opening-tree node needs this many games before it is reported.
MIN_OPENING_GAMES = 5
#: A time-sink node needs this many games.
MIN_SINK_GAMES = 5
#: Games gapped by less than this (seconds) belong to the same session.
SESSION_GAP_SECONDS = 20 * 60
#: Minimum games before we are willing to emit a stop rule at all.
MIN_STOP_RULE_GAMES = 30
#: How far the late-session tail must fall BELOW the same player's early-session
#: baseline before we call it tilt (see :func:`_stop_rule`).
STOP_RULE_MIN_DROP = 0.10
#: Games required on *each* side of the split (baseline and tail).
STOP_RULE_MIN_SIDE_N = 15
#: "resigned in a lost position" / "flagged while losing|winning" thresholds (cp, user POV).
RESIGN_LOST_CP = -300
FLAG_LOSING_CP = -100
FLAG_WINNING_CP = 300
FLAG_EQUAL_CP = 100
#: tier-2 multipv gap (cp, mover POV) at or above which a move counts as forced.
FORCED_GAP_CP = 300
#: seconds above which time spent on a forced move counts as wasted.
FORCED_WASTE_MIN_SECONDS = 1.0
#: opening-tree depth in plies (falls back to FALLBACK_DEPTH when too sparse).
OPENING_DEPTH = 8
FALLBACK_DEPTH = 6
#: recurrence thresholds
MIN_RECURRENCE_SEEN = 3
MIN_RECURRENCE_ERRORS = 2
MAX_RECURRENCE = 10
#: Impact scales for the *behavioural* leaks. These are not punish-rate leaks —
#: nobody has to punish an abandoned board — so they cannot borrow the tactical
#: formula (rate x punish_rate x severity). They are put on the same numeric
#: scale as it instead, so a dominant abandonment share genuinely outranks a
#: generic blunder rate rather than winning by a hard-coded promotion.
#: An abandoned loss is a guaranteed zero with no chess content in it at all,
#: which is why it carries the heavier per-unit weight.
ABANDON_IMPACT_SCALE = 400.0
FLAG_IMPACT_SCALE = 300.0
#: Flagging is discounted when the flagged losses were already lost positions:
#: then the clock is downstream of the blunders and shouldn't be leak #1.
FLAG_QUALITY_FLOOR = 0.30
#: conversion leak gate: needs this many +3 positions, below this win rate.
CONVERSION_MIN_N = 10
CONVERSION_MAX_RATE = 0.75
#: what a competent conversion rate would look like; the gap is the impact.
CONVERSION_TARGET = 0.90
CONVERSION_IMPACT_SCALE = 8.0

#: severities that count as "a blunder" for coarse rate comparisons (sessions,
#: premoves, post-book): tier-1 screens are included because those rates are
#: about *frequency of disaster*, not about labelling one position.
COARSE_BLUNDER = ("blunder", "blunder_screen")
#: severities that count as a mistake-or-worse for tier-2 category claims.
CATEGORY_SEVERITIES = ("mistake", "blunder")

#: severity weights used in the leak-impact score.
SEVERITY_WEIGHT = {"blunder": 1.0, "mistake": 0.55, "inaccuracy": 0.2}

#: pseudo-tag: "a tier-2 blunder, whatever it was tagged".
ANY_BLUNDER = "any_blunder"

COLORS = ("white", "black")

#: ``top_leaks`` key for leaks that are computed over the whole dataset and have
#: no color of their own (session tilt, premove discipline).
GLOBAL_LEAKS = "global"
#: How many colorless leaks the report is allowed to name.
MAX_GLOBAL_LEAKS = 3


# ------------------------------------------------------------------- tiny math


def rate(n: int, d: int, nd: int = 4) -> dict[str, Any]:
    """A rate that always carries its numerator and denominator."""
    return {"n": int(n), "d": int(d), "rate": (round(n / d, nd) if d else None)}


def _median(values: Sequence[float]) -> float | None:
    vals = [v for v in values if v is not None]
    return round(statistics.median(vals), 3) if vals else None


def _mean(values: Sequence[float]) -> float | None:
    vals = [v for v in values if v is not None]
    return round(statistics.fmean(vals), 3) if vals else None


def _score(games: Iterable[Any]) -> tuple[float | None, int]:
    """(score in [0,1], n) over ``Game`` objects or raw index entries; draw = 0.5."""
    pts = 0.0
    n = 0
    for g in games:
        rc = g.get("result_class") if isinstance(g, dict) else g.result
        if rc == "win":
            pts += 1.0
        elif rc == "draw":
            pts += 0.5
        elif rc != "loss":
            continue
        n += 1
    return (round(pts / n, 4) if n else None), n


# ------------------------------------------------------------------- dataset


class Game:
    """One indexed game plus its analysis file (if any)."""

    __slots__ = ("idx", "analysis", "plies", "user_plies", "color", "uuid")

    def __init__(self, idx: dict[str, Any], analysis: dict[str, Any] | None):
        self.idx = idx
        self.uuid = idx.get("uuid")
        self.color = (idx.get("user_color") or "white").lower()
        self.analysis = analysis
        self.plies: list[dict[str, Any]] = list((analysis or {}).get("plies") or [])
        for p in self.plies:
            if "is_user" not in p or p["is_user"] is None:
                p["is_user"] = (p.get("side") == self.color[0])
        self.user_plies = [p for p in self.plies if p.get("is_user")]

    # -- conveniences ------------------------------------------------------
    @property
    def analyzed(self) -> bool:
        return bool(self.plies)

    @property
    def result(self) -> str | None:
        return self.idx.get("result_class")

    @property
    def sign(self) -> int:
        """+1 if the user is white (white-POV evals are already user-POV)."""
        return 1 if self.color == "white" else -1

    def user_cp(self, ply: dict[str, Any], key: str = "eval_after") -> int | None:
        ev = ply.get(key)
        if not ev or (ev.get("cp") is None and ev.get("mate") is None):
            return None
        return cp_scalar(ev) * self.sign

    def final_user_cp(self) -> int | None:
        """Last available eval in the analysis file, from the user's POV."""
        for p in reversed(self.plies):
            for key in ("eval_after", "eval_before"):
                v = self.user_cp(p, key)
                if v is not None:
                    return v
        return None


def load_dataset(index: dict[str, Any] | None = None) -> list[Game]:
    """Load index + every available analysis file, oldest-first."""
    if index is None:
        index = read_json(paths.INDEX_PATH, default=None)
    if not index or not index.get("games"):
        return []
    games: list[Game] = []
    for entry in index["games"]:
        uuid = entry.get("uuid")
        analysis = None
        if uuid:
            path = paths.analysis_game_path(uuid)
            if path.exists():
                try:
                    analysis = read_json(path, default=None)
                except Exception:
                    analysis = None
        games.append(Game(entry, analysis))
    games.sort(key=lambda g: (g.idx.get("end_time") or 0, str(g.uuid)))
    return games


# ------------------------------------------------------------------ ply utils


def is_coarse_blunder(p: dict[str, Any]) -> bool:
    return p.get("severity") in COARSE_BLUNDER


def is_category_error(p: dict[str, Any]) -> bool:
    """tier-2-confirmed mistake or blunder (the only thing categories trust)."""
    return (p.get("tier") or 1) >= 2 and p.get("severity") in CATEGORY_SEVERITIES


def _clk_at(plies: Sequence[dict[str, Any]], move_number: int, user: bool) -> float | None:
    """``clk_after`` of the *move_number*-th move by the user / the opponent.

    Pairing discipline (this is the whole point of the helper): ``[%clk]`` is
    the time remaining **after** the move, so ``_clk_at(.., m, True)`` and
    ``_clk_at(.., m, False)`` are both "this side's clock once it has completed
    m moves, increment included". They sit one *ply* apart in game order, but
    they are like-for-like in the only unit that matters for a clock diff — the
    number of moves each side has paid for. A game where both players spend the
    same time per move therefore yields a diff of exactly 0 for either color.

    What this pairing does NOT remove is the structural white/black asymmetry
    (white's first moves are pre-decided, black's are reactions), which in real
    bullet is worth several seconds by move 15. That is a property of the color,
    not of the player, so every consumer below reports it **split by user
    color**; the pooled median would just average the two halves away.
    """
    for p in plies:
        if p.get("move_number") == move_number and bool(p.get("is_user")) == user:
            return p.get("clk_after")
    return None


def _board(fen: str | None):
    if not fen or _chess is None:
        return None
    try:
        return _chess.Board(fen)
    except Exception:
        return None


def _only_legal_move(fen: str | None) -> bool:
    b = _board(fen)
    if b is None:
        return False
    it = iter(b.legal_moves)
    if next(it, None) is None:
        return False
    return next(it, None) is None


def _multipv_gap_cp(p: dict[str, Any]) -> int | None:
    """top1 - top2 from the MOVER's point of view, in cp (mate folded)."""
    mv = p.get("multipv") or []
    if len(mv) < 2:
        return None
    sign = 1 if p.get("side") == "w" else -1
    try:
        a = cp_scalar(mv[0].get("eval")) * sign
        b = cp_scalar(mv[1].get("eval")) * sign
    except Exception:
        return None
    return a - b


def is_forced(p: dict[str, Any]) -> bool:
    """"Only move": one legal move, or a tier-2 multipv gap >= FORCED_GAP_CP."""
    gap = _multipv_gap_cp(p)
    if gap is not None and gap >= FORCED_GAP_CP:
        return True
    return _only_legal_move(p.get("fen_before"))


def _played_capture_or_check(p: dict[str, Any]) -> bool:
    """Was the move recorded on ply *p* a capture or a checking move?

    Reconstructed from the stored ``fen_before`` + ``uci`` (no engine). A ply we
    cannot rebuild (missing FEN, illegal/stale uci, python-chess unavailable)
    answers False — punishment has to be *shown*, never assumed.
    """
    b = _board(p.get("fen_before"))
    if b is None:
        return False
    try:
        mv = _chess.Move.from_uci(str(p.get("uci") or ""))
    except Exception:
        return False
    if mv not in b.legal_moves:
        return False
    return b.is_capture(mv) or b.gives_check(mv)


def punished(plies: Sequence[dict[str, Any]], i: int) -> bool:
    """Did the error at ``plies[i]`` actually cost the mover?

    docs/DESIGN.md metric 6 asks for "how often did opponents actually punish
    **within 2 moves**", so both branches look two opponent moves ahead — plies
    ``i+1`` and ``i+3`` — and the damage branch additionally requires the
    opponent to have *done something*:

    1. **Refutation played.** Either of the opponent's next two moves is the
       stored ``refutation_uci``. (Checking only the immediate reply missed
       every punishment that needed an in-between check or recapture.)
    2. **Punished in effect.** Within those same two opponent plies the opponent
       played a capture or a check, **and** the mover's win probability at ply
       ``i+2`` — or ``i+4`` when the game got that far — is still at or below
       ``wp_before - wp_drop/2``, i.e. less than half the damage was given back.
       The capture/check requirement is what stops a self-inflicted position the
       opponent never touched from counting as "the opponent punished me".

    A game that ends on the blunder can only be punished via branch 1: there is
    no later position to read.
    """
    p = plies[i]
    ref = p.get("refutation_uci")
    opp_plies = [plies[j] for j in (i + 1, i + 3) if j < len(plies)]
    if ref and any(q.get("uci") == ref for q in opp_plies):
        return True

    wpb, drop = p.get("wp_before"), p.get("wp_drop")
    if wpb is None or not drop:
        return False
    if not any(_played_capture_or_check(q) for q in opp_plies):
        return False
    # prefer the later look-ahead when the game reached it
    later = None
    for j in (i + 2, i + 4):
        if j < len(plies) and plies[j].get("wp_before") is not None:
            later = plies[j].get("wp_before")
    if later is None:
        return False
    return later <= wpb - 0.5 * drop + 1e-9


# =========================================================== section builders


def build_meta(games: Sequence[Game], cfg: dict[str, Any]) -> dict[str, Any]:
    analyzed = [g for g in games if g.analyzed]
    times = [g.idx.get("end_time") for g in games if g.idx.get("end_time")]
    engine = next((g.analysis.get("engine_id") for g in analyzed if g.analysis), None)
    user_plies = sum(len(g.user_plies) for g in analyzed)
    return {
        "username": cfg.get("display_username") or cfg.get("username") or "",
        "games": len(games),
        "games_analyzed": len(analyzed),
        "moves": sum(len(g.plies) for g in analyzed),
        "user_moves": user_plies,
        "date_range": {
            "from": _iso_day(min(times)) if times else None,
            "to": _iso_day(max(times)) if times else None,
        },
        "rating_band": cfg.get("rating_band"),
        "engine": engine,
        "time_controls": cfg.get("time_controls"),
        "by_color": {c: sum(1 for g in games if g.color == c) for c in COLORS},
    }


def _iso_day(epoch: int) -> str:
    from datetime import datetime, timezone

    return datetime.fromtimestamp(int(epoch), timezone.utc).strftime("%Y-%m-%d")


# ---------------------------------------------------------------- loss causes


LOSS_BUCKETS = (
    "checkmated",
    "resigned_lost",
    "resigned_notlost",
    "flagged_losing",
    "flagged_equal",
    "flagged_better",
    "flagged_winning",
    "loss_unanalyzed",
    "other",
)
#: buckets that mean "the clock, not the position, ended the game"
FLAG_BUCKETS = ("flagged_losing", "flagged_equal", "flagged_better", "flagged_winning")


def _loss_bucket(g: Game) -> str:
    cause = (g.idx.get("loss_cause") or "").lower()
    if cause in ("checkmated", "checkmate", "mated"):
        return "checkmated"
    cp = g.final_user_cp() if g.analyzed else None
    if cause in ("resigned", "resign"):
        if cp is None:
            return "loss_unanalyzed"
        return "resigned_lost" if cp <= RESIGN_LOST_CP else "resigned_notlost"
    if cause in ("timeout", "timevsinsufficient", "abandoned"):
        if cp is None:
            return "loss_unanalyzed"
        if cp <= FLAG_LOSING_CP:
            return "flagged_losing"
        if abs(cp) < FLAG_EQUAL_CP:
            return "flagged_equal"
        if cp >= FLAG_WINNING_CP:
            return "flagged_winning"
        return "flagged_better"  # +1.00 .. +2.99
    return "other"


def build_loss_causes(games: Sequence[Game]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for color in COLORS:
        colored = [g for g in games if g.color == color]
        losses = [g for g in colored if g.result == "loss"]
        raw = Counter((g.idx.get("loss_cause") or "unknown").lower() for g in losses)
        buckets = Counter(_loss_bucket(g) for g in losses)
        n = len(losses)
        n_analyzed = sum(1 for g in losses if g.analyzed)
        flagged = sum(buckets[b] for b in FLAG_BUCKETS)
        raw_clock = sum(v for k, v in raw.items()
                        if k in ("timeout", "timevsinsufficient", "abandoned"))
        out[color] = {
            "n_games": len(colored),
            "n_losses": n,
            "n_losses_analyzed": n_analyzed,
            "raw_causes": dict(sorted(raw.items())),
            "buckets": {b: rate(buckets[b], n) for b in LOSS_BUCKETS if buckets[b]},
            # eval split of flagged losses is only knowable for analyzed games
            "flag_share": rate(flagged, n_analyzed),
            # clock-ended losses (timeout + abandoned) known for ALL games from raw causes
            "clock_share_raw": rate(raw_clock, n),
            "abandoned_share": rate(raw.get("abandoned", 0), n),
            "loss_share_of_games": rate(n, len(colored)),
        }
    out["population"] = "all indexed games (bucket split needs analysis; see loss_unanalyzed)"
    return out


# ----------------------------------------------------------------- time usage

MOVE_BUCKETS = ((1, 5), (6, 10), (11, 15), (16, 20), (21, 25), (26, 30), (31, 35), (36, 999))
CLOCK_DIFF_MOVES = (5, 10, 15, 20, 25)


def _bucket_label(lo: int, hi: int) -> str:
    return f"{lo}+" if hi >= 999 else f"{lo}-{hi}"


def build_time_usage(games: Sequence[Game]) -> dict[str, Any]:
    analyzed = [g for g in games if g.analyzed]

    # per-move curve -------------------------------------------------------
    per_bucket: dict[str, list[float]] = defaultdict(list)
    for g in analyzed:
        for p in g.user_plies:
            e, mn = p.get("elapsed"), p.get("move_number")
            if e is None or mn is None:
                continue
            for lo, hi in MOVE_BUCKETS:
                if lo <= mn <= hi:
                    per_bucket[_bucket_label(lo, hi)].append(float(e))
                    break
    per_move_curve = [
        {"bucket": _bucket_label(lo, hi),
         "median_elapsed": _median(per_bucket[_bucket_label(lo, hi)]),
         "n": len(per_bucket[_bucket_label(lo, hi)])}
        for lo, hi in MOVE_BUCKETS
        if per_bucket[_bucket_label(lo, hi)]
    ]

    # clock differential curve --------------------------------------------
    # Reported per user color: see _clk_at — pooling the two colors cancels a
    # structural white/black gap against itself and hides both halves.
    clock_diff_curve = []
    for m in CLOCK_DIFF_MOVES:
        per_color: dict[str, list[float]] = {c: [] for c in COLORS}
        for g in analyzed:
            u, o = _clk_at(g.plies, m, True), _clk_at(g.plies, m, False)
            if u is not None and o is not None and g.color in per_color:
                per_color[g.color].append(float(u) - float(o))
        diffs = [d for c in COLORS for d in per_color[c]]
        if diffs:
            clock_diff_curve.append({
                "move": m,
                "median_diff": _median(diffs),
                "n": len(diffs),
                "by_color": {
                    c: {"median_diff": _median(per_color[c]), "n": len(per_color[c])}
                    for c in COLORS
                },
            })

    # time sinks -----------------------------------------------------------
    sinks: dict[tuple[int, str], list[float]] = defaultdict(list)
    sink_games: dict[tuple[int, str], set] = defaultdict(set)
    sink_next: dict[tuple[int, str], Counter] = defaultdict(Counter)
    for g in analyzed:
        sans = [p.get("san") or "?" for p in g.plies]
        for depth in range(8, 13):
            if len(g.plies) <= depth:
                break
            nxt = g.plies[depth]
            if not nxt.get("is_user") or nxt.get("elapsed") is None:
                continue
            key = (depth, " ".join(sans[:depth]))
            sinks[key].append(float(nxt["elapsed"]))
            sink_games[key].add(g.uuid)
            sink_next[key][nxt.get("san") or "?"] += 1
    ranked = sorted(
        (k for k in sinks if len(sink_games[k]) >= MIN_SINK_GAMES),
        key=lambda k: (-(_median(sinks[k]) or 0), -len(sink_games[k]), k[1]),
    )
    time_sinks, chosen_lines = [], []
    for depth, line in ranked:
        if any(line.startswith(c) or c.startswith(line) for c in chosen_lines):
            continue
        chosen_lines.append(line)
        k = (depth, line)
        time_sinks.append({
            "node_san_line": line,
            "depth_plies": depth,
            # the ply that follows an even-length prefix is white's, so a node's
            # user color falls straight out of its depth
            "user_color": "white" if depth % 2 == 0 else "black",
            "n_games": len(sink_games[k]),
            "median_next_elapsed": _median(sinks[k]),
            "max_next_elapsed": round(max(sinks[k]), 3),
            "common_next_san": sink_next[k].most_common(1)[0][0],
        })
        if len(time_sinks) >= 5:
            break

    # forced-move waste ----------------------------------------------------
    forced_n = 0
    waste = []
    for g in analyzed:
        for p in g.user_plies:
            e = p.get("elapsed")
            if e is None:
                continue
            if not is_forced(p):
                continue
            forced_n += 1
            if float(e) > FORCED_WASTE_MIN_SECONDS:
                waste.append(float(e))
    forced_move_waste = {
        "definition": (
            "user plies with only one legal move OR a tier-2 multipv gap "
            f">= {FORCED_GAP_CP}cp, where elapsed > {FORCED_WASTE_MIN_SECONDS}s"
        ),
        "n_forced_moves": forced_n,
        "n": len(waste),
        "total_seconds": round(sum(waste), 2),
        "avg_seconds": _mean(waste),
    }

    # move-10 clock differential vs result ---------------------------------
    # Same caveat as clock_diff_curve: "ahead at move 10" correlates hard with
    # playing white, so the pooled split silently compares white games to black
    # games. The per-color breakdown is the one that answers the question asked.
    ahead: list[dict] = []
    behind: list[dict] = []
    by_color: dict[str, dict[str, list[dict]]] = {c: {"ahead": [], "behind": []} for c in COLORS}
    for g in analyzed:
        u, o = _clk_at(g.plies, 10, True), _clk_at(g.plies, 10, False)
        if u is None or o is None:
            continue
        key = "ahead" if float(u) > float(o) else "behind"
        (ahead if key == "ahead" else behind).append(g.idx)
        if g.color in by_color:
            by_color[g.color][key].append(g.idx)

    def _split(entries):
        sc, n = _score(entries)
        wins = sum(1 for e in entries if e.get("result_class") == "win")
        return {"n": n, "score": sc, "win_rate": (round(wins / n, 4) if n else None)}

    move10 = {
        "clock_ahead": _split(ahead),
        "clock_behind": _split(behind),
        "by_color": {
            c: {"clock_ahead": _split(by_color[c]["ahead"]),
                "clock_behind": _split(by_color[c]["behind"])}
            for c in COLORS
        },
    }

    return {
        "population": "analyzed games only",
        "n_games": len(analyzed),
        "per_move_curve": per_move_curve,
        "clock_diff_curve": clock_diff_curve,
        "time_sinks": time_sinks,
        "forced_move_waste": forced_move_waste,
        "move10_diff_vs_result": move10,
    }


# ------------------------------------------------------------------- sessions


def assign_sessions(games: Sequence[Game]) -> list[tuple[int, int]]:
    """Return ``[(session_id, index_in_session)]`` parallel to *games*."""
    out, sid, idx, prev = [], 0, 0, None
    for g in games:
        t = g.idx.get("end_time") or 0
        if prev is None or (t - prev) >= SESSION_GAP_SECONDS:
            sid += 1
            idx = 1
        else:
            idx += 1
        out.append((sid, idx))
        prev = t
    return out


SESSION_INDEX_BUCKETS = ((1, 3), (4, 6), (7, 9), (10, 999))


def build_sessions(games: Sequence[Game]) -> dict[str, Any]:
    if not games:
        return {"population": "all indexed games", "n_sessions": 0, "by_index_in_session": []}
    tags = assign_sessions(games)
    n_sessions = len({s for s, _ in tags})

    by_bucket = []
    for lo, hi in SESSION_INDEX_BUCKETS:
        sel = [g for g, (_, i) in zip(games, tags) if lo <= i <= hi]
        sc, n = _score(sel)
        blunders = sum(1 for g in sel for p in g.user_plies if is_coarse_blunder(p))
        moves = sum(len(g.user_plies) for g in sel if g.analyzed)
        by_bucket.append({
            "bucket": _bucket_label(lo, hi),
            "n_games": n,
            "score": sc,
            "n_games_analyzed": sum(1 for g in sel if g.analyzed),
            "n_user_moves": moves,
            "blunders": blunders,
            "blunder_rate_per_100_moves": (round(100 * blunders / moves, 3) if moves else None),
        })

    after: dict[str, list[Game]] = {"win": [], "loss": [], "draw": []}
    rematch: list[Game] = []
    for k, (g, (sid, i)) in enumerate(zip(games, tags)):
        if i == 1:
            continue
        prev = games[k - 1]
        if prev.result in after:
            after[prev.result].append(g)
        if (prev.idx.get("opp_username") or "").casefold() == (
            g.idx.get("opp_username") or "\x00"
        ).casefold():
            rematch.append(g)

    def _blk(sel):
        sc, n = _score(sel)
        return {"n": n, "score": sc}

    rm_sc, rm_n = _score(rematch)
    rematch_block = {
        "n": rm_n,
        "score": rm_sc,
        "wins": sum(1 for g in rematch if g.result == "win"),
        "losses": sum(1 for g in rematch if g.result == "loss"),
        "draws": sum(1 for g in rematch if g.result == "draw"),
    }

    return {
        "population": "all indexed games",
        "gap_seconds": SESSION_GAP_SECONDS,
        "n_sessions": n_sessions,
        "n_games": len(games),
        "avg_games_per_session": round(len(games) / n_sessions, 2) if n_sessions else None,
        "by_index_in_session": by_bucket,
        "after_loss": _blk(after["loss"]),
        "after_win": _blk(after["win"]),
        "rematch": rematch_block,
        "stop_rule": _stop_rule(games, tags),
    }


def _stop_rule(games: Sequence[Game], tags: Sequence[tuple[int, int]]) -> dict[str, Any] | None:
    """Smallest session game-index k>=2 whose tail collapses *against this player*.

    The rule is deliberately **relative**, not absolute. An absolute cutoff
    ("expected score < 45%") fires for every player who is simply losing more
    than they win — a 20%-scoring beginner would be told to stop after game 1 of
    every session, which is not tilt, it is their rating. What "stop after game
    N" is supposed to detect is a *within-session* decline, so we compare:

    * baseline = score over the session games played **before** index k
    * tail     = score over the session games from index k onward

    and fire only when ``tail <= baseline - STOP_RULE_MIN_DROP`` with at least
    ``STOP_RULE_MIN_SIDE_N`` games on *both* sides (and >= MIN_STOP_RULE_GAMES
    overall). Twelve values of k are scanned, so the drop gate doubles as the
    multiple-comparisons guard: a flat player never clears it at any k. Among
    the k that do qualify we report the **largest** drop (ties: smallest k) —
    the first qualifying split is often a marginal one that names the wrong
    game. Returns null when nothing qualifies.
    """
    if len(games) < MIN_STOP_RULE_GAMES:
        return None
    best: dict[str, Any] | None = None
    for k in range(2, 13):
        tail = [g for g, (_, i) in zip(games, tags) if i >= k]
        early = [g for g, (_, i) in zip(games, tags) if i < k]
        sc, n = _score(tail)
        base_sc, base_n = _score(early)
        if n < STOP_RULE_MIN_SIDE_N or base_n < STOP_RULE_MIN_SIDE_N:
            continue
        if sc is None or base_sc is None:
            continue
        if sc > base_sc - STOP_RULE_MIN_DROP + 1e-9:
            continue
        drop = round(base_sc - sc, 4)
        if best is not None and drop <= best["drop"]:
            continue
        best = {
            "game_index": k,
            "n": n,
            "score_from_here": sc,
            "baseline_score": base_sc,
            "baseline_n": base_n,
            "drop": drop,
            "min_drop": STOP_RULE_MIN_DROP,
            "rule": (
                f"Stop after game {k - 1} of a session: you score "
                f"{round(base_sc * 100)}% over the first {k - 1} games "
                f"({base_n} of them) and {round(sc * 100)}% from game {k} "
                f"onward ({n} games)."
            ),
        }
    return best


# ------------------------------------------------------------------- premoves


def build_premoves(games: Sequence[Game]) -> dict[str, Any]:
    analyzed = [g for g in games if g.analyzed]
    total = pre = pre_bl = non_bl = unsafe = 0
    non_total = 0
    missed = []
    for g in analyzed:
        for p in g.user_plies:
            total += 1
            blunder = is_coarse_blunder(p)
            if p.get("premove"):
                pre += 1
                pre_bl += int(blunder)
                if _unsafe_premove(p):
                    unsafe += 1
            else:
                non_total += 1
                non_bl += int(blunder)
                e = p.get("elapsed")
                if e is not None and float(e) > FORCED_WASTE_MIN_SECONDS and is_forced(p):
                    missed.append(float(e))
    pre_rate = rate(pre, total)
    return {
        "population": "analyzed games only",
        "n_user_moves": total,
        "rate": pre_rate,
        "accuracy": (round(1 - pre_bl / pre, 4) if pre else None),
        "premove_blunders_n": pre_bl,
        "premove_blunder_rate": rate(pre_bl, pre),
        "non_premove_blunder_rate": rate(non_bl, non_total),
        "unsafe_premoves_n": unsafe,
        "unsafe_premove_rate": rate(unsafe, pre),
        "unsafe_premove_definition": (
            "a premoved user reply played either (a) while in check, or (b) with the "
            "premoved piece's from-square attacked by the opponent in that position "
            "(the opponent had a capture of the piece being premoved)"
        ),
        "missed_premove_time_wasted": {
            "definition": (
                "seconds burned (> 1s) on non-premoved forced/only moves — time a "
                "premove would have saved; overlaps time_usage.forced_move_waste"
            ),
            "n": len(missed),
            "total_seconds": round(sum(missed), 2),
            "avg_seconds": _mean(missed),
        },
    }


def _unsafe_premove(p: dict[str, Any]) -> bool:
    b = _board(p.get("fen_before"))
    if b is None:
        return False
    if b.is_check():
        return True
    uci = p.get("uci") or ""
    if len(uci) < 4 or _chess is None:
        return False
    try:
        from_sq = _chess.parse_square(uci[:2])
    except Exception:
        return False
    piece = b.piece_at(from_sq)
    if piece is None or piece.color != b.turn:
        return False
    return b.is_attacked_by(not b.turn, from_sq)


# ----------------------------------------------------------------- categories


def _tag_stats(plies_by_game: Sequence[tuple[Sequence[dict], dict]], *, user: bool):
    """Collect per-tag / per-severity counts. Returns (counts, punished, moves)."""
    counts: Counter = Counter()
    punish: Counter = Counter()
    sev_mix: dict[str, Counter] = defaultdict(Counter)
    moves = 0
    for plies, _meta in plies_by_game:
        for i, p in enumerate(plies):
            if bool(p.get("is_user")) != user:
                continue
            moves += 1
            if not is_category_error(p):
                continue
            sev = p.get("severity")
            keys = list(p.get("tags") or [])
            if sev == "blunder":
                keys.append(ANY_BLUNDER)
            was = punished(plies, i)
            for key in set(keys):
                counts[key] += 1
                sev_mix[key][sev] += 1
                punish[key] += int(was)
    return counts, punish, sev_mix, moves


def build_categories(games: Sequence[Game]) -> dict[str, Any]:
    out: dict[str, Any] = {"population": "analyzed games only, tier-2 confirmed errors",
                           "min_n": MIN_CATEGORY_N}
    suppressed: dict[str, list] = {}
    for color in COLORS:
        sel = [g for g in games if g.analyzed and g.color == color]
        counts, punish, sev_mix, moves = _tag_stats([(g.plies, g.idx) for g in sel], user=True)
        # Peer pool: opponents who were themselves playing *color*. Those live in
        # the games the user played as the OTHER color — comparing the user's
        # white play against opponents playing black would be comparing two
        # different games of chess (white and black do not blunder alike).
        peer_src = [g for g in games if g.analyzed and g.color != color]
        peer_counts, _pp, _ps, peer_moves = _tag_stats(
            [(g.plies, g.idx) for g in peer_src], user=False
        )
        rows, dropped = [], []
        for key, n in counts.most_common():
            tag = key
            row = {
                "tag": tag,
                "n": n,
                "rate_per_100_moves": (round(100 * n / moves, 3) if moves else None),
                "punish_rate": (round(punish[key] / n, 4) if n else None),
                "punished_n": punish[key],
                "severity_mix": dict(sorted(sev_mix[key].items())),
                "peer_multiple": None,
                "peer_n": peer_counts.get(key, 0),
            }
            pn = peer_counts.get(key, 0)
            if pn >= MIN_CATEGORY_N and peer_moves and moves:
                peer_rate = 100 * pn / peer_moves
                if peer_rate > 0:
                    row["peer_multiple"] = round((100 * n / moves) / peer_rate, 3)
            if n >= MIN_CATEGORY_N:
                rows.append(row)
            else:
                dropped.append({"tag": tag, "n": n})
        out[color] = rows
        suppressed[color] = dropped
        out.setdefault("n_user_moves", {})[color] = moves
        out.setdefault("n_opponent_moves", {})[color] = peer_moves
    out["suppressed_below_min_n"] = suppressed
    return out


# ------------------------------------------------------------------- openings


def build_openings(games: Sequence[Game]) -> dict[str, Any]:
    out: dict[str, Any] = {"population": "analyzed games only", "min_games": MIN_OPENING_GAMES}
    for color in COLORS:
        sel = [g for g in games if g.analyzed and g.color == color]
        depth = OPENING_DEPTH
        nodes = _opening_nodes(sel, depth)
        if not any(v["n_games"] >= MIN_OPENING_GAMES for v in nodes.values()):
            depth = FALLBACK_DEPTH
            nodes = _opening_nodes(sel, depth)
        rows = [v for v in nodes.values() if v["n_games"] >= MIN_OPENING_GAMES]
        rows.sort(key=lambda r: (-r["n_games"], r["node_san_line"]))
        rows = rows[:6]
        rows.sort(key=lambda r: ((r["score"] if r["score"] is not None else 1.0),
                                 -r["n_games"], r["node_san_line"]))
        out[color] = rows
        out.setdefault("depth_plies", {})[color] = depth
    return out


def _opening_nodes(sel: Sequence[Game], depth: int) -> dict[str, dict[str, Any]]:
    groups: dict[str, list[Game]] = defaultdict(list)
    for g in sel:
        if len(g.plies) < depth:
            continue
        line = " ".join((p.get("san") or "?") for p in g.plies[:depth])
        groups[line].append(g)
    nodes = {}
    for line, gs in groups.items():
        sc, n = _score(gs)
        clocks = []
        for g in gs:
            c = next((p.get("clk_after") for p in reversed(g.plies[:depth]) if p.get("is_user")
                      and p.get("clk_after") is not None), None)
            if c is not None:
                clocks.append(float(c))
        post = sum(
            1 for g in gs for p in g.user_plies
            if p.get("ply") is not None and depth < p["ply"] <= depth + 8 and is_coarse_blunder(p)
        )
        ecos = Counter(g.idx.get("eco") for g in gs if g.idx.get("eco"))
        nodes[line] = {
            "node_san_line": line,
            "eco": ecos.most_common(1)[0][0] if ecos else None,
            "n_games": len(gs),
            "score": sc,
            "score_n": n,
            "avg_clock_to_reach": _mean(clocks),
            "post_book_blunders": post,
            "post_book_blunder_rate": round(post / len(gs), 3),
        }
    return nodes


# -------------------------------------------------------------- opening lines
# docs/SCHEMAS.md "Addendum: pacing + opening context (2026-07-28b)".
#
# The user's complaint this answers: "drills feel random". A drill is not random
# when it can say *which of your openings* it came out of and *which opponent
# move* you keep panicking against. So on top of the plain opening tree we look,
# per high-traffic node, for the single opponent move after which the user's own
# error rate over the next few moves is highest — the "panic point".
#
# Everything here is a count over the user's own analyzed games. Nothing is
# inferred from theory, an opening book, or a rating peer group: if a line has
# fewer than MIN_OPENING_GAMES games, or a candidate trigger move fewer than
# MIN_TRIGGER_N games, it does not get named. That gate is the whole product
# promise ("happens N times in that variation") and must never be loosened to
# manufacture a finding.


#: A trigger move must have been faced this many times before we will name it.
MIN_TRIGGER_N = 5
#: How far past the node we still look for the opponent's trigger move (plies).
TRIGGER_SCAN_PLIES = 4
#: How long after the trigger a user error still counts as "you went wrong
#: after it" (plies, i.e. 4 of the user's own moves).
TRIGGER_ERROR_PLIES = 8
#: Node depths tried, deepest first. A shallower node is only kept when it holds
#: materially more games than any deeper node inside it (see _line_entries).
OPENING_LINE_DEPTHS = (8, 6)
#: How many lines per color the summary carries.
MAX_OPENING_LINES = 5
#: Severities that count as "you went wrong here". Deliberately coarser than
#: CATEGORY_SEVERITIES: the claim is "the wheels come off in this line", which a
#: tier-1 blunder screen is evidence for even when tier 2 never re-checked it.
LINE_ERROR_SEVERITIES = ("mistake", "blunder", "blunder_screen")

#: trailing slug tokens that are move text, not part of an opening's name.
_MOVEISH = ("1", "2", "3", "4", "5", "6", "7", "8", "9", "0")
#: connector words left dangling once the move text is stripped ("...with-1-d4").
_SLUG_TAIL_NOISE = {"with", "and", "the", "of", "or", "a"}


def opening_name_from_eco_url(url: str | None, eco: str | None = None) -> str | None:
    """``.../openings/Englund-Gambit-2.dxe5`` -> ``"Englund Gambit"``.

    chess.com slugs are ``Name-Words`` followed by the move sequence that
    identifies the sub-line (``-2.dxe5``, ``...3.Bf4-d6-4.e3``). We cut at the
    first ``...`` and then drop everything from the first move-ish token on.

    Known limitation, stated rather than faked: a hyphen inside a real name
    (``Mieses-Kotroc``) is indistinguishable from the hyphen that joins words,
    so it comes back as a space (``"Scandinavian Defense Mieses Kotroc
    Variation"``). Falls back to the ECO code, then to None.

    >>> opening_name_from_eco_url("https://www.chess.com/openings/Englund-Gambit-2.dxe5")
    'Englund Gambit'
    >>> opening_name_from_eco_url("https://x/openings/Three-Knights-Opening-3...Bb4")
    'Three Knights Opening'
    >>> opening_name_from_eco_url("https://x/openings/Modern-Defense-with-1-d4...3.Bf4-d6")
    'Modern Defense'
    >>> opening_name_from_eco_url(None, "B01")
    'B01'
    """
    slug = str(url or "").rstrip("/").rsplit("/", 1)[-1]
    slug = slug.split("...")[0]
    words: list[str] = []
    for token in slug.split("-"):
        if not token:
            continue
        if token[0] in _MOVEISH or "." in token:
            break
        words.append(token)
    while words and words[-1].lower() in _SLUG_TAIL_NOISE:
        words.pop()
    name = " ".join(words).strip()
    return name or (eco or None)


def _numbered_line(sans: Sequence[str]) -> str:
    """``["e4","d5","exd5"]`` -> ``"1. e4 d5 2. exd5"`` (the schema's line_san)."""
    out: list[str] = []
    for i, san in enumerate(sans):
        if i % 2 == 0:
            out.append(f"{i // 2 + 1}.")
        out.append(san)
    return " ".join(out)


def _line_error_ply(p: dict[str, Any]) -> bool:
    return p.get("severity") in LINE_ERROR_SEVERITIES


def _ply_no(p: dict[str, Any], fallback: int) -> int:
    n = p.get("ply")
    return int(n) if n is not None else fallback


def _node_errors(gs: Sequence[Game], depth: int) -> tuple[int, list[str]]:
    """Games in this node where the user went wrong within 8 plies of leaving it."""
    n, urls = 0, []
    for g in gs:
        hit = any(
            _line_error_ply(p) and depth < _ply_no(p, i + 1) <= depth + TRIGGER_ERROR_PLIES
            for i, p in enumerate(g.plies) if p.get("is_user")
        )
        if hit:
            n += 1
            if g.idx.get("url"):
                urls.append(str(g.idx["url"]))
    return n, urls


def _find_trigger(gs: Sequence[Game], depth: int) -> dict[str, Any] | None:
    """The opponent move at/near this node after which the user goes wrong most.

    Candidates are keyed by ``(ply number, SAN)`` — not by SAN alone. "Nc3 on
    move 3" and "Nc3 on move 7" are different moments to panic at, and merging
    them would inflate ``n_after`` with games that never saw the position the
    sentence is about.
    """
    faced: Counter = Counter()
    errs: Counter = Counter()
    urls: dict[tuple[int, str], list[str]] = defaultdict(list)
    for g in gs:
        url = g.idx.get("url")
        user_plies = [(i, p) for i, p in enumerate(g.plies) if p.get("is_user")]
        for i, p in enumerate(g.plies):
            if p.get("is_user"):
                continue
            ply_no = _ply_no(p, i + 1)
            if ply_no > depth + TRIGGER_SCAN_PLIES:
                break
            san = p.get("san")
            if not san:
                continue
            key = (ply_no, str(san))
            faced[key] += 1
            went_wrong = any(
                _line_error_ply(up)
                and ply_no < _ply_no(up, j + 1) <= ply_no + TRIGGER_ERROR_PLIES
                for j, up in user_plies
            )
            if went_wrong:
                errs[key] += 1
                if url and url not in urls[key]:
                    urls[key].append(str(url))
    best = None
    for key, n_after in faced.items():
        if n_after < MIN_TRIGGER_N or not errs[key]:
            continue
        # ties go to the LATER move: an earlier move in the same line is always
        # at least as "guilty" by construction (every game that saw the later
        # move saw the earlier one), so on an equal rate the proximate move is
        # the more specific — and more coachable — claim.
        n_err = errs[key]
        rank = (n_err / n_after, n_err, key[0])
        if best is None or rank > best[0]:
            best = (rank, key, n_after, n_err)
    if best is None:
        return None
    _rank, key, n_after, n_err = best
    return {
        "san": key[1],
        "ply": key[0],
        "n_after": n_after,
        "n_errors": n_err,
        "error_rate": round(n_err / n_after, 3),
        "example_urls": urls[key][:3],
    }


def _line_entries(games: Sequence[Game], color: str) -> list[dict[str, Any]]:
    """Every qualifying opening-line node for *color*, worst first.

    Internal shape: carries ``uuids``/``depth`` that the summary strips but
    :func:`opening_context_by_game` needs. Callers that want the schema shape
    should use :func:`build_opening_lines`.
    """
    sel = [g for g in games if g.analyzed and g.color == color]
    kept: list[dict[str, Any]] = []
    kept_lines: list[tuple[str, int]] = []
    for depth in OPENING_LINE_DEPTHS:
        groups: dict[str, list[Game]] = defaultdict(list)
        for g in sel:
            if len(g.plies) < depth:
                continue
            groups[" ".join((p.get("san") or "?") for p in g.plies[:depth])].append(g)
        for line, gs in sorted(groups.items()):
            if len(gs) < MIN_OPENING_GAMES:
                continue
            # A shallower node that is already reported at a deeper ply is the
            # same finding said twice; keep it only when it holds
            # MIN_OPENING_GAMES more games than the deeper node inside it (i.e.
            # it is a real fork, not a rename). Only *kept* deeper nodes count —
            # a 1-game continuation is not a report of anything.
            covered = max((n for cl, n in kept_lines if cl.startswith(line + " ")),
                          default=0)
            if covered and len(gs) - covered < MIN_OPENING_GAMES:
                continue
            entry = _line_entry(line, gs, depth)
            entry["_line"] = line
            kept.append(entry)
            kept_lines.append((line, len(gs)))
    kept = _dedupe_same_panic_point(kept)
    kept.sort(key=lambda e: (-e["_rank"], -e["n_games"], e["line_san"]))
    return kept


def _dedupe_same_panic_point(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Drop a node whose panic point is literally its parent's panic point.

    A 6-ply node and the 8-ply node inside it can both clear the gate and then
    name the **same opponent move at the same ply** — one finding printed twice,
    which is exactly the "the report repeats itself" problem the top-5 list
    exists to avoid. The survivor is the one with more games behind the trigger,
    because the claim is a frequency claim. Nodes that name *different* triggers
    (or none) are genuinely different findings and both stay.
    """
    drop: set[int] = set()
    for i, a in enumerate(entries):
        for j, b in enumerate(entries):
            if i >= j or i in drop or j in drop:
                continue
            if not (a["_line"].startswith(b["_line"] + " ")
                    or b["_line"].startswith(a["_line"] + " ")):
                continue
            ta, tb = a.get("trigger"), b.get("trigger")
            if not (ta and tb):
                continue
            if (ta["san"], a["_trigger_ply"]) != (tb["san"], b["_trigger_ply"]):
                continue
            weaker = i if (ta["n_after"], a["n_games"]) < (tb["n_after"], b["n_games"]) else j
            drop.add(weaker)
    return [e for k, e in enumerate(entries) if k not in drop]


def _line_entry(line: str, gs: Sequence[Game], depth: int) -> dict[str, Any]:
    sans = line.split(" ")
    sc, _n = _score(gs)
    clocks = [
        c for c in (
            next((p.get("clk_after") for p in reversed(gs_g.plies[:depth])
                  if p.get("is_user") and p.get("clk_after") is not None), None)
            for gs_g in gs
        ) if c is not None
    ]
    ecos = Counter(g.idx.get("eco") for g in gs if g.idx.get("eco"))
    eco_urls = Counter(g.idx.get("eco_url") for g in gs if g.idx.get("eco_url"))
    eco = ecos.most_common(1)[0][0] if ecos else None
    eco_url = eco_urls.most_common(1)[0][0] if eco_urls else None
    trigger = _find_trigger(gs, depth)
    node_err_n, node_err_urls = _node_errors(gs, depth)
    if trigger:
        rank = trigger["n_errors"] * trigger["error_rate"]
    else:
        rank = node_err_n * (node_err_n / len(gs))
    return {
        "line_san": _numbered_line(sans),
        "eco": eco,
        "name": opening_name_from_eco_url(eco_url, eco),
        "n_games": len(gs),
        "score": sc,
        "avg_clock_after": _mean([float(c) for c in clocks]),
        "n_errors": node_err_n,
        "error_rate": round(node_err_n / len(gs), 3),
        "example_urls": node_err_urls[:3],
        "trigger": ({k: v for k, v in trigger.items() if k != "ply"} if trigger else None),
        # internal (stripped by build_opening_lines)
        "_rank": round(rank, 4),
        "_depth": depth,
        "_trigger_ply": (trigger or {}).get("ply"),
        "_uuids": [str(g.uuid) for g in gs],
    }


def build_opening_lines(games: Sequence[Game]) -> dict[str, Any]:
    """``summary["opening_lines"]`` — top lines per color, worst first."""
    out: dict[str, Any] = {
        "population": "analyzed games only",
        "min_games": MIN_OPENING_GAMES,
        "min_trigger_n": MIN_TRIGGER_N,
        "error_window_plies": TRIGGER_ERROR_PLIES,
    }
    for color in COLORS:
        rows = _line_entries(games, color)[:MAX_OPENING_LINES]
        out[color] = [
            {k: v for k, v in r.items() if not k.startswith("_")} for r in rows
        ]
    return out


def opening_context_by_game(games: Sequence[Game]) -> dict[str, dict[str, Any]]:
    """``{game uuid: opening context}`` for drills (docs/SCHEMAS.md addendum).

    This is the *one* place the drill deck and the report agree on what a line
    is: `drills` must not recompute "the user's Scandinavian" with different
    thresholds than the report narrates it with, or the drill's context line and
    the report's sentence stop being about the same thing.

    Each value carries the schema's ``opening_context`` fields plus two keys the
    drill builder needs and does not ship: ``max_ply`` (the last ply still
    "inside or within 8 plies after" the node) and ``trigger_ply``.
    """
    out: dict[str, dict[str, Any]] = {}
    for color in COLORS:
        for entry in _line_entries(games, color)[:MAX_OPENING_LINES]:
            trig = entry.get("trigger") or {}
            ctx = {
                "eco": entry["eco"],
                "name": entry["name"],
                "line_san": entry["line_san"],
                "trigger_san": trig.get("san"),
                "n_reached": entry["n_games"],
                "n_errors": trig.get("n_errors", entry["n_errors"]),
                "your_score": entry["score"],
            }
            meta = {
                "context": ctx,
                "node_key": f"{color}:{entry['line_san']}",
                "max_ply": entry["_depth"] + TRIGGER_ERROR_PLIES,
                "trigger_ply": entry["_trigger_ply"],
            }
            for uuid in entry["_uuids"]:
                # deepest/worst line wins: entries are already worst-first, and a
                # game can only sit in one line per color
                out.setdefault(uuid, meta)
    return out


# ----------------------------------------------------------------- recurrence


def build_recurrence(games: Sequence[Game]) -> list[dict[str, Any]]:
    seen: Counter = Counter()
    errors: Counter = Counter()
    urls: dict[str, list[str]] = defaultdict(list)
    sans: dict[str, Counter] = defaultdict(Counter)
    for g in games:
        if not g.analyzed:
            continue
        url = g.idx.get("url")
        for i, p in enumerate(g.plies):
            if not p.get("is_user"):
                continue
            fen = p.get("fen_before")
            if not fen:
                continue
            klass = " ".join(str(fen).split()[:4])
            seen[klass] += 1
            sans[klass][p.get("san") or "?"] += 1
            if is_category_error(p):
                errors[klass] += 1
                if url and url not in urls[klass]:
                    urls[klass].append(url)
    rows = [
        {
            "fen_class": k,
            "n_seen": seen[k],
            "n_errors": errors[k],
            "repeated_san": sans[k].most_common(1)[0][0],
            "example_game_urls": urls[k][:3],
        }
        for k in seen
        if seen[k] >= MIN_RECURRENCE_SEEN and errors[k] >= MIN_RECURRENCE_ERRORS
    ]
    rows.sort(key=lambda r: (-r["n_errors"], -r["n_seen"], r["fen_class"]))
    return rows[:MAX_RECURRENCE]


# ----------------------------------------------------------------- conversion


def build_conversion(games: Sequence[Game]) -> dict[str, Any]:
    plus_games, plus_wins, clocks = 0, 0, []
    minus_games, saves = 0, 0
    for g in games:
        if not g.analyzed:
            continue
        first_plus = None
        reached_minus = False
        for p in g.plies:
            cp = g.user_cp(p, "eval_after")
            if cp is None:
                cp = g.user_cp(p, "eval_before")
            if cp is None:
                continue
            if cp >= FLAG_WINNING_CP and first_plus is None:
                first_plus = p
            if cp <= -FLAG_WINNING_CP:
                reached_minus = True
        if first_plus is not None:
            plus_games += 1
            plus_wins += int(g.result == "win")
            clk = first_plus.get("clk_after") if first_plus.get("is_user") else None
            if clk is None:
                idx = g.plies.index(first_plus)
                clk = next((q.get("clk_after") for q in g.plies[idx:] if q.get("is_user")
                            and q.get("clk_after") is not None), None)
            if clk is not None:
                clocks.append(float(clk))
        if reached_minus:
            minus_games += 1
            saves += int(g.result in ("win", "draw"))
    return {
        "population": "analyzed games only",
        "win_from_plus3": rate(plus_wins, plus_games),
        "save_from_minus3": rate(saves, minus_games),
        "avg_clock_at_plus3": {"seconds": _mean(clocks), "n": len(clocks)},
    }


# ------------------------------------------------------------------ top leaks


def build_leak_candidates(
    games: Sequence[Game],
    loss_causes: dict[str, Any],
    time_usage: dict[str, Any],
    sessions: dict[str, Any],
    premoves: dict[str, Any],
    categories: dict[str, Any],
    conversion: dict[str, Any] | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """All candidate leaks, ranked by estimated rating impact.

    Keyed by ``white`` / ``black`` plus :data:`GLOBAL_LEAKS` for the leaks that
    have no color (they are computed over the whole dataset).

    Tactical impact = frequency x punish_rate x severity weight, on a
    per-100-user-moves basis. Behavioural leaks (abandonment, flagging, tilt,
    premoves, conversion) carry ``punish_rate = None``: there is nobody to
    punish an abandoned board, and a literal 1.0 there used to auto-win the
    ranking. They are scored on their own share-of-losses terms, scaled onto the
    same numeric range so the comparison is real rather than decreed.

    Abandonment and flagging are **separate leaks** on purpose. Folding them
    together produced a headline that prescribed "move faster" to a player whose
    real problem was closing the tab — two different habits with two different
    fixes and, in the abandonment case, no drill at all.
    """
    out: dict[str, list[dict[str, Any]]] = {}
    for color in COLORS:
        lc = loss_causes.get(color, {})
        raw = lc.get("raw_causes") or {}
        n_losses = lc.get("n_losses", 0) or 0
        flag_n = (lc.get("flag_share") or {}).get("n") or 0
        abandoned_n = (lc.get("abandoned_share") or {}).get("n", 0) or 0
        abandoned_share = (lc.get("abandoned_share") or {}).get("rate") or 0.0
        # the clock leak proper: the games you actually played and ran out of
        # time in, WITHOUT the ones you walked away from
        flagged_n = int(raw.get("timeout", 0)) + int(raw.get("timevsinsufficient", 0))
        flagged_share = (flagged_n / n_losses) if n_losses else 0.0
        cands: list[dict[str, Any]] = []

        # -- abandonment: not a time-management problem at all ---------------
        if abandoned_n >= 3:
            cands.append({
                "leak_id": f"abandonment_{color}",
                "title": "Games you abandoned",
                "n": abandoned_n,
                "rate": round(abandoned_share, 4),
                "punish_rate": None,
                "peer_multiple": None,
                "habit": (
                    f"Finish your games: {abandoned_n} of your losses as {color} were "
                    "abandoned boards — closing the tab is a guaranteed zero."
                ),
                "drill_categories": [],
                "detail": {"abandoned": abandoned_n, "of_losses": n_losses},
                "impact": ABANDON_IMPACT_SCALE * abandoned_share,
            })

        # -- clock: flagged while still playing -------------------------------
        if flagged_n >= 3:
            b = lc.get("buckets", {})
            eq = (b.get("flagged_equal") or {}).get("n", 0)
            win = ((b.get("flagged_winning") or {}).get("n", 0)
                   + (b.get("flagged_better") or {}).get("n", 0))
            losing = (b.get("flagged_losing") or {}).get("n", 0)
            # was the clock the cause, or the symptom? only the analyzed flagged
            # losses can say, and they are the ones that decide the prescription
            clock_is_cause = (eq + win) > losing
            if clock_is_cause:
                habit = (
                    "When your clock hits 15 seconds, stop calculating and move on "
                    "instinct — a played move beats a proven one."
                )
                drills = ["blunder_check", "quiet"]
            else:
                habit = (
                    "You lose the position before you lose the clock — the clock leak "
                    "is downstream of the blunders; drill piece safety first."
                )
                drills = ["blunder_check"]
            quality = max(FLAG_QUALITY_FLOOR, (eq + win) / max(flag_n, 1))
            cands.append({
                "leak_id": f"clock_flagging_{color}",
                "title": "Losses where your clock ran out",
                "n": flagged_n,
                "rate": round(flagged_share, 4),
                "punish_rate": None,
                "peer_multiple": None,
                "habit": habit,
                "drill_categories": drills,
                "detail": {"flagged_equal": eq, "flagged_ahead_or_winning": win,
                           "flagged_losing": losing,
                           "clock_is_cause_not_symptom": clock_is_cause,
                           "of_losses": n_losses,
                           "eval_split_from_analyzed_losses": flag_n},
                "impact": FLAG_IMPACT_SCALE * flagged_share * quality,
            })

        # -- time sinks -----------------------------------------------------
        sinks = [s for s in (time_usage.get("time_sinks") or [])
                 if s.get("user_color") == color]
        if sinks and (sinks[0].get("median_next_elapsed") or 0) >= 3.0:
            s = sinks[0]
            cands.append({
                "leak_id": f"time_sink_{color}",
                "title": f"Repertoire hole after {s['node_san_line']}",
                "n": s["n_games"],
                "rate": s["median_next_elapsed"],
                "punish_rate": None,
                "peer_multiple": None,
                "habit": (
                    f"Decide your move after {s['node_san_line']} away from the board; "
                    f"you burn {s['median_next_elapsed']}s there every game."
                ),
                "drill_categories": ["opening"],
                "detail": s,
                "impact": 8.0 * float(s["median_next_elapsed"] or 0),
            })

        # -- tactical categories ---------------------------------------------
        for row in categories.get(color, []):
            if row["n"] < MIN_CATEGORY_N:
                continue
            mix = row.get("severity_mix") or {}
            tot = sum(mix.values()) or 1
            w = sum(SEVERITY_WEIGHT.get(k, 0.5) * v for k, v in mix.items()) / tot
            pu = row.get("punish_rate") or 0.0
            cands.append({
                "leak_id": f"cat_{_slug(row['tag'])}_{color}",
                "title": _tag_title(row["tag"]),
                "n": row["n"],
                "rate": row["rate_per_100_moves"],
                "punish_rate": row["punish_rate"],
                "peer_multiple": row["peer_multiple"],
                "habit": _tag_habit(row["tag"]),
                "drill_categories": _tag_drills(row["tag"]),
                "detail": {"severity_mix": mix, "peer_n": row.get("peer_n")},
                "impact": (row["rate_per_100_moves"] or 0) * max(pu, 0.05) * w * 10.0,
            })

        cands.sort(key=lambda c: (-c["impact"], c["leak_id"]))
        out[color] = cands

    # -- colorless leaks -----------------------------------------------------
    # Session tilt and premove discipline are computed over the whole dataset;
    # emitting them under white AND black printed the identical row twice and
    # ate a color slot that a genuinely color-specific leak had earned.
    glob: list[dict[str, Any]] = []

    stop = sessions.get("stop_rule")
    if stop:
        glob.append({
            "leak_id": "session_tilt",
            "title": "Score collapses late in a session",
            "n": stop["n"],
            "rate": stop["score_from_here"],
            "punish_rate": None,
            "peer_multiple": None,
            "habit": stop["rule"],
            "drill_categories": ["blunder_check"],
            "detail": stop,
            "impact": 60.0 * float(stop.get("drop") or 0.0),
        })

    pr = premoves.get("premove_blunder_rate") or {}
    npr = premoves.get("non_premove_blunder_rate") or {}
    if (pr.get("n") or 0) >= 5 and pr.get("rate") and npr.get("rate") and \
            pr["rate"] > 1.5 * npr["rate"]:
        glob.append({
            "leak_id": "premove_discipline",
            "title": "Premoves blunder far more often than played moves",
            "n": pr["d"],
            "rate": pr["rate"],
            "punish_rate": None,
            "peer_multiple": round(pr["rate"] / npr["rate"], 3),
            "habit": (
                "Never premove a recapture when the opponent can check or take "
                "something else first."
            ),
            "drill_categories": ["blunder_check"],
            "detail": {"premove_blunders": pr["n"],
                       "unsafe_premoves": premoves.get("unsafe_premoves_n")},
            "impact": 50.0 * (pr["rate"] - npr["rate"]),
        })

    # -- conversion: winning positions that don't become wins ----------------
    # Colorless (it is measured over every analyzed game) and behavioural, so it
    # sits with the other two rather than eating a per-color slot.
    conv = conversion or {}
    wfp = conv.get("win_from_plus3") or {}
    conv_d, conv_rate = wfp.get("d") or 0, wfp.get("rate")
    if conv_d >= CONVERSION_MIN_N and conv_rate is not None and conv_rate < CONVERSION_MAX_RATE:
        clk = conv.get("avg_clock_at_plus3") or {}
        m10 = (time_usage.get("move10_diff_vs_result") or {}).get("by_color") or {}
        glob.append({
            "leak_id": "conversion",
            "title": "Winning positions you don't convert",
            "n": conv_d,
            "rate": round(conv_rate, 4),
            "punish_rate": None,
            "peer_multiple": None,
            "habit": (
                "Up +3 is a technique problem, not a calculation problem: trade pieces, "
                "premove the recaptures, and spend the clock you just saved on the "
                "one move that matters."
            ),
            "drill_categories": ["blunder_check", "quiet"],
            "detail": {
                "won": wfp.get("n", 0), "reached_plus3": conv_d,
                "avg_clock_at_plus3_seconds": clk.get("seconds"),
                "avg_clock_at_plus3_n": clk.get("n", 0),
                "move10_clock_ahead_score": {
                    c: ((m10.get(c) or {}).get("clock_ahead") or {}).get("score")
                    for c in COLORS
                },
                "move10_clock_behind_score": {
                    c: ((m10.get(c) or {}).get("clock_behind") or {}).get("score")
                    for c in COLORS
                },
            },
            "impact": CONVERSION_IMPACT_SCALE * (CONVERSION_TARGET - conv_rate) * conv_d,
        })

    glob.sort(key=lambda c: (-c["impact"], c["leak_id"]))
    out[GLOBAL_LEAKS] = glob
    return out


def _slug(tag: str) -> str:
    return "".join(ch if ch.isalnum() else "_" for ch in tag.lower()).strip("_")


TAG_TITLES = {
    "hung_piece": "Hanging the piece you just moved",
    "left_piece_en_prise": "Leaving another piece en prise",
    "missed_free_material": "Missing free material",
    "missed_mate": "Missing forced mate",
    "allowed_mate": "Walking into forced mate",
    "back_rank": "Back-rank weakness",
    "endgame_technique": "Endgame technique",
    ANY_BLUNDER: "Blunders (all types)",
}
TAG_HABITS = {
    "hung_piece": "Before you release the piece, ask what captures it on its new square.",
    "left_piece_en_prise": "Scan every one of your undefended pieces before you move.",
    "missed_free_material": "Look at every capture you have before playing a quiet move.",
    "missed_mate": "When the enemy king has fewer than two flight squares, check all checks.",
    "allowed_mate": "Count your king's escape squares before grabbing material.",
    "back_rank": "Make luft the moment your rooks leave the back rank.",
    "endgame_technique": "In the endgame, push the passer and activate the king before anything else.",
    ANY_BLUNDER: "Do a one-second blunder check on every move you make.",
}
TAG_DRILLS = {
    "hung_piece": ["hung_piece", "blunder_check"],
    "left_piece_en_prise": ["left_piece_en_prise", "blunder_check"],
    "missed_free_material": ["missed_free_material"],
    "missed_mate": ["missed_mate"],
    "allowed_mate": ["allowed_mate", "blunder_check"],
    "back_rank": ["back_rank"],
    "endgame_technique": ["endgame_technique"],
    ANY_BLUNDER: ["blunder_check", "quiet"],
}


def _tag_title(tag: str) -> str:
    return TAG_TITLES.get(tag, tag.replace("_", " ").capitalize())


def _tag_habit(tag: str) -> str:
    return TAG_HABITS.get(tag, f"Check for {tag.replace('_', ' ')} before every move.")


def _tag_drills(tag: str) -> list[str]:
    return TAG_DRILLS.get(tag, [tag])


# ================================================================== assembly


def build_summary(games: Sequence[Game], cfg: dict[str, Any], *, generated_at: str = "") -> tuple[dict[str, Any], dict[str, list[dict]]]:
    """Return ``(summary_dict, all_leak_candidates_by_color)``."""
    loss_causes = build_loss_causes(games)
    time_usage = build_time_usage(games)
    sessions = build_sessions(games)
    premoves = build_premoves(games)
    categories = build_categories(games)
    openings = build_openings(games)
    opening_lines = build_opening_lines(games)
    recurrence = build_recurrence(games)
    conversion = build_conversion(games)
    candidates = build_leak_candidates(
        games, loss_causes, time_usage, sessions, premoves, categories, conversion
    )
    def _strip(items, limit):
        return [{k: v for k, v in item.items() if k != "impact"} for item in items[:limit]]

    top_leaks = {c: _strip(candidates.get(c) or [], 3) for c in COLORS}
    top_leaks[GLOBAL_LEAKS] = _strip(candidates.get(GLOBAL_LEAKS) or [], MAX_GLOBAL_LEAKS)
    meta = build_meta(games, cfg)
    meta["generated_at"] = generated_at
    summary = {
        "meta": meta,
        "loss_causes": loss_causes,
        "time_usage": time_usage,
        "sessions": sessions,
        "premoves": premoves,
        "categories": categories,
        "openings": openings,
        "opening_lines": opening_lines,
        "recurrence": recurrence,
        "conversion": conversion,
        "top_leaks": top_leaks,
    }
    return summary, candidates


def leak_rate_index(candidates: dict[str, list[dict]]) -> dict[str, dict[str, Any]]:
    """``{leak_id: {"n", "rate"}}`` over every candidate (not just the top 3)."""
    out = {}
    for color in (*COLORS, GLOBAL_LEAKS):
        for c in candidates.get(color, []):
            out[c["leak_id"]] = {"n": c["n"], "rate": c["rate"], "title": c["title"]}
    return out


def build_trend(
    games: Sequence[Game],
    cfg: dict[str, Any],
    baseline: dict[str, Any] | None,
    baseline_date: str | None,
    all_candidates: dict[str, list[dict]],
) -> dict[str, Any] | None:
    """Compare each baseline top-leak's rate against today's.

    When enough games were played *since* the baseline snapshot, the current
    rate is recomputed on that subset only ("since_baseline"); otherwise the
    overall rate is used and labelled "overall" so nobody reads more into it.
    """
    if not baseline:
        return None
    cutoff = _snapshot_cutoff(baseline)
    since = [g for g in games if cutoff and (g.idx.get("end_time") or 0) > cutoff]
    since_index: dict[str, dict[str, Any]] = {}
    if len(since) >= 20:
        _s, cands = build_summary(since, cfg)
        since_index = leak_rate_index(cands)
    all_index = leak_rate_index(all_candidates)

    leaks: dict[str, list] = {}
    for color in (*COLORS, GLOBAL_LEAKS):
        rows = []
        for old in (baseline.get("top_leaks") or {}).get(color, []):
            lid = old.get("leak_id")
            cur = since_index.get(lid)
            basis = "since_baseline"
            if cur is None:
                cur = all_index.get(lid)
                basis = "overall"
            old_rate = old.get("rate")
            new_rate = (cur or {}).get("rate")
            delta = None
            if isinstance(old_rate, (int, float)) and isinstance(new_rate, (int, float)):
                delta = round(new_rate - old_rate, 4)
            rows.append({
                "leak_id": lid,
                "title": old.get("title"),
                "baseline_rate": old_rate,
                "baseline_n": old.get("n"),
                "current_rate": new_rate,
                "current_n": (cur or {}).get("n"),
                "delta": delta,
                "basis": basis if cur is not None else "not_measured",
            })
        leaks[color] = rows
    return {
        "baseline_date": baseline_date,
        "baseline_generated_at": (baseline.get("meta") or {}).get("generated_at"),
        "baseline_games": (baseline.get("meta") or {}).get("games"),
        "games_since_baseline": len(since),
        "leaks": leaks,
    }


def _snapshot_cutoff(baseline: dict[str, Any]) -> int | None:
    """Epoch seconds for the **end** of the baseline snapshot's date range.

    ``date_range.to`` is a UTC *day*, and every game played on that day is part
    of the baseline. Parsing it gives midnight at the *start* of that day, so
    the cutoff is midnight + one day — otherwise the rest of the baseline's own
    last day would be counted as "played since the baseline" and both sides of
    the trend would contain the same games.
    """
    rng = ((baseline.get("meta") or {}).get("date_range") or {}).get("to")
    if not rng:
        return None
    from datetime import datetime, timezone

    try:
        d = datetime.strptime(rng, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    except ValueError:
        return None
    return int(d.timestamp()) + 86400
