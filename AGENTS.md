# AGENTS.md — rules for this repository

1. `SPEC.md` is the source of truth. Change code to match the spec; do not silently change the spec.
2. Never invent OpenAlgo SDK methods, arguments or response fields. Use only methods that exist in the official OpenAlgo Python library.
3. Use official SDK-style methods where available: `quotes`, `multiquotes`, `depth`, `history`, `symbol`, `expiry`, `search`, `optionchain`, `optiongreeks`, `placeorder`, `modifyorder`, `cancelorder`, `orderstatus`, `orderbook`, `tradebook`, `positionbook`, `closeposition`, `funds`, `analyzerstatus`, WebSocket `subscribe_*` / `unsubscribe_*`.
4. If a response shape is uncertain, write a defensive parser/adapter and log only safe top-level keys (never full payloads that may contain credentials).
5. Pure logic files must not import `openalgo`, `requests`, `websocket`, `sqlite3`, `dotenv` or any other network/storage library.
6. Pure logic files: `vwap.py`, `oi_tracker.py`, `vix_filter.py`, `strike_selector.py`, `risk_manager.py`.
7. Prices are floats rounded to `tick_size` before any order use.
8. Quantities sent to OpenAlgo are units, never lots: `quantity = lots * lot_size`.
9. Never log, print, commit or echo the API key.
10. Every implementation must be testable. Pure logic must be deterministic.
11. Run `python -m pytest -q` after implementation.
12. No TODO comments, no pass-only logic, no placeholder functions, no fake SDK calls.
13. `--dry-run` is the default and must never place an order.
14. Analyzer orders require a verified Analyzer Mode ON and `--analyzer-confirmed`.
15. Live orders require a verified Analyzer Mode OFF, `--live-confirm` and today's `LIVE_TRADING_ACK.txt`.
16. All times are timezone-aware `Asia/Kolkata`. Never use naive `datetime.now()`.
17. When local state and OpenAlgo disagree, OpenAlgo is the truth and the process enters SAFE_MODE.
