"""``drills`` — build ``data/drills/drills.json`` + ``viewer/drills.js``.

Reads every ``data/analysis/games/{uuid}.json`` produced by ``analyze`` and turns
the user's own tier-2-confirmed mistakes into a timed drill set, then deepens each
selected position with **tier 3** Stockfish (docs/DESIGN.md): ``drill_nodes`` with
``multipv_drill`` lines, plus a cheaper eval for **every legal capture and every
checking move** that the multipv lines didn't already cover. Those evals become
``graded_moves`` — the browser has no engine, so every verdict it can show must be
precomputed here. A move that was never evaluated is simply absent from the dict
and the viewer says *"not analyzed"*, never *"wrong"*.

Drill mix
---------
* ``find_move``     — the user's recurring mistakes (``--count``, default 30).
* ``quiet``         — negative controls: "nothing is hanging, play a normal move".
  ``--quiet-frac`` (default 0.4) of the find-a-move corpus, i.e. 20 for the
  default 30, matching DESIGN's ~60/40 split.
* ``blunder_check`` — 2-second yes/no "did that move leave anything hanging?"
  (``--blunder-checks``, default 10; half true, half false).

Coaching text is never authored here: ``data/drills/explanations.json`` is
read-only to this command and merged in by drill id.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path
from typing import Any, Iterable, Iterator, Sequence

import chess

from .. import aggregate
from .. import config as config_mod
from .. import paths
from ..drillengine import DrillEngine, DrillEngineError
from ..evalutil import to_white_cp, winprob
from ..jsonio import read_json, utc_now_iso, write_json_atomic

# --------------------------------------------------------------------- knobs

DEFAULT_COUNT = 30
DEFAULT_QUIET_FRAC = 0.4
DEFAULT_BLUNDER_CHECKS = 10
DEFAULT_TIMER = 5
BLUNDER_CHECK_TIMER = 2

#: How far a move may fall short of the best line (in the mover's win
#: probability) before it earns a worse verdict. Bands are cumulative and
#: checked in order; the move actually played is always "same_mistake".
VERDICT_BANDS: tuple[tuple[float, str], ...] = (
    (0.02, "best"),
    (0.06, "good"),
    (0.14, "inaccuracy"),
)
WORST_VERDICT = "mistake"
#: Verdicts that count as a pass for a quiet negative control.
PASS_VERDICTS = frozenset({"best", "good"})

SEVERITY_WEIGHT = {"blunder": 1.0, "mistake": 0.6}
#: Multiplier for drills whose category the patterns run named as a top leak.
TOP_LEAK_BOOST = 1.6
#: Theme boosts (docs/SCHEMAS.md addendum). The complaint they answer is "drills
#: feel random": a deck of 20 unrelated one-off blunders teaches nothing you can
#: name. These make positions that belong to a *story* — the same opening line,
#: or the same position you keep reaching — outrank isolated accidents of equal
#: severity. They are multipliers on the existing score, never a bypass: a
#: one-off blunder in a themed line still has to beat a fresher one on merit.
#:
#: the position sits in one of `patterns`' opening_lines nodes at all
OPENING_CONTEXT_BOOST = 1.25
#: ≥ 2 candidates share that opening node (a genuine cluster, not a single game)
OPENING_CLUSTER_BOOST = 1.5
#: ≥ 2 candidates share a recurrence fen_class (FEN fields 1-4)
RECURRENCE_CLUSTER_BOOST = 1.4
#: the mistake is the *immediate reply* to the line's trigger move, so the run-in
#: can end on the panic move and the user answers it live
TRIGGER_ADJACENT_BOOST = 1.6
#: how many candidates must share a theme key before it counts as a cluster
MIN_CLUSTER_SIZE = 2
#: hard ceiling on run-in length when it is stretched back to include a trigger.
MAX_RUN_IN_PLIES = 6
#: Recency half-life in days (a year-old mistake is worth ~1/16 of a fresh one).
RECENCY_HALF_LIFE_DAYS = 90.0
RECENCY_FLOOR = 0.15

#: Quiet negative controls come from *boring* user moves only.
QUIET_MAX_WP_DROP = 0.03
QUIET_PHASE = "middlegame"

#: Tier-3 rejection gates for quiet drills. A negative control promises the user
#: "nothing is hanging, any sane move holds" — a promise the tier-1 screen alone
#: cannot keep. After deepening, a candidate is thrown away when:
#:  (a) the top-5 lines spread by more than this in win probability — a big
#:      spread means there IS something to find, so it is not a negative control;
#:  (b) the position is already decided by this much either way — "play a sane
#:      move" is meaningless when the game is over.
QUIET_MAX_MULTIPV_SPREAD = 0.10
QUIET_MAX_WP_IMBALANCE = 0.35

#: blunder_check drills may never outnumber the find_move deck by much: they come
#: from the same mistake pool, so a big ask on small data just repeats it.
BCHECK_MAX_OVER_FIND = 4

#: rough wall-clock per tier-3 position, for the ETA printed before the run.
ETA_SECONDS_PER_DRILL = (8.0, 10.0)

PIECE_VALUE = {
    chess.PAWN: 100,
    chess.KNIGHT: 320,
    chess.BISHOP: 330,
    chess.ROOK: 500,
    chess.QUEEN: 900,
    chess.KING: 20000,
}

SECONDS_PER_DAY = 86400.0


# ----------------------------------------------------------------- CLI glue


def add_arguments(parser: argparse.ArgumentParser) -> None:
    """Extra flags on top of the baseline ``--count`` from ``__main__``."""
    parser.add_argument(
        "--count", type=int, default=None,
        help=f"find-the-move drills to generate (default {DEFAULT_COUNT})",
    )
    parser.add_argument(
        "--quiet-frac", type=float, default=DEFAULT_QUIET_FRAC,
        help="fraction of the find-a-move corpus that is quiet negative controls "
             f"(default {DEFAULT_QUIET_FRAC})",
    )
    parser.add_argument(
        "--blunder-checks", type=int, default=DEFAULT_BLUNDER_CHECKS,
        help=f"2-second yes/no drills (default {DEFAULT_BLUNDER_CHECKS})",
    )
    parser.add_argument(
        "--timer", type=int, default=DEFAULT_TIMER,
        help=f"seconds per find-a-move drill (default {DEFAULT_TIMER})",
    )
    parser.add_argument(
        "--nodes", type=int, default=None,
        help="override config drill_nodes for the tier-3 pass",
    )


# ------------------------------------------------------------------- ids/fen


def normalize_fen(fen: str) -> str:
    """FEN fields 1-4 (board, side, castling, ep) — the drill identity."""
    return " ".join(str(fen).split()[:4])


def drill_id(fen: str, played_uci: str | None) -> str:
    """``sha256(fen_normalized + played_uci)[:16]`` per docs/SCHEMAS.md."""
    blob = normalize_fen(fen) + (played_uci or "")
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


# ------------------------------------------------------- material heuristics


def hanging_squares(board: chess.Board, color: chess.Color) -> list[str]:
    """Squares where *color* has a piece that is en prise **right now**.

    Static and deliberately simple (no SEE, no pin/x-ray reasoning): a piece is
    en prise when the opponent attacks it and either nobody defends the square,
    or the cheapest attacker is worth less than the piece. Kings excluded.
    Used only for the yes/no ``blunder_check`` drills and for keeping quiet
    controls genuinely quiet, never for classification.
    """
    out: list[str] = []
    for square, piece in board.piece_map().items():
        if piece.color != color or piece.piece_type == chess.KING:
            continue
        attackers = board.attackers(not color, square)
        if not attackers:
            continue
        defenders = board.attackers(color, square)
        cheapest = min(
            PIECE_VALUE[board.piece_type_at(a)] for a in attackers
        )
        if not defenders or cheapest < PIECE_VALUE[piece.piece_type]:
            out.append(chess.square_name(square))
    return sorted(out)


def captured_square(board: chess.Board, move: chess.Move) -> int:
    """The square the captured piece actually stands on.

    Same as ``move.to_square`` for every capture except **en passant**, where the
    victim sits one rank behind the destination. The blunder-check drill asks the
    user to click the hanging piece, so pointing at the empty landing square
    would make a correct answer impossible.

    >>> b = chess.Board("4k3/8/8/3pP3/8/8/8/4K3 w - d6 0 2")
    >>> chess.square_name(captured_square(b, chess.Move.from_uci("e5d6")))
    'd5'
    """
    if board.is_en_passant(move):
        return chess.square(chess.square_file(move.to_square),
                            chess.square_rank(move.from_square))
    return move.to_square


def winning_capture_available(board: chess.Board) -> bool:
    """Does the side to move have a capture that plainly wins material?"""
    for move in board.generate_legal_captures():
        victim = board.piece_at(move.to_square)
        if victim is None:  # en passant
            return True
        attacker = board.piece_at(move.from_square)
        if attacker is None:
            continue
        if PIECE_VALUE[victim.piece_type] > PIECE_VALUE[attacker.piece_type]:
            return True
        if not board.attackers(not board.turn, move.to_square):
            return True
    return False


# ------------------------------------------------------------- loading input


def load_index() -> dict[str, dict[str, Any]]:
    """``{uuid: index entry}`` from ``data/games/index.json`` (may be empty)."""
    raw = read_json(paths.INDEX_PATH, default=None) or {}
    games = raw.get("games", []) if isinstance(raw, dict) else []
    return {g["uuid"]: g for g in games if isinstance(g, dict) and g.get("uuid")}


def iter_analyses() -> Iterator[dict[str, Any]]:
    """Every analysis file, oldest filename first (stable ordering)."""
    directory = paths.ANALYSIS_GAMES_DIR
    if not directory.is_dir():
        return
    for path in sorted(directory.glob("*.json")):
        try:
            data = read_json(path, default=None)
        except json.JSONDecodeError:
            print(f"warning: skipping unreadable {paths.rel(path)}", file=sys.stderr)
            continue
        if isinstance(data, dict) and isinstance(data.get("plies"), list):
            data.setdefault("uuid", path.stem)
            yield data


def top_leak_categories() -> set[str]:
    """``drill_categories`` named by ``patterns`` — absent file degrades to none."""
    summary = read_json(paths.SUMMARY_PATH, default=None)
    if not isinstance(summary, dict):
        return set()
    cats: set[str] = set()
    leaks = summary.get("top_leaks")
    if not isinstance(leaks, dict):
        return cats
    for per_color in leaks.values():
        if not isinstance(per_color, list):
            continue
        for leak in per_color:
            if isinstance(leak, dict):
                for c in leak.get("drill_categories") or []:
                    if isinstance(c, str):
                        cats.add(c)
    return cats


# -------------------------------------------------------------- run-in setup


def run_in(
    plies: Sequence[dict[str, Any]],
    idx: int,
    *,
    inclusive: bool,
    from_index: int | None = None,
) -> tuple[str, list[str]]:
    """``(prev_fen, prev_plies)`` for up to 3 plies of animation.

    Invariant relied on by the viewer: playing ``prev_plies`` from ``prev_fen``
    reproduces the drill FEN exactly. ``inclusive`` includes ply *idx* itself
    (used by ``blunder_check``, whose position is *after* the user's move).

    ``from_index`` (used for opening triggers) stretches the window back so that
    ply *from_index* is inside it, up to ``MAX_RUN_IN_PLIES``. The pedagogy the
    addendum asks for is "watch the panic move land, then respond", so when the
    error is the immediate reply to the trigger the default 3-ply window already
    ends on it; when it is further away the trigger can only be *included*, not
    last — the drill FEN is fixed by where the user actually went wrong, and we
    do not fabricate a position the user never sat in.
    """
    last = idx + 1 if inclusive else idx
    first = max(0, last - 3)
    if from_index is not None and 0 <= from_index < first:
        first = max(0, from_index, last - MAX_RUN_IN_PLIES)
    window = plies[first:last]
    if not window:
        return "", []
    return str(window[0].get("fen_before") or ""), [str(p.get("uci")) for p in window]


# ----------------------------------------------------------- tier-3 grading


def verdict_for(loss: float) -> str:
    for threshold, name in VERDICT_BANDS:
        if loss <= threshold + 1e-9:
            return name
    return WORST_VERDICT


def _wp_after_move(
    eng: DrillEngine, board: chess.Board, move: chess.Move, mover: chess.Color, nodes: int
) -> float | None:
    """Mover-POV win probability after *move*, or None if it can't be scored."""
    board.push(move)
    try:
        if board.is_checkmate():
            return 0.999  # we just delivered mate
        if board.is_stalemate() or board.is_insufficient_material():
            return 0.5
        info = eng.analyse_one(board, nodes=nodes)
        if info is None or "score" not in info:
            return None
        return winprob(to_white_cp(info["score"]), mover)
    finally:
        board.pop()


def deepen(
    eng: DrillEngine,
    board: chess.Board,
    *,
    nodes: int,
    multipv: int,
    played_uci: str | None,
    grade_extras: bool = True,
) -> tuple[list[dict[str, Any]], dict[str, str], float]:
    """Tier-3 pass: ``(multipv_lines, graded_moves, best_wp)``.

    The multipv call carries the position's authoritative eval. Every legal
    capture and every checking move not already covered is then scored on its own
    at ``nodes // 4`` — those are the moves a club player actually considers, so
    they are the ones worth grading honestly.
    """
    mover = board.turn
    infos = eng.analyse(board, nodes=nodes, multipv=multipv)
    lines: list[dict[str, Any]] = []
    graded: dict[str, str] = {}
    if not infos:
        return lines, graded, 0.5

    for info in infos:
        pv = info.get("pv") or []
        if not pv or "score" not in info:
            continue
        move = pv[0]
        if move not in board.legal_moves:
            continue
        ev = to_white_cp(info["score"])
        lines.append({
            "uci": move.uci(),
            "san": board.san(move),
            "eval": ev,
            "wp": winprob(ev, mover),
        })
    if not lines:
        return lines, graded, 0.5

    best_wp = lines[0]["wp"]
    for line in lines:
        graded[line["uci"]] = verdict_for(best_wp - line["wp"])
    graded[lines[0]["uci"]] = "best"  # the top line is best by definition

    if grade_extras:
        extras = [
            m for m in board.legal_moves
            if m.uci() not in graded and (board.is_capture(m) or board.gives_check(m))
        ]
        extras.sort(key=lambda m: m.uci())
        for move in extras:
            wp = _wp_after_move(eng, board, move, mover, max(1, nodes // 4))
            if wp is None:
                continue
            graded[move.uci()] = verdict_for(best_wp - wp)

    if played_uci and played_uci in graded:
        graded[played_uci] = "same_mistake"
    return lines, graded, best_wp


def quiet_reject_reason(lines: Sequence[dict[str, Any]]) -> str:
    """Why this deepened position cannot be a quiet negative control, or ``""``.

    The tier-1 screen only knows that the move the user played was boring. It
    does not know whether the *position* was boring — a position can be dead
    won, or have one winning idea and four losing ones, and still produce a
    quiet user move. Both make "nothing is hanging, play a sane move" a lie.

    >>> quiet_reject_reason([{"wp": 0.52}, {"wp": 0.49}, {"wp": 0.47}])
    ''
    >>> quiet_reject_reason([{"wp": 0.62}, {"wp": 0.55}, {"wp": 0.40}])
    'top-3 spread 0.22 > 0.10 — there is something to find'
    >>> quiet_reject_reason([{"wp": 0.93}, {"wp": 0.92}])
    'position already decided (wp 0.93)'
    >>> quiet_reject_reason([{"wp": 0.5}])
    'only 1 line — not enough to prove the position is quiet'
    """
    if len(lines) < 2:
        return f"only {len(lines)} line{'' if len(lines) == 1 else 's'} — " \
               "not enough to prove the position is quiet"
    top = float(lines[0].get("wp") or 0.5)
    worst = float(lines[-1].get("wp") or 0.5)
    if abs(top - 0.5) > QUIET_MAX_WP_IMBALANCE:
        return f"position already decided (wp {top:.2f})"
    spread_wp = top - worst
    if spread_wp > QUIET_MAX_MULTIPV_SPREAD:
        return (f"top-{len(lines)} spread {spread_wp:.2f} > "
                f"{QUIET_MAX_MULTIPV_SPREAD:.2f} — there is something to find")
    return ""


# ------------------------------------------------------------- candidate mining


class Candidate:
    """One aggregated mistake position (deduped across games by drill id)."""

    __slots__ = (
        "id", "fen", "side", "prev_fen", "prev_plies", "played_uci", "played_san",
        "category", "severity", "wp_loss", "count", "source_urls", "end_time",
        # opening-narrative fields (docs/SCHEMAS.md addendum)
        "opening_context", "opening_key", "trigger_adjacent", "fen_class",
    )

    def __init__(self, **kw: Any) -> None:
        for slot in self.__slots__:
            setattr(self, slot, kw.get(slot))
        self.count = 1
        self.source_urls = []


def _category(ply: dict[str, Any]) -> str:
    tags = ply.get("tags") or []
    for tag in tags:
        if isinstance(tag, str) and tag:
            return tag
    return str(ply.get("severity") or "mistake")


def opening_context_for(
    line_ctx: dict[str, dict[str, Any]], uuid: str, ply_no: int
) -> tuple[dict[str, Any] | None, str | None, int | None]:
    """``(opening_context, node_key, trigger_ply)`` for a ply of a game.

    A position qualifies when its game passed through one of `patterns`'
    ``opening_lines`` nodes **and** the ply is still inside the node or within
    ``TRIGGER_ERROR_PLIES`` of leaving it — the same window the aggregate used to
    count the errors, so a drill's "you've gone wrong 5×" is literally one of
    those 5 and not a different measurement wearing the same label.
    """
    meta = line_ctx.get(str(uuid))
    if not meta or ply_no > int(meta["max_ply"]):
        return None, None, None
    return dict(meta["context"]), meta["node_key"], meta.get("trigger_ply")


def collect_mistakes(
    analyses: Iterable[dict[str, Any]],
    index: dict[str, dict[str, Any]],
    line_ctx: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Candidate]:
    """Tier-2 user mistakes/blunders, deduped by drill id, counted, dated."""
    line_ctx = line_ctx or {}
    out: dict[str, Candidate] = {}
    for game in analyses:
        uuid = str(game.get("uuid") or "")
        entry = index.get(uuid, {})
        url = entry.get("url")
        end_time = float(entry.get("end_time") or 0)
        plies = game.get("plies") or []
        for i, ply in enumerate(plies):
            if not ply.get("is_user"):
                continue
            if int(ply.get("tier") or 1) < 2:
                continue
            if ply.get("severity") not in ("mistake", "blunder"):
                continue
            fen = ply.get("fen_before")
            uci = ply.get("uci")
            if not fen or not uci:
                continue
            did = drill_id(fen, uci)
            cand = out.get(did)
            if cand is None:
                ply_no = int(ply.get("ply") or (i + 1))
                ctx, node_key, trigger_ply = opening_context_for(line_ctx, uuid, ply_no)
                # anchor the animation on the panic move when there is one
                from_index = None
                trigger_adjacent = False
                if trigger_ply is not None and trigger_ply < ply_no:
                    from_index = i - (ply_no - trigger_ply)
                    trigger_adjacent = (ply_no - trigger_ply) == 1
                prev_fen, prev_plies = run_in(
                    plies, i, inclusive=False, from_index=from_index
                )
                cand = Candidate(
                    id=did,
                    fen=str(fen),
                    side="w" if str(fen).split()[1] == "w" else "b",
                    prev_fen=prev_fen or str(fen),
                    prev_plies=prev_plies,
                    played_uci=str(uci),
                    played_san=str(ply.get("san") or ""),
                    category=_category(ply),
                    severity=str(ply.get("severity")),
                    wp_loss=round(float(ply.get("wp_drop") or 0.0), 4),
                    end_time=end_time,
                    opening_context=ctx,
                    opening_key=node_key,
                    trigger_adjacent=trigger_adjacent,
                    fen_class=" ".join(str(fen).split()[:4]),
                )
                out[did] = cand
            else:
                if cand.opening_context is None:
                    ply_no = int(ply.get("ply") or (i + 1))
                    ctx, node_key, trigger_ply = opening_context_for(
                        line_ctx, uuid, ply_no
                    )
                    if ctx:
                        cand.opening_context, cand.opening_key = ctx, node_key
                        cand.trigger_adjacent = (
                            trigger_ply is not None and ply_no - trigger_ply == 1
                        )
                cand.count += 1
                cand.end_time = max(cand.end_time, end_time)
                cand.wp_loss = max(cand.wp_loss, round(float(ply.get("wp_drop") or 0.0), 4))
                if cand.severity == "mistake" and ply.get("severity") == "blunder":
                    cand.severity = "blunder"
            if url and url not in cand.source_urls:
                cand.source_urls.append(url)
    return out


def collect_quiet(
    analyses: Iterable[dict[str, Any]], index: dict[str, dict[str, Any]]
) -> list[dict[str, Any]]:
    """Positions where the user played a boring, correct middlegame move.

    Criteria (all required): tier-1 ``wp_drop`` < 0.03, no tier-2 tags, no
    severity, phase == middlegame, **no capture available that wins material**,
    and **nothing of the user's own hanging** — otherwise the viewer's promise
    ("Nothing is hanging. Play a sane move.") would be a lie, which is exactly
    what a negative control cannot afford to be.
    """
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for game in analyses:
        uuid = str(game.get("uuid") or "")
        entry = index.get(uuid, {})
        plies = game.get("plies") or []
        for i, ply in enumerate(plies):
            if not ply.get("is_user"):
                continue
            if ply.get("severity") or ply.get("tags"):
                continue
            if ply.get("phase") != QUIET_PHASE:
                continue
            if float(ply.get("wp_drop") or 0.0) >= QUIET_MAX_WP_DROP:
                continue
            fen, uci = ply.get("fen_before"), ply.get("uci")
            if not fen or not uci:
                continue
            # keyed on the position alone: a quiet drill asks "play a sane move
            # here", so the move the user actually played is not part of its
            # identity — and `played_uci` is null in the record, which keeps the
            # id reproducible from the record itself.
            did = drill_id(fen, None)
            if did in seen:
                continue
            try:
                board = chess.Board(str(fen))
                move = chess.Move.from_uci(str(uci))
            except ValueError:
                continue
            if move not in board.legal_moves:
                continue
            if winning_capture_available(board):
                continue
            # board.turn is the user (this is a user ply's fen_before)
            if hanging_squares(board, board.turn):
                continue
            seen.add(did)
            prev_fen, prev_plies = run_in(plies, i, inclusive=False)
            out.append({
                "id": did, "fen": str(fen), "uci": str(uci), "uuid": uuid,
                "prev_fen": prev_fen or str(fen), "prev_plies": prev_plies,
                "url": entry.get("url"), "end_time": float(entry.get("end_time") or 0),
                "ply_index": i, "plies": plies,
            })
    return out


def collect_blunder_check(
    analyses: Iterable[dict[str, Any]],
    index: dict[str, dict[str, Any]],
    line_ctx: dict[str, dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Positions right after a user move that left a piece en prise (answer=yes).

    ``squares`` come from the engine's own refutation (its capture square) plus
    any other piece the static scan finds hanging — so the "correct answer" is
    tier-2 ground truth, not a heuristic guess.
    """
    line_ctx = line_ctx or {}
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for game in analyses:
        uuid = str(game.get("uuid") or "")
        entry = index.get(uuid, {})
        user_white = str(game.get("user_color", "white")).lower().startswith("w")
        plies = game.get("plies") or []
        for i, ply in enumerate(plies):
            if not ply.get("is_user") or ply.get("severity") not in ("mistake", "blunder"):
                continue
            fen, uci, refut = ply.get("fen_before"), ply.get("uci"), ply.get("refutation_uci")
            if not (fen and uci and refut):
                continue
            try:
                board = chess.Board(str(fen))
                move = chess.Move.from_uci(str(uci))
                if move not in board.legal_moves:
                    continue
                board.push(move)
                refut_move = chess.Move.from_uci(str(refut))
            except ValueError:
                continue
            if refut_move not in board.legal_moves or not board.is_capture(refut_move):
                continue
            after_fen = board.fen()
            did = drill_id(after_fen, None)
            if did in seen:
                continue
            seen.add(did)
            user_color = chess.WHITE if user_white else chess.BLACK
            squares = sorted(
                {chess.square_name(captured_square(board, refut_move))}
                | set(hanging_squares(board, user_color))
            )
            ply_no = int(ply.get("ply") or (i + 1))
            ctx, _key, trigger_ply = opening_context_for(line_ctx, uuid, ply_no)
            from_index = (i - (ply_no - trigger_ply)
                          if trigger_ply is not None and trigger_ply < ply_no else None)
            prev_fen, prev_plies = run_in(
                plies, i, inclusive=True, from_index=from_index
            )
            out.append({
                "id": did, "fen": after_fen, "uuid": uuid, "opening_context": ctx,
                "prev_fen": prev_fen or after_fen, "prev_plies": prev_plies,
                "answer": True, "squares": squares, "category": _category(ply),
                "severity": str(ply.get("severity")),
                "url": entry.get("url"), "end_time": float(entry.get("end_time") or 0),
            })
    return out


def quiet_to_blunder_check(quiet: dict[str, Any], user_white: bool) -> dict[str, Any] | None:
    """Turn a quiet position into an answer=**no** blunder-check (post-move)."""
    try:
        board = chess.Board(quiet["fen"])
        move = chess.Move.from_uci(quiet["uci"])
    except ValueError:
        return None
    if move not in board.legal_moves:
        return None
    board.push(move)
    user_color = chess.WHITE if user_white else chess.BLACK
    if hanging_squares(board, user_color):
        return None  # not actually safe -> not a valid "no"
    after_fen = board.fen()
    plies, i = quiet["plies"], quiet["ply_index"]
    prev_fen, prev_plies = run_in(plies, i, inclusive=True)
    return {
        "id": drill_id(after_fen, None), "fen": after_fen, "uuid": quiet["uuid"],
        "prev_fen": prev_fen or after_fen, "prev_plies": prev_plies,
        "answer": False, "squares": [], "category": "quiet",
        "severity": None, "url": quiet.get("url"), "end_time": quiet.get("end_time", 0.0),
    }


# ------------------------------------------------------------------ scoring


def recency_weight(end_time: float, newest: float) -> float:
    """Exponential decay on game age, floored so old-but-frequent still ranks."""
    if not newest or not end_time:
        return RECENCY_FLOOR
    age_days = max(0.0, (newest - end_time) / SECONDS_PER_DAY)
    return max(RECENCY_FLOOR, 0.5 ** (age_days / RECENCY_HALF_LIFE_DAYS))


def theme_counts(cands: Iterable[Candidate]) -> tuple[dict[str, int], dict[str, int]]:
    """``(candidates per opening node, candidates per fen_class)``."""
    nodes: dict[str, int] = {}
    fens: dict[str, int] = {}
    for c in cands:
        if c.opening_key:
            nodes[c.opening_key] = nodes.get(c.opening_key, 0) + 1
        if c.fen_class:
            fens[c.fen_class] = fens.get(c.fen_class, 0) + 1
    return nodes, fens


def theme_boost(
    cand: Candidate,
    nodes: dict[str, int] | None = None,
    fens: dict[str, int] | None = None,
) -> float:
    """Multiplier that makes the deck cluster into namable themes."""
    nodes, fens = nodes or {}, fens or {}
    boost = 1.0
    if cand.opening_context:
        boost *= OPENING_CONTEXT_BOOST
    if cand.opening_key and nodes.get(cand.opening_key, 0) >= MIN_CLUSTER_SIZE:
        boost *= OPENING_CLUSTER_BOOST
    if cand.fen_class and fens.get(cand.fen_class, 0) >= MIN_CLUSTER_SIZE:
        boost *= RECURRENCE_CLUSTER_BOOST
    if cand.trigger_adjacent:
        boost *= TRIGGER_ADJACENT_BOOST
    return boost


def score_candidate(
    cand: Candidate,
    newest: float,
    boosted: set[str],
    nodes: dict[str, int] | None = None,
    fens: dict[str, int] | None = None,
) -> float:
    weight = SEVERITY_WEIGHT.get(cand.severity, 0.5)
    boost = TOP_LEAK_BOOST if cand.category in boosted else 1.0
    return (weight * cand.count * recency_weight(cand.end_time, newest) * boost
            * theme_boost(cand, nodes, fens))


def spread(items: Sequence[dict[str, Any]], limit: int, key: str = "uuid") -> list[dict[str, Any]]:
    """Round-robin across games so drills don't all come from one blitz session."""
    buckets: dict[str, list[dict[str, Any]]] = {}
    for item in items:
        buckets.setdefault(str(item.get(key) or ""), []).append(item)
    for bucket in buckets.values():
        bucket.sort(key=lambda d: d["id"])
    out: list[dict[str, Any]] = []
    order = sorted(buckets)
    round_i = 0
    while len(out) < limit and any(len(b) > round_i for b in buckets.values()):
        for name in order:
            bucket = buckets[name]
            if len(bucket) > round_i:
                out.append(bucket[round_i])
                if len(out) >= limit:
                    break
        round_i += 1
    return out


def interleave(*groups: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """Deterministic round-robin merge so the deck alternates drill types."""
    out: list[dict[str, Any]] = []
    for i in range(max((len(g) for g in groups), default=0)):
        for group in groups:
            if i < len(group):
                out.append(group[i])
    return out


# ------------------------------------------------------------ record builders


def _fmt_eval(ev: dict[str, Any] | None) -> str:
    """``+1.20`` / ``#+3`` — the same convention the viewer uses, white-POV."""
    if not isinstance(ev, dict):
        return "?"
    if ev.get("mate") is not None:
        m = int(ev["mate"])
        return f"#{'+' if m > 0 else ''}{m}"
    if ev.get("cp") is None:
        return "?"
    cp = int(ev["cp"]) / 100.0
    return f"{'+' if cp >= 0 else ''}{cp:.2f}"


def fallback_explanation(drill: dict[str, Any]) -> str:
    """A deterministic one-or-two-sentence explanation from the drill record.

    ``explanations.json`` is written by Claude and is often absent — a stranger
    running the CLI alone used to get ``explanation: ""`` and no pedagogy at all.
    Everything below is already in the record, so this needs no engine, no
    network and no model; it is deliberately drier than a coach would be.

    >>> fallback_explanation({"type": "quiet", "multipv": [
    ...     {"san": "Nf3"}, {"san": "d4"}, {"san": "Be2"}, {"san": "h3"}]})
    'Nothing is hanging here — any solid move (Nf3, d4, Be2) keeps the balance.'
    >>> fallback_explanation({"type": "blunder_check", "multipv": [{"san": "Rxe5"}],
    ...                       "blunder_check": {"answer": True, "squares": ["e5"]}})
    'e5 was hanging: Rxe5 takes it.'
    >>> fallback_explanation({"type": "blunder_check",
    ...                       "blunder_check": {"answer": False, "squares": []}})
    'Nothing was hanging — everything you had was defended or unattacked.'
    >>> fallback_explanation({"type": "find_move", "played_san": "Qh4", "count": 3,
    ...     "category": "hung_piece", "wp_loss": 0.31,
    ...     "multipv": [{"san": "Nf3", "eval": {"cp": 40, "mate": None}}]})
    'You played Qh4 here and it cost 31% win probability. Best was Nf3 (+0.40). Recurring hung piece — seen 3×.'
    """
    lines = drill.get("multipv") or []
    kind = drill.get("type")

    if kind == "quiet":
        sans = [str(l.get("san")) for l in lines[:3] if l.get("san")]
        if not sans:
            return "Nothing is hanging here — a normal developing move is enough."
        return (f"Nothing is hanging here — any solid move ({', '.join(sans)}) "
                "keeps the balance.")

    if kind == "blunder_check":
        truth = drill.get("blunder_check") or {}
        if not truth.get("answer"):
            return ("Nothing was hanging — everything you had was defended or "
                    "unattacked.")
        squares = ", ".join(truth.get("squares") or []) or "a piece"
        top = lines[0].get("san") if lines else None
        if top:
            return f"{squares} was hanging: {top} takes it."
        return f"{squares} was hanging."

    # find_move
    played = drill.get("played_san") or "your move"
    bits = [f"You played {played} here"]
    wp_loss = drill.get("wp_loss") or 0.0
    if wp_loss:
        bits.append(f" and it cost {round(wp_loss * 100)}% win probability")
    sentence = "".join(bits) + "."
    if lines:
        best = lines[0]
        sentence += f" Best was {best.get('san')} ({_fmt_eval(best.get('eval'))})."
    category = str(drill.get("category") or "").replace("_", " ")
    count = int(drill.get("count") or 1)
    if category and count > 1:
        sentence += f" Recurring {category} — seen {count}×."
    elif category:
        sentence += f" Category: {category}."
    return sentence


def _record(**kw: Any) -> dict[str, Any]:
    """A drill record with docs/SCHEMAS.md's exact key set, in schema order."""
    return {
        "id": kw["id"],
        "type": kw["type"],
        "fen": kw["fen"],
        "side": kw["side"],
        "prev_plies": kw.get("prev_plies") or [],
        "prev_fen": kw["prev_fen"],
        "played_uci": kw.get("played_uci"),
        "played_san": kw.get("played_san"),
        "category": kw["category"],
        "severity": kw.get("severity"),
        "wp_loss": kw.get("wp_loss", 0.0),
        "count": kw.get("count", 1),
        "source_urls": kw.get("source_urls") or [],
        "timer_seconds": kw["timer_seconds"],
        "multipv": kw.get("multipv") or [],
        "graded_moves": kw.get("graded_moves") or {},
        "blunder_check": kw.get("blunder_check"),
        # additive (docs/SCHEMAS.md addendum): which of the user's own opening
        # lines this position came out of, or null.
        "opening_context": kw.get("opening_context"),
        "explanation": kw.get("explanation", ""),
        # additive: "coach" = merged from explanations.json, "generated" = the
        # deterministic template above. The viewer tags the latter "(auto)".
        "explanation_source": kw.get("explanation_source", "generated"),
    }


# --------------------------------------------------------------------- main


def main(args: argparse.Namespace) -> int:
    cfg = config_mod.load()
    count = int(getattr(args, "count", None) or DEFAULT_COUNT)
    quiet_frac = float(getattr(args, "quiet_frac", DEFAULT_QUIET_FRAC) or 0.0)
    quiet_frac = min(max(quiet_frac, 0.0), 0.9)
    want_bcheck = max(0, int(getattr(args, "blunder_checks", DEFAULT_BLUNDER_CHECKS)))
    timer = int(getattr(args, "timer", DEFAULT_TIMER) or DEFAULT_TIMER)
    nodes = int(getattr(args, "nodes", None) or cfg.get("drill_nodes") or 1_500_000)
    multipv = int(cfg.get("multipv_drill") or 5)
    verbose = bool(getattr(args, "verbose", False))

    analyses = list(iter_analyses())
    if not analyses:
        print(
            f"no analysis files in {paths.rel(paths.ANALYSIS_GAMES_DIR)}.\n"
            "  run: python -m chesscoach analyze",
            file=sys.stderr,
        )
        return 2
    index = load_index()
    boosted = top_leak_categories()
    # The opening tree is computed by aggregate.py, not re-derived here: the
    # report's sentence and the drill's context line have to be the same claim.
    line_ctx = aggregate.opening_context_by_game(aggregate.load_dataset())
    if verbose:
        print(f"  {len(analyses)} analyzed games, {len(index)} index entries")
        print(f"  top-leak drill categories: {sorted(boosted) or '(none)'}")
        print(f"  {len(line_ctx)} games sit in a named opening line")

    # ------------------------------------------------ select find_move drills
    mistakes = collect_mistakes(analyses, index, line_ctx)
    newest = max((c.end_time for c in mistakes.values()), default=0.0)
    nodes_seen, fens_seen = theme_counts(mistakes.values())
    ranked = sorted(
        mistakes.values(),
        key=lambda c: (-score_candidate(c, newest, boosted, nodes_seen, fens_seen), c.id),
    )
    chosen_mistakes = ranked[:count]

    # The quiet quota follows the deck we could ACTUALLY build, not the deck the
    # user asked for. Deriving it from --count meant that on thin data (say 8
    # real mistakes against a request for 30) the 20 quiet controls stayed put
    # and the deck came out 61% "nothing is happening here" — training the exact
    # complacency the negative controls exist to prevent.
    n_find = len(chosen_mistakes)
    n_quiet = (
        int(round(n_find * quiet_frac / (1.0 - quiet_frac))) if quiet_frac else 0
    )

    # ------------------------------------------------------ quiet + bcheck pools
    quiet_pool = collect_quiet(analyses, index)
    user_white_by_uuid = {
        str(g.get("uuid")): str(g.get("user_color", "white")).lower().startswith("w")
        for g in analyses
    }
    # quiet candidates in selection order; the tier-3 gate below rejects some, so
    # the whole pool is kept available as replacement stock
    quiet_ordered = spread(quiet_pool, len(quiet_pool))

    # blunder checks are drawn from the same mistake material as find_move, so
    # asking for more than the material supports just repeats positions
    n_bcheck = min(want_bcheck, n_find // 2 + BCHECK_MAX_OVER_FIND)
    n_true = n_bcheck // 2
    n_false = n_bcheck - n_true
    bc_true = spread(collect_blunder_check(analyses, index, line_ctx), n_true)

    target = n_find + n_quiet + n_bcheck
    if not target:
        print("no drill candidates found (no tier-2 mistakes and no quiet plies)", file=sys.stderr)
        return 1
    lo, hi = ETA_SECONDS_PER_DRILL
    print(
        f"planning {n_find} find_move / {n_quiet} quiet / up to {n_bcheck} blunder_check"
        + (f"  (asked for {want_bcheck}, capped by available material)"
           if n_bcheck < want_bcheck else "")
    )
    print(f"  pools: {len(mistakes)} mistakes, {len(quiet_pool)} quiet positions")
    print(
        f"  ETA: ~{target * lo / 60:.0f}-{target * hi / 60:.0f} min "
        f"({target} positions x ~{lo:.0f}-{hi:.0f}s of tier-3 search each) — "
        "longer if quiet candidates get rejected and replaced"
    )

    # -------------------------------------------------------- tier 3 deepening
    find_records: list[dict[str, Any]] = []
    quiet_records: list[dict[str, Any]] = []
    bc_records: list[dict[str, Any]] = []
    quiet_rejected = 0
    used_quiet: set[str] = set()
    done = 0
    total = target
    try:
        with DrillEngine.from_config(cfg) as eng:
            engine_id = eng.engine_id
            print(f"tier-3 deepening at {nodes:,} nodes ({engine_id})")

            for cand in chosen_mistakes:
                board = chess.Board(cand.fen)
                lines, graded, _ = deepen(
                    eng, board, nodes=nodes, multipv=multipv, played_uci=cand.played_uci
                )
                graded.setdefault(cand.played_uci, "same_mistake")
                find_records.append(_record(
                    id=cand.id, type="find_move", fen=cand.fen, side=cand.side,
                    prev_plies=cand.prev_plies, prev_fen=cand.prev_fen,
                    played_uci=cand.played_uci, played_san=cand.played_san,
                    category=cand.category, severity=cand.severity, wp_loss=cand.wp_loss,
                    count=cand.count, source_urls=cand.source_urls, timer_seconds=timer,
                    multipv=lines, graded_moves=graded,
                    opening_context=cand.opening_context,
                ))
                done += 1
                _tick(done, total, verbose)

            for quiet in quiet_ordered:
                if len(quiet_records) >= n_quiet:
                    break
                board = chess.Board(quiet["fen"])
                lines, graded, _ = deepen(
                    eng, board, nodes=nodes, multipv=multipv, played_uci=None
                )
                reason = quiet_reject_reason(lines)
                if reason:
                    quiet_rejected += 1
                    if verbose:
                        print(f"  quiet rejected ({reason}): {quiet['fen']}")
                    continue
                used_quiet.add(quiet["id"])
                quiet_records.append(_record(
                    id=quiet["id"], type="quiet", fen=quiet["fen"],
                    side="w" if quiet["fen"].split()[1] == "w" else "b",
                    prev_plies=quiet["prev_plies"], prev_fen=quiet["prev_fen"],
                    played_uci=None, played_san=None, category="quiet", severity=None,
                    wp_loss=0.0, count=1,
                    source_urls=[quiet["url"]] if quiet.get("url") else [],
                    timer_seconds=timer, multipv=lines, graded_moves=graded,
                ))
                done += 1
                _tick(done, total, verbose)

            # answer=no drills reuse quiet positions the quiet deck didn't take
            bc_false: list[dict[str, Any]] = []
            for quiet in quiet_ordered:
                if len(bc_false) >= n_false:
                    break
                if quiet["id"] in used_quiet:
                    continue
                rec = quiet_to_blunder_check(
                    quiet, user_white_by_uuid.get(quiet["uuid"], True)
                )
                if rec:
                    bc_false.append(rec)
            blunder_checks = bc_true + bc_false
            total = done + len(blunder_checks)   # exact now that rejections are known

            for bc in blunder_checks:
                board = chess.Board(bc["fen"])
                # no capture/check sweep: the task is yes/no, and the multipv
                # line is only there to show *how* it would have been punished.
                lines, _graded, _ = deepen(
                    eng, board, nodes=nodes, multipv=multipv,
                    played_uci=None, grade_extras=False,
                )
                bc_records.append(_record(
                    id=bc["id"], type="blunder_check", fen=bc["fen"],
                    side="w" if bc["fen"].split()[1] == "w" else "b",
                    prev_plies=bc["prev_plies"], prev_fen=bc["prev_fen"],
                    played_uci=None, played_san=None, category=bc["category"],
                    severity=bc.get("severity"), wp_loss=0.0, count=1,
                    source_urls=[bc["url"]] if bc.get("url") else [],
                    timer_seconds=BLUNDER_CHECK_TIMER, multipv=lines, graded_moves={},
                    blunder_check={"answer": bool(bc["answer"]), "squares": bc["squares"]},
                    opening_context=bc.get("opening_context"),
                ))
                done += 1
                _tick(done, total, verbose)
    except DrillEngineError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\ninterrupted — nothing written", file=sys.stderr)
        return 130

    drills = interleave(find_records, quiet_records, bc_records)

    # --------------------------------------------------- merge explanations
    explanations = read_json(paths.EXPLANATIONS_PATH, default=None) or {}
    if not isinstance(explanations, dict):
        print(
            f"warning: {paths.rel(paths.EXPLANATIONS_PATH)} is not a JSON object; ignoring",
            file=sys.stderr,
        )
        explanations = {}
    generated = 0
    for drill in drills:
        text = explanations.get(drill["id"], "")
        text = text.strip() if isinstance(text, str) else ""
        if text:
            drill["explanation"] = text
            drill["explanation_source"] = "coach"
        else:
            # never ship an empty explanation: the CLI-only path has to stand on
            # its own, so the record explains itself from its own fields
            drill["explanation"] = fallback_explanation(drill)
            drill["explanation_source"] = "generated"
            generated += 1

    payload = {"generated_at": utc_now_iso(), "engine_id": engine_id, "drills": drills}
    write_json_atomic(paths.DRILLS_PATH, payload)
    write_drills_js(paths.VIEWER_DRILLS_JS, payload)

    print(f"wrote {paths.rel(paths.DRILLS_PATH)} ({len(drills)} drills)")
    print(f"wrote {paths.rel(paths.VIEWER_DRILLS_JS)}")
    n = len(drills)
    print(
        "final mix: "
        + "  ".join(
            f"{label} {k}/{n} ({100 * k / n:.0f}%)"
            for label, k in (("find_move", len(find_records)),
                             ("quiet", len(quiet_records)),
                             ("blunder_check", len(bc_records)))
        )
    )
    with_ctx = [d for d in drills if d.get("opening_context")]
    if with_ctx:
        named = sorted({
            (d["opening_context"].get("name") or d["opening_context"].get("eco") or "?")
            for d in with_ctx
        })
        print(f"opening context: {len(with_ctx)}/{n} drills carry one "
              f"({', '.join(named)})")
        triggered = [d for d in with_ctx if d["opening_context"].get("trigger_san")]
        if triggered:
            print(f"  {len(triggered)} of them sit after a named panic point")
    else:
        print("opening context: 0 drills — no drill position fell inside a "
              "named opening line (run `patterns` first, or the lines are too thin)")
    if quiet_rejected:
        print(f"  {quiet_rejected} quiet candidate(s) rejected after tier-3 "
              "(decided or tactically loaded); replaced from the pool")
    if len(quiet_records) < n_quiet:
        print(f"  quiet quota not met: wanted {n_quiet}, the pool ran out")
    print(
        f"explanations: {n - generated}/{n} from /chess-coach, "
        f"{generated} auto-generated from the drill record"
        + ("  (run /chess-coach to replace them)" if generated else "")
    )
    return 0


def _tick(done: int, total: int, verbose: bool) -> None:
    if verbose or done % 10 == 0 or done == total:
        print(f"  deepened {done}/{total}", flush=True)


def write_drills_js(path: Path, payload: dict[str, Any]) -> Path:
    """``window.DRILLS = {...};`` — the ``file://`` fallback for the viewer."""
    body = json.dumps(payload, indent=2, ensure_ascii=False)
    text = (
        "// generated by `python -m chesscoach drills` — do not edit, gitignored.\n"
        "// file:// fallback for viewer/app.js; `serve` uses GET /api/drills instead.\n"
        f"window.DRILLS = {body};\n"
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)
    return path
