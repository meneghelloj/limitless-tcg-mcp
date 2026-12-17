from __future__ import annotations

import re
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urlencode

import httpx

LIMITLESS_TCG_BASE_URL = "https://limitlesstcg.com"
MAX_IN_PERSON_DECKLISTS = 50
DEFAULT_IN_PERSON_DECKLISTS = 20
IN_PERSON_TOURNAMENT_TYPES = (
    "regional",
    "international",
    "worlds",
    "special",
    "national",
    "cl",
    "rl",
    "pbl",
    "mbl",
    "invitational",
)
_USER_AGENT = "limitless-tcg-mcp/0.1"


class LimitlessScraperError(RuntimeError):
    """Raised when a Limitless TCG page cannot be fetched or parsed."""


class _DeckResultsParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.archetype_name = ""
        self.has_results_table = False
        self.entries: list[dict[str, Any]] = []
        self._in_name_heading = False
        self._name_parts: list[str] = []
        self._in_row = False
        self._cells: list[dict[str, Any]] = []
        self._cell: dict[str, Any] | None = None
        self._link: dict[str, Any] | None = None
        self._current_tournament: str | None = None
        self._current_tournament_id: str | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = dict(attrs)
        classes = set((attributes.get("class") or "").split())

        if tag == "h1" and "name" in classes:
            self._in_name_heading = True
        elif tag == "table" and "data-table" in classes:
            self.has_results_table = True
        elif tag == "tr":
            self._in_row = True
            self._cells = []
        elif tag in {"td", "th"} and self._in_row:
            self._cell = {"text": [], "links": [], "images": []}
            self._cells.append(self._cell)
        elif tag == "a" and self._cell is not None:
            self._link = {"href": attributes.get("href", ""), "text": []}
        elif tag == "img" and self._cell is not None:
            alt = attributes.get("alt")
            if alt:
                self._cell["images"].append(alt)

    def handle_data(self, data: str) -> None:
        if self._in_name_heading:
            self._name_parts.append(data)
        if self._cell is not None:
            self._cell["text"].append(data)
        if self._link is not None:
            self._link["text"].append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag == "h1" and self._in_name_heading:
            self._in_name_heading = False
            self.archetype_name = _clean_text(" ".join(self._name_parts))
        elif tag == "a" and self._link is not None:
            self._link["text"] = _clean_text(" ".join(self._link["text"]))
            if self._cell is not None:
                self._cell["links"].append(self._link)
            self._link = None
        elif tag in {"td", "th"}:
            self._cell = None
        elif tag == "tr" and self._in_row:
            self._process_row()
            self._in_row = False
            self._cells = []
            self._cell = None

    def _process_row(self) -> None:
        links = [link for cell in self._cells for link in cell["links"]]
        tournament_link = next(
            (link for link in links if re.fullmatch(r"/tournaments/\d+", link["href"])),
            None,
        )
        if tournament_link is not None:
            self._current_tournament = tournament_link["text"]
            self._current_tournament_id = tournament_link["href"].rsplit("/", 1)[-1]
            return

        decklist_link = next(
            (link for link in links if re.fullmatch(r"/decks/list/\d+", link["href"])),
            None,
        )
        player_link = next(
            (link for link in links if re.fullmatch(r"/players/\d+", link["href"])),
            None,
        )
        if decklist_link is None or player_link is None:
            return

        decklist_id = decklist_link["href"].rsplit("/", 1)[-1]
        player_id = player_link["href"].rsplit("/", 1)[-1]
        placing = (
            _clean_text(" ".join(self._cells[1]["text"]))
            if len(self._cells) > 1
            else ""
        )
        formats = self._cells[0]["images"] if self._cells else []
        entry: dict[str, Any] = {
            "decklist_id": decklist_id,
            "player_id": player_id,
            "player_name": player_link["text"],
            "placing": placing,
            "tournament": self._current_tournament,
            "tournament_id": self._current_tournament_id,
        }
        if formats:
            entry["format"] = formats[0]
        self.entries.append(entry)


class _DeckProfileParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.archetype_name = ""
        self.total_prize_money: int | None = None
        self.total_points: int | None = None
        self.regional_top_8: dict[str, int] | None = None
        self.international_top_8: dict[str, int] | None = None
        self.core_cards_format: str | None = None
        self.core_cards: list[dict[str, Any]] = []
        self.variants: list[dict[str, str]] = []
        self.error: str | None = None
        self._stats_depth = 0
        self._stats_parts: list[str] = []
        self._in_name_heading = False
        self._name_parts: list[str] = []
        self._in_core_heading = False
        self._core_heading_parts: list[str] = []
        self._in_variants = False
        self._variant: dict[str, Any] | None = None
        self._core_card: dict[str, Any] | None = None
        self._core_card_depth = 0
        self._in_core_card_details = False
        self._core_card_detail_parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = dict(attrs)
        classes = set((attributes.get("class") or "").split())

        if tag == "h1" and "name" in classes:
            self._in_name_heading = True
        elif tag == "h2":
            self._in_core_heading = True
            self._core_heading_parts = []

        if tag == "div":
            if self._core_card is not None:
                self._core_card_depth += 1
            elif self._stats_depth:
                self._stats_depth += 1
            elif "stats" in classes:
                self._stats_depth = 1
                self._stats_parts = []
            elif "core-card" in classes:
                self._core_card = {}
                self._core_card_depth = 1

        if tag == "select" and attributes.get("id") == "variant-select":
            self._in_variants = True
        elif tag == "option" and self._in_variants:
            self._variant = {
                "id": attributes.get("value", ""),
                "name_parts": [],
            }

        if self._core_card is not None:
            if tag == "img":
                card_set = attributes.get("data-set")
                card_number = attributes.get("data-number")
                alt = attributes.get("alt", "")
                if card_set is None or card_number is None:
                    match = re.fullmatch(r"([A-Z0-9]+)\s+#(\d+)", alt)
                    if match is not None:
                        card_set, card_number = match.groups()
                if card_set is not None:
                    self._core_card["set"] = card_set
                if card_number is not None:
                    self._core_card["number"] = card_number
                if alt:
                    self._core_card["card"] = alt
            elif tag == "span" and "share" in classes:
                self._core_card["details"] = attributes.get("data-tooltip", "")
                self._in_core_card_details = True
                self._core_card_detail_parts = []

    def handle_data(self, data: str) -> None:
        if self._in_name_heading:
            self._name_parts.append(data)
        if self._stats_depth:
            self._stats_parts.append(data)
        if self._in_core_heading:
            self._core_heading_parts.append(data)
        if self._variant is not None:
            self._variant["name_parts"].append(data)
        if self._in_core_card_details:
            self._core_card_detail_parts.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag == "h1" and self._in_name_heading:
            self._in_name_heading = False
            self.archetype_name = _clean_text(" ".join(self._name_parts))
        elif tag == "h2" and self._in_core_heading:
            heading = _clean_text(" ".join(self._core_heading_parts))
            match = re.search(r"Core Cards\s*\(([^)]+)\)", heading)
            if match is not None:
                self.core_cards_format = match.group(1)
            self._in_core_heading = False
        elif tag == "option" and self._variant is not None:
            variant_id = self._variant["id"]
            variant_name = _clean_text(" ".join(self._variant["name_parts"]))
            if variant_id and variant_id != "null" and variant_name:
                self.variants.append({"id": variant_id, "name": variant_name})
            self._variant = None
        elif tag == "select" and self._in_variants:
            self._in_variants = False
        elif tag == "span" and self._in_core_card_details:
            if self._core_card is not None:
                details = _clean_text(" ".join(self._core_card_detail_parts))
                match = re.fullmatch(r"(\d+)\s+in\s+([\d.]+)%", details)
                if match is None:
                    self.error = "a core card frequency was not recognized"
                else:
                    self._core_card["count"] = int(match.group(1))
                    self._core_card["frequency_percent"] = float(match.group(2))
                    self._core_card["details"] = _clean_text(
                        str(self._core_card.get("details", ""))
                    )
            self._in_core_card_details = False
        elif tag == "div":
            if self._core_card is not None:
                self._core_card_depth -= 1
                if self._core_card_depth == 0:
                    self._finish_core_card()
            elif self._stats_depth:
                self._stats_depth -= 1
                if self._stats_depth == 0:
                    self._parse_stats()

    def _parse_stats(self) -> None:
        stats = _clean_text(" ".join(self._stats_parts))
        totals_match = re.search(
            r"Totals:\s*([\d,]+)\$\s*\|\s*([\d,]+)\s*Points",
            stats,
        )
        if totals_match is None:
            self.error = "archetype totals were not found"
        else:
            self.total_prize_money = int(totals_match.group(1).replace(",", ""))
            self.total_points = int(totals_match.group(2).replace(",", ""))

        self.regional_top_8 = self._parse_top_8(stats, "Regional")
        self.international_top_8 = self._parse_top_8(stats, "International")

    @staticmethod
    def _parse_top_8(stats: str, label: str) -> dict[str, int] | None:
        match = re.search(
            rf"{label} Top 8:\s*([\d,]+)\s*,\s*including\s*([\d,]+)\s*wins",
            stats,
        )
        if match is None:
            return None
        return {
            "finishes": int(match.group(1).replace(",", "")),
            "wins": int(match.group(2).replace(",", "")),
        }

    def _finish_core_card(self) -> None:
        card = self._core_card
        self._core_card = None
        if card is None:
            return
        if (
            not isinstance(card.get("card"), str)
            or not isinstance(card.get("set"), str)
            or not isinstance(card.get("number"), str)
            or not isinstance(card.get("count"), int)
            or not isinstance(card.get("frequency_percent"), float)
        ):
            self.error = "a core card was missing card or frequency details"
            return
        self.core_cards.append(card)


class _DecklistParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.deck_name: str | None = None
        self.cards: list[dict[str, Any]] = []
        self._card: dict[str, Any] | None = None
        self._card_depth = 0
        self._in_card_count = False
        self._count_parts: list[str] = []
        self.error: str | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = dict(attrs)
        classes = set((attributes.get("class") or "").split())

        if tag == "div":
            if self._card is not None:
                self._card_depth += 1
            elif "decklist" in classes and self.deck_name is None:
                self.deck_name = attributes.get("data-title")
            elif "decklist-card" in classes:
                self._card = {
                    "name": attributes.get("data-name"),
                    "set": attributes.get("data-set"),
                    "number": attributes.get("data-number"),
                }
                self._card_depth = 1
        elif tag == "span" and "card-count" in classes and self._card is not None:
            self._in_card_count = True
            self._count_parts = []

    def handle_data(self, data: str) -> None:
        if self._in_card_count:
            self._count_parts.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag == "span" and self._in_card_count:
            try:
                count = int("".join(self._count_parts).strip())
            except ValueError:
                self.error = "a card count was not an integer"
            else:
                if self._card is not None:
                    self._card["count"] = count
            self._in_card_count = False
        elif tag == "div" and self._card is not None:
            self._card_depth -= 1
            if self._card_depth:
                return
            card = self._card
            self._card = None
            if not isinstance(card.get("name"), str) or not card["name"]:
                self.error = "a card was missing its name"
            elif not isinstance(card.get("count"), int) or card["count"] < 1:
                self.error = "a card was missing a positive count"
            else:
                self.cards.append(
                    {key: value for key, value in card.items() if value is not None}
                )


def _clean_text(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip()


class LimitlessDeckScraper:
    def __init__(
        self,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout: float = 10.0,
    ) -> None:
        self._transport = transport
        self._timeout = timeout

    async def get_in_person_archetype_profile(
        self,
        *,
        archetype_id: int,
    ) -> dict[str, Any]:
        self._validate_id(archetype_id, "archetype_id")
        async with self._new_client() as client:
            parser = await self._parse_profile(client, archetype_id)
        return {
            "archetype_id": archetype_id,
            "archetype_name": parser.archetype_name,
            "url": f"{LIMITLESS_TCG_BASE_URL}/decks/{archetype_id}",
            "profile": self._profile_data(parser),
        }

    async def get_in_person_archetype_results(
        self,
        *,
        archetype_id: int,
        limit: int = DEFAULT_IN_PERSON_DECKLISTS,
    ) -> dict[str, Any]:
        self._validate_id(archetype_id, "archetype_id")
        self._validate_limit(limit)
        async with self._new_client() as client:
            parser = await self._parse_results(client, archetype_id)

        type_filter = ",".join(IN_PERSON_TOURNAMENT_TYPES)
        results_path = f"/decks/{archetype_id}/results"
        results = [
            {
                **entry,
                "url": (f"{LIMITLESS_TCG_BASE_URL}/decks/list/{entry['decklist_id']}"),
            }
            for entry in parser.entries[:limit]
        ]
        return {
            "archetype_id": archetype_id,
            "archetype_name": parser.archetype_name,
            "source_url": (
                f"{LIMITLESS_TCG_BASE_URL}{results_path}?"
                f"{urlencode({'type': type_filter})}"
            ),
            "tournament_types": list(IN_PERSON_TOURNAMENT_TYPES),
            "results_found": len(parser.entries),
            "results_returned": len(results),
            "limit": limit,
            "results": results,
        }

    async def get_in_person_decklist(
        self,
        *,
        decklist_id: str,
    ) -> dict[str, Any]:
        self._validate_decklist_id(decklist_id)
        async with self._new_client() as client:
            decklist = await self._parse_decklist(client, decklist_id)
        return {
            "decklist_id": decklist_id,
            "url": f"{LIMITLESS_TCG_BASE_URL}/decks/list/{decklist_id}",
            **decklist,
        }

    async def get_in_person_archetype_decklists(
        self,
        *,
        archetype_id: int,
        limit: int = DEFAULT_IN_PERSON_DECKLISTS,
    ) -> dict[str, Any]:
        self._validate_id(archetype_id, "archetype_id")
        self._validate_limit(limit)
        async with self._new_client() as client:
            profile_path = f"/decks/{archetype_id}"
            profile_parser = await self._parse_profile(client, archetype_id)
            results_path = f"/decks/{archetype_id}/results"
            type_filter = ",".join(IN_PERSON_TOURNAMENT_TYPES)
            results_parser = await self._parse_results(client, archetype_id)
            if results_parser.archetype_name != profile_parser.archetype_name:
                raise LimitlessScraperError(
                    "Limitless TCG archetype profile and results pages do not match"
                )

            selected_entries = results_parser.entries[:limit]
            fetched_decklists: dict[str, dict[str, Any]] = {}
            decklists: list[dict[str, Any]] = []
            for entry in selected_entries:
                decklist_id = entry["decklist_id"]
                if decklist_id not in fetched_decklists:
                    fetched_decklists[decklist_id] = await self._parse_decklist(
                        client,
                        decklist_id,
                    )

                decklists.append(
                    {
                        **entry,
                        "url": (f"{LIMITLESS_TCG_BASE_URL}/decks/list/{decklist_id}"),
                        **fetched_decklists[decklist_id],
                    }
                )

        return {
            "source": "Limitless TCG in-person archetype profile and results",
            "profile_url": f"{LIMITLESS_TCG_BASE_URL}{profile_path}",
            "source_url": (
                f"{LIMITLESS_TCG_BASE_URL}{results_path}?"
                f"{urlencode({'type': type_filter})}"
            ),
            "tournament_types": list(IN_PERSON_TOURNAMENT_TYPES),
            "archetype_id": archetype_id,
            "archetype_name": results_parser.archetype_name,
            "profile": self._profile_data(profile_parser),
            "decklist_entries_found": len(results_parser.entries),
            "decklist_entries_returned": len(decklists),
            "unique_decklists_fetched": len(fetched_decklists),
            "limit": limit,
            "decklists": decklists,
        }

    def _new_client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url=LIMITLESS_TCG_BASE_URL,
            headers={"User-Agent": _USER_AGENT},
            timeout=self._timeout,
            transport=self._transport,
        )

    @staticmethod
    def _validate_id(value: int, name: str) -> None:
        if not isinstance(value, int) or isinstance(value, bool) or value < 1:
            raise ValueError(f"{name} must be a positive integer")

    @staticmethod
    def _validate_limit(limit: int) -> None:
        if (
            not isinstance(limit, int)
            or isinstance(limit, bool)
            or not 1 <= limit <= MAX_IN_PERSON_DECKLISTS
        ):
            raise ValueError(f"limit must be between 1 and {MAX_IN_PERSON_DECKLISTS}")

    @staticmethod
    def _validate_decklist_id(decklist_id: str) -> None:
        if (
            not isinstance(decklist_id, str)
            or re.fullmatch(r"[0-9]+", decklist_id) is None
            or int(decklist_id) < 1
        ):
            raise ValueError("decklist_id must be a positive numeric string")

    async def _parse_profile(
        self,
        client: httpx.AsyncClient,
        archetype_id: int,
    ) -> _DeckProfileParser:
        html = await self._fetch(client, f"/decks/{archetype_id}")
        parser = _DeckProfileParser()
        parser.feed(html)
        parser.close()
        if (
            not parser.archetype_name
            or parser.total_prize_money is None
            or parser.total_points is None
            or parser.error is not None
        ):
            detail = parser.error or "archetype profile data was not found"
            raise LimitlessScraperError(
                f"Limitless TCG archetype profile structure is not recognized: {detail}"
            )
        return parser

    async def _parse_results(
        self,
        client: httpx.AsyncClient,
        archetype_id: int,
    ) -> _DeckResultsParser:
        type_filter = ",".join(IN_PERSON_TOURNAMENT_TYPES)
        html = await self._fetch(
            client,
            f"/decks/{archetype_id}/results",
            params={"type": type_filter},
        )
        parser = _DeckResultsParser()
        parser.feed(html)
        parser.close()
        if not parser.archetype_name or not parser.has_results_table:
            raise LimitlessScraperError(
                "Limitless TCG archetype page structure is not recognized"
            )
        return parser

    async def _parse_decklist(
        self,
        client: httpx.AsyncClient,
        decklist_id: str,
    ) -> dict[str, Any]:
        html = await self._fetch(client, f"/decks/list/{decklist_id}")
        parser = _DecklistParser()
        parser.feed(html)
        parser.close()
        if parser.error is not None or not parser.deck_name or not parser.cards:
            detail = parser.error or "deck cards were not found"
            raise LimitlessScraperError(
                f"Limitless TCG decklist page structure is not recognized: {detail}"
            )
        return {"deck_name": parser.deck_name, "cards": parser.cards}

    @staticmethod
    def _profile_data(parser: _DeckProfileParser) -> dict[str, Any]:
        return {
            "total_prize_money": parser.total_prize_money,
            "total_points": parser.total_points,
            "regional_top_8": parser.regional_top_8,
            "international_top_8": parser.international_top_8,
            "core_cards_format": parser.core_cards_format,
            "core_cards": parser.core_cards,
            "variants": parser.variants,
        }

    async def _fetch(
        self,
        client: httpx.AsyncClient,
        path: str,
        *,
        params: dict[str, str] | None = None,
    ) -> str:
        try:
            response = await client.get(path, params=params)
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            raise LimitlessScraperError(
                "Limitless TCG page request failed with HTTP "
                f"{exc.response.status_code}"
            ) from exc
        except httpx.RequestError as exc:
            raise LimitlessScraperError("Limitless TCG page request failed") from exc
        return response.text
