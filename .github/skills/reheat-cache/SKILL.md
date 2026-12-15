---
name: reheat-cache
description: Warm cached standings for recent PTCG tournaments. Use when the user explicitly asks to warm or reheat the Limitless cache.
---

# Reheat cache

Run the project's cache warmer once, on explicit user request, to fetch standings for PTCG tournaments scheduled in the last seven days. It includes all PTCG formats.

## Procedure

1. Check whether a cache-warming command is already running. If one is active, do not start a duplicate; monitor that run and report its result.
2. From the repository root, run:

   ```sh
   uv run --project . --no-sync python -m limitless_tcg_mcp.warm_cache --lookback-days 7
   ```

   Change `--lookback-days` only when the user requests a different window (valid range: 1–90 days).
3. Let the command complete. It processes tournaments sequentially and waits for the shared local request budget to reset when necessary. Do not bypass the budget or launch parallel warming requests.
4. If the Limitless MCP is available, call `get_cache_status` after completion and report the current cache freshness and remaining request budget. Do not claim a warm succeeded unless the process completed successfully.
5. Report the processed tournament count and any errors. Mention that the normal cache TTL still applies: standings for tournaments scheduled within the past 24 hours remain fresh for five minutes; older standings remain fresh for seven days.

The warmer uses the cache path and request-budget settings from its environment. Confirm these match the MCP server's environment when the user expects the server to use the warmed cache. Do not change cache retention, create a recurring system schedule, or warm on your own without the user's request.
