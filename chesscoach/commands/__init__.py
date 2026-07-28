"""CLI command modules.

Each module here exposes ``main(args) -> int | None`` (or ``run(args)``) and may
optionally expose ``add_arguments(parser)`` to register extra flags on its
subparser. ``chesscoach/__main__.py`` discovers both lazily and never needs to
be edited when a command is added or grows a flag.
"""
