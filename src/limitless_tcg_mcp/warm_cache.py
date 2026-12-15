import argparse
import asyncio
import logging

from limitless_tcg_mcp.api import LimitlessApiClient
from limitless_tcg_mcp.cache import SQLiteCache


async def _run(lookback_days: int) -> None:
    client = LimitlessApiClient(cache=SQLiteCache.from_environment())
    result = await client.warm_tournament_cache(lookback_days=lookback_days)
    logging.getLogger(__name__).info(
        "Cache warm complete: processed %d tournaments; %d had standings and %d "
        "had empty standings.",
        result["tournaments_processed"],
        result["tournaments_with_standings"],
        result["tournaments_with_empty_standings"],
    )


def _parse_lookback_days(value: str) -> int:
    try:
        days = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be an integer") from exc
    if not 1 <= days <= 90:
        raise argparse.ArgumentTypeError("must be between 1 and 90")
    return days


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Warm cached standings for recent PTCG tournaments."
    )
    parser.add_argument(
        "--lookback-days",
        type=_parse_lookback_days,
        default=7,
        help="Scheduled tournament date window, from 1 to 90 days (default: 7).",
    )
    args = parser.parse_args()
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    try:
        asyncio.run(_run(args.lookback_days))
    except KeyboardInterrupt:
        logging.getLogger(__name__).warning(
            "Cache warming interrupted; successful cached responses were retained."
        )
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
