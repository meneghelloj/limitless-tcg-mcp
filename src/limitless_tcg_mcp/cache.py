import asyncio
import hashlib
import json
import os
import sqlite3
import time
from collections.abc import Callable, Mapping
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

DEFAULT_REQUEST_LIMIT = 40
DEFAULT_REQUEST_WINDOW_SECONDS = 300
STALE_RETENTION_SECONDS = 30 * 24 * 60 * 60
SCHEMA_VERSION = 1


class CacheError(RuntimeError):
    """Raised when the persistent API cache cannot be used safely."""


class CacheRequestBudgetExceeded(RuntimeError):
    def __init__(self, retry_after_seconds: float) -> None:
        self.retry_after_seconds = retry_after_seconds
        super().__init__(
            "local request budget exhausted; try again in "
            f"{max(1, int(retry_after_seconds + 0.999))} seconds"
        )


@dataclass(frozen=True)
class CacheEntry:
    payload: list[dict[str, Any]]
    fetched_at: float
    expires_at: float
    is_fresh: bool


class SQLiteCache:
    def __init__(
        self,
        path: str | Path | None = None,
        *,
        request_limit: int = DEFAULT_REQUEST_LIMIT,
        request_window_seconds: int = DEFAULT_REQUEST_WINDOW_SECONDS,
        clock: Callable[[], float] = time.time,
    ) -> None:
        if request_limit < 1:
            raise ValueError("request_limit must be greater than zero")
        if request_window_seconds < 1:
            raise ValueError("request_window_seconds must be greater than zero")

        self.path = (
            Path(path).expanduser() if path is not None else self.default_path()
        )
        self.request_limit = request_limit
        self.request_window_seconds = request_window_seconds
        self._clock = clock
        self._initialized = False
        self._initialization_lock = asyncio.Lock()

    @classmethod
    def from_environment(cls) -> "SQLiteCache":
        configured_path = os.environ.get("LIMITLESS_TCG_MCP_CACHE_PATH") or None
        configured_limit = os.environ.get("LIMITLESS_TCG_REQUEST_LIMIT")
        configured_window = os.environ.get(
            "LIMITLESS_TCG_REQUEST_WINDOW_SECONDS"
        )
        try:
            request_limit = (
                int(configured_limit)
                if configured_limit is not None
                else DEFAULT_REQUEST_LIMIT
            )
            request_window = (
                int(configured_window)
                if configured_window is not None
                else DEFAULT_REQUEST_WINDOW_SECONDS
            )
        except ValueError as exc:
            raise ValueError(
                "Limitless API request budget environment variables must be integers"
            ) from exc

        return cls(
            configured_path,
            request_limit=request_limit,
            request_window_seconds=request_window,
        )

    @staticmethod
    def default_path() -> Path:
        if os.name == "nt":
            base_directory = Path(
                os.environ.get(
                    "LOCALAPPDATA", str(Path.home() / "AppData" / "Local")
                )
            )
        else:
            base_directory = Path(
                os.environ.get("XDG_CACHE_HOME", str(Path.home() / ".cache"))
            )
        return base_directory / "limitless-tcg-mcp" / "cache.sqlite3"

    @staticmethod
    def make_key(
        endpoint: str, params: Mapping[str, str | int] | None = None
    ) -> str:
        identity = {
            "endpoint": endpoint,
            "params": sorted(
                (str(name), str(value))
                for name, value in (params or {}).items()
            ),
        }
        encoded = json.dumps(
            identity, ensure_ascii=False, separators=(",", ":"), sort_keys=True
        )
        return hashlib.sha256(encoded.encode("utf-8")).hexdigest()

    async def get(
        self, cache_key: str, *, include_expired: bool = False
    ) -> CacheEntry | None:
        await self._ensure_initialized()
        return await asyncio.to_thread(
            self._get, cache_key, include_expired
        )

    async def put(
        self,
        cache_key: str,
        endpoint: str,
        payload: list[dict[str, Any]],
        *,
        ttl_seconds: int,
    ) -> None:
        if ttl_seconds < 0:
            raise ValueError("ttl_seconds must not be negative")
        await self._ensure_initialized()
        await asyncio.to_thread(
            self._put, cache_key, endpoint, payload, ttl_seconds
        )

    async def index_tournaments(
        self, tournaments: list[dict[str, Any]]
    ) -> None:
        await self._ensure_initialized()
        await asyncio.to_thread(self._index_tournaments, tournaments)

    async def get_tournament_start(self, tournament_id: str) -> float | None:
        await self._ensure_initialized()
        return await asyncio.to_thread(self._get_tournament_start, tournament_id)

    async def acquire_request_slot(self) -> None:
        await self._ensure_initialized()
        await asyncio.to_thread(self._acquire_request_slot)

    async def defer_requests(self, seconds: float) -> None:
        if seconds <= 0:
            return
        await self._ensure_initialized()
        await asyncio.to_thread(self._defer_requests, seconds)

    async def get_status(self) -> dict[str, Any]:
        await self._ensure_initialized()
        return await asyncio.to_thread(self._get_status)

    async def _ensure_initialized(self) -> None:
        if self._initialized:
            return
        async with self._initialization_lock:
            if not self._initialized:
                await asyncio.to_thread(self._initialize)
                self._initialized = True

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(
            self.path,
            timeout=5.0,
            isolation_level=None,
        )
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout = 5000")
        return connection

    def _initialize(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as connection:
            connection.execute("PRAGMA journal_mode = WAL")
            connection.execute("BEGIN IMMEDIATE")
            try:
                version = connection.execute("PRAGMA user_version").fetchone()[0]
                if version > SCHEMA_VERSION:
                    raise CacheError(
                        f"cache schema {version} is newer than supported schema "
                        f"{SCHEMA_VERSION}"
                    )
                if version < 1:
                    connection.execute(
                        """
                        CREATE TABLE cache_entries (
                            cache_key TEXT PRIMARY KEY,
                            endpoint TEXT NOT NULL,
                            payload_json TEXT NOT NULL,
                            fetched_at REAL NOT NULL,
                            expires_at REAL NOT NULL
                        )
                        """
                    )
                    connection.execute(
                        """
                        CREATE INDEX cache_entries_expiry
                        ON cache_entries(expires_at)
                        """
                    )
                    connection.execute(
                        """
                        CREATE TABLE request_events (
                            requested_at REAL NOT NULL
                        )
                        """
                    )
                    connection.execute(
                        """
                        CREATE INDEX request_events_time
                        ON request_events(requested_at)
                        """
                    )
                    connection.execute(
                        """
                        CREATE TABLE cache_state (
                            name TEXT PRIMARY KEY,
                            value REAL NOT NULL
                        )
                        """
                    )
                    connection.execute(
                        """
                        INSERT INTO cache_state(name, value)
                        VALUES ('blocked_until', 0)
                        """
                    )
                    connection.execute(
                        """
                        CREATE TABLE tournament_index (
                            tournament_id TEXT PRIMARY KEY,
                            scheduled_at REAL NOT NULL
                        )
                        """
                    )
                    connection.execute("PRAGMA user_version = 1")
                connection.commit()
            except Exception:
                connection.rollback()
                raise

    def _get(self, cache_key: str, include_expired: bool) -> CacheEntry | None:
        now = self._clock()
        with closing(self._connect()) as connection:
            row = connection.execute(
                """
                SELECT payload_json, fetched_at, expires_at
                FROM cache_entries
                WHERE cache_key = ?
                """,
                (cache_key,),
            ).fetchone()
        if row is None:
            return None

        is_fresh = row["expires_at"] > now
        if not is_fresh and not include_expired:
            return None
        try:
            payload = json.loads(row["payload_json"])
        except json.JSONDecodeError as exc:
            raise CacheError("cached API response contains invalid JSON") from exc
        if not isinstance(payload, list) or not all(
            isinstance(item, dict) for item in payload
        ):
            raise CacheError("cached API response has an invalid shape")

        return CacheEntry(
            payload=payload,
            fetched_at=row["fetched_at"],
            expires_at=row["expires_at"],
            is_fresh=is_fresh,
        )

    def _put(
        self,
        cache_key: str,
        endpoint: str,
        payload: list[dict[str, Any]],
        ttl_seconds: int,
    ) -> None:
        try:
            payload_json = json.dumps(
                payload, ensure_ascii=False, separators=(",", ":")
            )
        except (TypeError, ValueError) as exc:
            raise CacheError("API response could not be serialized for caching") from exc

        now = self._clock()
        with closing(self._connect()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                connection.execute(
                    """
                    INSERT INTO cache_entries(
                        cache_key, endpoint, payload_json, fetched_at, expires_at
                    )
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(cache_key) DO UPDATE SET
                        endpoint = excluded.endpoint,
                        payload_json = excluded.payload_json,
                        fetched_at = excluded.fetched_at,
                        expires_at = excluded.expires_at
                    """,
                    (
                        cache_key,
                        endpoint,
                        payload_json,
                        now,
                        now + ttl_seconds,
                    ),
                )
                if endpoint == "/tournaments":
                    self._write_tournament_index(
                        connection,
                        self._tournament_rows(payload),
                        now,
                    )
                connection.execute(
                    "DELETE FROM cache_entries WHERE expires_at < ?",
                    (now - STALE_RETENTION_SECONDS,),
                )
                connection.commit()
            except Exception:
                connection.rollback()
                raise

    def _index_tournaments(self, tournaments: list[dict[str, Any]]) -> None:
        now = self._clock()
        with closing(self._connect()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                self._write_tournament_index(
                    connection,
                    self._tournament_rows(tournaments),
                    now,
                )
                connection.commit()
            except Exception:
                connection.rollback()
                raise

    @staticmethod
    def _tournament_rows(
        tournaments: list[dict[str, Any]],
    ) -> list[tuple[str, float]]:
        indexed: list[tuple[str, float]] = []
        for tournament in tournaments:
            tournament_id = tournament.get("id")
            date_value = tournament.get("date")
            if not isinstance(tournament_id, str) or not tournament_id:
                continue
            if not isinstance(date_value, str):
                continue
            try:
                parsed_date = datetime.fromisoformat(
                    date_value.replace("Z", "+00:00")
                )
            except ValueError:
                continue
            if parsed_date.tzinfo is None:
                parsed_date = parsed_date.replace(tzinfo=timezone.utc)
            indexed.append(
                (
                    tournament_id,
                    parsed_date.astimezone(timezone.utc).timestamp(),
                )
            )
        return indexed

    @staticmethod
    def _write_tournament_index(
        connection: sqlite3.Connection,
        indexed: list[tuple[str, float]],
        now: float,
    ) -> None:
        connection.executemany(
            """
            INSERT INTO tournament_index(tournament_id, scheduled_at)
            VALUES (?, ?)
            ON CONFLICT(tournament_id) DO UPDATE SET
                scheduled_at = excluded.scheduled_at
            """,
            indexed,
        )
        connection.execute(
            "DELETE FROM tournament_index WHERE scheduled_at < ?",
            (now - 365 * 24 * 60 * 60,),
        )

    def _get_tournament_start(self, tournament_id: str) -> float | None:
        with closing(self._connect()) as connection:
            row = connection.execute(
                """
                SELECT scheduled_at
                FROM tournament_index
                WHERE tournament_id = ?
                """,
                (tournament_id,),
            ).fetchone()
        return None if row is None else float(row["scheduled_at"])

    def _acquire_request_slot(self) -> None:
        now = self._clock()
        cutoff = now - self.request_window_seconds
        retry_after = 0.0
        with closing(self._connect()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                state = connection.execute(
                    "SELECT value FROM cache_state WHERE name = 'blocked_until'"
                ).fetchone()
                blocked_until = float(state["value"]) if state else 0.0
                if blocked_until > now:
                    retry_after = blocked_until - now
                else:
                    connection.execute(
                        "DELETE FROM request_events WHERE requested_at <= ?",
                        (cutoff,),
                    )
                    row = connection.execute(
                        """
                        SELECT COUNT(*) AS request_count, MIN(requested_at) AS oldest
                        FROM request_events
                        WHERE requested_at <= ?
                        """,
                        (now,),
                    ).fetchone()
                    if row["request_count"] >= self.request_limit:
                        retry_after = (
                            float(row["oldest"])
                            + self.request_window_seconds
                            - now
                        )
                    else:
                        connection.execute(
                            "INSERT INTO request_events(requested_at) VALUES (?)",
                            (now,),
                        )
                connection.commit()
            except Exception:
                connection.rollback()
                raise

        if retry_after > 0:
            raise CacheRequestBudgetExceeded(retry_after)

    def _defer_requests(self, seconds: float) -> None:
        blocked_until = self._clock() + seconds
        with closing(self._connect()) as connection:
            connection.execute(
                """
                INSERT INTO cache_state(name, value)
                VALUES ('blocked_until', ?)
                ON CONFLICT(name) DO UPDATE SET
                    value = MAX(value, excluded.value)
                """,
                (blocked_until,),
            )

    def _get_status(self) -> dict[str, Any]:
        now = self._clock()
        cutoff = now - self.request_window_seconds
        with closing(self._connect()) as connection:
            entries = connection.execute(
                """
                SELECT
                    COUNT(*) AS total,
                    SUM(CASE WHEN expires_at > ? THEN 1 ELSE 0 END) AS fresh
                FROM cache_entries
                """,
                (now,),
            ).fetchone()
            request_usage = connection.execute(
                """
                SELECT COUNT(*) AS total, MIN(requested_at) AS oldest
                FROM request_events
                WHERE requested_at > ? AND requested_at <= ?
                """,
                (cutoff, now),
            ).fetchone()
            state = connection.execute(
                "SELECT value FROM cache_state WHERE name = 'blocked_until'"
            ).fetchone()

        total = int(entries["total"])
        fresh = int(entries["fresh"] or 0)
        blocked_until = float(state["value"]) if state else 0.0
        request_count = int(request_usage["total"])
        remaining = max(0, self.request_limit - request_count)
        request_retry_after = 0.0
        if remaining == 0 and request_usage["oldest"] is not None:
            request_retry_after = max(
                0.0,
                float(request_usage["oldest"])
                + self.request_window_seconds
                - now,
            )
        if blocked_until > now:
            remaining = 0
        return {
            "enabled": True,
            "cached_resources": total,
            "fresh_resources": fresh,
            "stale_resources": total - fresh,
            "requests_in_window": request_count,
            "requests_remaining": remaining,
            "request_limit": self.request_limit,
            "window_seconds": self.request_window_seconds,
            "retry_after_seconds": max(
                request_retry_after, blocked_until - now
            ),
        }
