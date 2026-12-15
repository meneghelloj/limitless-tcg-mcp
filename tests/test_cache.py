from pathlib import Path

import pytest

from limitless_tcg_mcp.cache import CacheRequestBudgetExceeded, SQLiteCache


@pytest.mark.asyncio
async def test_cache_persists_responses_and_reports_freshness(
    tmp_path: Path,
) -> None:
    now = [1_000.0]
    path = tmp_path / "cache.sqlite3"
    cache = SQLiteCache(path, clock=lambda: now[0])
    key = cache.make_key("/tournaments", {"game": "PTCG", "page": 1})
    payload = [{"id": "tournament-1", "name": "Weekly"}]

    await cache.put(key, "/tournaments", payload, ttl_seconds=60)

    reopened_cache = SQLiteCache(path, clock=lambda: now[0])
    entry = await reopened_cache.get(key)
    assert entry is not None
    assert entry.payload == payload
    assert entry.fetched_at == 1_000.0
    assert entry.expires_at == 1_060.0
    assert entry.is_fresh

    now[0] = 1_061.0
    assert await reopened_cache.get(key) is None
    expired_entry = await reopened_cache.get(key, include_expired=True)
    assert expired_entry is not None
    assert expired_entry.payload == payload
    assert not expired_entry.is_fresh


@pytest.mark.asyncio
async def test_cache_request_budget_is_shared_across_instances(
    tmp_path: Path,
) -> None:
    now = [1_000.0]
    path = tmp_path / "cache.sqlite3"
    first = SQLiteCache(
        path,
        request_limit=1,
        request_window_seconds=300,
        clock=lambda: now[0],
    )
    second = SQLiteCache(
        path,
        request_limit=1,
        request_window_seconds=300,
        clock=lambda: now[0],
    )

    await first.acquire_request_slot()
    with pytest.raises(CacheRequestBudgetExceeded, match="request budget") as error:
        await second.acquire_request_slot()

    assert error.value.retry_after_seconds == 300
    status = await second.get_status()
    assert status["requests_in_window"] == 1
    assert status["requests_remaining"] == 0
    assert status["retry_after_seconds"] == 300


@pytest.mark.asyncio
async def test_cache_indexes_tournament_start_dates(tmp_path: Path) -> None:
    now = [1_000.0]
    cache = SQLiteCache(tmp_path / "cache.sqlite3", clock=lambda: now[0])

    await cache.index_tournaments(
        [
            {"id": "known", "date": "1970-01-01T00:16:40Z"},
            {"id": "invalid", "date": "not-a-date"},
            {"name": "missing ID", "date": "1970-01-01T00:16:40Z"},
        ]
    )

    assert await cache.get_tournament_start("known") == 1_000.0
    assert await cache.get_tournament_start("invalid") is None
