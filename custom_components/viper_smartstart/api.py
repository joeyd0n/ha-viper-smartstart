"""API client for Viper SmartStart."""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass, field, fields, replace
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

import aiohttp

from .const import (
    API_COMMAND_URL,
    API_DEVICE_INFO_URL,
    API_DEVICES_URL,
    API_LOGIN_URL,
    CMD_ARM,
    CMD_DISARM,
    CMD_LOCATE,
    CMD_READ_ACTIVE,
    CMD_READ_CURRENT,
    CMD_READ_EXTENDED,
    CMD_REMOTE,
)

_LOGGER = logging.getLogger(__name__)

# Refresh the token this many seconds before its stated expiry so an in-flight
# request never races the expiration boundary.
TOKEN_EXPIRY_MARGIN = 60

# Values >= this are treated as epoch milliseconds; below it, epoch seconds.
_EPOCH_MS_THRESHOLD = 1e12

# "The command requested is not valid for this device."
_ERROR_NOT_SUPPORTED = 4


class ViperAuthError(Exception):
    """Authentication error."""


class ViperApiError(Exception):
    """API error."""


@dataclass
class VehicleStatus:
    """Vehicle status data."""

    latitude: float | None = None
    longitude: float | None = None
    speed: str | None = None
    heading: int | None = None
    battery_voltage: float | None = None
    signal_strength: float | None = None
    temperature: float | None = None  # °C
    satellites: float | None = None
    last_fix: datetime | None = None
    address: str | None = None
    doors_locked: bool | None = None
    doors_open: bool | None = None
    remote_starter_active: bool | None = None
    ignition_on: bool | None = None
    trunk_open: bool | None = None
    hood_open: bool | None = None
    security_system_armed: bool | None = None
    alarm_triggered: bool | None = None
    check_engine: bool | None = None
    panic_on: bool | None = None
    valet_on: bool | None = None

    @property
    def has_data(self) -> bool:
        """Whether the vehicle reported anything at all."""
        return any(getattr(self, f.name) is not None for f in fields(self))

    def filled_from(self, previous: VehicleStatus | None) -> VehicleStatus:
        """Return a copy with unreported fields taken from ``previous``.

        Engine and alarm states are never carried over: they end on their own,
        and acting on a stale engine state would make the toggle command do the
        opposite of what was asked.
        """
        if previous is None:
            return self
        return replace(
            self,
            **{
                f.name: getattr(previous, f.name)
                for f in fields(self)
                if getattr(self, f.name) is None and f.name not in _TRANSIENT_FIELDS
            },
        )


_TRANSIENT_FIELDS = (
    "remote_starter_active",
    "ignition_on",
    "alarm_triggered",
    "panic_on",
)

# deviceStatus key -> VehicleStatus field
_DEVICE_STATUS_FIELDS = {
    "doorsLocked": "doors_locked",
    "doorsOpen": "doors_open",
    "remoteStarterActive": "remote_starter_active",
    "ignitionOn": "ignition_on",
    "trunkOpen": "trunk_open",
    "hoodOpen": "hood_open",
    "securitySystemArmed": "security_system_armed",
    "securitySystemTriggered": "alarm_triggered",
    "dtcCodePresent": "check_engine",
    "panicOn": "panic_on",
    "valetOn": "valet_on",
}


def _to_float(value: Any) -> float | None:
    """Convert an API value to float, or None if absent/unparseable."""
    try:
        return float(value)
    except (ValueError, TypeError):
        return None


def _error_text(payload: Any) -> str | None:
    """Return the API's ``errors`` value as text, if any."""
    errors = payload.get("errors") if isinstance(payload, dict) else None
    return str(errors) if errors else None


def _is_rejected(payload: dict[str, Any]) -> bool:
    """Whether the API said the device does not support the command."""
    return any(
        isinstance(error, dict) and error.get("code") == _ERROR_NOT_SUPPORTED
        for error in payload.get("errors") or []
    )


def _parse_position(text: str | None) -> VehicleStatus:
    """Parse the device list's position text.

    The format is undocumented, so accept only the two whose order is known:
    "lat, lon" and WKT "POINT(lon lat)".
    """
    numbers = [float(n) for n in re.findall(r"-?\d+\.\d+", text or "")]
    words = re.sub(r"[^a-z]", "", (text or "").lower())
    if len(numbers) != 2 or words not in ("", "point") or not any(numbers):
        return VehicleStatus()
    latitude, longitude = reversed(numbers) if words else numbers
    if abs(latitude) > 90 or abs(longitude) > 180:
        return VehicleStatus()
    return VehicleStatus(latitude=latitude, longitude=longitude)


def _parse_temperature(value: dict[str, Any] | None) -> float | None:
    """Return °C from a reply's extra value, if it is labelled a temperature.

    The labels are undocumented, so without a clear unit return nothing.
    """
    value = value or {}
    labels = " ".join(
        str(value.get(key) or "") for key in ("valueName", "valueType", "valueUnit")
    ).lower()
    if not re.search(r"temp|deg|°|fahrenheit|celsius", labels):
        return None
    text = str(value.get("textValue") or "").lower()
    number = value.get("numericalValue")
    if number is None and (match := re.search(r"-?\d+(\.\d+)?", text)):
        number = match[0]
    number = _to_float(number)
    unit = re.search(
        r"(?<![a-z])(?:deg(?:rees?)?)?\s*([cf])(?:elsius|ahrenheit)?(?![a-z])",
        f"{str(value.get('valueUnit') or '').lower()} {text}",
    )
    if number is None or unit is None:
        return None
    return number if unit[1] == "c" else (number - 32) * 5 / 9


def _parse_status(payload: dict[str, Any]) -> VehicleStatus:
    """Parse the device block that every command reply shares.

    Which fields are filled in depends on the command and the module, so parse
    all of them from any reply. Any level may be null.
    """
    results = payload.get("results") or {}
    device = results.get("device") or {}
    device_status = device.get("deviceStatus") or {}
    return VehicleStatus(
        latitude=_to_float(device.get("latitude")),
        longitude=_to_float(device.get("longitude")),
        speed=device.get("speed"),
        heading=device.get("heading"),
        battery_voltage=_to_float(device.get("batteryVoltage")),
        signal_strength=_to_float(device.get("rssi")),
        temperature=_parse_temperature(results.get("commandResponseValue")),
        satellites=_to_float(device.get("satellites")),
        last_fix=ViperApi._parse_expiration(device.get("timeOfFix")),
        address=device.get("address"),
        **{
            name: bool(device_status[key])
            for key, name in _DEVICE_STATUS_FIELDS.items()
            if device_status.get(key) is not None
        },
    )


@dataclass
class Vehicle:
    """Vehicle data."""

    id: str
    name: str
    make: str | None = None
    model: str | None = None
    year: str | None = None
    status: VehicleStatus | None = None
    module_info: dict[str, Any] = field(default_factory=dict)


class ViperApi:
    """Viper SmartStart API client."""

    def __init__(
        self,
        username: str,
        password: str,
        session: aiohttp.ClientSession | None = None,
        on_request: Callable[[], None] = lambda: None,
    ) -> None:
        """Initialize the API client."""
        self._on_request = on_request
        self._username = username
        self._password = password
        self._session = session
        self._access_token: str | None = None
        self._token_expires_at: datetime | None = None
        self._own_session = False
        self._auth_lock = asyncio.Lock()
        # (device, command) pairs the API refused, not sent again to save quota.
        self._rejected: set[tuple[str, str]] = set()

    async def _get_session(self) -> aiohttp.ClientSession:
        """Get or create aiohttp session."""
        if self._session is None:
            self._session = aiohttp.ClientSession()
            self._own_session = True
        return self._session

    async def close(self) -> None:
        """Close the session if we own it."""
        if self._own_session and self._session:
            await self._session.close()
            self._session = None

    @property
    def is_authenticated(self) -> bool:
        """Whether the client holds a present, unexpired access token."""
        return self._is_token_valid()

    def _is_token_valid(self) -> bool:
        """Return True iff a token exists and has not (nearly) expired."""
        if not self._access_token:
            return False
        if self._token_expires_at is None:
            return True
        margin = timedelta(seconds=TOKEN_EXPIRY_MARGIN)
        return datetime.now(timezone.utc) < self._token_expires_at - margin

    def _clear_token(self) -> None:
        """Drop the current token so ``is_authenticated`` reflects reality."""
        self._access_token = None
        self._token_expires_at = None

    @staticmethod
    def _parse_expiration(value: Any) -> datetime | None:
        """Parse a login-response expiration into a UTC datetime, defensively.

        int/float below ``_EPOCH_MS_THRESHOLD`` are epoch seconds, at or above
        it epoch milliseconds. Strings are ISO 8601 (a trailing ``Z`` is
        accepted and a naive result is assumed UTC). Anything unparseable or
        missing returns ``None`` and never raises.
        """
        if value is None or isinstance(value, bool):
            return None
        try:
            if isinstance(value, (int, float)):
                seconds = value / 1000.0 if value >= _EPOCH_MS_THRESHOLD else float(value)
                return datetime.fromtimestamp(seconds, tz=timezone.utc)
            if isinstance(value, str):
                text = value.strip()
                if not text:
                    return None
                if text.endswith("Z"):
                    text = text[:-1] + "+00:00"
                parsed = datetime.fromisoformat(text)
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=timezone.utc)
                return parsed
        except (ValueError, OverflowError, OSError):
            _LOGGER.debug("Could not parse token expiration value")
            return None
        _LOGGER.debug("Unrecognized token expiration type: %s", type(value).__name__)
        return None

    async def _ensure_authenticated(self) -> None:
        """Proactively (re)authenticate if the token is missing or expired.

        Double-checked under a lock so concurrent callers trigger exactly one
        login POST rather than a stampede.
        """
        if self._is_token_valid():
            return
        async with self._auth_lock:
            if self._is_token_valid():
                return
            await self.authenticate()

    async def authenticate(self) -> bool:
        """Perform the login POST and store the resulting token.

        A 401/403 means bad credentials (raises ``ViperAuthError``); any other
        non-200 is a server-side fault (raises ``ViperApiError``) and must not
        trigger Home Assistant's reauth flow.
        """
        session = await self._get_session()

        _LOGGER.debug("Attempting authentication for user: %s", self._username)

        # Clear first so a failed login leaves ``is_authenticated`` False.
        self._clear_token()

        self._on_request()
        try:
            async with session.post(
                API_LOGIN_URL,
                data={"username": self._username, "password": self._password},
            ) as response:
                _LOGGER.debug("Auth response status: %s", response.status)

                if response.status in (401, 403):
                    raise ViperAuthError(f"Authentication failed: {response.status}")
                if response.status != 200:
                    raise ViperApiError(
                        f"Authentication server error: {response.status}"
                    )

                data = await response.json()
                _LOGGER.debug("Auth response keys: %s", list(data.keys()))

                auth_token = (data.get("results") or {}).get("authToken")
                access_token = (auth_token or {}).get("accessToken")
                if not access_token:
                    # A 200 with a body missing the token is a server anomaly,
                    # not a credential rejection (those are 401/403). Raise
                    # ViperApiError so this does not escalate to HA's reauth
                    # prompt.
                    _LOGGER.debug(
                        "Invalid auth response structure; top-level keys: %s",
                        list(data.keys()),
                    )
                    raise ViperApiError("Invalid authentication response")

                self._access_token = access_token
                self._token_expires_at = self._parse_expiration(
                    auth_token.get("expiration")
                )
                _LOGGER.debug("Authentication successful")
                return True

        except aiohttp.ContentTypeError as err:
            _LOGGER.debug("Invalid content type during auth: %s", err)
            raise ViperApiError(f"Invalid response format: {err}") from err
        except aiohttp.ClientError as err:
            _LOGGER.debug("Connection error during auth: %s", err)
            raise ViperApiError(f"Connection error: {err}") from err

    async def _authenticated_request(
        self,
        request_factory: Callable[[aiohttp.ClientSession, dict[str, str]], Any],
        *,
        error_label: str,
    ) -> dict[str, Any]:
        """Issue an authenticated request, refreshing the token as needed.

        Proactively ensures a valid token, then on an HTTP 401 clears the
        token, re-logs-in once, and retries the request once. Only a second
        401 surfaces as ``ViperAuthError`` — routine expiries are invisible to
        callers.
        """
        await self._ensure_authenticated()
        session = await self._get_session()

        try:
            # Snapshot the token we are about to use so that, on a 401, we can
            # tell whether a concurrent caller has already refreshed it.
            token_snapshot = self._access_token
            status, data = await self._issue(session, request_factory)
            if status == 401:
                # Serialize the reactive re-login: only clear and re-authenticate
                # if the token is still the one we used (or was cleared). If a
                # concurrent 401 handler already obtained a fresh token, reuse it
                # rather than clobbering it and firing a redundant login.
                async with self._auth_lock:
                    if self._access_token is None or self._access_token == token_snapshot:
                        await self.authenticate()
                status, data = await self._issue(session, request_factory)
                if status == 401:
                    raise ViperAuthError("Authentication rejected after re-login")
            if status != 200:
                detail = _error_text(data)
                raise ViperApiError(
                    f"{error_label}: {status}" + (f" ({detail})" if detail else "")
                )
            if data is None:
                # A 200 with a null/empty JSON body; callers would crash on
                # ``.get()``. Treat it as a server anomaly.
                raise ViperApiError(f"{error_label}: empty response body")
            return data
        except aiohttp.ClientError as err:
            raise ViperApiError(f"Connection error: {err}") from err

    async def _issue(
        self,
        session: aiohttp.ClientSession,
        request_factory: Callable[[aiohttp.ClientSession, dict[str, str]], Any],
    ) -> tuple[int, dict[str, Any] | None]:
        """Send one request; return (status, parsed json or None)."""
        headers = self._get_headers()
        self._on_request()
        async with request_factory(session, headers) as response:
            if response.status == 200:
                return response.status, await response.json()
            try:
                return response.status, await response.json()
            except (aiohttp.ClientError, ValueError):
                return response.status, None

    def _get_headers(self) -> dict[str, str]:
        """Get authorization headers."""
        if not self._access_token:
            raise ViperAuthError("Not authenticated")
        return {"Authorization": f"Bearer {self._access_token}"}

    async def _get(self, url: str) -> dict[str, Any]:
        """Issue an authenticated GET."""

        def factory(session: aiohttp.ClientSession, headers: dict[str, str]):
            return session.get(url, headers=headers)

        return await self._authenticated_request(factory, error_label="API error")

    async def get_vehicles(self) -> list[Vehicle]:
        """Get list of vehicles."""
        data = await self._get(API_DEVICES_URL)
        devices = (data.get("results") or {}).get("devices") or []

        vehicles = []
        for device in devices:
            device_id = device.get("id")
            vehicle = Vehicle(
                id=str(device_id),
                name=device.get("name", f"Vehicle {device_id}"),
                make=device.get("make"),
                model=device.get("model"),
                year=device.get("year"),
                status=replace(
                    _parse_position(device.get("lastKnownLocation")),
                    address=device.get("lastKnownAddress"),
                ),
            )
            vehicles.append(vehicle)

        return vehicles

    async def _send_command(self, device_id: str, command: str) -> dict[str, Any]:
        """Send a command to a vehicle."""

        def factory(session: aiohttp.ClientSession, headers: dict[str, str]):
            return session.post(
                API_COMMAND_URL,
                headers=headers,
                json={"command": command, "deviceId": device_id},
            )

        return await self._authenticated_request(factory, error_label="Command failed")

    async def get_vehicle_status(self, device_id: str) -> VehicleStatus:
        """Get vehicle status by combining active and current status."""
        if {
            (device_id, CMD_READ_ACTIVE),
            (device_id, CMD_READ_CURRENT),
        } <= self._rejected:
            return await self._read_extended_status(device_id, [])

        # Fetch both status types concurrently
        active_task = self._send_command(device_id, CMD_READ_ACTIVE)
        current_task = self._send_command(device_id, CMD_READ_CURRENT)

        active_result, current_result = await asyncio.gather(
            active_task, current_task, return_exceptions=True
        )

        _LOGGER.debug("Active result for %s: %s", device_id, active_result)
        _LOGGER.debug("Current result for %s: %s", device_id, current_result)

        active_ok = not isinstance(active_result, Exception) and active_result is not None
        current_ok = (
            not isinstance(current_result, Exception) and current_result is not None
        )

        # If both status reads failed, surface the error instead of silently
        # returning an empty status. Swallowing it would wipe good state to
        # "unknown" and, on token expiry, never trigger re-authentication.
        if not active_ok and not current_ok:
            for result in (active_result, current_result):
                if isinstance(result, ViperAuthError):
                    raise result
            for result in (active_result, current_result):
                if isinstance(result, Exception):
                    raise ViperApiError(
                        f"Failed to read status for {device_id}: {result}"
                    ) from result
            raise ViperApiError(f"No status returned for {device_id}")

        # Either reply may carry any field, depending on the module, so merge
        # them; read_current wins where both report a value.
        status = VehicleStatus()
        reasons: list[str] = []
        for command, result in (
            (CMD_READ_ACTIVE, active_result),
            (CMD_READ_CURRENT, current_result),
        ):
            if result is None or isinstance(result, Exception):
                _LOGGER.warning("%s failed for %s: %s", command, device_id, result)
                continue
            if reason := _error_text(result):
                reasons.append(f"{command}: {reason}")
            if _is_rejected(result):
                self._rejected.add((device_id, command))
            parsed = _parse_status(result)
            status = replace(
                status,
                **{k: v for k, v in vars(parsed).items() if v is not None},
            )

        if not status.has_data:
            status = await self._read_extended_status(device_id, reasons)
        return status

    async def _read_extended_status(
        self, device_id: str, reasons: list[str]
    ) -> VehicleStatus:
        """Try the fallback status command after both reads came back empty.

        A device that does not support it is not asked again, to save quota.
        """
        status = VehicleStatus()
        if (device_id, CMD_READ_EXTENDED) not in self._rejected:
            try:
                result = await self._send_command(device_id, CMD_READ_EXTENDED)
            except ViperApiError as err:
                reasons.append(f"{CMD_READ_EXTENDED}: {err}")
            else:
                _LOGGER.debug("Extended result for %s: %s", device_id, result)
                status = _parse_status(result)
                if reason := _error_text(result):
                    reasons.append(f"{CMD_READ_EXTENDED}: {reason}")
                if _is_rejected(result):
                    self._rejected.add((device_id, CMD_READ_EXTENDED))
        if not status.has_data:
            _LOGGER.warning(
                "Viper returned no status data for vehicle %s (%s)",
                device_id,
                "; ".join(reasons) or "no reason given",
            )
        return status

    async def _run_action(self, device_id: str, command: str) -> VehicleStatus | None:
        """Send an action command.

        Returns the vehicle status contained in the reply (possibly empty), or
        None if the command was not accepted.
        """
        result = await self._send_command(device_id, command)
        _LOGGER.debug("Reply to %s for %s: %s", command, device_id, result)
        if not result.get("results"):
            if reason := _error_text(result):
                raise ViperApiError(reason)
            return None
        return _parse_status(result)

    async def remote_start(self, device_id: str) -> VehicleStatus | None:
        """Send the remote command, which TOGGLES the engine on or off."""
        return await self._run_action(device_id, CMD_REMOTE)

    async def lock(self, device_id: str) -> VehicleStatus | None:
        """Send lock (arm) command."""
        return await self._run_action(device_id, CMD_ARM)

    async def unlock(self, device_id: str) -> VehicleStatus | None:
        """Send unlock (disarm) command."""
        return await self._run_action(device_id, CMD_DISARM)

    async def locate(self, device_id: str) -> VehicleStatus | None:
        """Ask the vehicle for its GPS position."""
        result = await self._send_command(device_id, CMD_LOCATE)
        _LOGGER.debug("Reply to %s for %s: %s", CMD_LOCATE, device_id, result)
        status = _parse_status(result)
        if status.latitude is None or status.longitude is None:
            # Some modules only update the position in the device list.
            data = await self._get(API_DEVICES_URL)
            device = next(
                (
                    device
                    for device in (data.get("results") or {}).get("devices") or []
                    if str(device.get("id")) == device_id
                ),
                {},
            )
            text = device.get("lastKnownLocation")
            position = _parse_position(text)
            if position.latitude is None:
                # Show the shape only: the text can hold the address.
                shape = re.sub(r"\d", "9", re.sub(r"[^\W\d_]", "a", str(text or "")))
                raise ViperApiError(
                    _error_text(result) or f"no usable position from Viper ({shape!r})"
                )
            status = replace(
                status,
                latitude=position.latitude,
                longitude=position.longitude,
                address=status.address or device.get("lastKnownAddress"),
            )
        return status

    async def get_module_info(self, device_id: str) -> dict[str, Any]:
        """Return facts about the module, such as carrier and firmware."""
        data = await self._get(API_DEVICE_INFO_URL.format(device_id))
        return data.get("results") or {}

    async def get_raw_replies(self, device_id: str) -> dict[str, Any]:
        """Return every unparsed reply about a vehicle, for diagnostics."""
        replies: dict[str, Any] = {}
        for name, request in (
            ("devices", self._get(API_DEVICES_URL)),
            ("info", self._get(API_DEVICE_INFO_URL.format(device_id))),
            *(
                (command, self._send_command(device_id, command))
                for command in (
                    CMD_READ_ACTIVE,
                    CMD_READ_CURRENT,
                    CMD_READ_EXTENDED,
                    CMD_LOCATE,
                )
            ),
        ):
            try:
                replies[name] = await request
            except (ViperAuthError, ViperApiError, ValueError) as err:
                # The error can quote the URL, which holds the device ID.
                replies[name] = {"message": str(err).replace(device_id, "<id>")}
        return replies
