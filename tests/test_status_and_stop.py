"""End-to-end tests for status parsing and remote stop, using Home Assistant.

Needs ``pytest-homeassistant-custom-component``; skipped without it.
Run with: ``pytest -o asyncio_mode=auto tests/test_status_and_stop.py``.
"""

from __future__ import annotations

from datetime import timedelta
from importlib.util import find_spec
import unittest

if find_spec("pytest_homeassistant_custom_component") is None:
    raise unittest.SkipTest("needs pytest-homeassistant-custom-component")

import pytest
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from custom_components.viper_smartstart.const import API_COMMAND_URL, API_DEVICES_URL
from custom_components.viper_smartstart.const import API_LOGIN_URL, DOMAIN

SWITCH = "switch.corolla_remote_start"
INFO_URL = "https://www.vcp.cloud/v1/devices/7/info"
REJECTED = {
    "errors": [
        {"code": 4, "message": "The command requested is not valid for this device."}
    ],
    "results": None,
}


def reply(battery=None, **device_status):
    """Build a reply in the shape the Viper API uses."""
    return {
        "results": {
            "device": {"batteryVoltage": battery, "deviceStatus": device_status}
        }
    }


@pytest.fixture(autouse=True)
def _custom_integrations(enable_custom_integrations):
    """Allow loading the integration from this repository."""


@pytest.fixture
async def viper(hass, aioclient_mock):
    """Return a factory that sets up the integration against scripted replies."""
    from pytest_homeassistant_custom_component.test_util.aiohttp import (
        AiohttpClientMockResponse,
    )

    class Viper:
        def __init__(self):
            self.sent = []
            self.replies = {}

        async def handle(self, method, url, data):
            self.sent.append(data["command"])
            answer = self.replies.get(data["command"], {"results": None})
            return AiohttpClientMockResponse(method, url, json=answer)

        async def setup(self, **replies):
            self.replies = replies
            entry = MockConfigEntry(
                domain=DOMAIN,
                data={"username": "u", "password": "p", "vehicles": ["7"]},
            )
            entry.add_to_hass(hass)
            assert await hass.config_entries.async_setup(entry.entry_id)
            await hass.async_block_till_done()
            self.sent.clear()

        async def call(self, service, entity=SWITCH, domain="switch"):
            await hass.services.async_call(
                domain, service, {"entity_id": entity}, blocking=True
            )

        @property
        def toggles(self):
            return self.sent.count("remote")

    fake = Viper()
    aioclient_mock.post(
        API_LOGIN_URL, json={"results": {"authToken": {"accessToken": "t"}}}
    )
    fake.device = {"id": 7, "name": "Corolla"}

    async def devices(method, url, data):
        payload = {"results": {"devices": [fake.device]}}
        return AiohttpClientMockResponse(method, url, json=payload)

    async def info(method, url, data):
        return AiohttpClientMockResponse(method, url, json={"results": fake.info})

    fake.info = {"carrier": "AT&T", "firmware": "1.0.43 (5b311b12-5e43)"}
    aioclient_mock.get(API_DEVICES_URL, side_effect=devices)
    aioclient_mock.get(INFO_URL, side_effect=info)
    aioclient_mock.post(API_COMMAND_URL, side_effect=fake.handle)
    return fake


def state(hass, entity):
    return hass.states.get(entity).state


async def test_fields_are_read_from_either_reply(hass, viper):
    """Ignition and battery may only be present in read_current."""
    await viper.setup(
        read_active=reply(doorsOpen=False, trunkOpen=False, hoodOpen=True),
        read_current=reply(12.6, ignitionOn=False, remoteStarterActive=False),
    )
    assert float(state(hass, "sensor.corolla_battery_voltage")) == 12.6
    assert state(hass, "binary_sensor.corolla_ignition") == "off"
    assert state(hass, "binary_sensor.corolla_doors_open") == "off"
    assert state(hass, "binary_sensor.corolla_hood_open") == "on"
    assert state(hass, SWITCH) == "off"


async def test_fallback_status_command(hass, viper):
    """A module rejecting both reads is asked with the extended command."""
    await viper.setup(
        read_active=REJECTED,
        read_current=REJECTED,
        req_extended_status=reply(12.1, doorsOpen=True),
    )
    assert float(state(hass, "sensor.corolla_battery_voltage")) == 12.1
    assert state(hass, "binary_sensor.corolla_doors_open") == "on"


async def test_no_data_is_logged_and_not_an_update(hass, viper, caplog):
    """Rejected reads explain themselves and leave Last Updated alone."""
    await viper.setup(
        read_active=REJECTED, read_current=REJECTED, req_extended_status=REJECTED
    )
    assert "not valid for this device" in caplog.text
    assert state(hass, "sensor.corolla_last_updated") == "unknown"
    await viper.call("press", "button.corolla_refresh_status", "button")
    await hass.async_block_till_done()
    assert "req_extended_status" not in viper.sent


async def test_sensors_fill_from_command_reply_and_survive_empty_reads(hass, viper):
    """The start reply feeds the sensors; a later empty read keeps them."""
    await viper.setup()
    viper.replies["remote"] = reply(13.0, doorsOpen=False, remoteStarterActive=True)
    await viper.call("turn_on")
    assert float(state(hass, "sensor.corolla_battery_voltage")) == 13.0
    assert state(hass, "binary_sensor.corolla_doors_open") == "off"
    assert state(hass, "sensor.corolla_last_updated") != "unknown"

    await hass.data[DOMAIN][next(iter(hass.data[DOMAIN]))].async_refresh()
    assert float(state(hass, "sensor.corolla_battery_voltage")) == 13.0
    assert state(hass, SWITCH) == "on"


async def test_stop_is_sent_when_state_is_never_reported(hass, viper):
    """The reported bug: turn off did nothing when the state was unknown."""
    await viper.setup()
    viper.replies["remote"] = {"results": {"ok": True}}
    await viper.call("turn_on")
    await hass.data[DOMAIN][next(iter(hass.data[DOMAIN]))].async_refresh()
    assert state(hass, SWITCH) == "on"
    await viper.call("turn_on")
    assert viper.toggles == 1

    await viper.call("turn_off")
    assert viper.toggles == 2
    assert state(hass, SWITCH) == "off"
    await viper.call("turn_off")
    assert viper.toggles == 2


async def test_stop_is_sent_with_no_prior_start(hass, viper):
    """E.g. started from the key fob."""
    await viper.setup()
    viper.replies["remote"] = {"results": {"ok": True}}
    await viper.call("turn_off")
    assert viper.toggles == 1


async def test_stop_works_with_ignition_reported_on(hass, viper):
    """Some vehicles report ignitionOn during a remote start."""
    running = reply(ignitionOn=True, remoteStarterActive=True)
    await viper.setup(read_current=running, remote=reply(remoteStarterActive=False))
    await viper.call("turn_off")
    assert viper.toggles == 1
    assert state(hass, SWITCH) == "off"


async def test_stop_refused_when_driving(hass, viper):
    await viper.setup(read_current=reply(ignitionOn=True))
    with pytest.raises(HomeAssistantError):
        await viper.call("turn_off")
    assert viper.toggles == 0


async def test_stop_rechecks_stale_off(hass, viper):
    """A cached 'off' is verified before the request is ignored."""
    await viper.setup(read_current=reply(remoteStarterActive=False))
    await viper.call("turn_off")
    assert viper.toggles == 0

    viper.replies["read_current"] = reply(remoteStarterActive=True)
    viper.replies["remote"] = reply(remoteStarterActive=False)
    await viper.call("turn_off")
    assert viper.toggles == 1


async def test_stop_that_started_the_engine_is_reported(hass, viper):
    await viper.setup(remote=reply(remoteStarterActive=True))
    with pytest.raises(HomeAssistantError, match="check the vehicle"):
        await viper.call("turn_off")
    assert state(hass, SWITCH) == "on"


async def test_assumed_state_expires(hass, viper, freezer):
    await viper.setup(remote={"results": {"ok": True}})
    await viper.call("turn_on")
    freezer.move_to(dt_util.utcnow() + timedelta(minutes=16))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert state(hass, SWITCH) == "unknown"


CALLS = "sensor.corolla_api_calls_this_year"


async def test_api_calls_are_counted_and_persist(hass, viper, hass_storage, freezer):
    """Every request counts, across reloads and saves, and resets each year."""
    freezer.move_to("2026-06-01 12:00:00+00:00")
    await viper.setup(read_current=reply(12.6), remote={"results": {"ok": True}})
    assert state(hass, CALLS) == "5"  # login, device list, info, two status reads

    await viper.call("turn_on")
    assert state(hass, CALLS) == "6"

    entry = hass.config_entries.async_entries(DOMAIN)[0]
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert state(hass, CALLS) == "11"

    freezer.tick(timedelta(seconds=11))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    saved = hass_storage[f"{DOMAIN}.{entry.entry_id}.api_calls"]["data"]
    assert saved["count"] == int(state(hass, CALLS)) >= 11

    # Simulate a restart: nothing in memory, only what was saved.
    await hass.config_entries.async_unload(entry.entry_id)
    hass.data.pop(f"{DOMAIN}_call_counters")
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert int(state(hass, CALLS)) == saved["count"] + 5

    freezer.move_to("2027-01-02 12:00:00+00:00")
    await viper.call("turn_off")
    assert state(hass, CALLS) == "1"


async def test_api_calls_counted_while_setup_fails(hass, aioclient_mock):
    aioclient_mock.post(API_LOGIN_URL, status=500)
    entry = MockConfigEntry(
        domain=DOMAIN, data={"username": "u", "password": "p", "vehicles": ["7"]}
    )
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.config_entries.async_reload(entry.entry_id)
    assert hass.data[f"{DOMAIN}_call_counters"][entry.entry_id].count == 2


LOCATE = "button.corolla_locate"
TRACKER = "device_tracker.corolla_location"


async def test_locate_updates_tracker_and_survives_reads_without_gps(hass, viper):
    await viper.setup(read_current=reply(12.6))
    assert state(hass, TRACKER) == "unknown"
    viper.replies["locate"] = {
        "results": {"device": {"latitude": "40.5", "longitude": "-75.25"}}
    }
    await viper.call("press", LOCATE, "button")
    await hass.data[DOMAIN][next(iter(hass.data[DOMAIN]))].async_refresh()
    attributes = hass.states.get(TRACKER).attributes
    assert (attributes["latitude"], attributes["longitude"]) == (40.5, -75.25)


@pytest.mark.parametrize(
    ("answer", "message"),
    [
        (REJECTED, "not valid for this device"),
        ({"results": {"device": {"address": "1 Secret St"}}}, r"9 aaaaaa aa, 99\.9"),
    ],
)
async def test_locate_without_coordinates_says_why(hass, viper, answer, message):
    viper.device["lastKnownLocation"] = "1 Secret St, 40.5"
    await viper.setup(locate=answer)
    with pytest.raises(HomeAssistantError, match=message) as err:
        await viper.call("press", LOCATE, "button")
    assert "Secret" not in str(err.value)


async def test_diagnostics_show_fields_without_private_values(hass, viper):
    from custom_components.viper_smartstart.diagnostics import (
        async_get_config_entry_diagnostics,
    )

    viper.info = {
        "carrier": "AT&T",
        "carrierId": "SECRET",
        "firmwareVersion": "1.2",
        "vin": "SECRET",
        "phoneNumber": "SECRET",
        "owner": {"email": "SECRET", "model": "Corolla"},
        "12345678": ["SECRET"],
    }
    await viper.setup(
        read_active=REJECTED,
        read_current={
            "results": {
                "device": {
                    "latitude": 40.123,
                    "address": "SECRET",
                    "rssi": "-75",
                    "odometerEstimate": None,
                    "deviceStatus": {"appMessage": "SECRET", "doorsOpen": False},
                },
                "commandResponseValue": {"valueName": "Temp", "textValue": "SECRET 7"},
            }
        },
    )
    entry = hass.config_entries.async_entries(DOMAIN)[0]
    result = await async_get_config_entry_diagnostics(hass, entry)

    text = str(result)
    for private in ("SECRET", "40.123", "12345678"):
        assert private not in text
    replies = result["vehicles"][0]
    assert replies["info"]["results"]["carrier"] == "AT&T"
    assert replies["info"]["results"]["firmwareVersion"] == "1.2"
    device = replies["read_current"]["results"]["device"]
    assert device["rssi"] == "-75"
    extra = replies["read_current"]["results"]["commandResponseValue"]
    assert extra == {"valueName": "Temp", "textValue": "aaaaaa 9"}
    assert device["latitude"] == "<float>"
    assert device["odometerEstimate"] is None
    assert device["deviceStatus"]["doorsOpen"] is False
    assert "not valid" in replies["read_active"]["errors"][0]["message"]
    assert set(replies) == {
        "devices",
        "info",
        "read_active",
        "read_current",
        "req_extended_status",
        "locate",
    }


async def test_diagnostics_survive_a_failing_request(hass, viper, aioclient_mock):
    from custom_components.viper_smartstart.diagnostics import (
        async_get_config_entry_diagnostics,
    )

    aioclient_mock.clear_requests()
    aioclient_mock.post(
        API_LOGIN_URL, json={"results": {"authToken": {"accessToken": "t"}}}
    )
    aioclient_mock.get(
        API_DEVICES_URL, json={"results": {"devices": [{"id": 7, "name": "Corolla"}]}}
    )
    aioclient_mock.get(INFO_URL, status=404)
    aioclient_mock.post(API_COMMAND_URL, side_effect=viper.handle)
    await viper.setup(read_current=reply(12.6))
    entry = hass.config_entries.async_entries(DOMAIN)[0]
    replies = (await async_get_config_entry_diagnostics(hass, entry))["vehicles"][0]
    assert "404" in replies["info"]["message"]
    assert replies["read_current"]["results"]["device"]["batteryVoltage"] == 12.6


async def test_vsm550m(hass, viper):
    """Replies shaped like a real VSM550M's: no reads, no coordinates in locate."""
    viper.device["lastKnownLocation"] = "40.5,-75.25"
    viper.device["lastKnownAddress"] = "1 Main St"
    viper.info |= {
        "model": "VSM550M",
        "status": "Installed",
        "simStatus": "Active",
        "installDate": "2024-05-01T10:00:00.000Z",
        "shipDate": "2024-04-01",
        "isAutoRenew": True,
    }
    await viper.setup(
        read_active=REJECTED,
        read_current=REJECTED,
        req_extended_status=reply(
            12.4,
            doorsOpen=False,
            doorsLocked=True,
            securitySystemArmed=True,
            securitySystemTriggered=False,
            dtcCodePresent=False,
            panicOn=False,
        ),
        locate={
            "errors": [],
            "results": {
                "device": {
                    "latitude": None,
                    "longitude": None,
                    "rssi": "-67",
                    "satellites": "9",
                    "speed": "0.00 mph",
                    "heading": 90,
                    "timeOfFix": "2026-12-23T04:17:05.000Z",
                    "batteryVoltage": 12.5,
                    "deviceStatus": None,
                }
            },
        },
    )
    for name, expected in {
        "sensor.corolla_module_model": "VSM550M",
        "sensor.corolla_module_status": "Installed",
        "sensor.corolla_carrier": "AT&T",
        "sensor.corolla_sim_status": "Active",
        "sensor.corolla_firmware": "1.0.43",
        "sensor.corolla_install_date": "2024-05-01",
        "sensor.corolla_ship_date": "2024-04-01",
        "sensor.corolla_plan_auto_renew": "On",
        "sensor.corolla_last_known_address": "1 Main St",
        "binary_sensor.corolla_door_locks": "off",  # locked
        "binary_sensor.corolla_alarm_armed": "on",
        "binary_sensor.corolla_alarm_triggered": "off",
        "binary_sensor.corolla_check_engine": "off",
        "binary_sensor.corolla_panic": "off",
        "binary_sensor.corolla_valet_mode": "unknown",
    }.items():
        assert state(hass, name) == expected, name
    assert hass.states.get(TRACKER).attributes["latitude"] == 40.5

    # Rejected reads are not repeated.
    await hass.data[DOMAIN][next(iter(hass.data[DOMAIN]))].async_refresh()
    assert viper.sent == ["req_extended_status"]

    viper.device["lastKnownLocation"] = "POINT(-80.5 35.25)"
    await viper.call("press", LOCATE, "button")
    attributes = hass.states.get(TRACKER).attributes
    assert (attributes["latitude"], attributes["longitude"]) == (35.25, -80.5)
    assert float(state(hass, "sensor.corolla_cellular_signal")) == -67
    assert float(state(hass, "sensor.corolla_battery_voltage")) == 12.5
    assert float(state(hass, "sensor.corolla_gps_satellites")) == 9
    assert state(hass, "sensor.corolla_last_gps_fix") == "2026-12-23T04:17:05+00:00"
    assert state(hass, "sensor.corolla_speed") == "0.00 mph"
    assert state(hass, "sensor.corolla_heading") == "90"


@pytest.mark.parametrize(
    ("value", "celsius"),
    [
        ({"valueName": "Temperature", "valueUnit": "F", "textValue": "68"}, 20),
        ({"valueName": "cabinTemp", "textValue": "68\u00b0F"}, 20),
        ({"valueUnit": "Degrees Celsius", "textValue": "-5.5"}, -5.5),
        ({"valueUnit": "degF", "numericalValue": 32, "textValue": "x"}, 0),
        ({"valueName": "Temperature", "textValue": "68"}, None),  # no unit
        ({"valueName": "Runtime", "valueUnit": "min", "textValue": "12"}, None),
        (None, None),
    ],
)
async def test_cabin_temperature(hass, viper, value, celsius):
    answer = reply(12.4, doorsOpen=False)
    answer["results"]["commandResponseValue"] = value
    await viper.setup(
        read_active=REJECTED, read_current=REJECTED, req_extended_status=answer
    )
    shown = state(hass, "sensor.corolla_cabin_temperature")
    assert shown == "unknown" if celsius is None else float(shown) == celsius
