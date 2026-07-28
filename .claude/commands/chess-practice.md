# /chess-practice

Runs a live practice session. Use `.venv/bin/python` if `.venv/` exists,
else `python3` — written below as `$PY`.

## 1. Start the server

Check whether the practice viewer is already reachable (e.g. a quick check
against `http://localhost:8642`, or check for an existing `chesscoach serve`
process). If it's not running, start it in the background:
```
$PY -m chesscoach serve
```
Run this as a background process — do not block on it, since it's a
long-running server.

Tell the user to open **http://localhost:8642** in their browser and start
doing reps (click-to-move, countdown timer per drill, find-the-move / quiet
/ blunder-check modes).

## 2. Coach the session

The user will do reps in the browser (or, if they prefer, tell you moves
in chat and you can discuss those directly). Periodically — after they say
they've done some reps, or when asked — read `data/drills/progress.json`
(shape: `{"attempts": [{"drill_id","ts","result","move_uci","ms"}]}`).

For each new attempt since you last looked:
- Look up the corresponding drill in `data/drills/drills.json` by
  `drill_id`.
- Discuss misses using that drill's own stored `multipv` and
  `graded_moves` — e.g. "that was graded `mistake`, the best line was
  `<best_uci/san>` at `<eval>`." **Never invent an engine line or verdict
  that isn't already in the drill's stored data.** If the user's played
  move isn't in `graded_moves`, say it's "not analyzed" — never call it
  wrong.
- If the drill has an `explanation` field (written by `/chess-coach`),
  use it to add the "why this is tempting" / recognition-cue framing
  rather than re-deriving your own from scratch.

## 3. Track streaks and resurface failures

Track the current pass streak across attempts in this session and mention
it periodically (encouragement, not nagging). Keep an eye on which drills
the user is failing repeatedly — if a `drill_id` shows multiple `fail` or
`timeout` results, call it out explicitly and make sure it's one of the
ones they see again (the viewer already orders failed-drills-first; you're
reinforcing that verbally, not changing the ordering yourself).

## 4. End with one takeaway

When the user wants to stop, close with exactly **one** concrete takeaway
habit for next session — grounded in what actually happened in this
session's `progress.json` data (e.g. "you passed every quiet-control drill
but missed both hung-piece drills under 5 seconds — next session, slow
down your pre-move scan specifically on drills tagged `hung_piece`").
Don't pad this with multiple takeaways; pick the single most useful one.
