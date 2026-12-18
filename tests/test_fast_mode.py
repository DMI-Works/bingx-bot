"""FastImpulseStrategy і денний ліміт збитку."""
import os
import unittest
from unittest import mock

os.environ.setdefault("MONGO_URI", "mongodb://localhost:27017")
os.environ.setdefault("TELEGRAM_BOT_TOKEN", "test-token")

from core.events import Event, EventBus, EventType  # noqa: E402
from core.risk.risk_manager import RiskManager  # noqa: E402
from core.state.settings_manager import SettingsManager  # noqa: E402
from core.strategies.fast_impulse_strategy import FastImpulseStrategy  # noqa: E402

M15, H = 900_000, 3_600_000
BUCKET = 4 * H * 120_000 // M15


class FakeClient:
    def __init__(self, sign, trend=None, volume=5.0, lag=0):
        self.sign, self.trend, self.volume, self.lag = sign, trend or {}, volume, lag

    async def get_klines(self, symbol, timeframe, limit=500):
        start = BUCKET * M15
        if timeframe == '15m':
            rows = [dict(time=start - M15 * i, high=100.5, low=99.5, close=100, volume=1) for i in range(limit, 0, -1)]
            rows[-1].update(close=100 + self.sign, high=101, low=99, volume=self.volume)
            rows.append(dict(time=start, high=500, low=1, close=250, volume=999))  # незакрита свічка
            return rows[:len(rows) - 2] if self.lag else rows
        tf = {'1h': H, '4h': 4 * H}[timeframe]
        d = self.trend.get(timeframe, self.sign)
        return [dict(time=start - tf * i, close=1000 - d * i) for i in range(limit, 0, -1)]


class TestFastImpulse(unittest.IsolatedAsyncioTestCase):
    async def _check(self, *args, **kwargs):
        s = FastImpulseStrategy(EventBus(), {}, bingx_client=FakeClient(*args, **kwargs))
        s._last_price['BTC-USDT'] = 100.0
        return await s._check('BTC-USDT', BUCKET)

    async def test_long(self):
        sig = await self._check(1)
        self.assertEqual(sig['side'], 'LONG')
        self.assertAlmostEqual(sig['stop_loss_price'], 98.5)
        self.assertAlmostEqual(sig['take_profit_levels'][0]['price'], 103.0)

    async def test_short(self):
        sig = await self._check(-1)
        self.assertEqual(sig['side'], 'SHORT')
        self.assertAlmostEqual(sig['stop_loss_price'], 101.5)
        self.assertAlmostEqual(sig['take_profit_levels'][0]['price'], 97.0)

    async def test_no_entry(self):
        self.assertIsNone(await self._check(0))                     # пробою немає
        self.assertIsNone(await self._check(1, volume=1.0))         # без об'єму
        self.assertIsNone(await self._check(-1, trend={'1h': 1}))   # проти тренду 1г
        self.assertIsNone(await self._check(-1, trend={'4h': 1}))   # проти тренду 4г

    async def test_candle_not_published_yet(self):
        self.assertEqual(await self._check(1, lag=1), 'not_ready')

    def test_invalid_rejected(self):
        for bad in ({'fixed_stop_percent': 0}, {'take_profit_percent': 100}, {'trend_ema_fast': 60}, {'leverage': 'x'}):
            with self.assertRaises(ValueError):
                FastImpulseStrategy._parse_params(bad)


class FakeDb:
    def __init__(self):
        self.rows = {}

    def get_setting(self, key):
        return self.rows.get(key)

    def save_setting(self, key, value):
        self.rows[key] = value


class TestDailyLossLimit(unittest.IsolatedAsyncioTestCase):
    def _rm(self, db):
        exchange = mock.MagicMock()
        exchange.get_positions = mock.AsyncMock(return_value=[])
        bus = EventBus()
        return RiskManager(db=None, event_bus=bus, exchange=exchange, config={},
                           settings_manager=SettingsManager(db, bus))

    async def _close(self, rm, pnl):
        await rm._on_position_closed_event(Event(
            type=EventType.POSITION_CLOSED, data={'net_pnl': pnl, 'symbol': 'BTC-USDT'}))

    async def test_blocks_survives_restart_and_resets_next_day(self):
        db = FakeDb()
        db.rows['trading.daily_loss_limit_usdt'] = '18'
        db.rows['trading.max_daily_losses'] = '0'  # перевіряється окремо нижче
        rm = self._rm(db)
        await self._close(rm, -9.6)
        self.assertTrue((await rm.can_open_position('ETH-USDT'))[0])
        await self._close(rm, -9.6)
        self.assertFalse((await rm.can_open_position('ETH-USDT'))[0])
        rm = self._rm(db)  # рестарт
        self.assertFalse((await rm.can_open_position('ETH-USDT'))[0])
        with mock.patch.object(RiskManager, '_utc_day', return_value='2099-01-01'):
            self.assertTrue((await rm.can_open_position('ETH-USDT'))[0])

    async def test_off_by_default(self):
        db = FakeDb()
        db.rows['trading.max_daily_losses'] = '0'
        rm = self._rm(db)
        await self._close(rm, -1000)
        self.assertTrue((await rm.can_open_position('ETH-USDT'))[0])


class TestDailyLosingTrades(TestDailyLossLimit):
    """Після N збиткових угод за добу UTC нові входи блокуються до 00:00 UTC."""

    async def test_default_one_loss_blocks_until_next_day(self):
        db = FakeDb()
        rm = self._rm(db)
        await self._close(rm, 2.0)
        self.assertTrue((await rm.can_open_position('ETH-USDT'))[0])
        await self._close(rm, -3.9)
        ok, reason = await rm.can_open_position('ETH-USDT')
        self.assertFalse(ok)
        self.assertIn('losing trades', reason)
        await self._close(rm, 10.0)  # прибуткова угода ліміт не знімає
        self.assertFalse((await rm.can_open_position('ETH-USDT'))[0])
        self.assertFalse((await self._rm(db).can_open_position('ETH-USDT'))[0])  # рестарт
        with mock.patch.object(RiskManager, '_utc_day', return_value='2099-01-01'):
            self.assertTrue((await rm.can_open_position('ETH-USDT'))[0])

    async def test_custom_limit_and_off(self):
        db = FakeDb()
        db.rows['trading.max_daily_losses'] = '2'
        rm = self._rm(db)
        await self._close(rm, -1)
        self.assertTrue((await rm.can_open_position('ETH-USDT'))[0])
        await self._close(rm, -1)
        self.assertFalse((await rm.can_open_position('ETH-USDT'))[0])
        db.rows['trading.max_daily_losses'] = '0'
        self.assertTrue((await self._rm(db).can_open_position('ETH-USDT'))[0])

    async def test_api_validation(self):
        from fastapi import HTTPException
        from webapp.backend.routes.settings import set_risk_settings
        session = mock.MagicMock()
        sm = session.settings_manager
        sm.get_min_margin_usdt.return_value = 10.0
        sm.get_max_margin_usdt.return_value = 100.0
        sm.set_max_daily_losses = mock.AsyncMock()
        for bad in (-1, 1.5, 21, True):
            with self.assertRaises(HTTPException):
                await set_risk_settings({"max_daily_losses": bad}, session)
        await set_risk_settings({"max_daily_losses": 0}, session)
        sm.set_max_daily_losses.assert_awaited_once_with(0)


if __name__ == '__main__':
    unittest.main()
