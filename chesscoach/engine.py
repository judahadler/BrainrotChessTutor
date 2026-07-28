"""Deterministic Stockfish wrapper.

docs/DESIGN.md, "Determinism":

* **node-based limits only** — never time, never depth. A time limit makes the
  same position return different evals on a busy laptop; a node limit is
  reproducible.
* **a fresh ``game`` object on every ``analyse()`` call** — ``python-chess``
  sends ``ucinewgame`` whenever the ``game`` argument differs from the previous
  call, which clears the transposition table. Without it, the eval of a position
  depends on *which positions were analysed before it*, and re-running a game
  with ``--force`` produces different numbers.
* **single-threaded** (``Threads: 1`` from config) — SMP search is
  nondeterministic by construction.

Everything else in the codebase talks to the engine through this module, and
converts scores through :mod:`chesscoach.evalutil`. Raw ``.score()`` is never
called here either — this module hands ``PovScore`` objects onward untouched.

Terminal positions are never sent to the engine (a mated position has no legal
move to search); use :func:`terminal_eval`.

Ctrl-C safety: every live engine is registered in a module-level set that an
``atexit`` hook and a SIGINT handler drain, so an interrupted ``analyze`` run
never leaves an orphaned ``stockfish`` process behind.
"""

from __future__ import annotations

import atexit
import shutil
import signal
import threading
from typing import Any, Iterable, Sequence

import chess
import chess.engine

from .evalutil import EvalDict, eval_from_cp, eval_from_mate

__all__ = [
    "EngineError",
    "Engine",
    "open_engine",
    "terminal_eval",
    "is_terminal",
    "DEFAULT_OPTIONS",
]

#: Options forced on every engine unless config overrides them. Threads=1 is a
#: determinism requirement, not a performance choice.
DEFAULT_OPTIONS: dict[str, Any] = {"Threads": 1, "Hash": 128}

#: UCI options python-chess manages itself; passing them through configure()
#: raises, so they are dropped from any config-supplied options dict.
_MANAGED_OPTIONS = {"multipv", "ponder", "uci_chess960", "uci_variant", "uci_analysemode"}


class EngineError(RuntimeError):
    """Engine could not be started, or died mid-analysis."""


# --------------------------------------------------------------- process hygiene

_LIVE: "set[Engine]" = set()
_LIVE_LOCK = threading.Lock()
_SIGINT_INSTALLED = False
_PREV_SIGINT: Any = None


def _drain(*_a: Any) -> None:
    with _LIVE_LOCK:
        engines = list(_LIVE)
    for eng in engines:
        try:
            eng.close()
        except Exception:  # noqa: BLE001 — best-effort teardown
            pass


def _on_sigint(signum: int, frame: Any) -> None:  # pragma: no cover - signal path
    _drain()
    if callable(_PREV_SIGINT) and _PREV_SIGINT not in (signal.SIG_DFL, signal.SIG_IGN):
        _PREV_SIGINT(signum, frame)
    raise KeyboardInterrupt


def _install_sigint() -> None:
    global _SIGINT_INSTALLED, _PREV_SIGINT
    if _SIGINT_INSTALLED:
        return
    if threading.current_thread() is not threading.main_thread():
        return
    try:
        _PREV_SIGINT = signal.getsignal(signal.SIGINT)
        signal.signal(signal.SIGINT, _on_sigint)
        _SIGINT_INSTALLED = True
    except (ValueError, OSError):  # pragma: no cover - restricted environments
        pass


atexit.register(_drain)


# ------------------------------------------------------------------- terminal


def is_terminal(board: chess.Board) -> bool:
    """True when the position has no legal continuation to search.

    ``claim_draw=False``: chess.com games end on the board or on the clock, and
    a claimable-but-unclaimed repetition is still a playable position.

    >>> is_terminal(chess.Board())
    False
    >>> is_terminal(chess.Board("rnb1kbnr/pppp1ppp/8/4p3/6Pq/5P2/PPPPP2P/RNBQKBNR w KQkq - 1 3"))
    True
    """
    return board.is_game_over(claim_draw=False)


def terminal_eval(board: chess.Board) -> EvalDict:
    """White-POV eval for a finished position, derived — never searched.

    Checkmate is encoded as ``mate = +1`` (white delivered) / ``-1`` (black
    delivered). The schema has no signed zero, and ``evalutil.winprob`` only
    reads the sign, so ±1 is the symmetric encoding that keeps both sides
    correct; the magnitude is meaningless for an already-delivered mate.
    Every drawn ending is ``cp = 0``.

    >>> terminal_eval(chess.Board("rnb1kbnr/pppp1ppp/8/4p3/6Pq/5P2/PPPPP2P/RNBQKBNR w KQkq - 1 3"))
    {'cp': None, 'mate': -1}
    >>> terminal_eval(chess.Board("7k/5Q2/6K1/8/8/8/8/8 b - - 0 1"))
    {'cp': 0, 'mate': None}
    """
    if board.is_checkmate():
        # side to move is mated -> the other side delivered it
        return eval_from_mate(-1 if board.turn == chess.WHITE else 1)
    return eval_from_cp(0)


# --------------------------------------------------------------------- engine


class Engine:
    """A ``SimpleEngine`` with node-limited, ``ucinewgame``-isolated analysis.

    Use as a context manager::

        with Engine(cfg["engine_path"], cfg["engine_options"]) as eng:
            infos = eng.analyse(board, nodes=25000)
            ev = evalutil.to_white_cp(infos[0]["score"])
    """

    def __init__(
        self,
        path: str | None = None,
        options: dict[str, Any] | None = None,
    ) -> None:
        self.path = _resolve_path(path)
        self.options = {**DEFAULT_OPTIONS, **(options or {})}
        self._engine: chess.engine.SimpleEngine | None = None
        self._engine_id: str = ""
        #: number of analyse() calls made, for progress/telemetry
        self.calls = 0
        self.nodes_spent = 0

    # ------------------------------------------------------------ lifecycle

    def open(self) -> "Engine":
        if self._engine is not None:
            return self
        _install_sigint()
        try:
            eng = chess.engine.SimpleEngine.popen_uci(self.path)
        except Exception as exc:  # noqa: BLE001 — surface a usable message
            raise EngineError(
                f"could not start the engine at {self.path!r}: {exc}\n"
                "  run: python -m chesscoach doctor"
            ) from exc
        self._engine = eng
        with _LIVE_LOCK:
            _LIVE.add(self)
        try:
            eng.configure(self._configurable_options())
        except Exception as exc:  # noqa: BLE001
            self.close()
            raise EngineError(f"engine rejected options {self.options!r}: {exc}") from exc
        self._engine_id = str(eng.id.get("name") or "unknown engine").strip()
        return self

    def _configurable_options(self) -> dict[str, Any]:
        return {
            k: v
            for k, v in self.options.items()
            if k.lower() not in _MANAGED_OPTIONS
        }

    def close(self) -> None:
        eng, self._engine = self._engine, None
        with _LIVE_LOCK:
            _LIVE.discard(self)
        if eng is None:
            return
        try:
            eng.quit()
        except Exception:  # noqa: BLE001 — engine may already be gone
            try:
                eng.close()
            except Exception:  # noqa: BLE001
                pass

    def __enter__(self) -> "Engine":
        return self.open()

    def __exit__(self, exc_type, exc, tb) -> bool:
        self.close()
        return False

    # -------------------------------------------------------------- metadata

    @property
    def engine_id(self) -> str:
        """UCI ``id name``, e.g. ``"Stockfish 18"``. Part of the resume key."""
        if not self._engine_id:
            self.open()
        return self._engine_id

    def limits(self, screen_nodes: int, verify_nodes: int, multipv: int) -> dict[str, Any]:
        """The ``limits`` block stamped into every analysis file."""
        return {
            "screen_nodes": int(screen_nodes),
            "verify_nodes": int(verify_nodes),
            "multipv": int(multipv),
        }

    # -------------------------------------------------------------- analysis

    def analyse(
        self,
        board: chess.Board,
        nodes: int,
        multipv: int = 1,
    ) -> list[chess.engine.InfoDict]:
        """Search *board* for exactly *nodes* nodes; always returns a list.

        A **fresh** ``game=object()`` is passed on every call, which is what
        forces ``ucinewgame`` and makes repeated analysis of the same position
        byte-identical regardless of what was analysed in between.

        Raises :class:`EngineError` on a terminal position — the caller should
        have used :func:`terminal_eval`.
        """
        if self._engine is None:
            self.open()
        assert self._engine is not None
        if is_terminal(board):
            raise EngineError(
                "refusing to analyse a finished position; use terminal_eval()"
            )
        nodes = max(1, int(nodes))
        multipv = max(1, int(multipv))
        try:
            info = self._engine.analyse(
                board,
                chess.engine.Limit(nodes=nodes),
                multipv=multipv,
                game=object(),  # <- the determinism fix; never reuse
            )
        except chess.engine.EngineTerminatedError as exc:
            raise EngineError(f"engine died during analysis: {exc}") from exc
        self.calls += 1
        self.nodes_spent += nodes
        if isinstance(info, dict):  # defensive: older python-chess
            return [info]
        return list(info)

    # ------------------------------------------------------------ convenience

    def eval_of(self, board: chess.Board, nodes: int) -> EvalDict:
        """White-POV eval dict for *board*, handling terminal positions."""
        from . import evalutil

        if is_terminal(board):
            return terminal_eval(board)
        infos = self.analyse(board, nodes)
        return evalutil.to_white_cp(infos[0].get("score"))


def _resolve_path(path: str | None) -> str:
    if path:
        return str(path)
    found = shutil.which("stockfish")
    if not found:
        raise EngineError(
            "no engine_path in data/config.json and 'stockfish' is not on PATH.\n"
            "  run: python -m chesscoach doctor"
        )
    return found


def open_engine(cfg: dict[str, Any]) -> Engine:
    """``Engine`` built from a loaded config dict (already opened)."""
    return Engine(cfg.get("engine_path") or None, cfg.get("engine_options")).open()


# ------------------------------------------------------------------- helpers


def pv_moves(info: chess.engine.InfoDict) -> list[chess.Move]:
    """The principal variation as a move list (empty when absent)."""
    pv: Sequence[chess.Move] | None = info.get("pv")  # type: ignore[assignment]
    return list(pv) if pv else []


def first_pv_move(infos: Iterable[chess.engine.InfoDict]) -> chess.Move | None:
    for info in infos:
        moves = pv_moves(info)
        if moves:
            return moves[0]
    return None


if __name__ == "__main__":  # pragma: no cover
    import doctest

    failures, tests = doctest.testmod()
    print(f"engine doctests: {tests - failures}/{tests} passed")
    raise SystemExit(1 if failures else 0)
