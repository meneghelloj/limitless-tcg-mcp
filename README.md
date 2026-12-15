# Limitless TCG MCP

A Python [FastMCP](https://gofastmcp.com/) server that exposes selected Limitless TCG tournament data through MCP tools. The server currently uses the public tournament and standings endpoints; it does not need an API key.

## Requirements

- Python 3.10 or newer
- [uv](https://docs.astral.sh/uv/)

## Set up

From the repository root, sync the project and development dependencies into `.venv`:

```powershell
uv sync --extra dev
```

`uv.lock` pins the resolved dependencies for repeatable installs.

## Run the server

The `[project.scripts]` entry in `pyproject.toml` defines a `limitless-tcg-mcp` command that starts the FastMCP server. After syncing the project dependencies, run it from the repository root:

```powershell
uv run --project . limitless-tcg-mcp
```

`uv run --project .` selects this repository's project environment and runs the installed command from it. The server uses FastMCP's stdio transport, so it is intended to be launched and managed by an MCP client; when run directly in a terminal, it remains open waiting for MCP protocol messages.

### Connect from Visual Studio Code

A local workspace-root `.mcp.json` configures this server for GitHub Copilot in VS Code. It is ignored by Git because it contains a machine-specific `uv.exe` path; create it in your clone with the equivalent of `uv run --project . limitless-tcg-mcp` and make the tournament tools available to Copilot.

1. Make sure `uv` is installed and the project environment is synchronized with `uv sync --extra dev`.
2. Open this repository's root folder in VS Code and select the **Copilot** chat harness.
3. If prompted, review and trust the `limitless-tcg` MCP server. Use **Chat: Open Customizations** → **MCP Servers** to check its status, start it, or inspect its output.
4. Ask Copilot to use a tool, for example: “Use the Limitless TCG server to find the latest Pumpkaweekly tournament.”

Because `.mcp.json` is Git-ignored, create a local copy for each clone and set its `command` value to the absolute path to your `uv.exe`. The config belongs at the workspace root for the Copilot harness; `.vscode/mcp.json` uses a different, legacy editor-managed format.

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

## Test

Tests use a mocked HTTP transport and do not call the live API:

```powershell
uv run --locked pytest
```

Run Ruff over the package and tests with:

```powershell
uv run --locked ruff check src tests
```

## Custom agents

- **API Developer** ([`.github/agents/api-developer.agent.md`](.github/agents/api-developer.agent.md)) specializes in the Limitless TCG API.
- **fast-mcp-developer** ([`.github/agents/fast-mcp-developer.agent.md`](.github/agents/fast-mcp-developer.agent.md)) specializes in implementing and testing Python FastMCP integrations with that API.
- **SQLite MCP Cache Developer** ([`.github/agents/sqlite-mcp-cache-developer.agent.md`](.github/agents/sqlite-mcp-cache-developer.agent.md)) specializes in SQLite-backed API caching for MCP servers.
