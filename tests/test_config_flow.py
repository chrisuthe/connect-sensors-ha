"""Config flow: the network, proxies (key and snippet) and devices (pairing code)."""

from __future__ import annotations

from collections.abc import Generator
from datetime import timedelta
import re
from unittest.mock import AsyncMock, patch

import connectsensors as cs
from homeassistant.config_entries import SOURCE_RECONFIGURE, SOURCE_USER
from homeassistant.const import CONF_NAME, CONF_PORT
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import device_registry as dr
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.connect_sensors.const import (
    CONF_DEV_EUI,
    CONF_HEARTBEAT,
    CONF_K_ROOT,
    CONF_KEY,
    CONF_PAIRING_CODE,
    CONF_PROFILE,
    CONF_REGION,
    DOMAIN,
    SUBENTRY_DEVICE,
    SUBENTRY_PROXY,
)

from .common import answer, full_state, pair
from .conftest import DEV_EUI, K_ROOT, PAIRING_CODE, WallClock, state_of
from .sim import SimProxy, SimSensor, free_udp_port

HOST = "192.168.1.20"
OTHER_EUI = bytes.fromhex("c5c5000000000002")
OTHER_ROOT = bytes(range(16, 32))


@pytest.fixture(autouse=True)
def source_ip() -> Generator[AsyncMock]:
    """Home Assistant's LAN address."""
    with patch(
        "custom_components.connect_sensors.config_flow.async_get_source_ip",
        AsyncMock(return_value=HOST),
    ) as mock:
        yield mock


async def test_network(hass: HomeAssistant) -> None:
    """The network is created with a region, a port and a generated key."""
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    assert result["type"] is FlowResultType.FORM
    with patch("custom_components.connect_sensors.async_setup_entry", return_value=True):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_REGION: "us915", CONF_PORT: 47801}
        )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    data = result["data"]
    assert data[CONF_REGION] == "US915"
    assert data[CONF_PORT] == 47801
    # No network key since connectsensors 0.4.0 (02 section 5.2).
    assert data == {CONF_REGION: "US915", CONF_PORT: 47801}

    # One network per Home Assistant.
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "single_instance_allowed"


async def test_reconfigure_port(hass: HomeAssistant, loaded: MockConfigEntry) -> None:
    """A new port reloads the server on it; the region stays."""
    new_port = free_udp_port()
    result = await loaded.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_PORT: new_port}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    await hass.async_block_till_done()
    assert loaded.data[CONF_REGION] == "US915"
    assert loaded.runtime_data.port == new_port


async def test_add_proxy(hass: HomeAssistant, loaded: MockConfigEntry) -> None:
    """Adding a proxy generates a key and shows a ready-to-paste snippet."""
    result = await hass.config_entries.subentries.async_init(
        (loaded.entry_id, SUBENTRY_PROXY), context={"source": SOURCE_USER}
    )
    assert result["type"] is FlowResultType.FORM
    placeholders = result["description_placeholders"]
    assert placeholders is not None
    snippet = placeholders["snippet"]
    match = re.search(r'key: "([0-9a-f]{32})"', snippet)
    assert match is not None
    assert f"host: {HOST}" in snippet
    assert f"port: {loaded.data[CONF_PORT]}" in snippet
    assert "region: US915" in snippet

    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {CONF_NAME: "Attic proxy"}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    subentry = next(s for s in loaded.subentries.values() if s.title == "Attic proxy")
    assert subentry.data[CONF_KEY] == match.group(1)
    await hass.async_block_till_done()
    assert subentry.subentry_id in loaded.runtime_data.proxies

    # The snippet can be shown again later.
    result = await hass.config_entries.subentries.async_init(
        (loaded.entry_id, SUBENTRY_PROXY),
        context={"source": SOURCE_RECONFIGURE, "subentry_id": subentry.subentry_id},
    )
    placeholders = result["description_placeholders"]
    assert placeholders is not None
    assert match.group(1) in placeholders["snippet"]
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {CONF_NAME: "Loft proxy"}
    )
    assert result["type"] is FlowResultType.ABORT
    assert loaded.subentries[subentry.subentry_id].title == "Loft proxy"


async def _device_flow(hass: HomeAssistant, entry: MockConfigEntry, code: str) -> dict:  # type: ignore[type-arg]
    result = await hass.config_entries.subentries.async_init(
        (entry.entry_id, SUBENTRY_DEVICE), context={"source": SOURCE_USER}
    )
    assert result["type"] is FlowResultType.FORM
    return dict(
        await hass.config_entries.subentries.async_configure(
            result["flow_id"], {CONF_PAIRING_CODE: code}
        )
    )


async def test_add_device(hass: HomeAssistant, loaded: MockConfigEntry) -> None:
    """A valid pairing code adds the device, waiting for its JOIN."""
    code = cs.qr_encode(OTHER_EUI, OTHER_ROOT, "US915", "CS.CONTACT-1")
    result = await _device_flow(hass, loaded, f"  {code.lower()} ")
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "CS.CONTACT-1 0002"
    assert result["data"] == {
        CONF_DEV_EUI: OTHER_EUI.hex(),
        CONF_K_ROOT: OTHER_ROOT.hex(),
        CONF_PROFILE: "CS.CONTACT-1",
        CONF_REGION: "US915",
    }
    await hass.async_block_till_done()
    assert OTHER_EUI.hex() in loaded.runtime_data.devices
    assert state_of(hass, "sensor.cs_contact_1_0002_pairing").state == "scanned"


@pytest.mark.parametrize(
    ("code", "error"),
    [
        (PAIRING_CODE[:-1] + ("0" if PAIRING_CODE[-1] != "0" else "1"), "checksum_mismatch"),
        ("CS:1:not-a-code", "invalid_code"),
        ("hello", "invalid_code"),
    ],
)
async def test_bad_pairing_code(
    hass: HomeAssistant, loaded: MockConfigEntry, code: str, error: str
) -> None:
    """Typos are caught by the checksum; other input is rejected."""
    result = await _device_flow(hass, loaded, code)
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {CONF_PAIRING_CODE: error}


async def test_device_already_added(hass: HomeAssistant, loaded: MockConfigEntry) -> None:
    """The same dev_eui cannot be added twice."""
    result = await _device_flow(hass, loaded, PAIRING_CODE)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert DEV_EUI in loaded.runtime_data.devices


async def test_device_other_region(hass: HomeAssistant, loaded: MockConfigEntry) -> None:
    """A device built for another region needs confirmation (04 section 3.2)."""
    code = cs.qr_encode(OTHER_EUI, OTHER_ROOT, "EU868", "CS.CONTACT-1")
    result = await _device_flow(hass, loaded, code)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "region_mismatch"
    assert result["description_placeholders"] == {
        "device_region": "EU868",
        "network_region": "US915",
    }
    result = dict(await hass.config_entries.subentries.async_configure(result["flow_id"], {}))
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_REGION] == "EU868"


async def test_device_settings(hass: HomeAssistant, loaded: MockConfigEntry) -> None:
    """The device's settings rename it and set the heartbeat supervision expects."""
    result = await hass.config_entries.subentries.async_init(
        (loaded.entry_id, SUBENTRY_DEVICE),
        context={"source": SOURCE_RECONFIGURE, "subentry_id": "device1"},
    )
    assert result["type"] is FlowResultType.FORM
    schema = result["data_schema"]
    assert schema is not None
    assert schema({CONF_NAME: "x"})[CONF_HEARTBEAT] == 30  # the profile's default

    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {CONF_NAME: "Back door", CONF_HEARTBEAT: 5}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    subentry = loaded.subentries["device1"]
    assert subentry.title == "Back door"
    assert subentry.data[CONF_HEARTBEAT] == 5
    assert subentry.data[CONF_K_ROOT] == K_ROOT
    await hass.async_block_till_done()
    device = loaded.runtime_data.devices[DEV_EUI]
    assert (device.name, device.heartbeat_minutes) == ("Back door", 5)
    registered = dr.async_get(hass).async_get_device_by_identifier(
        (DOMAIN, DEV_EUI), loaded.entry_id
    )
    assert registered is not None and registered.name == "Back door"


OTHER_CODE = cs.qr_encode(OTHER_EUI, OTHER_ROOT, "US915", "CS.CONTACT-1")


def other_sensor() -> SimSensor:
    """The sensor OTHER_CODE belongs to."""
    return SimSensor(OTHER_ROOT, OTHER_EUI)


async def _open_device_flow(hass: HomeAssistant, entry: MockConfigEntry) -> dict:  # type: ignore[type-arg]
    return dict(
        await hass.config_entries.subentries.async_init(
            (entry.entry_id, SUBENTRY_DEVICE), context={"source": SOURCE_USER}
        )
    )


async def _configure(hass: HomeAssistant, flow_id: str, data: dict) -> dict:  # type: ignore[type-arg]
    return dict(await hass.config_entries.subentries.async_configure(flow_id, data))


def _options(result: dict) -> dict[str, str]:  # type: ignore[type-arg]
    """The pick step's choices, value to label."""
    selector = result["data_schema"].schema["device"]
    return {o["value"]: o["label"] for o in selector.config["options"]}


async def _heard(proxy: SimProxy, frame: bytes) -> None:
    proxy.uplink(frame)
    await proxy.nothing()


async def test_add_device_no_entries(hass: HomeAssistant, loaded: MockConfigEntry) -> None:
    """With nothing nearby, Add device goes straight to the code, as before."""
    result = await _open_device_flow(hass, loaded)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "code"


async def test_add_device_lists_entries(
    hass: HomeAssistant, loaded: MockConfigEntry, proxy: SimProxy
) -> None:
    """A nearby entry is offered with its profile's friendly name and its label, then
    "other"."""
    await proxy.connect()
    frame = other_sensor().join(b"CS.CONTACT-1 Garage door")
    await _heard(proxy, frame)
    result = await _open_device_flow(hass, loaded)
    assert result["step_id"] == "pick"
    options = _options(result)
    assert list(options) == [frame[2:14].hex(), "other"]
    assert options[frame[2:14].hex()].startswith("ConnectSensors contact sensor (Garage door)")


async def test_pick_then_matching_code(
    hass: HomeAssistant, loaded: MockConfigEntry, proxy: SimProxy
) -> None:
    """Picking an entry and pasting its code: created, "matches", and the sensor's
    next JOIN is answered."""
    await proxy.connect()
    sensor = other_sensor()
    frame = sensor.join(b"CS.CONTACT-1 Garage door")
    await _heard(proxy, frame)
    result = await _open_device_flow(hass, loaded)
    result = await _configure(hass, result["flow_id"], {"device": frame[2:14].hex()})
    assert result["step_id"] == "code"
    result = await _configure(hass, result["flow_id"], {CONF_PAIRING_CODE: OTHER_CODE})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["description"] == "matches"
    await hass.async_block_till_done()
    rx = proxy.uplink(frame)
    assert sensor.key_exchange(await answer(proxy, rx)) == "accept"


async def test_pick_then_other_code(
    hass: HomeAssistant, loaded: MockConfigEntry, proxy: SimProxy
) -> None:
    """A code that is not for the picked entry still adds its device, and says so."""
    await proxy.connect()
    frame = SimSensor(bytes([0x41]) * 16, bytes.fromhex("c5c5000000000009")).join(b"ESPHOME x")
    await _heard(proxy, frame)
    result = await _open_device_flow(hass, loaded)
    result = await _configure(hass, result["flow_id"], {"device": frame[2:14].hex()})
    result = await _configure(hass, result["flow_id"], {CONF_PAIRING_CODE: OTHER_CODE})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["description"] == "other_device"


async def test_picked_entry_expired(
    hass: HomeAssistant, loaded: MockConfigEntry, proxy: SimProxy, wall: WallClock
) -> None:
    """The picked entry expires while the code form is open: the device is still
    created and waited for (Review Focus 2)."""
    await proxy.connect()
    frame = other_sensor().join(b"CS.CONTACT-1 Garage door")
    await _heard(proxy, frame)
    result = await _open_device_flow(hass, loaded)
    result = await _configure(hass, result["flow_id"], {"device": frame[2:14].hex()})
    await wall.advance(timedelta(minutes=2, seconds=1))
    assert loaded.runtime_data.nearby == {}
    result = await _configure(hass, result["flow_id"], {CONF_PAIRING_CODE: OTHER_CODE})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["description"] == "waiting"
    await hass.async_block_till_done()
    assert OTHER_EUI.hex() in loaded.runtime_data.devices


async def test_code_of_paired_device_confirms(
    hass: HomeAssistant, loaded: MockConfigEntry, proxy: SimProxy, sensor: SimSensor
) -> None:
    """The code of a paired device asks before pairing it again (04 section 4.4 step
    1); on yes its pairing opens and it stays paired meanwhile."""
    await proxy.connect()
    await pair(hass, proxy, sensor)
    result = await _device_flow(hass, loaded, PAIRING_CODE)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "confirm_re_pair"
    assert result["description_placeholders"] == {"name": "Front door"}
    result = await _configure(hass, result["flow_id"], {})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "re_pair_started"
    device = loaded.runtime_data.devices[DEV_EUI]
    assert device.state == "paired"
    assert device.pairing_deadline is not None


async def test_re_pair_entry_confirm(
    hass: HomeAssistant, loaded: MockConfigEntry, proxy: SimProxy, sensor: SimSensor
) -> None:
    """A re-pair entry is listed by the device's name; confirming it opens pairing."""
    await proxy.connect()
    await pair(hass, proxy, sensor)
    sensor.pairing.factory_reset()
    frame = sensor.join(b"CS.CONTACT-1 Front door")
    await _heard(proxy, frame)
    result = await _open_device_flow(hass, loaded)
    assert _options(result)[frame[2:14].hex()] == "Front door (paired), wants to pair again"
    result = await _configure(hass, result["flow_id"], {"device": frame[2:14].hex()})
    assert result["step_id"] == "confirm_re_pair"
    assert result["description_placeholders"] == {"name": "Front door"}
    result = await _configure(hass, result["flow_id"], {})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "re_pair_started"
    assert loaded.runtime_data.nearby == {}


async def test_re_pair_confirm_stale(
    hass: HomeAssistant, loaded: MockConfigEntry, proxy: SimProxy, sensor: SimSensor
) -> None:
    """Confirming after the device went on under its pairing aborts "already_paired";
    after it was removed, "device_removed" (Review Focus 5)."""
    await proxy.connect()
    await pair(hass, proxy, sensor)
    session = sensor.pairing.k_session
    assert session is not None
    frame = sensor.join(b"CS.CONTACT-1 Front door")
    await _heard(proxy, frame)
    result = await _open_device_flow(hass, loaded)
    result = await _configure(hass, result["flow_id"], {"device": frame[2:14].hex()})
    sensor.restore(session, sensor.fcnt)
    rx = proxy.uplink(sensor.uplink(cs.T_HEARTBEAT_CONFIRMED, full_state(0)))
    sensor.downlink(await answer(proxy, rx))
    result = await _configure(hass, result["flow_id"], {})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_paired"

    sensor.pairing.factory_reset()
    frame = sensor.join(b"CS.CONTACT-1 Front door")
    await _heard(proxy, frame)
    result = await _open_device_flow(hass, loaded)
    result = await _configure(hass, result["flow_id"], {"device": frame[2:14].hex()})
    hass.config_entries.async_remove_subentry(loaded, "device1")
    await hass.async_block_till_done()
    result = await _configure(hass, result["flow_id"], {})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "device_removed"


async def test_removed_device_added_again(
    hass: HomeAssistant, loaded: MockConfigEntry, proxy: SimProxy, sensor: SimSensor
) -> None:
    """A removed device that was reset asks to pair again: picking it asks for its code
    (it has no device left to keep), the code matches, and its next JOIN pairs it."""
    await proxy.connect()
    await pair(hass, proxy, sensor)
    hass.config_entries.async_remove_subentry(loaded, "device1")
    await hass.async_block_till_done()
    sensor.pairing.factory_reset()
    frame = sensor.join(b"CS.CONTACT-1 Front door")
    await _heard(proxy, frame)
    result = await _open_device_flow(hass, loaded)
    assert _options(result)[frame[2:14].hex()] == "Front door (removed), asks to be added again"
    result = await _configure(hass, result["flow_id"], {"device": frame[2:14].hex()})
    assert result["step_id"] == "code"
    result = await _configure(hass, result["flow_id"], {CONF_PAIRING_CODE: PAIRING_CODE})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["description"] == "matches"
    await hass.async_block_till_done()
    rx = proxy.uplink(frame)
    assert sensor.key_exchange(await answer(proxy, rx)) == "accept"
    rx = proxy.uplink(sensor.uplink(cs.T_HEARTBEAT_CONFIRMED, full_state(0), cs.UF_DL_ACK))
    sensor.downlink(await answer(proxy, rx))
    assert sensor.pairing.state == "PAIRED"


async def test_confirm_after_paired_another_way(
    hass: HomeAssistant, loaded: MockConfigEntry, proxy: SimProxy, sensor: SimSensor
) -> None:
    """Two Add device flows confirm the same re-pair request: the second, after the
    device has paired, aborts "already_paired" and opens nothing (Review Focus 5)."""
    await proxy.connect()
    await pair(hass, proxy, sensor)
    sensor.pairing.factory_reset()
    frame = sensor.join(b"CS.CONTACT-1 Front door")
    await _heard(proxy, frame)
    first = await _open_device_flow(hass, loaded)
    second = await _open_device_flow(hass, loaded)
    first = await _configure(hass, first["flow_id"], {"device": frame[2:14].hex()})
    second = await _configure(hass, second["flow_id"], {"device": frame[2:14].hex()})
    first = await _configure(hass, first["flow_id"], {})
    assert first["reason"] == "re_pair_started"
    rx = proxy.uplink(frame)
    assert sensor.key_exchange(await answer(proxy, rx)) == "accept"
    rx = proxy.uplink(sensor.uplink(cs.T_HEARTBEAT_CONFIRMED, full_state(0), cs.UF_DL_ACK))
    sensor.downlink(await answer(proxy, rx))
    await hass.async_block_till_done()
    second = await _configure(hass, second["flow_id"], {})
    assert second["type"] is FlowResultType.ABORT
    assert second["reason"] == "already_paired"
    assert loaded.runtime_data.devices[DEV_EUI].pairing_deadline is None


async def test_unpaired_device_asks_to_pair(
    hass: HomeAssistant,
    loaded: MockConfigEntry,
    proxy: SimProxy,
    sensor: SimSensor,
    wall: WallClock,
) -> None:
    """A device added but never paired (its code expired) that asks is offered as
    asking to pair, confirmed without the code, and never called paired."""
    await proxy.connect()
    await wall.advance(timedelta(minutes=10, seconds=5))
    proxy.hello()
    await proxy.recv(cs.M_SERVER_STATUS)
    frame = sensor.join(b"CS.CONTACT-1 Front door")
    await _heard(proxy, frame)
    result = await _open_device_flow(hass, loaded)
    assert _options(result)[frame[2:14].hex()] == "Front door (not paired yet), asks to pair"
    result = await _configure(hass, result["flow_id"], {"device": frame[2:14].hex()})
    assert result["step_id"] == "confirm_pair"
    assert result["description_placeholders"] == {"name": "Front door"}
    result = await _configure(hass, result["flow_id"], {})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "pairing_started"
    assert loaded.runtime_data.devices[DEV_EUI].pairing_open(dt_util.utcnow())
