"""Mistake taxonomy — the tier-2-only tags from docs/DESIGN.md metric 5.

Every function here is **pure**: boards, moves and eval dicts in, tag strings
out. No engine calls, no I/O. That keeps the taxonomy unit-testable on
hand-constructed positions (see the tests at the bottom of this module, runnable
with ``python -m chesscoach.categories``).

Tag semantics (this docstring is the contract the patterns/drills builders read):

``hung_piece``
    The engine's refutation of the played move **captures on the square the
    played move landed on** *and wins material on balance*. You moved a piece
    somewhere it could just be taken. Requires ``severity >= mistake``.
    No SEE, but two cheap corrections keep even trades out (they were ~46% of
    the tag before): the refutation's :func:`capture_gain` must be
    ``>= MIN_MATERIAL_GAIN`` **after** subtracting whatever the played move
    itself captured on that square — so ``Qxd8+ Kxd8`` (an even queen trade)
    is not "hanging the queen", while ``Qd5?? exd5`` still is.
``left_piece_en_prise``
    The refutation is a capture on some **other** square that wins material —
    you moved something while a different piece was hanging.
    Requires ``severity >= mistake``.
``missed_free_material``
    The tier-2 best move is a **capture that wins material** and is worth
    ``>= MISSED_MATERIAL_CP`` (200 cp) more than what you played. "You could
    have just taken it." Skipped entirely when either side of the comparison is
    a **mate** score: mate folds to +-100000 cp, so every mate<->cp swing would
    otherwise clear the gate for free.
``missed_mate``
    A mate in ``<= MATE_HORIZON`` (6) was available to the mover before the move
    and is gone after it. Only ever emitted alongside a confirmed severity.
``allowed_mate``
    A mate in ``<= MATE_HORIZON`` for the **opponent** exists after the move and
    did not exist before it. Only ever emitted alongside a confirmed severity.
``back_rank``
    **Low confidence — hedge it in coaching.** The mating PV ends in mate in
    ``<= BACK_RANK_MATE_MOVES`` (4) delivered by a rook or queen landing on the
    mated king's own back rank, with that king on its back rank and at least 2
    of its 3 forward escape squares blocked by its own pawns. It is a sub-label
    that only ever accompanies ``missed_mate``/``allowed_mate``.
``endgame_technique``
    ``severity >= mistake`` and **both** sides have non-pawn material
    ``<= ENDGAME_NPM`` (8 = rook + minor). Not a pattern, a phase marker.

Tags are a list, order-stable, deduplicated. An empty list is normal: most
mistakes are positional and get no tag.
"""

from __future__ import annotations

from typing import Any, Mapping, Sequence

import chess

from . import evalutil, pgnutils

__all__ = [
    "PIECE_VALUE",
    "MISSED_MATERIAL_CP",
    "MATE_HORIZON",
    "BACK_RANK_MATE_MOVES",
    "ENDGAME_NPM",
    "ALL_TAGS",
    "LOW_CONFIDENCE_TAGS",
    "classify",
    "capture_gain",
    "is_back_rank_mate_pv",
]

#: Material values in pawns. The king is priceless and never captured.
PIECE_VALUE: dict[int, int] = {
    chess.PAWN: 1,
    chess.KNIGHT: 3,
    chess.BISHOP: 3,
    chess.ROOK: 5,
    chess.QUEEN: 9,
    chess.KING: 0,
}

#: docs/DESIGN.md: "best move (tier-2) wins >= 2 pawns of material vs played".
MISSED_MATERIAL_CP = 200
#: "mate <= 6 only, tier-2 only, never standalone triggers".
MATE_HORIZON = 6
#: "PV ends in mate <= 4".
BACK_RANK_MATE_MOVES = 4
#: "both sides' non-pawn material <= R+minor".
ENDGAME_NPM = 8
#: A capture has to win at least this much (pawns) to count as "winning material".
MIN_MATERIAL_GAIN = 2

ALL_TAGS = (
    "hung_piece",
    "left_piece_en_prise",
    "missed_free_material",
    "missed_mate",
    "allowed_mate",
    "back_rank",
    "endgame_technique",
)

#: docs/DESIGN.md marks these as low confidence; CLAUDE.md requires hedging them.
LOW_CONFIDENCE_TAGS = ("back_rank",)

_SEVERITY_RANK = {None: 0, "blunder_screen": 0, "inaccuracy": 1, "mistake": 2, "blunder": 3}


def _at_least(severity: str | None, floor: str) -> bool:
    return _SEVERITY_RANK.get(severity, 0) >= _SEVERITY_RANK[floor]


# ------------------------------------------------------------------ material


def _value(piece: chess.Piece | None) -> int:
    return PIECE_VALUE.get(piece.piece_type, 0) if piece else 0


def captured_piece(board: chess.Board, move: chess.Move) -> chess.Piece | None:
    """The piece *move* captures on *board* (handles en passant)."""
    if board.is_en_passant(move):
        return chess.Piece(chess.PAWN, not board.turn)
    return board.piece_at(move.to_square)


def capture_gain(board: chess.Board, move: chess.Move) -> int:
    """Crude material gain, in pawns, of playing *move* on *board*.

    Deliberately **not** a full SEE (docs/DESIGN.md: "no SEE"). One ply of
    recapture awareness is enough to separate "took a hanging rook" from
    "traded knights":

    * not a capture -> 0
    * capture of an undefended piece -> its full value (plus the promotion
      upgrade, when the capture also promotes)
    * capture of a defended piece -> value(captured) - value(capturer); a
      promotion that gets recaptured nets out to exactly the same thing (you
      traded the pawn, the new piece never survived).

    >>> b = chess.Board("4k3/8/8/8/8/8/3r4/3R1K2 w - - 0 1")   # rook hangs
    >>> capture_gain(b, chess.Move.from_uci("d1d2"))
    5
    >>> b = chess.Board("3rk3/8/8/8/8/8/3r4/3R1K2 w - - 0 1")  # rook defended
    >>> capture_gain(b, chess.Move.from_uci("d1d2"))
    0
    >>> capture_gain(b, chess.Move.from_uci("d1c1"))
    0
    >>> b = chess.Board("1r5k/P7/8/8/8/8/8/6K1 w - - 0 1")     # axb8=Q, loose
    >>> capture_gain(b, chess.Move.from_uci("a7b8q"))
    13
    >>> b = chess.Board("1r5k/P7/8/8/8/8/8/1r4K1 w - - 0 1")   # ...defended
    >>> capture_gain(b, chess.Move.from_uci("a7b8q"))
    4
    """
    if not board.is_capture(move):
        return 0
    victim = _value(captured_piece(board, move))
    attacker = _value(board.piece_at(move.from_square))
    # a promoting capture also converts the pawn into something better
    promo = (PIECE_VALUE.get(move.promotion, 0) - PIECE_VALUE[chess.PAWN]
             if move.promotion else 0)
    after = board.copy(stack=False)
    after.push(move)
    # defenders of the destination square from the side that just lost material
    if after.attackers(after.turn, move.to_square):
        return victim - attacker
    return victim + promo


# --------------------------------------------------------------- mate helpers


def _mate_for(ev: Mapping[str, Any] | None, color: chess.Color) -> int | None:
    """Distance-to-mate for *color* if it is mating within reach, else None."""
    if not ev:
        return None
    mate = ev.get("mate")
    if mate is None:
        return None
    mate = int(mate)
    if mate == 0:
        return None
    mating_white = mate > 0
    if mating_white != (color == chess.WHITE):
        return None
    return abs(mate)


def is_back_rank_mate_pv(board: chess.Board, pv: Sequence[chess.Move]) -> bool:
    """The documented low-confidence back-rank heuristic.

    *board* is the position the PV starts from; *pv* is the principal variation.
    True when the PV ends in mate within :data:`BACK_RANK_MATE_MOVES` moves,
    the mate is delivered by a rook or queen landing on the mated king's own
    back rank, that king is on its back rank, and >= 2 of the 3 squares directly
    in front of it are occupied by its own pawns.
    """
    if not pv or len(pv) > BACK_RANK_MATE_MOVES * 2:
        return False
    sim = board.copy(stack=False)
    last: chess.Move | None = None
    for move in pv:
        if move not in sim.legal_moves:
            return False
        last = move
        sim.push(move)
    if last is None or not sim.is_checkmate():
        return False

    mated = sim.turn  # side to move is the mated side
    king_sq = sim.king(mated)
    if king_sq is None:
        return False
    back_rank = 0 if mated == chess.WHITE else 7
    if chess.square_rank(king_sq) != back_rank:
        return False

    mating_piece = sim.piece_at(last.to_square)
    if mating_piece is None or mating_piece.piece_type not in (chess.ROOK, chess.QUEEN):
        return False
    if chess.square_rank(last.to_square) != back_rank:
        return False

    forward = back_rank + (1 if mated == chess.WHITE else -1)
    blocked = 0
    king_file = chess.square_file(king_sq)
    for file_ in (king_file - 1, king_file, king_file + 1):
        if not 0 <= file_ <= 7:
            continue
        piece = sim.piece_at(chess.square(file_, forward))
        if piece and piece.piece_type == chess.PAWN and piece.color == mated:
            blocked += 1
    return blocked >= 2


# ------------------------------------------------------------------ classify


def classify(
    *,
    board_before: chess.Board,
    played: chess.Move,
    severity: str | None,
    eval_before: Mapping[str, Any] | None = None,
    eval_after: Mapping[str, Any] | None = None,
    best_move: chess.Move | None = None,
    refutation_pv: Sequence[chess.Move] | None = None,
    best_pv: Sequence[chess.Move] | None = None,
) -> list[str]:
    """Tier-2 tags for one ply. See the module docstring for tag semantics.

    ``board_before``    position with the mover to move
    ``played``          the move actually played
    ``severity``        tier-2 severity (``None`` for "not a mistake")
    ``eval_before/after`` tier-2 **white-POV** eval dicts
    ``best_move``       multipv[0]'s first move
    ``refutation_pv``   engine PV **after** the played move (opponent to move)
    ``best_pv``         multipv[0]'s full PV from ``board_before``
    """
    tags: list[str] = []
    mover = board_before.turn
    opponent = not mover

    board_after = board_before.copy(stack=False)
    if played not in board_before.legal_moves:
        return tags
    board_after.push(played)

    refutation_pv = list(refutation_pv or [])
    refutation = refutation_pv[0] if refutation_pv else None

    # --- hung_piece / left_piece_en_prise -------------------------------
    if _at_least(severity, "mistake") and refutation is not None:
        if refutation in board_after.legal_moves and board_after.is_capture(refutation):
            gain = capture_gain(board_after, refutation)
            if refutation.to_square == played.to_square:
                # net of whatever the played move itself won on that square, so
                # a recapture (Qxd8+ Kxd8) is a trade, not a hung piece
                gain -= _value(captured_piece(board_before, played))
                if gain >= MIN_MATERIAL_GAIN:
                    tags.append("hung_piece")
            elif gain >= MIN_MATERIAL_GAIN:
                tags.append("left_piece_en_prise")

    # --- missed_free_material -------------------------------------------
    if (
        severity is not None
        and best_move is not None
        and best_move != played
        and board_before.is_capture(best_move)
        and capture_gain(board_before, best_move) >= MIN_MATERIAL_GAIN
        # a mate score folds to +-100000 in cp_scalar, so ANY mate<->cp swing
        # would clear the 200cp gate. Those plies are missed_mate/allowed_mate
        # territory; material is not what the lesson is about.
        and (eval_before or {}).get("mate") is None
        and (eval_after or {}).get("mate") is None
    ):
        gain_cp = _mover_cp(eval_before, mover) - _mover_cp(eval_after, mover)
        if gain_cp >= MISSED_MATERIAL_CP:
            tags.append("missed_free_material")

    # --- missed_mate / allowed_mate -------------------------------------
    if severity is not None:
        had = _mate_for(eval_before, mover)
        keeps = _mate_for(eval_after, mover)
        if had is not None and had <= MATE_HORIZON and keeps is None:
            tags.append("missed_mate")

        allowed = _mate_for(eval_after, opponent)
        already = _mate_for(eval_before, opponent)
        if allowed is not None and allowed <= MATE_HORIZON and already is None:
            tags.append("allowed_mate")

    # --- back_rank (sub-label of the mate tags only) --------------------
    if "allowed_mate" in tags and is_back_rank_mate_pv(board_after, refutation_pv):
        tags.append("back_rank")
    elif "missed_mate" in tags and is_back_rank_mate_pv(board_before, list(best_pv or [])):
        tags.append("back_rank")

    # --- endgame_technique ----------------------------------------------
    if _at_least(severity, "mistake"):
        npm_w = pgnutils.nonpawn_material(board_before, chess.WHITE)
        npm_b = pgnutils.nonpawn_material(board_before, chess.BLACK)
        if npm_w <= ENDGAME_NPM and npm_b <= ENDGAME_NPM:
            tags.append("endgame_technique")

    seen: set[str] = set()
    return [t for t in tags if not (t in seen or seen.add(t))]


def _mover_cp(ev: Mapping[str, Any] | None, mover: chess.Color) -> int:
    """White-POV eval dict -> mover-POV centipawn scalar."""
    cp = evalutil.cp_scalar(ev)
    return cp if mover == chess.WHITE else -cp


# ------------------------------------------------------------------- self-test


def _selftest() -> int:  # pragma: no cover - developer entry point
    """Hand-constructed positions for every tag.

    Run with ``python -m chesscoach.categories``. Every board below is a legal
    position and every move/PV is legal in it — ``classify`` silently drops
    illegal input, so a typo would show up as a missing tag, not an error.
    """
    failures = 0
    results: list[tuple[bool, str]] = []
    M = chess.Move.from_uci

    def check(name: str, got: Any, want: Any) -> None:
        nonlocal failures
        ok = got == want
        if not ok:
            failures += 1
        results.append((ok, f"{name}: got {got!r} want {want!r}"))

    # 1. hung_piece — black plays Qd5?? and exd5 takes it on the square it landed on.
    hang = chess.Board("3qk3/8/8/8/4P3/8/8/4K3 b - - 0 1")
    hp = classify(
        board_before=hang,
        played=M("d8d5"),
        severity="blunder",
        eval_before={"cp": 0, "mate": None},
        eval_after={"cp": 900, "mate": None},
        best_move=M("e8e7"),
        refutation_pv=[M("e4d5")],
    )
    check("hung_piece", "hung_piece" in hp, True)
    check("hung_piece/not-also-en-prise", "left_piece_en_prise" in hp, False)

    # ...and not tagged below the mistake floor.
    hp_low = classify(
        board_before=hang,
        played=M("d8d5"),
        severity="inaccuracy",
        eval_before={"cp": 0, "mate": None},
        eval_after={"cp": 900, "mate": None},
        refutation_pv=[M("e4d5")],
    )
    check("hung_piece/inaccuracy-floor", "hung_piece" in hp_low, False)

    # ...and an EVEN RECAPTURE is a trade, not a hung piece: Qxd8+ Kxd8.
    trade = chess.Board("3qk3/8/8/8/8/8/8/3QK3 w - - 0 1")
    tr = classify(
        board_before=trade,
        played=M("d1d8"),
        severity="blunder",
        eval_before={"cp": 0, "mate": None},
        eval_after={"cp": -300, "mate": None},
        best_move=M("e1e2"),
        refutation_pv=[M("e8d8")],
    )
    check("queen-trade/not-hung_piece", "hung_piece" in tr, False)
    check("queen-trade/not-en-prise", "left_piece_en_prise" in tr, False)

    # ...but a LOSING recapture still tags: Nxd6?? Kxd6 is a knight for a pawn.
    uneven = chess.Board("8/2k5/3p4/8/4N3/8/8/4K3 w - - 0 1")
    un = classify(
        board_before=uneven,
        played=M("e4d6"),
        severity="blunder",
        eval_before={"cp": 0, "mate": None},
        eval_after={"cp": -300, "mate": None},
        best_move=M("e1e2"),
        refutation_pv=[M("c7d6")],
    )
    check("knight-for-a-pawn/hung_piece", "hung_piece" in un, True)

    # 2. left_piece_en_prise — white shuffles the king, Rxh2 takes the loose knight.
    enp = chess.Board("4k3/8/8/8/8/8/r6N/4K3 w - - 0 1")
    lp = classify(
        board_before=enp,
        played=M("e1f1"),
        severity="blunder",
        eval_before={"cp": 0, "mate": None},
        eval_after={"cp": -300, "mate": None},
        best_move=M("h2f3"),
        refutation_pv=[M("a2h2")],
    )
    check("left_piece_en_prise", "left_piece_en_prise" in lp, True)
    check("left_piece_en_prise/not-hung", "hung_piece" in lp, False)

    # a one-pawn grab is below MIN_MATERIAL_GAIN and must not tag.
    enp_small = chess.Board("4k3/8/8/8/8/8/r6P/4K3 w - - 0 1")
    lp_small = classify(
        board_before=enp_small,
        played=M("e1f1"),
        severity="blunder",
        eval_before={"cp": 0, "mate": None},
        eval_after={"cp": -100, "mate": None},
        refutation_pv=[M("a2h2")],
    )
    check("left_piece_en_prise/pawn-only", "left_piece_en_prise" in lp_small, False)

    # 3. missed_free_material — exd5 wins the queen, Ke2 does not.
    free = chess.Board("4k3/8/8/3q4/4P3/8/8/4K3 w - - 0 1")
    mfm = classify(
        board_before=free,
        played=M("e1e2"),
        severity="blunder",
        eval_before={"cp": 900, "mate": None},
        eval_after={"cp": 0, "mate": None},
        best_move=M("e4d5"),
    )
    check("missed_free_material", "missed_free_material" in mfm, True)

    mfm_small = classify(
        board_before=free,
        played=M("e1e2"),
        severity="inaccuracy",
        eval_before={"cp": 100, "mate": None},
        eval_after={"cp": 50, "mate": None},
        best_move=M("e4d5"),
    )
    check("missed_free_material/small-gap", "missed_free_material" in mfm_small, False)

    # a mate<->cp swing folds to +-100000 cp and must NOT buy the 200cp gate.
    mfm_mate = classify(
        board_before=free,
        played=M("e1e2"),
        severity="blunder",
        eval_before={"cp": None, "mate": 4},
        eval_after={"cp": 0, "mate": None},
        best_move=M("e4d5"),
    )
    check("missed_free_material/mate-swing", "missed_free_material" in mfm_mate, False)
    mfm_mate_after = classify(
        board_before=free,
        played=M("e1e2"),
        severity="blunder",
        eval_before={"cp": 300, "mate": None},
        eval_after={"cp": None, "mate": -3},
        best_move=M("e4d5"),
    )
    check("missed_free_material/mate-after", "missed_free_material" in mfm_mate_after, False)

    # 4. missed_mate — Ra8# was there; Kh1 threw it away.
    mate_board = chess.Board("6k1/5ppp/8/8/8/8/5PPP/R5K1 w - - 0 1")
    mm = classify(
        board_before=mate_board,
        played=M("g1h1"),
        severity="mistake",
        eval_before={"cp": None, "mate": 2},
        eval_after={"cp": 300, "mate": None},
        best_move=M("a1a8"),
        best_pv=[M("a1a8")],
    )
    check("missed_mate", "missed_mate" in mm, True)
    check("missed_mate/back_rank-sublabel", "back_rank" in mm, True)

    # 5. allowed_mate + back_rank — ...Kh8?? walks into Ra8#.
    br_board = chess.Board("6k1/5ppp/8/8/8/8/5PPP/R5K1 b - - 0 1")
    br = classify(
        board_before=br_board,
        played=M("g8h8"),
        severity="blunder",
        eval_before={"cp": 0, "mate": None},
        eval_after={"cp": None, "mate": 1},
        best_move=M("g7g6"),
        refutation_pv=[M("a1a8")],
    )
    check("allowed_mate", "allowed_mate" in br, True)
    check("back_rank", "back_rank" in br, True)

    # a king with luft is not a back-rank pattern (and Ra8 is not even check).
    luft_board = chess.Board("6k1/5pp1/7p/8/8/8/5PPP/R5K1 b - - 0 1")
    luft = classify(
        board_before=luft_board,
        played=M("g8h7"),
        severity="blunder",
        eval_before={"cp": 0, "mate": None},
        eval_after={"cp": None, "mate": 1},
        refutation_pv=[M("a1a8")],
    )
    check("back_rank/luft", "back_rank" in luft, False)
    check("back_rank/luft-still-allowed_mate", "allowed_mate" in luft, True)

    # 6. scholar's mate — ...a6?? allows Qxf7#, but that is not a back-rank mate.
    scholar = chess.Board(
        "r1bqkbnr/pppp1ppp/2n5/4p3/2B1P3/5Q2/PPPP1PPP/RNB1K1NR b KQkq - 0 1"
    )
    sm = classify(
        board_before=scholar,
        played=M("a7a6"),
        severity="blunder",
        eval_before={"cp": 30, "mate": None},
        eval_after={"cp": None, "mate": 1},
        best_move=M("d8e7"),
        refutation_pv=[M("f3f7")],
    )
    check("scholars-mate/allowed_mate", "allowed_mate" in sm, True)
    check("scholars-mate/not-back_rank", "back_rank" in sm, False)
    check("scholars-mate/not-hung_piece", "hung_piece" in sm, False)
    check("scholars-mate/not-en-prise", "left_piece_en_prise" in sm, False)

    # 7. endgame_technique — R vs bare king is inside ENDGAME_NPM for both sides.
    eg = chess.Board("8/5k2/8/8/8/8/5K2/R7 w - - 0 40")
    eg_tags = classify(
        board_before=eg,
        played=M("a1a2"),
        severity="mistake",
        eval_before={"cp": 500, "mate": None},
        eval_after={"cp": 20, "mate": None},
        best_move=M("a1a7"),
    )
    check("endgame_technique", "endgame_technique" in eg_tags, True)

    mid = chess.Board(
        "r1bqkbnr/pppp1ppp/2n5/4p3/2B1P3/5Q2/PPPP1PPP/RNB1K1NR w KQkq - 0 1"
    )
    mid_tags = classify(
        board_before=mid,
        played=M("f3f5"),
        severity="mistake",
        eval_before={"cp": 30, "mate": None},
        eval_after={"cp": -100, "mate": None},
        best_move=M("g1f3"),
    )
    check("endgame_technique/middlegame", "endgame_technique" in mid_tags, False)

    # 8. severity=None never produces a tag, whatever the evals say.
    quiet = classify(
        board_before=free,
        played=M("e1e2"),
        severity=None,
        eval_before={"cp": 900, "mate": None},
        eval_after={"cp": 0, "mate": None},
        best_move=M("e4d5"),
        refutation_pv=[M("d5d1")],
    )
    check("severity-none", quiet, [])

    # 9. an illegal refutation (stale PV) is dropped instead of raising.
    stale = classify(
        board_before=hang,
        played=M("d8d5"),
        severity="blunder",
        eval_before={"cp": 0, "mate": None},
        eval_after={"cp": 900, "mate": None},
        refutation_pv=[M("h1h8")],
    )
    check("illegal-refutation", stale, [])

    for ok, line in results:
        print(("  ok   " if ok else "  FAIL ") + line)
    print(f"categories self-test: {len(results) - failures}/{len(results)} passed")
    return failures


if __name__ == "__main__":  # pragma: no cover
    import doctest

    dt = doctest.testmod()
    print(f"categories doctests: {dt.attempted - dt.failed}/{dt.attempted} passed")
    raise SystemExit(1 if (_selftest() or dt.failed) else 0)
