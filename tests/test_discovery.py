"""Nearby sensors heard by JOIN: entries for JOINs no device of ours verifies (design
pairing-discovery section 5.3, 07 section 4)."""

from __future__ import annotations

from datetime import timedelta
from types import MappingProxyType

import connectsensors as cs
from homeassistant.components import persistent_notification
from homeassistant.config_entries import ConfigSubentry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_connect
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.connect_sensors.const import (
    BOOTSTRAP_PER_MINUTE,
    CONF_KEY,
    NEARBY_MAX,
    SIGNAL_NEARBY,
)
from custom_components.connect_sensors.server import NetworkServer

from .common import answer, full_state, pair
from .conftest import DEV_EUI, Clock, WallClock, state_of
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


async def test_factory_reset_device_asks_to_re_pair(
    hass: HomeAssistant, loaded: MockConfigEntry, proxy: SimProxy, sensor: SimSensor
) -> None:
    """A paired device reset at the factory sends a JOIN under its root key: one re-pair
    entry for it, with its hint, and no answer until the user confirms."""
    await proxy.connect()
    await pair(hass, proxy, sensor)
    server: NetworkServer = loaded.runtime_data
    sensor.pairing.factory_reset()
    frame = sensor.join(HINT)
    proxy.uplink(frame)
    proxy.uplink(frame)  # a second proxy's copy, or a retransmission: still one entry
    await proxy.nothing()
    [entry] = server.async_nearby()
    assert entry.kind == "re_pair" and entry.dev_eui == DEV_EUI
    assert entry.hint == HINT and entry.key == frame[2:14]


async def test_expired_device_asks_to_re_pair(
    hass: HomeAssistant,
    loaded: MockConfigEntry,
    proxy: SimProxy,
    sensor: SimSensor,
    wall: WallClock,
) -> None:
    """A JOIN after the code's 10 minutes ran out is a re-pair request, not ignored."""
    await proxy.connect()
    server: NetworkServer = loaded.runtime_data
    await wall.advance(timedelta(minutes=10, seconds=5))
    assert server.devices[DEV_EUI].expired
    proxy.hello()
    await proxy.recv(cs.M_SERVER_STATUS)
    proxy.uplink(sensor.join(HINT))
    await proxy.nothing()
    [entry] = server.async_nearby()
    assert entry.kind == "re_pair" and entry.dev_eui == DEV_EUI


async def test_leaving_device_asks_to_re_pair(
    hass: HomeAssistant, loaded: MockConfigEntry, proxy: SimProxy, sensor: SimSensor
) -> None:
    """A device removed in Home Assistant, still waiting for its LEAVE, that sends a JOIN
    asks to be paired again."""
    await proxy.connect()
    await pair(hass, proxy, sensor)
    hass.config_entries.async_remove_subentry(loaded, "device1")
    await hass.async_block_till_done()
    server: NetworkServer = loaded.runtime_data
    assert DEV_EUI in server.leaving
    sensor.pairing.factory_reset()
    proxy.uplink(sensor.join(HINT))
    await proxy.nothing()
    [entry] = server.async_nearby()
    assert entry.kind == "re_pair" and entry.dev_eui == DEV_EUI


async def test_replayed_join_ignored(
    hass: HomeAssistant, loaded: MockConfigEntry, proxy: SimProxy, sensor: SimSensor
) -> None:
    """A JOIN from before the device's last uplink (fcnt <= last_fcnt) is a replay: no
    entry, and not counted as foreign."""
    await proxy.connect()
    old = sensor.join(HINT)  # recorded, never sent until now
    await pair(hass, proxy, sensor)
    server: NetworkServer = loaded.runtime_data
    foreign = server.foreign_frames
    proxy.uplink(old)
    await proxy.nothing()
    assert server.nearby == {}
    assert server.foreign_frames == foreign


async def test_known_join_rate_limited(
    hass: HomeAssistant,
    loaded: MockConfigEntry,
    proxy: SimProxy,
    sensor: SimSensor,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Past 50 bootstrap frames a minute a JOIN is dropped unprocessed (02 section
    11.3): no entry, and no key is tried on it."""
    await proxy.connect()
    await pair(hass, proxy, sensor)
    server: NetworkServer = loaded.runtime_data
    for n in range(BOOTSTRAP_PER_MINUTE):
        proxy.uplink(other(n).join(HINT))
    await proxy.nothing()
    tried: list[bytes] = []
    real_open = cs.open_frame

    def counting_open(keys: cs.DeviceKeys, frame: bytes) -> object:
        tried.append(frame)
        return real_open(keys, frame)

    monkeypatch.setattr(cs, "open_frame", counting_open)
    sensor.pairing.factory_reset()
    frame = sensor.join(HINT)
    proxy.uplink(frame)
    await proxy.nothing()
    assert frame[2:14] not in server.nearby
    assert all(e.kind == "nearby" for e in server.nearby.values())
    assert tried == []


def entity_ids(hass: HomeAssistant, entry: MockConfigEntry) -> set[str]:
    return {
        e.entity_id for e in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
    }


async def test_confirm_re_pair_pairs_paired_device(
    hass: HomeAssistant,
    loaded: MockConfigEntry,
    proxy: SimProxy,
    sensor: SimSensor,
    clock: Clock,
) -> None:
    """A confirmed re-pair request: the sensor's next JOIN is answered, its first
    session uplink pairs it, and it keeps its device and entities (design 5.3)."""
    await proxy.connect()
    await pair(hass, proxy, sensor)
    server: NetworkServer = loaded.runtime_data
    before = entity_ids(hass, loaded)
    sensor.pairing.factory_reset()
    frame = sensor.join(HINT)
    proxy.uplink(frame)
    await proxy.nothing()
    [entry] = server.async_nearby()
    assert server.async_confirm_re_pair(entry.key) == "started"
    assert server.nearby == {}

    clock.advance(30_000)  # the window's next retransmission
    rx = proxy.uplink(frame)
    assert sensor.key_exchange(await answer(proxy, rx)) == "accept"
    rx = proxy.uplink(sensor.uplink(cs.T_HEARTBEAT_CONFIRMED, full_state(0), cs.UF_DL_ACK))
    sensor.downlink(await answer(proxy, rx))
    await hass.async_block_till_done()
    assert sensor.pairing.state == "PAIRED"
    assert state_of(hass, "sensor.front_door_pairing").state == "paired"
    assert entity_ids(hass, loaded) == before


async def test_unconfirmed_re_pair_not_answered(
    hass: HomeAssistant,
    loaded: MockConfigEntry,
    proxy: SimProxy,
    sensor: SimSensor,
    clock: Clock,
) -> None:
    """Without the user's confirmation a re-pair request's JOIN gets no downlink."""
    await proxy.connect()
    await pair(hass, proxy, sensor)
    sensor.pairing.factory_reset()
    frame = sensor.join(HINT)
    for _ in range(3):
        proxy.uplink(frame)
        await proxy.nothing()
        clock.advance(30_000)


async def test_confirm_re_pair_stale(
    hass: HomeAssistant, loaded: MockConfigEntry, proxy: SimProxy, sensor: SimSensor
) -> None:
    """No such entry is "gone"; a device that went on under its pairing after asking
    is "already_paired"; a device removed meanwhile is "gone"."""
    await proxy.connect()
    await pair(hass, proxy, sensor)
    server: NetworkServer = loaded.runtime_data
    assert server.async_confirm_re_pair(b"\x00" * 12) == "gone"

    session, fcnt = sensor.pairing.k_session, sensor.fcnt
    assert session is not None
    proxy.uplink(sensor.join(HINT))  # a JOIN, then the old pairing carries on
    await proxy.nothing()
    [entry] = server.async_nearby()
    sensor.restore(session, sensor.fcnt)
    rx = proxy.uplink(sensor.uplink(cs.T_HEARTBEAT_CONFIRMED, full_state(0)))
    sensor.downlink(await answer(proxy, rx))
    assert sensor.fcnt > fcnt
    assert server.async_confirm_re_pair(entry.key) == "already_paired"
    assert server.devices[DEV_EUI].pairing_deadline is None

    sensor.pairing.factory_reset()
    proxy.uplink(sensor.join(HINT))
    await proxy.nothing()
    [entry] = [e for e in server.async_nearby() if e.key != entry.key]
    hass.config_entries.async_remove_subentry(loaded, "device1")
    await hass.async_block_till_done()
    assert server.async_confirm_re_pair(entry.key) == "gone"


def notifications(hass: HomeAssistant) -> dict[str, persistent_notification.Notification]:
    """This integration's nearby notifications, by ID."""
    every = persistent_notification._async_get_or_create_notifications(hass)
    return {k: v for k, v in every.items() if k.startswith("connect_sensors_nearby_")}


async def test_notification_for_entry(
    hass: HomeAssistant, loaded: MockConfigEntry, proxy: SimProxy, other_sensor: SimSensor
) -> None:
    """A new entry raises a notification with its hint and a link to the integration;
    a retransmission raises no second one."""
    await proxy.connect()
    frame = other_sensor.join(HINT)
    proxy.uplink(frame)
    await proxy.nothing()
    proxy.uplink(frame)
    await proxy.nothing()
    [(nid, note)] = notifications(hass).items()
    assert nid == f"connect_sensors_nearby_{frame[2:14].hex()}"
    assert note["title"] == "New Connect Sensors device nearby"
    assert "ESPHOME lora-door-rc52" in note["message"]  # . and - stay as they are
    assert "(/config/integrations/integration/connect_sensors)" in note["message"]


async def test_re_pair_notification(
    hass: HomeAssistant, loaded: MockConfigEntry, proxy: SimProxy, sensor: SimSensor
) -> None:
    """A re-pair entry's notification names the device."""
    await proxy.connect()
    await pair(hass, proxy, sensor)
    sensor.pairing.factory_reset()
    proxy.uplink(sensor.join(HINT))
    await proxy.nothing()
    [note] = notifications(hass).values()
    assert note["title"] == "Front door wants to pair again"


async def test_notification_dismissed_on_expiry(
    hass: HomeAssistant,
    loaded: MockConfigEntry,
    proxy: SimProxy,
    other_sensor: SimSensor,
    wall: WallClock,
) -> None:
    """The notification goes with its entry, 2 minutes after the JOIN was last heard."""
    await proxy.connect()
    proxy.uplink(other_sensor.join(HINT))
    await proxy.nothing()
    assert len(notifications(hass)) == 1
    await wall.advance(timedelta(minutes=2, seconds=1))
    assert notifications(hass) == {}


async def test_notification_dismissed_on_pairing(
    hass: HomeAssistant,
    loaded: MockConfigEntry,
    proxy: SimProxy,
    sensor: SimSensor,
    wall: WallClock,
) -> None:
    """An expired device's JOIN raises a notification; once the user starts pairing
    again, the JOIN's next repeat is identified and answered, and it goes."""
    await proxy.connect()
    server: NetworkServer = loaded.runtime_data
    await wall.advance(timedelta(minutes=10, seconds=5))
    proxy.hello()
    await proxy.recv(cs.M_SERVER_STATUS)
    frame = sensor.join(HINT)
    proxy.uplink(frame)
    await proxy.nothing()
    assert len(notifications(hass)) == 1
    assert server.async_start_pairing(server.devices[DEV_EUI])
    await wall.advance(timedelta(seconds=30))
    rx = proxy.uplink(frame)
    await answer(proxy, rx)
    await hass.async_block_till_done()
    assert notifications(hass) == {}
    assert server.nearby == {}


async def test_notification_dismissed_on_confirm(
    hass: HomeAssistant, loaded: MockConfigEntry, proxy: SimProxy, sensor: SimSensor
) -> None:
    """Confirming a re-pair entry dismisses its notification."""
    await proxy.connect()
    await pair(hass, proxy, sensor)
    server: NetworkServer = loaded.runtime_data
    sensor.pairing.factory_reset()
    proxy.uplink(sensor.join(HINT))
    await proxy.nothing()
    [entry] = server.async_nearby()
    assert server.async_confirm_re_pair(entry.key) == "started"
    assert notifications(hass) == {}


async def test_notifications_cleared_on_reload(
    hass: HomeAssistant, loaded: MockConfigEntry, proxy: SimProxy, other_sensor: SimSensor
) -> None:
    """Entries live in memory only: a reload leaves no notification behind."""
    await proxy.connect()
    proxy.uplink(other_sensor.join(HINT))
    await proxy.nothing()
    assert len(notifications(hass)) == 1
    assert await hass.config_entries.async_reload(loaded.entry_id)
    await hass.async_block_till_done()
    assert notifications(hass) == {}


async def test_hint_escaped(
    hass: HomeAssistant, loaded: MockConfigEntry, proxy: SimProxy, other_sensor: SimSensor
) -> None:
    """A hint built to inject markdown or HTML is shown literally: no live link, no
    tag (Review Focus 3)."""
    await proxy.connect()
    proxy.uplink(other_sensor.join(b"ESPHOME [x](http://e) <img>"))
    await proxy.nothing()
    [note] = notifications(hass).values()
    message = note["message"]
    assert "[x](" not in message and "<img>" not in message
    assert r"ESPHOME \[x\]\(http\:\/\/e\) \<img\>" in message


async def test_unpaired_device_notification(
    hass: HomeAssistant,
    loaded: MockConfigEntry,
    proxy: SimProxy,
    sensor: SimSensor,
    wall: WallClock,
) -> None:
    """A device whose code was entered but that never paired asks to pair, not to pair
    again: its notification does not call it paired."""
    await proxy.connect()
    await wall.advance(timedelta(minutes=10, seconds=5))
    proxy.hello()
    await proxy.recv(cs.M_SERVER_STATUS)
    proxy.uplink(sensor.join(HINT))
    await proxy.nothing()
    [note] = notifications(hass).values()
    assert note["title"] == "Front door wants to pair"
    assert "again" not in note["message"]
