"""Client behaviour against the fake projector."""

from __future__ import annotations

import asyncio
import logging
import warnings

import pytest
from bleak.backends.device import BLEDevice
from bleak.exc import BleakError

from custom_components.sony_lspx_p1.client import (
    FOCUS_IN_STANDBY,
    POWER_COMMAND_TRIES,
    ControllerNotFoundError,
    LSPXClient,
    LSPXError,
    NotPairedError,
    OwnControllerError,
    OwnControllerUnknownError,
    ProjectorBusyError,
    home_topology,
    make_ble_device,
)
from custom_components.sony_lspx_p1.protocol import (
    MAIN_BOARD_OP_LIMIT,
    AppState,
    BondCommandFailed,
    BondOp,
    CommandRejected,
    Controller,
    ErrorCode,
    NetTopology,
    Notification,
    NotifyOp,
    Op,
    Poster,
    ProtocolError,
)

from .conftest import until
from .fake_projector import FakeBleakClient, FakeProjector, _FakeServices

SOURCE_WRITES = (Op.STOP_APP, Op.SET_POSTER, Op.SET_NET_TOPOLOGY)


class _BLEDeviceOfBleak022:
    """BLEDevice's constructor in bleak 0.22, which Home Assistant ships before 2025.8: `rssi` is required."""

    def __init__(self, address: str, name: str | None, details: object, rssi: int, **kwargs: object) -> None:
        self.address, self.name, self.details, self.rssi = address, name, details, rssi


def test_make_ble_device_on_every_supported_bleak(monkeypatch: pytest.MonkeyPatch) -> None:
    with warnings.catch_warnings():
        warnings.simplefilter("error")  # bleak 1.0 and later warn about arguments they no longer take
        device = make_ble_device("AA:BB:CC:DD:EE:FF", "LSPXP1_1A2B", details={"source": "hci0"})
    assert (device.address, device.name, device.details) == ("AA:BB:CC:DD:EE:FF", "LSPXP1_1A2B", {"source": "hci0"})

    monkeypatch.setattr("custom_components.sony_lspx_p1.client.BLEDevice", _BLEDeviceOfBleak022)
    old = make_ble_device("AA:BB:CC:DD:EE:FF", "LSPXP1_1A2B")
    assert isinstance(old, _BLEDeviceOfBleak022)
    assert (old.address, old.name, old.details, old.rssi) == ("AA:BB:CC:DD:EE:FF", "LSPXP1_1A2B", None, -127)


@pytest.fixture
def client(ble_device: BLEDevice, fake_connection: list[FakeBleakClient]) -> LSPXClient:
    return LSPXClient(ble_device, idle_disconnect=False)


async def test_read_state(client: LSPXClient) -> None:
    state = await client.read_state()
    assert state.errors == {}
    assert state.power is True
    assert state.volume == 67
    assert state.brightness == 81
    assert state.focus == -370
    assert state.keystone == 5
    assert state.focus_limits.far == -383
    assert state.software_version == "3.1.15"
    assert (state.app_state, state.poster, state.net_topology) == (AppState.HDMI, 10, NetTopology.WIRELESS_HDMI)
    assert state.hdmi_status == (True, 4)
    assert state.usage_hours == 412.5
    assert state.auto_standby == (3, 1, 0)
    assert (state.syscon_version, state.light_engine_version, state.hdmi_tx_version) == ("1.0.4", "2.01", "1.2.0")
    # Static ranges are reused instead of read again.
    again = await client.read_state(state)
    assert again.focus_limits is state.focus_limits


async def test_manual_values_switch_auto_off(client: LSPXClient, projector: FakeProjector) -> None:
    projector.auto_brightness = [1, 1]
    assert await client.set_brightness(55) == 55
    assert projector.auto_brightness == [0, 0]

    assert await client.set_focus(-100) == -100
    assert projector.focus_assist == 0

    assert await client.set_direction(1) == 1
    assert projector.auto_direction == 0


async def test_unpaired_controller_is_reported(client: LSPXClient, projector: FakeProjector) -> None:
    projector.bonded = False
    with pytest.raises(NotPairedError):
        await client.command(Op.GET_POWER)
    # The rejected link is of no use: dropped, so that the next connection may go through another adapter or proxy.
    assert not client.is_connected


async def test_pairing(client: LSPXClient, projector: FakeProjector, fake_connection) -> None:
    projector.bonded = False
    await client.pair("Home Assistant")
    assert projector.bonded is True
    # A first pairing must not remove anything on the host: BlueZ would drop the device.
    assert sum(c.unpair_calls for c in fake_connection) == 0
    # Paired with the explicit call, which the projector answers by dropping the link.
    assert sum(c.pair_calls for c in fake_connection) == 1
    assert list(projector.controllers.values())[-1] == "Home Assistant"
    assert await client.set_volume(30) == 30


async def test_pairing_falls_back_to_encrypted_read(
    client: LSPXClient, projector: FakeProjector, fake_connection
) -> None:
    projector.bonded = False
    projector.pairing_via_call = False
    await client.pair("Home Assistant")
    assert projector.bonded is True
    assert sum(c.probe_reads for c in fake_connection) >= 1


async def test_pairing_reports_every_failed_attempt(client: LSPXClient, projector: FakeProjector) -> None:
    projector.bonded = False
    projector.pairing_via_read = False
    projector.pairing_via_call = False
    with pytest.raises(LSPXError) as err:
        await client.pair("Home Assistant")
    message = str(err.value)
    assert "encrypted read failed while pairing" in message
    assert "explicit pair failed while pairing" in message
    assert "AuthenticationFailed" in message


async def test_pairing_without_explicit_pair_support(
    ble_device: BLEDevice, projector: FakeProjector, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CoreBluetooth has no pair(); the encrypted read triggers pairing instead."""

    async def establish_connection(*args, **kwargs):
        return FakeBleakClient(projector, pair_supported=False)

    monkeypatch.setattr("custom_components.sony_lspx_p1.client.establish_connection", establish_connection)
    client = LSPXClient(ble_device, idle_disconnect=False)
    assert (await client.read_state()).power is True


async def test_busy_projector(client: LSPXClient, projector: FakeProjector) -> None:
    projector.busy = True
    with pytest.raises(ProjectorBusyError):
        await client.command(Op.GET_VOLUME)


async def test_reconnects_after_disconnect(client: LSPXClient, fake_connection: list[FakeBleakClient]) -> None:
    await client.command(Op.GET_POWER)
    fake_connection[-1].connected = False
    await client.command(Op.GET_POWER)
    assert len(fake_connection) == 2


async def test_security_is_attempted_once_per_connection(
    ble_device: BLEDevice, projector: FakeProjector, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A probe that keeps failing must not trigger pair() before every command."""
    fake = FakeBleakClient(projector)
    fake.encrypted = True
    fake.probe_fails = True

    async def establish_connection(*args, **kwargs):
        return fake

    monkeypatch.setattr("custom_components.sony_lspx_p1.client.establish_connection", establish_connection)
    client = LSPXClient(ble_device, idle_disconnect=False)
    state = await client.read_state()
    assert state.errors == {}
    assert fake.pair_calls == 1
    assert fake.probe_reads == 2


async def test_repairing_resets_stale_host_bond(
    client: LSPXClient, projector: FakeProjector, fake_connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    projector.bonded = False  # the projector forgot this controller...
    projector.host_bond_stale = True  # ...but the host still has a bond, so pair() does nothing
    await client.pair("Home Assistant", repairing=True)
    assert sum(c.unpair_calls for c in fake_connection) == 1
    assert projector.bonded is True
    assert await client.set_volume(20) == 20


async def test_stale_service_cache_is_rediscovered(
    client: LSPXClient, projector: FakeProjector, fake_connection
) -> None:
    projector.stale_service_cache = True
    projector.bonded = False
    await client.pair("Home Assistant")
    assert projector.bonded is True
    assert len(fake_connection) >= 2  # reconnected with fresh service discovery


async def test_link_dropping_mid_command_fails_fast(client: LSPXClient, fake_connection) -> None:
    await client.command(Op.GET_POWER)
    fake = fake_connection[-1]
    fake.silent = True
    loop = asyncio.get_running_loop()
    loop.call_later(0.05, fake.drop)
    start = loop.time()
    with pytest.raises(BleakError):
        await client.command(Op.GET_VOLUME)
    assert loop.time() - start < 1
    # The next command reconnects.
    assert await client.command(Op.GET_VOLUME) == b"\x43"
    assert len(fake_connection) == 2


@pytest.mark.parametrize(
    "code", [ErrorCode.UNKNOWN_COMMAND, ErrorCode.TIMEOUT, ErrorCode.MAIN_BOARD_STARTING], ids=lambda code: code.name
)
async def test_power_read_retries_through_transition(
    client: LSPXClient, projector: FakeProjector, monkeypatch: pytest.MonkeyPatch, code: ErrorCode
) -> None:
    """Seen from GetPower in the first seconds after a power-on: TIMEOUT twice, MAIN_BOARD_STARTING once."""
    monkeypatch.setattr("custom_components.sony_lspx_p1.client.TRANSITION_RETRY_DELAY", 0)
    projector.transition_code = code
    projector.transition_replies = 2
    state = await client.read_state()
    assert state.power is True
    assert "power" not in state.errors


@pytest.mark.parametrize(
    "code", [0x10, 0x00, ErrorCode.UNKNOWN_COMMAND, ErrorCode.MAIN_BOARD_STARTING, ErrorCode.TIMEOUT]
)
async def test_power_command_is_sent_again_while_switching(
    client: LSPXClient, projector: FakeProjector, monkeypatch: pytest.MonkeyPatch, code: int
) -> None:
    """0x10 was seen when the power was switched on and off within seconds."""
    monkeypatch.setattr("custom_components.sony_lspx_p1.client.POWER_COMMAND_RETRY_DELAY", 0)
    projector.transition_code = code
    projector.transition_replies = 2
    await client.set_power(False)
    assert projector.power == 0


async def test_power_command_refused_for_good(
    client: LSPXClient, projector: FakeProjector, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("custom_components.sony_lspx_p1.client.POWER_COMMAND_RETRY_DELAY", 0)
    projector.rejections = {Op.SET_POWER: 0x10}
    with pytest.raises(CommandRejected):
        await client.set_power(False)
    assert [op for op, _ in projector.log].count(Op.SET_POWER) == POWER_COMMAND_TRIES
    projector.log.clear()
    projector.rejections = {Op.SET_POWER: ErrorCode.INVALID_ARGUMENT}
    with pytest.raises(CommandRejected):
        await client.set_power(False)
    assert [op for op, _ in projector.log].count(Op.SET_POWER) == 1


async def test_disconnects_soon_after_poll_and_later_after_commands(
    ble_device: BLEDevice, fake_connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("custom_components.sony_lspx_p1.client.POLL_LINGER", 0.05)
    client = LSPXClient(ble_device)
    await client.read_state()
    assert client.is_connected
    await asyncio.sleep(0.15)
    assert not client.is_connected

    await client.command(Op.GET_VOLUME, linger=0.3)
    await client.read_state()  # a poll must not cut a user's linger short
    await asyncio.sleep(0.15)
    assert client.is_connected
    await asyncio.sleep(0.3)
    assert not client.is_connected


async def test_first_pairing_never_removes_the_host_bond(
    client: LSPXClient, projector: FakeProjector, fake_connection
) -> None:
    projector.bonded = False
    projector.host_bond_stale = True
    with pytest.raises(LSPXError):
        await client.pair("Home Assistant")
    assert sum(c.unpair_calls for c in fake_connection) == 0


class FakeBlueZBond:
    """BlueZ's bond with the projector.

    Removing it ends ``projector.host_bond_stale``, unless ``clears_link_bond`` is off (the stale bond is a proxy's).
    """

    PATH = "/org/bluez/hci0/dev_DD_77_D5_94_25_80"

    def __init__(
        self,
        projector: FakeProjector,
        monkeypatch: pytest.MonkeyPatch,
        *,
        removable: bool = True,
        clears_link_bond: bool = True,
    ) -> None:
        self.projector = projector
        self.held = True
        self.removable = removable
        self.clears_link_bond = clears_link_bond
        self.removals = 0
        monkeypatch.setattr("custom_components.sony_lspx_p1.client.bluez_bonds", self.bonds)
        monkeypatch.setattr("custom_components.sony_lspx_p1.client.remove_bluez_bonds", self.remove)

    async def bonds(self, address: str) -> list[str]:
        return [self.PATH] if self.held else []

    async def remove(self, address: str) -> list[str]:
        self.removals += 1
        if not (self.held and self.removable):
            return []
        self.held = False
        if self.clears_link_bond:
            self.projector.host_bond_stale = False
        return [self.PATH]


def drop_links_with_stale_bond(
    client: LSPXClient,
    projector: FakeProjector,
    monkeypatch: pytest.MonkeyPatch,
    *,
    tries: int = 4,
    cut_by: Exception | None = None,
) -> None:
    """The projector drops every link made with a key it forgot, before any command (seen through BlueZ).

    Each connect reports ``tries`` failed tries, as bleak-retry-connector's are; ``cut_by`` ends the connect instead of
    the last try's error, as the outer timeout may.
    """
    from custom_components.sony_lspx_p1 import client as client_module  # noqa: PLC0415

    establish = client_module.establish_connection

    async def establish_connection(*args, **kwargs):
        if projector.host_bond_stale:
            err = BleakError("failed to discover services, device disconnected")
            for _ in range(tries):
                client._attempt_failed(10.0, err)
            raise cut_by or err
        return await establish(*args, **kwargs)

    monkeypatch.setattr(client_module, "establish_connection", establish_connection)


def time_out_every_link(monkeypatch: pytest.MonkeyPatch) -> None:
    """As while the projector's one connection is held elsewhere (Sony's app on the phone, seen for hours)."""

    async def establish_connection(*args, **kwargs):
        raise BleakError("LSPXP1_6320 - DD:77:D5:94:25:80: Failed to connect after 4 attempt(s): TimeoutError")

    monkeypatch.setattr("custom_components.sony_lspx_p1.client.establish_connection", establish_connection)


async def test_pairing_removes_a_bluez_bond_the_projector_forgot(
    client: LSPXClient, projector: FakeProjector, fake_connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Seen: Home Assistant removed and added again, after its entry was deleted in the app: every link dropped."""
    projector.bonded = False
    projector.host_bond_stale = True
    drop_links_with_stale_bond(client, projector, monkeypatch)
    bluez = FakeBlueZBond(projector, monkeypatch)
    await client.pair("Home Assistant")  # a first pairing: no entry in Home Assistant
    # Removed over D-Bus, right after the first attempt, without a link (there is none to be had).
    assert bluez.removals == 1
    assert sum(c.unpair_calls for c in fake_connection) == 0
    assert projector.bonded is True
    assert await client.set_volume(20) == 20


@pytest.mark.usefixtures("fake_connection")
async def test_pairing_keeps_a_bluez_bond_the_projector_accepts(
    client: LSPXClient, projector: FakeProjector, monkeypatch: pytest.MonkeyPatch
) -> None:
    bluez = FakeBlueZBond(projector, monkeypatch)
    await client.pair("Home Assistant")
    assert bluez.removals == 0


@pytest.mark.usefixtures("fake_connection")
async def test_pairing_keeps_a_bluez_bond_when_pairing_itself_fails(
    client: LSPXClient, projector: FakeProjector, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A link that gets as far as the bonding window proves the bond works (say, "Restrict adding smartphones")."""
    projector.bonded = False
    projector.pairing_via_call = False
    projector.pairing_via_read = False
    bluez = FakeBlueZBond(projector, monkeypatch)
    with pytest.raises(LSPXError):
        await client.pair("Home Assistant")
    assert bluez.removals == 0


async def test_pairing_keeps_a_bluez_bond_while_connections_time_out(
    client: LSPXClient, projector: FakeProjector, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The link held elsewhere: every attempt fails to connect, reported as such, and the bond may still be good."""
    projector.bonded = False
    bluez = FakeBlueZBond(projector, monkeypatch)
    time_out_every_link(monkeypatch)
    with pytest.raises(BleakError, match=r"^connecting: "):
        await client.pair("Home Assistant")
    assert bluez.removals == 0


async def test_repairing_keeps_a_bluez_bond_while_connections_time_out(
    client: LSPXClient, projector: FakeProjector, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The rejections that began the reauth may have come through a proxy without the pairing: no link, no removal."""
    projector.bonded = False
    bluez = FakeBlueZBond(projector, monkeypatch)
    time_out_every_link(monkeypatch)
    with pytest.raises(BleakError, match=r"^connecting: "):
        await client.pair("Home Assistant", repairing=True)
    assert bluez.removals == 0


async def test_repairing_removes_a_proxys_bond_through_the_link(
    client: LSPXClient, projector: FakeProjector, fake_connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The adapter's bond works, but the link goes through a proxy with a stale one (a Pi plus a proxy, both paired)."""
    projector.bonded = False
    projector.host_bond_stale = True
    bluez = FakeBlueZBond(projector, monkeypatch, clears_link_bond=False)
    await client.pair("Home Assistant", repairing=True)
    assert bluez.removals == 0
    assert sum(c.unpair_calls for c in fake_connection) == 1
    assert projector.bonded is True


@pytest.mark.usefixtures("fake_connection")
async def test_a_stale_bluez_bond_is_removed_when_the_connect_times_out_in_the_end(
    client: LSPXClient, projector: FakeProjector, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The tries dropped as BlueZ made them, but the connect ended by timing out (tries through a proxy in between)."""
    projector.bonded = False
    projector.host_bond_stale = True
    drop_links_with_stale_bond(client, projector, monkeypatch, cut_by=TimeoutError())
    bluez = FakeBlueZBond(projector, monkeypatch)
    await client.pair("Home Assistant")
    assert bluez.removals == 1
    assert projector.bonded is True


@pytest.mark.usefixtures("fake_connection")
async def test_one_dropped_link_keeps_the_bluez_bond(
    client: LSPXClient, projector: FakeProjector, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A link at the edge of range may drop during service discovery once, with a good bond."""
    projector.bonded = False
    projector.host_bond_stale = True
    drop_links_with_stale_bond(client, projector, monkeypatch, tries=1, cut_by=TimeoutError())
    bluez = FakeBlueZBond(projector, monkeypatch)
    with pytest.raises(BleakError):
        await client.pair("Home Assistant")
    # The first attempt saw a single drop, too few to remove the bond; a first pairing removes it nowhere else.
    assert bluez.removals == 0


@pytest.mark.usefixtures("fake_connection")
async def test_a_bluez_bond_that_will_not_go(
    client: LSPXClient, projector: FakeProjector, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    projector.bonded = False
    projector.host_bond_stale = True
    drop_links_with_stale_bond(client, projector, monkeypatch)
    bluez = FakeBlueZBond(projector, monkeypatch, removable=False)
    with caplog.at_level(logging.DEBUG, logger="custom_components.sony_lspx_p1.client"), pytest.raises(BleakError):
        await client.pair("Home Assistant")
    assert bluez.removals == 1
    assert "BlueZ's bond could not be removed" in caplog.text


async def test_a_connect_cut_short_counts_as_failed(client: LSPXClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """For the Connection sensor: a connect that a timeout around it cancels did not get a link either."""

    async def establish_connection(*args, **kwargs):
        await asyncio.Event().wait()

    monkeypatch.setattr("custom_components.sony_lspx_p1.client.establish_connection", establish_connection)
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(client.command(Op.GET_POWER), 0.01)
    assert client.last_connect.failed


async def test_notifications_are_retried_while_bluez_catches_up(
    client: LSPXClient, projector: FakeProjector, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("custom_components.sony_lspx_p1.client.NOTIFY_RETRY_DELAY", 0)
    projector.notify_failures = 2
    assert (await client.read_state()).power is True


async def test_restriction_and_controllers(client: LSPXClient, projector: FakeProjector) -> None:
    projector.blocked = {0}
    state = await client.read_state()
    assert state.restrict_new_controllers is False
    assert [(c.name, c.allowed) for c in state.controllers] == [("iPhone", False)]

    assert await client.set_restrict_new_controllers(True) is True
    assert projector.restrict == 1
    assert await client.set_restrict_new_controllers(False) is False
    assert projector.restrict == 0


async def test_failing_bonding_reads_leave_the_controls_alone(client: LSPXClient, projector: FakeProjector) -> None:
    projector.bond_failures = 1
    state = await client.read_state()
    assert state.restrict_new_controllers is None
    assert "restrict_new_controllers" in state.errors
    assert state.controllers is not None
    assert state.volume == 67

    # The next polls leave the bonding service alone for a while, keeping the last values.
    projector.bond_ops.clear()
    again = await client.read_state(state)
    assert projector.bond_ops == []
    assert again.controllers == state.controllers
    assert again.errors == {}


async def test_poster_from_hdmi_follows_the_app(client: LSPXClient, projector: FakeProjector) -> None:
    projector.log.clear()
    await client.show_poster(Poster.DIGITAL_CLOCK_1, software_version="3.1.15")
    writes = [(op, payload) for op, payload in projector.log if op in SOURCE_WRITES]
    # Close HDMI, choose the poster, then give the Wi-Fi back to the home network (HomePoster on firmware 3).
    assert writes == [(Op.STOP_APP, b""), (Op.SET_POSTER, b"\x00\x09"), (Op.SET_NET_TOPOLOGY, b"\x11")]
    assert (projector.app_state, projector.poster) == (AppState.POSTER, 9)


async def test_poster_to_poster_only_sets_the_poster(client: LSPXClient, projector: FakeProjector) -> None:
    projector.app_state, projector.topology = AppState.POSTER, NetTopology.HOME_POSTER
    projector.log.clear()
    await client.show_poster(Poster.WINDOW)
    assert [(op, p) for op, p in projector.log if op in SOURCE_WRITES] == [(Op.SET_POSTER, b"\x00\x06")]


async def test_hdmi(client: LSPXClient, projector: FakeProjector) -> None:
    projector.app_state, projector.topology = AppState.POSTER, NetTopology.HOME_POSTER
    await client.show_hdmi()
    assert projector.topology == NetTopology.WIRELESS_HDMI
    assert projector.app_state == AppState.HDMI


def test_home_topology_depends_on_firmware() -> None:
    assert home_topology("3.1.15") == NetTopology.HOME_POSTER
    assert home_topology("2.0.1") == NetTopology.HOME
    assert home_topology(None) == NetTopology.HOME


async def test_switching_waits_for_a_slow_projector(
    client: LSPXClient, projector: FakeProjector, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The projector answers a source switch only once it is done, which can take longer than other replies.
    monkeypatch.setattr("custom_components.sony_lspx_p1.client.REPLY_TIMEOUT", 0.05)
    projector.reply_delays = {Op.SET_POSTER: 0.2, Op.SET_NET_TOPOLOGY: 0.2}
    await client.show_poster(Poster.ANALOG_CLOCK_1, software_version="3.1.15")
    assert (projector.poster, projector.topology) == (7, NetTopology.HOME_POSTER)
    await client.show_hdmi()
    assert projector.topology == NetTopology.WIRELESS_HDMI
    # Other commands keep the short timeout.
    projector.reply_delays = {Op.GET_VOLUME: 0.2}
    with pytest.raises(TimeoutError):
        await client.command(Op.GET_VOLUME)
    await asyncio.sleep(0.2)  # let the late reply arrive before the test ends


async def test_close_ends_a_switch_waiting_for_its_reply(client: LSPXClient, projector: FakeProjector) -> None:
    projector.reply_delays = {Op.SET_NET_TOPOLOGY: 0.5}
    switch = asyncio.create_task(client.show_hdmi())
    await until(lambda: Op.SET_NET_TOPOLOGY in [op for op, _ in projector.log])  # waiting for the reply
    assert client._lock.locked()
    async with asyncio.timeout(0.2):  # not the whole wait for the reply
        await client.close()
    with pytest.raises(BleakError):
        await switch
    with pytest.raises(BleakError, match="closed"):
        await client.command(Op.GET_VOLUME)  # nor does it connect again
    assert not client.is_connected
    await asyncio.sleep(0.5)  # the late reply


async def test_close_while_connecting_ends_the_command(client: LSPXClient, monkeypatch: pytest.MonkeyPatch) -> None:
    securing, go_on = asyncio.Event(), asyncio.Event()
    secure = client._secure

    async def slow_secure(link: object, *, force: bool = False) -> None:
        securing.set()
        await go_on.wait()
        await secure(link, force=force)  # type: ignore[arg-type]

    monkeypatch.setattr(client, "_secure", slow_secure)
    command = asyncio.create_task(client.command(Op.GET_VOLUME))
    await securing.wait()
    closing = asyncio.create_task(client.close())
    await asyncio.sleep(0)
    go_on.set()
    with pytest.raises(BleakError, match="closed"):
        await command
    await closing
    assert not client.is_connected


async def test_standby_after_inactivity_keeps_the_other_triggers(client: LSPXClient, projector: FakeProjector) -> None:
    assert await client.set_standby_after_inactivity(False) == (3, 0, 0)
    projector.auto_standby = [2, 0, 3]
    assert await client.set_standby_after_inactivity(True) == (2, 1, 3)


REBOOT = (Op.REBOOT, b"")


async def test_reboot_counts_the_link_dropping_as_done(
    client: LSPXClient, projector: FakeProjector, fake_connection
) -> None:
    assert await client.reboot() == "link dropped"
    assert projector.log.count(REBOOT) == 1
    assert not client.is_connected
    # The next command reconnects.
    assert await client.command(Op.GET_VOLUME) == b"\x43"
    assert len(fake_connection) == 2


async def test_reboot_acknowledged_or_unanswered(
    client: LSPXClient, projector: FakeProjector, fake_connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    projector.reboot_drops_link = False
    assert await client.reboot() == "acknowledged"
    assert not client.is_connected  # dropped anyway: the projector is restarting

    monkeypatch.setattr("custom_components.sony_lspx_p1.client.REPLY_TIMEOUT", 0.05)
    await client.command(Op.GET_POWER)
    fake_connection[-1].silent = True
    assert await client.reboot() == "no reply"
    assert projector.log.count(REBOOT) == 2


async def test_reboot_fails_when_it_cannot_be_sent(
    client: LSPXClient, projector: FakeProjector, monkeypatch: pytest.MonkeyPatch
) -> None:
    projector.busy = True
    with pytest.raises(ProjectorBusyError):
        await client.reboot()
    projector.busy = False
    projector.bonded = False
    with pytest.raises(NotPairedError):
        await client.reboot()

    async def failing_connection(*args, **kwargs):
        raise BleakError("Failed to connect")

    monkeypatch.setattr("custom_components.sony_lspx_p1.client.establish_connection", failing_connection)
    with pytest.raises(BleakError):
        await client.reboot()


async def test_rejected_reads_only_affect_their_own_values(client: LSPXClient, projector: FakeProjector) -> None:
    projector.rejections = {Op.GET_VOLUME: ErrorCode.INVALID_ARGUMENT, Op.GET_PICTURE_RANGE: ErrorCode.RUNTIME_ERROR}
    state = await client.read_state()
    assert state.power is True
    assert (state.volume, state.picture_range) == (None, None)
    assert set(state.errors) == {"volume", "picture_range"}
    assert state.brightness == 81
    # A static value that could not be read is tried again on the next poll.
    projector.rejections = {}
    again = await client.read_state(state)
    assert again.picture_range is not None
    assert again.errors == {}


async def test_power_read_rejected_for_other_reasons_fails_the_poll(
    client: LSPXClient, projector: FakeProjector
) -> None:
    projector.rejections = {Op.GET_POWER: ErrorCode.MODULE_ERROR}
    with pytest.raises(CommandRejected) as err:
        await client.read_state()
    assert err.value.code == ErrorCode.MODULE_ERROR


async def test_stray_frames_are_ignored_while_waiting_for_a_reply(client: LSPXClient, projector: FakeProjector) -> None:
    # A late reply to another command and a frame too short to parse arrive before the real reply.
    projector.unsolicited = [bytes.fromhex("02016151"), b"\x02"]
    assert await client.command(Op.GET_VOLUME) == b"\x43"


CLIENT_LOGGER = "custom_components.sony_lspx_p1.client"


async def test_notifications_go_to_the_callback_not_the_replies(
    client: LSPXClient, fake_connection: list[FakeBleakClient], caplog: pytest.LogCaptureFixture
) -> None:
    received: list[Notification] = []
    client.set_notification_callback(received.append)
    await client.command(Op.GET_POWER)
    with caplog.at_level(logging.DEBUG, CLIENT_LOGGER):
        fake_connection[0].notify(bytes.fromhex("01801210"))  # between commands, while the link is still open
        assert await client.command(Op.GET_VOLUME) == b"\x43"
    assert received == [Notification(NotifyOp.APP_STATE, 1, b"\x10")]
    assert "notification 0x8012 (APP_STATE), result 1, data 10 (frame 01801210)" in caplog.text
    assert "dropping frame" not in caplog.text  # it never reached the reply queue


async def test_notification_in_the_middle_of_a_command_leaves_the_reply_alone(
    client: LSPXClient, projector: FakeProjector
) -> None:
    received: list[Notification] = []
    client.set_notification_callback(received.append)
    projector.unsolicited = [bytes.fromhex("01800000"), bytes.fromhex("02016151")]  # and a late reply
    assert await client.command(Op.GET_VOLUME) == b"\x43"
    assert [n.op for n in received] == [NotifyOp.POWER]
    # Nor is one with an ACK result byte taken for a reply.
    projector.unsolicited = [bytes.fromhex("02800000")]
    assert await client.command(Op.GET_POWER) == b"\x10"
    assert [n.op for n in received] == [NotifyOp.POWER, NotifyOp.POWER]


async def test_unknown_notifications_are_logged_and_passed_on(
    client: LSPXClient, fake_connection: list[FakeBleakClient], caplog: pytest.LogCaptureFixture
) -> None:
    await client.command(Op.GET_POWER)
    with caplog.at_level(logging.DEBUG, CLIENT_LOGGER):
        fake_connection[0].notify(bytes.fromhex("018020ab"))  # no callback yet: only logged
        received: list[Notification] = []
        client.set_notification_callback(received.append)
        fake_connection[0].notify(bytes.fromhex("018020"))
    assert "notification 0x8020 (unknown), result 1, data ab" in caplog.text
    assert received == [Notification(0x8020, 1, b"")]


async def test_failing_notification_callback_does_not_affect_commands(
    client: LSPXClient, projector: FakeProjector, caplog: pytest.LogCaptureFixture
) -> None:
    def fail(_notification: Notification) -> None:
        raise RuntimeError("boom")

    client.set_notification_callback(fail)
    projector.unsolicited = [bytes.fromhex("01801210")]
    assert await client.command(Op.GET_VOLUME) == b"\x43"
    assert "handling notification 01801210 failed" in caplog.text


async def test_frames_framed_otherwise_are_ignored_as_before(
    client: LSPXClient, fake_connection: list[FakeBleakClient], caplog: pytest.LogCaptureFixture
) -> None:
    # A notification without the result byte would look like this: not recognised, so it stays with the replies,
    # which drop it (logging it) as they always did.
    received: list[Notification] = []
    client.set_notification_callback(received.append)
    await client.command(Op.GET_POWER)
    with caplog.at_level(logging.DEBUG, CLIENT_LOGGER):
        fake_connection[0].notify(bytes.fromhex("801210"))
        assert await client.command(Op.GET_VOLUME) == b"\x43"
    assert received == []
    assert "dropping frame 801210 that arrived between commands" in caplog.text


async def test_each_connection_has_an_outcome_of_its_own(client: LSPXClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """The coordinator keeps the outcome of a failed connection while a command may already connect again."""

    async def dropped(*_args: object, **_kwargs: object) -> None:
        error = BleakError("failed to discover services, device disconnected")
        client._attempt_failed(1.0, error)
        raise error

    with monkeypatch.context() as patched:
        patched.setattr("custom_components.sony_lspx_p1.client.establish_connection", dropped)
        with pytest.raises(BleakError):
            await client.command(Op.GET_POWER)
    first = client.last_connect
    assert (first.failed, first.tries_failed, first.drops) == (True, 1, 1)
    await client.command(Op.GET_POWER)
    latest = client.last_connect
    assert (latest.failed, latest.tries_failed, latest.drops) == (False, 0, 0)
    assert (first.failed, first.tries_failed, first.drops) == (True, 1, 1)


async def test_late_disconnect_of_a_replaced_link_is_ignored(
    client: LSPXClient, fake_connection: list[FakeBleakClient]
) -> None:
    await client.command(Op.GET_POWER)
    old = fake_connection[0]
    old.connected = False
    await client.command(Op.GET_POWER)
    old.drop()  # BlueZ reports the old link's disconnection only now
    assert client.is_connected
    await client.command(Op.GET_POWER)
    assert len(fake_connection) == 2


async def test_missing_characteristics_after_rediscovery_fail(
    ble_device: BLEDevice, projector: FakeProjector, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def establish_connection(*args, **kwargs):
        client = FakeBleakClient(projector)
        client.services = _FakeServices(hide_bonding=True)  # not even a fresh discovery finds them
        return client

    monkeypatch.setattr("custom_components.sony_lspx_p1.client.establish_connection", establish_connection)
    client = LSPXClient(ble_device, idle_disconnect=False)
    with pytest.raises(BleakError, match="did not expose characteristics"):
        await client.command(Op.GET_POWER)
    assert not client.is_connected


async def test_notifications_that_never_start_fail(
    client: LSPXClient, projector: FakeProjector, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("custom_components.sony_lspx_p1.client.NOTIFY_RETRY_DELAY", 0)
    projector.notify_failures = 10
    with pytest.raises(BleakError, match="StartNotify"):
        await client.command(Op.GET_POWER)
    assert not client.is_connected


async def test_connecting_cancelled_before_notifications_drops_the_link(
    client: LSPXClient, fake_connection: list[FakeBleakClient], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A command cut short by a timeout around it must not leave a link that would never bring a reply."""
    enabling = asyncio.Event()

    async def never_enabled(*_args: object) -> None:
        enabling.set()
        await asyncio.Event().wait()

    with monkeypatch.context() as patched:
        patched.setattr(FakeBleakClient, "start_notify", never_enabled)
        command = asyncio.create_task(client.command(Op.GET_VOLUME))
        await enabling.wait()
        command.cancel()
        with pytest.raises(asyncio.CancelledError):
            await command
    assert not client.is_connected
    assert not fake_connection[0].connected
    assert client.stats.links_lost == 0  # dropped by the client
    assert await client.command(Op.GET_VOLUME) == b"\x43"
    assert len(fake_connection) == 2


async def test_pairing_refused_bonding_mode(
    client: LSPXClient, projector: FakeProjector, monkeypatch: pytest.MonkeyPatch
) -> None:
    projector.bonded = False
    monkeypatch.setattr(projector, "handle_bond", lambda data, encrypted: b"\x02\x10")
    with pytest.raises(LSPXError, match="refused bonding mode"):
        await client.pair("Home Assistant")
    assert projector.bonded is False


async def test_pairing_on_a_stack_without_explicit_pairing(
    ble_device: BLEDevice, projector: FakeProjector, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CoreBluetooth: the explicit pair() attempt fails at once and the encrypted read pairs instead."""

    async def establish_connection(*args, **kwargs):
        return FakeBleakClient(projector, pair_supported=False, disconnected_callback=kwargs["disconnected_callback"])

    monkeypatch.setattr("custom_components.sony_lspx_p1.client.establish_connection", establish_connection)
    projector.bonded = False
    client = LSPXClient(ble_device, idle_disconnect=False)
    await client.pair("Home Assistant")
    assert projector.bonded is True
    assert await client.set_volume(40) == 40


async def test_empty_restriction_reply_is_a_protocol_error(
    client: LSPXClient, projector: FakeProjector, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(projector, "handle_bond", lambda data, encrypted: bytes([1, data[0]]))
    with pytest.raises(ProtocolError):
        await client.get_restrict_new_controllers()


async def test_bonding_service_calls_fail_on_bluetooth_errors(
    client: LSPXClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def failing_connection(*args, **kwargs):
        raise BleakError("Failed to connect")

    monkeypatch.setattr("custom_components.sony_lspx_p1.client.establish_connection", failing_connection)
    with pytest.raises(BleakError):
        await client.get_restrict_new_controllers()
    with pytest.raises(BleakError):
        await client.read_controllers()
    assert not client.is_connected


async def test_reboot_rejected(client: LSPXClient, projector: FakeProjector) -> None:
    projector.rejections = {Op.REBOOT: ErrorCode.UNKNOWN_COMMAND}
    with pytest.raises(CommandRejected):
        await client.reboot()
    assert not client.is_connected


@pytest.fixture
def three_controllers(projector: FakeProjector) -> FakeProjector:
    """Two entries named Home Assistant, as after pairing again through another adapter; 0xB31D is us."""
    projector.controllers = {0x6531: "iPhone", 0xB31D: "Home Assistant", 0x0C07: "Home Assistant"}
    projector.my_id = 0xB31D
    return projector


async def test_remove_block_and_allow_controllers(client: LSPXClient, three_controllers: FakeProjector) -> None:
    projector = three_controllers
    controllers = await client.manage_controller(BondOp.BLOCK_CONTROLLER, 0x6531)
    assert projector.bond_writes[-1] == b"\x03\x65\x31"  # [op][id:u16 big-endian]
    assert [(c.id, c.allowed) for c in controllers] == [(0x6531, False), (0xB31D, True), (0x0C07, True)]

    controllers = await client.manage_controller(BondOp.ALLOW_CONTROLLER, 0x6531)
    assert projector.bond_writes[-1] == b"\x02\x65\x31"
    assert all(c.allowed for c in controllers)

    projector.bond_writes.clear()
    controllers = await client.manage_controller(BondOp.DELETE_CONTROLLER, 0x0C07)
    # Removing or blocking asks which entry is this controller first.
    assert projector.bond_writes == [b"\x06", b"\x01\x0c\x07"]
    assert [c.id for c in controllers] == [0x6531, 0xB31D]
    assert set(projector.controllers) == {0x6531, 0xB31D}


async def test_never_removes_or_blocks_itself(client: LSPXClient, three_controllers: FakeProjector) -> None:
    for op in (BondOp.DELETE_CONTROLLER, BondOp.BLOCK_CONTROLLER):
        with pytest.raises(OwnControllerError):
            await client.manage_controller(op, 0xB31D)
    assert BondOp.DELETE_CONTROLLER not in three_controllers.bond_ops
    assert BondOp.BLOCK_CONTROLLER not in three_controllers.bond_ops
    # Allowing itself cannot cut it off.
    assert len(await client.manage_controller(BondOp.ALLOW_CONTROLLER, 0xB31D)) == 3


async def test_unknown_controller_is_refused(client: LSPXClient, three_controllers: FakeProjector) -> None:
    for op in (BondOp.DELETE_CONTROLLER, BondOp.ALLOW_CONTROLLER):
        with pytest.raises(ControllerNotFoundError):
            await client.manage_controller(op, 0x4242)
    assert [w[0] for w in three_controllers.bond_writes] == [BondOp.GET_MY_ID]


@pytest.mark.parametrize("my_id", [None, 0x4242], ids=["no answer", "not in the list"])
async def test_nothing_removed_without_knowing_which_entry_is_this_one(
    client: LSPXClient, three_controllers: FakeProjector, my_id: int | None
) -> None:
    three_controllers.my_id = my_id
    with pytest.raises(OwnControllerUnknownError):
        await client.manage_controller(BondOp.DELETE_CONTROLLER, 0x0C07)
    assert len(three_controllers.controllers) == 3


async def test_failed_controller_operation(client: LSPXClient, three_controllers: FakeProjector) -> None:
    three_controllers.failing_bond_ops = {BondOp.DELETE_CONTROLLER}
    with pytest.raises(BondCommandFailed):
        await client.manage_controller(BondOp.DELETE_CONTROLLER, 0x0C07)
    assert len(three_controllers.controllers) == 3


async def test_list_after_a_change_that_cannot_be_read_back(
    client: LSPXClient, three_controllers: FakeProjector, monkeypatch: pytest.MonkeyPatch
) -> None:
    read = client.read_controllers
    calls = 0

    async def flaky_read(*, linger: float = 15.0) -> list[Controller]:
        nonlocal calls
        calls += 1
        if calls > 1:
            raise BleakError("link lost")
        return await read(linger=linger)

    monkeypatch.setattr(client, "read_controllers", flaky_read)
    controllers = await client.manage_controller(BondOp.DELETE_CONTROLLER, 0x0C07)
    assert [c.id for c in controllers] == [0x6531, 0xB31D]
    assert set(three_controllers.controllers) == {0x6531, 0xB31D}


async def test_manage_controller_rejects_other_operations(client: LSPXClient) -> None:
    with pytest.raises(ValueError, match="not an operation"):
        await client.manage_controller(BondOp.SET_PIN_CODE_FLAG, 1)


async def test_linger_at_most_only_brings_a_planned_disconnect_forward(
    ble_device: BLEDevice, projector: FakeProjector, fake_connection: list[FakeBleakClient]
) -> None:
    client = LSPXClient(ble_device)
    client.linger_at_most(1)  # nothing planned: nothing to do
    assert client._idle_handle is None
    await client.command(Op.GET_POWER, linger=5)
    loop = asyncio.get_running_loop()
    client.linger_at_most(10)  # later than planned: unchanged
    assert client._idle_deadline - loop.time() <= 5
    client.linger_at_most(0.01)
    assert client._idle_deadline - loop.time() <= 0.01
    await asyncio.sleep(0.05)
    assert not client.is_connected


MAIN_BOARD_READS = {Op.GET_APP_STATE, Op.GET_POSTER, Op.GET_NET_TOPOLOGY, Op.GET_HDMI_STATUS}
MAIN_BOARD_STATIC_READS = {Op.GET_SOC_SOFTWARE_VERSION, Op.GET_HDMI_TX_VERSION}


def main_board_ops(projector: FakeProjector, since: int) -> list[int]:
    return [op for op, _ in projector.log[since:] if op < MAIN_BOARD_OP_LIMIT]


async def test_deep_standby_asks_the_main_board_once_per_poll(client: LSPXClient, projector: FakeProjector) -> None:
    """Asleep in standby, the main board answers TIMEOUT after about 2 s each: its other reads are skipped."""
    projector.power = 0
    start = len(projector.log)
    awake = await client.read_state()
    assert awake.errors == {"focus": FOCUS_IN_STANDBY}  # not asked in standby
    assert Op.GET_FOCUS not in [op for op, _ in projector.log[start:]]
    assert not awake.main_board_asleep
    projector.main_board_asleep = True
    projector.asleep_reply_delay = 0.2
    loop = asyncio.get_running_loop()
    for previous in (awake, None):  # with the static values known, and without (set up in deep standby)
        start = len(projector.log)
        began = loop.time()
        state = await client.read_state(previous)
        assert loop.time() - began < 0.4  # one TIMEOUT, not four (or six)
        assert main_board_ops(projector, start) == [Op.GET_APP_STATE]
        assert state.main_board_asleep
        assert not state.main_board_starting
        assert state.power is False
        # The system controller's reads are unaffected; GetFocus, which answers MAIN_BOARD_STARTING, is not asked.
        assert (state.volume, state.brightness, state.keystone, state.usage_hours) == (67, 81, 5, 412.5)
        assert state.focus is None
        assert state.errors["focus"] == FOCUS_IN_STANDBY
        # What was skipped is unknown with an error, as if it had been asked and timed out.
        assert (state.app_state, state.poster, state.net_topology, state.hdmi_status) == (None, None, None, None)
        assert "TIMEOUT" in state.errors["app_state"]
        for attr in ("poster", "net_topology", "hdmi_status"):
            assert state.errors[attr].startswith("not asked: the main board is asleep in standby")
        if previous is None:
            assert (state.software_version, state.hdmi_tx_version) == (None, None)
            assert state.errors["software_version"].startswith("not asked")
        else:  # static values are kept as ever
            assert (state.software_version, state.hdmi_tx_version) == ("3.1.15", "1.2.0")
            assert "software_version" not in state.errors
    # Switched on, the next poll asks the main board everything again.
    await client.set_power(True)
    start = len(projector.log)
    on = await client.read_state(state)
    assert set(main_board_ops(projector, start)) == MAIN_BOARD_READS | MAIN_BOARD_STATIC_READS
    assert on.errors == {}
    assert not on.main_board_asleep
    assert on.app_state == AppState.HDMI
    assert on.focus == -370
    # The one expected TIMEOUT per poll is counted apart: no "last command error", nothing like start-up trouble.
    assert client.stats.expected_rejections == {"TIMEOUT": 2}
    assert client.stats.commands_rejected == {}
    assert client.stats.last_command_error is None


async def test_main_board_timeout_while_on_skips_nothing(client: LSPXClient, projector: FakeProjector) -> None:
    """Only in standby does a TIMEOUT mean the main board sleeps; switched on, each read stands on its own."""
    projector.rejections = {Op.GET_APP_STATE: ErrorCode.TIMEOUT}
    start = len(projector.log)
    state = await client.read_state()
    assert not state.main_board_asleep
    assert set(state.errors) == {"app_state"}
    assert set(main_board_ops(projector, start)) == MAIN_BOARD_READS | MAIN_BOARD_STATIC_READS
    assert state.poster == 10


async def test_other_main_board_errors_in_standby_skip_nothing(client: LSPXClient, projector: FakeProjector) -> None:
    projector.power = 0
    projector.rejections = {Op.GET_APP_STATE: ErrorCode.MAIN_BOARD_STARTING}
    state = await client.read_state()
    assert not state.main_board_asleep
    assert set(state.errors) == {"app_state", "focus"}
    assert client.stats.commands_rejected == {"MAIN_BOARD_STARTING": 1}  # not expected: counted as ever
    assert state.hdmi_status == (True, 4)
