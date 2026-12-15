import asyncio
import json
import logging
import re
from collections import Counter
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from math import ceil
from typing import Any, Awaitable, Callable, TypeVar
from urllib.parse import quote

import httpx

from limitless_tcg_mcp.cache import (
    CacheRequestBudgetExceeded,
    SQLiteCache,
)

LIMITLESS_API_BASE_URL = "https://play.limitlesstcg.com/api"
MAX_COMPARISON_TOURNAMENTS = 20
MAX_GENERIC_DECKLIST_LOOKBACK_DAYS = 90
PTCG_DECK_SIZE = 60
TOURNAMENT_LIST_CACHE_TTL_SECONDS = 5 * 60
ACTIVE_STANDINGS_CACHE_TTL_SECONDS = 5 * 60
HISTORICAL_STANDINGS_CACHE_TTL_SECONDS = 7 * 24 * 60 * 60
STANDINGS_HISTORICAL_AFTER_SECONDS = 24 * 60 * 60
CardKey = tuple[str, str, str]
RequestResult = TypeVar("RequestResult")
logger = logging.getLogger(__name__)


class LimitlessAPIError(RuntimeError):
    """Raised when a Limitless API request fails or returns invalid data."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        rate_limit_headers: Mapping[str, str] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.rate_limit_headers = dict(rate_limit_headers or {})


class LimitlessRequestBudgetError(LimitlessAPIError):
    def __init__(self, retry_after_seconds: float) -> None:
        self.retry_after_seconds = retry_after_seconds
        super().__init__(
            "Limitless API local request budget exhausted; try again in "
            f"{max(1, ceil(retry_after_seconds))} seconds. Successful cached "
            "responses have been retained."
        )


async def _retry_after_request_budget(
    request: Callable[[], Awaitable[RequestResult]],
    *,
    action: str,
) -> RequestResult:
    while True:
        try:
            return await request()
        except LimitlessRequestBudgetError as exc:
            delay = max(1.0, exc.retry_after_seconds)
            logger.warning(
                "Local API request budget exhausted while %s; retrying in %.0f seconds",
                action,
                delay,
            )
            await asyncio.sleep(delay)


class LimitlessApiClient:
    def __init__(
        self,
        base_url: str = LIMITLESS_API_BASE_URL,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout: float = 10.0,
        cache: SQLiteCache | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._transport = transport
        self._timeout = timeout
        self.cache = cache
        self._network_lock = asyncio.Lock()

    async def get_tournaments(
        self,
        *,
        game: str | None = None,
        format: str | None = None,
        organizer_id: int | None = None,
        limit: int = 50,
        page: int = 1,
    ) -> list[dict[str, Any]]:
        if limit < 1:
            raise ValueError("limit must be greater than zero")
        if page < 1:
            raise ValueError("page must be greater than zero")

        params: dict[str, str | int] = {"limit": limit, "page": page}
        if game is not None:
            params["game"] = game
        if format is not None:
            params["format"] = format
        if organizer_id is not None:
            params["organizerId"] = organizer_id

        return await self._get_list(
            "/tournaments",
            params,
            cache_ttl_seconds=TOURNAMENT_LIST_CACHE_TTL_SECONDS,
        )

    async def get_tournament_standings(
        self, tournament_id: str
    ) -> list[dict[str, Any]]:
        if not tournament_id.strip():
            raise ValueError("tournament_id must not be empty")

        path = f"/tournaments/{quote(tournament_id, safe='')}/standings"
        cache_ttl_seconds = ACTIVE_STANDINGS_CACHE_TTL_SECONDS
        if self.cache is not None:
            scheduled_at = await self.cache.get_tournament_start(tournament_id)
            if (
                scheduled_at is not None
                and scheduled_at
                < datetime.now(timezone.utc).timestamp()
                - STANDINGS_HISTORICAL_AFTER_SECONDS
            ):
                cache_ttl_seconds = HISTORICAL_STANDINGS_CACHE_TTL_SECONDS
        return await self._get_list(
            path, cache_ttl_seconds=cache_ttl_seconds
        )

    async def get_tournament_decklists(
        self, tournament_id: str
    ) -> list[dict[str, Any]]:
        """Return player identity and available deck data from tournament standings.

        Players without any non-null deck data are omitted. Present deck fields,
        including null-valued fields alongside available data, are preserved.
        """
        standings = await self.get_tournament_standings(tournament_id)
        deck_fields = ("decklist", "deck", "decklists", "decks")
        decklist_records: list[dict[str, Any]] = []

        for standing in standings:
            if not any(
                standing.get(field) is not None for field in deck_fields
            ):
                continue

            record = {
                field: standing[field]
                for field in ("player", "name", *deck_fields)
                if field in standing
            }
            decklist_records.append(record)

        return decklist_records

    async def compare_tournament_decklists(
        self, *, tournament_ids: list[str], deck_id: str
    ) -> dict[str, Any]:
        """Compare card counts for one archetype across selected tournaments."""
        if not tournament_ids:
            raise ValueError("at least one tournament_id is required")
        if len(tournament_ids) > MAX_COMPARISON_TOURNAMENTS:
            raise ValueError(
                f"at most {MAX_COMPARISON_TOURNAMENTS} tournament_ids are allowed"
            )
        if any(not tournament_id.strip() for tournament_id in tournament_ids):
            raise ValueError("tournament_ids must not contain empty values")
        if len(set(tournament_ids)) != len(tournament_ids):
            raise ValueError("tournament_ids must not contain duplicates")
        if not deck_id.strip():
            raise ValueError("deck_id must not be empty")

        deck_name = deck_id
        deck_entries_found = 0
        decklists_without_card_data = 0
        deck_counters: list[Counter[CardKey]] = []
        card_details: dict[CardKey, dict[str, Any]] = {}

        for tournament_id in tournament_ids:
            standings = await self.get_tournament_standings(tournament_id)
            for standing in standings:
                for deck, decklist in self._get_decklist_slots(standing):
                    if not isinstance(deck, dict) or deck.get("id") != deck_id:
                        continue

                    deck_entries_found += 1
                    name = deck.get("name")
                    if isinstance(name, str) and name:
                        deck_name = name

                    card_counts = self._get_card_counts(decklist, card_details)
                    if not card_counts:
                        decklists_without_card_data += 1
                        continue
                    deck_counters.append(card_counts)

        card_totals: Counter[CardKey] = Counter()
        card_appearances: Counter[CardKey] = Counter()
        for card_counts in deck_counters:
            card_totals.update(card_counts)
            card_appearances.update(card_counts.keys())

        compared_count = len(deck_counters)
        cards: list[dict[str, Any]] = []
        for card_key, total_count in card_totals.items():
            details = card_details[card_key]
            present_counts = [
                counter[card_key]
                for counter in deck_counters
                if counter[card_key] > 0
            ]
            card_summary = self._card_output_fields(details)
            card_summary.update(
                {
                    "decklists_with_card": card_appearances[card_key],
                    "frequency": card_appearances[card_key] / compared_count,
                    "minimum_count": min(present_counts),
                    "maximum_count": max(present_counts),
                    "average_count": total_count / compared_count,
                }
            )
            cards.append(card_summary)
        cards.sort(
            key=lambda card: (
                -card["decklists_with_card"],
                -card["average_count"],
                card["name"].casefold(),
                str(card.get("set", "")).casefold(),
                str(card.get("number", "")).casefold(),
            )
        )

        common_cards: list[dict[str, Any]] = []
        for card_key in card_totals:
            if card_appearances[card_key] != compared_count or not compared_count:
                continue
            common_card = self._card_output_fields(card_details[card_key])
            common_card["minimum_count"] = min(
                counter[card_key] for counter in deck_counters
            )
            common_cards.append(common_card)
        common_cards.sort(key=lambda card: card["name"].casefold())

        return {
            "deck_id": deck_id,
            "deck_name": deck_name,
            "tournament_ids": tournament_ids,
            "deck_entries_found": deck_entries_found,
            "decklists_compared": compared_count,
            "decklists_without_card_data": decklists_without_card_data,
            "common_cards": common_cards,
            "cards": cards,
        }

    @staticmethod
    def _get_decklist_slots(
        standing: dict[str, Any],
    ) -> list[tuple[Any, Any]]:
        decks = standing.get("decks")
        decklists = standing.get("decklists")
        if isinstance(decks, Mapping) and decks:
            if isinstance(decklists, Mapping):
                return [
                    (deck, decklists.get(slot))
                    for slot, deck in decks.items()
                ]
            if isinstance(decklists, list):
                return [
                    (deck, decklists[index] if index < len(decklists) else None)
                    for index, deck in enumerate(decks.values())
                ]
            return [(deck, None) for deck in decks.values()]
        if isinstance(decks, list) and decks:
            if isinstance(decklists, list):
                return [
                    (deck, decklists[index] if index < len(decklists) else None)
                    for index, deck in enumerate(decks)
                ]
            return [(deck, None) for deck in decks]
        return [(standing.get("deck"), standing.get("decklist"))]

    @staticmethod
    def _get_card_counts(
        decklist: Any, card_details: dict[CardKey, dict[str, Any]]
    ) -> Counter[CardKey]:
        card_counts: Counter[CardKey] = Counter()

        def visit(value: Any) -> None:
            if isinstance(value, Mapping):
                name = value.get("name")
                if isinstance(name, str) and "count" in value:
                    count = value["count"]
                    if not isinstance(count, int) or isinstance(count, bool) or count < 1:
                        raise LimitlessAPIError(
                            "Limitless API returned a decklist with an invalid card count"
                        )
                    normalized_name = re.sub(r"\s+", " ", name).strip().casefold()
                    if not normalized_name:
                        raise LimitlessAPIError(
                            "Limitless API returned a decklist with an empty card name"
                        )
                    set_code = value.get("set")
                    card_number = value.get("number")
                    has_printing_id = (
                        isinstance(set_code, str)
                        and bool(set_code.strip())
                        and isinstance(card_number, (str, int))
                        and not isinstance(card_number, bool)
                        and bool(str(card_number).strip())
                    )
                    card_key = (
                        (
                            "printing",
                            set_code.strip().casefold(),
                            str(card_number).strip().casefold(),
                        )
                        if has_printing_id
                        else ("name", normalized_name, "")
                    )
                    details: dict[str, Any] = {"name": name.strip()}
                    if isinstance(set_code, str) and set_code.strip():
                        details["set"] = set_code.strip()
                    if isinstance(card_number, (str, int)) and not isinstance(
                        card_number, bool
                    ):
                        details["number"] = card_number
                    card_counts[card_key] += count
                    card_details.setdefault(card_key, details)
                    return

                for nested_value in value.values():
                    if isinstance(nested_value, (Mapping, list)):
                        visit(nested_value)
            elif isinstance(value, list):
                for item in value:
                    visit(item)

        visit(decklist)
        return card_counts

    @staticmethod
    def _card_output_fields(details: dict[str, Any]) -> dict[str, Any]:
        return {
            key: details[key]
            for key in ("name", "set", "number")
            if key in details
        }

    @staticmethod
    def _get_generic_card_counts(
        decklist: Any,
    ) -> tuple[
        Counter[str],
        dict[str, str],
        dict[str, Counter[CardKey]],
        dict[CardKey, dict[str, Any]],
    ]:
        printing_details: dict[CardKey, dict[str, Any]] = {}
        printing_counts = LimitlessApiClient._get_card_counts(
            decklist, printing_details
        )
        name_counts: Counter[str] = Counter()
        display_names: dict[str, str] = {}
        printing_counts_by_name: dict[str, Counter[CardKey]] = {}
        for printing_key, count in printing_counts.items():
            name = printing_details[printing_key]["name"]
            normalized_name = re.sub(r"\s+", " ", name).strip().casefold()
            name_counts[normalized_name] += count
            display_names.setdefault(normalized_name, name)
            printing_counts_by_name.setdefault(normalized_name, Counter())[
                printing_key
            ] += count
        return (
            name_counts,
            display_names,
            printing_counts_by_name,
            printing_details,
        )

    async def get_generic_archetype_decklist(
        self,
        *,
        deck_id: str,
        game: str = "PTCG",
        format: str | None = None,
        lookback_days: int = 7,
    ) -> dict[str, Any]:
        """Generate a 60-card PTCG list from matching recent tournament lists."""
        if not game.strip():
            raise ValueError("game must not be empty")
        if game != "PTCG":
            raise ValueError(
                "get_generic_archetype_decklist currently supports PTCG only"
            )
        if not deck_id.strip():
            raise ValueError("deck_id must not be empty")
        if (
            not isinstance(lookback_days, int)
            or isinstance(lookback_days, bool)
            or not 1 <= lookback_days <= MAX_GENERIC_DECKLIST_LOOKBACK_DAYS
        ):
            raise ValueError(
                "lookback_days must be between 1 and "
                f"{MAX_GENERIC_DECKLIST_LOOKBACK_DAYS}"
            )

        window_end = datetime.now(timezone.utc)
        window_start = window_end - timedelta(days=lookback_days)
        tournaments = await self._get_tournaments_in_window(
            game=game,
            format=format,
            window_start=window_start,
            window_end=window_end,
        )

        deck_name = deck_id
        deck_entries_found = 0
        decklists_without_card_data = 0
        decklists_not_60_cards = 0
        invalid_decklist_card_totals: Counter[int] = Counter()
        tournaments_with_standings = 0
        tournaments_with_matching_decks: set[str] = set()
        deck_counters: list[Counter[str]] = []
        display_names: dict[str, str] = {}
        printing_totals: dict[str, Counter[CardKey]] = {}
        printing_appearances: dict[str, Counter[CardKey]] = {}
        printing_details: dict[CardKey, dict[str, Any]] = {}

        for tournament in tournaments:
            tournament_id = tournament.get("id")
            if not isinstance(tournament_id, str) or not tournament_id:
                raise LimitlessAPIError(
                    "Limitless API returned a tournament without an ID"
                )

            standings = await self.get_tournament_standings(tournament_id)
            if standings:
                tournaments_with_standings += 1

            for standing in standings:
                for deck, decklist in self._get_decklist_slots(standing):
                    if not isinstance(deck, dict) or deck.get("id") != deck_id:
                        continue

                    deck_entries_found += 1
                    tournaments_with_matching_decks.add(tournament_id)
                    name = deck.get("name")
                    if isinstance(name, str) and name:
                        deck_name = name

                    (
                        card_counts,
                        names,
                        card_printings,
                        details,
                    ) = self._get_generic_card_counts(decklist)
                    if not card_counts:
                        decklists_without_card_data += 1
                        continue
                    card_total = sum(card_counts.values())
                    if card_total != PTCG_DECK_SIZE:
                        decklists_not_60_cards += 1
                        invalid_decklist_card_totals[card_total] += 1
                        continue
                    deck_counters.append(card_counts)
                    printing_details.update(details)
                    display_names.update(
                        {
                            key: display_names.get(key, value)
                            for key, value in names.items()
                        }
                    )
                    for card_name, card_printing_counts in card_printings.items():
                        totals = printing_totals.setdefault(card_name, Counter())
                        appearances = printing_appearances.setdefault(
                            card_name, Counter()
                        )
                        totals.update(card_printing_counts)
                        appearances.update(card_printing_counts.keys())

        compared_count = len(deck_counters)
        card_totals: Counter[str] = Counter()
        card_appearances: Counter[str] = Counter()
        for card_counts in deck_counters:
            card_totals.update(card_counts)
            card_appearances.update(card_counts.keys())

        generated_counts: dict[str, int] = {}
        if compared_count:
            for card_name, total_count in card_totals.items():
                generated_counts[card_name] = total_count // compared_count
            remaining_cards = PTCG_DECK_SIZE - sum(generated_counts.values())
            rounding_order = sorted(
                card_totals,
                key=lambda card_name: (
                    -(card_totals[card_name] % compared_count),
                    -card_appearances[card_name],
                    -card_totals[card_name],
                    card_name,
                ),
            )
            for card_name in rounding_order[:remaining_cards]:
                generated_counts[card_name] += 1

        cards = []
        for card_name in generated_counts:
            card_printing_totals = printing_totals[card_name]
            card_printing_appearances = printing_appearances[card_name]
            printing_generated_counts = {
                printing_key: total_count // compared_count
                for printing_key, total_count in card_printing_totals.items()
            }
            remaining_printings = generated_counts[card_name] - sum(
                printing_generated_counts.values()
            )
            printing_rounding_order = sorted(
                card_printing_totals,
                key=lambda printing_key: (
                    -(card_printing_totals[printing_key] % compared_count),
                    -card_printing_appearances[printing_key],
                    -card_printing_totals[printing_key],
                    str(printing_details[printing_key].get("set", "")).casefold(),
                    str(printing_details[printing_key].get("number", "")).casefold(),
                ),
            )
            for printing_key in printing_rounding_order[:remaining_printings]:
                printing_generated_counts[printing_key] += 1

            printings = []
            for printing_key, total_count in card_printing_totals.items():
                details = printing_details[printing_key]
                printing = {
                    key: details[key] for key in ("set", "number") if key in details
                }
                printing.update(
                    {
                        "printing_id_available": (
                            "set" in details and "number" in details
                        ),
                        "count": printing_generated_counts[printing_key],
                        "average_count": total_count / compared_count,
                        "decklists_with_card": card_printing_appearances[printing_key],
                        "frequency": (
                            card_printing_appearances[printing_key] / compared_count
                        ),
                    }
                )
                printings.append(printing)
            printings.sort(
                key=lambda printing: (
                    -printing["count"],
                    str(printing.get("set", "")).casefold(),
                    str(printing.get("number", "")).casefold(),
                )
            )
            cards.append(
                {
                    "name": display_names[card_name],
                    "count": generated_counts[card_name],
                    "average_count": card_totals[card_name] / compared_count,
                    "decklists_with_card": card_appearances[card_name],
                    "frequency": card_appearances[card_name] / compared_count,
                    "printings": printings,
                }
            )
        cards.sort(
            key=lambda card: (
                -card["count"],
                -card["frequency"],
                -card["average_count"],
                card["name"].casefold(),
            )
        )
        generated_card_count = sum(card["count"] for card in cards)
        if compared_count and generated_card_count != PTCG_DECK_SIZE:
            raise RuntimeError("Generated PTCG decklist does not contain 60 cards")

        return {
            "game": game,
            "format": format,
            "deck_id": deck_id,
            "deck_name": deck_name,
            "lookback_days": lookback_days,
            "window_start": window_start.isoformat(),
            "window_end": window_end.isoformat(),
            "tournaments_considered": len(tournaments),
            "tournaments_with_standings": tournaments_with_standings,
            "tournaments_with_matching_decks": len(
                tournaments_with_matching_decks
            ),
            "deck_entries_found": deck_entries_found,
            "decklists_compared": compared_count,
            "decklists_without_card_data": decklists_without_card_data,
            "decklists_not_60_cards": decklists_not_60_cards,
            "invalid_decklist_card_totals": {
                str(total): count
                for total, count in sorted(invalid_decklist_card_totals.items())
            },
            "generated": compared_count > 0,
            "target_card_count": PTCG_DECK_SIZE,
            "generated_card_count": generated_card_count,
            "rounding_method": "largest_remainder",
            "cards_grouped_by": "normalized card name; reprints merged",
            "legality_checked": False,
            "cards": cards,
        }

    async def _get_tournaments_in_window(
        self,
        *,
        game: str,
        format: str | None,
        window_start: datetime,
        window_end: datetime,
    ) -> list[dict[str, Any]]:
        page = 1
        page_size = 50
        tournaments: list[dict[str, Any]] = []

        while True:
            page_tournaments = await self.get_tournaments(
                game=game,
                format=format,
                limit=page_size,
                page=page,
            )
            if not page_tournaments:
                break

            dated_tournaments = [
                (tournament, self._parse_tournament_date(tournament))
                for tournament in page_tournaments
            ]
            tournaments.extend(
                tournament
                for tournament, tournament_date in dated_tournaments
                if window_start <= tournament_date <= window_end
            )

            if (
                len(page_tournaments) < page_size
                or min(date for _, date in dated_tournaments) < window_start
            ):
                break
            page += 1

        return tournaments

    async def get_most_popular_decks(
        self, *, game: str, format: str | None = None
    ) -> dict[str, Any]:
        """Rank categorized deck entries from tournaments started within seven days.

        Fetching standings for every matching tournament can require many
        requests and may take time for games with high tournament volume.
        """
        if not game.strip():
            raise ValueError("game must not be empty")

        window_end = datetime.now(timezone.utc)
        window_start = window_end - timedelta(days=7)
        tournaments = await self._get_tournaments_in_window(
            game=game,
            format=format,
            window_start=window_start,
            window_end=window_end,
        )

        rankings: dict[str, dict[str, Any]] = {}
        tournaments_with_standings = 0
        player_entries_with_deck = 0
        player_entries_without_deck = 0
        deck_entries_counted = 0

        for tournament in tournaments:
            tournament_id = tournament.get("id")
            if not isinstance(tournament_id, str) or not tournament_id:
                raise LimitlessAPIError(
                    "Limitless API returned a tournament without an ID"
                )

            standings = await self.get_tournament_standings(tournament_id)
            if standings:
                tournaments_with_standings += 1

            for standing in standings:
                deck_values = self._get_deck_values(standing)
                categorized_decks = [
                    deck
                    for deck in deck_values
                    if isinstance(deck, dict)
                    and isinstance(deck.get("id"), str)
                    and deck["id"]
                ]
                if not categorized_decks:
                    player_entries_without_deck += 1
                    continue

                player_entries_with_deck += 1
                for deck in categorized_decks:
                    deck_id = deck["id"]
                    name = deck.get("name")
                    if not isinstance(name, str) or not name:
                        name = deck_id

                    aggregate = rankings.setdefault(
                        deck_id,
                        {
                            "deck_id": deck_id,
                            "name": name,
                            "deck_entries": 0,
                            "tournament_ids": set(),
                        },
                    )
                    aggregate["deck_entries"] += 1
                    aggregate["tournament_ids"].add(tournament_id)
                    deck_entries_counted += 1

        sorted_rankings = sorted(
            rankings.values(),
            key=lambda item: (
                -item["deck_entries"],
                item["name"].casefold(),
                item["deck_id"],
            ),
        )
        return {
            "game": game,
            "format": format,
            "window_start": window_start.isoformat(),
            "window_end": window_end.isoformat(),
            "tournaments_considered": len(tournaments),
            "tournaments_with_standings": tournaments_with_standings,
            "player_entries_with_deck": player_entries_with_deck,
            "player_entries_without_deck": player_entries_without_deck,
            "deck_entries_counted": deck_entries_counted,
            "rankings": [
                {
                    "deck_id": item["deck_id"],
                    "name": item["name"],
                    "deck_entries": item["deck_entries"],
                    "tournaments": len(item["tournament_ids"]),
                }
                for item in sorted_rankings
            ],
        }

    async def get_cache_status(self) -> dict[str, Any]:
        if self.cache is None:
            return {"enabled": False}
        return await self.cache.get_status()

    async def warm_tournament_cache(
        self, *, lookback_days: int = 7
    ) -> dict[str, Any]:
        """Fetch standings for PTCG tournaments in a recent date window.

        Local request-budget exhaustion is handled by waiting for the shared
        budget window to reset. Each response keeps its normal cache TTL.
        """
        if (
            not isinstance(lookback_days, int)
            or isinstance(lookback_days, bool)
            or not 1 <= lookback_days <= MAX_GENERIC_DECKLIST_LOOKBACK_DAYS
        ):
            raise ValueError(
                "lookback_days must be between 1 and "
                f"{MAX_GENERIC_DECKLIST_LOOKBACK_DAYS}"
            )

        window_end = datetime.now(timezone.utc)
        window_start = window_end - timedelta(days=lookback_days)
        page = 1
        page_size = 50
        tournaments: list[dict[str, Any]] = []

        while True:
            page_tournaments = await _retry_after_request_budget(
                lambda: self.get_tournaments(
                    game="PTCG",
                    limit=page_size,
                    page=page,
                ),
                action=f"fetching the PTCG tournament list page {page}",
            )
            if not page_tournaments:
                break

            dated_tournaments = [
                (tournament, self._parse_tournament_date(tournament))
                for tournament in page_tournaments
            ]
            tournaments.extend(
                tournament
                for tournament, tournament_date in dated_tournaments
                if window_start <= tournament_date <= window_end
            )
            if (
                len(page_tournaments) < page_size
                or min(date for _, date in dated_tournaments) < window_start
            ):
                break
            page += 1

        logger.info(
            "Found %d PTCG tournaments in the last %d days; warming standings",
            len(tournaments),
            lookback_days,
        )
        tournaments_with_standings = 0
        tournaments_with_empty_standings = 0

        for index, tournament in enumerate(tournaments, start=1):
            tournament_id = tournament.get("id")
            if not isinstance(tournament_id, str) or not tournament_id:
                raise LimitlessAPIError(
                    "Limitless API returned a tournament without an ID"
                )

            standings = await _retry_after_request_budget(
                lambda: self.get_tournament_standings(tournament_id),
                action=f"fetching standings for tournament {tournament_id}",
            )
            if standings:
                tournaments_with_standings += 1
            else:
                tournaments_with_empty_standings += 1
            logger.info(
                "Processed tournament %d/%d: %s (%s)",
                index,
                len(tournaments),
                tournament.get("name", tournament_id),
                tournament_id,
            )

        return {
            "game": "PTCG",
            "lookback_days": lookback_days,
            "window_start": window_start.isoformat(),
            "window_end": window_end.isoformat(),
            "tournaments_considered": len(tournaments),
            "tournaments_processed": len(tournaments),
            "tournaments_with_standings": tournaments_with_standings,
            "tournaments_with_empty_standings": tournaments_with_empty_standings,
        }

    @staticmethod
    def _parse_tournament_date(tournament: dict[str, Any]) -> datetime:
        tournament_date = tournament.get("date")
        if not isinstance(tournament_date, str):
            raise LimitlessAPIError(
                "Limitless API returned a tournament without a valid date"
            )

        try:
            parsed_date = datetime.fromisoformat(
                tournament_date.replace("Z", "+00:00")
            )
        except ValueError as exc:
            raise LimitlessAPIError(
                "Limitless API returned a tournament with an invalid date"
            ) from exc

        if parsed_date.tzinfo is None:
            parsed_date = parsed_date.replace(tzinfo=timezone.utc)
        return parsed_date.astimezone(timezone.utc)

    @staticmethod
    def _get_deck_values(standing: dict[str, Any]) -> list[Any]:
        multi_decks = standing.get("decks")
        if isinstance(multi_decks, dict) and multi_decks:
            return list(multi_decks.values())
        if isinstance(multi_decks, list) and multi_decks:
            return multi_decks

        deck = standing.get("deck")
        if isinstance(deck, dict):
            return [deck]
        return []

    async def _get_list(
        self,
        path: str,
        params: Mapping[str, str | int] | None = None,
        *,
        cache_ttl_seconds: int | None = None,
    ) -> list[dict[str, Any]]:
        cache_key = (
            self.cache.make_key(path, params)
            if self.cache is not None and cache_ttl_seconds is not None
            else None
        )
        if self.cache is not None and cache_key is not None:
            entry = await self.cache.get(cache_key)
            if entry is not None:
                return entry.payload

            async with self._network_lock:
                entry = await self.cache.get(cache_key)
                if entry is not None:
                    return entry.payload
                return await self._fetch_list(
                    path,
                    params,
                    cache_key=cache_key,
                    cache_ttl_seconds=cache_ttl_seconds,
                )

        return await self._fetch_list(path, params)

    async def _fetch_list(
        self,
        path: str,
        params: Mapping[str, str | int] | None = None,
        *,
        cache_key: str | None = None,
        cache_ttl_seconds: int | None = None,
    ) -> list[dict[str, Any]]:
        if self.cache is not None and cache_key is not None:
            try:
                await self.cache.acquire_request_slot()
            except CacheRequestBudgetExceeded as exc:
                raise LimitlessRequestBudgetError(
                    exc.retry_after_seconds
                ) from exc

        try:
            async with httpx.AsyncClient(
                base_url=self._base_url,
                timeout=self._timeout,
                transport=self._transport,
            ) as client:
                response = await client.get(path, params=params)
                response.raise_for_status()
                data = response.json()
        except httpx.HTTPStatusError as exc:
            rate_limit_headers = {
                name: value
                for name, value in exc.response.headers.items()
                if "rate" in name.casefold()
                or name.casefold() == "retry-after"
            }
            if (
                self.cache is not None
                and exc.response.status_code == 429
            ):
                retry_after = self._get_retry_after_seconds(
                    exc.response.headers
                )
                if retry_after is not None:
                    await self.cache.defer_requests(retry_after)
            message = (
                f"Limitless API returned HTTP {exc.response.status_code}"
            )
            if rate_limit_headers:
                details = ", ".join(
                    f"{name}: {value}"
                    for name, value in rate_limit_headers.items()
                )
                message = f"{message} (rate-limit headers: {details})"
            raise LimitlessAPIError(
                message,
                status_code=exc.response.status_code,
                rate_limit_headers=rate_limit_headers,
            ) from exc
        except httpx.RequestError as exc:
            raise LimitlessAPIError("Request to Limitless API failed") from exc
        except json.JSONDecodeError as exc:
            raise LimitlessAPIError("Limitless API returned invalid JSON") from exc

        if not isinstance(data, list) or not all(
            isinstance(item, dict) for item in data
        ):
            raise LimitlessAPIError(
                f"Limitless API returned an invalid response for {path}"
            )

        if (
            self.cache is not None
            and cache_key is not None
            and cache_ttl_seconds is not None
        ):
            await self.cache.put(
                cache_key,
                path,
                data,
                ttl_seconds=cache_ttl_seconds,
            )
        return data

    @staticmethod
    def _get_retry_after_seconds(headers: Mapping[str, str]) -> float | None:
        retry_after = headers.get("retry-after")
        if retry_after is not None:
            try:
                return max(0.0, float(retry_after))
            except ValueError:
                try:
                    retry_at = parsedate_to_datetime(retry_after)
                except (TypeError, ValueError, OverflowError):
                    retry_at = None
                if retry_at is not None:
                    if retry_at.tzinfo is None:
                        retry_at = retry_at.replace(tzinfo=timezone.utc)
                    return max(
                        0.0,
                        (
                            retry_at - datetime.now(timezone.utc)
                        ).total_seconds(),
                    )

        for header_name, header_value in headers.items():
            if "rate" not in header_name.casefold():
                continue
            match = re.search(r"(?:^|;)\s*t=(\d+)", header_value)
            if match:
                return float(match.group(1))
        return None
