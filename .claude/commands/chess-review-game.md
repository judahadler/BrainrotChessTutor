# /chess-review-game

Deep-dive review of a single game. Ask the user which game if they haven't
specified one: a chess.com game URL, or the phrase "latest loss."

## 1. Identify the game

Read `data/games/index.json` (shape per `docs/SCHEMAS.md`: list of games
with `uuid`, `url`, `result_class`, `loss_cause`, `user_color`, etc).

- If given a URL, match it against each game's `url` field.
- If given "latest loss," find the game with the most recent `end_time`
  where `result_class == "loss"`.

If no match is found, tell the user and stop (don't guess at a uuid).

## 2. Load the analysis

Read `data/analysis/games/{uuid}.json` for that game's `uuid`. If the file
doesn't exist, tell the user this game hasn't been analyzed yet (suggest
running `analyze` again, possibly without `--limit`, since analysis only
covers a bounded recent window by default) and stop.

## 3. Find the critical moments

Walk the `plies` array. Identify the critical moments as the plies with
the **largest `wp_drop`**, restricted to **tier-2 confirmed** plies (i.e.
`tier >= 2` and a non-null `severity` — don't treat tier-1
`blunder_screen`-only plies as confirmed). Pick roughly the top 3-5 by
`wp_drop` for this user's own moves (`is_user: true`), though also mention
a standout opponent moment if one is dramatically larger and relevant to
what the user should have punished.

## 4. Narrate them

For each critical moment, present:
- Move number, side, SAN (e.g. "move 23, you played `Qh4??`").
- The clock: use `clk_before`/`elapsed` to say something concrete like
  "you had 12 seconds on the clock here" or "you spent only 0.3s — this
  looks like a premove" (elapsed ≤ ~0.2s in a 1+0 game).
- The eval swing (`eval_before` → `eval_after`, or the wp numbers) in
  plain language ("you went from roughly equal to losing").
- The best move (`best_uci`/`best_san`) and, if present, the
  `refutation_uci` — what the opponent's reply exploited.
- Any `tags` on the ply (hedge `back_rank` per `CLAUDE.md` if it appears).

Do not invent evaluation numbers or lines beyond what's stored in this
ply's record.

## 5. Connect to known leak patterns

Read `data/patterns/summary.json`'s `categories` and `top_leaks` for the
user's color in this game. For each critical moment, note if its
`category`/`tags` match one of the user's already-known leaks (by name,
`n`, `punish_rate`) — e.g. "this is another instance of the hung-piece
pattern that's currently your #1 leak (n=34, 1.4x peer rate)." If a
moment's category ISN'T among the top leaks, say so too rather than
forcing a connection that isn't there.

Close with a short, honest summary of what this game illustrates about the
user's overall patterns — grounded only in numbers from `summary.json` and
this game's own analysis file.
