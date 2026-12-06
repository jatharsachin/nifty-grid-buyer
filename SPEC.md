# SPEC.md — NIFTY 50 Intraday Directional Option Buyer

**Status:** authoritative source of truth for `nifty-grid-buyer`.

**Runtime:** Windows-local Python 3.11 application using the official OpenAlgo Python SDK.

**Trading style:** intraday directional long options only, NIFTY 50, NFO, MIS. One position at a time. No option selling, averaging, or grid adds. The project name is historical; the behaviour in this document is directional buying.

**Change policy:** implementation, tests, configuration and operator runbooks must conform to this document. A behaviour change is not complete until this document is updated first.

**Normative words:** "must" and "shall" are mandatory. "May" is optional. All prices are INR, all quantities are exchange units, and all times are Asia/Kolkata (IST).

---

## 1. Purpose and Safety Modes

### 1.1 Purpose

The application identifies a high-quality intraday directional opportunity in NIFTY 50, buys the ATM or first in-the-money (1-ITM) CE or PE option, manages the position with a deterministic risk state machine, and flattens before the close. Capital preservation and auditability take priority over trade frequency.

The application must not:

- sell options or take a short option position;
- average down, add to a losing position, or operate a grid;
- use NIFTY Spot for trend, VWAP, breakout or any directional calculation;
- place an order without the explicit run-mode confirmation described below;
- guess when local state and OpenAlgo disagree.

### 1.2 Run modes and the order gate

| Mode | Selection | Order capability | Mandatory verification |
|---|---|---|---|
| `DRY_RUN` | Default; `--dry-run` is optional | None. Simulated fills only. | No order-mutating SDK method may be called. |
| `ANALYZER` | `--analyzer-confirmed` | Orders sent to OpenAlgo Analyzer. | The official OpenAlgo analyzer status call must verify Analyzer Mode is ON at startup and immediately before every order send. |
| `LIVE` | `--live-confirm` | Real broker orders. | The official OpenAlgo analyzer status call must verify Analyzer Mode is OFF; today's `LIVE_TRADING_ACK.txt` must be valid for the configured strategy name. Both checks run at startup and immediately before every live entry. |

Rules:

1. `--dry-run` is the default whenever neither confirmation flag is supplied. It must never call `placeorder`, `modifyorder`, `cancelorder` or any other order-mutating SDK method.
2. `--analyzer-confirmed` and `--live-confirm` are mutually exclusive. Supplying both is a startup error.
3. No environment variable, configuration value or command-line default may enable order placement. Only the explicit confirmation flag selects an order-capable mode.
4. A failed Analyzer-status check or failed live acknowledgement check must abort the order. The application must never "fall back" from live to Analyzer, or from Analyzer to dry-run, silently.
5. Risk-reducing exits are never blocked by an acknowledgement file that becomes stale after entry. New live risk requires a valid today acknowledgement; an already-open position must still be closable.
6. Every order send passes through the execution safety layer and the pre-order safety re-check. The entry engine never sends orders itself.

### 1.3 Live acknowledgement file

The live acknowledgement file is `LIVE_TRADING_ACK.txt` in the project root. It must contain, as `Key: Value` lines:

- `Date: YYYY-MM-DD` equal to today's date in IST;
- `Strategy: STRATEGY_NAME` equal to the configured strategy name, compared case-insensitively;
- optional `Capital: <positive number>`.

Blank lines and lines beginning with `#` are ignored. A missing file, an unreadable file, a stale date, a malformed date, a missing strategy, a mismatched strategy or a non-positive capital value blocks live entries. The file is an additional gate, not a substitute for `--live-confirm`.

### 1.4 SAFE_MODE and OpenAlgo as truth

OpenAlgo's position, order and trade books are the source of truth on restart and during reconciliation. The local SQLite database is an audit trail and recovery aid only; it never overrides the broker.

On startup, the application reconciles local positions, unfinished order intents and broker books. If the local and OpenAlgo views disagree in any material way, or if a send outcome is unknown, the process enters `SAFE_MODE`:

- `SAFE_MODE` is persisted for the trading day;
- no new entries are allowed;
- no automatic order is placed to "fix" the mismatch;
- the process reports the reasons and exits or waits for explicit human reconciliation;
- only after a human reconciles the books may the day's `SAFE_MODE` flag be cleared and the process restarted.

Material mismatches include, at minimum: an open local position absent or different at OpenAlgo; an OpenAlgo position unknown to local state; an unfinished intent with no broker order; a broker order with an unknown local intent; a quantity, symbol, exchange, product or strategy mismatch; and an order whose final state cannot be established.

### 1.5 Secret handling

The OpenAlgo API key is read from the environment or `.env` and must never be:

- printed to the console;
- written to logs, the CSV journal or SQLite;
- included in exception text, configuration summaries or object representations;
- included in a full SDK response payload that is logged.

Configuration representations must redact the key. Logging adapters must sanitise known secrets and log only safe top-level keys and fields. The `.env` file is not committed.

---

## 2. Market Data and Time Rules

### 2.1 Instrument roles

| Instrument | Source | Permitted use | Prohibited use |
|---|---|---|---|
| NIFTY Spot | Official SDK `quotes` on `NSE_INDEX` with `NSE` fallback | ATM strike selection; a fail-closed data-quality sanity check that can only block an entry | Trend, VWAP, breakout, OI, entry score or any directional signal |
| Current-month NIFTY FUT | Instrument master, official SDK `history` and WebSocket quotes | Session VWAP, completed 5-minute structure, VWAP slope, breakout trigger, bad-tick checks | Option strike selection |
| ATM / 1-ITM NIFTY option | Instrument master, option chain and depth quotes, official SDK `optiongreeks` | Candidate quote, spread, IV, option VWAP, order symbol | OTM or deeper ITM candidates |
| India VIX | Official SDK `quotes` on `NSE_INDEX` with `NSE` fallback | VIX regime, CE/PE confirmation point | Position sizing or direction alone |

NIFTY Spot is used for ATM strike selection. A Spot quote may additionally feed a fail-closed data-quality sanity check that can only block an entry; it must never be used to compute or influence a trend, breakout, confirmation score, position size or entry direction. In particular, Spot must never be used as a bullish or bearish signal.

### 2.2 No Spot VWAP

The application must never compute, store, log, compare or otherwise use NIFTY Spot VWAP. Session VWAP is a futures concept in this application.

### 2.3 Session VWAP

Session VWAP for the current-month NIFTY FUT is computed from completed one-minute futures candles for the current trading session, starting at 09:15 IST:

`typical_price = (high + low + close) / 3`

`VWAP = sum(typical_price * volume) / sum(volume)`

Only completed candles with positive volume are included. The calculation resets at the start of each trading day and never carries over prior-day data. A partial one-minute candle is not included.

The candidate option has its own session VWAP, computed with the same formula from that option's completed one-minute candles for the current session. The option VWAP is used only for the core setup and the breakout trigger. It is never a substitute for futures VWAP.

### 2.4 Five-minute structure

- Five-minute futures candles are built from completed one-minute futures candles or fetched as completed five-minute candles.
- The last closed five-minute candle is the signal candle. An in-progress five-minute candle is never used.
- Five-minute VWAP observations are the cumulative session VWAP at each completed five-minute boundary, anchored to 09:15 IST.
- The VWAP slope uses the last `VWAP_SLOPE_OBSERVATIONS` completed five-minute observations (default 2; allowed 2 or 3). Equality in either direction is not a valid slope.
- The minimum entry warmup is two closed five-minute candles. A core setup additionally needs `VWAP_SLOPE_OBSERVATIONS` completed five-minute VWAP observations; with fewer observations the slope check fails and no setup is armed.

### 2.5 Reference data fetched from OpenAlgo

The following values must come from the OpenAlgo instrument master, official expiry endpoint or official symbol details, and must never be hardcoded:

- lot size;
- tick size;
- freeze quantity;
- option expiry;
- option strike step;
- exact option trading symbol;
- exchange and instrument type.

Strike step is inferred from the listed strikes around the current spot using the local median gap, not from a constant. If any reference value is missing, inconsistent or stale, the entry gate fails closed and no real order is sent. The option-chain lot size must agree with the instrument master before an order; disagreement is a `SAFE_MODE` condition.

Freeze quantity is resolved from the OpenAlgo instrument or symbol data when it is present, positive and finite. When OpenAlgo does not provide it, `FALLBACK_FREEZE_QTY_NIFTY` (default `1800` units) is used and a warning is logged once per day. A missing freeze quantity is not a `SAFE_MODE` condition and does not block an entry by itself. The fallback is validated as a positive integer and rounded DOWN to a whole multiple of lot size when necessary, with the adjustment logged. Lot size and tick size remain strictly fail-closed.

All quantities sent to OpenAlgo are exchange units, never lots:

`quantity = lots * lot_size`

Child orders split for freeze quantity must remain whole-lot multiples and must not exceed the freeze quantity.

### 2.6 Time discipline

- Every datetime must be timezone-aware `Asia/Kolkata`.
- Naive `datetime.now()` is prohibited. Use the injected clock or `now_ist()`.
- Session boundaries, candle timestamps, setup timestamps, order timestamps and journal timestamps are all IST-aware.
- The entry window is `10:15:00 <= now <= ENTRY_END` IST with `ENTRY_END` defaulting to `14:00:00`, inclusive at both ends. On an expiry day the window end is `min(ENTRY_END, EXPIRY_DAY_ENTRY_END)`.
- At or after `14:52:00` IST no entry is allowed and any open position must be flattened by the risk manager.
- The application must not start a new trading day's state without an IST date change and a fresh reconciliation.

### 2.7 Polling, freshness and warmup

| Data | Cadence / source | Validity rule |
|---|---|---|
| NIFTY FUT and NIFTY Spot quotes | WebSocket stream with REST `quotes` fallback | The `feed_fresh` gate passes only when both quotes are fresh within `STALE_TICK_SECONDS` (5 seconds). A REST fallback must carry a current exchange timestamp; otherwise the quote is stale for entry purposes (see below). |
| Candidate option quote | Option-chain / depth quote and WebSocket stream | The `candidate_quote`, `bid_ask`, `option_bad_tick` and `option_move_bad_tick` gates must pass. A missing or stale candidate quote cannot be selected. |
| India VIX | `quotes`, refreshed on the Greeks cadence | Current and day-open VIX must be usable; the current assessment must be no older than 90 seconds. A missing or stale assessment produces `vix_regime="UNAVAILABLE"` and fails `vix_available`. |
| Option-chain OI | `optionchain`, every `OI_POLL_SECONDS` | A valid poll has a timestamp and finite, non-negative CE/PE OI for the tracked strikes. The latest snapshot must be no older than `2 * OI_POLL_SECONDS` (360 seconds by default), inclusive. |
| Candidate IV | `optiongreeks` or a local Black-76 solve from official quotes and the FUT forward, every `GREEKS_POLL_SECONDS` | Current IV must be valid and positive. The 15-minute average uses only valid samples. At least five valid samples are required before the IV warmup gate can pass. |
| FUT session VWAP | Recomputed from completed one-minute candles at each evaluation | Must be based on the latest completed candle and no older than 120 seconds. If the VWAP context is older than 120 seconds, the runtime supplies no VWAP and the `futures_vwap` gate fails. |
| FUT five-minute candles | Completed candles only | At least two closed candles for `warmup_5m_candles`; the last `VWAP_SLOPE_OBSERVATIONS` completed VWAP observations for the slope check. |

OpenAlgo REST `quotes` responses may not carry an exchange timestamp (the documented payload is only open, high, low, ltp, ask, bid, prev_close, volume and oi). For such a quote the call's receipt time is the freshness reference, bounded by `REST_QUOTE_MAX_LATENCY_SECONDS` (default 3.0, measured from just before the call to just after it). Rules:

- an exchange-stamped REST quote is accepted only when its timestamp is fresh within `STALE_TICK_SECONDS`; a stale exchange timestamp is still rejected;
- a timestamp-less REST quote is accepted for risk evaluation only when the call latency is within `REST_QUOTE_MAX_LATENCY_SECONDS` and the LTP is positive and finite;
- a timestamp-less REST quote may drive stop loss, targets, daily loss and square-off, but it may never satisfy the entry `feed_fresh` gate for a new entry;
- the price source (`ws`, `rest_exchange_ts` or `rest_no_exchange_ts`) is recorded on every risk evaluation and included in the exit journal rows;
- a REST result is never reused from a cache: every accepted fallback comes from a call made in the current evaluation, and at most one call is made per second.

Data warmup hard minimums before the first possible entry:

- at least 3 valid OI polls (`oi_polls`);
- at least 5 valid IV samples for the selected candidate (`iv_warmup`);
- at least 15 completed one-minute FUT candles (`warmup_1m_candles`);
- at least 2 closed five-minute FUT candles (`warmup_5m_candles`);
- at least 1 positive-volume FUT VWAP candle (`vwap_candles`).

The core-setup slope additionally needs `VWAP_SLOPE_OBSERVATIONS` completed five-minute VWAP observations. With fewer observations, `vwap_slope` fails and no setup is armed even when the hard warmup gates pass.

Missing data is never replaced with zero. Missing, invalid or non-finite values fail the relevant gate and are reported in the decision reasons.

The OI tracker polls the selected expiry around the ATM with a window of three strikes on each side (ATM plus/minus three strike steps). A snapshot is valid only when the required CE and PE OI values are finite and non-negative.

---

## 3. Configuration and Position Sizing

### 3.1 Entry and filter defaults

These defaults are normative. Environment values may override them only with valid values.

| Variable | Default | Unit | Meaning |
|---|---:|---|---|
| `TOTAL_CAPITAL` | `300000` | INR | Fixed strategy capital base. |
| `TRADE_CAPITAL_PCT` | `0.30` | fraction | Fixed fraction of total capital used for the entry budget. |
| `MIN_OPTION_PRICE` | `50` | INR premium | Inclusive minimum option LTP. |
| `MAX_OPTION_PRICE` | `190` | INR premium | Inclusive maximum option LTP. |
| `ENTRY_START` | `10:15` | IST | Inclusive entry window start. |
| `ENTRY_END` | `14:00` | IST | Inclusive entry window end. |
| `EXPIRY_DAY_ENTRY_END` | `14:00` | IST | Entry window end on expiry day; the effective end is `min(ENTRY_END, EXPIRY_DAY_ENTRY_END)`. |
| `SQUAREOFF` | `14:52` | IST | Forced flat time. |
| `SPREAD_MIN_RS` | `1.0` | INR | Minimum absolute spread allowance. |
| `SPREAD_PCT` | `0.006` | fraction of option LTP | Percentage spread allowance. |
| `OI_POLL_SECONDS` | `180` | seconds | Option-chain OI polling interval. |
| `GREEKS_POLL_SECONDS` | `20` | seconds | Greeks/IV and VIX polling interval. |
| `REST_QUOTE_MAX_LATENCY_SECONDS` | `3.0` | seconds | Maximum REST quote call latency for a timestamp-less quote to be accepted as the freshness reference. |
| `SKIP_EXPIRY_DAY` | `false` | boolean | Skip expiry-day entries unless an allowed roll applies. Same-day expiry trading is enabled by default. |
| `ALLOW_EXPIRY_DAY_ROLL` | `false` | boolean | Permit rolling to the next expiry when the expiry-day rule requires it. |
| `PCR_CE_THRESHOLD` | `1.10` | ratio | CE PCR confirmation threshold. |
| `PCR_PE_THRESHOLD` | `0.90` | ratio | PE PCR confirmation threshold. |
| `NORMAL_REQUIRED_CONFIRMATION_SCORE` | `2` | points out of 4 | Required score in NORMAL VIX. |
| `CAUTION_REQUIRED_CONFIRMATION_SCORE` | `3` | points out of 4 | Required score in CAUTION VIX. |
| `IV_CONFIRM_RATIO` | `0.95` | ratio | Current IV must be at least 0.95 times the 15-minute average to earn the IV point. |
| `IV_CRUSH_REJECT_RATIO` | `0.85` | ratio | Current IV below 0.85 times the 15-minute average is a hard reject. |
| `VIX_HARD_CRUSH_CHANGE_PCT` | `-7.0` | percent | Hard VIX-reject boundary. |
| `VIX_CAUTION_CHANGE_PCT` | `-3.0` | percent | CAUTION upper boundary for the VIX change. |
| `SETUP_VALIDITY_MINUTES` | `10` | minutes | Maximum armed-setup lifetime. |
| `VWAP_SLOPE_OBSERVATIONS` | `2` | count | Completed five-minute VWAP observations used for the slope check; allowed 2 or 3. |
| `FALLBACK_FREEZE_QTY_NIFTY` | `1800` | units | Freeze-quantity fallback when OpenAlgo does not provide one; rounded down to a lot-size multiple. |

### 3.2 Unchanged risk and execution defaults

| Variable | Default | Unit | Meaning |
|---|---:|---|---|
| `DATA_START` | `09:15` | IST | Start of the futures data window. |
| `STALE_TICK_SECONDS` | `5.0` | seconds | Quote freshness threshold. |
| `INITIAL_SL_PCT` | `0.20` | fraction of entry price | Initial stop-loss distance. |
| `T1_SL_BUFFER_PCT` | `0.00` | fraction | Buffer used when moving the stop to entry at T1. |
| `MAX_TRADES_PER_DAY` | `2` | count | Maximum completed entries per day on a normal day. |
| `MAX_TRADES_ON_EXPIRY_DAY` | `1` | count | Maximum logical filled entries when the selected option expires today. |
| `MAX_LOSS_TRADES` | `1` | count | Maximum losing trades per day. |
| `DAILY_MAX_LOSS_RS` | `18000` | INR | Daily effective loss limit. |
| `LIMIT_BUFFER_PCT` | `0.015` | fraction | Entry limit-price buffer above the reference ask. |
| `MAX_MODIFY_ATTEMPTS` | `3` | count | Maximum modify attempts for an entry order. |
| `ENTRY_RETRY_COOLDOWN_SECONDS` | `180` | seconds | Cooldown after a failed entry attempt. |
| `INTEREST_RATE` | `0.0` | fraction | Black-76 interest-rate input. |

### 3.3 Validation rules

The application must reject startup configuration when:

- `TOTAL_CAPITAL` is not positive or not finite;
- `TRADE_CAPITAL_PCT` is not in `(0, 1]`, or `HIGH_VIX_TRADE_CAPITAL_PCT` is not in `(0, 1]` (the latter is legacy and has no sizing effect);
- `MIN_OPTION_PRICE <= 0` or `MAX_OPTION_PRICE <= MIN_OPTION_PRICE`;
- the legacy `MIN_ENTRY_IV` / `MAX_ENTRY_IV` pair is not `0 < MIN_ENTRY_IV < MAX_ENTRY_IV` (the pair is validated but is not an entry gate);
- `INITIAL_SL_PCT` is not in `(0, 1)`, or `T1_SL_BUFFER_PCT` is not in `[0, 1)`;
- `MAX_LOSS_TRADES < 1`, `MAX_TRADES_PER_DAY < 1`, `MAX_TRADES_ON_EXPIRY_DAY < 1`, or `DAILY_MAX_LOSS_RS <= 0`;
- `DATA_START <= ENTRY_START < ENTRY_END < SQUAREOFF <= 15:30` is not true;
- any time is naive or not Asia/Kolkata;
- `SPREAD_MIN_RS < 0`, `SPREAD_PCT < 0` or `STALE_TICK_SECONDS <= 0`;
- `OI_POLL_SECONDS < 5`, or `GREEKS_POLL_SECONDS < 10` (below 10 risks exceeding the option greeks rate limit);
- `FALLBACK_FREEZE_QTY_NIFTY` is not a positive integer;
- `REST_QUOTE_MAX_LATENCY_SECONDS` is not finite, is not positive, or exceeds 10;
- `ENTRY_RETRY_COOLDOWN_SECONDS < 0` or `INTEREST_RATE < 0`;
- `PCR_CE_THRESHOLD` or `PCR_PE_THRESHOLD` is non-finite, or `PCR_PE_THRESHOLD <= 0`, or `PCR_PE_THRESHOLD >= PCR_CE_THRESHOLD`;
- either required confirmation score is outside `1..4`, or the CAUTION score is below the NORMAL score;
- `IV_CONFIRM_RATIO` is outside `(0, 1]`;
- `IV_CRUSH_REJECT_RATIO <= 0` or `IV_CRUSH_REJECT_RATIO >= IV_CONFIRM_RATIO`;
- `VIX_HARD_CRUSH_CHANGE_PCT < VIX_CAUTION_CHANGE_PCT < 0` is not true;
- `SETUP_VALIDITY_MINUTES` is outside `1..15`;
- `VWAP_SLOPE_OBSERVATIONS` is not `2` or `3`;
- `EXPIRY_DAY_ENTRY_END` is not after `ENTRY_START` or is not a timezone-aware IST time;
- `MAX_MODIFY_ATTEMPTS < 1` or `LIMIT_BUFFER_PCT` is outside `(0, 0.25]`.

### 3.4 Fixed position sizing

Position sizing is fixed. The default budget is:

`budget = TOTAL_CAPITAL * TRADE_CAPITAL_PCT = 300000 * 0.30 = 90000 INR`

For the selected candidate:

```text
outlay_per_lot = candidate.ask * lot_size
lots = floor(budget / outlay_per_lot)
```

In ANALYZER and LIVE modes, lots are additionally capped by verified available funds:

```text
funds_lots = floor(available_funds / outlay_per_lot)
lots = min(lots, funds_lots)
quantity = lots * lot_size
```

Rules:

1. `lots >= 1` and `quantity >= 1` are entry gates. If the fixed budget cannot buy one lot, no entry.
2. The available-funds cap is a funding constraint only. It may reduce lots; it must never increase lots above the fixed budget.
3. There is no risk-based sizing. Stop distance, ATR, option delta, premium paid and account drawdown do not change the budget.
4. There is no VIX-based sizing. NORMAL, CAUTION and HARD_NO_TRADE never halve or otherwise reduce the budget. HARD_NO_TRADE simply blocks entry.
5. Legacy `ENABLE_VIX_HALF_SIZE` and `HIGH_VIX_TRADE_CAPITAL_PCT` are not active sizing inputs and must not affect an order.
6. The legacy fixed `MIN_ENTRY_IV` / `MAX_ENTRY_IV` band is not an entry gate. IV is governed by the relative rules in Section 5 and the IV confirmation point in Section 7.
7. Sizing uses the candidate ask, conservatively. Order limit prices are separately rounded to the instrument tick size before use.
8. Dry-run uses the same sizing formula. Dry-run may use configured capital as simulated funds; ANALYZER and LIVE require a valid OpenAlgo funds response.
9. T1/T2/T3 scale-outs do not change the initial position size. There is no re-entry or averaging from the same setup.

---

## 4. VIX Regime

### 4.1 Inputs and calculation

The VIX regime is calculated from:

- `current_vix`: the latest usable India VIX quote;
- `day_open_vix`: the first usable India VIX quote at or after 09:15 IST on the trading day, persisted for the session;
- `pct_change = (current_vix - day_open_vix) / day_open_vix * 100`, rounded to ten decimal places to remove binary floating-point noise at the exact boundaries.

Current VIX and day-open VIX must be positive and finite for a normal assessment. The assessment must be no older than 90 seconds. A missing or stale assessment produces `vix_regime="UNAVAILABLE"`, fails `vix_available`, and no entry is allowed.

Zero or negative current/day-open VIX values are classified as `HARD_NO_TRADE` by `classify_vix`, never normalised to zero and never used in a ratio. Non-numeric or non-finite inputs raise `ValueError`; the runtime treats that as an unavailable assessment and blocks the entry.

`VixAssessment` exposes exactly the public fields `mode`, `current_vix`, `day_open_vix`, `intraday_pct_change` and `reasons`. `VixMode` has exactly three members: `HARD_NO_TRADE`, `CAUTION` and `NORMAL`. The compatibility properties `no_trade` (alias of `hard_no_trade`), `high` (always `False`), `allow_ce` and `allow_pe` must not add a sizing signal.

### 4.2 Regimes

| Regime | Exact condition | Entry consequence | Required confirmation score |
|---|---|---|---:|
| `HARD_NO_TRADE` | `pct_change <= -7.0`, or `current_vix <= 0`, or `day_open_vix <= 0` | Hard reject; no entry under any score. | `2/4` field value; entry blocked regardless |
| `CAUTION` | No hard-reject condition **and** (`current_vix < 11.0` **OR** `-7.0 < pct_change < -3.0`) | Entry allowed only with the CAUTION score. | `3/4` |
| `NORMAL` | All other valid states | Entry allowed with the NORMAL score. | `2/4` |
| `UNAVAILABLE` | The VIX assessment is missing or stale | Hard reject; no entry. | `2/4` field value; entry blocked regardless |

`HARD_NO_TRADE` takes precedence over `CAUTION`. If `current_vix < 11.0` and `pct_change <= -7.0` are both true, the regime is `HARD_NO_TRADE`, never CAUTION.

Boundary rules are part of the contract:

- `pct_change == -7.0` is `HARD_NO_TRADE` because the rule is `<= -7.0`.
- `pct_change == -3.0` is `NORMAL`, not CAUTION, because CAUTION uses the open interval `> -7.0` and `< -3.0`.
- `current_vix == 11.0` is not CAUTION on the level test. It can still be CAUTION through the change test.
- `current_vix < 11.0` with a change above `-7.0` is CAUTION, not `HARD_NO_TRADE`.
- `current_vix <= 0` or `day_open_vix <= 0` is `HARD_NO_TRADE` with a clear reason.
- There is no fourth `VixMode`. `UNAVAILABLE` is a decision-field value used only when no assessment exists; it is not a mode that can authorise a trade.

### 4.3 Direction confirmation points

| Direction | VIX confirmation point passes when |
|---|---|
| CE | The regime is not `HARD_NO_TRADE` and `pct_change >= -3.0` |
| PE | The regime is not `HARD_NO_TRADE` and `current_vix >= day_open_vix` |

The VIX point is independent of the IV point, the PCR point and the writer-trap point. A missing, zero or invalid VIX makes the point false and also trips the VIX availability hard gate. A CAUTION VIX below 11 does not by itself block CE: if the change is at or above `-3.0`, the CE VIX point can still be true.

### 4.4 CAUTION has no sizing effect

CAUTION changes exactly one thing: the required confirmation score rises from 2 to 3. It must not:

- reduce the position size;
- widen or tighten the spread gate;
- change the entry window;
- change the stop-loss or targets;
- change the breakout trigger;
- prevent a valid CE or PE solely because VIX is below 11.

A CAUTION trade with 3 valid confirmation points and all other conditions met is allowed at the same fixed 30% budget as a NORMAL trade.

A VIX `pct_change <= -7.0` must hard-reject the entry even if all four confirmation points pass.

---

## 5. IV Rule

### 5.1 Definition of the 15-minute average

For the selected candidate symbol, the IV average is the arithmetic mean of valid IV samples for that same symbol whose timestamps fall within the trailing 15 minutes, including the current valid sample. The sample window ends at the evaluation time and is pruned continuously. Invalid samples are not recorded.

A sample is valid only when it is a finite number greater than zero. The application may use the official OpenAlgo `optiongreeks` IV, or, when that field is unavailable, solve Black-76 locally from the official option price, strike, expiry and current-month FUT forward. It must not call an external pricing service.

### 5.2 Thresholds

Let `current_iv` be the candidate's current IV and `avg_iv_15m` be the trailing 15-minute average.

| Condition | Result |
|---|---|
| `current_iv >= 0.95 * avg_iv_15m` | IV confirmation point passes. No hard reject. |
| `0.85 * avg_iv_15m <= current_iv < 0.95 * avg_iv_15m` | IV confirmation point fails, but the hard IV-crush gate passes. Entry may still be possible with enough other points. |
| `current_iv < 0.85 * avg_iv_15m` | Hard IV-crush rejection. No entry under any score. |
| `current_iv` missing, zero, non-finite or invalid | Hard reject with the exact reason text `IV unavailable or invalid`. |
| `avg_iv_15m` unavailable, zero, non-finite or invalid | Hard reject with the exact reason text `IV unavailable or invalid`. |

The corresponding hard gates are:

- `iv_available` passes only when `current_iv` and `avg_iv_15m` are both finite and strictly greater than zero. Otherwise it fails with the exact reason text `IV unavailable or invalid`.
- `iv_warmup` passes only when at least five valid IV samples exist in the trailing window. This gate is separate from `iv_available` and `iv_crush`.
- `iv_crush` passes when `current_iv >= 0.85 * avg_iv_15m`. If either value is unavailable, `iv_crush` fails closed as well, but the reason list still contains `IV unavailable or invalid`.

Boundary rules:

- exactly `0.95 * avg_iv_15m` passes the IV confirmation point;
- exactly `0.85 * avg_iv_15m` is not a hard crush because the hard rule is strictly `< 0.85`; it still fails the confirmation point;
- one or more invalid samples are skipped, never treated as zero;
- the warmup requirement of at least five valid IV samples remains separate from the crush test;
- the current valid sample is included in the 15-minute average before the point and crush tests are evaluated.

### 5.3 No zero substitution

Missing IV is never treated as `0`, never treated as a failed-but-continuing point, and never silently replaced by the average. If the current IV cannot be established, or the average cannot be established, the entry is hard-rejected with `IV unavailable or invalid` in the reasons. The `iv` confirmation point is false in that case; it must never default to true.

---

## 6. Three-Layer Entry Model

### 6.1 Overview and invariants

Every evaluation runs three layers in order:

1. **Layer 1 — hard gates.** Evaluate every gate, collect every failure, and never short-circuit the diagnostic report.
2. **Layer 2 — core price setup.** Use the last completed five-minute FUT candle, session FUT VWAP and the candidate option VWAP to arm a mutable `ArmedSetup`. Arming never places an order.
3. **Layer 3 — breakout trigger and confirmation score.** A later evaluation must observe the live breakout, the still-valid VWAP conditions and the required confirmation score before an entry is allowed.

The frequency settings `SETUP_VALIDITY_MINUTES`, `VWAP_SLOPE_OBSERVATIONS`, `ENTRY_END`, `EXPIRY_DAY_ENTRY_END`, `PCR_CE_THRESHOLD` and `PCR_PE_THRESHOLD` do not relax entry quality: the strict breakout cross, the anti-chase rule, the candle-versus-VWAP rule, the option-versus-VWAP rule, the required scores (`NORMAL` 2/4, `CAUTION` 3/4) and every hard gate are unchanged.

Global invariants:

- One active setup at a time.
- The candidate strike is fixed at arming and must still be ATM or 1-ITM at entry.
- Do not enter on the same evaluation that arms the setup.
- No breakout means no entry, regardless of score.
- No expired setup may produce an entry.
- No setup may produce more than one entry.
- A setup that expires must not be re-armed from the same signal candle, even if the core conditions still look valid. Wait for a new completed five-minute candle.
- A hard-gate failure prevents arming and prevents entry. If a setup was already armed, a transient hard-gate failure blocks that entry; it does not extend the setup's expiry.
- The entry engine is pure decision logic. It must not place orders, call the SDK, or mutate positions.

### 6.2 Layer 1 — hard gates

All gates are evaluated and recorded in `hard_gate_results` in the order below. If any gate fails, `allowed` is false and `reasons` contains every failed gate. Dependent gates must fail with a clear reason when their prerequisite data is absent; they must not be omitted.

| Gate ID | Applies | Exact pass condition |
|---|---|---|
| `kill_switch` | Always | The day's kill switch is inactive. |
| `max_trades` | Always | `trades_today < effective_max_trades(is_expiry_day)`. See Section 6.6. |
| `max_loss_trades` | Always | `loss_trades < MAX_LOSS_TRADES`. |
| `daily_loss_limit` | Always | `realized_pnl_today > -DAILY_MAX_LOSS_RS`. At or below the limit, fail. Open-position MTM is handled by the risk manager, not this entry gate. |
| `entry_window` | Always | `10:15:00 <= now <= ENTRY_END` IST (default `14:00`), inclusive at both ends; on expiry day the end is `min(ENTRY_END, EXPIRY_DAY_ENTRY_END)`. |
| `squareoff_time` | Always | `now < 14:52:00` IST. |
| `expiry_day` | Always | `expiry_skipped == false` **and** not (`is_expiry_day == true` and `SKIP_EXPIRY_DAY == true`). The runtime sets `expiry_skipped` when the selected expiry is today and the skip rule applies without an allowed roll. |
| `expiry_roll` | Always | `expiry_rolled == false` **or** `ALLOW_EXPIRY_DAY_ROLL == true`. |
| `open_position` | Always | No strategy position is open. |
| `entry_cooldown` | Always | `cooldown_until` is null or `now >= cooldown_until`. |
| `feed_fresh` | Always | FUT and Spot tick data are fresh within `STALE_TICK_SECONDS`. |
| `futures_ltp` | Always | NIFTY FUT LTP is positive and finite. |
| `futures_vwap` | Always | Session FUT VWAP is positive and finite. The runtime supplies `0` when the VWAP context is older than 120 seconds, so a stale VWAP fails this gate. |
| `spot_ltp` | Always | NIFTY Spot LTP is positive and finite for ATM selection. |
| `strike_step` | Always | The OpenAlgo strike step is positive and finite. |
| `warmup_1m_candles` | Always | At least 15 completed one-minute FUT candles exist. |
| `warmup_5m_candles` | Always | At least 2 closed five-minute FUT candles exist and `last_closed_5m` is present. |
| `vwap_candles` | Always | At least 1 positive-volume FUT VWAP candle exists. |
| `vix_available` | Always | A fresh VIX assessment is present. Missing or stale VIX fails here. |
| `vix_hard_reject` | VIX assessment present | The regime is not `HARD_NO_TRADE`. When `vix_available` fails, this gate is not the blocking gate; the entry is already blocked. |
| `oi_available` | Always | An OI tracker is present. |
| `oi_polls` | Always | At least 3 valid OI polls exist. |
| `oi_freshness` | Always | The latest OI snapshot age is at most `2 * OI_POLL_SECONDS`, inclusive. |
| `spot_bad_tick` | Always | `spot_move_5s_pct` is present and `abs(spot_move_5s_pct) <= 1.0`. At exactly 1.0% the gate passes; above 1.0% or missing fails. |
| `candidate_quote` | Always | An eligible ATM or 1-ITM candidate quote exists for the focused direction. |
| `bid_ask` | Candidate exists | Bid and ask are both greater than zero, and ask is at least bid. |
| `spread` | Candidate exists | `ask - bid <= max(SPREAD_MIN_RS, option_ltp * SPREAD_PCT) + 1e-9`, so the boundary is inclusive. |
| `premium_band` | Candidate exists | `MIN_OPTION_PRICE <= option_ltp <= MAX_OPTION_PRICE`, inclusive. |
| `strike_rule` | Candidate exists | The candidate strike is exactly ATM or 1-ITM for the direction. CE 1-ITM is `ATM - strike_step`; PE 1-ITM is `ATM + strike_step`. OTM and deeper ITM always fail. |
| `option_bad_tick` | Candidate exists | `bid <= option_ltp <= ask`, inclusive. |
| `option_move_bad_tick` | Candidate exists | `ltp_move_10s_pct` is present and `abs(ltp_move_10s_pct) <= 20.0`. At exactly 20.0% the gate passes; above 20.0% or missing fails. |
| `iv_available` | Candidate exists | Current IV and the 15-minute average IV are finite and strictly positive. Missing or invalid produces the exact reason `IV unavailable or invalid`. |
| `iv_warmup` | Candidate exists | At least 5 valid IV samples exist for the candidate symbol. |
| `iv_crush` | Candidate exists | `current_iv >= 0.85 * avg_iv_15m`. A missing or invalid IV fails closed. |
| `funds` | Always | Funds are known and valid when funds are required. ANALYZER/LIVE use verified OpenAlgo `funds`; DRY_RUN may run with `require_funds=false`. At least one lot must be affordable. |
| `sizing` | Always | `lots >= 1`, `quantity >= 1`, and `quantity = lots * lot_size` using the fetched lot size. |

When no candidate exists, `candidate_quote` fails and the dependent gates `bid_ask`, `spread`, `premium_band`, `strike_rule`, `option_bad_tick`, `option_move_bad_tick`, `iv_available`, `iv_warmup`, `iv_crush`, `funds` and `sizing` are explicitly recorded as failures with the detail `candidate unavailable`. They are never omitted from `hard_gate_results` or `reasons`.

Expiry-gate truth table:

| Today is expiry day | `SKIP_EXPIRY_DAY` | `ALLOW_EXPIRY_DAY_ROLL` | Runtime result |
|---|---|---|---|
| No | Any | Any | Use the nearest unexpired expiry; `expiry_skipped=false`, `expiry_rolled=false`; both gates pass. |
| Yes | `false` | Any | Use the nearest expiry; `expiry_skipped=false`, `expiry_rolled=false`; both gates pass. |
| Yes | `true` | `false` | No roll; `expiry_skipped=true`, `expiry_rolled=false`; `expiry_day` fails and no setup is armed. |
| Yes | `true` | `true` with a later unexpired expiry | Roll to the next expiry; `expiry_skipped=false`, `expiry_rolled=true`; both gates pass. |
| Yes | `true` | `true` with no later expiry | No valid expiry; no entry. |
| Any | Any | Any | A rolled expiry with `ALLOW_EXPIRY_DAY_ROLL=false` fails `expiry_roll` even if `expiry_day` would otherwise pass. |

Candidate selection order:

1. Compute ATM from Spot and the fetched strike step using `ROUND_HALF_UP`, so an exact half-step tie rounds up.
2. For CE, evaluate ATM and then `ATM - strike_step`; for PE, evaluate ATM and then `ATM + strike_step`.
3. A candidate is quote-eligible only when `ltp > 0`, `lot_size > 0`, `tick_size > 0`, bid and ask are both greater than zero, `ask >= bid`, the premium is inside the inclusive band, and the spread is inside the inclusive allowance.
4. ATM is preferred. Use 1-ITM only when ATM is missing or quote-ineligible.
5. Never evaluate or select a deeper ITM or OTM strike.
6. At arming, store the chosen symbol, strike and expiry. At entry, the armed strike must still be ATM or 1-ITM; otherwise `strike_rule` fails and the entry is rejected.

### 6.3 Layer 2 — core price setup

The core setup uses the last completed five-minute FUT candle and the session FUT VWAP at that candle's completion.

For CE:

- the last closed five-minute FUT candle closes **above** session FUT VWAP;
- FUT VWAP slope is rising across the last `VWAP_SLOPE_OBSERVATIONS` completed five-minute observations (default 2), strictly increasing end to end;
- the candidate CE LTP is **above** its own session option VWAP.

For PE:

- the last closed five-minute FUT candle closes **below** session FUT VWAP;
- FUT VWAP slope is falling across the last `VWAP_SLOPE_OBSERVATIONS` completed five-minute observations (default 2), strictly decreasing end to end;
- the candidate PE LTP is **above** its own session option VWAP.

If the last closed candle close equals VWAP, there is no direction and no core setup. If fewer than `VWAP_SLOPE_OBSERVATIONS` completed five-minute VWAP observations exist, the slope check fails and no setup is armed.

When the core setup forms and every hard gate has passed, create exactly one mutable `ArmedSetup`:

```python
@dataclass
class ArmedSetup:
    direction: str                 # "CE" or "PE"
    signal_candle_timestamp: datetime  # bucket start, Asia/Kolkata-aware
    signal_candle_high: float
    signal_candle_low: float
    candidate_symbol: str
    strike: float
    expiry: date
    created_at: datetime
    expires_at: datetime
    used: bool = False
```

The data object is mutable. The fields above are normative.

Arming rules:

1. Arming happens only after all hard gates pass and all three core checks pass.
2. Arming never returns `allowed=true`. The evaluation that creates the setup reports `allowed=false` and `breakout_status` beginning with `ARMED:`. A later evaluation is required for a breakout.
3. The setup captures the signal candle's high and low exactly. The candidate symbol, strike and expiry are fixed for the life of the setup.
4. `expires_at` is the earliest of: the wall-clock deadline `created_at + SETUP_VALIDITY_MINUTES`, and `signal_candle_start + 15 minutes`. Separately, the setup also expires when any new signal candle closes while it is still unused, even if `expires_at` has not elapsed.
5. If the computed expiry is at or before `created_at`, the signal candle is already too old; do not arm it.
6. At `now >= expires_at`, or when the next five-minute interval closes, the setup is expired. It can never produce an entry at or after expiry.
7. If the setup expires unused, record the signal candle timestamp as expired. The same signal candle must never be re-armed, even in the opposite direction, even if the core checks appear again.
8. If a setup is used, it can never produce a second entry. Wait for a new completed five-minute candle after the position is flat and all gates are valid again.
9. A new signal candle does not replace an armed setup. If the setup is still unused when the new candle closes, the setup expires and a later evaluation may arm a fresh setup from the new candle. If the setup was used, the next completed candle may arm a fresh setup once the position is flat and all gates pass again.
10. If hard gates fail while a setup is armed, no entry is allowed; the setup's original expiry is not extended.
11. The effective armed-setup life is usually shorter than `SETUP_VALIDITY_MINUTES`: arming happens only after the signal candle closes, and the setup also expires at the next five-minute close. Combined with the anti-chase rule (no trigger when price is already beyond the level at arming), many otherwise valid breakouts are missed by design. The runtime counts `setups_armed_today`, `setups_expired_unused_today`, `setups_blocked_by_anti_chase_today`, `breakouts_triggered_today` and `entries_taken_today`, persists them in `trading_days`, reports them in the console status line and end-of-day summary, and writes a daily summary row to the journal.

### 6.4 Layer 3 — breakout trigger

The breakout is evaluated only on an evaluation strictly later than the arming evaluation, and only while the setup is armed, unused and not expired.

For CE:

- live FUT crosses **above** `signal_candle_high`; the immediately preceding FUT observation must be at or below the high, and the current observation must be strictly above it;
- at the trigger, live FUT is still **above** session FUT VWAP;
- the candidate CE LTP is still **above** its option VWAP;
- the armed symbol, strike and expiry are still valid and the strike is still ATM or 1-ITM.

For PE:

- live FUT crosses **below** `signal_candle_low`; the immediately preceding FUT observation must be at or above the low, and the current observation must be strictly below it;
- at the trigger, live FUT is still **below** session FUT VWAP;
- the candidate PE LTP is still **above** its option VWAP;
- the armed symbol, strike and expiry are still valid and the strike is still ATM or 1-ITM.

Additional trigger rules:

1. Equality is not a breakout. CE requires a strict move above the high; PE requires a strict move below the low.
2. A setup armed while the live FUT is already beyond the signal level does not trigger on "being beyond". It needs a subsequent observation at or through the level followed by a strict cross. This prevents chasing. The arming evaluation records the futures LTP so the first post-arming evaluation has a previous observation.
3. A failed VWAP or option-VWAP condition does not consume the setup. The setup remains armed until expiry; a fresh cross can be considered later if all trigger conditions then pass.
4. A missing or stale FUT or option quote means no trigger.
5. The trigger requires a candidate quote for the armed strike. A missing quote or a different strike returns `REJECTED:`. The separate `strike_rule` hard gate confirms that the armed strike is still ATM or 1-ITM.
6. Only the armed direction is evaluated while a setup is armed. A newly focused direction does not replace the armed setup.
7. No breakout means no entry, even with a 4/4 confirmation score.
8. An armed setup that expires before a valid breakout never enters.
9. On an accepted entry, set `used=true` before returning the decision. A failed order after acceptance still consumes the setup; the same setup is never retried for entry.

### 6.5 Evaluation state machine

```text
NO_SETUP
  -> core setup forms, hard gates pass, candidate valid
  -> ARMED (allowed=false; no order)

ARMED
  -> later evaluation with no cross                  -> WAITING
  -> later evaluation with cross but failed VWAP     -> REJECTED (still armed)
  -> later evaluation with cross and all conditions  -> TRIGGERED
  -> now >= expires_at                               -> EXPIRED (cannot re-arm same candle)
  -> a new five-minute candle closes while unused    -> EXPIRED (cannot re-arm same candle)
  -> accepted entry                                  -> USED

TRIGGERED
  -> confirmation score below required               -> no entry; setup remains until expiry
  -> hard gate failure                               -> no entry; setup remains until expiry
  -> all conditions and score pass                   -> allowed=true; used=true
```

`breakout_status` must begin with one of these statuses: `NOT_ARMED:`, `ARMED:`, `WAITING:`, `REJECTED:`, `TRIGGERED:`, `EXPIRED:` or `USED:`.

### 6.6 Expiry-day trade limit

Same-day expiry trading remains enabled when `SKIP_EXPIRY_DAY=false` and `ALLOW_EXPIRY_DAY_ROLL=false`. On such a day:

1. One central function `effective_max_trades(is_expiry_day)` returns `min(MAX_TRADES_PER_DAY, MAX_TRADES_ON_EXPIRY_DAY)` on expiry day and `MAX_TRADES_PER_DAY` otherwise. With the defaults this is one trade on expiry day and two on any other day.
2. Expiry day permits a maximum of one logical entry that receives any positive fill. A trade is never forced: with no valid setup, breakout or confirmation the day has zero trades.
3. A positive partial fill consumes the allowance exactly like a complete fill. Once the first positive fill exists, no second entry may be attempted for the rest of the IST trading date, regardless of how the first position exits (target, trailing stop, initial stop, daily-loss exit, square-off or manual reconciliation).
4. All freeze-quantity child orders of one logical entry share the parent entry ID (`position_id`) and count as one trade. Child orders are never counted separately.
5. A zero-fill rejection, a zero-fill cancellation, an armed setup or a trigger without an order fill does not consume the allowance. The existing retry cooldown still applies and a later fresh setup may enter while the count is zero.
6. An ambiguous order outcome (filled quantity unknown) enters `SAFE_MODE`, never assumes zero fill, and blocks further entries until reconciliation.
7. Reaching the limit blocks new setups and entries but never blocks position management or risk-reducing exits. Any armed setup is invalidated when the limit is reached.
8. The count is persisted in the mode-specific `trading_days` row and is restored, never reset, during an intraday restart. Multiple child fills with the same parent entry ID reconcile to one logical trade. The count resets only after the IST trading date changes and fresh daily reconciliation completes.

The `max_trades` gate reports:

- expiry day below the limit: `PASS: expiry-day trade limit available, 0/1 trades used`;
- expiry day at the limit: `FAIL: expiry-day maximum of 1 trade already used`;
- non-expiry day: `PASS: 1/2 trades used`.

The rejection reason contains exactly `expiry-day maximum of 1 trade already used` (with the configured limit substituted for 1). After the first positive expiry-day fill the journal records the exact reason `expiry-day trade limit consumed by first positive entry fill`. The console status line on expiry day shows `EXPIRY | TRADES 0/1` before the first fill and `EXPIRY | TRADES 1/1 | NEW ENTRIES BLOCKED` after it.

---

## 7. Confirmation Score

### 7.1 Delta-OI definitions

A valid OI poll is an official option-chain snapshot for the selected expiry with a timestamp and finite, non-negative CE and PE OI for the tracked strike window.

For two consecutive valid polls, the change at each common strike is:

`delta = current_oi - previous_oi`

The delta-OI PCR is:

`delta_pcr = sum(PE delta) / sum(CE delta)`

over the tracked strikes. It is valid only when the denominator `sum(CE delta)` is positive and finite. If the denominator is zero or negative, or the result is non-finite, the PCR point is false; this is not an exception and must not crash the evaluation.

"Rising" means the current valid PCR is strictly greater than the previous valid PCR. "Falling" means strictly less. A missing previous valid PCR makes the point false.

The writer-trap reference is the ATM plus one adjacent listed strike:

- CE trap reference: ATM and `ATM + strike_step`;
- PE trap reference: ATM and `ATM - strike_step`.

For CE, the trap point is true when at least one reference strike shows call OI unwinding (`ce_delta < 0`) and at least one reference strike shows put OI buildup (`pe_delta > 0`). The two conditions may be satisfied at different reference strikes. For PE, the mirror is at least one reference strike with put OI unwinding (`pe_delta < 0`) and at least one with call OI buildup (`ce_delta > 0`). If the required reference strikes or the previous valid poll are missing, the trap point is false. Missing OI is never treated as zero change.

### 7.2 Four independent points

Each point is a boolean. The score is the count of true points, from 0 to 4. No point is weighted and no point may be inferred from another.

| Point | CE condition | PE condition |
|---|---|---|
| 1. Delta-OI PCR | `delta_pcr > PCR_CE_THRESHOLD` and PCR is rising versus the previous valid poll | `delta_pcr < PCR_PE_THRESHOLD` and PCR is falling versus the previous valid poll |
| 2. Writer trap | At least one CE reference strike has CE OI decrease (`ce_delta < 0`) **and** at least one CE reference strike has PE OI increase (`pe_delta > 0`); the two may be different strikes | At least one PE reference strike has PE OI decrease (`pe_delta < 0`) **and** at least one PE reference strike has CE OI increase (`ce_delta > 0`); the two may be different strikes |
| 3. IV confirmation | `current_iv >= IV_CONFIRM_RATIO * avg_iv_15m` | `current_iv >= IV_CONFIRM_RATIO * avg_iv_15m` |
| 4. VIX confirmation | `pct_change >= VIX_CAUTION_CHANGE_PCT` (`>= -3.0`) | `current_vix >= day_open_vix` |

A point is false when its data is missing, stale or invalid. It must never default to true.

### 7.3 Required score and final predicate

| Regime | Required score | Result if score is below required |
|---|---:|---|
| `NORMAL` | `2/4` | Reject; reasons state the score and required score. |
| `CAUTION` | `3/4` | Reject; reasons state the score and required score. |
| `HARD_NO_TRADE` | `2/4` field value | Hard reject regardless of score. |
| `UNAVAILABLE` | `2/4` field value | Hard reject regardless of score. |

`required_score` is always an integer on the decision: `3` in CAUTION and `2` in NORMAL, HARD_NO_TRADE and UNAVAILABLE. In the last two cases the value is diagnostic only; no score can authorise an entry.

Entry is allowed if and only if:

```text
all hard gates pass
AND a Layer 2 core setup was formed and armed
AND an armed setup exists
AND the setup is not used
AND now < expires_at
AND breakout triggered before expiry
AND confirmation_score >= required_score
AND the selected candidate is valid
AND lots >= 1 and quantity >= 1
```

HARD_NO_TRADE is an absolute rejection. CAUTION only changes the threshold to 3; it never changes the budget, stop, targets, spread gate or entry window.

---

## 8. EntryDecision Output Contract

Every evaluation returns one `EntryDecision`. All fields below are mandatory and present on every decision, including rejections and arming evaluations.

| Field | Type | Contract |
|---|---|---|
| `allowed` | `bool` | True only when the final predicate in Section 7.3 is satisfied. |
| `direction` | `str` | `"CE"` or `"PE"` when a direction is focused; otherwise `""`. |
| `symbol` | `str` | Exact OpenAlgo option symbol selected; `""` when no candidate is selected. |
| `strike` | `float or null` | Selected strike; `null` when no candidate is selected. |
| `lots` | `int` | Fixed-budget lots, capped by funds where applicable; `0` when not sized. |
| `quantity` | `int` | `lots * lot_size` in exchange units; `0` when not sized. |
| `vix_regime` | `str` | `NORMAL`, `CAUTION`, `HARD_NO_TRADE` or `UNAVAILABLE`. |
| `confirmation_score` | `int` | Count of true points, `0..4`. Computed for diagnostics even when entry is blocked. |
| `required_score` | `int` | Always an integer: `2` in NORMAL, `3` in CAUTION, and `2` in HARD_NO_TRADE or UNAVAILABLE (diagnostic only; entry is still blocked because no score can authorise it). |
| `hard_gate_results` | ordered mapping of `str -> str` | Every hard gate, with each value beginning `PASS: ` or `FAIL: `. Includes pass and fail entries; never only failures. |
| `core_setup_results` | ordered mapping of `str -> str` | Core checks including `last_closed_5m`, `vwap_slope`, `option_vs_vwap` and `armed_setup`, each prefixed `PASS: ` or `FAIL: ` with a reason. |
| `breakout_status` | `str` | One of the status prefixes in Section 6.5, followed by a human-readable detail. |
| `confirmation_details` | ordered mapping of `str -> bool` | The four keys `pcr`, `writer_trap`, `iv` and `vix`, each with its boolean result. All four keys are present; missing data yields `false`. |
| `reasons` | ordered sequence of `str` | Rejections contain every failed hard gate, core failure, expiry/duplicate condition, score shortfall and hard VIX/IV rejection. Acceptances list the passed conditions, breakout, score, selected option and sizing. Never empty. |

Output invariants:

1. When `allowed=true`, `quantity == lots * lot_size`, `lots >= 1`, `symbol` is non-empty, and the reason list explicitly lists the passed hard gates, core conditions, breakout, confirmation score and selected contract.
2. When `allowed=false`, no order is sent and no position state is changed. `reasons` must contain at least one actionable reason.
3. When any hard gate fails, `reasons` must include every failed gate, not just the first one.
4. When the IV is missing or invalid, `reasons` must contain the exact text `IV unavailable or invalid`.
5. When the setup expires, the reason must say that the setup expired and that the same signal candle cannot be re-armed.
6. When the setup was already used, the reason must say that the setup has already produced an entry.
7. `HARD_NO_TRADE` and `UNAVAILABLE` can never produce `allowed=true`, even with `confirmation_score=4`.
8. The decision must be JSON-serialisable for logs and journaling, contain no API key, and contain no full SDK payload.
9. The entry engine returns the decision; the runtime is responsible for order placement only after `allowed=true`.

Implementations may expose additional diagnostic fields, such as the selected candidate, offset, budget or armed setup, provided the fields above retain their contract.

---

## 9. Unchanged Safety Architecture

### 9.1 Risk manager: T1, T2, T3, T4 and stop loss

The risk manager is a deterministic, pure state machine. Prices are rounded to tick size before order use. The position state is persisted after every action.

| Stage | Trigger | Action |
|---|---|---|
| Initial stop | After entry fill | `active_sl = entry_price * (1 - INITIAL_SL_PCT)`, tick-rounded and strictly below entry. |
| T1 | LTP `>= entry_price * 1.25` | Sell 50% of initial lots, rounded down with at least one lot and leaving a runner; move `active_sl` to `entry_price * (1 - T1_SL_BUFFER_PCT)` (default entry). |
| T2 | LTP `>= entry_price * 1.50` | Sell 50% of lots remaining after T1; move `active_sl` to `entry_price * 1.25`. |
| T3 | LTP `>= entry_price * 1.75` | Sell 50% of lots remaining after T2; move `active_sl` to `entry_price * 1.50`. |
| T4 | LTP `>= entry_price * 2.00` | No further partial sale; move the runner stop to `entry_price * 1.75` once. |
| Stop loss | LTP `<= active_sl` | Exit all remaining lots; set the daily kill switch only when the position's realised P&L is negative (never for a breakeven/profitable trailing stop). |
| Daily loss | Effective day P&L `<= -DAILY_MAX_LOSS_RS` | Exit all remaining lots and set the daily kill switch. |
| Square-off | IST time `>= SQUAREOFF` | Exit all remaining lots. No new entry. |
| Kill switch | Active for the day | Flatten any remaining position; no new entries. |

Rules:

- The kill switch activates only on a losing full exit: the initial stop loss when the position's realised P&L is negative, or the daily-loss exit. It does not activate on trailing-stop exits after T1/T2 (breakeven or profitable), on T1/T2/T3 partial exits, on the runner exit, or on the 14:52 square-off. A target hit does not set the kill switch.
- A forced full exit carries an explicit kill-switch flag. Daily-loss exits and explicit daily kill-switch exits set it; square-off, `square_off_no_quote`, shutdown, day-close, trailing stops and manual/reconciliation exits do not. The day kill switch is persisted only when that flag is set or the risk manager already set it on the position.
- A trailing-stop exit still counts toward `MAX_TRADES_PER_DAY`, and if its realised P&L for that position is negative it also counts toward `MAX_LOSS_TRADES`.
- LTP at exactly `active_sl` triggers the stop; LTP at exactly a target triggers that target.
- Targets are entry-price multiples, not percentages of the current price.
- If only one lot remains, the target stages must not fully scale out; the runner remains until stop, daily loss, square-off or kill switch.
- Stage flags (`t1_done`, `t2_done`, `t3_done`, `runner_sl_stepped`) prevent duplicate scale-outs or repeated stop moves.
- Partial fills are reconciled with the planned action: unfilled lots are restored, realised P&L is corrected to the actual fill, and the next tick can safely retry only the unfilled exit.
- An entry with any positive filled quantity always becomes a persisted `TradePosition` for the filled lots, even when the entry was partial or its overall result was not ok. The unfilled remainder is cancelled under the bounded policy, the filled option is subscribed, and normal risk management starts immediately. The logical trade count is incremented exactly once for the parent entry, before any further failure path.
- A positive fill that is not a whole lot multiple, has no positive finite average price, or has an ambiguous broker outcome consumes the trade count and puts the process into `SAFE_MODE` after any valid part is persisted. The broker is never assumed flat and new entries stay blocked until manual reconciliation.
- A zero-fill rejection or cancellation creates no position, consumes no trade, and starts the entry retry cooldown.
- Stop-loss, daily-loss, kill-switch and square-off exits are grouped as one logical flatten operation. A second full exit must not be sent while a live flatten exists.

### 9.2 Execution safety

- Every order intent is persisted in SQLite **before** the SDK send. The intent has a unique idempotency key.
- Entries are `LIMIT` orders at the reference ask plus `LIMIT_BUFFER_PCT`, rounded up to tick size. Entry quantities are split into whole-lot child orders that respect freeze quantity.
- Slicing sends sequential per-slice orders through the normal order path, even when the SDK exposes a batch split-order call: every slice must have its own persisted intent before it is sent and must be individually modifiable or cancellable under the bounded policy. Entry fills are aggregated across slices into a total filled quantity and a weighted average price.
- An entry may be modified or cancelled only within the bounded policy: at most `MAX_MODIFY_ATTEMPTS` modify attempts, no chase beyond the entry limit, then cancel any unfilled remainder. An ambiguous or unknown send result puts the process into `SAFE_MODE`.
- Exits are `MARKET` orders, split by freeze quantity. Each full-exit stage is idempotent; active exit orders are polled or resumed, never duplicated.
- Before sending an exit, the engine checks the broker net position. If the broker is already flat, no exit is sent. If the broker net quantity is unknown or cannot be reconciled, `SAFE_MODE`.
- Entry fill quantity must be a whole number of lots. A non-whole fill or a fill without a valid average price is a `SAFE_MODE` condition.
- Prices are rounded to the fetched tick size before any order use. Quantities are units, not lots.
- The pre-order safety check re-verifies Analyzer mode, and for live entries the today acknowledgement, immediately before the send.
- Dry-run simulates fills and state transitions without calling any order-mutating SDK method.

### 9.3 SQLite state and mode separation

Each run mode has its own state files. State is never shared between modes.

| Mode | Database | Journal | Log |
|---|---|---|---|
| `DRY_RUN` | `runtime/state_dryrun.db` | `runtime/journal_dryrun.csv` | `runtime/logs/strategy_dryrun.jsonl` |
| `ANALYZER` | `runtime/state_analyzer.db` | `runtime/journal_analyzer.csv` | `runtime/logs/strategy_analyzer.jsonl` |
| `LIVE` | `runtime/state_live.db` | `runtime/journal_live.csv` | `runtime/logs/strategy_live.jsonl` |

The database uses WAL mode, foreign keys, a busy timeout and the tables:

- `runs`;
- `trading_days`;
- `positions`;
- `order_intents`;
- `fills`;
- `order_events`;
- `app_events`;
- `reconciliations`.

`trading_days` stores the day's trade count, loss-trade count, realised P&L, kill-switch flag, `SAFE_MODE` flag and the setup/breakout/entry counters (`setups_armed_today`, `setups_expired_unused_today`, `setups_blocked_by_anti_chase_today`, `breakouts_triggered_today`, `entries_taken_today`). The trade count is the number of logical entries with a positive fill, so sliced child orders of one parent entry count once. Open positions, intents, fills and stage flags are persisted so a restart can reconcile rather than guess. Schema upgrades are additive only: new columns are added to existing databases without deleting, migrating or overwriting any existing row, database file, journal or log.

### 9.4 Restart reconciliation

At startup, before any entry evaluation:

1. Connect through the official SDK and load the instrument master, expiry and contract metadata.
2. Read OpenAlgo's position book, order book and trade book.
3. Load local open positions and unfinished order intents for the selected mode and trading date.
4. Match local positions against broker net positions by symbol, exchange and product.
5. Match unfinished intents by broker order id, or by the strategy tag and exact symbol/action/quantity when an id is missing.
6. Poll or cancel recovered entry orders according to the bounded execution policy.
7. Resume a matched open position with its stored stop, targets and stage flags.
8. Enter `SAFE_MODE` for any mismatch, unknown order, unmatched position, quantity disagreement or unresolved intent.

The daily trade count is restored before trading resumes: distinct parent entry IDs with positive fills for the current IST date, and any broker position, raise the stored count (never lower it). Multiple child fills of one parent entry reconcile to one trade. The count is never reset during an intraday restart.

In `SAFE_MODE`, no new entry is allowed and no automatic repair order is sent. The operator must reconcile manually and restart. The local audit trail must remain intact.

### 9.5 CSV journal and logging

The journal is a human-readable CSV with mode separation and these columns:

`timestamp`, `trade_date`, `mode`, `event`, `position_id`, `symbol`, `direction`, `strike`, `expiry`, `lots`, `quantity`, `price`, `pnl`, `reason`, `order_id`, `details`.

It records at least: signal decisions, order intents, sends, fills, trade open, partial exits, full exits, kill switch, square-off, safe mode, reconciliation and shutdown. A `DAILY_SUMMARY` row records the day's setup, breakout and entry counters. Every entry decision's details include `is_expiry_day`, `trades_today`, `effective_max_trades`, `expiry_day_trade_used` and, when applicable, `parent_entry_id`. The first positive expiry-day fill is journalled with the exact reason `expiry-day trade limit consumed by first positive entry fill`. The journal sanitises secrets and never writes API keys or full SDK payloads.

Structured logs are JSONL with safe event/category/message fields and sanitised details. Logging failures must not crash the trading loop, but they must never cause an order to bypass safety checks.

### 9.6 Feed reconnect and REST fallback

- The primary price feed is the official SDK WebSocket subscription. The supervisor reconnects with exponential backoff from 2 seconds to 60 seconds, re-authenticates and re-subscribes all active instruments.
- Ticks are cached with exchange timestamps and receipt timestamps. Stale ticks fail the quote-freshness gate. A REST quote cached by the market-data layer is never treated as a WebSocket tick by any freshness, bad-tick or status reader.
- If the WebSocket is missing or stale, the market-data layer may fetch a REST `quotes` fallback for the current evaluation.
- Exits never depend on the WebSocket alone; the REST fallback must be available for risk-reducing exits.
- With an open position, a fresh WebSocket option tick is used directly. A stale or missing WebSocket tick triggers a REST `quotes` fallback at most once per second.
- A REST fallback is accepted only when its LTP is positive and finite, the quote carries an exchange timestamp, and that timestamp is fresh within `STALE_TICK_SECONDS`. A locally-stamped quote or an old cached tick is never passed to the risk manager as fresh data.
- A fresh REST fallback is evaluated by the risk manager exactly like a WebSocket quote, so stop loss, targets, daily loss and square-off stay active.
- When neither source is fresh before square-off, no target or stop is evaluated from stale prices, a high-priority warning is logged, and the check retries after one second. Risk monitoring is never silently disabled.
- At or after 14:52 the broker net position is reconciled and a `MARKET` flatten is sent even when no fresh option quote exists. The entry price is then a journal reference only; it is never treated as a real fill.
- Subscriptions are added for the FUT, Spot and candidate option, and removed when no longer needed.
- Feed failures and reconnects are logged and journalled; they never silently widen a spread, change a trigger or bypass a hard gate.

### 9.7 Operational limitations (documented, not bugs)

These are properties of the OpenAlgo sandbox and platform, not defects in the strategy:

- **Analyzer funds are not realistic.** OpenAlgo sandbox starting capital defaults to a much larger value than `TOTAL_CAPITAL`, so the available-funds cap will effectively never bind in ANALYZER mode and lots will always equal the full fixed-budget result. This is expected. At startup in ANALYZER mode the application logs once: "ANALYZER: funds cap is unlikely to bind; sandbox capital may differ from TOTAL_CAPITAL. Set sandbox capital to TOTAL_CAPITAL for realistic sizing."
- **Analyzer auto square-off.** The sandbox MIS auto square-off runs later than the strategy `SQUAREOFF` time, so the strategy's own 14:52 IST flatten always runs first. The strategy must never rely on the platform square-off.
- **Greeks and VIX rate limit.** The option greeks endpoint is rate limited (approximately 30 requests per minute). With `GREEKS_POLL_SECONDS=20` the combined greeks and VIX cadence stays within the limit. `GREEKS_POLL_SECONDS < 10` is a startup validation error. On an HTTP 429 or a rate-limit error payload, the client backs off exponentially (2, 4, 8 seconds, capped at 30), marks the affected data stale rather than substituting values, and never retries an order-mutating call automatically.

---

## 10. Testing

### 10.1 Test policy

- All tests are offline `pytest` tests. No real broker, OpenAlgo server, WebSocket, HTTP request or external market-data service may be contacted.
- The official SDK is replaced by a fake/stub at the boundary. Pure logic modules must not import network, storage or SDK libraries.
- Time is injected and frozen. No test may sleep. All datetimes in tests are Asia/Kolkata-aware.
- State tests use temporary SQLite files or in-memory stores. Journal tests use temporary paths.
- API keys must never appear in test output, fixtures, logs or the repository.
- Tests must be deterministic and repeatable on Windows with Python 3.11.
- The complete suite is run with `python -m pytest -q`.

### 10.2 Required entry tests

| Test case | Setup | Required assertion |
|---|---|---|
| CE arm before breakout | Hard gates pass, CE core conditions pass, last closed five-minute candle available, no breakout yet | `allowed=false`; `direction="CE"`; `breakout_status` begins `ARMED:`; `ArmedSetup` has the candle high/low, symbol, strike, expiry, `used=false`, and an expiry in the future; no order is placed. |
| CE 2/4 entry | Next evaluation, NORMAL VIX, live FUT crosses above the signal high, exactly 2 valid confirmation points | `allowed=true`; `confirmation_score=2`; `required_score=2`; setup `used=true`; quantity equals `lots * fetched_lot_size`; reasons list passed conditions. |
| CE 1/4 rejection | Same as above but only 1 valid point | `allowed=false`; score is reported; reason says the score is below the NORMAL requirement; no order. |
| PE arm | Hard gates pass, PE core conditions pass (close below VWAP, falling slope, option above VWAP) | `allowed=false`; `direction="PE"`; status `ARMED:`; mirrored setup fields; no order. |
| PE 2/4 entry | Next evaluation, NORMAL VIX, live FUT crosses below the signal low, exactly 2 valid points | `allowed=true`; `confirmation_score=2`; `required_score=2`; setup used; correct PE symbol and units. |
| Expiry | Expiry day with the skip/roll matrix from Section 6.2 | With `SKIP_EXPIRY_DAY=true` and `ALLOW_EXPIRY_DAY_ROLL=false`, no arm and no entry; with an allowed roll, the next expiry is selected; no unauthorised roll. |
| Expired no entry | Advance the clock to or past `expires_at`, then provide a breakout | `allowed=false`; status begins `EXPIRED:`; no order; setup cannot be used. |
| Duplicate no entry | Complete one allowed entry from a setup, then evaluate the same setup again with a breakout | `allowed=false`; status begins `USED:`; no second order; same setup cannot produce a second entry. |
| CAUTION 3/4 | VIX in CAUTION (current below 11 or change strictly between -7 and -3), exactly 3 valid points | `allowed=true`; `required_score=3`; `vix_regime="CAUTION"`; lots equal the fixed-budget result without any VIX reduction. |
| CAUTION 2/4 reject | Same CAUTION regime, exactly 2 valid points | `allowed=false`; reason states 2/4 is below the required 3/4; no order. |
| Hard VIX reject | `pct_change <= -7.0`, all other gates pass, even a 4/4 score | `allowed=false`; `vix_regime="HARD_NO_TRADE"`; reason contains the hard VIX rejection; no order and no armed setup. |
| IV 95% pass | `current_iv` exactly `0.95 * avg_iv_15m` and the other conditions pass | IV hard gate passes; IV confirmation point is true; entry is allowed when the regime and total score permit. |
| IV 85% crush reject | `current_iv` is below `0.85 * avg_iv_15m` | Hard IV-crush gate fails; `allowed=false`; reason states IV crush; no entry even with other points. |
| Missing IV reject | Current IV is missing/zero/non-finite, or the 15-minute average is unavailable | `allowed=false`; reasons contain the exact text `IV unavailable or invalid`; IV is never treated as zero. |
| All hard gate reasons | Construct several simultaneous failures: outside window, expiry, kill switch, max trades, bad spread and a hard VIX rejection | Every failed gate appears in `hard_gate_results`; every failed gate appears in `reasons`; evaluation did not stop at the first failure. |
| ATM/1-ITM only | ATM eligible; ATM outside the premium band; deeper 2-ITM quote available | ATM selected when eligible; 1-ITM selected only when ATM is ineligible; deeper strikes are never selected; no candidate means rejection. |
| Fixed 30% sizing | `TOTAL_CAPITAL=300000`, `TRADE_CAPITAL_PCT=0.30`; a fixture ask and fetched lot size; repeat in CAUTION | Budget is 90,000; `lots=floor(90000/(ask*lot_size))`; `quantity=lots*lot_size`; CAUTION does not reduce lots; available funds may cap but never increase lots. |

### 10.3 Required boundary and invariant tests

These tests protect the exact boundaries and negative invariants in this specification:

- VIX change exactly `-7.0` is HARD_NO_TRADE; exactly `-3.0` is NORMAL; VIX exactly `11.0` is not CAUTION; VIX below `11.0` is CAUTION, not HARD.
- CE VIX point passes at exactly `-3.0`; PE VIX point passes at exactly the day-open VIX.
- IV at exactly `0.95` of the average passes the confirmation point; IV at exactly `0.85` does not hard-reject but fails the confirmation point; IV below `0.85` hard-rejects.
- A setup created on evaluation N never enters on evaluation N; an entry requires evaluation N+1 or later.
- The setup expiry is the earliest of `SETUP_VALIDITY_MINUTES` after creation, the signal candle start plus 15 minutes, and the next completed five-minute interval; entry at the expiry timestamp is rejected.
- An expired setup's signal candle cannot be re-armed; a different, newly completed five-minute candle is required.
- A breakout that crosses the signal level but fails the live FUT VWAP check, or the option VWAP check, does not enter.
- No spot VWAP is computed, stored, logged or used anywhere.
- A naive datetime is rejected; all decision and journal timestamps are Asia/Kolkata-aware.
- Quantity sent to execution is always `lots * fetched_lot_size`, never lots.
- A hard-gate failure does not create an `ArmedSetup`.
- `required_score` is an integer in all four VIX states: `2` NORMAL, `3` CAUTION, `2` HARD_NO_TRADE and `2` UNAVAILABLE.
- The analyzer-status resolver accepts on, off and mode-string payloads; a missing SDK method or an unparseable payload raises and blocks the order in both ANALYZER and LIVE modes.
- Freeze quantity uses the OpenAlgo value when present; when missing, `FALLBACK_FREEZE_QTY_NIFTY` is used, a warning is emitted, the entry is not blocked by the fallback, and a fallback that is not a lot-size multiple is rounded down.
- Entry and exit slicing: a quantity at or below freeze is one order; above freeze, every slice is a whole-lot multiple and no slice exceeds freeze.
- A rate-limited read call backs off exponentially and leaves the data stale; an order-mutating call is never retried automatically.
- A 4/4 confirmation score cannot override a hard VIX, IV, expiry, time, spread or bad-tick failure.
- The dry-run path never calls an order-mutating SDK method.
- Persisted intents before send and the no-duplicate-exit guards remain covered by the existing safety tests.

### 10.4 Completion criteria

The implementation is complete only when:

1. every required entry test above passes;
2. every hard gate has an individual failure test and the all-reasons aggregation test passes;
3. the fixed 30% sizing test passes in all three VIX regimes;
4. the full offline suite passes with `python -m pytest -q`;
5. no test or runtime path requires a live broker, network access or a real API key;
6. journal and log assertions confirm that no API key is written.

---

## 11. Offline Backtest, Recorder and Replay

The backtest tooling is a separate package, `src/backtest/`. It never imports `src/execution.py`, never calls an order-mutating SDK method, and never reads or writes `runtime/state_*.db`, `runtime/journal_*.csv` or existing logs. All of its output lives under `runtime/backtest/` and `runtime/recordings/`, in new files only; an existing data file is never overwritten.

### 11.1 Historical downloader

`python -m src.backtest.download --from YYYY-MM-DD --to YYYY-MM-DD` uses the existing `OpenAlgoClient` wrapper and the official keyword-only `history` method to cache 1-minute candles under `runtime/backtest/data/<date>/` for the then current-month NIFTY FUT, INDIAVIX, NIFTY spot and, best effort, the ATM and 1-ITM CE/PE options of the then-nearest expiry. Expired option history that the broker no longer serves is recorded as `option_history_unavailable` for that date and never fails the run. Requests are per date, retried with exponential backoff, and dates that already have a coverage file are skipped. A coverage report is printed at the end.

### 11.2 Backtest engine

`python -m src.backtest.run --from --to` replays each cached date minute by minute with an Asia/Kolkata clock and feeds the **same** pure modules as live: `vwap`, `vix_filter`, `strike_selector`, `oi_tracker`, `entry_engine`, `risk_manager` and `greeks`.

- Option premium: real option 1-minute candles when cached (close = LTP), otherwise a Black-76 synthetic premium using FUT as forward, the actual expiry and `IV = INDIAVIX / 100` at that minute. Each trade is tagged `premium_source = "real"` or `"synthetic"`.
- Without historical OI, the PCR and writer-trap points are false. The IV point uses the same IV series as the premium. The spread gate assumes `max(SPREAD_MIN_RS, ltp * SPREAD_PCT)` and the assumption is recorded.
- Within one minute candle, an SL and a target that could both be hit are resolved with the SL first (conservative).
- Costs: entry fill `ltp * (1 + LIMIT_BUFFER_PCT)`, exit fill `ltp * (1 - 0.005)`, plus `BACKTEST_COST_PER_ORDER_RS` per order and `BACKTEST_CHARGES_PCT` of turnover. Gross and net are reported.
- Strategy values come from the same `.env`/`StrategyConfig` as live. Lot size is resolved per date: the instrument-master lot size for that date's contract first, then the lot size of the currently listed NIFTY options from the instrument master, and only then `BACKTEST_LOT_SIZE` (default 65) with a warning. A summary line reports how many dates used each source. One progress line is printed per trading date processed, followed by the total runtime.

### 11.3 Report

A CSV and a Markdown report are written as `runtime/backtest/report_<from>_<to>.csv` and `.md`. The Markdown report starts with the caveat "PCR and writer-trap not tested (no historical OI). Synthetic premiums are estimates." and contains per-trade rows plus the summary (trading days, zero-trade days, setup/breakout/entry counters, win rate, T1-to-T2/T3 conversion, initial-SL rate, average win/loss, net P&L, max drawdown, worst day, longest losing streak, real-vs-synthetic split and the top 5 reject reasons).

### 11.4 Live data recorder and replay

With `RECORD_MARKET_DATA=true` (default), DRY_RUN, ANALYZER and LIVE append CSV files under `runtime/recordings/<date>/` for every FUT, spot, VIX and candidate-option quote (with bid/ask and source), every OI poll snapshot and every IV sample. Recording is best effort: a write failure logs a warning and never affects trading or risk decisions.

`python -m src.backtest.replay --from --to` reloads recorded days and replays them through the same engine and report as the backtest, including the recorded PCR, writer-trap, spread and IV data.
