"""Minimal deterministic Stockfish helper for **tier-3** drill deepening.

Deliberately self-contained and small: ``drills`` needs a handful of node-limited
``analyse()`` calls and nothing else, so it does not import the (much larger)
tier-1/tier-2 machinery in :mod:`chesscoach.engine`. Some duplication is the
price of keeping the two independent.

Determinism rules from docs/DESIGN.md, all enforced here:

* **node limits only** — never time limits, never depth-only.
* a **fresh ``game=object()``** for every ``analyse()`` call, which makes
  python-chess emit ``ucinewgame`` and clears the transposition table, so the
  same position always yields the same evaluation.
* every result is stamped by the caller with :attr:`DrillEngine.engine_id`.

Usage::

    with DrillEngine.from_config(cfg) as eng:
        lines = eng.analyse(board, nodes=1_500_000, multipv=5)
        info  = eng.analyse_one(board, nodes=375_000)

``analyse`` always returns a ``list[InfoDict]`` (length 1 when multipv is 1 or
the position is terminal-adjacent); ``analyse_one`` returns the single dict.
The engine is quit exactly once, including on exceptions and Ctrl-C.
"""

from __future__ import annotations

import shutil
from types import TracebackType
from typing import Any, Iterable, Mapping

import chess
import chess.engine

__all__ = ["DrillEngine", "DrillEngineError"]


class DrillEngineError(RuntimeError):
    """Stockfish is missing, unusable, or died mid-analysis."""


class DrillEngine:
    """A thin, deterministic wrapper around one ``SimpleEngine`` process."""

    def __init__(
        self,
        engine_path: str,
        options: Mapping[str, Any] | None = None,
        *,
        timeout: float = 30.0,
    ) -> None:
        self.engine_path = str(engine_path)
        self.options: dict[str, Any] = dict(options or {})
        self.timeout = timeout
        self._engine: chess.engine.SimpleEngine | None = None
        self.engine_id: str = "unknown"
        #: number of analyse() calls made — handy for progress lines and tests.
        self.calls: int = 0

    # ------------------------------------------------------------ construction

    @classmethod
    def from_config(cls, cfg: Mapping[str, Any]) -> "DrillEngine":
        """Build from ``data/config.json`` (``engine_path`` + ``engine_options``).

        Falls back to ``shutil.which("stockfish")`` when the config path is empty
        so a half-configured install still works.
        """
        path = (cfg.get("engine_path") or "").strip() or (shutil.which("stockfish") or "")
        if not path:
            raise DrillEngineError(
                "no Stockfish binary configured.\n"
                "  run: python -m chesscoach doctor"
            )
        return cls(path, cfg.get("engine_options") or {})

    # ------------------------------------------------------------- lifecycle

    def open(self) -> "DrillEngine":
        if self._engine is not None:
            return self
        try:
            engine = chess.engine.SimpleEngine.popen_uci(self.engine_path, timeout=self.timeout)
        except (OSError, chess.engine.EngineError, chess.engine.EngineTerminatedError) as exc:
            raise DrillEngineError(f"could not start engine at {self.engine_path}: {exc}") from exc
        self._engine = engine
        try:
            name = engine.id.get("name", "") or "Stockfish"
            self.engine_id = name
            if self.options:
                engine.configure(_supported_options(engine, self.options))
        except BaseException:
            self.close()
            raise
        return self

    def close(self) -> None:
        """Quit the engine process. Safe to call twice; never raises."""
        engine, self._engine = self._engine, None
        if engine is None:
            return
        try:
            engine.quit()
        except BaseException:  # noqa: BLE001 — best-effort teardown
            try:
                engine.close()
            except BaseException:
                pass

    def __enter__(self) -> "DrillEngine":
        return self.open()

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> bool:
        # runs for normal exit, exceptions, and KeyboardInterrupt alike
        self.close()
        return False

    # -------------------------------------------------------------- analysis

    def analyse(
        self,
        board: chess.Board,
        *,
        nodes: int,
        multipv: int = 1,
    ) -> list[chess.engine.InfoDict]:
        """Node-limited ``analyse`` with a fresh ``game`` token.

        Returns a list of InfoDicts ordered best-first (length ``<= multipv``,
        and shorter when the position has fewer legal moves). Terminal positions
        return ``[]`` — the caller decides what a mate/stalemate is worth.
        """
        if self._engine is None:
            raise DrillEngineError("engine is not open (use `with DrillEngine(...)`)")
        if board.is_game_over(claim_draw=False):
            return []
        n = max(1, int(nodes))
        pv = max(1, int(multipv))
        limit = chess.engine.Limit(nodes=n)
        try:
            # game=object() => a brand-new game token per call => ucinewgame =>
            # no TT carry-over between positions. This is the determinism knob.
            result = self._engine.analyse(
                board, limit, multipv=None if pv == 1 else pv, game=object()
            )
        except chess.engine.EngineTerminatedError as exc:
            raise DrillEngineError(f"engine died during analyse: {exc}") from exc
        self.calls += 1
        if isinstance(result, list):
            return list(result)
        return [result]

    def analyse_one(self, board: chess.Board, *, nodes: int) -> chess.engine.InfoDict | None:
        """Single-PV convenience wrapper; ``None`` for terminal positions."""
        infos = self.analyse(board, nodes=nodes, multipv=1)
        return infos[0] if infos else None

    # ---------------------------------------------------------------- limits

    def limits(self, *, nodes: int, multipv: int) -> dict[str, Any]:
        """The stamp that goes into generated files alongside ``engine_id``."""
        return {"drill_nodes": int(nodes), "multipv": int(multipv)}

    def __repr__(self) -> str:  # pragma: no cover
        state = "open" if self._engine is not None else "closed"
        return f"<DrillEngine {self.engine_id!r} {state} calls={self.calls}>"


def _supported_options(
    engine: chess.engine.SimpleEngine, wanted: Mapping[str, Any]
) -> dict[str, Any]:
    """Drop options this build doesn't expose instead of crashing on them."""
    available: Iterable[str] = getattr(engine, "options", {}) or {}
    lowered = {str(k).lower(): k for k in available}
    out: dict[str, Any] = {}
    for key, value in wanted.items():
        real = lowered.get(str(key).lower())
        if real is not None and not getattr(available[real], "is_managed", lambda: False)():
            out[real] = value
    return out
