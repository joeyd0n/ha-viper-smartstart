"""Persistent count of Viper API calls."""

from __future__ import annotations

from collections.abc import Callable

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import DOMAIN

SAVE_DELAY = 10


class ApiCallCounter:
    """Counts API calls per calendar year.

    Lives outside the sensor so that calls made while setup is failing and
    being retried are counted too.
    """

    def __init__(self, hass: HomeAssistant, entry_id: str) -> None:
        """Initialize the counter."""
        self._store: Store[dict[str, int]] = Store(
            hass, 1, f"{DOMAIN}.{entry_id}.api_calls"
        )
        self._data = {"year": dt_util.now().year, "count": 0}
        self.on_change: Callable[[], None] | None = None

    async def async_load(self) -> None:
        """Load the saved count."""
        self._data = await self._store.async_load() or self._data

    @property
    def count(self) -> int:
        """Calls made this year."""
        return self._data["count"] if self._data["year"] == dt_util.now().year else 0

    @callback
    def record(self) -> None:
        """Count one call."""
        self._data = {"year": dt_util.now().year, "count": self.count + 1}
        self._store.async_delay_save(lambda: self._data, SAVE_DELAY)
        if self.on_change:
            self.on_change()
