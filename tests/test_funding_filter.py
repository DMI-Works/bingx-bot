"""TsMomentum: фільтр фандингу — не входити туди, де вже натовп."""
import os
import time
import unittest

os.environ.setdefault("MONGO_URI", "mongodb://localhost:27017")
os.environ.setdefault("TELEGRAM_BOT_TOKEN", "test-token")

from tests.test_ts_momentum_strategy import DAY, FakeExchange, _bucket_now, _strategy  # noqa: E402

UP = [100 + i for i in range(80)]
DOWN = UP[::-1]


class Exchange(FakeExchange):
    def __init__(self, coin, rates):
        super().__init__(coin)
        self.rates, self.funding_calls = rates, 0

    async def get_funding_rate_history(self, symbol, start_time=None, limit=100):
        self.funding_calls += 1
        if self.rates is None:
            raise RuntimeError("busy")
        now = int(time.time() * 1000)
        old = {'fundingRate': 0.01, 'fundingTime': now - 5 * 86_400_000}  # поза вікном 3 дні
        return [old] + [{'fundingRate': r, 'fundingTime': now - (i + 1) * 28_800_000} for i, r in enumerate(self.rates)]


class TestFundingFilter(unittest.IsolatedAsyncioTestCase):
    async def _target(self, coin, rates, threshold=0.03):
        s = _strategy(coin)
        s._params['funding_filter_percent'] = threshold
        s.bingx_client = self.exchange = Exchange(coin, rates)
        return await s._reconcile('ETH-USDT', _bucket_now(), DAY)

    async def test_long_blocked_when_longs_overpay(self):
        t = await self._target(UP, [0.0001] * 4)  # +0.04% за 3 дні
        self.assertEqual(t['side'], 'LONG')
        self.assertIsNone(t.get('stop_loss_price'))

    async def test_long_allowed_when_funding_low_or_negative(self):
        for rates in ([0.00005] * 4, [-0.0002] * 4):
            t = await self._target(UP, rates)
            self.assertIsNotNone(t.get('stop_loss_price'), rates)
            self.assertAlmostEqual(t['analytics_context']['funding_3d_pct'], sum(rates) * 100)

    async def test_short_mirror(self):
        self.assertIsNone((await self._target(DOWN, [-0.0001] * 4)).get('stop_loss_price'))
        self.assertIsNotNone((await self._target(DOWN, [0.0001] * 4)).get('stop_loss_price'))

    async def test_no_data_no_entry(self):
        self.assertIsNone((await self._target(UP, None)).get('stop_loss_price'))

    async def test_zero_disables(self):
        t = await self._target(UP, [0.001] * 4, threshold=0)
        self.assertIsNotNone(t.get('stop_loss_price'))
        self.assertEqual(self.exchange.funding_calls, 0)

    def test_invalid_rejected(self):
        from core.strategies.ts_momentum_strategy import TsMomentumStrategy
        for bad in (-0.1, 5, True, '0.03'):
            with self.assertRaises(ValueError):
                TsMomentumStrategy._parse_params({**TsMomentumStrategy.DEFAULT_PARAMS, 'funding_filter_percent': bad})


if __name__ == '__main__':
    unittest.main()
