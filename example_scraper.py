#!/usr/bin/env python3
"""Collect and compare decklists from a Limitless deck page.

The script:
1. Opens the deck table page.
2. Finds each decklist URL in the List column.
3. Downloads each decklist page and extracts the visible decklist text.
4. Writes a normalized text file for each list.
5. Builds a comparison summary and a generalized/common list file.

Example:
    py slowking_deck_compare.py --deck-url "https://play.limitlesstcg.com/decks/slowking-scr?format=standard&rotation=2026&set=PBL"
"""

from __future__ import annotations

import argparse
import re
import sys
from collections import Counter
from html.parser import HTMLParser
from pathlib import Path
from typing import List, Tuple
from urllib.parse import urljoin

import requests

BASE_URL = "https://play.limitlesstcg.com"
HEADERS = {"User-Agent": "Mozilla/5.0"}


class VisibleTextParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.parts: List[str] = []
        self.skip_depth = 0

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, str | None]]) -> None:
        if tag in {"script", "style", "noscript"}:
            self.skip_depth += 1
        elif tag in {"p", "div", "li", "tr", "h1", "h2", "h3", "section", "table", "ul", "ol", "br"}:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in {"script", "style", "noscript"} and self.skip_depth:
            self.skip_depth -= 1
        elif tag in {"p", "div", "li", "tr", "h1", "h2", "h3", "section", "table", "ul", "ol"}:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self.skip_depth == 0:
            self.parts.append(data)


def slugify(value: str) -> str:
    cleaned = re.sub(r"[^0-9a-zA-Z]+", "_", value).strip("_")
    return cleaned.lower() or "deck"


def fetch(url: str) -> str:
    response = requests.get(url, headers=HEADERS, timeout=30)
    response.raise_for_status()
    return response.text


def extract_visible_text(html: str) -> str:
    parser = VisibleTextParser()
    parser.feed(html)
    parser.close()
    text = "".join(parser.parts)
    text = re.sub(r"[ \t\f\v]+", " ", text)
    text = re.sub(r"\n{2,}", "\n", text)
    return text.strip()


def extract_decklist_urls(page_html: str) -> List[str]:
    matches = re.findall(r'href=["\'](/tournament/[^"\']+/player/[^"\']+/decklist)["\']', page_html)
    seen = set()
    urls: List[str] = []
    for match in matches:
        if match not in seen:
            seen.add(match)
            urls.append(urljoin(BASE_URL, match))
    return urls


def extract_deck_name(page_html: str) -> str:
    title_match = re.search(r"<title>(.*?)</title>", page_html, re.IGNORECASE | re.DOTALL)
    if title_match:
        title = title_match.group(1).strip()
        title = title.replace("Decklist: ", "", 1)
        title = title.replace(" | Limitless", "", 1)
        return title
    return "deck"


def extract_decklist_text(html: str) -> str:
    match = re.search(r"const decklist = `(?P<decklist>.*?)`", html, re.DOTALL)
    if match:
        return match.group("decklist").strip()

    visible_text = extract_visible_text(html)
    lines = [line.strip() for line in visible_text.splitlines() if line.strip()]
    deck_lines: List[str] = []
    inside_decklist = False

    for line in lines:
        if line == "Decklist":
            inside_decklist = True
            continue
        if not inside_decklist:
            continue
        if line.startswith("Open as Image") or line.startswith("Open in Deck Builder") or line.startswith("Copy to Clipboard"):
            break
        if re.match(r"^\d+\s+", line):
            deck_lines.append(line)

    return "\n".join(deck_lines).strip()


def parse_decklist_lines(text: str) -> List[str]:
    return [line.strip() for line in text.splitlines() if line.strip()]


def card_counter_from_lines(lines: List[str]) -> Counter:
    cards = Counter()
    for line in lines:
        match = re.match(r"^(\d+)\s+(.+)$", line)
        if match:
            count = int(match.group(1))
            name = match.group(2).strip()
            cards[name] = count
    return cards


def normalize_card_name(name: str) -> str:
    return re.sub(r"\s+", " ", name).strip().casefold()


def deck_contains_excluded_card(cards: Counter, excluded_terms: List[str]) -> tuple[str, str] | None:
    if not excluded_terms:
        return None

    normalized_terms = [normalize_card_name(term) for term in excluded_terms if term.strip()]
    for card_name in cards.keys():
        normalized_card = normalize_card_name(card_name)
        for term in normalized_terms:
            if normalized_card == term or normalized_card.startswith(term + " "):
                return card_name, term
    return None


def write_deck_file(output_dir: Path, deck_name: str, deck_text: str) -> Path:
    output_dir.mkdir(parents=True, exist_ok=True)
    file_name = f"{slugify(deck_name)}.txt"
    target = output_dir / file_name
    content = deck_text.rstrip() + "\n"
    target.write_text(content, encoding="utf-8")
    return target


def write_comparison_report(
    output_dir: Path,
    deck_names: List[str],
    deck_counters: List[Counter],
    omitted_from_generalized: List[tuple[str, str]] | None = None,
) -> Path:
    report_lines: List[str] = []
    for index, name in enumerate(deck_names, 1):
        total_cards = sum(deck_counters[index - 1].values())
        report_lines.append(f"{index}. {name}: {total_cards} cards")

    # Cards that appear in all lists, using the minimum count across decks.
    all_cards = sorted({card for counter in deck_counters for card in counter.keys()})
    common_counter = Counter()
    for card in all_cards:
        counts = [counter[card] for counter in deck_counters if card in counter]
        if len(counts) == len(deck_counters) and counts:
            common_counter[card] = min(counts)

    report_lines.append("")
    report_lines.append("Common cards across all decks:")
    if common_counter:
        for card, count in sorted(common_counter.items()):
            report_lines.append(f"{count} {card}")
    else:
        report_lines.append("(none)")

    report_lines.append("")
    report_lines.append("Omitted from generalized list:")
    if omitted_from_generalized:
        for index, (deck_name, matched_card) in enumerate(omitted_from_generalized, 1):
            report_lines.append(f"{index}. {deck_name} (contains {matched_card})")
    else:
        report_lines.append("(none)")

    report_path = output_dir / "comparison_summary.txt"
    report_path.write_text("\n".join(report_lines) + "\n", encoding="utf-8")
    return report_path


def build_generalized_counter(deck_counters: List[Counter], target_size: int = 60) -> Counter:
    if not deck_counters:
        return Counter()

    deck_count = len(deck_counters)
    all_cards = sorted({card for counter in deck_counters for card in counter.keys()})

    averages = {}
    appearances = {}
    for card in all_cards:
        per_deck_counts = [counter.get(card, 0) for counter in deck_counters]
        averages[card] = sum(per_deck_counts) / deck_count
        appearances[card] = sum(1 for value in per_deck_counts if value > 0)

    raw_total = sum(averages.values())
    if raw_total <= 0:
        return Counter()

    scale = target_size / raw_total
    scaled_weights = {card: averages[card] * scale for card in all_cards}

    generalized = Counter()
    for card, weight in scaled_weights.items():
        generalized[card] = int(weight)

    current_total = sum(generalized.values())
    remainder = target_size - current_total

    if remainder > 0:
        ranked_for_add = sorted(
            all_cards,
            key=lambda name: (
                scaled_weights[name] - int(scaled_weights[name]),
                appearances[name],
                averages[name],
                name,
            ),
            reverse=True,
        )
        for index in range(remainder):
            card = ranked_for_add[index % len(ranked_for_add)]
            generalized[card] += 1
    elif remainder < 0:
        ranked_for_remove = sorted(
            [card for card in all_cards if generalized[card] > 0],
            key=lambda name: (
                scaled_weights[name] - int(scaled_weights[name]),
                appearances[name],
                averages[name],
                name,
            ),
        )
        to_remove = -remainder
        removed = 0
        pointer = 0
        while removed < to_remove and ranked_for_remove:
            card = ranked_for_remove[pointer % len(ranked_for_remove)]
            if generalized[card] > 0:
                generalized[card] -= 1
                removed += 1
            pointer += 1

    # Keep output compact by removing zero entries from downstream sorting/writing.
    return Counter({card: count for card, count in generalized.items() if count > 0})


def write_generalized_list(output_dir: Path, generalized_counter: Counter) -> Path:
    lines = [f"{count} {card}" for card, count in sorted(generalized_counter.items())]
    target = output_dir / "generalized_list.txt"
    target.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return target


def main() -> int:
    parser = argparse.ArgumentParser(description="Collect and compare decklists from a Limitless deck page")
    parser.add_argument("--deck-url", default=BASE_URL + "/decks/slowking-scr?format=standard&rotation=2026&set=PBL")
    parser.add_argument("--output-dir", default="decklist_output")
    parser.add_argument("--limit", type=int, default=0, help="Optional maximum number of decklists to process")
    parser.add_argument(
        "--exclude-card",
        action="append",
        default=[],
        help="Exclude a deck from generalized synthesis when it contains this card name. Repeat for multiple cards.",
    )
    args = parser.parse_args()

    output_dir = Path(args.output_dir).resolve()
    output_dir.mkdir(parents=True, exist_ok=True)

    deck_page_html = fetch(args.deck_url)
    decklist_urls = extract_decklist_urls(deck_page_html)
    if args.limit and args.limit > 0:
        decklist_urls = decklist_urls[: args.limit]

    if not decklist_urls:
        print("No decklist URLs found.", file=sys.stderr)
        return 1

    deck_names: List[str] = []
    deck_counters: List[Counter] = []
    generalized_deck_counters: List[Counter] = []
    omitted_from_generalized: List[tuple[str, str]] = []
    written_files: List[Path] = []

    for index, decklist_url in enumerate(decklist_urls, 1):
        print(f"[{index}/{len(decklist_urls)}] {decklist_url}")
        page_html = fetch(decklist_url)
        deck_text = extract_decklist_text(page_html)
        deck_lines = parse_decklist_lines(deck_text)
        deck_name = extract_deck_name(page_html)

        if not deck_lines:
            print(f"  No decklist lines found for {deck_name}", file=sys.stderr)
            continue

        deck_counter = card_counter_from_lines(deck_lines)
        deck_names.append(deck_name)
        deck_counters.append(deck_counter)

        excluded_match = deck_contains_excluded_card(deck_counter, args.exclude_card)
        if excluded_match:
            matched_card, _ = excluded_match
            omitted_from_generalized.append((deck_name, matched_card))
            print(f"  Excluded from generalized list due to card: {matched_card}")
        else:
            generalized_deck_counters.append(deck_counter)

        written_file = write_deck_file(output_dir, deck_name, deck_text)
        written_files.append(written_file)
        print(f"  Wrote {written_file}")

    if not deck_names:
        print("No decklists were parsed.", file=sys.stderr)
        return 1

    summary_path = write_comparison_report(
        output_dir,
        deck_names,
        deck_counters,
        omitted_from_generalized=omitted_from_generalized,
    )

    generalized_counter = build_generalized_counter(generalized_deck_counters, target_size=60)
    generalized_path = write_generalized_list(output_dir, generalized_counter)

    print(f"Comparison summary: {summary_path}")
    print(f"Generalized list: {generalized_path}")
    if args.exclude_card:
        print(f"Decks used for generalized list: {len(generalized_deck_counters)} / {len(deck_counters)}")
        if omitted_from_generalized:
            print("Omitted decks:")
            for deck_name, matched_card in omitted_from_generalized:
                print(f"  - {deck_name} (contains {matched_card})")
    print(f"Generalized total cards: {sum(generalized_counter.values())}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
