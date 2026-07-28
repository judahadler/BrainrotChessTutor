"""THE ONLY engine-eval conversion module.

docs/DESIGN.md, "PovScore discipline": raw ``.score()`` calls (which return
``None`` on mate) are forbidden outside this module. Everything else in the
codebase speaks two shapes only:

* **eval dict** — ``{"cp": int|None, "mate": int|None}``, always **WHITE-POV**.
  Exactly one of the two is non-null. ``mate`` is a signed int: ``+3`` = white
  mates in 3, ``-2`` = black mates in 2.
* **win probability** — a float in ``[0.001, 0.999]`` from the **mover's**
  perspective.

Public API::

    to_white_cp(povscore, board_turn=None) -> {"cp", "mate"}
    winprob(eval_dict, mover_color)        -> float
    wp_drop(wp_before, wp_after)           -> float
    cp_scalar(eval_dict)                   -> int   (mate folded to +/-MATE_CP)
    is_mate(eval_dict)                     -> bool

Doctests (run: ``python -m doctest chesscoach/evalutil.py -v``):

>>> to_white_cp({"cp": 25, "mate": None})
{'cp': 25, 'mate': None}
>>> winprob({"cp": 0, "mate": None}, "w")
0.5
>>> winprob({"cp": 0, "mate": None}, "b")
0.5
>>> round(winprob({"cp": 400, "mate": None}, "w"), 4)
0.9091
>>> round(winprob({"cp": 400, "mate": None}, "b"), 4)
0.0909
>>> winprob({"cp": None, "mate": 3}, "w")
0.999
>>> winprob({"cp": None, "mate": 3}, "b")
0.001
>>> winprob({"cp": None, "mate": -1}, "b")
0.999
>>> wp_drop(0.53, 0.31)
0.22
>>> wp_drop(0.31, 0.53)
0.0
>>> cp_scalar({"cp": None, "mate": -4})
-99996
"""

from __future__ import annotations

from typing import Any, Mapping

__all__ = [
    "CP_SCALE",
    "CP_CLAMP",
    "WP_MIN",
    "WP_MAX",
    "MATE_CP",
    "EvalDict",
    "to_white_cp",
    "winprob",
    "wp_drop",
    "cp_scalar",
    "is_mate",
    "eval_from_cp",
    "eval_from_mate",
    "format_eval",
]

#: Logistic scale in centipawns. 400 makes +1.00 ≈ 64% and +3.00 ≈ 85% — steeper
#: than a classical-chess curve, which is right for bullet where a piece is
#: usually the game.
CP_SCALE: float = 400.0

#: Centipawns are clamped before the logistic so ±40 pawns doesn't overflow.
CP_CLAMP: int = 2000

WP_MIN: float = 0.001
WP_MAX: float = 0.999

#: Scalar stand-in for mate when a single comparable number is needed.
MATE_CP: int = 100_000

EvalDict = dict[str, Any]


# --------------------------------------------------------------- construction


def eval_from_cp(cp: int) -> EvalDict:
    """>>> eval_from_cp(-30)
    {'cp': -30, 'mate': None}
    """
    return {"cp": int(cp), "mate": None}


def eval_from_mate(mate: int) -> EvalDict:
    """>>> eval_from_mate(2)
    {'cp': None, 'mate': 2}
    """
    return {"cp": None, "mate": int(mate)}


def to_white_cp(povscore: Any, board_turn: Any = None) -> EvalDict:
    """Convert an engine score to a white-POV eval dict.

    Accepts, in order of preference:

    * ``chess.engine.PovScore`` — POV is intrinsic, *board_turn* is ignored.
    * ``chess.engine.Score`` (``Cp``/``Mate``, i.e. a *relative* score) — then
      *board_turn* is required to know whose POV it is
      (``chess.WHITE``/``True``/``"w"`` or ``chess.BLACK``/``False``/``"b"``).
    * an eval dict already in white POV — returned normalized (idempotent).
    * ``None`` — returns ``{"cp": None, "mate": None}``.

    Mate is read with ``.mate()``; ``.score()`` returning ``None`` on mate is
    exactly the trap this function exists to contain.

    >>> import chess, chess.engine as ce
    >>> to_white_cp(ce.PovScore(ce.Cp(35), chess.WHITE))
    {'cp': 35, 'mate': None}
    >>> to_white_cp(ce.PovScore(ce.Cp(35), chess.BLACK))
    {'cp': -35, 'mate': None}
    >>> to_white_cp(ce.PovScore(ce.Mate(2), chess.BLACK))
    {'cp': None, 'mate': -2}
    >>> to_white_cp(ce.Mate(-1), chess.WHITE)
    {'cp': None, 'mate': -1}
    >>> to_white_cp(ce.Cp(20), "b")
    {'cp': -20, 'mate': None}
    """
    if povscore is None:
        return {"cp": None, "mate": None}

    if isinstance(povscore, Mapping):
        cp = povscore.get("cp")
        mate = povscore.get("mate")
        if mate is not None:
            return eval_from_mate(mate)
        if cp is not None:
            return eval_from_cp(cp)
        return {"cp": None, "mate": None}

    white_score = getattr(povscore, "white", None)
    if callable(white_score):  # PovScore
        score = povscore.white()
    else:  # relative Score
        if board_turn is None:
            raise ValueError(
                "to_white_cp() needs board_turn for a relative Score "
                "(pass a PovScore instead, or the side to move)."
            )
        score = povscore if _is_white(board_turn) else -povscore

    mate = score.mate()
    if mate is not None:
        return eval_from_mate(mate)
    cp = score.score()
    if cp is None:  # MateGiven / unexpected sentinel
        return eval_from_mate(0)
    return eval_from_cp(cp)


# ------------------------------------------------------------------ win prob


def _is_white(color: Any) -> bool:
    """Normalize a color-ish value to a bool (True == white).

    >>> _is_white("w"), _is_white("Black"), _is_white(True), _is_white(0)
    (True, False, True, False)
    """
    if isinstance(color, bool):
        return color
    if isinstance(color, int):
        return bool(color)
    if isinstance(color, str):
        c = color.strip().lower()
        if c in ("w", "white"):
            return True
        if c in ("b", "black"):
            return False
    raise ValueError(f"unrecognized color: {color!r}")


def is_mate(eval_dict: Mapping[str, Any] | None) -> bool:
    """>>> is_mate({"cp": None, "mate": -1}), is_mate({"cp": 10, "mate": None})
    (True, False)
    """
    return bool(eval_dict) and eval_dict.get("mate") is not None


def winprob(eval_dict: Mapping[str, Any] | None, mover_color: Any) -> float:
    """Win probability for *mover_color* given a WHITE-POV eval dict.

    Logistic on centipawns: ``1 / (1 + 10 ** (-cp / CP_SCALE))``, clamped to
    ``[WP_MIN, WP_MAX]`` so a forced mate is always more extreme than any cp
    score. Mate maps to 0.999 for the mating side / 0.001 for the mated side.
    ``mate == 0`` means "the side to move is already mated" and reads as a loss
    for white.

    A null eval (neither cp nor mate) yields 0.5 rather than raising — callers
    dealing with unanalyzed plies shouldn't have to special-case it.

    >>> round(winprob({"cp": 100, "mate": None}, "w"), 4)
    0.6401
    >>> round(winprob({"cp": -100, "mate": None}, "b"), 4)
    0.6401
    >>> winprob({"cp": None, "mate": None}, "w")
    0.5
    >>> winprob({"cp": 9999, "mate": None}, "w")
    0.999
    """
    white_pov = _white_pov_wp(eval_dict)
    return round(white_pov if _is_white(mover_color) else 1.0 - white_pov, 6)


def _white_pov_wp(eval_dict: Mapping[str, Any] | None) -> float:
    if not eval_dict:
        return 0.5
    mate = eval_dict.get("mate")
    if mate is not None:
        return WP_MAX if int(mate) > 0 else WP_MIN
    cp = eval_dict.get("cp")
    if cp is None:
        return 0.5
    cp = max(-CP_CLAMP, min(CP_CLAMP, int(cp)))
    wp = 1.0 / (1.0 + 10.0 ** (-cp / CP_SCALE))
    return max(WP_MIN, min(WP_MAX, wp))


def wp_drop(wp_before: float, wp_after: float) -> float:
    """``max(0, wp_before - wp_after)``, rounded to kill float noise.

    Both arguments must already be from the **same** perspective — the mover's.

    >>> wp_drop(0.9, 0.2)
    0.7
    >>> wp_drop(0.5, 0.5)
    0.0
    """
    return round(max(0.0, float(wp_before) - float(wp_after)), 6)


def cp_scalar(eval_dict: Mapping[str, Any] | None, mate_cp: int = MATE_CP) -> int:
    """Fold an eval dict to one comparable white-POV integer.

    Useful for "|eval| < 100" style bucketing in ``patterns``. Mate in N becomes
    ``±(mate_cp - N)`` so faster mates sort ahead of slower ones.

    >>> cp_scalar({"cp": -45, "mate": None})
    -45
    >>> cp_scalar({"cp": None, "mate": 1})
    99999
    >>> cp_scalar(None)
    0
    """
    if not eval_dict:
        return 0
    mate = eval_dict.get("mate")
    if mate is not None:
        mate = int(mate)
        if mate == 0:
            return -mate_cp
        sign = 1 if mate > 0 else -1
        return sign * (mate_cp - abs(mate))
    cp = eval_dict.get("cp")
    return 0 if cp is None else int(cp)


def format_eval(eval_dict: Mapping[str, Any] | None) -> str:
    """Human-readable white-POV eval, for reports and log lines.

    >>> format_eval({"cp": 135, "mate": None})
    '+1.35'
    >>> format_eval({"cp": None, "mate": -3})
    '#-3'
    >>> format_eval(None)
    '?'
    """
    if not eval_dict:
        return "?"
    if eval_dict.get("mate") is not None:
        return f"#{int(eval_dict['mate']):+d}"
    cp = eval_dict.get("cp")
    if cp is None:
        return "?"
    return f"{cp / 100.0:+.2f}"


if __name__ == "__main__":  # pragma: no cover
    import doctest

    failures, tests = doctest.testmod()
    print(f"evalutil doctests: {tests - failures}/{tests} passed")
    raise SystemExit(1 if failures else 0)
