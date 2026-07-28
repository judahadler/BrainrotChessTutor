# BrainrotChessTutor — Design (v2)

A personal chess coach for chess.com bullet addicts. Downloads your game history,
finds the leaks that actually lose 1-minute games — clock usage, premove
discipline, tilt, *and* recurring blunders — and drills you on them, with Claude
(via Claude Code) as the coach. No LLM API keys: the coaching layer is your own
Claude Code session reading locally generated analysis.

v2 incorporates two independent adversarial reviews of v1 (technical + product).
The headline changes: two-tier deterministic engine analysis, bullet-native
metrics (loss causes, time curves, sessions, premoves, punish rates) as the
primary output, timed drills with negative controls, and a localhost `serve`
bridge instead of `file://` localStorage hacks.

## Hard constraints

1. **No game data in the repo.** Everything generated lives under `data/` and
   `viewer/drills.js` — all gitignored. Anyone clones the repo, sets their
   username, runs the pipeline.
2. **No LLM API connections.** Coaching = Claude Code slash commands in
   `.claude/commands/` operating on local JSON from a deterministic
   Python + Stockfish pipeline. Every number is engine/rule-derived; Claude only
   narrates, explains, and coaches.
3. **Local-first, cross-platform.** chess.com public API (no auth, proper
   User-Agent). Stockfish discovered via `shutil.which` / config
   `engine_path` — never auto-installed; `doctor` prints per-OS install hints.
   Viewer works via `python -m chesscoach serve` (stdlib http.server) with a
   degraded `file://` fallback.
4. **CLI-first.** `python -m chesscoach <cmd>` is the primary interface; slash
   commands are a convenience layer on top. A stranger without Claude Code still
   gets the full deterministic product.

## Pipeline

```
download ──> data/raw/YYYY-MM.json + data/games/index.json
analyze  ──> data/analysis/games/{uuid}.json  (two-tier, resumable, deterministic)
patterns ──> data/patterns/summary.json (+ history/<date>.json snapshot)
drills   ──> data/drills/drills.json + viewer/drills.js  (merges explanations.json)
report   ──> data/reports/coach-report.md  (deterministic tables; Claude narrates on top)
serve    ──> localhost viewer + POST /progress → data/drills/progress.json
doctor   ──> environment check with per-OS fixes
verify   ──> re-analyzes a random sample deeper; prints label-flip rate
```

### CLI commands (`chesscoach/` package, deps: `requests`, `python-chess`; Python ≥3.10)

- `init --user NAME` — writes `data/config.json`. Username normalized once via the
  archives endpoint (case-insensitive, follows redirect). Config includes:
  `username`, `time_controls` (LIST, default `["60", "60+1"]`), `engine_path`
  (auto-detected), analysis limits, rating band (auto from recent games,
  overridable).
- `download` — monthly archives → `data/raw/YYYY-MM.json` (raw JSON kept — PGN
  alone loses uuid/time_class/rules/url). ETag cached per month; revalidates the
  last TWO months (fair-play removals). Builds `data/games/index.json`. Prints
  the observed time-control histogram and what the filter keeps. Filters:
  `rules == "chess"`, no `initial_setup`, `pgn` present. All username
  comparisons casefolded.
- `analyze` — **two-tier, every ply once** (user AND opponent moves — opponent
  data feeds punish rates and peer baseline at the same engine cost):
  - **Tier 1 screen**: fixed **node limit** (default 25k nodes ≈ 60ms), every ply.
    Only used to find candidates; only the blunder tier is trusted at this depth.
  - **Tier 2 verify**: every candidate (screening wp-drop ≥ 10%) re-analyzed at
    ≥ 500ms-equivalent node limit, `multipv=3`. Only tier-2 evals are written as
    authoritative eval/best_move/classification.
  - **Tier 3 (in `drills`)**: drill positions get 3–5s-equivalent nodes,
    `multipv=5`, plus an eval for every capture and check in the position.
  - **Determinism**: node-based limits only; fresh `game=` object per `analyse()`
    call (forces `ucinewgame`); every record stamped with engine name + limits +
    options; resume cache key = `(game_uuid, engine_id, limits, options)`.
    One output file per game (`data/analysis/games/{uuid}.json`), written
    temp-then-rename; presence = done. No shared JSONL, no append corruption.
  - **PovScore discipline**: one `to_cp()` / `to_winprob()` helper module; raw
    `.score()` calls (which return None on mate) are forbidden outside it.
    Evals stored white-POV cp with explicit mate encoding; win-prob deltas
    computed from the mover's perspective.
- `patterns` — pure aggregation, see "Metrics". Snapshots to
  `patterns/history/<date>.json`. Every rate ships with `n` and is suppressed or
  flagged below minimum support (n≥20 category, ≥5 games per opening node).
  `summary.json` hard-capped < 50 KB (top-N per axis).
- `drills` — selection weighted by `frequency × punish_rate × severity × recency`.
  Regenerating NEVER destroys coaching text: Claude-written explanations live in
  `data/drills/explanations.json` keyed by stable drill id
  (`sha256(fen_normalized + played_uci)[:16]`), merged in at generation.
- `report` — deterministic markdown; opens with the trend block (leak rates for
  previously targeted leaks over history snapshots, on games played SINCE
  targeting began).
- `verify` — samples analyzed positions, re-runs 4× deeper, prints label-flip
  rate. The honesty meter for the classifier.
- `serve` — stdlib HTTP server: serves `viewer/`, `GET /api/drills`,
  `GET/POST /api/progress` (writes `data/drills/progress.json`). Localhost only.
- `run` — init→download→analyze→patterns→drills→report in one shot.

## Metrics (what `patterns` computes) — bullet-native hierarchy

**1. Loss-cause decomposition (the headline).** % of losses by: checkmated /
resigned-lost / flagged-while-losing / flagged-while-equal (|eval| < 1) /
flagged-while-winning (≥ +3). Per color, per rating band of opponent. This
decides which coaching lever matters for THIS user — a player who flags 45% of
losses in equal positions gets time-management coaching, not tactics drills.

**2. Time usage (from `[%clk]`, zero engine cost).** Per-move elapsed = clk
delta of consecutive own moves (+increment). `[%clk]` is time remaining AFTER
the move → pre-move clock = previous own move's clk. Outputs: seconds-per-move
curve; cumulative clock differential vs opponent by move number; **time sinks**
(opening-tree nodes where median elapsed spikes — repertoire holes); time spent
on forced/only moves (tier-2 gap ≥ huge = only move); move-10 clock differential
vs result correlation.

**3. Sessions & tilt.** Sessions = games gapped < 20 min. Win rate and blunder
rate by game-index-within-session; after-loss vs after-win; immediate-rematch
record; hour-of-day. Output one prescriptive stop rule ("expected score goes
negative after game N").

**4. Premoves.** Elapsed ≤ 0.2s in 1+0 ≈ premove. Categories: `premove_blunder`
(premoved move was a blunder), `unsafe_premove` (opponent had a check/zwischenzug
that refutes the assumed reply), `missed_premove` (forced/only-move or trivial
K+Q-endgame positions where the user burned > 1s). Premove rate + accuracy.

**5. Mistake taxonomy (engine-verified, tier-2 only).** Severity by win-prob
drop, thresholds scaled by rating band (default 1200-ish: inaccuracy 10 / mistake
18 / blunder 28%; tier-1 screening reports blunder tier only). Categories:
- `hung_piece` — wp-blunder AND tier-2 PV's first reply captures the moved piece
  on its destination square (no SEE — PV refutation is the tag AND the lesson).
- `left_piece_en_prise` — same but refutation captures a different piece.
- `missed_free_material` — best move (tier-2) wins ≥ 2 pawns of material vs played.
- `missed_mate` / `allowed_mate` — sub-labels of a confirmed wp-drop, mate ≤ 6
  only, tier-2 only, never standalone triggers.
- `back_rank` — sub-label: PV ends in mate ≤ 4 delivered by R/Q on the king's
  home rank, king on that rank, ≥2 forward escape squares blocked by own pawns.
  Marked low-confidence in schema.
- `endgame_technique` — blunders where both sides' non-pawn material ≤ R+minor.
- Phase by non-pawn material (opening = in own opening tree/first 8 full moves;
  suppression: plies < 8 only classified at blunder tier).
- `time_pressure` is a **rate comparison** (blunder rate < 10s vs ≥ 10s clock,
  with n and CI), never a count/category.

**6. Punish rates & baseline (from opponent-move analysis, same pass).** For each
category/eval band: how often did opponents actually punish within 2 moves?
Leaks ranked by `frequency × punish_rate × severity`. Opponent pool = built-in
peer baseline: "you hang pieces at 1.4× your opposition's rate; your time
management is 0.8×."

**7. Openings — user's own opening tree** (positions keyed by first N plies, not
ECO alone; ECO kept as a friendly label). Per high-traffic node: score, avg
clock spent to reach, blunder rate immediately after leaving the tree.
**Repeated-trap detector**: same losing pattern (opponent tactic in the tree)
suffered ≥ 2×.

**8. Conversion & defense.** Win rate from eval ≥ +3 ("conversion"), save rate
from ≤ -3, by clock-differential band; average clock remaining when +3 was
first reached.

**Output discipline:** the report names exactly **3 leaks** per color (with n,
rate, peer multiple, and one named habit each). Everything else is drill-down.

## Drills & viewer

Drill record (in `drills.json` and mirrored to `viewer/drills.js` as
`window.DRILLS`): stable id, fen, side, `prev_plies` (2–3 plies of run-in),
played move, category, severity, source game URLs, count, tier-3 `multipv`
lines, and `graded_moves` — a precomputed verdict for every multipv move, every
capture, and every check: `best / good / inaccuracy / mistake / same_mistake`.
Moves outside that set are labeled **"not analyzed"** — never "wrong" (there is
no engine in the browser and `file://`/COOP make WASM Stockfish a non-starter).

Drill mix: ~60% find-the-move from the user's own recurring mistakes, **~40%
quiet negative controls** ("nothing is hanging — play a normal move") so the user
doesn't learn "puzzle mode = tactic exists", plus a distinct **blunder-check
mode**: 2-second yes/no "is anything of yours hanging?" from the user's own
positions — trains the pre-move scan habit directly.

Viewer (static, zero-build, zero-CDN): `index.html` + `board.js` (SVG board,
**click-to-move only** in v1, board flip, inline-embedded piece SVGs — no
Unicode glyphs, no external images) + vendored **chess.js 0.13.4** (classic
script exposing a global — ESM imports are CORS-blocked on `file://`; no
`type="module"` anywhere). Features: countdown timer per drill (default 5s,
configurable; timeout = fail), run-in animation of `prev_plies`, verdict + PV +
Claude's explanation reveal, category filter, streak counter, failed-drills-
first ordering. Progress: POST to `serve` when available; localStorage wrapped
in try/catch with in-memory fallback + honest manual export otherwise.

## Claude layer

- `CLAUDE.md` — repo map, schemas, coaching style (bullet-practical, hedge on
  low-confidence tags, never re-derive numbers Claude can't verify).
- `/chess-setup` — runs `doctor`, walks through init/download/analyze (narrating
  the time-control histogram and analysis ETA), then patterns/drills/report.
- `/chess-coach` — reads report + summary.json; writes the coaching narrative
  and per-drill explanations into `explanations.json` (then reruns `drills` to
  merge); refuses to pick new target leaks without first reporting whether the
  old ones moved (trend block).
- `/chess-practice` — starts `serve`, opens the viewer, then coaches: reads
  `progress.json` after reps, discusses misses using stored multipv data.
- `/chess-review-game` — deep-dive one game by URL or "latest loss".

## Repo layout

```
chesscoach/            # python package (requests + python-chess only)
viewer/                # static UI (drills.js generated+gitignored; chess.js vendored)
.claude/commands/      # chess-setup, chess-coach, chess-practice, chess-review-game
docs/DESIGN.md docs/CRITIQUES.md
CLAUDE.md README.md requirements.txt .gitignore
data/                  # gitignored entirely
```

## Deferred to v2+

Repertoire speed-drills (play your line to move 10 on a clock), mouse-speed
mini-drill, drag-to-move, auto-downloaded Stockfish binaries, static peer-
baseline tables beyond the opponent pool, full spaced repetition (v1: failed
drills resurface first).
