# NIFTY Grid Buyer

NIFTY 50 intraday directional option-buying application for Windows, targeting Python 3.11 and using the official OpenAlgo Python SDK. The historical project name is kept, but the strategy buys ATM or 1-ITM CE/PE options directionally; it does not sell options, average down or run a grid.

`SPEC.md` is the authoritative source of truth for behaviour. `AGENTS.md` records the repository working rules.

## What it does

Entries use a three-layer model:

1. **Hard safety gates** - entry window, expiry rules, kill switch, trade/loss limits, warmup, feed freshness, spread, ATM/1-ITM, premium band, funds, bad ticks, hard VIX and IV rejects.
2. **Core price setup** - last closed 5-minute FUT candle versus session FUT VWAP, VWAP slope, option VWAP; an `ArmedSetup` is created and expires quickly.
3. **Breakout trigger + confirmation score** - a live FUT breakout of the signal candle, then 2 of 4 confirmation points in NORMAL VIX or 3 of 4 in CAUTION.

Position sizing is fixed at 30% of `TOTAL_CAPITAL`; risk exits (stop loss, T1-T4 scale-outs, square-off) are handled by a deterministic state machine.

## Run modes

| Flag | Mode | Orders |
|---|---|---|
| (none) or `--dry-run` | `DRY_RUN` | Simulated only; never places an order |
| `--analyzer-confirmed` | `ANALYZER` | Requires OpenAlgo Analyzer Mode ON |
| `--live-confirm` | `LIVE` | Requires Analyzer Mode OFF and today's `LIVE_TRADING_ACK.txt` |

## Setup

```powershell
pip install -r requirements.txt
Copy-Item .env.example .env
# put your real OpenAlgo API key and host in .env
```

## Usage

```powershell
python -m src.main --health        # connectivity / mode / funds check
python -m src.main                # dry-run
python -m src.main --analyzer-confirmed
python -m src.main --live-confirm  # needs LIVE_TRADING_ACK.txt for today
```

Runtime state is mode-separated under `runtime/` (SQLite database, CSV journal, JSONL logs).

## Tests

All tests are offline and deterministic:

```powershell
python -m pytest -q
```
