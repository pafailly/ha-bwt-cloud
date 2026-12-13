"""Async API client for BWT Mon Service cloud."""
import logging
import json
import re
import html as html_lib
from datetime import datetime
from urllib.parse import urljoin, urlsplit

import aiohttp
from bs4 import BeautifulSoup

from homeassistant.util import dt as dt_util

from .const import (
    BWT_BASE_URL,
    BWT_LOGIN_URL,
    BWT_DASHBOARD_URL,
    BWT_SUMMARY_URL,
    BWT_LIVE_COMPONENT_PATH,
    BWT_LOAD_CONSO_ACTION,
)

_LOGGER = logging.getLogger(__name__)

CONNECT_TIMEOUT = aiohttp.ClientTimeout(connect=10, total=30)


class BwtApiError(Exception):
    """Base exception for BWT API errors."""


class BwtAuthError(BwtApiError):
    """Authentication failed."""


class BwtConnectionError(BwtApiError):
    """Connection to BWT service failed."""


class BwtCloudApi:
    """Async client for the BWT Mon Service cloud API."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        username: str,
        password: str,
        serial_number: str,
    ) -> None:
        self._session = session
        self._username = username
        self._password = password
        self._serial_number = serial_number
        self._authenticated = False

    async def authenticate(self) -> str:
        """Login and return the receipt_line_key for the configured device.

        Raises BwtAuthError on bad credentials, BwtConnectionError on network issues.
        """
        try:
            resp = await self._session.post(
                BWT_LOGIN_URL,
                data={"_username": self._username, "_password": self._password},
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                timeout=CONNECT_TIMEOUT,
            )
        except (aiohttp.ClientError, TimeoutError) as err:
            raise BwtConnectionError(f"Cannot connect to BWT service: {err}") from err

        if resp.status in (401, 403):
            raise BwtAuthError("Authentication failed: invalid credentials")
        if resp.status != 200:
            raise BwtApiError(f"Unexpected status {resp.status} during login")

        self._authenticated = True
        _LOGGER.info("BWT authentication successful")

        # Fetch dashboard to find receipt_line_key for our serial number
        try:
            resp = await self._session.get(
                BWT_DASHBOARD_URL, timeout=CONNECT_TIMEOUT
            )
        except (aiohttp.ClientError, TimeoutError) as err:
            raise BwtConnectionError(f"Cannot fetch dashboard: {err}") from err

        text = await resp.text()
        soup = BeautifulSoup(text, "html.parser")

        links = soup.find_all("a", href=re.compile(r"/device\?receiptLineKey="))
        for link in links:
            info_div = link.find("div", class_="informations")
            if info_div:
                serial_span = info_div.find(
                    "span", string=re.compile(self._serial_number)
                )
                if serial_span:
                    href = link.get("href")
                    match = re.search(r"receiptLineKey=([^&]+)", href)
                    if match:
                        key = match.group(1)
                        _LOGGER.info("Receipt line key found: %s", key)
                        return key

        raise BwtApiError(
            f"Serial number {self._serial_number} not found in dashboard"
        )

    async def get_main_data(self, receipt_line_key: str) -> dict:
        """Fetch main device data from the product-summary endpoint."""
        url = f"{BWT_SUMMARY_URL}/{receipt_line_key}"

        try:
            resp = await self._session.get(url, timeout=CONNECT_TIMEOUT)
        except (aiohttp.ClientError, TimeoutError) as err:
            raise BwtConnectionError(f"Cannot fetch main data: {err}") from err

        if resp.status in (401, 403):
            self._authenticated = False
            raise BwtAuthError("Session expired")
        if resp.status != 200:
            raise BwtApiError(f"Main data request failed with status {resp.status}")

        data = await resp.json()

        result = {
            "online": data.get("online", False),
            "standby": data.get("data", {}).get("standBy", False),
            "salt": data.get("data", {}).get("salt"),
        }

        code_mapping = {
            "resinVol": "resin_vol",
            "inHardness": "in_hardness",
            "outHardness": "out_hardness",
            "pressure": "pressure",
            "salt": "salt",
            "volOK": "vol_ok",
            "rssiLevel": "wifi_signal",
        }

        categories = data.get("dataCategories", {})
        for _category_name, category_data in categories.items():
            if isinstance(category_data, list):
                for item in category_data:
                    code = item.get("code")
                    value = item.get("value")
                    if code and value is not None and code in code_mapping:
                        result[code_mapping[code]] = value
                        _LOGGER.debug(
                            "Mapped '%s' -> '%s': %s", code, code_mapping[code], value
                        )

        _LOGGER.debug("Main data retrieved: %s", result)
        return result

    async def get_consumption_data(self, receipt_line_key: str) -> dict:
        """Fetch consumption data by scraping the device page and calling loadConso."""
        device_url = f"{BWT_BASE_URL}/device?receiptLineKey={receipt_line_key}"

        try:
            resp = await self._session.get(device_url, timeout=CONNECT_TIMEOUT)
        except (aiohttp.ClientError, TimeoutError) as err:
            raise BwtConnectionError(
                f"Cannot fetch device page: {err}"
            ) from err

        if resp.status in (401, 403):
            self._authenticated = False
            raise BwtAuthError("Session expired")
        if resp.status != 200:
            raise BwtApiError(
                f"Device page returned status {resp.status}"
            )

        page_bytes = await resp.read()
        soup = BeautifulSoup(page_bytes, "html.parser")
        live_div = soup.find("div", {"data-controller": "live"})

        if not live_div:
            _LOGGER.warning(
                "Live div not found on device page (length=%d, url=%s)",
                len(page_bytes),
                str(resp.url),
            )
            raise BwtApiError("Live div not found on device page")

        props_value = live_div.get("data-live-props-value", "")
        props_decoded = html_lib.unescape(props_value)

        payload_data = {
            "props": json.loads(props_decoded),
            "updated": {},
            "args": {},
        }
        load_conso_url = _load_conso_url(live_div.get("data-live-url-value"))

        try:
            resp = await self._session.post(
                load_conso_url,
                data={"data": json.dumps(payload_data)},
                headers={
                    "Accept": "application/vnd.live-component+html",
                    "Content-Type": "application/x-www-form-urlencoded",
                    # Without this header the server answers 404, as if the
                    # component did not exist.
                    "X-Requested-With": "XMLHttpRequest",
                    "Origin": BWT_BASE_URL,
                    "Referer": device_url,
                },
                allow_redirects=True,
                timeout=CONNECT_TIMEOUT,
            )
        except (aiohttp.ClientError, TimeoutError) as err:
            raise BwtConnectionError(f"Cannot fetch consumption data: {err}") from err

        if resp.status in (401, 403):
            self._authenticated = False
            raise BwtAuthError("Session expired")
        if resp.status != 200:
            raise BwtApiError(
                f"loadConso returned status {resp.status}"
            )

        conso_bytes = await resp.read()
        soup = BeautifulSoup(conso_bytes, "html.parser")
        graph_div = soup.find("div", id="graph_device")

        if not graph_div:
            _LOGGER.warning(
                "graph_device div not found in loadConso response "
                "(length=%d, snippet=%.500s)",
                len(conso_bytes),
                conso_bytes[:500],
            )
            return {}

        dataset = graph_div.get("data-chart-dataset-value", "{}")
        salt_value = graph_div.get("data-chart-salt-value", "0")

        dataset_json = json.loads(html_lib.unescape(dataset))

        result: dict = {
            "salt_per_regen": int(salt_value),
        }

        # Parse refreshDate
        refresh_date_str = dataset_json.get("refreshDate")
        if refresh_date_str:
            result["refresh_date"] = _parse_datetime(refresh_date_str)

        lines = dataset_json.get("lines", [])
        _LOGGER.debug("Consumption dataset keys: %s, lines count: %d",
                       list(dataset_json.keys()), len(lines))
        latest = _latest_measured_line(lines)
        if latest:
            result["last_date"] = latest[0]
            result["regen_count"] = _measured_int(latest[1])
            result["power_outage"] = latest[2] is True
            result["water_consumption"] = _measured_int(latest[3])
            result["salt_alarm"] = latest[4] is True
            result["salt_consumption"] = (
                result["regen_count"] * result["salt_per_regen"]
            )
            result["last_update"] = _parse_datetime(latest[0])

        _LOGGER.debug("Consumption data retrieved: %s", result)
        return result

    @property
    def authenticated(self) -> bool:
        return self._authenticated


def _load_conso_url(live_url: str | None) -> str:
    """Return the loadConso action URL for the live component of the page."""
    url = urljoin(BWT_BASE_URL, live_url or BWT_LIVE_COMPONENT_PATH)
    if urlsplit(url)[:2] != urlsplit(BWT_BASE_URL)[:2]:
        raise BwtApiError(f"Unexpected live component URL: {url}")
    return f"{url.split('?')[0].rstrip('/')}/{BWT_LOAD_CONSO_ACTION}"


def _measured_int(value) -> int:
    """Convert a dataset value to int; BWT uses -1 for "not measured"."""
    return max(int(value or 0), 0)


def _latest_measured_line(lines: list) -> list | None:
    """Return the most recent daily line that has a water measurement.

    Line format: [date, regenerations, power outage, litres, salt alarm].
    """
    measured = [
        line
        for line in lines
        if len(line) >= 5 and line[0] and line[3] is not None and int(line[3]) >= 0
    ]
    return max(measured, key=lambda line: line[0], default=None)


def _parse_datetime(date_str: str):
    """Parse a datetime string in various ISO-ish formats, return UTC-aware datetime."""
    for fmt in (
        "%Y-%m-%dT%H:%M:%S.%f",
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%dT%H:%M:%S",
        "%Y-%m-%d",
    ):
        try:
            naive_dt = datetime.strptime(date_str, fmt)
            return dt_util.as_utc(naive_dt)
        except ValueError:
            continue
    _LOGGER.warning("Failed to parse datetime '%s'", date_str)
    return None
