"""WebSocket tick cache, reconnect supervisor and REST fallback.

Exits are never allowed to depend on the WebSocket alone: the main loop always
has a REST polling fallback through :class:`MarketData`.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable, Iterable, Mapping

from .config import now_ist
from .system_utils import age_seconds, is_fresh, safe_float, timestamp_from_millis


@dataclass(frozen=True)
class Tick:
    symbol: str
    exchange: str
    ltp: float
    timestamp: datetime
    received_at: datetime
    source: str = "ws"


@dataclass(frozen=True)
class PriceSnapshot:
    symbol: str
    exchange: str
    ltp: float
    timestamp: datetime
    source: str
    fresh: bool


class TickCache:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._ticks: dict[tuple[str, str], Tick] = {}

    @staticmethod
    def key(symbol: str, exchange: str) -> tuple[str, str]:
        return (str(exchange).upper(), str(symbol).upper())

    def update(self, tick: Tick) -> None:
        if tick.ltp <= 0:
            raise ValueError("Tick LTP must be positive")
        if tick.timestamp.tzinfo is None or tick.received_at.tzinfo is None:
            raise ValueError("Tick timestamps must be timezone-aware")
        with self._lock:
            self._ticks[self.key(tick.symbol, tick.exchange)] = tick

    def get(self, symbol: str, exchange: str) -> Tick | None:
        with self._lock:
            return self._ticks.get(self.key(symbol, exchange))

    def fresh(self, symbol: str, exchange: str, *, now: datetime, max_age_seconds: float) -> Tick | None:
        tick = self.get(symbol, exchange)
        if tick is None:
            return None
        return tick if is_fresh(tick.timestamp, now, max_age_seconds) else None

    def age(self, symbol: str, exchange: str, *, now: datetime) -> float | None:
        tick = self.get(symbol, exchange)
        return age_seconds(tick.timestamp, now) if tick else None

    def snapshot(self) -> dict[tuple[str, str], Tick]:
        with self._lock:
            return dict(self._ticks)


def parse_feed_message(message: Mapping[str, Any], *, received_at: datetime | None = None) -> Tick | None:
    if not isinstance(message, Mapping):
        return None
    received = received_at or now_ist()
    symbol = str(message.get("symbol", "")).strip()
    exchange = str(message.get("exchange", "")).strip()
    data = message.get("data", message)
    if not symbol or not exchange or not isinstance(data, Mapping):
        return None
    ltp = safe_float(data.get("ltp"))
    if ltp is None or ltp <= 0:
        return None
    timestamp = timestamp_from_millis(data.get("timestamp"), fallback=received) or received
    return Tick(
        symbol=symbol,
        exchange=exchange,
        ltp=ltp,
        timestamp=timestamp,
        received_at=received,
        source="ws",
    )


class FeedManager:
    """Supervises the official SDK WebSocket and re-subscribes after drops."""

    def __init__(
        self,
        client: Any,
        logger: Any,
        cache: TickCache | None = None,
        *,
        stale_seconds: float = 5.0,
        reconnect_initial_seconds: float = 2.0,
        reconnect_max_seconds: float = 60.0,
        clock=now_ist,
    ) -> None:
        self.client = client
        self.logger = logger
        self.cache = cache or TickCache()
        self.stale_seconds = float(stale_seconds)
        self.reconnect_initial_seconds = float(reconnect_initial_seconds)
        self.reconnect_max_seconds = float(reconnect_max_seconds)
        self._clock = clock
        self._lock = threading.RLock()
        self._instruments: dict[tuple[str, str], dict[str, str]] = {}
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._connected = False
        self._last_connect_attempt: datetime | None = None
        self._reconnect_delay = self.reconnect_initial_seconds

    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop.clear()
            self._thread = threading.Thread(
                target=self._supervise,
                name="openalgo-feed-supervisor",
                daemon=True,
            )
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None:
            thread.join(timeout=5.0)
        try:
            self.client.feed_disconnect()
        except Exception:
            pass
        self._connected = False
        self._thread = None

    def subscribe(self, instruments: Iterable[Mapping[str, str]]) -> None:
        with self._lock:
            for item in instruments:
                exchange = str(item.get("exchange", "")).upper()
                symbol = str(item.get("symbol", "")).strip()
                if not exchange or not symbol:
                    raise ValueError("Feed subscription needs exchange and symbol")
                self._instruments[(exchange, symbol.upper())] = {
                    "exchange": exchange,
                    "symbol": symbol,
                }
            payload = list(self._instruments.values())
        if payload and self._connected:
            self._subscribe_payload(payload)

    def unsubscribe(self, instruments: Iterable[Mapping[str, str]]) -> None:
        removed: list[dict[str, str]] = []
        with self._lock:
            for item in instruments:
                key = (str(item.get("exchange", "")).upper(), str(item.get("symbol", "")).upper())
                value = self._instruments.pop(key, None)
                if value:
                    removed.append(value)
        if removed:
            try:
                self.client.unsubscribe_quote(removed)
            except Exception as exc:
                self.logger.warning("FEED", "WebSocket unsubscribe failed", error=str(exc))

    def _subscribe_payload(self, instruments: list[dict[str, str]]) -> bool:
        try:
            ok = self.client.subscribe_quote(instruments, self._on_message)
        except Exception as exc:
            self.logger.warning("FEED", "WebSocket subscribe failed", error=str(exc))
            return False
        if ok:
            self.logger.info(
                "FEED",
                "Subscribed to quote feed",
                instruments=[f"{item['exchange']}:{item['symbol']}" for item in instruments],
            )
        return bool(ok)

    def _on_message(self, message: Mapping[str, Any]) -> None:
        try:
            tick = parse_feed_message(message, received_at=self._clock())
            if tick is None:
                return
            self.cache.update(tick)
        except Exception as exc:  # callback must never kill the SDK thread
            self.logger.warning("FEED", "Could not process feed tick", error=str(exc))

    def _supervise(self) -> None:
        while not self._stop.is_set():
            if self._stop.wait(0.0):
                break
            connected = False
            try:
                connected = bool(getattr(self.client, "feed_connected", False))
            except Exception:
                connected = False
            if not connected:
                self._connected = False
                try:
                    self.client.feed_disconnect()
                except Exception:
                    pass
                try:
                    connected = bool(self.client.feed_connect())
                except Exception as exc:
                    connected = False
                    self.logger.warning(
                        "FEED",
                        "WebSocket connection attempt failed",
                        error=str(exc),
                        retry_in_seconds=self._reconnect_delay,
                    )
                if connected:
                    self._connected = True
                    self._reconnect_delay = self.reconnect_initial_seconds
                    self.logger.info("FEED", "WebSocket connected and authenticated")
                    with self._lock:
                        payload = list(self._instruments.values())
                    if payload:
                        self._subscribe_payload(payload)
                else:
                    self._reconnect_delay = min(
                        self.reconnect_max_seconds,
                        max(self.reconnect_initial_seconds, self._reconnect_delay * 2.0),
                    )
            else:
                self._connected = True
                self._reconnect_delay = self.reconnect_initial_seconds
            self._stop.wait(max(1.0, min(5.0, self._reconnect_delay)))

    @property
    def connected(self) -> bool:
        return self._connected

    @property
    def instrument_count(self) -> int:
        with self._lock:
            return len(self._instruments)


class MarketData:
    """Fresh WebSocket price when possible, REST polling fallback otherwise."""

    def __init__(
        self,
        feed: FeedManager | None,
        client: Any,
        logger: Any,
        *,
        stale_seconds: float = 5.0,
        rest_quote_max_latency_seconds: float = 3.0,
        monotonic: Callable[[], float] | None = None,
        clock=now_ist,
    ) -> None:
        self.feed = feed
        self.client = client
        self.logger = logger
        self.stale_seconds = float(stale_seconds)
        self.rest_quote_max_latency_seconds = float(rest_quote_max_latency_seconds)
        self._monotonic = monotonic or time.monotonic
        self._clock = clock

    def get_price(
        self,
        symbol: str,
        exchange: str,
        *,
        now: datetime | None = None,
        allow_stale: bool = False,
    ) -> PriceSnapshot | None:
        moment = now or self._clock()
        if self.feed is not None:
            tick = self.feed.cache.get(symbol, exchange)
            if (
                tick is not None
                and tick.source == "ws"
                and is_fresh(tick.timestamp, moment, self.stale_seconds)
            ):
                return PriceSnapshot(
                    symbol=symbol,
                    exchange=exchange,
                    ltp=tick.ltp,
                    timestamp=tick.timestamp,
                    source="ws",
                    fresh=True,
                )
        started = self._monotonic()
        try:
            quote = self.client.quotes(symbol, exchange)
        except Exception as exc:
            self.logger.warning(
                "MD",
                "REST quote fallback failed",
                symbol=symbol,
                exchange=exchange,
                error=str(exc),
            )
            quote = None
        latency = max(0.0, self._monotonic() - started)
        if quote is not None and quote.ltp > 0:
            if getattr(quote, "timestamp_is_exchange", False):
                source = "rest_exchange_ts"
                # Same rule as the exit risk path: an exchange-stamped REST
                # quote must be fresh within STALE_TICK_SECONDS exactly.
                fresh = is_fresh(quote.timestamp, moment, self.stale_seconds)
            else:
                # No exchange timestamp: the bounded call latency is the
                # freshness reference.  Same rule as the exit risk path.
                source = "rest_no_exchange_ts"
                fresh = latency <= self.rest_quote_max_latency_seconds
            tick = Tick(
                symbol=symbol,
                exchange=exchange,
                ltp=quote.ltp,
                timestamp=quote.timestamp,
                received_at=moment,
                source="rest",
            )
            if self.feed is not None:
                self.feed.cache.update(tick)
            return PriceSnapshot(
                symbol=symbol,
                exchange=exchange,
                ltp=quote.ltp,
                timestamp=quote.timestamp,
                source=source,
                fresh=fresh,
            )
        if allow_stale and self.feed is not None:
            tick = self.feed.cache.get(symbol, exchange)
            if tick is not None:
                return PriceSnapshot(
                    symbol=symbol,
                    exchange=exchange,
                    ltp=tick.ltp,
                    timestamp=tick.timestamp,
                    source="stale",
                    fresh=False,
                )
        return None

    def get_ltp(
        self,
        symbol: str,
        exchange: str,
        *,
        now: datetime | None = None,
        allow_stale: bool = False,
    ) -> float | None:
        snapshot = self.get_price(symbol, exchange, now=now, allow_stale=allow_stale)
        return snapshot.ltp if snapshot else None


__all__ = [
    "FeedManager",
    "MarketData",
    "PriceSnapshot",
    "Tick",
    "TickCache",
    "parse_feed_message",
]
