import asyncio
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
import pytest

from limitless_tcg_mcp.api import LimitlessApiClient, LimitlessAPIError
from limitless_tcg_mcp.cache import SQLiteCache


def isoformat_utc(value: datetime) -> str:
    return value.isoformat().replace("+00:00", "Z")


@pytest.mark.asyncio
async def test_api_client_reuses_cached_tournament_page_across_instances(
    tmp_path,
) -> None:
    cache_path = tmp_path / "api-cache.sqlite3"
    first_requests: list[httpx.Request] = []
    second_requests: list[httpx.Request] = []
    tournaments = [{"id": "tournament-1", "date": "2026-12-14T19:00:00Z"}]

    def first_handler(request: httpx.Request) -> httpx.Response:
        first_requests.append(request)
        return httpx.Response(200, json=tournaments)

    def second_handler(request: httpx.Request) -> httpx.Response:
        second_requests.append(request)
        return httpx.Response(503)

    first_client = LimitlessApiClient(
        transport=httpx.MockTransport(first_handler),
        cache=SQLiteCache(cache_path),
    )
    second_cache = SQLiteCache(cache_path)
    second_client = LimitlessApiClient(
        transport=httpx.MockTransport(second_handler),
        cache=second_cache,
    )

    assert await first_client.get_tournaments(game="PTCG", page=2) == tournaments
    assert await second_client.get_tournaments(game="PTCG", page=2) == tournaments
    assert await second_cache.get_tournament_start("tournament-1") == (
        datetime.fromisoformat("2026-12-14T19:00:00+00:00").timestamp()
    )
    assert len(first_requests) == 1
    assert second_requests == []


@pytest.mark.asyncio
async def test_expired_cache_is_preserved_when_refresh_fails(tmp_path) -> None:
    now = [1_000.0]
    path = tmp_path / "api-cache.sqlite3"
    cache = SQLiteCache(path, clock=lambda: now[0])
    client_requests: list[httpx.Request] = []
    payload = [{"id": "tournament-1"}]

    def first_handler(request: httpx.Request) -> httpx.Response:
        client_requests.append(request)
        return httpx.Response(200, json=payload)

    client = LimitlessApiClient(
        transport=httpx.MockTransport(first_handler), cache=cache
    )
    assert await client.get_tournaments() == payload
    now[0] += 301

    def failed_refresh(request: httpx.Request) -> httpx.Response:
        client_requests.append(request)
        return httpx.Response(503)

    refreshing_client = LimitlessApiClient(
        transport=httpx.MockTransport(failed_refresh), cache=cache
    )
    with pytest.raises(LimitlessAPIError, match="HTTP 503"):
        await refreshing_client.get_tournaments()

    key = cache.make_key(
        "/tournaments",
        {"limit": 50, "page": 1},
    )
    entry = await cache.get(key, include_expired=True)
    assert entry is not None
    assert entry.payload == payload
    assert not entry.is_fresh
    assert len(client_requests) == 2


@pytest.mark.asyncio
async def test_api_client_stops_at_persisted_request_budget(tmp_path) -> None:
    requests: list[httpx.Request] = []
    cache_path = tmp_path / "api-cache.sqlite3"

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json=[])

    client = LimitlessApiClient(
        transport=httpx.MockTransport(handler),
        cache=SQLiteCache(cache_path, request_limit=1),
    )
    await client.get_tournaments(page=1)

    with pytest.raises(LimitlessAPIError, match="local request budget"):
        await client.get_tournaments(page=2)

    assert len(requests) == 1


@pytest.mark.asyncio
async def test_cached_standings_are_reused_by_repeated_aggregation(
    tmp_path,
) -> None:
    now = datetime.now(timezone.utc)
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/api/tournaments":
            return httpx.Response(
                200,
                json=[
                    {
                        "id": "recent-tournament",
                        "date": isoformat_utc(now - timedelta(hours=1)),
                    }
                ],
            )
        return httpx.Response(
            200,
            json=[
                {"player": "p1", "deck": {"id": "alpha", "name": "Alpha"}}
            ],
        )

    client = LimitlessApiClient(
        transport=httpx.MockTransport(handler),
        cache=SQLiteCache(tmp_path / "aggregate-cache.sqlite3"),
    )

    first = await client.get_most_popular_decks(game="PTCG")
    second = await client.get_most_popular_decks(game="PTCG")

    assert first["rankings"] == second["rankings"]
    assert [request.url.path for request in requests] == [
        "/api/tournaments",
        "/api/tournaments/recent-tournament/standings",
    ]


@pytest.mark.asyncio
async def test_standings_ttl_switches_after_24_hours(tmp_path) -> None:
    now = datetime.now(timezone.utc)
    cache = SQLiteCache(tmp_path / "standings-ttl-cache.sqlite3")
    await cache.index_tournaments(
        [
            {
                "id": "recent-tournament",
                "date": isoformat_utc(now - timedelta(hours=23)),
            },
            {
                "id": "historical-tournament",
                "date": isoformat_utc(now - timedelta(hours=25)),
            },
        ]
    )

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=[])

    client = LimitlessApiClient(
        transport=httpx.MockTransport(handler),
        cache=cache,
    )
    await client.get_tournament_standings("recent-tournament")
    await client.get_tournament_standings("historical-tournament")

    recent_key = cache.make_key(
        "/tournaments/recent-tournament/standings"
    )
    historical_key = cache.make_key(
        "/tournaments/historical-tournament/standings"
    )
    recent_entry = await cache.get(recent_key)
    historical_entry = await cache.get(historical_key)
    assert recent_entry is not None
    assert historical_entry is not None
    assert recent_entry.expires_at - recent_entry.fetched_at == pytest.approx(
        5 * 60
    )
    assert historical_entry.expires_at - historical_entry.fetched_at == pytest.approx(
        7 * 24 * 60 * 60
    )


@pytest.mark.asyncio
async def test_concurrent_identical_misses_only_fetch_once(tmp_path) -> None:
    requests: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        await asyncio.sleep(0.01)
        return httpx.Response(200, json=[{"id": "tournament-1"}])

    client = LimitlessApiClient(
        transport=httpx.MockTransport(handler),
        cache=SQLiteCache(tmp_path / "single-flight-cache.sqlite3"),
    )

    first, second = await asyncio.gather(
        client.get_tournaments(game="PTCG"),
        client.get_tournaments(game="PTCG"),
    )

    assert first == second == [{"id": "tournament-1"}]
    assert len(requests) == 1


@pytest.mark.asyncio
async def test_rate_limit_retry_header_blocks_requests_across_cache_instances(
    tmp_path,
) -> None:
    now = [1_000.0]
    path = tmp_path / "deferred-cache.sqlite3"
    cache = SQLiteCache(path, clock=lambda: now[0])
    requests: list[httpx.Request] = []

    def rate_limited(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if len(requests) == 1:
            return httpx.Response(
                429,
                headers={"Retry-After": "60", "Content-Type": "text/plain"},
            )
        return httpx.Response(200, json=[])

    client = LimitlessApiClient(
        transport=httpx.MockTransport(rate_limited), cache=cache
    )
    with pytest.raises(LimitlessAPIError, match="HTTP 429"):
        await client.get_tournaments(page=1)

    retrying_client = LimitlessApiClient(
        transport=httpx.MockTransport(rate_limited),
        cache=SQLiteCache(path, clock=lambda: now[0]),
    )
    with pytest.raises(LimitlessAPIError, match="local request budget"):
        await retrying_client.get_tournaments(page=2)

    assert len(requests) == 1
    now[0] += 61
    await retrying_client.get_tournaments(page=2)
    assert len(requests) == 2


@pytest.mark.asyncio
async def test_get_tournament_standings_returns_api_response() -> None:
    standings: list[dict[str, Any]] = [
        {"player": "player-1", "placing": 1, "record": {"wins": 5}}
    ]
    requests: list[httpx.Request] = []

    def handle_request(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json=standings)

    client = LimitlessApiClient(transport=httpx.MockTransport(handle_request))

    result = await client.get_tournament_standings("tournament-1")

    assert result == standings
    assert len(requests) == 1
    assert requests[0].url.path == "/api/tournaments/tournament-1/standings"


@pytest.mark.asyncio
async def test_get_tournament_decklists_extracts_available_deck_fields() -> None:
    standings: list[dict[str, Any]] = [
        {
            "player": "single-deck-player",
            "name": "Single deck",
            "placing": 1,
            "decklist": {"pokemon": [{"name": "Pikachu ex", "count": 2}]},
            "deck": {"id": "pikachu"},
        },
        {
            "player": "multi-deck-player",
            "name": "Multi deck",
            "decklists": {"1": ["deck one"], "2": ["deck two"]},
            "decks": {"1": {"id": "one"}, "2": {"id": "two"}},
        },
        {"player": "player-without-deck-data", "name": "No deck"},
    ]

    def handle_request(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=standings)

    client = LimitlessApiClient(transport=httpx.MockTransport(handle_request))

    result = await client.get_tournament_decklists("tournament-1")

    assert result == [
        {
            "player": "single-deck-player",
            "name": "Single deck",
            "decklist": {"pokemon": [{"name": "Pikachu ex", "count": 2}]},
            "deck": {"id": "pikachu"},
        },
        {
            "player": "multi-deck-player",
            "name": "Multi deck",
            "decklists": {"1": ["deck one"], "2": ["deck two"]},
            "decks": {"1": {"id": "one"}, "2": {"id": "two"}},
        },
    ]


@pytest.mark.asyncio
async def test_compare_tournament_decklists_matches_archetype_and_card_counts() -> None:
    tournament_standings = {
        "tournament-1": [
            {
                "player": "player-1",
                "name": "First player",
                "deck": {"id": "target-deck", "name": "Target Deck"},
                "decklist": {
                    "pokemon": [
                        {
                            "name": "Gholdengo ex",
                            "count": 2,
                            "set": "MEG",
                            "number": "134",
                        },
                        {"name": "Sneasler", "count": 1},
                    ]
                },
            },
            {
                "player": "player-2",
                "name": "Multi-deck player",
                "decks": {
                    "1": {"id": "target-deck", "name": "Target Deck"},
                    "2": {"id": "other-deck", "name": "Other Deck"},
                },
                "decklists": {
                    "1": {
                        "pokemon": [
                            {
                                "name": "GHOLDENGO EX",
                                "count": 1,
                                "set": "MEG",
                                "number": "134",
                            },
                            {"name": "Earthen Vessel", "count": 2},
                        ]
                    },
                    "2": {
                        "pokemon": [{"name": "Wrong deck card", "count": 4}]
                    },
                },
            },
        ],
        "tournament-2": [
            {
                "player": "player-3",
                "name": "Third player",
                "deck": {"id": "target-deck", "name": "Target Deck"},
                "decklist": {
                    "pokemon": [
                        {
                            "name": "Gholdengo ex",
                            "count": 3,
                            "set": "MEG",
                            "number": "134",
                        },
                        {"name": "Sneasler", "count": 2},
                    ]
                },
            },
            {
                "player": "player-4",
                "name": "Missing decklist",
                "deck": {"id": "target-deck", "name": "Target Deck"},
                "decklist": None,
            },
        ],
    }
    requests: list[httpx.Request] = []

    def handle_request(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        tournament_id = request.url.path.split("/")[-2]
        return httpx.Response(200, json=tournament_standings[tournament_id])

    client = LimitlessApiClient(transport=httpx.MockTransport(handle_request))

    result = await client.compare_tournament_decklists(
        tournament_ids=["tournament-1", "tournament-2"],
        deck_id="target-deck",
    )

    assert result == {
        "deck_id": "target-deck",
        "deck_name": "Target Deck",
        "tournament_ids": ["tournament-1", "tournament-2"],
        "deck_entries_found": 4,
        "decklists_compared": 3,
        "decklists_without_card_data": 1,
        "common_cards": [
            {
                "name": "Gholdengo ex",
                "set": "MEG",
                "number": "134",
                "minimum_count": 1,
            }
        ],
        "cards": [
            {
                "name": "Gholdengo ex",
                "set": "MEG",
                "number": "134",
                "decklists_with_card": 3,
                "frequency": 1.0,
                "minimum_count": 1,
                "maximum_count": 3,
                "average_count": 2.0,
            },
            {
                "name": "Sneasler",
                "decklists_with_card": 2,
                "frequency": 2 / 3,
                "minimum_count": 1,
                "maximum_count": 2,
                "average_count": 1.0,
            },
            {
                "name": "Earthen Vessel",
                "decklists_with_card": 1,
                "frequency": 1 / 3,
                "minimum_count": 2,
                "maximum_count": 2,
                "average_count": 2 / 3,
            },
        ],
    }
    assert [request.url.path for request in requests] == [
        "/api/tournaments/tournament-1/standings",
        "/api/tournaments/tournament-2/standings",
    ]


@pytest.mark.asyncio
async def test_compare_tournament_decklists_distinguishes_printings() -> None:
    standings = [
        {
            "deck": {"id": "target-deck"},
            "decklist": {
                "pokemon": [{"name": "Example Card", "count": 1, "set": "AAA", "number": "1"}]
            },
        },
        {
            "deck": {"id": "target-deck"},
            "decklist": {
                "pokemon": [{"name": "Example Card", "count": 1, "set": "BBB", "number": "1"}]
            },
        },
    ]

    def handle_request(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=standings)

    client = LimitlessApiClient(transport=httpx.MockTransport(handle_request))

    result = await client.compare_tournament_decklists(
        tournament_ids=["tournament-1"],
        deck_id="target-deck",
    )

    assert [
        (card["name"], card["set"], card["number"], card["decklists_with_card"])
        for card in result["cards"]
    ] == [
        ("Example Card", "AAA", "1", 1),
        ("Example Card", "BBB", "1", 1),
    ]


@pytest.mark.asyncio
async def test_compare_tournament_decklists_requires_tournament_ids() -> None:
    client = LimitlessApiClient()

    with pytest.raises(ValueError, match="at least one tournament_id"):
        await client.compare_tournament_decklists(
            tournament_ids=[],
            deck_id="target-deck",
        )


@pytest.mark.asyncio
async def test_get_most_popular_decks_aggregates_recent_tournament_entries() -> None:
    now = datetime.now(timezone.utc)
    recent_id = "recent-tournament"
    within_window_id = "within-window-tournament"
    old_id = "old-tournament"
    future_id = "future-tournament"
    tournament_pages = {
        1: [
            {"id": future_id, "date": isoformat_utc(now + timedelta(hours=1))}
            for _ in range(49)
        ]
        + [
            {"id": recent_id, "date": isoformat_utc(now - timedelta(days=1))}
        ],
        2: [
            {
                "id": within_window_id,
                "date": isoformat_utc(now - timedelta(days=6)),
            },
            {"id": old_id, "date": isoformat_utc(now - timedelta(days=8))},
        ],
    }
    standings_by_tournament = {
        recent_id: [
            {"player": "p1", "deck": {"id": "alpha", "name": "Alpha"}},
            {"player": "p2", "deck": None},
        ],
        within_window_id: [
            {
                "player": "p3",
                "decks": {
                    "1": {"id": "alpha", "name": "Alpha"},
                    "2": {"id": "beta", "name": "Beta"},
                },
            },
            {"player": "p4", "deck": {"id": "beta", "name": "Beta"}},
        ],
    }
    requests: list[httpx.Request] = []

    def handle_request(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/api/tournaments":
            page = int(request.url.params["page"])
            return httpx.Response(200, json=tournament_pages[page])

        tournament_id = request.url.path.split("/")[-2]
        return httpx.Response(
            200, json=standings_by_tournament[tournament_id]
        )

    client = LimitlessApiClient(transport=httpx.MockTransport(handle_request))

    result = await client.get_most_popular_decks(game="PTCG", format="STANDARD")

    assert result["game"] == "PTCG"
    assert result["format"] == "STANDARD"
    assert result["tournaments_considered"] == 2
    assert result["tournaments_with_standings"] == 2
    assert result["player_entries_with_deck"] == 3
    assert result["player_entries_without_deck"] == 1
    assert result["deck_entries_counted"] == 4
    assert [
        {
            "deck_id": item["deck_id"],
            "name": item["name"],
            "deck_entries": item["deck_entries"],
            "tournaments": item["tournaments"],
        }
        for item in result["rankings"]
    ] == [
        {
            "deck_id": "alpha",
            "name": "Alpha",
            "deck_entries": 2,
            "tournaments": 2,
        },
        {
            "deck_id": "beta",
            "name": "Beta",
            "deck_entries": 2,
            "tournaments": 1,
        },
    ]
    assert len(requests) == 4
    assert requests[0].url.params["game"] == "PTCG"
    assert requests[0].url.params["format"] == "STANDARD"
    assert requests[0].url.params["page"] == "1"
    assert requests[1].url.params["page"] == "2"
    standings_paths = {request.url.path for request in requests[2:]}
    assert standings_paths == {
        f"/api/tournaments/{recent_id}/standings",
        f"/api/tournaments/{within_window_id}/standings",
    }


@pytest.mark.asyncio
async def test_get_most_popular_decks_counts_list_shaped_multi_decks() -> None:
    now = datetime.now(timezone.utc)

    def handle_request(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/tournaments":
            return httpx.Response(
                200,
                json=[{"id": "tournament-1", "date": isoformat_utc(now)}],
            )
        return httpx.Response(
            200,
            json=[
                {
                    "player": "player-1",
                    "decks": [
                        {"id": "alpha", "name": "Alpha"},
                        {"id": "beta", "name": "Beta"},
                    ],
                }
            ],
        )

    client = LimitlessApiClient(transport=httpx.MockTransport(handle_request))

    result = await client.get_most_popular_decks(game="PTCG")

    assert result["player_entries_with_deck"] == 1
    assert result["player_entries_without_deck"] == 0
    assert result["deck_entries_counted"] == 2
    assert result["rankings"] == [
        {
            "deck_id": "alpha",
            "name": "Alpha",
            "deck_entries": 1,
            "tournaments": 1,
        },
        {
            "deck_id": "beta",
            "name": "Beta",
            "deck_entries": 1,
            "tournaments": 1,
        },
    ]


@pytest.mark.asyncio
async def test_generic_archetype_decklist_averages_and_rounds_to_60_cards() -> None:
    now = datetime.now(timezone.utc)
    tournament_data = [
        {
            "id": "recent-tournament",
            "date": isoformat_utc(now - timedelta(days=1)),
        },
        {
            "id": "older-tournament",
            "date": isoformat_utc(now - timedelta(days=6)),
        },
        {
            "id": "outside-window",
            "date": isoformat_utc(now - timedelta(days=8)),
        },
    ]
    standings_by_tournament = {
        "recent-tournament": [
            {
                "deck": {"id": "target-deck", "name": "Target Deck"},
                "decklist": {
                    "pokemon": [
                        {
                            "name": "Example Card",
                            "set": "AAA",
                            "number": "1",
                            "count": 2,
                        },
                        {"name": "Card B", "count": 58},
                    ]
                },
            },
            {
                "decks": {
                    "1": {"id": "target-deck", "name": "Target Deck"},
                    "2": {"id": "other-deck", "name": "Other Deck"},
                },
                "decklists": {
                    "1": {
                        "pokemon": [
                            {
                                "name": "EXAMPLE CARD",
                                "set": "BBB",
                                "number": "2",
                                "count": 1,
                            },
                            {"name": "Card C", "count": 59},
                        ]
                    },
                    "2": {"pokemon": [{"name": "Ignored", "count": 60}]},
                },
            },
        ],
        "older-tournament": [
            {
                "deck": {"id": "target-deck", "name": "Target Deck"},
                "decklist": None,
            },
            {
                "deck": {"id": "target-deck", "name": "Target Deck"},
                "decklist": {"pokemon": [{"name": "Incomplete", "count": 59}]},
            },
        ],
    }
    requests: list[httpx.Request] = []

    def handle_request(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/api/tournaments":
            return httpx.Response(200, json=tournament_data)
        tournament_id = request.url.path.split("/")[-2]
        return httpx.Response(
            200, json=standings_by_tournament[tournament_id]
        )

    client = LimitlessApiClient(transport=httpx.MockTransport(handle_request))

    result = await client.get_generic_archetype_decklist(
        deck_id="target-deck",
        game="PTCG",
        format="STANDARD",
        lookback_days=7,
    )

    cards_by_name = {card["name"]: card for card in result["cards"]}
    assert result["tournaments_considered"] == 2
    assert result["tournaments_with_standings"] == 2
    assert result["tournaments_with_matching_decks"] == 2
    assert result["deck_entries_found"] == 4
    assert result["decklists_compared"] == 2
    assert result["decklists_without_card_data"] == 1
    assert result["decklists_not_60_cards"] == 1
    assert result["target_card_count"] == 60
    assert result["generated_card_count"] == 60
    assert result["legality_checked"] is False
    assert cards_by_name == {
        "Example Card": {
            "name": "Example Card",
            "count": 2,
            "average_count": 1.5,
            "decklists_with_card": 2,
            "frequency": 1.0,
            "printings": [
                {
                    "set": "AAA",
                    "number": "1",
                    "printing_id_available": True,
                    "count": 1,
                    "average_count": 1.0,
                    "decklists_with_card": 1,
                    "frequency": 0.5,
                },
                {
                    "set": "BBB",
                    "number": "2",
                    "printing_id_available": True,
                    "count": 1,
                    "average_count": 0.5,
                    "decklists_with_card": 1,
                    "frequency": 0.5,
                },
            ],
        },
        "Card B": {
            "name": "Card B",
            "count": 29,
            "average_count": 29.0,
            "decklists_with_card": 1,
            "frequency": 0.5,
            "printings": [
                {
                    "printing_id_available": False,
                    "count": 29,
                    "average_count": 29.0,
                    "decklists_with_card": 1,
                    "frequency": 0.5,
                }
            ],
        },
        "Card C": {
            "name": "Card C",
            "count": 29,
            "average_count": 29.5,
            "decklists_with_card": 1,
            "frequency": 0.5,
            "printings": [
                {
                    "printing_id_available": False,
                    "count": 29,
                    "average_count": 29.5,
                    "decklists_with_card": 1,
                    "frequency": 0.5,
                }
            ],
        },
    }
    assert result["invalid_decklist_card_totals"] == {"59": 1}
    assert len(requests) == 3


@pytest.mark.asyncio
async def test_generic_archetype_decklist_rejects_unsupported_games() -> None:
    client = LimitlessApiClient()

    with pytest.raises(ValueError, match="currently supports PTCG"):
        await client.get_generic_archetype_decklist(
            deck_id="target-deck",
            game="YGO",
        )


@pytest.mark.asyncio
async def test_generic_archetype_decklist_validates_lookback_days() -> None:
    client = LimitlessApiClient()

    with pytest.raises(ValueError, match="between 1 and 90"):
        await client.get_generic_archetype_decklist(
            deck_id="target-deck",
            lookback_days=0,
        )


@pytest.mark.asyncio
async def test_generic_archetype_decklist_reports_when_no_complete_lists_exist() -> (
    None
):
    client = LimitlessApiClient(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(200, json=[])
        )
    )

    result = await client.get_generic_archetype_decklist(
        deck_id="target-deck"
    )

    assert result["generated"] is False
    assert result["decklists_compared"] == 0
    assert result["generated_card_count"] == 0
    assert result["cards"] == []


@pytest.mark.asyncio
async def test_get_most_popular_decks_requires_game() -> None:
    client = LimitlessApiClient()

    with pytest.raises(ValueError, match="game must not be empty"):
        await client.get_most_popular_decks(game=" ")
