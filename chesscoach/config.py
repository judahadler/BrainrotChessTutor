"""``data/config.json`` — load, save, defaults.

The default dict below is verbatim from docs/SCHEMAS.md and is the single source
of truth for pipeline knobs. Unknown keys in an existing config are preserved.
"""

from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path
from typing import Any

from . import paths
from .jsonio import read_json, write_json_atomic

MISSING_CONFIG_HINT = (
    "data/config.json not found.\n"
    "  run: python -m chesscoach init --user NAME"
)


class ConfigError(RuntimeError):
    """Raised when the config is missing or unusable."""


#: Exact defaults from docs/SCHEMAS.md.
DEFAULTS: dict[str, Any] = {
    "username": "",
    "display_username": "",
    "time_controls": ["60", "60+1"],
    "engine_path": "",
    "engine_options": {"Threads": 1, "Hash": 128},
    "screen_nodes": 25000,
    "verify_nodes": 250000,
    "drill_nodes": 1500000,
    "multipv_verify": 3,
    "multipv_drill": 5,
    "candidate_wp_drop": 0.10,
    "game_limit": 500,
    "rating_band": 1200,
    "thresholds": {"inaccuracy": 0.10, "mistake": 0.18, "blunder": 0.28},
}


def default_config() -> dict[str, Any]:
    """A fresh copy of the schema defaults."""
    return copy.deepcopy(DEFAULTS)


def config_path() -> Path:
    return paths.CONFIG_PATH


def exists() -> bool:
    return paths.CONFIG_PATH.exists()


def load(path: str | Path | None = None, *, required: bool = True) -> dict[str, Any]:
    """Load ``data/config.json``, filling in any missing keys from DEFAULTS.

    Raises :class:`ConfigError` with an actionable hint when it is missing and
    *required* is true; returns the plain defaults otherwise.
    """
    p = Path(path) if path else paths.CONFIG_PATH
    if not p.exists():
        if required:
            raise ConfigError(MISSING_CONFIG_HINT)
        return default_config()
    try:
        raw = read_json(p, default=None)
    except json.JSONDecodeError as exc:
        raise ConfigError(
            f"{paths.rel(p)} is not valid JSON ({exc}).\n"
            "  fix it by hand, or delete it and re-run: "
            "python -m chesscoach init --user NAME"
        ) from exc
    if not isinstance(raw, dict):
        raise ConfigError(f"{paths.rel(p)} must contain a JSON object.")

    cfg = default_config()
    # nested dicts merge key-wise so a partial override keeps sibling defaults
    for key, value in raw.items():
        if isinstance(value, dict) and isinstance(cfg.get(key), dict):
            cfg[key] = {**cfg[key], **value}
        else:
            cfg[key] = value
    if required and not cfg.get("username"):
        raise ConfigError(
            "config.json has no username.\n"
            "  run: python -m chesscoach init --user NAME"
        )
    return cfg


def save(cfg: dict[str, Any], path: str | Path | None = None) -> Path:
    """Write config atomically; returns the path written."""
    p = Path(path) if path else paths.CONFIG_PATH
    return write_json_atomic(p, cfg)


def fingerprint(engine_id: str, limits: dict[str, Any], options: dict[str, Any]) -> str:
    """``sha256:...`` resume key for analysis records (docs/SCHEMAS.md).

    Deterministic across runs: keys are sorted, floats/ints preserved.

    >>> fingerprint("SF 18", {"screen_nodes": 1}, {"Threads": 1})[:7]
    'sha256:'
    """
    blob = json.dumps(
        {"engine_id": engine_id, "limits": limits, "options": options},
        sort_keys=True,
        separators=(",", ":"),
    )
    return "sha256:" + hashlib.sha256(blob.encode("utf-8")).hexdigest()
