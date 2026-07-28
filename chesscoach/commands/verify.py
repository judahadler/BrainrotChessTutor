"""``verify`` — the honesty meter for the mistake classifier.

docs/DESIGN.md: "samples analyzed positions, re-runs 4x deeper, prints label-flip
rate. The honesty meter for the classifier."

Concretely: take a random sample of **tier-2 classified user plies** (the ones
the report and the drills actually use), re-run *both* evals — the position
before the move and the position after it — at ``VERIFY_MULTIPLIER x
verify_nodes``, re-derive the severity with the same band-scaled thresholds, and
report how often the label changed.

A flip rate under ~15% means the tier-2 budget is buying real labels. Above it,
``verify_nodes`` is too low and the taxonomy is reporting search noise as the
user's habits — the command says so, loudly, but still exits 0: this is a
diagnostic, not a gate.

Sampling is seeded (``--seed``, default 0) so two runs on the same analysis
directory examine the same plies.
"""

from __future__ import annotations

import argparse
import random
import time
from typing import Any

import chess

from .. import config as config_mod, engine as engine_mod, evalutil, paths
from ..jsonio import read_json
from .analyze import scaled_thresholds, severity_for

__all__ = ["add_arguments", "main", "collect_classified_plies", "VERIFY_MULTIPLIER"]

#: "re-analyzes a random sample deeper" — 4x the tier-2 node budget.
VERIFY_MULTIPLIER = 4
DEFAULT_SAMPLE = 40
#: Above this, print a warning: the labels are search noise, not habits.
FLIP_WARN = 0.15

_SEVERITIES = ("blunder", "mistake", "inaccuracy")


def add_arguments(parser: argparse.ArgumentParser) -> None:  # pragma: no cover
    parser.add_argument("--sample", type=int, default=None,
                        help=f"positions to re-check (default {DEFAULT_SAMPLE})")
    parser.add_argument("--seed", type=int, default=0, help="sampling seed (default 0)")
    parser.add_argument("--all-tier2", action="store_true",
                        help="also sample tier-2 plies that were left unlabelled")


# ----------------------------------------------------------------- collection


def collect_classified_plies(
    *, include_unlabelled: bool = False, user_only: bool = True
) -> list[dict[str, Any]]:
    """Every tier-2 ply with a severity label, flattened across analyzed games."""
    out: list[dict[str, Any]] = []
    for path in sorted(paths.ANALYSIS_GAMES_DIR.glob("*.json")):
        try:
            doc = read_json(path, default=None)
        except Exception:  # noqa: BLE001 — a corrupt file shouldn't kill the sample
            continue
        if not doc or not doc.get("plies"):
            continue
        for ply in doc["plies"]:
            if ply.get("tier", 1) < 2:
                continue
            if user_only and not ply.get("is_user"):
                continue
            if not include_unlabelled and ply.get("severity") not in _SEVERITIES:
                continue
            out.append({"uuid": doc.get("uuid"), "ply": ply})
    return out


# --------------------------------------------------------------------- recheck


def _recheck(
    eng: engine_mod.Engine, ply: dict[str, Any], nodes: int, thresholds: dict[str, float]
) -> dict[str, Any]:
    """Re-derive one ply's numbers at *nodes*; returns the deeper verdict."""
    board = chess.Board(ply["fen_before"])
    mover = ply["side"]
    played = chess.Move.from_uci(ply["uci"])

    ev_before = eng.eval_of(board, nodes)
    after = board.copy(stack=False)
    after.push(played)
    ev_after = eng.eval_of(after, nodes)

    wp_before = evalutil.winprob(ev_before, mover)
    wp_after = evalutil.winprob(ev_after, mover)
    drop = evalutil.wp_drop(wp_before, wp_after)
    return {
        "eval_before": ev_before,
        "eval_after": ev_after,
        "wp_before": wp_before,
        "wp_drop": drop,
        "severity": severity_for(drop, thresholds, ply=ply.get("ply", 99)),
    }


# ------------------------------------------------------------------------ main


def main(args: argparse.Namespace) -> int:
    cfg = config_mod.load()
    thresholds = scaled_thresholds(cfg)
    sample_n = getattr(args, "sample", None) or DEFAULT_SAMPLE
    nodes = int(cfg["verify_nodes"]) * VERIFY_MULTIPLIER

    population = collect_classified_plies(
        include_unlabelled=bool(getattr(args, "all_tier2", False))
    )
    if not population:
        print(
            "no tier-2 classified plies found.\n"
            "  run: python -m chesscoach analyze"
        )
        return 0

    rng = random.Random(getattr(args, "seed", 0) or 0)
    sample = population if len(population) <= sample_n else rng.sample(population, sample_n)
    sample.sort(key=lambda r: (r["uuid"] or "", r["ply"]["ply"]))

    print(f"re-checking {len(sample)} of {len(population)} tier-2 user plies "
          f"at {nodes:,} nodes ({VERIFY_MULTIPLIER}x verify_nodes)\n")

    flips = 0
    by_sev: dict[str, list[int]] = {s: [] for s in _SEVERITIES}
    by_sev["unlabelled"] = []
    drop_shift = 0.0
    wp_shift = 0.0
    started = time.monotonic()

    with engine_mod.Engine(cfg.get("engine_path") or None, cfg.get("engine_options")) as eng:
        for i, row in enumerate(sample, 1):
            ply = row["ply"]
            deep = _recheck(eng, ply, nodes, thresholds)
            old = ply.get("severity")
            new = deep["severity"]
            flipped = int(old != new)
            flips += flipped
            by_sev.setdefault(old or "unlabelled", []).append(flipped)
            drop_shift += abs(float(deep["wp_drop"]) - float(ply.get("wp_drop") or 0.0))
            wp_shift += abs(float(deep["wp_before"]) - float(ply.get("wp_before") or 0.0))
            mark = "FLIP" if flipped else "ok  "
            print(
                f"  [{i}/{len(sample)}] {mark} {row['uuid'][:8]} ply {ply['ply']:>3} "
                f"{ply['san']:<7} {str(old):<10} -> {str(new):<10} "
                f"drop {float(ply.get('wp_drop') or 0):.2f} -> {deep['wp_drop']:.2f}"
            )

    n = len(sample)
    rate = flips / n
    print(f"\nlabel-flip rate: {flips}/{n} = {rate:.1%}")
    for sev in list(_SEVERITIES) + ["unlabelled"]:
        rows = by_sev.get(sev) or []
        if rows:
            print(f"  {sev:<11} {sum(rows)}/{len(rows)} = {sum(rows) / len(rows):.1%}")
    print(f"mean |wp_drop| shift: {drop_shift / n:.3f}")
    print(f"mean |wp_before| shift: {wp_shift / n:.3f}")
    print(f"({time.monotonic() - started:.1f}s)")

    if rate > FLIP_WARN:
        print(
            f"\nWARNING: {rate:.0%} of labels changed at {VERIFY_MULTIPLIER}x depth "
            f"(threshold {FLIP_WARN:.0%}).\n"
            "  the taxonomy is partly reporting search noise. Raise verify_nodes in\n"
            "  data/config.json and re-run: python -m chesscoach analyze --force"
        )
    return 0
