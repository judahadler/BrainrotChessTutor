"""``retag`` — recompute severity + tags for already-analyzed games. No engine.

``analyze`` is expensive (Stockfish, hours for a full history). The *taxonomy*
on top of it — :mod:`chesscoach.categories` and
:func:`chesscoach.commands.analyze.severity_for` — is pure, deterministic and
changes far more often than the search does. This command replays that pure
layer over every ``data/analysis/games/*.json`` using only fields those files
already store, so a taxonomy fix reaches historical games in seconds instead of
requiring ``analyze --force``.

What is recomputed (tier-2 plies only — tier-1 screens carry no verified data):

* ``severity`` from the stored ``wp_drop`` and the band-scaled thresholds
* ``tags``     from ``fen_before`` / ``uci`` / ``eval_before`` / ``eval_after`` /
  ``multipv[0]`` / ``refutation_uci``
* ``refutation_uci`` consistency: schema says it exists only when the ply is a
  confirmed mistake-or-worse, so it is cleared when the severity drops below.

Two honest limitations, both a consequence of what the analysis file keeps:

* Only the **first** move of each PV is stored, so a ``back_rank`` sub-label
  that needed a multi-move mating PV cannot be re-derived. An existing
  ``back_rank`` is therefore *carried forward* whenever its parent tag
  (``missed_mate`` / ``allowed_mate``) survives the recompute, and is dropped
  when the parent does. It is never invented.
* A ply that was never verified at tier 2 has no ``multipv`` / refutation to
  reason about and is left exactly as it is. Only ``analyze`` can promote it.

Files are rewritten temp-then-rename, one at a time, and a file whose plies are
all unchanged is not rewritten at all.
"""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any

import chess

from .. import categories, config as config_mod, paths
from ..jsonio import read_json, write_json_atomic
from .analyze import scaled_thresholds, severity_for

__all__ = ["add_arguments", "main", "retag_ply", "retag_game"]

#: severities for which the schema keeps a ``refutation_uci``.
REFUTED_SEVERITIES = ("mistake", "blunder")


def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--dry-run", action="store_true",
        help="report what would change without writing anything",
    )
    parser.add_argument("--uuid", default=None, help="retag a single game by uuid")


# --------------------------------------------------------------------- helpers


def _move(uci: Any) -> chess.Move | None:
    try:
        return chess.Move.from_uci(str(uci))
    except (ValueError, TypeError):
        return None


def retag_ply(ply: dict[str, Any], thresholds: dict[str, float]) -> dict[str, Any] | None:
    """Recomputed ``{severity, tags, refutation_uci}`` for one ply, or None.

    None means "leave this ply alone": it is not a tier-2 record, or the stored
    position/move cannot be rebuilt (stale or truncated file).
    """
    if int(ply.get("tier") or 1) < 2:
        return None
    fen = ply.get("fen_before")
    played = _move(ply.get("uci"))
    if not fen or played is None:
        return None
    try:
        board = chess.Board(str(fen))
    except ValueError:
        return None
    if played not in board.legal_moves:
        return None

    drop = ply.get("wp_drop")
    if drop is None:
        return None
    severity = severity_for(float(drop), thresholds, ply=int(ply.get("ply") or 99))

    lines = ply.get("multipv") or []
    best = _move((lines[0] or {}).get("uci")) if lines else _move(ply.get("best_uci"))
    if best is not None and best not in board.legal_moves:
        best = None

    refutation = _move(ply.get("refutation_uci"))
    refutation_pv: list[chess.Move] = []
    if refutation is not None:
        after = board.copy(stack=False)
        after.push(played)
        if refutation in after.legal_moves:
            refutation_pv = [refutation]

    tags = categories.classify(
        board_before=board,
        played=played,
        severity=severity,
        eval_before=ply.get("eval_before"),
        eval_after=ply.get("eval_after"),
        best_move=best,
        refutation_pv=refutation_pv,
        best_pv=[best] if best is not None else [],
    )

    # back_rank needed the full mating PV, which the file does not keep: keep an
    # existing one iff its parent mate tag survived, never mint a new one.
    if "back_rank" in (ply.get("tags") or []) and "back_rank" not in tags:
        if "missed_mate" in tags or "allowed_mate" in tags:
            tags.append("back_rank")

    return {
        "severity": severity,
        "tags": tags,
        "refutation_uci": (
            ply.get("refutation_uci") if severity in REFUTED_SEVERITIES else None
        ),
    }


def retag_game(game: dict[str, Any], thresholds: dict[str, float]) -> dict[str, int]:
    """Apply :func:`retag_ply` in place. Returns per-field change counts."""
    stats = {"plies": 0, "considered": 0, "severity": 0, "tags": 0, "refutation": 0,
             "tags_added": 0, "tags_removed": 0}
    for ply in game.get("plies") or []:
        stats["plies"] += 1
        new = retag_ply(ply, thresholds)
        if new is None:
            continue
        stats["considered"] += 1
        old_tags = list(ply.get("tags") or [])
        if new["severity"] != ply.get("severity"):
            stats["severity"] += 1
        if new["tags"] != old_tags:
            stats["tags"] += 1
            stats["tags_added"] += len(set(new["tags"]) - set(old_tags))
            stats["tags_removed"] += len(set(old_tags) - set(new["tags"]))
        if new["refutation_uci"] != ply.get("refutation_uci"):
            stats["refutation"] += 1
        ply.update(new)
    return stats


# ------------------------------------------------------------------------ main


def main(args: argparse.Namespace) -> int:
    cfg = config_mod.load()
    thresholds = scaled_thresholds(cfg)
    directory = paths.ANALYSIS_GAMES_DIR
    if not directory.is_dir():
        print(
            f"no analysis files in {paths.rel(directory)}.\n"
            "  run: python -m chesscoach analyze",
            file=sys.stderr,
        )
        return 2

    only = getattr(args, "uuid", None)
    dry = bool(getattr(args, "dry_run", False))
    verbose = bool(getattr(args, "verbose", False))

    files = sorted(directory.glob("*.json"))
    if only:
        files = [p for p in files if p.stem == only]
        if not files:
            print(f"error: no analysis file for uuid {only!r}", file=sys.stderr)
            return 2

    totals = {k: 0 for k in ("plies", "considered", "severity", "tags", "refutation",
                             "tags_added", "tags_removed")}
    tag_delta: dict[str, int] = {}
    games_changed = 0
    skipped = 0

    for path in files:
        try:
            game = read_json(path, default=None)
        except json.JSONDecodeError:
            print(f"warning: skipping unreadable {paths.rel(path)}", file=sys.stderr)
            skipped += 1
            continue
        if not isinstance(game, dict) or not isinstance(game.get("plies"), list):
            skipped += 1
            continue

        before = [list(p.get("tags") or []) for p in game["plies"]]
        stats = retag_game(game, thresholds)
        after = [list(p.get("tags") or []) for p in game["plies"]]
        for old, new in zip(before, after):
            for t in set(old) | set(new):
                tag_delta[t] = tag_delta.get(t, 0) + new.count(t) - old.count(t)

        for k, v in stats.items():
            totals[k] += v
        changed = stats["severity"] or stats["tags"] or stats["refutation"]
        if changed:
            games_changed += 1
            if verbose:
                print(f"  {path.stem}: {stats['severity']} severities, "
                      f"{stats['tags']} tag lists, {stats['refutation']} refutations")
            if not dry:
                write_json_atomic(path, game)

    print(f"retag: {len(files)} games, {totals['considered']} tier-2 plies "
          f"(of {totals['plies']} total){'  [dry run]' if dry else ''}")
    print(f"  changed: {totals['severity']} severities, {totals['tags']} tag lists "
          f"(+{totals['tags_added']} / -{totals['tags_removed']} tags), "
          f"{totals['refutation']} refutation_uci, across {games_changed} games")
    net = {t: d for t, d in sorted(tag_delta.items()) if d}
    if net:
        print("  net per tag: " + ", ".join(f"{t} {d:+d}" for t, d in net.items()))
    else:
        print("  net per tag: no change")
    if skipped:
        print(f"  skipped {skipped} unreadable/unexpected file(s)", file=sys.stderr)
    if not dry and games_changed:
        print("re-run `patterns`, `drills` and `report` to pick the new labels up")
    return 0
