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
    "refutation_uci": "d8h4"           // first move of PV after played move, when severity>=mistake
   }
 ]
}
```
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
`top_leaks` {white:[3 items max], black:[3 items max]} — each {leak_id, title, n, rate, punish_rate, peer_multiple, habit, drill_categories[]}.
Snapshots: same shape at `data/patterns/history/YYYY-MM-DD.json`.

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
   "explanation": ""                // merged from explanations.json; generators never author this
  }
]}
```
`data/drills/explanations.json`: `{"<drill_id>": "markdown text", ...}` — written
ONLY by Claude (/chess-coach); `drills` merges, never deletes.
`data/drills/progress.json`: `{"attempts": [{"drill_id","ts","result":"pass|fail|timeout","move_uci","ms"}]}`
— written by `serve` (POST /api/progress) or by Claude during /chess-practice.

## serve API (localhost only)
`GET /` → viewer/index.html; static files from viewer/.
`GET /api/drills` → drills.json. `GET /api/progress` → progress.json.
`POST /api/progress` → append one attempt record. `GET /api/summary` → summary.json.

## CLI registry
`python -m chesscoach {init,doctor,download,analyze,patterns,drills,report,verify,serve,run}`.
`__main__.py` registers ALL subcommands with lazy imports — later modules never edit it.
