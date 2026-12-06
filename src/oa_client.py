"""Thin, defensive wrapper around the official OpenAlgo Python SDK.

The SDK is imported lazily so pure tests and the dry-run help screen do not
need the package installed.  No SDK methods are invented: every call below
exists in openalgo 1.0.47 (and later releases).
"""

from __future__ import annotations

import math
import time
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Callable, Iterable, Mapping, Sequence

from .config import IST, now_ist
from .instruments import format_openalgo_expiry, parse_expiry
from .models import (
    BrokerTrade,
    DepthQuote,
    OrderSnapshot,
    PositionSnapshot,
)
from .safety import AnalyzerStatus, SafetyError, parse_analyzer_status
from .system_utils import safe_float, safe_int, sanitize_text, timestamp_from_millis


class OpenAlgoError(RuntimeError):
    """A safe, loggable OpenAlgo error."""


class OpenAlgoRejectedError(OpenAlgoError):
    """The OpenAlgo server explicitly rejected a request."""


class OrderUncertainError(OpenAlgoError):
    """The order may or may not have reached the broker."""


class AnalyzerStatusUnavailable(OpenAlgoError):
    """Analyzer mode could not be verified; every order must stay blocked."""


_ANALYZER_METHODS = (
    "analyzer",
    "analyzerstatus",
    "analyzer_status",
    "get_analyzer_status",
)

# Any SDK method that can create, modify or cancel an order. These are never
# retried automatically, not even after a rate-limit response.
_ORDER_MUTATING_METHODS = {
    "placeorder",
    "placesmartorder",
    "basketorder",
    "splitorder",
    "optionsorder",
    "optionsmultiorder",
    "modifyorder",
    "cancelorder",
    "cancelallorder",
    "closeposition",
}

_RATE_LIMIT_RETRIES = 3

# SDK methods whose successful payload is a pandas DataFrame.
_FRAME_METHODS = {"history", "instruments"}


def _is_rate_limit(message: str) -> bool:
    text = str(message).lower()
    return (
        "429" in text
        or "rate limit" in text
        or "rate-limit" in text
        or "ratelimit" in text
        or "too many requests" in text
    )


def _backoff_seconds(attempt: int) -> float:
    """Exponential backoff 2, 4, 8, ... capped at 30 seconds."""

    return float(min(2 ** max(1, int(attempt)), 30))


@dataclass(frozen=True)
class OrderResult:
    accepted: bool
    order_id: str
    status: str
    message: str


@dataclass(frozen=True)
class Quote:
    symbol: str
    exchange: str
    ltp: float
    open: float
    high: float
    low: float
    close: float
    previous_close: float
    volume: float
    timestamp: datetime
    # True only when the timestamp came from the exchange payload.  The risk
    # loop must not accept a locally-stamped fallback as a fresh REST quote.
    timestamp_is_exchange: bool = False
    # IST moment the REST call returned; the freshness reference when the
    # broker payload carries no exchange timestamp.
    received_at: datetime | None = None


@dataclass(frozen=True)
class ChainLeg:
    symbol: str
    strike: float
    option_type: str
    ltp: float
    bid: float
    ask: float
    oi: float
    volume: float
    lot_size: int
    tick_size: float


@dataclass
class OptionChainSnapshot:
    underlying: str
    underlying_ltp: float
    atm_strike: float
    expiry: date | None
    legs: dict[tuple[float, str], ChainLeg] = field(default_factory=dict)

    def leg(self, strike: float, option_type: str) -> ChainLeg | None:
        return self.legs.get((round(float(strike), 6), str(option_type).upper()))

    def strikes(self) -> list[float]:
        return sorted({strike for strike, _ in self.legs})


class OpenAlgoClient:
    def __init__(
        self,
        *,
        api_key: str,
        host: str,
        ws_url: str,
        strategy_name: str,
        logger: Any,
        sdk_api: Any | None = None,
        timeout: float = 30.0,
        sleep: Callable[[float], None] | None = None,
    ) -> None:
        self._api_key = str(api_key)
        self.host = str(host).rstrip("/")
        self.ws_url = str(ws_url)
        self.strategy_name = str(strategy_name)
        self.logger = logger
        self.timeout = float(timeout)
        self._api: Any | None = sdk_api
        self._connected = sdk_api is not None
        self._sleep = sleep or time.sleep

    # ----------------------------------------------------------- connection
    def connect(self) -> None:
        if self._api is not None:
            self._connected = True
            return
        try:
            import openalgo  # type: ignore
        except ImportError as exc:  # pragma: no cover - environment dependent.
            raise OpenAlgoError(
                "openalgo is not installed. Run: pip install -r requirements.txt"
            ) from exc
        try:
            self._api = openalgo.api(
                api_key=self._api_key,
                host=self.host,
                timeout=self.timeout,
                ws_url=self.ws_url,
                verbose=0,
            )
        except TypeError:
            # Older SDK releases may not accept every optional keyword.
            self._api = openalgo.api(
                api_key=self._api_key,
                host=self.host,
                timeout=self.timeout,
            )
        self._connected = True
        self.logger.info("OA", "OpenAlgo SDK client initialised", host=self.host)

    def close(self) -> None:
        api = self._api
        if api is not None:
            disconnect = getattr(api, "disconnect", None)
            if callable(disconnect):
                try:
                    disconnect()
                except Exception:
                    pass
        self._connected = False

    @property
    def api(self) -> Any:
        if self._api is None:
            self.connect()
        if self._api is None:
            raise OpenAlgoError("OpenAlgo SDK client is not available")
        return self._api

    @property
    def is_connected(self) -> bool:
        return self._connected and self._api is not None

    def health(self) -> dict[str, Any]:
        status = self.analyzer_status()
        funds = self.funds()
        return {
            "connected": True,
            "analyzer": status.mode,
            "analyze_mode": status.analyze_mode,
            "available_funds": funds,
        }

    # -------------------------------------------------------------- account
    def get_analyzer_mode(self) -> AnalyzerStatus:
        """Resolve Analyzer mode with runtime method discovery and safe parsing.

        Raises :class:`AnalyzerStatusUnavailable` when no SDK method exists or
        the payload cannot be parsed, so the caller fails closed.
        """

        api = self.api
        method: Callable[..., Any] | None = None
        for name in _ANALYZER_METHODS:
            candidate = getattr(api, name, None)
            if callable(candidate):
                method = candidate
                break
        if method is None:
            raise AnalyzerStatusUnavailable(
                "No OpenAlgo analyzer status method is available"
            )
        try:
            payload = method()
        except Exception as exc:  # noqa: BLE001 - SDK/network errors vary.
            message = sanitize_text(str(exc), (self._api_key,))
            raise AnalyzerStatusUnavailable(
                f"Analyzer status request failed: {message}"
            ) from exc
        if not isinstance(payload, Mapping):
            raise AnalyzerStatusUnavailable("Analyzer status response is not an object")
        keys = ", ".join(sorted(str(key) for key in payload.keys()))
        try:
            return parse_analyzer_status(payload)
        except SafetyError as exc:
            raise AnalyzerStatusUnavailable(
                f"Could not parse Analyzer status ({exc}); response keys: {keys}"
            ) from exc

    def analyzer_status(self) -> AnalyzerStatus:
        return self.get_analyzer_mode()

    def funds(self) -> float | None:
        payload = self._call("funds")
        data = _data_mapping(payload)
        for key in (
            "availablecash", "available_cash", "available_balance", "availablebalance",
            "cash", "margin_available", "available_margin", "net",
        ):
            value = _number(data.get(key))
            if value is not None:
                return max(0.0, value)
        return None

    def orderbook(self) -> list[OrderSnapshot]:
        payload = self._call("orderbook")
        data = payload.get("data", payload)
        rows: Any = data
        if isinstance(data, Mapping):
            rows = data.get("orders", data.get("orderbook", []))
        if not isinstance(rows, Sequence) or isinstance(rows, (str, bytes)):
            raise OpenAlgoError("Orderbook response did not contain an order list")
        return [_order_snapshot(item) for item in rows if isinstance(item, Mapping)]

    def tradebook(self) -> list[BrokerTrade]:
        payload = self._call("tradebook")
        rows = payload.get("data", payload)
        if isinstance(rows, Mapping):
            rows = rows.get("trades", rows.get("tradebook", []))
        if not isinstance(rows, Sequence) or isinstance(rows, (str, bytes)):
            raise OpenAlgoError("Tradebook response did not contain a trade list")
        return [_broker_trade(item) for item in rows if isinstance(item, Mapping)]

    def positionbook(self) -> list[PositionSnapshot]:
        payload = self._call("positionbook")
        rows = payload.get("data", payload)
        if isinstance(rows, Mapping):
            rows = rows.get("positions", rows.get("net", []))
        if not isinstance(rows, Sequence) or isinstance(rows, (str, bytes)):
            raise OpenAlgoError("Positionbook response did not contain a position list")
        return [_position_snapshot(item) for item in rows if isinstance(item, Mapping)]

    def positions_for_symbol(self, symbol: str, exchange: str = "NFO") -> PositionSnapshot | None:
        target = str(symbol).upper()
        for position in self.positionbook():
            if position.symbol.upper() == target and position.exchange.upper() == exchange.upper():
                return position
        return None

    # ----------------------------------------------------------------- data
    def quotes(self, symbol: str, exchange: str) -> Quote:
        payload = self._call("quotes", symbol=symbol, exchange=exchange)
        return _quote(payload, symbol=symbol, exchange=exchange)

    def ltp(self, symbol: str, exchange: str) -> float:
        quote = self.quotes(symbol, exchange)
        if quote.ltp <= 0:
            raise OpenAlgoError(f"No positive LTP for {symbol} on {exchange}")
        return quote.ltp

    def depth(self, symbol: str, exchange: str) -> DepthQuote:
        payload = self._call("depth", symbol=symbol, exchange=exchange)
        return _depth(payload, symbol=symbol, exchange=exchange)

    def history(
        self,
        symbol: str,
        exchange: str,
        interval: str,
        start_date: date | str,
        end_date: date | str,
        *,
        source: str = "api",
    ) -> Any:
        start = _date_text(start_date)
        end = _date_text(end_date)
        payload = self._call(
            "history",
            symbol=symbol,
            exchange=exchange,
            interval=interval,
            start_date=start,
            end_date=end,
            source=source,
        )
        frame = _to_frame(payload, api_key=self._api_key, what="History")
        if getattr(frame, "empty", True):
            raise OpenAlgoError(f"History returned no candles for {symbol}")
        return frame

    def expiry(self, symbol: str, exchange: str, instrumenttype: str) -> list[date]:
        payload = self._call(
            "expiry",
            symbol=symbol,
            exchange=exchange,
            instrumenttype=instrumenttype,
        )
        raw = payload.get("data", payload)
        if isinstance(raw, Mapping):
            raw = raw.get("expiry", raw.get("expiries", raw.get("data", [])))
        if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
            raise OpenAlgoError("Expiry response did not contain a list")
        result: list[date] = []
        for item in raw:
            parsed = parse_expiry(item)
            if parsed is not None:
                result.append(parsed)
        return sorted(set(result))

    def instruments(self, exchange: str = "NFO") -> Any:
        """Instrument master as a pandas DataFrame, whatever the SDK returns."""

        payload = self._call("instruments", exchange=exchange)
        frame = _to_frame(payload, api_key=self._api_key, what="Instruments")
        if getattr(frame, "empty", True):
            raise OpenAlgoError(f"Instruments response was empty for {exchange}")
        return frame

    def search(self, query: str, exchange: str | None = None) -> list[dict[str, Any]]:
        kwargs: dict[str, Any] = {"query": query}
        if exchange:
            kwargs["exchange"] = exchange
        payload = self._call("search", **kwargs)
        rows = payload.get("data", payload)
        if isinstance(rows, Mapping):
            rows = rows.get("results", rows.get("symbols", []))
        if not isinstance(rows, Sequence) or isinstance(rows, (str, bytes)):
            return []
        return [dict(item) for item in rows if isinstance(item, Mapping)]

    def symbol_details(self, symbol: str, exchange: str = "NFO") -> dict[str, Any]:
        payload = self._call("symbol", symbol=symbol, exchange=exchange)
        data = payload.get("data", payload)
        return dict(data) if isinstance(data, Mapping) else {}

    def option_chain(
        self,
        underlying: str,
        exchange: str,
        expiry: date | str,
        *,
        strike_count: int | None = None,
    ) -> OptionChainSnapshot:
        expiry_text = format_openalgo_expiry(expiry) if not isinstance(expiry, str) else expiry
        kwargs: dict[str, Any] = {
            "underlying": underlying,
            "exchange": exchange,
            "expiry_date": expiry_text,
        }
        if strike_count is not None:
            kwargs["strike_count"] = int(strike_count)
        payload = self._call("optionchain", **kwargs)
        if str(payload.get("status", "")).lower() == "error":
            raise OpenAlgoError(f"Option chain error: {payload.get('message', 'unknown error')}")
        data = payload.get("data", payload)
        chain_rows = data.get("chain", []) if isinstance(data, Mapping) else []
        if not isinstance(chain_rows, Sequence):
            raise OpenAlgoError("Option chain response did not contain a chain list")
        underlying_ltp = _number(data.get("underlying_ltp")) or 0.0
        atm_strike = _number(data.get("atm_strike")) or 0.0
        parsed_expiry = parse_expiry(data.get("expiry_date")) or parse_expiry(expiry)
        legs: dict[tuple[float, str], ChainLeg] = {}
        for row in chain_rows:
            if not isinstance(row, Mapping):
                continue
            strike = _number(row.get("strike"))
            if strike is None:
                continue
            for option_type in ("CE", "PE"):
                leg_data = row.get(option_type.lower())
                if not isinstance(leg_data, Mapping):
                    continue
                leg = _chain_leg(leg_data, strike=strike, option_type=option_type)
                if leg is not None:
                    legs[(round(strike, 6), option_type)] = leg
        if not legs:
            raise OpenAlgoError("Option chain contained no usable legs")
        return OptionChainSnapshot(
            underlying=str(data.get("underlying", underlying)),
            underlying_ltp=underlying_ltp,
            atm_strike=atm_strike,
            expiry=parsed_expiry,
            legs=legs,
        )

    # --------------------------------------------------------------- orders
    def place_order(
        self,
        *,
        symbol: str,
        action: str,
        exchange: str,
        quantity: int,
        price_type: str,
        product: str,
        price: float | None = None,
        trigger_price: float | None = None,
        strategy: str | None = None,
    ) -> OrderResult:
        kwargs: dict[str, Any] = {
            "strategy": strategy or self.strategy_name,
            "symbol": symbol,
            "action": str(action).upper(),
            "exchange": exchange,
            "price_type": str(price_type).upper(),
            "product": product,
            "quantity": int(quantity),
        }
        if price is not None:
            kwargs["price"] = f"{float(price):.4f}"
        if trigger_price is not None:
            kwargs["trigger_price"] = f"{float(trigger_price):.4f}"
        payload = self._call("placeorder", **kwargs)
        order_id = _extract_order_id(payload)
        if not order_id:
            raise OrderUncertainError(
                "OpenAlgo accepted the request but returned no order id; treating as unknown"
            )
        return OrderResult(
            accepted=True,
            order_id=order_id,
            status=str(payload.get("status", "success")),
            message=str(payload.get("message", "")),
        )

    def modify_order(
        self,
        *,
        order_id: str,
        symbol: str,
        action: str,
        exchange: str,
        quantity: int,
        price_type: str,
        product: str,
        price: float,
        trigger_price: float = 0.0,
        disclosed_quantity: int = 0,
        strategy: str | None = None,
    ) -> None:
        self._call(
            "modifyorder",
            order_id=order_id,
            strategy=strategy or self.strategy_name,
            symbol=symbol,
            action=str(action).upper(),
            exchange=exchange,
            price_type=str(price_type).upper(),
            product=product,
            quantity=int(quantity),
            price=f"{float(price):.4f}",
            disclosed_quantity=str(int(disclosed_quantity)),
            trigger_price=f"{float(trigger_price):.4f}",
        )

    def cancel_order(self, order_id: str, strategy: str | None = None) -> None:
        self._call(
            "cancelorder",
            order_id=order_id,
            strategy=strategy or self.strategy_name,
        )

    def order_status(self, order_id: str, strategy: str | None = None) -> OrderSnapshot | None:
        try:
            payload = self._call(
                "orderstatus",
                order_id=order_id,
                strategy=strategy or self.strategy_name,
            )
        except OpenAlgoError as exc:
            message = str(exc).lower()
            if "not found" in message or "invalid order" in message:
                return None
            raise
        data = payload.get("data", payload)
        if isinstance(data, Mapping) and isinstance(data.get("orders"), Sequence):
            for row in data["orders"]:
                if isinstance(row, Mapping) and str(row.get("orderid", row.get("order_id", ""))) == str(order_id):
                    return _order_snapshot(row)
        if not isinstance(data, Mapping):
            return None
        return _order_snapshot(data)

    # ----------------------------------------------------------------- feed
    def feed_connect(self) -> bool:
        connect = getattr(self.api, "connect", None)
        if not callable(connect):
            raise OpenAlgoError("OpenAlgo SDK does not provide WebSocket connect()")
        return bool(connect())

    def feed_disconnect(self) -> None:
        disconnect = getattr(self.api, "disconnect", None)
        if callable(disconnect):
            try:
                disconnect()
            except Exception:
                pass

    def subscribe_quote(
        self,
        instruments: list[dict[str, Any]],
        callback: Callable[[dict[str, Any]], None],
    ) -> bool:
        subscribe = getattr(self.api, "subscribe_quote", None)
        if not callable(subscribe):
            raise OpenAlgoError("OpenAlgo SDK does not provide subscribe_quote()")
        return bool(subscribe(instruments, callback))

    def unsubscribe_quote(self, instruments: list[dict[str, Any]]) -> bool:
        unsubscribe = getattr(self.api, "unsubscribe_quote", None)
        if not callable(unsubscribe):
            return False
        return bool(unsubscribe(instruments))

    @property
    def feed_connected(self) -> bool:
        if not self.is_connected:
            return False
        return bool(getattr(self._api, "connected", False) and getattr(self._api, "authenticated", False))

    # -------------------------------------------------------------- internal
    def _call(self, method_name: str, **kwargs: Any) -> Mapping[str, Any]:
        api = self.api
        method = getattr(api, method_name, None)
        if not callable(method):
            raise OpenAlgoError(
                f"Installed OpenAlgo SDK does not provide {method_name}(); update the SDK"
            )
        safe_args = {
            key: value for key, value in kwargs.items()
            if key.lower() in {
                "symbol", "exchange", "action", "quantity", "product", "price_type",
                "interval", "start_date", "end_date", "underlying", "expiry_date",
                "strike_count", "order_id", "mode",
            }
        }
        retryable = method_name not in _ORDER_MUTATING_METHODS
        retry = 0
        while True:
            started = time.monotonic()
            try:
                response = method(**kwargs)
            except Exception as exc:  # noqa: BLE001 - SDK/network errors vary.
                message = sanitize_text(str(exc), (self._api_key,))
                if retryable and _is_rate_limit(message) and retry < _RATE_LIMIT_RETRIES:
                    retry += 1
                    delay = _backoff_seconds(retry)
                    self.logger.warning(
                        "OA",
                        f"{method_name} rate limited; backing off (data stays stale)",
                        method=method_name,
                        delay_seconds=delay,
                        attempt=retry,
                    )
                    self._sleep(delay)
                    continue
                self.logger.error(
                    "OA",
                    f"{method_name} request failed",
                    method=method_name,
                    args=safe_args,
                    error=message,
                )
                raise OpenAlgoError(f"{method_name} failed: {message}") from exc
            elapsed_ms = round((time.monotonic() - started) * 1000.0, 1)
            if not isinstance(response, Mapping):
                # history and instruments return a DataFrame on success; the
                # caller normalises every accepted shape.
                if method_name in _FRAME_METHODS:
                    self.logger.info(
                        "OA",
                        f"{method_name} returned a non-dict payload",
                        method=method_name,
                        elapsed_ms=elapsed_ms,
                    )
                    return response  # type: ignore[return-value]
                raise OpenAlgoError(f"{method_name} returned an unexpected response type")
            status = str(response.get("status", "")).lower()
            if status == "error":
                raw_message = response.get(
                    "message", response.get("errmsg", response.get("error", "unknown error"))
                )
                message = sanitize_text(raw_message, (self._api_key,))
                error_type = sanitize_text(response.get("error_type", ""), (self._api_key,))
                code = sanitize_text(
                    response.get("code", response.get("status_code", "")),
                    (self._api_key,),
                )
                if (
                    retryable
                    and _is_rate_limit(f"{message} {error_type}")
                    and retry < _RATE_LIMIT_RETRIES
                ):
                    retry += 1
                    delay = _backoff_seconds(retry)
                    self.logger.warning(
                        "OA",
                        f"{method_name} rate limited; backing off (data stays stale)",
                        method=method_name,
                        delay_seconds=delay,
                        attempt=retry,
                    )
                    self._sleep(delay)
                    continue
                self.logger.error(
                    "OA",
                    f"{method_name} returned an error",
                    method=method_name,
                    args=safe_args,
                    broker={
                        "status": status,
                        "message": message,
                        "errmsg": sanitize_text(response.get("errmsg", ""), (self._api_key,)),
                        "error": sanitize_text(response.get("error", ""), (self._api_key,)),
                        "code": code,
                        "error_type": error_type,
                    },
                )
                raise OpenAlgoRejectedError(f"{method_name} error: {message}")
            self.logger.info(
                "OA",
                f"{method_name} ok",
                method=method_name,
                args=safe_args,
                elapsed_ms=elapsed_ms,
            )
            return response


# ---------------------------------------------------------------- parsers
def _to_frame(payload: Any, *, api_key: str, what: str) -> Any:
    """Normalise every documented SDK shape into a pandas DataFrame."""

    import io

    import pandas as pd

    if isinstance(payload, pd.DataFrame):
        return payload
    if isinstance(payload, list):
        return pd.DataFrame(payload)
    if isinstance(payload, Mapping):
        status = str(payload.get("status", "")).lower()
        data = payload.get("data")
        if status == "success" and isinstance(data, list):
            return pd.DataFrame(data)
        keys = ", ".join(sorted(str(key) for key in payload.keys()))
        message = sanitize_text(
            payload.get("message", "no data"), (api_key,)
        )
        raise OpenAlgoError(f"{what} error: {message} (response keys: {keys})")
    if isinstance(payload, str):
        text = payload.strip()
        if not text:
            raise OpenAlgoError(f"{what} response was empty")
        try:
            return pd.read_csv(io.StringIO(text))
        except Exception as exc:  # noqa: BLE001 - malformed CSV is a data error.
            raise OpenAlgoError(f"{what} CSV could not be parsed: {exc}") from exc
    if payload is None:
        raise OpenAlgoError(f"{what} response was empty")
    raise OpenAlgoError(
        f"{what} returned an unexpected response type: {type(payload).__name__}"
    )


def _quote(payload: Mapping[str, Any], *, symbol: str, exchange: str) -> Quote:
    data = _data_mapping(payload)
    nested = data.get("ohlc")
    if isinstance(nested, Mapping):
        data = {**nested, **data}
    ltp = _number(data.get("ltp"))
    if ltp is None:
        raise OpenAlgoError(f"Quote for {symbol} has no LTP")
    open_price = _number(data.get("open")) or 0.0
    high = _number(data.get("high")) or 0.0
    low = _number(data.get("low")) or 0.0
    close = _number(data.get("close")) or 0.0
    prev_close = _number(data.get("prev_close")) or _number(data.get("previous_close")) or close
    volume = _number(data.get("volume")) or 0.0
    received_at = now_ist()
    raw_timestamp = data.get("timestamp")
    parsed_timestamp = timestamp_from_millis(raw_timestamp)
    timestamp_is_exchange = parsed_timestamp is not None
    timestamp = parsed_timestamp or received_at
    return Quote(
        symbol=symbol,
        exchange=exchange,
        ltp=ltp,
        open=open_price,
        high=high,
        low=low,
        close=close,
        previous_close=prev_close,
        volume=volume,
        timestamp=timestamp,
        timestamp_is_exchange=timestamp_is_exchange,
        received_at=received_at,
    )


def _depth(payload: Mapping[str, Any], *, symbol: str, exchange: str) -> DepthQuote:
    data = _data_mapping(payload)
    depth = data.get("depth", data)
    bids = depth.get("buy", depth.get("bids", [])) if isinstance(depth, Mapping) else []
    asks = depth.get("sell", depth.get("asks", [])) if isinstance(depth, Mapping) else []
    best_bid = _best_level(bids, highest=True)
    best_ask = _best_level(asks, highest=False)
    ltp = _number(data.get("ltp")) or 0.0
    return DepthQuote(
        symbol=symbol,
        exchange=exchange,
        ltp=ltp,
        bid=best_bid[0],
        ask=best_ask[0],
        bid_qty=best_bid[1],
        ask_qty=best_ask[1],
    )


def _best_level(levels: Any, *, highest: bool) -> tuple[float, int]:
    if not isinstance(levels, Sequence) or isinstance(levels, (str, bytes)):
        return 0.0, 0
    parsed: list[tuple[float, int]] = []
    for level in levels:
        if not isinstance(level, Mapping):
            continue
        price = _number(level.get("price"))
        quantity = _int(level.get("quantity"))
        if price is not None and price > 0 and quantity is not None and quantity > 0:
            parsed.append((price, quantity))
    if not parsed:
        return 0.0, 0
    selected = (max if highest else min)(parsed, key=lambda item: item[0])
    return selected


def _chain_leg(data: Mapping[str, Any], *, strike: float, option_type: str) -> ChainLeg | None:
    symbol = str(data.get("symbol", "")).strip()
    ltp = _number(data.get("ltp"))
    if not symbol or ltp is None:
        return None
    return ChainLeg(
        symbol=symbol,
        strike=float(strike),
        option_type=option_type,
        ltp=ltp,
        bid=_number(data.get("bid")) or 0.0,
        ask=_number(data.get("ask")) or 0.0,
        oi=_number(data.get("oi")) or 0.0,
        volume=_number(data.get("volume")) or 0.0,
        lot_size=_int(data.get("lotsize")) or _int(data.get("lot_size")) or 0,
        tick_size=_number(data.get("tick_size")) or 0.0,
    )


def _order_snapshot(data: Mapping[str, Any]) -> OrderSnapshot:
    order_id = str(data.get("orderid", data.get("order_id", ""))).strip()
    quantity = _int(data.get("quantity")) or 0
    filled = (
        _int(data.get("filled_quantity"))
        if data.get("filled_quantity") is not None
        else _int(data.get("filled_qty"))
    )
    if filled is None:
        filled = _int(data.get("filledquantity")) or 0
    average = (
        _number(data.get("average_price"))
        or _number(data.get("avg_price"))
        or _number(data.get("averageprice"))
        or _number(data.get("price"))
        or 0.0
    )
    status = str(
        data.get("order_status", data.get("status", data.get("orderstatus", "")))
    ).strip()
    return OrderSnapshot(
        order_id=order_id,
        symbol=str(data.get("symbol", "")),
        exchange=str(data.get("exchange", "")),
        action=str(data.get("action", "")).upper(),
        quantity=quantity,
        filled_quantity=min(max(0, filled), quantity) if quantity else max(0, filled),
        average_price=average,
        status=status,
        price=_number(data.get("price")) or 0.0,
        price_type=str(data.get("pricetype", data.get("price_type", ""))),
        product=str(data.get("product", "")),
        strategy=str(data.get("strategy", "")),
        timestamp=str(data.get("timestamp", "")),
    )


def _broker_trade(data: Mapping[str, Any]) -> BrokerTrade:
    return BrokerTrade(
        order_id=str(data.get("orderid", data.get("order_id", ""))),
        symbol=str(data.get("symbol", "")),
        exchange=str(data.get("exchange", "")),
        action=str(data.get("action", "")).upper(),
        quantity=_int(data.get("quantity")) or 0,
        average_price=_number(data.get("average_price")) or _number(data.get("price")) or 0.0,
        timestamp=str(data.get("timestamp", "")),
        product=str(data.get("product", "")),
        trade_id=str(data.get("trade_id", data.get("tradeid", ""))),
    )


def _position_snapshot(data: Mapping[str, Any]) -> PositionSnapshot:
    return PositionSnapshot(
        symbol=str(data.get("symbol", "")),
        exchange=str(data.get("exchange", "")),
        product=str(data.get("product", "")),
        quantity=_int(data.get("quantity")) or 0,
        average_price=_number(data.get("average_price")) or _number(data.get("avg_price")) or 0.0,
        ltp=_number(data.get("ltp")) or 0.0,
        pnl=_number(data.get("pnl")) or 0.0,
    )


def _extract_order_id(payload: Mapping[str, Any]) -> str:
    for container in (payload, payload.get("data")):
        if isinstance(container, Mapping):
            for key in ("orderid", "order_id", "id"):
                value = container.get(key)
                if value is not None and str(value).strip():
                    return str(value).strip()
    return ""


def _data_mapping(payload: Mapping[str, Any]) -> Mapping[str, Any]:
    data = payload.get("data", payload)
    if isinstance(data, Mapping) and isinstance(data.get("data"), Mapping):
        data = data["data"]
    if not isinstance(data, Mapping):
        raise OpenAlgoError("OpenAlgo response did not contain a data object")
    return data


def _number(value: Any) -> float | None:
    number = safe_float(value)
    if number is None or not math.isfinite(number):
        return None
    return number


def _int(value: Any) -> int | None:
    return safe_int(value)


def _date_text(value: date | str) -> str:
    if isinstance(value, date):
        return value.isoformat()
    return str(value)


__all__ = [
    "ChainLeg",
    "OpenAlgoClient",
    "OpenAlgoError",
    "OpenAlgoRejectedError",
    "OptionChainSnapshot",
    "OrderResult",
    "OrderUncertainError",
    "Quote",
]
