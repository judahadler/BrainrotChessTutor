"""PGN -> per-ply dicts: clocks, elapsed time, premove flag, game phase.

Clock semantics (docs/DESIGN.md, metric 2):

    ``[%clk H:MM:SS(.d)]`` is the time remaining **after** the move was played.
    So the pre-move clock is the *previous own move's* clk, and

        elapsed = clk_before - clk_after + increment

    because chess.com credits the increment at the end of each of your moves.
    For a side's first move, ``clk_before`` is the base time from the game's
    time control (``"60+1"`` -> base 60, inc 1).

Everything here is pure parsing — zero engine cost. Missing ``[%clk]`` tags
degrade gracefully to ``clk_after=None, elapsed=None, premove=False``.

>>> parse_time_control("60+1")
(60.0, 1.0)
>>> parse_time_control("180")
(180.0, 0.0)
>>> parse_clk("[%clk 0:00:59.9]")
59.9
>>> parse_clk("no clock here") is None
True
"""

from __future__ import annotations

import io
import re
from typing import Any, Iterator

import chess
import chess.pgn

__all__ = [
    "PREMOVE_MAX_ELAPSED",
    "parse_clk",
    "parse_time_control",
    "nonpawn_material",
    "phase",
    "iter_raw_plies",
    "plies_from_pgn",
    "read_game",
    "game_headers",
]

#: docs/DESIGN.md metric 4: "Elapsed <= 0.2s in 1+0 ~ premove".
PREMOVE_MAX_ELAPSED = 0.2

_CLK_RE = re.compile(r"\[%clk\s+(\d+):(\d{1,2}):(\d{1,2}(?:\.\d+)?)\s*\]")
_TC_RE = re.compile(r"^\s*(\d+)\s*(?:\+\s*(\d+))?\s*$")

#: Non-pawn piece values used for phase detection.
_PIECE_VALUE = {chess.KNIGHT: 3, chess.BISHOP: 3, chess.ROOK: 5, chess.QUEEN: 9}

#: docs/DESIGN.md: "opening = ... first 8 full moves".
OPENING_MAX_FULLMOVE = 8
#: Endgame when neither side has more than a rook + minor (8), or the two sides
#: together have <= 10 (covers lone-queen technical endings).
ENDGAME_MAX_SIDE = 8
ENDGAME_MAX_TOTAL = 10


# ------------------------------------------------------------------ parsing


def parse_clk(comment: str | None) -> float | None:
    """Seconds remaining from a ``[%clk H:MM:SS(.d)]`` comment, else ``None``.

    >>> parse_clk("[%clk 0:01:00]")
    60.0
    >>> parse_clk("{ [%clk 0:00:02.4] }")
    2.4
    >>> parse_clk(None) is None
    True
    """
    if not comment:
        return None
    m = _CLK_RE.search(comment)
    if not m:
        return None
    hours, minutes, seconds = m.group(1), m.group(2), m.group(3)
    return round(int(hours) * 3600 + int(minutes) * 60 + float(seconds), 3)


def parse_time_control(time_control: str | None) -> tuple[float, float]:
    """``"60+1"`` -> ``(60.0, 1.0)``. Unparseable/daily controls -> ``(0.0, 0.0)``.

    >>> parse_time_control("600+5")
    (600.0, 5.0)
    >>> parse_time_control("1/259200")
    (0.0, 0.0)
    >>> parse_time_control(None)
    (0.0, 0.0)
    """
    if not time_control:
        return (0.0, 0.0)
    m = _TC_RE.match(str(time_control))
    if not m:
        return (0.0, 0.0)
    return (float(m.group(1)), float(m.group(2) or 0))


# -------------------------------------------------------------------- phase


def nonpawn_material(board: chess.Board, color: chess.Color) -> int:
    """Sum of N/B/R/Q values for *color* (kings and pawns excluded).

    >>> nonpawn_material(chess.Board(), chess.WHITE)
    31
    """
    total = 0
    for piece_type, value in _PIECE_VALUE.items():
        total += value * len(board.pieces(piece_type, color))
    return total


def phase(board: chess.Board) -> str:
    """``"opening" | "middlegame" | "endgame"`` by move number + non-pawn material.

    >>> phase(chess.Board())
    'opening'
    >>> phase(chess.Board("8/5k2/8/8/8/8/5K2/6R1 w - - 0 40"))
    'endgame'
    >>> phase(chess.Board("r2q1rk1/ppp2ppp/2np1n2/2b1p3/2B1P3/2NP1N2/PPP2PPP/R2Q1RK1 w - - 0 9"))
    'middlegame'
    """
    npm_w = nonpawn_material(board, chess.WHITE)
    npm_b = nonpawn_material(board, chess.BLACK)
    if max(npm_w, npm_b) <= ENDGAME_MAX_SIDE or (npm_w + npm_b) <= ENDGAME_MAX_TOTAL:
        return "endgame"
    if board.fullmove_number <= OPENING_MAX_FULLMOVE:
        return "opening"
    return "middlegame"


# ----------------------------------------------------------------- PGN walk


def read_game(pgn_text: str) -> chess.pgn.Game | None:
    """Parse the first game from a PGN string (``None`` if unparseable)."""
    if not pgn_text:
        return None
    return chess.pgn.read_game(io.StringIO(pgn_text))


def game_headers(game: chess.pgn.Game) -> dict[str, str]:
    """PGN headers as a plain dict."""
    return {k: v for k, v in game.headers.items()}


def iter_raw_plies(game: chess.pgn.Game) -> Iterator[dict[str, Any]]:
    """Yield one dict per mainline ply, *before* clock post-processing.

    Keys: ``ply, move_number, side, san, uci, fen_before, clk_after, phase``.
    """
    board = game.board()
    ply = 0
    for node in game.mainline():
        move = node.move
        if move is None:
            continue
        ply += 1
        side = "w" if board.turn == chess.WHITE else "b"
        yield {
            "ply": ply,
            "move_number": board.fullmove_number,
            "side": side,
            "san": board.san(move),
            "uci": move.uci(),
            "fen_before": board.fen(),
            "clk_after": parse_clk(node.comment),
            "phase": phase(board),
            "clk_before": None,
            "elapsed": None,
            "premove": False,
        }
        board.push(move)


def plies_from_pgn(
    pgn_text: str,
    time_control: str | None = None,
    *,
    premove_max_elapsed: float = PREMOVE_MAX_ELAPSED,
) -> list[dict[str, Any]]:
    """Full per-ply list with ``clk_before`` / ``elapsed`` / ``premove`` filled in.

    *time_control* defaults to the PGN's ``TimeControl`` header. Pass the value
    from ``data/games/index.json`` when you have it — chess.com's header and the
    game record agree, but the index is the contract.
    """
    game = read_game(pgn_text)
    if game is None:
        return []
    if time_control is None:
        time_control = game.headers.get("TimeControl")
    plies = list(iter_raw_plies(game))
    annotate_clocks(plies, time_control, premove_max_elapsed=premove_max_elapsed)
    return plies


def annotate_clocks(
    plies: list[dict[str, Any]],
    time_control: str | None,
    *,
    premove_max_elapsed: float = PREMOVE_MAX_ELAPSED,
) -> list[dict[str, Any]]:
    """In-place: fill ``clk_before``, ``elapsed``, ``premove`` on *plies*.

    ``clk_before`` is the previous own move's ``clk_after`` (base time for a
    side's first move); ``elapsed = clk_before - clk_after + increment``,
    floored at 0. All three stay ``None``/``False`` when the clk tag is absent.

    >>> ps = [{"side": "w", "clk_after": 58.5}, {"side": "b", "clk_after": 59.9},
    ...       {"side": "w", "clk_after": 57.4}]
    >>> _ = annotate_clocks(ps, "60+1")
    >>> [p["elapsed"] for p in ps]
    [2.5, 1.1, 2.1]
    >>> [p["premove"] for p in ps]
    [False, False, False]
    >>> ps[2]["clk_before"]
    58.5
    """
    base, inc = parse_time_control(time_control)
    last_own: dict[str, float | None] = {"w": base or None, "b": base or None}

    for p in plies:
        side = p["side"]
        clk_after = p.get("clk_after")
        clk_before = last_own.get(side)
        p["clk_before"] = clk_before
        if clk_after is None or clk_before is None:
            p["elapsed"] = None
            p["premove"] = False
        else:
            elapsed = round(max(0.0, clk_before - clk_after + inc), 3)
            p["elapsed"] = elapsed
            p["premove"] = elapsed <= premove_max_elapsed
        if clk_after is not None:
            last_own[side] = clk_after
    return plies


if __name__ == "__main__":  # pragma: no cover
    import doctest

    failures, tests = doctest.testmod()
    print(f"pgnutils doctests: {tests - failures}/{tests} passed")
    raise SystemExit(1 if failures else 0)
