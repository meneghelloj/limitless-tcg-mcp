from datetime import datetime, timedelta, timezone

import httpx
import pytest

from limitless_tcg_mcp.api import LimitlessApiClient
from limitless_tcg_mcp.cache import SQLiteCache


def isoformat_utc(value: datetime) -> str:
    return value.isoformat().replace("+00:00", "Z")


@pytest.mark.asyncio
async def test_warm_tournament_cache_processes_past_week_and_preserves_ttls(
    tmp_path,
) -> None:
    now = datetime.now(timezone.utc)
    tournaments = [
        {"id": "recent", "date": isoformat_utc(now - timedelta(hours=2))},
        {"id": "historical", "date": isoformat_utc(now - timedelta(days=6))},
        {"id": "outside", "date": isoformat_utc(now - timedelta(days=8))},
    ]
    requests: list[httpx.Request] = []

    def handle_request(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/api/tournaments":
            return httpx.Response(200, json=tournaments)
        if request.url.path.endswith("/recent/standings"):
            return httpx.Response(200, json=[{"player": "recent-player"}])
        return httpx.Response(200, json=[])

    cache = SQLiteCache(tmp_path / "warm-cache.sqlite3")
    client = LimitlessApiClient(
        transport=httpx.MockTransport(handle_request),
        cache=cache,
    )

    result = await client.warm_tournament_cache()

    assert result["game"] == "PTCG"
    assert result["lookback_days"] == 7
    assert result["tournaments_considered"] == 2
    assert result["tournaments_processed"] == 2
    assert result["tournaments_with_standings"] == 1
    assert result["tournaments_with_empty_standings"] == 1
    assert len(requests) == 3
    assert all(request.url.params.get("game") == "PTCG" for request in requests[:1])

    recent_key = cache.make_key("/tournaments/recent/standings")
    historical_key = cache.make_key("/tournaments/historical/standings")
    recent_entry = await cache.get(recent_key, include_expired=True)
    historical_entry = await cache.get(historical_key, include_expired=True)
    assert recent_entry is not None
    assert historical_entry is not None
    assert recent_entry.expires_at - recent_entry.fetched_at == 5 * 60
    assert (
        historical_entry.expires_at - historical_entry.fetched_at
        == 7 * 24 * 60 * 60
    )


@pytest.mark.asyncio
async def test_warm_tournament_cache_waits_for_request_budget(
    tmp_path,
    monkeypatch,
) -> None:
    now = datetime.now(timezone.utc)
    clock = [now.timestamp()]
    sleep_calls: list[float] = []

    async def advance_clock(seconds: float) -> None:
        sleep_calls.append(seconds)
        clock[0] += seconds

    monkeypatch.setattr("limitless_tcg_mcp.api.asyncio.sleep", advance_clock)

    def handle_request(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/tournaments":
            return httpx.Response(
                200,
                json=[
                    {
                        "id": "historical",
                        "date": isoformat_utc(now - timedelta(days=2)),
                    }
                ],
            )
        return httpx.Response(200, json=[])

    cache = SQLiteCache(
        tmp_path / "budget-cache.sqlite3",
        request_limit=1,
        request_window_seconds=300,
        clock=lambda: clock[0],
    )
    client = LimitlessApiClient(
        transport=httpx.MockTransport(handle_request),
        cache=cache,
    )

    result = await client.warm_tournament_cache(lookback_days=7)

    assert result["tournaments_processed"] == 1
    assert len(sleep_calls) == 1
    assert sleep_calls[0] == pytest.approx(300)
