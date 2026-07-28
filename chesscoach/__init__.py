"""BrainrotChessTutor — a local-first chess coach for chess.com bullet players.

Package layout (see docs/DESIGN.md and docs/SCHEMAS.md):

    chesscoach.paths      filesystem layout (repo root, data/ subpaths)
    chesscoach.config     data/config.json load/save + defaults
    chesscoach.evalutil   THE ONLY engine-eval conversion module
    chesscoach.api        chess.com public API client (ETag-cached)
    chesscoach.pgnutils   PGN -> per-ply dicts (clocks, premoves, phase)
    chesscoach.commands.* one module per CLI subcommand, each exposing main(args)

Everything the pipeline generates lives under ``data/`` and is gitignored.
"""

__version__ = "0.1.0"
__user_agent__ = "BrainrotChessTutor (github.com/judahadler/BrainrotChessTutor)"

__all__ = ["__version__", "__user_agent__"]
