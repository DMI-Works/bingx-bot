import logging
import json
from typing import Any

from ..database import Database
from ..events import EventBus, Event, EventType


logger = logging.getLogger(__name__)

TRADING_ENABLED_KEY = 'trading.enabled'
WHITELIST_KEY = 'trading.whitelist_symbols'
BLACKLIST_KEY = 'trading.blacklist_symbols'
EMERGENCY_KEY = 'emergency'
MIN_MARGIN_KEY = 'trading.min_margin_usdt'
MAX_MARGIN_KEY = 'trading.max_margin_usdt'
MAX_STOP_ROI_KEY = 'trading.max_stop_roi_percent'
MAX_OPEN_POSITIONS_KEY = 'trading.max_open_positions'
DAILY_LOSS_LIMIT_KEY = 'trading.daily_loss_limit_usdt'
MAX_DAILY_LOSSES_KEY = 'trading.max_daily_losses'

# Мінімальна маржа однієї угоди (USDT), якщо в Mongo ще нічого не записано.
DEFAULT_MIN_MARGIN_USDT = 10.0
# Максимальна маржа однієї угоди (USDT), якщо в Mongo ще нічого не записано. 0 = без стелі.
DEFAULT_MAX_MARGIN_USDT = 100.0
# Максимальний збиток на стопі, % ROI від маржі. Ліквідація — близько 100%
# мінус maintenance margin, тож стоп має стояти помітно раніше.
DEFAULT_MAX_STOP_ROI_PERCENT = 30.0
MAX_STOP_ROI_LIMIT = 90.0
# Верхня межа ліміту одночасних позицій із мініаппу (захист від опечатки)
MAX_OPEN_POSITIONS_LIMIT = 50
# Після N збиткових угод за добу UTC нові входи блокуються до 00:00 UTC.
# Бектест TsMomentum 2024-2026 (10 монет, max 3 позиції): з 1 — плюс у всіх
# трьох періодах, гірший день -2.5R замість -21R; збиток у $ як ліміт працює
# гірше (прибуткові угоди «обнуляють» його і бот далі пиляє боковик). 0 = вимкнено.
DEFAULT_MAX_DAILY_LOSSES = 1
MAX_DAILY_LOSSES_LIMIT = 20

_LEGACY_BOOLS = {'True': True, 'False': False}


class SettingsManager:
    """Runtime-налаштування в колекції settings (значення — JSON-рядки) з
    кешем у пам'яті. Кожна зміна публікує SETTINGS_CHANGED."""

    def __init__(self, db: Database, event_bus: EventBus):
        self.db = db
        self.event_bus = event_bus
        self.cache = {}
        logger.info("SettingsManager initialized")

    def get(self, key: str, default: Any = None) -> Any:
        if key in self.cache:
            return self.cache[key]

        value = self.db.get_setting(key)
        if value is None:
            return default

        parsed_value = self._decode(value)
        self.cache[key] = parsed_value
        return parsed_value

    @staticmethod
    def _decode(raw: str) -> Any:
        # Раніше bool писався як str(value) -> "True"/"False", а json.loads їх
        # не розуміє: після рестарту поверталась НЕпорожня строка "False",
        # тобто вимкнений kill-switch читався як увімкнений. Старі записи
        # мапимо явно; нові пишуться через json.dumps ("true"/"false").
        if raw in _LEGACY_BOOLS:
            return _LEGACY_BOOLS[raw]
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            return raw

    async def set(self, key: str, value: Any) -> None:
        logger.info(f"Setting updated: {key} = {value}")

        try:
            value_str = json.dumps(value)
        except (TypeError, ValueError):
            value_str = str(value)
        self.db.save_setting(key, value_str)
        self.cache[key] = value

        await self.event_bus.publish(Event(
            type=EventType.SETTINGS_CHANGED,
            data={'key': key, 'value': value},
            source="SettingsManager"
        ))

    # ---------- глобальний kill-switch ----------

    def get_trading_enabled(self) -> bool:
        return self.get(TRADING_ENABLED_KEY, False)

    async def set_trading_enabled(self, enabled: bool) -> None:
        await self.set(TRADING_ENABLED_KEY, enabled)

    # ---------- мінімальна маржа угоди (мініапп «Налаштування» -> «Ризик») ----------

    def get_min_margin_usdt(self) -> float:
        try:
            return max(0.0, float(self.get(MIN_MARGIN_KEY, DEFAULT_MIN_MARGIN_USDT)))
        except (TypeError, ValueError):
            return DEFAULT_MIN_MARGIN_USDT

    async def set_min_margin_usdt(self, value: float) -> None:
        await self.set(MIN_MARGIN_KEY, float(value))

    def get_max_margin_usdt(self) -> float:
        try:
            return max(0.0, float(self.get(MAX_MARGIN_KEY, DEFAULT_MAX_MARGIN_USDT)))
        except (TypeError, ValueError):
            return DEFAULT_MAX_MARGIN_USDT

    async def set_max_margin_usdt(self, value: float) -> None:
        await self.set(MAX_MARGIN_KEY, float(value))

    def get_max_stop_roi_percent(self) -> float:
        try:
            value = float(self.get(MAX_STOP_ROI_KEY, DEFAULT_MAX_STOP_ROI_PERCENT))
        except (TypeError, ValueError):
            return DEFAULT_MAX_STOP_ROI_PERCENT
        return min(max(value, 0.0), MAX_STOP_ROI_LIMIT)

    async def set_max_stop_roi_percent(self, value: float) -> None:
        await self.set(MAX_STOP_ROI_KEY, float(value))

    def get_max_open_positions(self):
        """Ліміт одночасних позицій із мініаппу або None (діє значення з config.yaml)."""
        value = self.get(MAX_OPEN_POSITIONS_KEY)
        return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None

    async def set_max_open_positions(self, value: int) -> None:
        await self.set(MAX_OPEN_POSITIONS_KEY, int(value))

    def get_daily_loss_limit_usdt(self) -> float:
        """Денний ліміт збитку (USDT, доба UTC). 0 = вимкнено."""
        try:
            return max(0.0, float(self.get(DAILY_LOSS_LIMIT_KEY, 0.0)))
        except (TypeError, ValueError):
            return 0.0

    def get_max_daily_losses(self) -> int:
        """Скільки збиткових угод за добу UTC дозволено до блокування входів. 0 = вимкнено."""
        value = self.get(MAX_DAILY_LOSSES_KEY, DEFAULT_MAX_DAILY_LOSSES)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return DEFAULT_MAX_DAILY_LOSSES
        return int(min(max(value, 0), MAX_DAILY_LOSSES_LIMIT))

    async def set_max_daily_losses(self, value: int) -> None:
        await self.set(MAX_DAILY_LOSSES_KEY, int(value))

    # ---------- whitelist / blacklist монет (мініапп «Монети») ----------

    async def _add_to_list(self, key: str, symbol: str) -> None:
        symbols = list(self.get(key, []))
        if symbol not in symbols:
            await self.set(key, symbols + [symbol])

    async def _remove_from_list(self, key: str, symbol: str) -> None:
        symbols = list(self.get(key, []))
        if symbol in symbols:
            symbols.remove(symbol)
            await self.set(key, symbols)

    def get_whitelist_symbols(self) -> list:
        return self.get(WHITELIST_KEY, [])

    async def add_whitelist_symbol(self, symbol: str) -> None:
        await self._add_to_list(WHITELIST_KEY, symbol)

    async def remove_whitelist_symbol(self, symbol: str) -> None:
        await self._remove_from_list(WHITELIST_KEY, symbol)

    def get_blacklist_symbols(self) -> list:
        return self.get(BLACKLIST_KEY, [])

    async def add_blacklist_symbol(self, symbol: str) -> None:
        await self._add_to_list(BLACKLIST_KEY, symbol)

    async def remove_blacklist_symbol(self, symbol: str) -> None:
        await self._remove_from_list(BLACKLIST_KEY, symbol)

    # ---------- аварійна зупинка (Telegram /emergency) ----------

    def get_emergency_stop_status(self) -> dict:
        return self.get(EMERGENCY_KEY, {'active': False, 'close_positions': False})

    async def activate_emergency_stop(self, close_positions: bool = False) -> None:
        await self.set(EMERGENCY_KEY, {'active': True, 'close_positions': close_positions})

        await self.event_bus.publish(Event(
            type=EventType.EMERGENCY_STOP_ACTIVATED,
            data={'close_positions': close_positions},
            source="SettingsManager"
        ))

    async def deactivate_emergency_stop(self) -> None:
        await self.set(EMERGENCY_KEY, {'active': False, 'close_positions': False})

        await self.event_bus.publish(Event(
            type=EventType.EMERGENCY_STOP_DEACTIVATED,
            data={},
            source="SettingsManager"
        ))
