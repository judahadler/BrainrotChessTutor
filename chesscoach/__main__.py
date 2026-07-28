"""``python -m chesscoach <command>`` — the CLI registry.

This file registers **all** subcommands up front with lazy imports. No command
module ever needs to edit it. Two extension points keep it that way:

1. **Extra flags.** If ``chesscoach/commands/<cmd>.py`` defines
   ``add_arguments(parser)``, it is called on that command's subparser right
   before parsing (only for the command actually being run, so imports stay
   lazy). Subparsers use ``conflict_handler="resolve"``, so a module may
   redefine any baseline flag declared here.
2. **Entry point.** The module must expose ``main(args)`` or ``run(args)``
   returning an int exit code (``None`` counts as 0).

A command whose module does not exist yet exits 2 with "not yet implemented".
"""

from __future__ import annotations

import argparse
import importlib
import sys
from typing import Any, Callable, Sequence

PROG = "python -m chesscoach"

#: Pipeline order used by the ``run`` command.
PIPELINE: tuple[str, ...] = ("download", "analyze", "patterns", "drills", "report")


# --------------------------------------------------------------- baseline args
# Only the flags documented in docs/DESIGN.md. Command modules add their own via
# add_arguments(); duplicates resolve in the module's favor.


def _args_init(p: argparse.ArgumentParser) -> None:
    p.add_argument("--user", required=True, help="chess.com username (any case)")
    p.add_argument(
        "--time-controls",
        default=None,
        help='comma-separated list, e.g. "60,60+1" (default: 60,60+1)',
    )
    p.add_argument("--engine-path", default=None, help="path to the Stockfish binary")
    p.add_argument("--rating-band", type=int, default=None, help="override auto-detected band")
    p.add_argument("--force", action="store_true", help="overwrite an existing config")


def _args_doctor(p: argparse.ArgumentParser) -> None:
    p.add_argument("--quiet", action="store_true", help="only print failures")


def _args_download(p: argparse.ArgumentParser) -> None:
    p.add_argument(
        "--max-months", type=int, default=None,
        help="only the most recent N monthly archives (testing)",
    )
    p.add_argument(
        "--force", action="store_true",
        help="ignore cached ETags and re-fetch every month",
    )


def _args_analyze(p: argparse.ArgumentParser) -> None:
    p.add_argument("--limit", type=int, default=None, help="most recent N games")
    p.add_argument("--uuid", default=None, help="analyze a single game by uuid")
    p.add_argument("--force", action="store_true", help="re-analyze even if cached")


def _args_patterns(p: argparse.ArgumentParser) -> None:
    p.add_argument("--no-snapshot", action="store_true", help="skip patterns/history write")


def _args_drills(p: argparse.ArgumentParser) -> None:
    p.add_argument("--count", type=int, default=None, help="number of drills to generate")


def _args_report(p: argparse.ArgumentParser) -> None:
    p.add_argument("--out", default=None, help="output path (default data/reports/coach-report.md)")


def _args_verify(p: argparse.ArgumentParser) -> None:
    p.add_argument("--sample", type=int, default=None, help="positions to re-check")


def _args_serve(p: argparse.ArgumentParser) -> None:
    p.add_argument("--port", type=int, default=8765)
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--open", action="store_true", help="open the viewer in a browser")


def _args_run(p: argparse.ArgumentParser) -> None:
    p.add_argument("--user", default=None, help="run init first with this username")
    p.add_argument("--max-months", type=int, default=None)
    p.add_argument("--limit", type=int, default=None, help="games to analyze")
    p.add_argument(
        "--skip", default="",
        help="comma-separated pipeline steps to skip "
             "(download,analyze,patterns,drills,report)",
    )


#: name -> (module suffix or None for built-in, help text, baseline-arg adder)
COMMANDS: dict[str, tuple[str | None, str, Callable[[argparse.ArgumentParser], None]]] = {
    "init":     ("init",     "create data/config.json for a chess.com user", _args_init),
    "doctor":   ("doctor",   "check python, deps, Stockfish, config, data dirs", _args_doctor),
    "download": ("download", "fetch monthly archives and build games/index.json", _args_download),
    "analyze":  ("analyze",  "two-tier Stockfish analysis of every ply", _args_analyze),
    "patterns": ("patterns", "aggregate analysis into patterns/summary.json", _args_patterns),
    "drills":   ("drills",   "generate drills.json + viewer/drills.js", _args_drills),
    "report":   ("report",   "write the deterministic coach report", _args_report),
    "verify":   ("verify",   "re-analyze a sample deeper; print label-flip rate", _args_verify),
    "serve":    ("serve",    "localhost viewer + progress API", _args_serve),
    "run":      (None,       "init -> download -> analyze -> patterns -> drills -> report", _args_run),
}


# ------------------------------------------------------------------- dispatch


class NotImplementedCommand(RuntimeError):
    pass


def _import_command(name: str):
    """Import ``chesscoach.commands.<name>`` lazily; None if it doesn't exist."""
    module_name = COMMANDS[name][0]
    if module_name is None:
        return None
    try:
        return importlib.import_module(f"chesscoach.commands.{module_name}")
    except ModuleNotFoundError as exc:
        # only swallow "the command module itself is missing"
        missing = getattr(exc, "name", "") or ""
        if missing in (
            f"chesscoach.commands.{module_name}",
            f"chesscoach.commands",
        ):
            return None
        raise


def _entry(module) -> Callable[[argparse.Namespace], Any]:
    fn = getattr(module, "main", None) or getattr(module, "run", None)
    if fn is None:
        raise NotImplementedCommand(
            f"{module.__name__} defines neither main(args) nor run(args)"
        )
    return fn


def invoke(name: str, args: argparse.Namespace) -> int:
    """Run one command by name. Used by ``run`` to chain the pipeline."""
    module = _import_command(name)
    if module is None:
        print(
            f"error: '{name}' is not yet implemented "
            f"(missing chesscoach/commands/{COMMANDS[name][0]}.py)",
            file=sys.stderr,
        )
        return 2
    code = _entry(module)(args)
    return 0 if code is None else int(code)


# --------------------------------------------------------------------- parser


def build_parser() -> tuple[argparse.ArgumentParser, argparse._SubParsersAction]:
    parser = argparse.ArgumentParser(
        prog=PROG,
        description="BrainrotChessTutor — a local chess coach for chess.com bullet.",
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="chattier output")
    sub = parser.add_subparsers(dest="command", metavar="{" + ",".join(COMMANDS) + "}")
    for name, (_module, helptext, add_args) in COMMANDS.items():
        sp = sub.add_parser(
            name, help=helptext, description=helptext, conflict_handler="resolve"
        )
        add_args(sp)
        sp.set_defaults(command=name)
    return parser, sub


def _peek_command(argv: Sequence[str]) -> str | None:
    for token in argv:
        if token in COMMANDS:
            return token
        if not token.startswith("-"):
            return None
    return None


def _augment(sub: argparse._SubParsersAction, name: str) -> None:
    """Let the command module register its own flags, if it exists."""
    try:
        module = _import_command(name)
    except Exception:
        return
    if module is None:
        return
    adder = getattr(module, "add_arguments", None)
    if callable(adder):
        adder(sub.choices[name])


def namespace_for(sub: argparse._SubParsersAction, name: str, **overrides) -> argparse.Namespace:
    """Default namespace for a subcommand, with *overrides* applied.

    Used by ``run`` so each step sees the same defaults it would get from the
    command line.
    """
    ns = argparse.Namespace()
    parser = sub.choices[name]
    for action in parser._actions:
        if action.dest not in (argparse.SUPPRESS, "help"):
            setattr(ns, action.dest, action.default)
    ns.command = name
    for key, value in overrides.items():
        setattr(ns, key, value)
    return ns


# ------------------------------------------------------------------------ run


def _cmd_run(args: argparse.Namespace, sub: argparse._SubParsersAction) -> int:
    """Chain the pipeline by calling each command's entry function."""
    from . import config as config_mod

    skip = {s.strip() for s in (args.skip or "").split(",") if s.strip()}
    unknown = skip - set(PIPELINE)
    if unknown:
        print(f"error: unknown --skip step(s): {', '.join(sorted(unknown))}", file=sys.stderr)
        return 2

    if args.user:
        _augment(sub, "init")
        ns = namespace_for(sub, "init", user=args.user, verbose=args.verbose, force=False)
        code = invoke("init", ns)
        if code:
            return code
    elif not config_mod.exists():
        print(config_mod.MISSING_CONFIG_HINT, file=sys.stderr)
        print("  (or: python -m chesscoach run --user NAME)", file=sys.stderr)
        return 2

    step_overrides: dict[str, dict[str, Any]] = {
        "download": {"max_months": args.max_months},
        "analyze": {"limit": args.limit},
    }

    for step in PIPELINE:
        if step in skip:
            print(f"--- skipping {step}")
            continue
        print(f"\n=== {step} ===")
        _augment(sub, step)
        overrides = {k: v for k, v in step_overrides.get(step, {}).items() if v is not None}
        overrides["verbose"] = args.verbose
        ns = namespace_for(sub, step, **overrides)
        code = invoke(step, ns)
        if code:
            print(f"error: {step} failed (exit {code})", file=sys.stderr)
            return code
    return 0


# ----------------------------------------------------------------------- main


def main(argv: Sequence[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    parser, sub = build_parser()

    name = _peek_command(argv)
    if name and name != "run":
        _augment(sub, name)

    args, extra = parser.parse_known_args(argv)
    if extra and getattr(args, "command", None) not in (None, "run"):
        # a not-yet-implemented module can't declare its flags; keep them around
        setattr(args, "extra_args", extra)
    elif extra:
        parser.error(f"unrecognized arguments: {' '.join(extra)}")

    if not getattr(args, "command", None):
        parser.print_help()
        return 1

    try:
        if args.command == "run":
            return _cmd_run(args, sub)
        return invoke(args.command, args)
    except KeyboardInterrupt:
        print("\ninterrupted", file=sys.stderr)
        return 130
    except NotImplementedCommand as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:  # noqa: BLE001 — CLI boundary
        if getattr(args, "verbose", False):
            raise
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
