"""
FastImpulseStrategy — быстрые сделки внутри дня по текущему движению цены.

На закрытии 15м свечи вход, только если всё смотрит в одну сторону:
  1. закрытие пробило максимум/минимум предыдущих breakout_candles свечей;
  2. объём свечи >= min_volume_ratio от среднего за сутки;
  3. EMA fast/slow на 1ч и на 4ч в сторону пробоя.
Выход — фиксированные стоп и тейк в % цены, трейлинга нет.

ВНИМАНИЕ: бэктест (15м, 10 монет, 2024-01..2026-11, с комиссией) прибыли НЕ
показал: в среднем минус на сделку во всех трёх периодах. Только для testnet.
По умолчанию выключена.
"""

from __future__ import annotations

import asyncio
import copy
import logging
import time
from typing import Callable, Dict, List, Optional, Set

from .registry import register_strategy
from .base_strategy import BaseStrategy
from .indicators import ema, interval_to_ms
from ..common.position_math import side_sign
from ..events import EventBus, Event, EventType

logger = logging.getLogger(__name__)

_TIMEFRAME = '15m'
_TF_MS = interval_to_ms(_TIMEFRAME)
_TREND_TIMEFRAMES = ('1h', '4h')
_VOLUME_WINDOW = 96  # сутки 15м свечей
# позже этого срока после закрытия свечи вход уже не тот — пропускаем
_MAX_SIGNAL_AGE_SECONDS = 120.0
_RETRY_SECONDS = 5.0


@register_strategy('FastImpulseStrategy')
class FastImpulseStrategy(BaseStrategy):
    DEFAULT_PARAMS: Dict[str, object] = {
        'leverage': 10,
        'risk_per_trade_percent': 1.0,
        'fixed_stop_percent': 1.5,
        'take_profit_percent': 3.0,
        'breakout_candles': 16,
        'min_volume_ratio': 1.5,
        'trend_ema_fast': 20,
        'trend_ema_slow': 50,
        'reentry_pause_minutes': 30,
    }

    def __init__(self, event_bus: EventBus, config: dict, bingx_client=None):
        super().__init__("FastImpulseStrategy", event_bus, config)
        self.bingx_client = bingx_client
        try:
            self._params = self._parse_params(config)
        except ValueError as e:
            logger.error(f"FastImpulse: invalid params ({e}) — falling back to DEFAULT_PARAMS")
            self._params = self._parse_params(self.DEFAULT_PARAMS)
        self._last_price: Dict[str, float] = {}
        self._done_bucket: Dict[str, int] = {}
        self._retry_after: Dict[str, float] = {}
        self._inflight: Set[str] = set()
        self._tasks: Set[asyncio.Task] = set()
        self._semaphore = asyncio.Semaphore(2)
        self._symbol_pool_provider: Optional[Callable[[], Set[str]]] = None

    @classmethod
    def build_config(cls, app_config) -> dict:
        return copy.deepcopy(cls.DEFAULT_PARAMS)

    @classmethod
    def _parse_params(cls, raw: dict) -> dict:
        p = {key: raw.get(key, default) for key, default in cls.DEFAULT_PARAMS.items()}
        for key, value in p.items():
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(f"{key} must be a number, got {value!r}")
        for key in ('leverage', 'breakout_candles', 'trend_ema_fast', 'trend_ema_slow'):
            p[key] = int(p[key])
            if not 1 <= p[key] <= 200:
                raise ValueError(f"{key} must be 1..200, got {p[key]}")
        for key in ('fixed_stop_percent', 'take_profit_percent'):
            if not 0 < p[key] < 100:
                raise ValueError(f"{key} must be > 0 and < 100, got {p[key]}")
        if not 0 < p['risk_per_trade_percent'] <= 10:
            raise ValueError(f"risk_per_trade_percent must be > 0 and <= 10, got {p['risk_per_trade_percent']}")
        for key in ('min_volume_ratio', 'reentry_pause_minutes'):
            if p[key] < 0:
                raise ValueError(f"{key} must be >= 0, got {p[key]}")
        if p['trend_ema_fast'] >= p['trend_ema_slow']:
            raise ValueError("trend_ema_fast must be < trend_ema_slow")
        return p

    def update_config(self, new_config: dict) -> None:
        try:
            self._params = self._parse_params(new_config)
        except ValueError as e:
            logger.error(f"FastImpulse: rejected invalid params ({e}) — keeping old")
            return
        self.config = new_config

    def set_symbol_pool_provider(self, provider: Optional[Callable[[], Set[str]]]) -> None:
        self._symbol_pool_provider = provider

    async def analyze(self, symbol: str, price: float) -> Optional[dict]:
        """Раз за 15м свечу запускает проверку в фоне (REST нельзя ждать в шине)."""
        self._last_price[symbol] = price
        now = time.time()
        bucket = int(now * 1000) // _TF_MS
        if (self.bingx_client is None or symbol in self._inflight
                or self._done_bucket.get(symbol) == bucket or now < self._retry_after.get(symbol, 0.0)):
            return None
        if self._signal_expired(bucket):
            self._done_bucket[symbol] = bucket
            return None
        if self._symbol_pool_provider is not None and symbol not in self._symbol_pool_provider():
            return None

        self._inflight.add(symbol)
        task = asyncio.create_task(self._evaluate(symbol, bucket))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return None

    @staticmethod
    def _signal_expired(bucket: int) -> bool:
        return time.time() - bucket * _TF_MS / 1000.0 > _MAX_SIGNAL_AGE_SECONDS

    async def _evaluate(self, symbol: str, bucket: int) -> None:
        try:
            async with self._semaphore:
                result = await self._check(symbol, bucket)
            if result == 'not_ready':
                self._retry_after[symbol] = time.time() + _RETRY_SECONDS
                return
            self._done_bucket[symbol] = bucket
            if result and self.enabled and not self._signal_expired(bucket):
                await self.event_bus.publish(Event(
                    type=EventType.SIGNAL_GENERATED, data=result, source=self.name,
                ))
        except Exception as e:
            logger.warning(f"[{symbol}] FastImpulse: проверка не удалась, повторю: {e}")
            self._retry_after[symbol] = time.time() + _RETRY_SECONDS
        finally:
            self._inflight.discard(symbol)

    async def _closed_klines(self, symbol: str, timeframe: str, start_ms: int, count: int) -> Optional[List[dict]]:
        """Последние count закрытых к start_ms свечей или None, если последней ещё нет."""
        tf_ms = interval_to_ms(timeframe)
        current_open = start_ms // tf_ms * tf_ms
        klines = await self.bingx_client.get_klines(symbol, timeframe, limit=count + 2)
        closed = [k for k in klines if int(k['time']) < current_open]
        if not closed or int(closed[-1]['time']) != current_open - tf_ms:
            return None
        return closed[-count:]

    async def _check(self, symbol: str, bucket: int):
        """Сигнал OPEN, None (входа нет) или 'not_ready' (свеча ещё не появилась)."""
        p = self._params
        start_ms = bucket * _TF_MS
        n = p['breakout_candles']
        need = max(_VOLUME_WINDOW, n + 1)
        candles = await self._closed_klines(symbol, _TIMEFRAME, start_ms, need)
        if candles is None:
            return 'not_ready'
        if len(candles) < need:
            return None

        last, previous = candles[-1], candles[-1 - n:-1]
        close = float(last['close'])
        if close > max(float(k['high']) for k in previous):
            side = 'LONG'
        elif close < min(float(k['low']) for k in previous):
            side = 'SHORT'
        else:
            return None

        average = sum(float(k['volume']) for k in candles[-_VOLUME_WINDOW:]) / _VOLUME_WINDOW
        volume_ratio = float(last['volume']) / average if average > 0 else 0.0
        if volume_ratio < p['min_volume_ratio']:
            logger.info(f"[{symbol}] FastImpulse: пробой {side} без объёма (x{volume_ratio:.2f}) — пропуск")
            return None

        sign = side_sign(side)
        for timeframe in _TREND_TIMEFRAMES:
            trend = await self._closed_klines(symbol, timeframe, start_ms, p['trend_ema_slow'] * 4)
            if trend is None:
                return 'not_ready'
            closes = [float(k['close']) for k in trend]
            fast, slow = ema(closes, p['trend_ema_fast'])[-1], ema(closes, p['trend_ema_slow'])[-1]
            if fast is None or slow is None or (fast - slow) * sign <= 0:
                logger.info(f"[{symbol}] FastImpulse: пробой {side} против тренда {timeframe} — пропуск")
                return None

        price = self._last_price.get(symbol) or close
        logger.info(f"[{symbol}] FastImpulse SIGNAL: {side} price={price}, volume x{volume_ratio:.2f}")
        return {
            'action': 'OPEN',
            'symbol': symbol,
            'side': side,
            'strategy': self.name,
            'quantity': None,  # размер считает SimpleTrader по risk_percent и лимитам маржи
            'risk_percent': p['risk_per_trade_percent'],
            'leverage': p['leverage'],
            'reference_price': price,
            'stop_loss_price': price * (1 - sign * p['fixed_stop_percent'] / 100.0),
            'take_profit_levels': [
                {'price': price * (1 + sign * p['take_profit_percent'] / 100.0), 'close_percent': 100},
            ],
            'trail_meta': {'mode': 'none'},
            'reentry_cooldown_seconds': p['reentry_pause_minutes'] * 60,
            'analytics_context': {
                'signal_candle_open_ms': int(last['time']),
                'timeframe': _TIMEFRAME,
                'close': close,
                'volume_ratio': volume_ratio,
                'breakout_candles': n,
            },
        }
