# /chess-setup

Guided onboarding for BrainrotChessTutor. Run these steps in order, narrating
results to the user in plain language as you go. Follow the command-style
rule in `CLAUDE.md`: use `.venv/bin/python` if `.venv/` exists in the repo
root, else `python3`. Below, `$PY` means "the correct interpreter per that
rule" — substitute it, don't print it literally.

## 1. Doctor

Run:
```
$PY -m chesscoach doctor
```
Read the output carefully. If it reports problems:
- **Stockfish not found**: tell the user to install it for their OS and
  re-run doctor:
  - macOS: `brew install stockfish`
  - Debian/Ubuntu: `sudo apt install stockfish`
  - Windows: `winget install Stockfish.Stockfish`
  - Or: set `"engine_path": "/path/to/stockfish"` in `data/config.json`
    (create the file first via step 3 if it doesn't exist yet, then edit
    it and re-run doctor).
- **Python version too old**: tell them they need Python ≥3.10 and to
  recreate the venv with a newer interpreter.
- **No config yet**: expected before `init` — proceed to step 2.
Do not proceed to download/analyze until doctor is clean (or the user
explicitly says to continue anyway).

## 2. Get the chess.com username

Check if `data/config.json` already exists and has a `username`. If not,
ask the user for their chess.com username.

## 3. Init

```
$PY -m chesscoach init --user <username>
```
This writes `data/config.json` (normalizes the username, auto-detects
Stockfish, auto-detects rating band). Report back what got detected —
engine path found, rating band, etc.

## 4. Download

```
$PY -m chesscoach download
```
This prints a **time-control histogram** of the user's games — narrate it
to them plainly (e.g. "most of your games are 1+0 bullet, with some
1+1"). Compare it against `data/config.json`'s `time_controls` (default
`["60", "60+1"]`). **If the user's bullet games are mostly 60+1 (1+1) or
another control not in that list, edit `data/config.json` to add it** so
`analyze`/`patterns` don't silently exclude their games. Tell the user you
did this and why.

## 5. Analyze

Before running, warn the user honestly: analysis takes roughly **15-25
seconds PER GAME** depending on machine speed, since it's a two-tier
Stockfish pass over every ply of every game. Suggest a first pass of 30
games (**~10 minutes**):
```
$PY -m chesscoach analyze --limit 30
```
The default (`game_limit`, 500 games) is a **multi-hour background job** —
say so plainly before anyone starts it, and suggest running it in the
background or overnight. Once they're happy with the sample, mention they
can re-run with a larger `--limit` (or none) later; `analyze` is resumable,
so nothing already analyzed is repeated.

## 6. Patterns, drills, report

```
$PY -m chesscoach patterns
$PY -m chesscoach drills
$PY -m chesscoach report
```
Run these once analysis is done.

## 7. Summarize and hand off

Read `data/patterns/summary.json`, specifically `top_leaks.white`,
`top_leaks.black` and `top_leaks.global` (the last holds colorless leaks —
session tilt, premove discipline — measured over every game; mention them
once, not under each color). Summarize the top leaks for the user's color(s) in
plain language: name, `n`, `rate`, `punish_rate`, `peer_multiple`, and the
named `habit` for each. Follow the rules in `CLAUDE.md` — quote only
numbers you can see in the file, respect low sample sizes, hedge
`back_rank` if it appears.

End by offering: "Want to go deeper? Run `/chess-coach` for a full
coaching session, or `/chess-practice` to start drilling these leaks."
