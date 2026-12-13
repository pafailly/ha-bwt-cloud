"""Data coordinator for BWT Perla integration."""
import logging
from datetime import timedelta

import aiohttp

from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.const import CONF_USERNAME, CONF_PASSWORD

from .api import BwtCloudApi, BwtAuthError, BwtConnectionError, BwtApiError
from .const import (
    DOMAIN,
    CONF_SERIAL_NUMBER,
    CONF_INTERVAL_MAIN,
    CONF_INTERVAL_CONSUMPTION,
    DEFAULT_INTERVAL_MAIN,
    DEFAULT_INTERVAL_CONSUMPTION,
)

_LOGGER = logging.getLogger(__name__)


class BWTDataUpdateCoordinator(DataUpdateCoordinator):
    """Class to manage fetching BWT data."""

    def __init__(self, hass: HomeAssistant, entry) -> None:
        self.entry = entry
        self.receipt_line_key: str | None = None
        # None until the first success: loop.time() counts from machine boot, so
        # 0 would skip the main data until the uptime exceeds interval_main.
        self._last_main_update: float | None = None
        self._last_water_consumption: int = 0
        self._last_water_date: str | None = None

        # Use a dedicated session with cookie jar so login cookies persist
        # unsafe=True allows cookies for IP-based and non-standard domains
        self._cookie_jar = aiohttp.CookieJar(unsafe=True)
        self._session = aiohttp.ClientSession(cookie_jar=self._cookie_jar)

        self.api = BwtCloudApi(
            session=self._session,
            username=entry.data[CONF_USERNAME],
            password=entry.data[CONF_PASSWORD],
            serial_number=entry.data[CONF_SERIAL_NUMBER],
        )

        interval = entry.options.get(
            CONF_INTERVAL_CONSUMPTION,
            entry.data.get(CONF_INTERVAL_CONSUMPTION, DEFAULT_INTERVAL_CONSUMPTION),
        )

        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=timedelta(seconds=interval),
        )

    async def _async_update_data(self) -> dict:
        """Fetch data from BWT."""
        try:
            # Authenticate if needed
            if not self.receipt_line_key:
                self.receipt_line_key = await self.api.authenticate()

            data = dict(self.data) if self.data else {}

            # Main data (less frequent)
            interval_main = self.entry.options.get(
                CONF_INTERVAL_MAIN,
                self.entry.data.get(CONF_INTERVAL_MAIN, DEFAULT_INTERVAL_MAIN),
            )

            if (
                self._last_main_update is None
                or (self.hass.loop.time() - self._last_main_update) > interval_main
            ):
                try:
                    main_data = await self.api.get_main_data(self.receipt_line_key)
                    data.update(main_data)
                    self._last_main_update = self.hass.loop.time()
                    _LOGGER.debug("Main data updated")
                except BwtAuthError:
                    self.receipt_line_key = None
                    raise
                except BwtApiError as err:
                    _LOGGER.warning("Failed to update main data: %s", err)

            # Consumption data (frequent)
            try:
                consumption_data = await self.api.get_consumption_data(
                    self.receipt_line_key
                )
                # Around midnight BWT may briefly return the previous day again:
                # ignore it, or that day would be counted twice.
                previous_date = data.get("last_date")
                if (consumption_data.get("last_date") or "") >= (previous_date or ""):
                    data.update(consumption_data)
                _LOGGER.debug("Consumption data updated")
            except BwtAuthError:
                self.receipt_line_key = None
                raise
            except BwtApiError as err:
                _LOGGER.warning("Failed to update consumption data: %s", err)

            # Calculate water increment
            if "water_consumption" in data:
                current = data["water_consumption"]
                if self._last_water_date is None:
                    data["water_increment"] = 0
                elif data["last_date"] != self._last_water_date:
                    data["water_increment"] = current
                else:
                    data["water_increment"] = max(
                        current - self._last_water_consumption, 0
                    )
                self._last_water_consumption = current
                self._last_water_date = data["last_date"]

            if not data or len(data) < 3:
                raise UpdateFailed("Insufficient data received")

            return data

        except (BwtAuthError, BwtConnectionError) as err:
            self.receipt_line_key = None
            raise UpdateFailed(f"Error communicating with API: {err}") from err
        except UpdateFailed:
            raise
        except Exception as err:
            _LOGGER.error("Error fetching BWT data: %s", err)
            raise UpdateFailed(f"Error communicating with API: {err}") from err

    async def async_shutdown(self) -> None:
        """Close the API session."""
        await self._session.close()
        await super().async_shutdown()
