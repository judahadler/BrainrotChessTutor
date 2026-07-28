# BrainrotChessTutor

```bash
git clone <this repo> && cd BrainrotChessTutor
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python -m chesscoach doctor   # check Stockfish/Python are set up
.venv/bin/python -m chesscoach run --user YOURCHESSCOMNAME
```

## What it is

BrainrotChessTutor is a bullet-native chess coach, not another ACPL counter. It
downloads your chess.com game history, runs it through a deterministic
Python + Stockfish pipeline, and surfaces the things that actually lose
1-minute games: *why* you're losing (flagged while winning? checkmated in an
equal position?), how you spend your clock, whether you tilt across a
session, whether your premoves are safe, and which tactical patterns keep
recurring. Then it drills you on exactly those leaks — with Claude Code as
the coach, reading the local analysis and talking to you about it. No LLM
API keys, ever: every number in the coaching comes from a JSON file on your
own disk.

## Requirements

- Python ≥ 3.10
- Stockfish, discoverable on your `PATH` or pointed to via `engine_path` in
  `data/config.json`:
  - macOS: `brew install stockfish`
  - Debian/Ubuntu: `sudo apt install stockfish`
  - Windows: `winget install Stockfish.Stockfish`
  - Anything else (or a specific binary you want to pin): set
    `"engine_path": "/path/to/stockfish"` in `data/config.json` after `init`.

Run `python -m chesscoach doctor` any time to check both of these and get
per-OS fix suggestions.

## Two ways to use it

**Plain CLI.** Everything works with no Claude Code at all — a stranger who
just wants deterministic tables gets the full product:

```bash
.venv/bin/python -m chesscoach init --user YOURNAME
.venv/bin/python -m chesscoach run --user YOURNAME   # download+analyze+patterns+drills+report
```

**Guided, coached experience.** Open this repo in Claude Code and type
`/chess-setup`. Claude walks you through `doctor`, `init`, `download`,
`analyze` (with ETA warnings), `patterns`, `drills`, `report`, then reads
your top leaks out loud and offers `/chess-coach` next.

## Pipeline command reference

| Command | What it does |
|---|---|
| `init --user NAME` | Writes `data/config.json`; normalizes username, detects Stockfish, sets rating band |
| `doctor` | Checks Python/Stockfish/config, prints per-OS fixes |
| `download` | Pulls monthly chess.com archives → `data/raw/`, builds `data/games/index.json`, prints time-control histogram |
| `analyze` | Two-tier Stockfish pass over every ply (user + opponent) → `data/analysis/games/{uuid}.json` |
| `patterns` | Aggregates loss causes, time usage, sessions/tilt, premoves, mistake taxonomy, punish rates, openings, conversion → `data/patterns/summary.json` |
| `drills` | Selects and grades practice positions → `data/drills/drills.json` (merges Claude's `explanations.json`) |
| `report` | Deterministic markdown report → `data/reports/coach-report.md` |
| `verify` | Re-analyzes a sample deeper, prints label-flip rate (honesty check on the classifier) |
| `serve` | Starts the local practice viewer + progress API |
| `run` | init→download→analyze→patterns→drills→report in one shot |

## The practice viewer

```bash
.venv/bin/python -m chesscoach serve
```

Then open **http://localhost:8642**. It's a static, zero-build, zero-CDN
board (click-to-move) that drills you on your own recurring mistakes, plus
quiet negative controls ("nothing is hanging — just play a normal move")
and a fast blunder-check mode, with a countdown timer per drill. Progress
posts to `data/drills/progress.json` via the local server.

## Privacy

Your games never leave your machine. `download` talks only to chess.com's
public read API. Everything generated — raw archives, analysis, patterns,
drills, progress, reports — lives under `data/`, which is entirely
gitignored. There is no LLM API call anywhere in this pipeline; the only
"AI" involved is your own Claude Code session reading files on your disk.

## How this was designed

v1 of this tool was put through two independent adversarial reviews — one
technical, one product — before a line of the pipeline was written. See
[`docs/DESIGN.md`](docs/DESIGN.md) for the resulting architecture and
[`docs/CRITIQUES.md`](docs/CRITIQUES.md) for what the critics actually
caught and how it changed the design.

## Limitations (read this before trusting a number)

- Engine analysis is **tiered and sampled**, not exhaustive: most plies only
  get a fast node-limited screen; only wp-drop candidates get a deeper,
  multipv-3 verification pass. `verify` exists specifically to quantify how
  often that screen disagrees with deeper search — expect it to be
  nonzero.
- Mistake/blunder thresholds are **rating-band heuristics**, not universal
  truths — a "blunder" at 1200 is calibrated differently than one at 2000.
- Tags like `back_rank` are documented low-confidence in `docs/SCHEMAS.md`
  and `chesscoach/categories.py` (a shape heuristic, not a proof) and should
  be read as "plausible pattern," not "certain diagnosis."
- Everything is a heuristic over win-probability deltas from one engine at
  finite depth. It is a practical bullet coach, not a source of objective
  truth about a position.
