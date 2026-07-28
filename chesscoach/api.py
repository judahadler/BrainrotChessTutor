"""chess.com public API client.

Read-only, unauthenticated, and polite: a descriptive User-Agent (chess.com
returns 403 to generic clients), per-month ETag caching in ``data/raw/etags.json``
as required by docs/SCHEMAS.md, exponential backoff on 429/5xx, and a hard
timeout on every request.

Typical use::

    api = ChessComAPI()
    username, display = api.normalize_username("HiKaRu")
    for month in api.list_archive_months(username):
        payload, status = api.fetch_month(username, month, etags)
"""

from __future__ import annotations

import re
import time
from typing import Any, Iterable

import requests

from . import __user_agent__
from .jsonio import read_json, write_json_atomic
from .paths import ETAGS_PATH

API_ROOT = "https://api.chess.com/pub"

DEFAULT_TIMEOUT = 30.0
DEFAULT_MAX_RETRIES = 5
DEFAULT_BACKOFF = 2.0

#: ``https://api.chess.com/pub/player/foo/games/2024/01`` -> ``2024-01``
_ARCHIVE_RE = re.compile(r"/games/(\d{4})/(\d{2})/?$")


class ApiError(RuntimeError):
    """Any non-recoverable problem talking to chess.com."""


class UserNotFound(ApiError):
    def __init__(self, username: str):
        super().__init__(
            f"chess.com has no player named {username!r}.\n"
            "  check the spelling (the username, not the display name)."
        )
        self.username = username


def month_key_from_archive_url(url: str) -> str | None:
    """``.../games/2024/01`` -> ``"2024-01"``.

    >>> month_key_from_archive_url("https://api.chess.com/pub/player/x/games/2024/01")
    '2024-01'
    >>> month_key_from_archive_url("https://example.com/nope") is None
    True
    """
    m = _ARCHIVE_RE.search(url)
    return f"{m.group(1)}-{m.group(2)}" if m else None


class ChessComAPI:
    """Thin, retrying wrapper over the chess.com public endpoints."""

    def __init__(
        self,
        *,
        timeout: float = DEFAULT_TIMEOUT,
        max_retries: int = DEFAULT_MAX_RETRIES,
        backoff: float = DEFAULT_BACKOFF,
        session: requests.Session | None = None,
        user_agent: str = __user_agent__,
    ) -> None:
        self.timeout = timeout
        self.max_retries = max_retries
        self.backoff = backoff
        self.session = session or requests.Session()
        self.session.headers.update(
            {"User-Agent": user_agent, "Accept": "application/json"}
        )

    # ------------------------------------------------------------- transport

    def _get(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        allow_404: bool = False,
    ) -> requests.Response:
        """GET with backoff on 429/5xx/connection errors."""
        last_exc: Exception | None = None
        for attempt in range(self.max_retries):
            try:
                resp = self.session.get(url, headers=headers, timeout=self.timeout)
            except requests.RequestException as exc:  # network flake
                last_exc = exc
                self._sleep(attempt, None)
                continue

            if resp.status_code in (200, 304):
                return resp
            if resp.status_code == 404:
                if allow_404:
                    return resp
                raise ApiError(f"404 Not Found: {url}")
            if resp.status_code == 429 or resp.status_code >= 500:
                self._sleep(attempt, resp.headers.get("Retry-After"))
                last_exc = ApiError(f"{resp.status_code} from {url}")
                continue
            raise ApiError(f"HTTP {resp.status_code} from {url}: {resp.text[:200]}")

        raise ApiError(
            f"giving up on {url} after {self.max_retries} attempts "
            f"({last_exc})"
        )

    def _sleep(self, attempt: int, retry_after: str | None) -> None:
        if retry_after:
            try:
                time.sleep(min(60.0, float(retry_after)))
                return
            except ValueError:
                pass
        time.sleep(min(30.0, self.backoff ** attempt))

    # -------------------------------------------------------------- endpoints

    def normalize_username(self, username: str) -> tuple[str, str]:
        """Resolve a username case-insensitively via the player endpoint.

        Returns ``(canonical_lowercase, display_name)``. chess.com's ``username``
        field is already lowercase-canonical; ``name`` is the optional real-name
        field, so the display form comes from the profile ``url`` slug when it
        differs in case.

        Raises :class:`UserNotFound` if the account doesn't exist.
        """
        slug = username.strip().lstrip("@").casefold()
        if not slug:
            raise ApiError("empty username")
        resp = self._get(f"{API_ROOT}/player/{slug}", allow_404=True)
        if resp.status_code == 404:
            raise UserNotFound(username)
        data = resp.json()
        canonical = str(data.get("username") or slug).casefold()
        display = _display_from_profile(data, canonical)
        return canonical, display

    def get_player(self, username: str) -> dict[str, Any]:
        return self._get(f"{API_ROOT}/player/{username.casefold()}").json()

    def get_stats(self, username: str) -> dict[str, Any]:
        """``/pub/player/{u}/stats`` — used by ``init`` to pick a rating band."""
        return self._get(f"{API_ROOT}/player/{username.casefold()}/stats").json()

    def list_archives(self, username: str) -> list[str]:
        """Monthly archive URLs, oldest first."""
        data = self._get(f"{API_ROOT}/player/{username.casefold()}/games/archives").json()
        return list(data.get("archives") or [])

    def list_archive_months(self, username: str) -> list[tuple[str, str]]:
        """``[(month_key, url), ...]`` oldest first, month_key = ``YYYY-MM``."""
        out: list[tuple[str, str]] = []
        for url in self.list_archives(username):
            key = month_key_from_archive_url(url)
            if key:
                out.append((key, url))
        out.sort()
        return out

    def fetch_month(
        self,
        username: str,
        month: str,
        etags: dict[str, str] | None = None,
        *,
        url: str | None = None,
        force: bool = False,
    ) -> tuple[dict[str, Any] | None, str]:
        """Fetch one monthly archive with ETag revalidation.

        Returns ``(payload_or_None, status)`` where status is ``"fetched"`` or
        ``"unchanged"``. On ``"unchanged"`` the payload is ``None`` and the
        caller should keep its cached ``data/raw/{month}.json``.

        *etags* is mutated in place with the new ETag when one is returned.
        """
        if url is None:
            year, mon = month.split("-")
            url = f"{API_ROOT}/player/{username.casefold()}/games/{year}/{mon}"

        headers: dict[str, str] = {}
        prior = (etags or {}).get(month)
        if prior and not force:
            headers["If-None-Match"] = prior

        resp = self._get(url, headers=headers or None)
        if resp.status_code == 304:
            return None, "unchanged"

        payload = resp.json()
        new_etag = resp.headers.get("ETag")
        if etags is not None and new_etag:
            etags[month] = new_etag
        return payload, "fetched"


# ------------------------------------------------------------------ etag store


def load_etags(path=ETAGS_PATH) -> dict[str, str]:
    """Read ``data/raw/etags.json`` (``{"YYYY-MM": "\\"abc...\\""}``)."""
    data = read_json(path, default={})
    return data if isinstance(data, dict) else {}


def save_etags(etags: dict[str, str], path=ETAGS_PATH) -> None:
    write_json_atomic(path, etags)


def _display_from_profile(data: dict[str, Any], canonical: str) -> str:
    """Prefer the cased slug from the profile URL, fall back to the raw field."""
    url = str(data.get("url") or "")
    if "/member/" in url:
        slug = url.rsplit("/member/", 1)[-1].strip("/")
        if slug and slug.casefold() == canonical:
            return slug
    raw = str(data.get("username") or canonical)
    return raw or canonical


def iter_games(payload: dict[str, Any] | None) -> Iterable[dict[str, Any]]:
    """Yield the ``games`` list of a monthly archive payload, tolerating junk."""
    if not payload:
        return []
    games = payload.get("games")
    return games if isinstance(games, list) else []
