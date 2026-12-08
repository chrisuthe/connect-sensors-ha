"""Nearby sensors heard by JOIN: entries for JOINs no device of ours verifies (design
pairing-discovery section 5.3, 07 section 4)."""

from __future__ import annotations

from datetime import timedelta
from types import MappingProxyType

import connectsensors as cs
from homeassistant.config_entries import ConfigSubentry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.connect_sensors.const import CONF_KEY, NEARBY_MAX, SIGNAL_NEARBY
from custom_components.connect_sensors.server import NetworkServer

from .conftest import WallClock
from .sim import SimProxy, SimSensor

HINT = b"ESPHOME lora-door-rc52"


def other(n: int = 0) -> SimSensor:
    """A sensor that is none of the entry's devices."""
    return SimSensor(bytes([0x40 + n]) * 16, bytes.fromhex("c5c50000000001") + bytes([n]))


@pytest.fixture
def other_sensor() -> SimSensor:
    """A sensor the server has no code for."""
    return other()


async def test_unknown_join_makes_entry(
    hass: HomeAssistant, loaded: MockConfigEntry, proxy: SimProxy, other_sensor: SimSensor
) -> None:
    """A JOIN no device verifies is kept as a nearby entry, with its hint and signal."""
    await proxy.connect()
    server: NetworkServer = loaded.runtime_data
    frame = other_sensor.join(HINT)
    proxy.uplink(frame, rssi=-80.5, snr=3.5)
    await proxy.nothing()
    [entry] = server.async_nearby()
    assert entry.kind == "nearby"
    assert entry.key == frame[2:14] and entry.frame == frame
    assert entry.hint == HINT and entry.dev_eui is None
    assert entry.proxy == "proxy1"
    assert entry.rssi == -80.5 and entry.snr == 3.5
    assert entry.first_heard == entry.last_heard


async def test_retransmission_updates_entry(
    hass: HomeAssistant,
    loaded: MockConfigEntry,
    proxy: SimProxy,
    other_sensor: SimSensor,
    wall: WallClock,
) -> None:
    """The same JOIN 30 s later (a join window's repeat) moves last_heard, no new entry."""
    await proxy.connect()
    server: NetworkServer = loaded.runtime_data
    frame = other_sensor.join(HINT)
    proxy.uplink(frame)
    await proxy.nothing()
    [first] = server.async_nearby()
    heard = first.last_heard
    await wall.advance(timedelta(seconds=30))
    proxy.uplink(frame)
    await proxy.nothing()
    [entry] = server.async_nearby()
    assert entry.first_heard == heard
    assert entry.last_heard >= heard + timedelta(seconds=30)


async def test_entry_expires(
    hass: HomeAssistant,
    loaded: MockConfigEntry,
    proxy: SimProxy,
    other_sensor: SimSensor,
    wall: WallClock,
) -> None:
    """An entry not heard for 2 minutes goes, and listeners are told."""
    signals: list[None] = []

    @callback
    def changed() -> None:
        signals.append(None)

    async_dispatcher_connect(hass, SIGNAL_NEARBY, changed)
    await proxy.connect()
    server: NetworkServer = loaded.runtime_data
    proxy.uplink(other_sensor.join(HINT))
    await proxy.nothing()
    assert len(server.nearby) == 1
    added = len(signals)
    assert added >= 1
    await wall.advance(timedelta(minutes=1))
    assert len(server.nearby) == 1
    await wall.advance(timedelta(minutes=1, seconds=1))
    assert server.nearby == {}
    assert len(signals) > added


async def test_entry_cap(
    hass: HomeAssistant, loaded: MockConfigEntry, proxy: SimProxy, wall: WallClock
) -> None:
    """At most 10 entries: the one heard least recently is dropped."""
    await proxy.connect()
    server: NetworkServer = loaded.runtime_data
    frames = []
    for n in range(NEARBY_MAX + 1):
        frames.append(other(n).join(HINT))
        proxy.uplink(frames[-1])
        await proxy.nothing(0.1)
        await wall.advance(timedelta(seconds=1))
    assert NEARBY_MAX == 10
    assert len(server.nearby) == NEARBY_MAX
    assert frames[0][2:14] not in server.nearby
    assert all(f[2:14] in server.nearby for f in frames[1:])
    assert [e.key for e in server.async_nearby()] == [f[2:14] for f in reversed(frames[1:])]


@pytest.mark.parametrize("where", ["hint_len", "charset"])
async def test_bad_hint_no_entry(
    hass: HomeAssistant,
    loaded: MockConfigEntry,
    proxy: SimProxy,
    other_sensor: SimSensor,
    where: str,
) -> None:
    """A JOIN whose hint cs.join_hint_of rejects is foreign, never an entry."""
    await proxy.connect()
    server: NetworkServer = loaded.runtime_data
    frame = bytearray(other_sensor.join(HINT))
    if where == "hint_len":
        frame[14] = 31
    else:
        frame[15] = 0x1B  # ESC
    foreign = server.foreign_frames
    proxy.uplink(bytes(frame))
    await proxy.nothing()
    assert server.nearby == {}
    assert server.foreign_frames == foreign + 1


async def test_two_proxies_one_entry(
    hass: HomeAssistant,
    loaded: MockConfigEntry,
    proxy: SimProxy,
    other_sensor: SimSensor,
    port: int,
) -> None:
    """Two proxies hear one JOIN: one entry, with the better signal."""
    hass.config_entries.async_add_subentry(
        loaded,
        ConfigSubentry(
            data=MappingProxyType({CONF_KEY: "b2" * 16}),
            subentry_type="proxy",
            title="Second proxy",
            subentry_id="proxy2",
            unique_id=None,
        ),
    )
    await hass.async_block_till_done()
    second = SimProxy(bytes.fromhex("b2" * 16), bytes.fromhex("348518fffe000002"), port)
    await second.start()
    try:
        await second.connect()
        await proxy.connect()
        server: NetworkServer = loaded.runtime_data
        frame = other_sensor.join(HINT)
        proxy.uplink(frame, rssi=-100.0, snr=-2.5)
        second.uplink(frame, rssi=-70.0, snr=8.0)
        await proxy.nothing()
        [entry] = server.async_nearby()
        assert entry.proxy == "proxy2"
        assert entry.rssi == -70.0 and entry.snr == 8.0
    finally:
        second.close()


async def test_federated_join_no_entry(
    hass: HomeAssistant, loaded: MockConfigEntry, other_sensor: SimSensor
) -> None:
    """Pairing is never federated (09 section 8): a mailbox's JOIN makes no entry."""
    server: NetworkServer = loaded.runtime_data
    frame = other_sensor.join(HINT)
    h = cs.parse_header(frame)
    assert h is not None
    server.federated_uplink(frame, h, [], 0)
    assert server.nearby == {}
