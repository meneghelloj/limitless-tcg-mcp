import json
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError

from limitless_tcg_mcp.api import LimitlessApiClient, LimitlessAPIError
from limitless_tcg_mcp.cache import SQLiteCache
from limitless_tcg_mcp.scraper import LimitlessDeckScraper
from limitless_tcg_mcp.server import create_server


@pytest.mark.asyncio
async def test_get_tournaments_maps_filters_and_pagination() -> None:
    tournaments = [{"id": "tournament-1", "name": "City Cup"}]
    requests: list[httpx.Request] = []

    def handle_request(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json=tournaments)

    server = create_server(
        LimitlessApiClient(transport=httpx.MockTransport(handle_request))
    )

    async with Client(server) as client:
        result = await client.call_tool(
            "get_tournaments",
            {
                "game": "PTCG",
                "format": "STANDARD",
                "organizer_id": 42,
                "limit": 25,
                "page": 3,
            },
        )

    assert result.structured_content == {"result": tournaments}
    assert len(requests) == 1
    assert requests[0].url.path == "/api/tournaments"
    assert dict(requests[0].url.params) == {
        "game": "PTCG",
        "format": "STANDARD",
        "organizerId": "42",
        "limit": "25",
        "page": "3",
    }


@pytest.mark.asyncio
async def test_get_cache_status_reports_cache_without_exposing_path(
    tmp_path,
) -> None:
    cache = SQLiteCache(tmp_path / "private-cache.sqlite3")
    key = cache.make_key("/tournaments", {"page": 1})
    await cache.put(key, "/tournaments", [{"id": "t1"}], ttl_seconds=60)
    server = create_server(LimitlessApiClient(cache=cache))

    async with Client(server) as client:
        result = await client.call_tool("get_cache_status")

    status = result.structured_content
    assert status["enabled"] is True
    assert status["cached_resources"] == 1
    assert status["fresh_resources"] == 1
    assert status["stale_resources"] == 0
    assert "private-cache.sqlite3" not in str(status)


@pytest.mark.asyncio
async def test_get_tournament_decks_returns_standings_deck_data() -> None:
    standings: list[dict[str, Any]] = [
        {
            "player": "player-1",
            "name": "Trainer",
            "placing": 1,
            "decklist": {"pokemon": [{"name": "Pikachu ex", "count": 2}]},
            "deck": {"id": "pikachu", "name": "Pikachu"},
            "decklists": {"1": {"pokemon": [{"name": "Pikachu ex"}]}},
            "decks": {"1": {"id": "pikachu", "name": "Pikachu"}},
        }
    ]
    requests: list[httpx.Request] = []

    def handle_request(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json=standings)

    server = create_server(
        LimitlessApiClient(transport=httpx.MockTransport(handle_request))
    )

    async with Client(server) as client:
        result = await client.call_tool(
            "get_tournament_decks", {"tournament_id": "tournament-1"}
        )

    assert result.structured_content == {"result": standings}
    assert len(requests) == 1
    assert requests[0].url.path == "/api/tournaments/tournament-1/standings"


@pytest.mark.asyncio
async def test_get_tournament_decklists_extracts_single_and_multi_deck_data() -> None:
    standings: list[dict[str, Any]] = [
        {
            "player": "player-1",
            "name": "Trainer",
            "placing": 1,
            "decklist": {"pokemon": [{"name": "Pikachu ex", "count": 2}]},
            "deck": {"id": "pikachu", "name": "Pikachu"},
            "record": {"wins": 5},
        },
        {
            "player": "player-2",
            "name": "Multi-deck player",
            "decklists": {"1": ["deck one"], "2": ["deck two"]},
            "decks": {"1": {"id": "one"}, "2": {"id": "two"}},
            "decklist": None,
        },
        {
            "player": "player-3",
            "name": "Only categorized deck",
            "deck": {"id": "other"},
        },
    ]
    requests: list[httpx.Request] = []

    def handle_request(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json=standings)

    server = create_server(
        LimitlessApiClient(transport=httpx.MockTransport(handle_request))
    )

    async with Client(server) as client:
        result = await client.call_tool(
            "get_tournament_decklists", {"tournament_id": "tournament-1"}
        )

    assert result.structured_content == {
        "result": [
            {
                "player": "player-1",
                "name": "Trainer",
                "decklist": {"pokemon": [{"name": "Pikachu ex", "count": 2}]},
                "deck": {"id": "pikachu", "name": "Pikachu"},
            },
            {
                "player": "player-2",
                "name": "Multi-deck player",
                "decklist": None,
                "decklists": {"1": ["deck one"], "2": ["deck two"]},
                "decks": {"1": {"id": "one"}, "2": {"id": "two"}},
            },
            {
                "player": "player-3",
                "name": "Only categorized deck",
                "deck": {"id": "other"},
            },
        ]
    }
    assert len(requests) == 1
    assert requests[0].url.path == "/api/tournaments/tournament-1/standings"


@pytest.mark.asyncio
async def test_get_tournament_decklists_omits_players_without_deck_data() -> None:
    standings: list[dict[str, Any]] = [
        {"player": "no-deck", "name": "No deck", "placing": 1},
        {"player": "null-deck", "name": "Null deck", "decklist": None},
        {
            "player": "partial",
            "deck": {"id": "deck-id"},
            "decklist": None,
        },
    ]

    def handle_request(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=standings)

    server = create_server(
        LimitlessApiClient(transport=httpx.MockTransport(handle_request))
    )

    async with Client(server) as client:
        result = await client.call_tool(
            "get_tournament_decklists", {"tournament_id": "tournament-1"}
        )

    assert result.structured_content == {
        "result": [
            {"player": "partial", "decklist": None, "deck": {"id": "deck-id"}}
        ]
    }


@pytest.mark.asyncio
async def test_compare_tournament_decklists_tool_returns_card_comparison() -> None:
    standings = [
        {
            "player": "player-1",
            "name": "Trainer",
            "deck": {"id": "target-deck", "name": "Target Deck"},
            "decklist": {
                "pokemon": [
                    {"name": "Pikachu ex", "count": 2},
                    {"name": "Nest Ball", "count": 4},
                ]
            },
        },
        {
            "player": "player-2",
            "name": "Another trainer",
            "deck": {"id": "target-deck", "name": "Target Deck"},
            "decklist": {
                "pokemon": [
                    {"name": "Pikachu ex", "count": 1},
                    {"name": "Switch", "count": 2},
                ]
            },
        },
    ]

    def handle_request(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=standings)

    server = create_server(
        LimitlessApiClient(transport=httpx.MockTransport(handle_request))
    )

    async with Client(server) as client:
        result = await client.call_tool(
            "compare_tournament_decklists",
            {
                "tournament_ids": ["tournament-1"],
                "deck_id": "target-deck",
            },
        )

    result_data = json.loads(result.content[0].text)
    assert result_data["decklists_compared"] == 2
    assert result_data["common_cards"] == [
        {"name": "Pikachu ex", "minimum_count": 1}
    ]
    assert result_data["cards"][0] == {
        "name": "Pikachu ex",
        "decklists_with_card": 2,
        "frequency": 1.0,
        "minimum_count": 1,
        "maximum_count": 2,
        "average_count": 1.5,
    }


@pytest.mark.asyncio
async def test_get_tournament_decklists_reports_http_errors() -> None:
    def handle_request(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503)

    server = create_server(
        LimitlessApiClient(transport=httpx.MockTransport(handle_request))
    )

    async with Client(server) as client:
        with pytest.raises(ToolError, match="Limitless API returned HTTP 503"):
            await client.call_tool(
                "get_tournament_decklists", {"tournament_id": "tournament-1"}
            )


@pytest.mark.asyncio
async def test_get_most_popular_decks_tool_returns_aggregated_results() -> None:
    now = datetime.now(timezone.utc)
    requests: list[httpx.Request] = []

    def handle_request(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/api/tournaments":
            return httpx.Response(
                200,
                json=[
                    {
                        "id": "tournament-1",
                        "date": now.isoformat().replace("+00:00", "Z"),
                    },
                    {
                        "id": "old-tournament",
                        "date": (now - timedelta(days=8))
                        .isoformat()
                        .replace("+00:00", "Z"),
                    },
                ],
            )
        return httpx.Response(
            200,
            json=[
                {"player": "p1", "deck": {"id": "alpha", "name": "Alpha"}}
            ],
        )

    server = create_server(
        LimitlessApiClient(transport=httpx.MockTransport(handle_request))
    )

    async with Client(server) as client:
        result = await client.call_tool(
            "get_most_popular_decks",
            {"game": "PTCG", "format": "STANDARD"},
        )

    result_data = json.loads(result.content[0].text)
    assert result_data["rankings"] == [
        {
            "deck_id": "alpha",
            "name": "Alpha",
            "deck_entries": 1,
            "tournaments": 1,
        }
    ]
    assert result_data["tournaments_considered"] == 1
    assert len(requests) == 2


@pytest.mark.asyncio
async def test_generic_archetype_decklist_tool_generates_60_card_list() -> None:
    now = datetime.now(timezone.utc)
    requests: list[httpx.Request] = []
    card_list = [
        {"name": "Sample Card", "count": 60, "set": "TST", "number": "1"}
    ]

    def handle_request(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/api/tournaments":
            return httpx.Response(
                200,
                json=[
                    {
                        "id": "tournament-1",
                        "date": now.isoformat().replace("+00:00", "Z"),
                    }
                ],
            )
        return httpx.Response(
            200,
            json=[
                {
                    "deck": {"id": "sample-deck", "name": "Sample Deck"},
                    "decklist": {"pokemon": card_list},
                }
            ],
        )

    server = create_server(
        LimitlessApiClient(transport=httpx.MockTransport(handle_request))
    )

    async with Client(server) as client:
        result = await client.call_tool(
            "get_generic_archetype_decklist",
            {"deck_id": "sample-deck", "format": "STANDARD"},
        )

    result_data = json.loads(result.content[0].text)
    assert result_data["generated_card_count"] == 60
    assert result_data["decklists_compared"] == 1
    assert result_data["cards"] == [
        {
            "name": "Sample Card",
            "count": 60,
            "average_count": 60.0,
            "decklists_with_card": 1,
            "frequency": 1.0,
            "printings": [
                {
                    "set": "TST",
                    "number": "1",
                    "printing_id_available": True,
                    "count": 60,
                    "average_count": 60.0,
                    "decklists_with_card": 1,
                    "frequency": 1.0,
                }
            ],
        }
    ]
    assert len(requests) == 2


@pytest.mark.asyncio
async def test_in_person_archetype_decklists_tool_scrapes_public_decklists() -> None:
    def handle_request(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/decks/284":
            return httpx.Response(
                200,
                text="""
                <div class="stats">
                  <h1 class="name">Dragapult</h1>
                  <div>Totals: 100$ | 500 Points</div>
                  <div>Regional Top 8: <span>2</span>, including 1 wins</div>
                  <div>International Top 8: <span>3</span>, including 0 wins</div>
                </div>
                <select id="variant-select">
                  <option value="null">All</option>
                  <option value="1">Dragapult Example</option>
                </select>
                <section>
                  <h2>Core Cards (TEF-DLR)</h2>
                  <div class="core-card">
                    <img alt="TWM #128" data-set="TWM" data-number="128">
                    <span class="share" data-tooltip="50% include 4">
                      4 in 50%
                    </span>
                  </div>
                </section>
                """,
            )
        if request.url.path == "/decks/284/results":
            return httpx.Response(
                200,
                text="""
                <h1 class="name">Dragapult</h1>
                <table class="data-table">
                  <tr><th class="sub-heading">
                    <a href="/tournaments/42">Regional Example</a>
                  </th></tr>
                  <tr><td></td><td>1st</td><td></td>
                    <td><a href="/players/7">Alice</a></td>
                    <td><a href="/decks/list/100">List</a></td>
                  </tr>
                </table>
                """,
            )
        return httpx.Response(
            200,
            text="""
            <div class="decklist" data-title="Dragapult"
                 data-label="Alice, Regional Example">
              <div class="decklist-card" data-set="TWM" data-number="128"
                   data-name="Dreepy">
                <span class="card-count">4</span>
              </div>
            </div>
            """,
        )

    server = create_server(
        LimitlessApiClient(transport=httpx.MockTransport(handle_request)),
        deck_scraper=LimitlessDeckScraper(
            transport=httpx.MockTransport(handle_request)
        ),
    )

    async with Client(server) as client:
        result = await client.call_tool(
            "get_in_person_archetype_decklists",
            {"archetype_id": 284, "limit": 1},
        )

    result_data = json.loads(result.content[0].text)
    assert result_data["archetype_name"] == "Dragapult"
    assert result_data["profile"]["total_points"] == 500
    assert result_data["profile"]["variants"] == [
        {"id": "1", "name": "Dragapult Example"}
    ]
    assert result_data["decklists"][0]["cards"] == [
        {"name": "Dreepy", "count": 4, "set": "TWM", "number": "128"}
    ]


@pytest.mark.asyncio
async def test_in_person_scraper_tools_can_fetch_profile_results_and_decklist() -> None:
    def handle_request(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/decks/284":
            return httpx.Response(
                200,
                text="""
                <div class="stats">
                  <h1 class="name">Dragapult</h1>
                  <div>Totals: 100$ | 500 Points</div>
                </div>
                """,
            )
        if request.url.path == "/decks/284/results":
            return httpx.Response(
                200,
                text="""
                <h1 class="name">Dragapult</h1>
                <table class="data-table">
                  <tr><th class="sub-heading">
                    <a href="/tournaments/42">Regional Example</a>
                  </th></tr>
                  <tr><td></td><td>1st</td><td></td>
                    <td><a href="/players/7">Alice</a></td>
                    <td><a href="/decks/list/100">List</a></td>
                  </tr>
                </table>
                """,
            )
        if request.url.path == "/decks/list/100":
            return httpx.Response(
                200,
                text="""
                <div class="decklist" data-title="Dragapult">
                  <div class="decklist-card" data-set="TWM" data-number="128"
                       data-name="Dreepy">
                    <span class="card-count">4</span>
                  </div>
                </div>
                """,
            )
        return httpx.Response(404)

    server = create_server(
        LimitlessApiClient(transport=httpx.MockTransport(handle_request)),
        deck_scraper=LimitlessDeckScraper(
            transport=httpx.MockTransport(handle_request)
        ),
    )

    async with Client(server) as client:
        profile = await client.call_tool(
            "get_in_person_archetype_profile",
            {"archetype_id": 284},
        )
        results = await client.call_tool(
            "get_in_person_archetype_results",
            {"archetype_id": 284, "limit": 1},
        )
        decklist = await client.call_tool(
            "get_in_person_decklist",
            {"decklist_id": "100"},
        )

    assert json.loads(profile.content[0].text)["profile"]["total_points"] == 500
    assert json.loads(results.content[0].text)["results"][0]["player_name"] == "Alice"
    assert json.loads(decklist.content[0].text)["cards"] == [
        {"name": "Dreepy", "count": 4, "set": "TWM", "number": "128"}
    ]


@pytest.mark.asyncio
async def test_get_tournaments_reports_api_http_errors() -> None:
    def handle_request(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503)

    server = create_server(
        LimitlessApiClient(transport=httpx.MockTransport(handle_request))
    )

    async with Client(server) as client:
        with pytest.raises(ToolError, match="Limitless API returned HTTP 503"):
            await client.call_tool("get_tournaments")


@pytest.mark.asyncio
async def test_http_error_exposes_status_and_rate_limit_headers_without_retry() -> None:
    requests: list[httpx.Request] = []

    def handle_request(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            429,
            headers={"X-Rate-Limit-Remaining": "0", "Content-Type": "text/plain"},
        )

    api = LimitlessApiClient(transport=httpx.MockTransport(handle_request))

    with pytest.raises(LimitlessAPIError) as error:
        await api.get_tournaments()

    assert error.value.status_code == 429
    assert error.value.rate_limit_headers == {"x-rate-limit-remaining": "0"}
    assert "x-rate-limit-remaining: 0" in str(error.value)
    assert len(requests) == 1


@pytest.mark.asyncio
async def test_invalid_json_is_reported_as_invalid_json() -> None:
    def handle_request(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"not JSON")

    api = LimitlessApiClient(transport=httpx.MockTransport(handle_request))

    with pytest.raises(LimitlessAPIError, match="Limitless API returned invalid JSON"):
        await api.get_tournaments()


@pytest.mark.asyncio
async def test_non_json_value_error_is_not_mislabeled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fail_get(
        self: httpx.AsyncClient, *args: Any, **kwargs: Any
    ) -> httpx.Response:
        raise ValueError("invalid request configuration")

    monkeypatch.setattr(httpx.AsyncClient, "get", fail_get)
    api = LimitlessApiClient()

    with pytest.raises(ValueError, match="invalid request configuration"):
        await api.get_tournaments()


@pytest.mark.asyncio
async def test_get_tournaments_rejects_non_positive_pagination() -> None:
    requests: list[httpx.Request] = []

    def handle_request(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json=[])

    server = create_server(
        LimitlessApiClient(transport=httpx.MockTransport(handle_request))
    )

    async with Client(server) as client:
        with pytest.raises(ToolError, match="limit must be greater than zero"):
            await client.call_tool("get_tournaments", {"limit": 0})

    assert requests == []
