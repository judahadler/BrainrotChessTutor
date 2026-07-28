# CRITIQUES.md — how this design got blunder-checked before it coached anyone

Before a line of pipeline code was written, v1 of BrainrotChessTutor was
put through two independent adversarial reviews — one technical, one
product. Both came back with real problems. This is a short honest record
of what they caught and how v2 (the design in `docs/DESIGN.md`) responds to
each.

## The technical critique

The core objection: v1 planned to run every ply through Stockfish at a
fixed **60ms time limit** and treat the result as ground truth. The critic
pointed out this doesn't hold up:

- **Time-based limits are not reproducible.** The same position analyzed
  twice on the same machine can return different evals depending on load,
  and evals are *definitely* not reproducible across machines. A coaching
  tool that can't reproduce its own numbers can't be trusted to grade
  drills consistently.
- **Hash-table carryover across positions.** Reusing one engine process
  across a whole game means later evaluations can be quietly influenced by
  transposition-table entries from earlier, unrelated positions in the
  same game — a subtle, hard-to-notice source of nondeterminism.
- **60ms search disagrees with deeper search on the best move roughly 20%
  of the time.** That's not a rounding error — one in five "best moves" at
  screening depth would be a different move at real depth. Presenting
  screening-depth verdicts as authoritative would mean confidently telling
  users the wrong move was right one time in five.

This produced the two-tier, node-limited analysis design: a cheap
**tier-1 node-limited screen** (never trusted for anything but "was there
a big wp drop here," except at the blunder tier) followed by a **tier-2
verify pass** at a much higher node count with multipv=3 for every
candidate the screen flags. Node limits, not time limits, because node
counts are reproducible across runs and machines. Every analysis record is
stamped with the exact engine identity, limits, and options used, and a
resume cache key is built from `(game_uuid, engine_id, limits, options)` so
a config change can't silently mix stale and fresh evals. A fresh `game=`
object is created per `analyse()` call specifically to force `ucinewgame`
and kill hash carryover between plies. Each game's analysis lands in its
own file, written temp-then-rename, so there's no shared JSONL file that
corruption or a crash mid-write can poison.

Two more things fell out of the same review:

- **Explanations must live outside generated files.** If Claude's
  hand-written drill explanations lived inside `drills.json`, regenerating
  drills (which happens often, as new games are analyzed) would silently
  destroy hours of coaching text. Explanations now live in their own
  `explanations.json`, keyed by a stable drill id, and get merged back in
  every time `drills` regenerates — never overwritten, never deleted for
  drills still in scope.
- **No engine in the browser.** WASM Stockfish in a zero-build,
  `file://`-capable static viewer was a dead end — COOP/COEP requirements
  for threaded WASM don't survive `file://`, and a non-threaded fallback
  is too slow to grade moves live. So every gradeable move is precomputed
  server-side at drill-generation time (tier 3: deep multipv plus an eval
  for every capture and check in the position) and shipped as
  `graded_moves` in the drill record. The viewer never runs an engine; it
  looks up a verdict. Anything not in that precomputed set is labeled
  "not analyzed," never "wrong."
- **`localStorage` is unreliable on `file://`.** Some browsers restrict or
  partition it for file-origin pages, so silently relying on it for
  progress tracking would lose data invisibly. Hence the `serve` command —
  a small stdlib HTTP server that gives progress a real POST endpoint and
  a real file (`data/drills/progress.json`), with localStorage kept only
  as a wrapped, try/catch, in-memory-fallback backup plus an honest manual
  export when `serve` isn't running.

## The product critique

The core objection: v1 was, functionally, a classical average-centipawn-
loss tool pointed at bullet games — and that's the wrong tool for the
format. In 1-minute chess, the levers that actually decide games are rarely
"know more chess." The critic argued the real levers are: how you spend
your clock, whether you tilt across a session, whether your premoves are
sound, and whether you're actually being punished for the mistakes you do
make.

That reframed the whole metrics layer. Loss-cause decomposition (checkmated
vs. flagged-while-winning vs. flagged-while-equal, etc.) became the
headline metric, not a footnote — because a player flagging 45% of losses
in equal positions needs time-management coaching, not tactics puzzles,
and a classical ACPL report would never surface that distinction. Clock
curves, session/tilt tracking (with a concrete prescriptive stop rule), and
premove-specific categories (premoved blunders, unsafe premoves, missed
premoves in trivial positions) all became first-class sections of
`patterns`, sitting alongside — not underneath — the tactical taxonomy.

The critique also pushed on the drills themselves: a puzzle-only drill set
teaches "puzzle mode = there's a tactic here," which is a different skill
from noticing a tactic exists in a normal game. That's why roughly 40% of
drills are quiet negative controls ("nothing is hanging — just play a
sound move"), why drills carry a countdown timer instead of unlimited
think time, and why there's a distinct blunder-check mode — a fast
yes/no "is anything of yours hanging?" — that trains the pre-move scan
habit directly instead of just testing tactical vision in isolation.

Finally: leak severity alone doesn't tell you where to focus, because a
mistake nobody ever punishes matters less than one opponents convert every
time. That's why the same analysis pass that grades the user's moves also
grades the opponent's, feeding **punish rates** and a **peer baseline**
("you hang pieces at 1.4x your opposition's rate") that rank leaks by
`frequency × punish_rate × severity` rather than raw frequency alone.

## The frame

Both reviews happened before any pipeline code existed, specifically so
neither set of problems would have to be discovered by a user losing trust
in a live coaching session. The short version: the tool's own design was
blunder-checked before it was allowed to coach anyone.
