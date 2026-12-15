import httpx
import pytest

from limitless_tcg_mcp.scraper import (
    LimitlessDeckScraper,
    LimitlessScraperError,
)

RESULTS_HTML = """
<html>
  <h1 class="name">Dragapult</h1>
  <table class="data-table">
    <tr>
      <th class="sub-heading">
        <a href="/tournaments/42">12th December 2026 - Regional Example</a>
      </th>
    </tr>
    <tr>
      <td><img alt="standard"></td>
      <td>1st</td>
      <td><img alt="dragapult"></td>
      <td><a href="/players/7">Alice Trainer</a></td>
      <td><a href="/decks/list/100">List</a></td>
    </tr>
    <tr>
      <td><img alt="standard"></td>
      <td>2nd</td>
      <td><img alt="dragapult"></td>
      <td><a href="/players/8">Bob Trainer</a></td>
      <td><a href="/decks/list/100">List</a></td>
    </tr>
  </table>
</html>
"""

DECKLIST_HTML = """
<html>
  <title>Dragapult by Alice Trainer – Limitless</title>
  <div class="decklist" data-title="Dragapult"
       data-label="Alice Trainer, Regional Example">
    <div class="decklist-card" data-set="TWM" data-number="128"
         data-name="Dreepy">
      <span class="card-count">4</span>
      <span class="card-name">Dreepy</span>
    </div>
    <div class="decklist-card" data-set="TWM" data-number="130"
         data-name="Dragapult ex">
      <div>
        <span class="card-count">3</span>
        <span class="card-name">Dragapult ex</span>
      </div>
    </div>
  </div>
</html>
"""

PROFILE_HTML = """
<html>
  <div class="deck-info">
    <div class="stats">
      <h1 class="name">Dragapult</h1>
      <div>Totals: 2,521,500$ | 39240 Points</div>
      <div>Regional Top 8: <span class="bold">376</span>, including 49 wins</div>
      <div>International Top 8: <span class="bold">73</span>, including 8 wins</div>
    </div>
    <div class="variants">
      <select id="variant-select">
        <option value="null">All</option>
        <option value="0">None</option>
        <option value="12">Dragapult Dudunsparce</option>
      </select>
    </div>
  </div>
  <section>
    <h2>Core Cards (TEF-DLR)</h2>
    <div class="deck-core">
      <div class="core-card">
        <a href="/cards/TWM/128">
          <img alt="TWM #128" data-set="TWM" data-number="128">
        </a>
        <span class="share" data-tooltip="99.79% include 4 copies">
          4 in 99.79%
        </span>
      </div>
    </div>
  </section>
</html>
"""


@pytest.mark.asyncio
async def test_scrape_archetype_decklists_returns_cards_and_result_metadata() -> None:
    requests: list[httpx.Request] = []

    def handle_request(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/decks/284":
            return httpx.Response(200, text=PROFILE_HTML)
        if request.url.path == "/decks/284/results":
            return httpx.Response(200, text=RESULTS_HTML)
        if request.url.path == "/decks/list/100":
            return httpx.Response(200, text=DECKLIST_HTML)
        return httpx.Response(404)

    scraper = LimitlessDeckScraper(transport=httpx.MockTransport(handle_request))

    result = await scraper.get_in_person_archetype_decklists(
        archetype_id=284,
        limit=2,
    )

    assert result["archetype_id"] == 284
    assert result["archetype_name"] == "Dragapult"
    assert result["profile"] == {
        "total_prize_money": 2_521_500,
        "total_points": 39240,
        "regional_top_8": {"finishes": 376, "wins": 49},
        "international_top_8": {"finishes": 73, "wins": 8},
        "core_cards_format": "TEF-DLR",
        "core_cards": [
            {
                "card": "TWM #128",
                "set": "TWM",
                "number": "128",
                "count": 4,
                "frequency_percent": 99.79,
                "details": "99.79% include 4 copies",
            }
        ],
        "variants": [
            {"id": "0", "name": "None"},
            {"id": "12", "name": "Dragapult Dudunsparce"},
        ],
    }
    assert result["decklist_entries_found"] == 2
    assert result["decklist_entries_returned"] == 2
    assert result["unique_decklists_fetched"] == 1
    assert [deck["player_name"] for deck in result["decklists"]] == [
        "Alice Trainer",
        "Bob Trainer",
    ]
    assert result["decklists"][0]["tournament"] == (
        "12th December 2026 - Regional Example"
    )
    assert result["decklists"][0]["tournament_id"] == "42"
    assert result["decklists"][0]["cards"] == [
        {"name": "Dreepy", "count": 4, "set": "TWM", "number": "128"},
        {"name": "Dragapult ex", "count": 3, "set": "TWM", "number": "130"},
    ]
    assert [request.url.path for request in requests] == [
        "/decks/284",
        "/decks/284/results",
        "/decks/list/100",
    ]
    assert requests[1].url.params["type"] == (
        "regional,international,worlds,special,national,cl,rl,pbl,mbl,invitational"
    )


@pytest.mark.asyncio
async def test_scrape_archetype_profile_returns_profile_data() -> None:
    requests: list[httpx.Request] = []

    def handle_request(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, text=PROFILE_HTML)

    scraper = LimitlessDeckScraper(transport=httpx.MockTransport(handle_request))

    result = await scraper.get_in_person_archetype_profile(archetype_id=284)

    assert result["archetype_id"] == 284
    assert result["archetype_name"] == "Dragapult"
    assert result["url"] == "https://limitlesstcg.com/decks/284"
    assert result["profile"]["total_points"] == 39240
    assert result["profile"]["regional_top_8"] == {"finishes": 376, "wins": 49}
    assert result["profile"]["core_cards"][0]["card"] == "TWM #128"
    assert result["profile"]["variants"][-1] == {
        "id": "12",
        "name": "Dragapult Dudunsparce",
    }
    assert [request.url.path for request in requests] == ["/decks/284"]


@pytest.mark.asyncio
async def test_scrape_archetype_results_does_not_fetch_decklist_pages() -> None:
    requests: list[httpx.Request] = []

    def handle_request(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, text=RESULTS_HTML)

    scraper = LimitlessDeckScraper(transport=httpx.MockTransport(handle_request))

    result = await scraper.get_in_person_archetype_results(
        archetype_id=284,
        limit=1,
    )

    assert result["archetype_id"] == 284
    assert result["archetype_name"] == "Dragapult"
    assert result["results_found"] == 2
    assert result["results_returned"] == 1
    assert result["results"][0]["player_name"] == "Alice Trainer"
    assert result["results"][0]["decklist_id"] == "100"
    assert [request.url.path for request in requests] == ["/decks/284/results"]
    assert "regional" in requests[0].url.params["type"]


@pytest.mark.asyncio
async def test_scrape_in_person_decklist_returns_cards() -> None:
    requests: list[httpx.Request] = []

    def handle_request(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, text=DECKLIST_HTML)

    scraper = LimitlessDeckScraper(transport=httpx.MockTransport(handle_request))

    result = await scraper.get_in_person_decklist(decklist_id="100")

    assert result["decklist_id"] == "100"
    assert result["deck_name"] == "Dragapult"
    assert result["cards"][0] == {
        "name": "Dreepy",
        "count": 4,
        "set": "TWM",
        "number": "128",
    }
    assert [request.url.path for request in requests] == ["/decks/list/100"]


@pytest.mark.asyncio
@pytest.mark.parametrize("decklist_id", ["", "0", "not-a-number", 100, True])
async def test_scrape_in_person_decklist_validates_id(decklist_id: object) -> None:
    scraper = LimitlessDeckScraper(
        transport=httpx.MockTransport(lambda request: httpx.Response(200))
    )

    with pytest.raises(ValueError, match="positive numeric string"):
        await scraper.get_in_person_decklist(decklist_id=decklist_id)


@pytest.mark.asyncio
async def test_scrape_archetype_decklists_limits_entries_before_fetching_lists() -> (
    None
):
    requests: list[httpx.Request] = []

    def handle_request(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/decks/284":
            return httpx.Response(200, text=PROFILE_HTML)
        if request.url.path == "/decks/284/results":
            return httpx.Response(200, text=RESULTS_HTML)
        return httpx.Response(200, text=DECKLIST_HTML)

    scraper = LimitlessDeckScraper(transport=httpx.MockTransport(handle_request))

    result = await scraper.get_in_person_archetype_decklists(
        archetype_id=284,
        limit=1,
    )

    assert result["decklist_entries_returned"] == 1
    assert [request.url.path for request in requests] == [
        "/decks/284",
        "/decks/284/results",
        "/decks/list/100",
    ]
    assert "online" not in requests[1].url.params["type"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("archetype_id", "limit"),
    [(0, 1), (-1, 1), (True, 1), ("not-an-id", 1), (284, 0), (284, 51)],
)
async def test_scrape_archetype_decklists_validates_input(
    archetype_id: object,
    limit: int,
) -> None:
    scraper = LimitlessDeckScraper(
        transport=httpx.MockTransport(lambda request: httpx.Response(200))
    )

    with pytest.raises(ValueError):
        await scraper.get_in_person_archetype_decklists(
            archetype_id=archetype_id,
            limit=limit,
        )


@pytest.mark.asyncio
async def test_scrape_archetype_decklists_surfaces_http_failures() -> None:
    scraper = LimitlessDeckScraper(
        transport=httpx.MockTransport(lambda request: httpx.Response(503))
    )

    with pytest.raises(LimitlessScraperError, match="HTTP 503"):
        await scraper.get_in_person_archetype_decklists(archetype_id=284)


@pytest.mark.asyncio
async def test_scrape_archetype_decklists_rejects_unrecognized_results_page() -> None:
    scraper = LimitlessDeckScraper(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(200, text="<html>changed markup</html>")
        )
    )

    with pytest.raises(LimitlessScraperError, match="structure is not recognized"):
        await scraper.get_in_person_archetype_decklists(archetype_id=284)
