"""TsMomentum: нові входи лише в бік ринку (BTC 4г), закриття по розвороту працює завжди."""
import os
import unittest
from unittest import mock

os.environ.setdefault("MONGO_URI", "mongodb://localhost:27017")
os.environ.setdefault("TELEGRAM_BOT_TOKEN", "test-token")

from core.strategies import ts_momentum_strategy as module  # noqa: E402
from core.strategies.param_catalog import coerce_param_value, infer_param_kind  # noqa: E402
from core.trading.simple_trader import SimpleTrader  # noqa: E402
from tests.test_ts_momentum_strategy import DAY, FakeExchange, _bucket_now, _strategy  # noqa: E402

UP = [100 + i for i in range(80)]
DOWN = UP[::-1]


class Exchange(FakeExchange):
    """Денні свічки монети і окремо 4г свічки BTC (None — біржа не відповідає)."""
    def __init__(self, coin, market):
        super().__init__(coin)
        self.coin, self.market, self.market_calls = coin, market, 0

    async def get_klines(self, symbol, interval, limit=200):
        if interval == '4h':
            self.market_calls += 1
            if self.market is None:
                raise RuntimeError("busy")
            self._closes = self.market
        else:
            self._closes = self.coin
        return await super().get_klines(symbol, interval, limit)


class TestMarketFilter(unittest.IsolatedAsyncioTestCase):
    async def _target(self, coin, market, enabled=True):
        s = _strategy(coin)
        s._params['market_filter'] = enabled
        s.bingx_client = self.exchange = Exchange(coin, market)
        with mock.patch.object(module, '_MARKET_RETRY_SECONDS', 0):
            return await s._reconcile('ETH-USDT', _bucket_now(), DAY)

    async def _trade(self, target, current):
        trader = SimpleTrader.__new__(SimpleTrader)
        trader.open_positions = {}
        trader._loss_close_at = {}
        trader._strategy_side = lambda symbol, strategy: current
        trader.close_position = mock.AsyncMock()
        trader._handle_signal = mock.AsyncMock()
        await trader._handle_target(target)
        return trader._handle_signal.await_count, trader.close_position.await_count

    async def test_with_market_opens(self):
        self.assertEqual(await self._trade(await self._target(UP, UP), None), (1, 0))
        self.assertEqual(await self._trade(await self._target(DOWN, DOWN), None), (1, 0))

    async def test_against_market_no_entry_but_hold_and_flip_work(self):
        target = await self._target(UP, DOWN)
        self.assertEqual(target['side'], 'LONG')
        self.assertEqual(await self._trade(target, None), (0, 0))
        self.assertEqual(await self._trade(target, 'LONG'), (0, 0))
        self.assertEqual(await self._trade(target, 'SHORT'), (0, 1))

    async def test_no_market_data(self):
        target = await self._target(UP, None)
        self.assertEqual(self.exchange.market_calls, 3)
        self.assertEqual(await self._trade(target, None), (0, 0))
        self.assertEqual(await self._trade(target, 'SHORT'), (0, 1))

    async def test_disabled(self):
        self.assertEqual(await self._trade(await self._target(UP, DOWN, enabled=False), None), (1, 0))
        self.assertEqual(self.exchange.market_calls, 0)

    def test_editable_in_mini_app(self):
        self.assertIsInstance(coerce_param_value(True, False), bool)
        self.assertIsNotNone(infer_param_kind(True))


if __name__ == '__main__':
    unittest.main()
