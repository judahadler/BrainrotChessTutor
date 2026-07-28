# Data contracts (authoritative)

All builders MUST follow these shapes exactly. Additive fields are fine; renames
and semantic changes are not. All paths relative to repo root. Everything under
`data/` and `viewer/drills.js` is gitignored.

## data/config.json
```json
{
  "username": "somebody",            // normalized (lowercase) via archives endpoint
  "display_username": "SomeBody",    // as chess.com displays it
  "time_controls": ["60", "60+1"],
  "engine_path": "/usr/local/bin/stockfish",
  "engine_options": {"Threads": 1, "Hash": 128},
  "screen_nodes": 25000,
  "verify_nodes": 250000,
  "drill_nodes": 1500000,
  "multipv_verify": 3,
  "multipv_drill": 5,
  "candidate_wp_drop": 0.10,
  "game_limit": 500,                 // most recent N games analyzed by default
  "rating_band": 1200,               // auto-detected at init; user-overridable
  "thresholds": {"inaccuracy": 0.10, "mistake": 0.18, "blunder": 0.28}
}
```

## data/games/index.json
```json
{"generated_at": "...", "username": "...", "games": [
  {"uuid": "...", "url": "...", "end_time": 1700000000, "time_control": "60",
   "time_class": "bullet", "rated": true, "rules": "chess",
   "user_color": "white", "user_rating": 1234, "opp_rating": 1250,
   "opp_username": "...", "user_result": "win",   // raw chess.com result string for the user side
   "result_class": "win|loss|draw",
   "loss_cause": null,   // for losses: "checkmated"|"timeout"|"resigned"|"abandoned"|other raw string
   "eco": "B06", "eco_url": "...", "pgn_month": "2024-01"}
]}
```
Raw month JSON kept at `data/raw/YYYY-MM.json`; ETags at `data/raw/etags.json`.

## data/analysis/games/{uuid}.json  (one file per game; write temp→rename)
```json
{
 "uuid": "...", "engine_id": "Stockfish 18 ...",
 "limits": {"screen_nodes": 25000, "verify_nodes": 250000, "multipv": 3},
 "config_fingerprint": "sha256:...",   // engine_id+limits+options; resume key with uuid
 "user_color": "white",
 "plies": [
   {"ply": 1, "move_number": 1, "side": "w", "is_user": true,
    "san": "e4", "uci": "e2e4", "fen_before": "...",
    "clk_after": 60.0, "clk_before": 60.0, "elapsed": 0.0, "premove": false,
    "phase": "opening|middlegame|endgame",
    "tier": 1,                          // highest tier this ply was analyzed at
    "eval_before": {"cp": 30, "mate": null},   // WHITE-POV always; mate = signed int, cp null when mate set
    "eval_after":  {"cp": -210, "mate": null},
    "wp_before": 0.53, "wp_after": 0.31,        // MOVER's win prob
    "wp_drop": 0.22,                            // max(0, wp_before - wp_after)
    "best_uci": "g1f3", "best_san": "Nf3",      // tier>=2 only, else null
    "multipv": [{"uci": "...", "san": "...", "eval": {"cp": 30, "mate": null}, "wp": 0.53}],
    "severity": null,                  // "inaccuracy"|"mistake"|"blunder" — tier2-confirmed; tier1-only plies may carry "blunder_screen"
    "tags": ["hung_piece", "allowed_mate"],     // tier2-confirmed sub-labels only
    "refutation_uci": "d8h4"           // first move of PV after played move, when severity>=mistake; null otherwise
   }
 ]
}
```
**`tags` vocabulary** (authoritative definitions + self-tests live in
`chesscoach/categories.py`): `hung_piece`, `left_piece_en_prise`,
`missed_free_material`, `missed_mate`, `allowed_mate`, `back_rank`,
`endgame_technique`.
* `back_rank` is **low confidence** — a shape heuristic on the mating PV
  (R/Q mate ≤ 4 on the king's own back rank with ≥ 2 forward escape squares
  blocked by its own pawns), never a proof, and only ever a sub-label of
  `missed_mate` / `allowed_mate`. It is listed in
  `categories.LOW_CONFIDENCE_TAGS`; `CLAUDE.md` requires hedging it in
  coaching prose. No other tag is low-confidence.
* `hung_piece` requires the refutation's capture to win material **net of what
  the played move itself captured on that square**, so an even recapture
  (`Qxd8+ Kxd8`) is a trade, not a hung piece.
* `missed_free_material` is skipped when either eval side is a mate score.

`retag` (no engine) recomputes `severity`, `tags` and `refutation_uci`
consistency for existing files from the fields above. `back_rank` cannot be
re-derived (only the first PV move is stored) and is carried forward iff its
parent mate tag survives.

Eval/wp conversion lives ONLY in `chesscoach/evalutil.py`:
`to_white_cp(povscore) -> {"cp","mate"}`, `winprob(eval_dict, mover_color) -> float`
(logistic on cp; mate maps to ~0.999/0.001). No raw `.score()` calls elsewhere.

## data/patterns/summary.json  (< 50 KB; every rate has "n"; omit sections below min support)
Top-level keys: `meta` (games, moves, date range, rating band, engine),
`loss_causes` {white:{...}, black:{...}} with counts+rates,
`time_usage` {per_move_curve, clock_diff_curve, time_sinks[], forced_move_waste, move10_diff_vs_result},
`sessions` {by_index_in_session[], after_loss, after_win, rematch, stop_rule},
`premoves` {rate, accuracy, premove_blunders_n, unsafe_premoves_n, missed_premove_time_wasted},
`categories` {white:[{tag, n, rate_per_100_moves, punish_rate, peer_multiple}], black:[...]},
`openings` {white:[{node_san_line, eco, n_games, score, avg_clock_to_reach, post_book_blunder_rate}], black:[...]},
`recurrence` [{fen_class, n_seen, n_errors, example_game_urls}],
`conversion` {win_from_plus3, save_from_minus3, avg_clock_at_plus3},
`top_leaks` {white:[3 max], black:[3 max], global:[3 max]} — each {leak_id, title, n, rate, punish_rate, peer_multiple, habit, drill_categories[]},
`trend` (only when a older history snapshot exists).
Snapshots: same shape at `data/patterns/history/YYYY-MM-DD.json`.

### summary.json keys in detail

`meta.sections_suppressed` — `[str]`, human-readable notes naming every section
that was dropped for lack of support, e.g.
`"categories.white (all tags below n>=20)"`, `"sessions.stop_rule (needs >=30 games)"`.
Empty list when nothing was suppressed. Written by `patterns`, printed by
`report`'s data-sufficiency banner.

`loss_causes.{white,black}` also carries, beyond `buckets`:
* `raw_causes` — `{raw chess.com cause: count}` over **all** that color's losses,
  lowercased and sorted (`{"checkmated": 3, "timeout": 5, ...}`). Needs no
  engine, so it is the honest denominator when some losses are unanalyzed.
* `clock_share_raw` — `{n, d, rate}`: losses ending on the clock
  (`timeout` + `timevsinsufficient` + `abandoned`) over **all** losses. This,
  not `flag_share`, is what promotes the clock leak above the tactical ones.
* `abandoned_share` — `{n, d, rate}`: the `abandoned` subset of the same
  denominator (disconnects/rage-quits, which are not really time management).

`time_usage.clock_diff_curve[]` — `{move, median_diff, n, by_color:{white:{median_diff,n},
black:{...}}}`. `median_diff` = user's `clk_after` minus the opponent's, taken
once **both** sides have completed `move` moves (the only like-for-like pairing).
`by_color` is the one to read: white's opening moves are pre-decided and black's
are reactions, so the two colors differ structurally by several seconds and the
pooled median averages them against each other.
`time_usage.move10_diff_vs_result` — `{clock_ahead, clock_behind,
by_color:{white:{clock_ahead,clock_behind}, black:{...}}}`, each block
`{n, score, win_rate}`. Same caveat: being ahead on the clock at move 10 is
mostly a function of having played white, so the pooled split silently compares
white games to black games.

`sessions.stop_rule` — `null`, or
`{game_index, n, score_from_here, baseline_score, baseline_n, drop, min_drop, rule}`.
Fires only when the tail from `game_index` onward scores at least `min_drop`
(0.10) **below the same player's own earlier-in-session baseline**, with ≥ 15
games on each side and ≥ 30 games overall; among qualifying splits the largest
`drop` wins. It is deliberately relative — an absolute cutoff would tell every
sub-45% player to stop after game 1, which is a rating, not tilt.

`categories.{color}[].punish_rate` — share of that tag's plies where the
opponent actually punished, per `aggregate.punished()`: **either** the stored
`refutation_uci` was played on one of the opponent's next **two** moves, **or**
the opponent played a capture or a check within those two plies *and* the
mover's win probability two (or four) plies later was still at or below
`wp_before - wp_drop/2`. The capture/check requirement is what keeps a
self-inflicted position the opponent never touched from counting as punishment;
a game that ends on the blunder can only be punished via the refutation branch.

`categories.{color}[].peer_multiple` — the user's `rate_per_100_moves` divided
by the same tag's rate among opponents **who were themselves playing that
color** (i.e. the opponent plies of the user's games with the other color).
`null` below `min_n` peer observations. `peer_n` carries that support count.

`categories.suppressed_below_min_n` — `{white: [{tag, n}], black: [...]}`: tags
that were observed but fell below `min_n` (20) and were therefore kept out of
`categories.{color}`. Present so a reader can tell "not measured" from "zero".

`top_leaks.global` — up to 3 leaks that are computed over the **whole** dataset
and have no color: `session_tilt`, `premove_discipline` and `conversion`. Same
item shape as the per-color lists (`leak_id` has no color suffix). They must be
reported once, in an "across both colors" section — never duplicated under white
and black.

`conversion` fires when `conversion.win_from_plus3` has `d >= 10` and
`rate < 0.75`. Its `detail` carries `avg_clock_at_plus3_seconds` and the move-10
by-color clock scores, because "I don't convert" and "I have 12 seconds when I
get there" are the same sentence.

**Clock leaks are two leaks, not one.** `abandonment_{color}` (n = abandoned
losses) and `clock_flagging_{color}` (n = `timeout` + `timevsinsufficient`
only) are separate candidates: walking away from a board and running out of
time on one have nothing in common except the result string, and folding them
together prescribed "move faster" to a player who was closing the tab.
`abandonment` has `drill_categories: []` — no drill fixes it.
`clock_flagging`'s habit is the "move on instinct" one **only** when
`flagged_equal + flagged_better + flagged_winning > flagged_losing` among the
analyzed flagged losses; otherwise the clock is downstream of the blunders and
the habit says so, with `drill_categories: ["blunder_check"]`.

**`punish_rate` is `null` for every behavioural leak** (`abandonment`,
`clock_flagging`, `session_tilt`, `premove_discipline`, `conversion`). There is
nobody to punish an abandoned board; the literal `1.0` that used to sit there
auto-won the impact ranking. Those leaks are ranked on share-of-losses terms
scaled onto the same numeric range as the tactical `rate x punish_rate x
severity` score, so the comparison is earned rather than decreed.

`summary.trend` — present only when `patterns` found an older snapshot in
`data/patterns/history/`. Shape:
```json
{"baseline_date": "2024-01-10", "baseline_generated_at": "...",
 "baseline_games": 420, "games_since_baseline": 63,
 "leaks": {"white": [ {"leak_id": "cat_hung_piece_white", "title": "...",
                       "baseline_rate": 1.8, "baseline_n": 34,
                       "current_rate": 1.2, "current_n": 11,
                       "delta": -0.6,
                       "basis": "since_baseline|overall|not_measured"} ],
           "black": [...], "global": [...]}}
```
One row per leak the baseline snapshot named as a top leak. `basis` says what
`current_rate` was measured on: `since_baseline` (recomputed on games played
strictly after the baseline's last day — only when ≥ 20 such games exist),
`overall` (all games, so a real change is diluted), or `not_measured` (the leak
no longer exists as a candidate). `delta = current_rate - baseline_rate`, null
when either side is missing.

## data/drills/drills.json  and  viewer/drills.js (`window.DRILLS = {...}`)
```json
{"generated_at": "...", "engine_id": "...", "drills": [
  {"id": "a1b2c3d4e5f6a7b8",        // sha256(fen_normalized + played_uci)[:16]; fen_normalized = FEN fields 1-4
   "type": "find_move|quiet|blunder_check",
   "fen": "...", "side": "w", "prev_plies": ["e2e4","e7e5","g1f3"],  // uci run-in, may be []
   "prev_fen": "...",               // fen before run-in
   "played_uci": "d8h4", "played_san": "Qh4??",   // null for quiet/blunder_check
   "category": "hung_piece", "severity": "blunder", "wp_loss": 0.31,
   "count": 3, "source_urls": ["https://www.chess.com/game/live/..."],
   "timer_seconds": 5,
   "multipv": [{"uci": "...", "san": "...", "eval": {"cp": 210, "mate": null}, "wp": 0.71}],
   "graded_moves": {"g1f3": "best", "b1c3": "good", "d8h4": "same_mistake", "f2f4": "mistake"},
      // verdicts: best|good|inaccuracy|mistake|same_mistake ; anything absent = "not analyzed"
   "blunder_check": null,           // for type=blunder_check: {"answer": true, "squares": ["e5"]}
   "explanation": "...",            // explanations.json when present, else a template fallback
   "explanation_source": "coach"    // "coach" = explanations.json, "generated" = template
  }
]}
```
`data/drills/explanations.json`: `{"<drill_id>": "markdown text", ...}` — written
ONLY by Claude (/chess-coach); `drills` merges, never deletes.

`explanation` is **never empty**. When `explanations.json` has no entry for a
drill, `drills.fallback_explanation()` builds a one-or-two-sentence explanation
from fields already in the record (played SAN, wp_loss, top multipv line,
category, count / hanging squares) and stamps
`explanation_source: "generated"`. The viewer renders a subtle `(auto)` tag on
those. The CLI-only path must be pedagogically complete on its own;
`/chess-coach` upgrades the text, it is not a prerequisite for having any.
`data/drills/progress.json`: `{"attempts": [{"drill_id","ts","result":"pass|fail|timeout","move_uci","ms"}]}`
— written by `serve` (POST /api/progress) or by Claude during /chess-practice.

## serve API (localhost only)
`GET /` → viewer/index.html; static files from viewer/.
`GET /api/drills` → drills.json. `GET /api/progress` → progress.json.
`POST /api/progress` → append one attempt record. `GET /api/summary` → summary.json.
Every request must carry a loopback `Host` (`localhost` / `127.0.0.1` / `[::1]`,
port ignored) or it gets 403 — binding loopback alone does not stop DNS
rebinding. `POST` additionally requires `Content-Type: application/json` (415
otherwise) and, when an `Origin` header is present at all, a loopback origin
(403 otherwise).

## CLI registry
`python -m chesscoach {init,doctor,download,analyze,retag,patterns,drills,report,verify,serve,run}`.
`__main__.py` registers ALL subcommands with lazy imports — later modules never edit it.

## Addendum: pacing + opening context (2026-07-28b)

### drills.json — additive fields per drill
`opening_context`: null, or:
```json
{"eco": "B01", "name": "Scandinavian Defense",
 "line_san": "1. e4 d5 2. exd5 Qxd5 3. Nc3",   // the user's OWN opening-tree node
 "trigger_san": "Nc3",                          // opponent move after which the user goes wrong (nullable)
 "n_reached": 14, "n_errors": 5, "your_score": 0.32}
```
Populated for find_move/blunder_check drills whose position falls inside (or within
8 plies after) one of the user's opening-tree nodes with n_reached >= 5. The viewer
renders it as the drill's context line ("You've reached this 14× and gone wrong 5×
after Nc3."). Drill selection must prefer clustered/recurring positions over
isolated one-off blunders so the deck reads as themed, not random.

### summary.json — new section `opening_lines` {white:[...], black:[...]}
Per entry: {line_san, eco, name, n_games, score, avg_clock_after,
trigger: null | {san, n_after, n_errors, error_rate, example_urls[<=3]}}.
"Panic points": the specific opponent move at a high-traffic node after which the
user's blunder rate within the next 8 plies is highest (min n_after >= 5). Top 5
per color, worst first. Report renders these as sentences, not tables only.

### Viewer pacing contract (no schema change; behavior)
- Default is UNTIMED ("practice mode"); "bullet mode" opt-in checkbox replaces the
  old default-on "timed" box; choice persists (localStorage, best-effort).
- Every drill starts gated: after the run-in, board shows "ready — click or press
  space" and nothing counts until the user starts it.
- Bullet-mode timeout: the rep is scored a miss immediately, but the answer is
  NEVER auto-revealed — banner offers "keep trying" (default) / space to reveal.
- Reveal is always an explicit user action (move played, or space).
