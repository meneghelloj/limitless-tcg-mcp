# Limitless TCG MCP

A Python [FastMCP](https://gofastmcp.com/) server that exposes selected Limitless TCG tournament data through MCP tools. The server currently uses the public tournament and standings endpoints; it does not need an API key.

## Setup

Requires Python 3.10 or newer and [uv](https://docs.astral.sh/uv/). From the repository root, install the project and development dependencies:

```sh
uv sync --extra dev
```

## Connect an MCP client

After running `uv sync --extra dev`, create `.mcp.json` in the workspace root with this server entry:

```json
{
  "mcpServers": {
    "limitless-tcg": {
      "type": "stdio",
      "command": "uv",
      "args": ["run", "--project", ".", "limitless-tcg-mcp"]
    }
  }
}
```

Open the workspace in VS Code, then use **Chat: Open Customizations → MCP Servers** to review and start the server. Trust it if prompted. The example uses `uv` from your `PATH`; if it isn't found, set `command` to the full path to your `uv` executable. Keep the arguments unchanged, and make sure the MCP client launches from the repository root so `--project .` resolves correctly.

## Available tools

### `get_tournaments`

Lists tournaments using `GET /tournaments`.

| Argument | Type | Default | Description |
| --- | --- | --- | --- |
| `game` | string or null | `null` | Optional game ID, such as `PTCG` |
| `format` | string or null | `null` | Optional format ID |
| `organizer_id` | integer or null | `null` | Optional organizer ID |
| `limit` | integer | `50` | Number of results to request; must be positive |
| `page` | integer | `1` | Results page to request; must be positive |

### `get_tournament_decks`

Takes a required `tournament_id` and returns the tournament standings from `GET /tournaments/{id}/standings`. The API does not provide a separate tournament-decks endpoint. Decklist fields are game-specific and may be absent; multi-deck tournaments may include `decklists` and `decks`.

### `get_tournament_decklists`

Takes a required `tournament_id` and returns only players with available deck data from the same standings endpoint. Each result includes the available player identifiers (`player`, `name`) and deck fields (`decklist`, `deck`, `decklists`, `decks`). This is useful when you need decklists without the rest of the standings data.

### `compare_tournament_decklists`

Compares a deck archetype across one or more specified tournaments. Provide a `deck_id` from the standings and up to 20 `tournament_ids`. When card set and number are available, they identify a card printing; otherwise the comparer matches normalized card names case-insensitively. The result includes the number and frequency of lists using each card, minimum/maximum/average counts, cards common to every comparable list, and counts for matching archetype entries whose decklists contain no card data. Multi-deck standings are matched by their corresponding deck slot.

This tool makes one standings request per tournament and only compares tournaments supplied by the caller; it does not scan archetype pages or select tournaments by date. The card averages are analysis data, not a generated or validated decklist.

### `get_most_popular_decks`

Ranks categorized deck types used in tournaments whose scheduled start date is within the last seven days (UTC). A `game` ID is required; `format` is optional. It paginates through matching tournaments and fetches each tournament's standings.

Counts are player deck entries, not unique players: repeat players in different tournaments count again, and each categorized slot in a multi-deck tournament counts separately. Rankings group by stable deck ID and show the display name, entry count, and number of tournaments. The result also reports tournaments and player entries with and without a deck classification, so the ranking's coverage is visible. Results may include tournaments that haven't finished yet because the API's list date is its scheduled start, not a completion timestamp.

This tool can make one standings request per tournament. Responses are reused from the SQLite cache while fresh; uncached requests share the configured local request budget. If the budget is exhausted, the tool reports when to try again, and successful fetches remain cached for the next run.

### `get_generic_archetype_decklist`

Generates a 60-card PTCG list for a `deck_id` from tournaments whose scheduled start dates are within `lookback_days` (default 7; valid range 1 to 90). `game` defaults to `PTCG` and currently only PTCG is supported; `format` is optional.

The tool matches archetype IDs in standings, including multi-deck slots, then averages complete 60-card lists. Top-level card counts merge printings by normalized card name; cards absent from a submitted list count as zero. Each card also includes a `printings` breakdown with reported set and number, generated count, average count, and frequency. Printing counts are rounded to sum to their parent card count. Largest-remainder rounding produces a top-level list totaling exactly 60. The result includes timeframe and coverage counts for missing or non-60-card lists. If no complete matching lists are available, `generated` is false and `cards` is empty. The output is not checked for current format legality or card-copy limits.

Like the popularity tool, it may make one standings request per tournament; cached responses and the local request budget apply.

### `get_in_person_archetype_profile`

Returns an archetype's in-person profile data: total prize money and points, regional and international top-eight counts, core-card frequencies, variants, and the profile URL. Pass the numeric ID from a URL such as `https://limitlesstcg.com/decks/284`.

### `get_in_person_archetype_results`

Lists recent in-person tournament entries for an archetype, including player, placing, tournament, and decklist ID/URL. `limit` defaults to 20 and has a maximum of 50. It does not fetch card data for every decklist; use `get_in_person_decklist` for a selected result. Online Event and Players Cup results are excluded.

### `get_in_person_decklist`

Fetches the card counts and printings for one in-person decklist. Pass the numeric decklist ID as text from a result, such as `"30015"` from `https://limitlesstcg.com/decks/list/30015`.

### `get_in_person_archetype_decklists`

Scrapes the public Limitless TCG in-person profile and tournament history for one archetype. Pass the numeric ID from a URL such as `https://limitlesstcg.com/decks/284`; `limit` controls how many recent result entries to return (default 20, maximum 50). The response includes profile totals, regional and international top-eight counts, variants, core-card frequencies, and decklists with player, placement, tournament, and card printing/count details. Repeated links to the same decklist are fetched only once per call. The history query includes the site’s in-person tournament types and excludes Online Event and Players Cup results.

This combined tool reads Limitless TCG web pages rather than the Play Limitless API. It makes one request for the profile, one for the archetype history, plus one sequential request per unique decklist, so it is bounded by the requested result limit but can take longer than the API-backed tools. The profile, results, and single-decklist tools above can be called independently to avoid fetching data you do not need. These tools are not covered by the SQLite API cache or local API request budget, and may need updates if the website's page structure changes.

### `get_cache_status`

Reports cache entry counts by freshness and the remaining local API request budget. It does not expose the database path or cached payloads.

## API behavior

- API base URL: `https://play.limitlesstcg.com/api`
- The game, tournament, and standings endpoints used by these tools do not require an API key.
- The default server stores raw tournament pages and standings in a local SQLite database. Tournament pages are cached for five minutes; standings for tournaments scheduled within the past 24 hours are cached for five minutes, and older standings for seven days. The scheduled-date rule is a heuristic, not proof a tournament is complete. Expired data is retained for at least 30 additional days for diagnostics and is not silently served as fresh.
- The default local request budget is 40 requests per 300 seconds, below the observed upstream limit. Configure it with `LIMITLESS_TCG_REQUEST_LIMIT` and `LIMITLESS_TCG_REQUEST_WINDOW_SECONDS`. The budget is shared across server processes using the same cache database; requests made by other clients are not counted.
- The cache database defaults to the user's local application/cache directory. Set `LIMITLESS_TCG_MCP_CACHE_PATH` to choose another local file. Keep it on a local filesystem; SQLite is not a distributed cache.
- HTTP errors include their status code and rate-limit headers. A `429` response's retry information is persisted when available. Failed refreshes preserve the last good record, but stale data is not returned as a successful response.
- Network errors, invalid JSON, and invalid response shapes are surfaced as errors rather than empty results.

## Custom agents and skills

- **API Developer** ([`.github/agents/api-developer.agent.md`](.github/agents/api-developer.agent.md)) specializes in the Limitless TCG API.
- **fast-mcp-developer** ([`.github/agents/fast-mcp-developer.agent.md`](.github/agents/fast-mcp-developer.agent.md)) specializes in implementing and testing Python FastMCP integrations with that API.
- **SQLite Developer** ([`.github/agents/sqlite-developer.agent.md`](.github/agents/sqlite-developer.agent.md)) specializes in SQLite-backed API caching for MCP servers.
- **reheat-cache** ([`.github/skills/reheat-cache/SKILL.md`](.github/skills/reheat-cache/SKILL.md)) runs the recent PTCG cache warmer on request and verifies cache status.
