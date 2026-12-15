from typing import Any

from fastmcp import FastMCP

from limitless_tcg_mcp.api import LimitlessApiClient
from limitless_tcg_mcp.cache import SQLiteCache


def create_server(api_client: LimitlessApiClient | None = None) -> FastMCP:
    client = api_client or LimitlessApiClient(
        cache=SQLiteCache.from_environment()
    )
    server = FastMCP("Limitless TCG")

    @server.tool
    async def get_tournaments(
        game: str | None = None,
        format: str | None = None,
        organizer_id: int | None = None,
        limit: int = 50,
        page: int = 1,
    ) -> list[dict[str, Any]]:
        """List tournaments with optional game, format, and organizer filters.

        `limit` and `page` must be positive integers.
        """
        return await client.get_tournaments(
            game=game,
            format=format,
            organizer_id=organizer_id,
            limit=limit,
            page=page,
        )

    @server.tool
    async def get_tournament_decks(tournament_id: str) -> list[dict[str, Any]]:
        """Return tournament standings, including available player decklists."""
        return await client.get_tournament_standings(tournament_id)

    @server.tool
    async def get_tournament_decklists(
        tournament_id: str,
    ) -> list[dict[str, Any]]:
        """Return player IDs/names and available deck data from tournament standings.

        Uses GET /tournaments/{id}/standings; there is no separate decklists
        endpoint. Players without available deck data are omitted.
        """
        return await client.get_tournament_decklists(tournament_id)

    @server.tool
    async def compare_tournament_decklists(
        tournament_ids: list[str],
        deck_id: str,
    ) -> dict[str, Any]:
        """Compare card counts for one deck archetype across up to 20 tournaments.

        Cards with set and number are matched by those printing identifiers;
        otherwise names are matched case-insensitively. Results include frequency,
        min/max/average counts, common cards, and coverage for missing decklists.
        """
        return await client.compare_tournament_decklists(
            tournament_ids=tournament_ids,
            deck_id=deck_id,
        )

    @server.tool
    async def get_most_popular_decks(
        game: str,
        format: str | None = None,
    ) -> dict[str, Any]:
        """Rank deck archetypes in tournaments started within the last 7 days UTC.

        Requires a game filter; format is optional. Counts entries from
        standings. Each categorized multi-deck slot counts separately, and
        repeat players across tournaments count once per tournament entry.
        Results include counts of entries without a deck classification.
        """
        return await client.get_most_popular_decks(game=game, format=format)

    @server.tool
    async def get_generic_archetype_decklist(
        deck_id: str,
        game: str = "PTCG",
        format: str | None = None,
        lookback_days: int = 7,
    ) -> dict[str, Any]:
        """Generate a 60-card PTCG archetype list from recent tournaments.

        Averages matching decklists in the requested date window, merges card
        reprints by normalized name, and rounds to exactly 60 cards. Only PTCG
        is supported; `lookback_days` must be between 1 and 90. Legality is not
        checked. Reported coverage identifies missing or non-60-card lists
        excluded from the average.
        """
        return await client.get_generic_archetype_decklist(
            deck_id=deck_id,
            game=game,
            format=format,
            lookback_days=lookback_days,
        )

    @server.tool
    async def get_cache_status() -> dict[str, Any]:
        """Report cache freshness and remaining local API request budget."""
        return await client.get_cache_status()

    return server


mcp = create_server()


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
