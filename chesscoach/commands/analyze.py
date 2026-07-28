"""``analyze`` — two-tier deterministic Stockfish analysis, one file per game.

docs/DESIGN.md, "analyze":

**Tier 1 (screen).** Every ply of every game gets exactly one ``screen_nodes``
search — user moves *and* opponent moves, because opponent data is what makes
punish rates and the peer baseline possible at zero extra engine cost. Only the
blunder tier is trusted at this depth; tier-1 evals exist to find candidates.

**Tier 2 (verify).** Any ply whose *screening* win-probability drop clears the
candidate cut is re-searched at ``verify_nodes`` with ``multipv_verify`` lines,
**and** the position after the played move is searched again at ``verify_nodes``
for an authoritative ``eval_after`` plus the refutation. Only tier-2 numbers are
written as authoritative eval / best move / severity / tags.

Positions are shared between plies: ``fen_before`` of ply *i+1* is the position
after ply *i*, so a game of N plies costs N+1 screening searches, not 2N.

**Resume.** One file per game at ``data/analysis/games/{uuid}.json``, written
temp-then-rename; file presence plus a matching ``config_fingerprint`` means
done. Ctrl-C mid-game discards only that game.

Everything eval-shaped goes through :mod:`chesscoach.evalutil`; every tag comes
from :mod:`chesscoach.categories`; the engine is always
:class:`chesscoach.engine.Engine` (fresh ``game=`` per call, node limits only).
"""

from __future__ import annotations

import argparse
import time
from typing import Any

import chess

from .. import categories, config as config_mod, engine as engine_mod, evalutil, paths, pgnutils
from ..jsonio import read_json, write_json_atomic

__all__ = [
    "add_arguments",
    "main",
    "scaled_thresholds",
    "severity_for",
    "analyze_game",
    "select_games",
]

#: docs/DESIGN.md metric 5: "plies < 8 only classified at blunder tier".
EARLY_PLY_CUTOFF = 8

#: Rating-band scaling of the severity thresholds. The config defaults describe a
#: ~1200 player; a 700 player's every third move clears them, a 2000 player's
#: barely any do. One linear knob, clamped, so the taxonomy stays legible:
#: factor = 1 + (1200 - band) * BAND_SLOPE, in [BAND_MIN, BAND_MAX].
BAND_REFERENCE = 1200
BAND_SLOPE = 0.0004
BAND_MIN = 0.8
BAND_MAX = 1.4


# ------------------------------------------------------------------ CLI flags


def add_arguments(parser: argparse.ArgumentParser) -> None:  # pragma: no cover
    parser.add_argument("--limit", type=int, default=None,
                        help="most recent N games (default: config game_limit)")
    parser.add_argument("--uuid", default=None, help="analyze a single game by uuid")
    parser.add_argument("--force", action="store_true", help="re-analyze even if cached")
    parser.add_argument("--all", action="store_true",
                        help="analyze every indexed game, ignoring game_limit")


# ------------------------------------------------------------------ thresholds


def scaled_thresholds(cfg: dict[str, Any]) -> dict[str, float]:
    """Config severity thresholds scaled by ``rating_band``.

    >>> scaled_thresholds({"rating_band": 1200,
    ...                    "thresholds": {"inaccuracy": 0.10, "mistake": 0.18,
    ...                                   "blunder": 0.28}})
    {'inaccuracy': 0.1, 'mistake': 0.18, 'blunder': 0.28}
    >>> scaled_thresholds({"rating_band": 700,
    ...                    "thresholds": {"inaccuracy": 0.10, "mistake": 0.18,
    ...                                   "blunder": 0.28}})
    {'inaccuracy': 0.12, 'mistake': 0.216, 'blunder': 0.336}
    """
    base = dict(cfg.get("thresholds") or {})
    band = int(cfg.get("rating_band") or BAND_REFERENCE)
    factor = 1.0 + (BAND_REFERENCE - band) * BAND_SLOPE
    factor = max(BAND_MIN, min(BAND_MAX, factor))
    return {k: round(float(v) * factor, 4) for k, v in base.items()}


def candidate_cut(cfg: dict[str, Any], thresholds: dict[str, float]) -> float:
    """Screening wp-drop at which a ply earns a tier-2 search.

    ``candidate_wp_drop`` from config, but never above the scaled inaccuracy
    threshold — otherwise a high rating band would silently stop verifying the
    very plies it wants to classify.

    >>> candidate_cut({"candidate_wp_drop": 0.10}, {"inaccuracy": 0.08})
    0.08
    >>> candidate_cut({"candidate_wp_drop": 0.10}, {"inaccuracy": 0.12})
    0.1
    """
    cut = float(cfg.get("candidate_wp_drop", 0.10))
    inacc = thresholds.get("inaccuracy")
    return min(cut, float(inacc)) if inacc is not None else cut


def severity_for(drop: float, thresholds: dict[str, float], ply: int = 99) -> str | None:
    """Tier-2 severity label for a mover-POV win-probability drop.

    Plies before :data:`EARLY_PLY_CUTOFF` are only labelled at the blunder tier
    (docs/DESIGN.md: opening theory noise is not a "mistake").

    >>> th = {"inaccuracy": 0.10, "mistake": 0.18, "blunder": 0.28}
    >>> severity_for(0.31, th), severity_for(0.20, th), severity_for(0.12, th)
    ('blunder', 'mistake', 'inaccuracy')
    >>> severity_for(0.05, th) is None
    True
    >>> severity_for(0.20, th, ply=3) is None
    True
    >>> severity_for(0.40, th, ply=3)
    'blunder'
    """
    if drop >= thresholds.get("blunder", 1.0):
        return "blunder"
    if ply < EARLY_PLY_CUTOFF:
        return None
    if drop >= thresholds.get("mistake", 1.0):
        return "mistake"
    if drop >= thresholds.get("inaccuracy", 1.0):
        return "inaccuracy"
    return None


def fingerprint_options(cfg: dict[str, Any], thresholds: dict[str, float]) -> dict[str, Any]:
    """Options half of the resume fingerprint.

    Engine options plus the knobs that change the *labels* (band-scaled
    thresholds, candidate cut). Changing a threshold has to invalidate cached
    analysis, otherwise ``--force`` would be the only way to re-classify.
    """
    return {
        **(cfg.get("engine_options") or {}),
        "candidate_wp_drop": candidate_cut(cfg, thresholds),
        "rating_band": int(cfg.get("rating_band") or BAND_REFERENCE),
        "thresholds": thresholds,
    }


# ---------------------------------------------------------------- game picking


def select_games(
    index_games: list[dict[str, Any]],
    *,
    limit: int | None,
    uuid: str | None,
    take_all: bool,
    game_limit: int,
) -> list[dict[str, Any]]:
    """Which index entries to analyze. The index is oldest-first: take the TAIL.

    >>> games = [{"uuid": str(i)} for i in range(5)]
    >>> [g["uuid"] for g in select_games(games, limit=2, uuid=None,
    ...                                  take_all=False, game_limit=500)]
    ['3', '4']
    >>> [g["uuid"] for g in select_games(games, limit=None, uuid="1",
    ...                                  take_all=False, game_limit=500)]
    ['1']
    >>> len(select_games(games, limit=None, uuid=None, take_all=True, game_limit=2))
    5
    """
    if uuid:
        return [g for g in index_games if g.get("uuid") == uuid]
    if take_all:
        return list(index_games)
    n = limit if limit is not None else game_limit
    if n is None or n <= 0:
        return list(index_games)
    return list(index_games[-n:])


class _RawGames:
    """Lazy ``uuid -> raw chess.com game`` lookup across ``data/raw/YYYY-MM.json``."""

    def __init__(self) -> None:
        self._months: dict[str, dict[str, Any]] = {}

    def get(self, month: str, uuid: str) -> dict[str, Any] | None:
        table = self._months.get(month)
        if table is None:
            payload = read_json(paths.raw_month_path(month), default=None) or {}
            games = payload.get("games") if isinstance(payload, dict) else payload
            table = {g.get("uuid"): g for g in (games or []) if isinstance(g, dict)}
            self._months[month] = table
        return table.get(uuid)


def is_cached(uuid: str, fingerprint: str) -> bool:
    """True when a complete analysis for *uuid* at this fingerprint exists."""
    path = paths.analysis_game_path(uuid)
    if not path.exists():
        return False
    try:
        doc = read_json(path, default=None)
    except Exception:  # noqa: BLE001 — a corrupt file just means "redo it"
        return False
    return bool(doc) and doc.get("config_fingerprint") == fingerprint


# -------------------------------------------------------------------- analysis


def analyze_game(
    eng: engine_mod.Engine,
    cfg: dict[str, Any],
    entry: dict[str, Any],
    pgn_text: str,
    thresholds: dict[str, float],
    fingerprint: str,
) -> dict[str, Any] | None:
    """Analyze one game; returns the document for ``data/analysis/games/{uuid}.json``."""
    plies = pgnutils.plies_from_pgn(pgn_text, entry.get("time_control"))
    if not plies:
        return None

    screen_nodes = int(cfg["screen_nodes"])
    verify_nodes = int(cfg["verify_nodes"])
    multipv = int(cfg["multipv_verify"])
    cut = candidate_cut(cfg, thresholds)

    user_color = str(entry.get("user_color") or "white").lower()
    user_side = "w" if user_color.startswith("w") else "b"

    # ---- tier 1: one screening search per distinct position (N plies -> N+1)
    boards: list[chess.Board] = [chess.Board(p["fen_before"]) for p in plies]
    final_board = boards[-1].copy(stack=False)
    final_board.push(chess.Move.from_uci(plies[-1]["uci"]))
    boards.append(final_board)

    pos_eval: list[dict[str, Any]] = []
    for board in boards:
        if engine_mod.is_terminal(board):
            pos_eval.append(engine_mod.terminal_eval(board))
        else:
            infos = eng.analyse(board, screen_nodes)
            pos_eval.append(evalutil.to_white_cp(infos[0].get("score")))

    records: list[dict[str, Any]] = []
    for i, p in enumerate(plies):
        mover = p["side"]
        ev_before, ev_after = pos_eval[i], pos_eval[i + 1]
        wp_before = evalutil.winprob(ev_before, mover)
        wp_after = evalutil.winprob(ev_after, mover)
        drop = evalutil.wp_drop(wp_before, wp_after)
        rec = {
            "ply": p["ply"],
            "move_number": p["move_number"],
            "side": mover,
            "is_user": mover == user_side,
            "san": p["san"],
            "uci": p["uci"],
            "fen_before": p["fen_before"],
            "clk_after": p["clk_after"],
            "clk_before": p["clk_before"],
            "elapsed": p["elapsed"],
            "premove": p["premove"],
            "phase": p["phase"],
            "tier": 1,
            "eval_before": ev_before,
            "eval_after": ev_after,
            "wp_before": wp_before,
            "wp_after": wp_after,
            "wp_drop": drop,
            "best_uci": None,
            "best_san": None,
            "multipv": [],
            # tier-1 trusts nothing but the blunder tier, and says so in the label
            "severity": "blunder_screen" if drop >= thresholds.get("blunder", 1.0) else None,
            "tags": [],
            "refutation_uci": None,
        }
        records.append(rec)

    # ---- tier 2: verify every candidate
    candidates = [i for i, r in enumerate(records) if r["wp_drop"] >= cut]
    for i in candidates:
        _verify_ply(eng, records[i], boards[i], verify_nodes, multipv, thresholds)

    return {
        "uuid": entry["uuid"],
        "engine_id": eng.engine_id,
        "limits": eng.limits(screen_nodes, verify_nodes, multipv),
        "config_fingerprint": fingerprint,
        "user_color": user_color,
        "plies": records,
    }


def _verify_ply(
    eng: engine_mod.Engine,
    rec: dict[str, Any],
    board_before: chess.Board,
    verify_nodes: int,
    multipv: int,
    thresholds: dict[str, float],
) -> None:
    """Re-analyze one candidate ply at tier 2 and overwrite its authoritative fields."""
    mover = rec["side"]
    played = chess.Move.from_uci(rec["uci"])

    infos = eng.analyse(board_before, verify_nodes, multipv=multipv)
    ev_before = evalutil.to_white_cp(infos[0].get("score"))

    lines: list[dict[str, Any]] = []
    best_pv: list[chess.Move] = []
    for info in infos:
        pv = engine_mod.pv_moves(info)
        if not pv or pv[0] not in board_before.legal_moves:
            continue
        ev = evalutil.to_white_cp(info.get("score"))
        lines.append({
            "uci": pv[0].uci(),
            "san": board_before.san(pv[0]),
            "eval": ev,
            "wp": evalutil.winprob(ev, mover),
        })
        if not best_pv:
            best_pv = pv

    board_after = board_before.copy(stack=False)
    board_after.push(played)
    refutation_pv: list[chess.Move] = []
    if engine_mod.is_terminal(board_after):
        ev_after = engine_mod.terminal_eval(board_after)
    else:
        after_infos = eng.analyse(board_after, verify_nodes)
        ev_after = evalutil.to_white_cp(after_infos[0].get("score"))
        refutation_pv = engine_mod.pv_moves(after_infos[0])

    wp_before = evalutil.winprob(ev_before, mover)
    wp_after = evalutil.winprob(ev_after, mover)
    drop = evalutil.wp_drop(wp_before, wp_after)
    severity = severity_for(drop, thresholds, ply=rec["ply"])
    best_move = chess.Move.from_uci(lines[0]["uci"]) if lines else None

    tags = categories.classify(
        board_before=board_before,
        played=played,
        severity=severity,
        eval_before=ev_before,
        eval_after=ev_after,
        best_move=best_move,
        refutation_pv=refutation_pv,
        best_pv=best_pv,
    )

    rec.update({
        "tier": 2,
        "eval_before": ev_before,
        "eval_after": ev_after,
        "wp_before": wp_before,
        "wp_after": wp_after,
        "wp_drop": drop,
        "best_uci": lines[0]["uci"] if lines else None,
        "best_san": lines[0]["san"] if lines else None,
        "multipv": lines,
        "severity": severity,
        "tags": tags,
        "refutation_uci": (
            refutation_pv[0].uci()
            if refutation_pv and severity in ("mistake", "blunder")
            else None
        ),
    })


# ------------------------------------------------------------------------ main


def main(args: argparse.Namespace) -> int:
    cfg = config_mod.load()
    paths.ensure_dirs()

    index = read_json(paths.INDEX_PATH, default=None)
    if not index or not index.get("games"):
        print(
            f"no games indexed ({paths.rel(paths.INDEX_PATH)} missing or empty).\n"
            "  run: python -m chesscoach download"
        )
        return 2

    selected = select_games(
        index["games"],
        limit=getattr(args, "limit", None),
        uuid=getattr(args, "uuid", None),
        take_all=getattr(args, "all", False),
        game_limit=int(cfg.get("game_limit") or 0),
    )
    if not selected:
        target = getattr(args, "uuid", None)
        print(f"no matching games{f' for uuid {target}' if target else ''}.")
        return 2

    thresholds = scaled_thresholds(cfg)
    force = bool(getattr(args, "force", False))
    raw = _RawGames()

    with engine_mod.Engine(cfg.get("engine_path") or None, cfg.get("engine_options")) as eng:
        engine_id = eng.engine_id
        limits = eng.limits(cfg["screen_nodes"], cfg["verify_nodes"], cfg["multipv_verify"])
        fingerprint = config_mod.fingerprint(
            engine_id, limits, fingerprint_options(cfg, thresholds)
        )

        print(f"engine: {engine_id}")
        print(
            f"limits: screen {limits['screen_nodes']:,}n  "
            f"verify {limits['verify_nodes']:,}n x{limits['multipv']}  "
            f"candidate wp-drop >= {candidate_cut(cfg, thresholds):.0%}"
        )
        print(
            f"severity (band {cfg.get('rating_band')}): "
            + "  ".join(f"{k} {v:.0%}" for k, v in thresholds.items())
        )
        print(f"{len(selected)} game(s) selected\n")

        stats = _Stats(total=len(selected))
        interrupted = False
        try:
            for entry in selected:
                uuid = entry.get("uuid")
                if not uuid:
                    continue
                if not force and is_cached(uuid, fingerprint):
                    stats.skipped += 1
                    stats.done += 1
                    continue

                raw_game = raw.get(entry.get("pgn_month", ""), uuid)
                pgn_text = (raw_game or {}).get("pgn")
                if not pgn_text:
                    print(f"  ! {uuid}: no PGN in {entry.get('pgn_month')} — skipped")
                    stats.missing += 1
                    stats.done += 1
                    continue

                started = time.monotonic()
                doc = analyze_game(eng, cfg, entry, pgn_text, thresholds, fingerprint)
                if doc is None:
                    print(f"  ! {uuid}: unparseable PGN — skipped")
                    stats.missing += 1
                    stats.done += 1
                    continue

                write_json_atomic(paths.analysis_game_path(uuid), doc)
                stats.record(doc, time.monotonic() - started)
                print(stats.line(entry))
        except KeyboardInterrupt:
            # the in-flight game was never written; every earlier file is complete
            interrupted = True
            print("\ninterrupted — current game discarded, finished games kept")

    stats.summary()
    return 130 if interrupted else 0


class _Stats:
    def __init__(self, total: int) -> None:
        self.total = total
        self.done = 0
        self.analyzed = 0
        self.skipped = 0
        self.missing = 0
        self.plies = 0
        self.candidates = 0
        self.blunders = 0
        self.mistakes = 0
        self.inaccuracies = 0
        self.elapsed = 0.0

    def record(self, doc: dict[str, Any], seconds: float) -> None:
        self.done += 1
        self.analyzed += 1
        self.elapsed += seconds
        plies = doc["plies"]
        self.plies += len(plies)
        self.candidates += sum(1 for p in plies if p["tier"] >= 2)
        self.blunders += sum(1 for p in plies if p["severity"] == "blunder")
        self.mistakes += sum(1 for p in plies if p["severity"] == "mistake")
        self.inaccuracies += sum(1 for p in plies if p["severity"] == "inaccuracy")

    @property
    def per_game(self) -> float:
        return self.elapsed / self.analyzed if self.analyzed else 0.0

    def line(self, entry: dict[str, Any]) -> str:
        remaining = max(0, self.total - self.done)
        eta = remaining * self.per_game
        return (
            f"  [{self.done}/{self.total}] {entry.get('uuid', '')[:8]} "
            f"{entry.get('user_color', '?')[:1]} {entry.get('result_class', '?'):<4} "
            f"{self.plies:>5} plies  {self.candidates:>4} cand  "
            f"{self.per_game:.1f}s/game  ETA {_hms(eta)}"
        )

    def summary(self) -> None:
        print(
            f"\nanalyzed {self.analyzed} game(s)"
            + (f", skipped {self.skipped} cached" if self.skipped else "")
            + (f", {self.missing} unusable" if self.missing else "")
        )
        print(
            f"  {self.plies} moves, {self.candidates} tier-2 verified, "
            f"{self.blunders} blunders / {self.mistakes} mistakes / "
            f"{self.inaccuracies} inaccuracies"
        )
        if self.analyzed:
            print(f"  {self.elapsed:.1f}s total, {self.per_game:.1f}s/game")
        print(f"  -> {paths.rel(paths.ANALYSIS_GAMES_DIR)}/")


def _hms(seconds: float) -> str:
    """>>> _hms(0), _hms(75), _hms(3700)
    ('0s', '1m15s', '1h1m')
    """
    seconds = int(seconds)
    if seconds >= 3600:
        return f"{seconds // 3600}h{(seconds % 3600) // 60}m"
    if seconds >= 60:
        return f"{seconds // 60}m{seconds % 60:02d}s"
    return f"{seconds}s"


if __name__ == "__main__":  # pragma: no cover
    import doctest

    failures, tests = doctest.testmod()
    print(f"analyze doctests: {tests - failures}/{tests} passed")
    raise SystemExit(1 if failures else 0)
