# /chess-coach

A full coaching session. Use `.venv/bin/python` if `.venv/` exists, else
`python3` — written below as `$PY`.

## 1. Read the data

Read:
- `data/patterns/summary.json`
- `data/reports/coach-report.md`
- `data/drills/drills.json`

If any is missing, tell the user to run `/chess-setup` (or the underlying
`patterns`/`drills`/`report` commands) first, and stop.

## 2. Report on movement before picking new targets

Check `data/patterns/history/` for snapshot files. If there are **2 or
more** snapshots:
- Identify which leaks were previously targeted (look at the coaching
  narrative you wrote last time, if reachable, or take the most recent
  snapshot's `top_leaks` as the prior target set).
- Compare those specific leak rates across the snapshots (oldest relevant
  vs newest, restricted to games played since targeting began — the
  deterministic `report` output already computes this trend block; read it
  from `data/reports/coach-report.md` rather than recomputing it
  yourself).
- **Report this movement to the user FIRST, before discussing anything
  new.** Say plainly whether each previously targeted leak improved, held
  flat, or got worse, with the numbers. Do not skip this step or bury it —
  it's the accountability loop that makes the coaching real.

If there are fewer than 2 snapshots, skip this and say so briefly (e.g.
"not enough history yet to show trend — this is session one").

## 3. Coaching narrative

From `summary.json`'s `top_leaks.white` and `top_leaks.black` (3 items max
each, per the schema), for each color produce:
- The leak title, `n`, `rate`, `punish_rate`, `peer_multiple`.
- One named habit (already provided in the data as `habit` — you may
  restate it more conversationally, but don't invent a different habit).
- Bullet-specific reasoning: why this matters in 1-minute chess
  specifically (clock pressure, premove risk, recognition speed) — not
  abstract chess theory.

Then cover `top_leaks.global` (max 2 items) in a short **"across both
colors"** section. These leaks — session tilt, premove discipline — are
measured over the whole dataset and have no color of their own; they used to
be printed twice, once per color. Do not attribute them to white or black.

Follow all rules in `CLAUDE.md`: never invent a number, respect `n`, hedge
`back_rank`, lead with time/tilt coaching if that's the #1 loss cause per
`loss_causes` in `summary.json`.

## 4. Write drill explanations

For each drill in `data/drills/drills.json`, write a concise **2-4
sentence** explanation and store it in `data/drills/explanations.json`,
keyed by the drill's `id` field (see `docs/SCHEMAS.md` for the exact
shape: `{"<drill_id>": "markdown text", ...}`). Read the existing
`explanations.json` first if it exists and preserve/update rather than
blowing away entries for drills not currently in `drills.json`.

Each explanation should cover:
- **Why the mistake is tempting** — what makes the played move look
  reasonable at a glance, especially under bullet time pressure.
- **The recognition cue** for the right move — the concrete thing to
  notice next time (a hanging piece, a back-rank weakness, a check that
  refutes the plan) that would trigger playing correctly.

Base this ONLY on the drill's own stored data (`multipv`, `graded_moves`,
`category`, `severity`, `refutation` info if present) — never invent an
engine line that isn't in the drill record.

Do not touch any field of `drills.json` other than by regenerating it in
the next step — you author `explanations.json` only.

## 5. Merge and confirm

```
$PY -m chesscoach drills
```
This regenerates `drills.json`, merging your `explanations.json` in by
drill id without destroying anything. Confirm to the user that
explanations were written and merged, and briefly note how many drills now
have explanations vs. don't.
