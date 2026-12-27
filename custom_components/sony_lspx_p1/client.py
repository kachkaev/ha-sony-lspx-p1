"""Async Bluetooth LE client for the Sony LSPX-P1 projector.

Uses bleak and bleak-retry-connector only (no Home Assistant APIs), so tools/lspx_cli.py
can drive a projector with it from a terminal. One command is in flight at a time; the
connection is opened on demand and dropped soon after use so that the official
smartphone app can still connect and Bluetooth proxy slots are freed.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import inspect
import logging
from collections.abc import Awaitable, Callable, Collection
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import IntEnum
from typing import Any

from bleak import BleakClient
from bleak.backends.characteristic import BleakGATTCharacteristic
from bleak.backends.device import BLEDevice
from bleak.exc import BleakError
from bleak_retry_connector import (
    BleakClientWithServiceCache,
    BleakOutOfConnectionSlotsError,
    establish_connection,
)

from . import tunnel
from .bluez_agent import bluez_bonds, just_works_agent, remove_bluez_bonds
from .protocol import (
    AUTO_STANDBY_INACTIVITY,
    BOND_ACTIVATE_OPERATION,
    BOND_RESULT_SUCCESS,
    CHAR_BOND_CONTROL,
    CHAR_BONDED_LIST,
    CHAR_BONDING_NAME,
    CHAR_COMMAND,
    CHAR_SECURITY_PROBE,
    CONTROLLER_OPS,
    MAIN_BOARD_OP_LIMIT,
    SELF_LOCKOUT_OPS,
    STATE_READS,
    STATIC_READS,
    AppState,
    AutoStandby,
    BondCommandFailed,
    BondOp,
    CommandRejected,
    Controller,
    ErrorCode,
    NetTopology,
    Notification,
    Op,
    PictureMode,
    Poster,
    ProjectorState,
    ProtocolError,
    apply_controller_op,
    check_bond_reply,
    check_reply,
    decode_auto_brightness,
    decode_auto_standby,
    decode_bool,
    decode_controllers,
    decode_focus,
    decode_keystone,
    decode_notification,
    decode_power,
    decode_rgb,
    decode_u8,
    decode_u16,
    encode_bond_activation,
    encode_bond_op,
    encode_command,
    payload_auto_brightness,
    payload_bool,
    payload_focus,
    payload_keystone,
    payload_power,
    payload_u8,
    payload_u16,
)

_LOGGER = logging.getLogger(__name__)

REPLY_TIMEOUT = 8.0
# Switching between HDMI and posters: the projector answers only once the switch is done,
# which can take much longer (the app waits up to 60 s).
SWITCH_REPLY_TIMEOUT = 60.0
# How long to keep the link open after the last command: longer after user actions
# (sliders are often moved several times in a row), short after background polls.
COMMAND_LINGER = 15.0
POLL_LINGER = 2.0
TRANSITION_RETRIES = 3
TRANSITION_RETRY_DELAY = 1.5
# Rejections of GetPower that _read_power tries again (TIMEOUT too, raised as ProjectorBusyError): they come and go
# while switching between standby and on.
POWER_TRANSITION_CODES = frozenset({ErrorCode.UNKNOWN_COMMAND, ErrorCode.MAIN_BOARD_STARTING})
# SetPower is sent again this many times, this far apart, while the projector refuses it: just after a power change it
# was seen refusing the next one, with code 0x10, which the app does not know (see set_power).
POWER_COMMAND_TRIES = 6
POWER_COMMAND_BUSY_RETRIES = 2  # after TIMEOUT, which a stuck projector answers too (2 s each)
POWER_COMMAND_RETRY_DELAY = 2.0
# Time for BlueZ to see the device again after its bond was removed.
UNPAIR_SETTLE = 3.0
# The projector drops the link after a failed pairing attempt; wait before the next one.
PAIRING_RETRY_DELAY = 2.0
PAIR_BY_READ = "encrypted read"
PAIR_BY_CALL = "explicit pair"
# What an attempt removes on the host before pairing:
KEEP_BOND = "keep"
REMOVE_BLUEZ_BOND = "BlueZ's"  # over D-Bus, with no link needed
REMOVE_ANY_BOND = "any"  # BlueZ's, then through a link (a proxy's; on BlueZ that drops the whole device)
# (method, removal). The explicit call works on BlueZ (with the temporary agent) and ESPHome
# proxies and fails instantly where unsupported (macOS), where the encrypted read pairs
# instead. The read is tried twice because the projector may need a moment after a failed attempt.
PAIRING_ATTEMPTS = ((PAIR_BY_CALL, KEEP_BOND), (PAIR_BY_READ, KEEP_BOND), (PAIR_BY_READ, KEEP_BOND))
# When re-pairing a known projector, the host may still hold a bond the projector forgot.
REPAIRING_EXTRA_ATTEMPTS = ((PAIR_BY_READ, REMOVE_ANY_BOND),)
# Comes second when BlueZ holds a bond and the first attempt could not connect because a link dropped as it was made:
# a projector that forgot the bond (its entry deleted in the app) drops every link BlueZ makes with it before any
# command (seen: "failed to discover services, device disconnected", ten tries in a row), so the attempts after the
# first would fail the same way; for a first pairing too, as Home Assistant removed and added again keeps the
# adapter's bond. Other failures are left alone: a projector whose one connection is held elsewhere (Sony's app)
# times out, and its bond may still be good; getting further than connecting proves the bond works.
STALE_BLUEZ_BOND_ATTEMPT = (PAIR_BY_CALL, REMOVE_BLUEZ_BOND)
# A try to connect that failed this way (from BlueZ, through bleak) shows the link was made, then dropped.
LINK_DROPPED_ON_CONNECT = "device disconnected"
# How many such tries in one pairing allow removing BlueZ's bond. Not one: a link at the edge of range can drop during
# service discovery now and then with a good bond (and pairing again may then add a second entry). A forgotten bond
# drops every try (ten in a row were seen), and one connect makes several.
LINK_DROPS_BEFORE_REMOVAL = 2
# Replies may be notified twice, and a new connection may begin with the last frame of the one before (seen through
# Home Assistant: the copy came at most one command later, well within this). Replies carry no sequence number, so
# before sending a command with the opcode of the last reply, the client waits up to this long for that copy.
DUPLICATE_WINDOW = 0.5
NOTIFY_RETRIES = 4
# After a failed read through the bonding service, polls skip it for this long (seconds),
# so a projector that does not answer there cannot slow down every poll.
BONDING_RETRY_INTERVAL = 600.0
# The app waits this long after closing what the projector shows before choosing a poster.
STOP_APP_SETTLE = 3.3
# Redrawing a poster (redraw_poster): the poster shown in between and for how long. The app shows its Blank theme for
# 300 ms (plus its HTTP round trips) and then the Weather poster again; Blank is a poster group of the HTTP API, not a
# theme SetPoster takes. So the integration shows the app's Clock 1: on one projector (firmware 3.1.15), the Weather
# poster drew every code 1-11 after Clock 1 and the Weather poster again, each SetPoster acknowledged after about
# 3.5 s. The photo posters may play music (Window did), and none was tried for this.
REDRAW_POSTER = Poster.DIGITAL_CLOCK_2
REDRAW_PAUSE = 0.5
# Upper bounds for pairing steps, so a stuck Bluetooth stack cannot hang the setup dialog.
STEP_TIMEOUT = 20.0
CONNECT_TIMEOUT = 60.0
PAIRING_TIMEOUT = 40.0
NOTIFY_RETRY_DELAY = 0.5
# Why focus is unknown in standby (GetFocus answers MAIN_BOARD_STARTING there, so it is not asked).
FOCUS_IN_STANDBY = "not asked in standby, where GetFocus answers MAIN_BOARD_STARTING"
# A whole request through the Bluetooth tunnel (the app allows 60 s): it holds the link, so no command runs meanwhile.
TUNNEL_TIMEOUT = 20.0
# Characteristics that must be present for pairing and control.
REQUIRED_CHARACTERISTICS = (CHAR_COMMAND, CHAR_BOND_CONTROL, CHAR_BONDING_NAME)

# Pushed into the reply queue when the link drops, so a pending command fails at once.
_DISCONNECTED = b""

# Called with each change notification from the projector, in the event loop.
type NotificationCallback = Callable[[Notification], None]


class LSPXError(Exception):
    """Base error for the client."""


class NotPairedError(LSPXError):
    """The projector rejected the link: this controller is not (or no longer) bonded."""


class ProjectorBusyError(LSPXError):
    """The projector's main board does not answer (standby, booting or stuck)."""


class ControllerNotFoundError(LSPXError):
    """No entry with this id in the projector's "Smartphones added" list."""


class OwnControllerError(LSPXError):
    """Removing or blocking this entry would cut this client off: it is the controller we connect as."""


class OwnControllerUnknownError(LSPXError):
    """The projector did not tell which entry is this client, so removing or blocking anything is unsafe."""


class RedrawStoppedError(LSPXError):
    """The projector went (or may be going) to standby during a redraw: the poster was not shown again, as that would
    switch it on. ``in_standby`` when it read standby; otherwise its power read was rejected, as while switching."""

    def __init__(self, message: str, *, in_standby: bool = False) -> None:
        super().__init__(message)
        self.in_standby = in_standby


class RedrawIncompleteError(LSPXError):
    """The poster in between could not be chosen; the poster redrawn shows again, but perhaps not drawn anew."""


async def bluez_state(client: BleakClient) -> dict[str, object] | None:
    """BlueZ's view of the device (paired, bonded, ...), for debug logs. None on other stacks."""
    try:
        backend = getattr(client, "_backend", None)
        path = getattr(backend, "_device_path", None)
        if not path:
            return None
        from bleak.backends.bluezdbus.manager import get_global_bluez_manager  # noqa: PLC0415 - Linux only

        manager = await get_global_bluez_manager()
        props = manager._properties.get(path, {}).get("org.bluez.Device1", {})
        return {key: props.get(key) for key in ("Connected", "ServicesResolved", "Paired", "Bonded", "Trusted")}
    except Exception:
        return None


def make_ble_device(address: str, name: str | None, details: Any = None) -> BLEDevice:
    """A BLEDevice built by hand, e.g. a placeholder for a projector not seen yet, on every supported bleak.

    bleak 0.22 (Home Assistant before 2025.8) also requires `rssi`; bleak 1.0 and later warn when given it.
    """
    extra: dict[str, Any] = {"rssi": -127} if "rssi" in inspect.signature(BLEDevice).parameters else {}
    return BLEDevice(address, name, details, **extra)


def _counting_attempts(
    client_class: type[BleakClient], failed: Callable[[float, Exception], None]
) -> type[BleakClient]:
    """``client_class``, telling ``failed`` of each connection attempt that fails (how long it took, and why).

    bleak-retry-connector tries several times within one connection, and through Home Assistant each attempt may go
    through another adapter or proxy; only the last attempt's error reaches the caller.
    """

    class AttemptCountingClient(client_class):  # type: ignore[misc, valid-type]
        async def connect(self, *args: Any, **kwargs: Any) -> Any:
            began = asyncio.get_running_loop().time()
            try:
                return await super().connect(*args, **kwargs)
            except Exception as err:
                failed(asyncio.get_running_loop().time() - began, err)
                raise

    return AttemptCountingClient


def main_board_starting(op: int, err: BaseException) -> bool:
    """Whether ``err``, raised by command ``op``, says the projector's main board is still starting up."""
    return op < MAIN_BOARD_OP_LIMIT and isinstance(err, CommandRejected) and err.code == ErrorCode.MAIN_BOARD_STARTING


def _drop_before_request(address: str, replies: asyncio.Queue[bytes]) -> None:
    """Empty a new bonding subscription's queue: nothing is asked yet, so a frame now is an old one sent again on
    subscribing, maybe for the same operation."""
    while not replies.empty():
        _LOGGER.debug("%s: dropping bonding frame %s from before the request", address, replies.get_nowait().hex())


def describe_error(err: BaseException) -> str:
    """Readable text for an exception whose message may be empty (e.g. TimeoutError)."""
    text = str(err).strip()
    return f"{type(err).__name__}: {text}" if text else type(err).__name__


def describe_op(op: int, ops: type[IntEnum] = Op) -> str:
    """A command's name and opcode for logs, e.g. ``GET_POWER (0x0801)``."""
    code = f"0x{op:04x}" if ops is Op else f"0x{op:02x}"
    try:
        return f"{ops(op).name} ({code})"
    except ValueError:
        return code


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


@dataclass
class LinkStats:
    """What the link did since setup, for diagnostics: counted as it happens, never asked of the projector.

    Holds no payloads or replies (they may carry Wi-Fi details or smartphone names). Error texts may hold Bluetooth
    addresses; diagnostics redact them.
    """

    connections: int = 0
    connection_failures: int = 0
    # Each connection may take several attempts, perhaps through another adapter or proxy each (Home Assistant picks
    # one per attempt): those that failed, in connections that succeeded or not. An attempt cut short by a timeout
    # around it (60 s, rare) is not counted here, only in the connection's failure.
    failed_attempts: int = 0
    last_connection: dict[str, Any] | None = None
    last_connection_error: dict[str, Any] | None = None
    last_failed_attempt: dict[str, Any] | None = None
    # Links that ended without the client dropping them (the projector, the Bluetooth stack or a proxy).
    links_lost: int = 0
    last_link_lost: dict[str, Any] | None = None
    commands: int = 0
    command_timeouts: int = 0
    # NAK replies by error code (e.g. MAIN_BOARD_STARTING), and failed bonding operations by result.
    commands_rejected: dict[str, int] = field(default_factory=dict)
    # NAK replies that were expected (the one main-board read of a poll in standby, which answers TIMEOUT once the
    # main board sleeps), by error code: not in commands_rejected, last_command_error or the slowest replies.
    expected_rejections: dict[str, int] = field(default_factory=dict)
    last_command_error: dict[str, Any] | None = None
    # The slowest answer (a NAK included), apart from the commands that answer only once done (source switch steps,
    # SetWeather), which have their own.
    slowest_reply: dict[str, Any] | None = None
    slowest_switch_reply: dict[str, Any] | None = None
    # Requests through the Bluetooth tunnel (several steps each, so not counted as commands), and how the last ended.
    tunnel_requests: int = 0
    last_tunnel_request: dict[str, Any] | None = None

    def tunnel_request_done(self, label: str, seconds: float, err: Exception | None) -> None:
        self.tunnel_requests += 1
        self.last_tunnel_request = {"at": _now(), "request": label, "seconds": round(seconds, 2)}
        if err is not None:
            self.last_tunnel_request["error"] = describe_error(err)

    def command_done(
        self, label: str, seconds: float, err: Exception | None, *, switch: bool = False, expected: bool = False
    ) -> None:
        self.commands += 1
        rejection = _rejection_key(err) if isinstance(err, (CommandRejected, BondCommandFailed)) else None
        if rejection is not None and expected:
            self.expected_rejections[rejection] = self.expected_rejections.get(rejection, 0) + 1
            return
        if err is None or rejection is not None:  # answered
            self._note_reply(label, seconds, err, switch=switch)
        if err is None:
            return
        if isinstance(err, TimeoutError):
            self.command_timeouts += 1
        elif rejection is not None:
            self.commands_rejected[rejection] = self.commands_rejected.get(rejection, 0) + 1
        self.last_command_error = {
            "at": _now(),
            "command": label,
            "seconds": round(seconds, 2),
            "error": describe_error(err),
        }

    def _note_reply(self, label: str, seconds: float, err: Exception | None, *, switch: bool) -> None:
        slowest = self.slowest_switch_reply if switch else self.slowest_reply
        if slowest is not None and seconds <= slowest["seconds"]:
            return
        reply = {"command": label, "seconds": round(seconds, 2), "at": _now()}
        if err is not None:
            reply["error"] = describe_error(err)
        if switch:
            self.slowest_switch_reply = reply
        else:
            self.slowest_reply = reply

    def attempt_failed(self, seconds: float, err: Exception) -> None:
        self.failed_attempts += 1
        self.last_failed_attempt = {"at": _now(), "seconds": round(seconds, 1), "error": describe_error(err)}

    def as_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


def _rejection_key(err: CommandRejected | BondCommandFailed) -> str:
    if isinstance(err, BondCommandFailed):
        return f"bonding result {err.result}"
    try:
        return ErrorCode(err.code).name
    except ValueError:
        return f"0x{err.code:02x}"


class LSPXClient:
    """Talks to one projector."""

    def __init__(
        self,
        ble_device: BLEDevice,
        *,
        idle_disconnect: bool = True,
        client_class: type[BleakClient] = BleakClientWithServiceCache,
    ) -> None:
        self._ble_device = ble_device
        self._idle_disconnect = idle_disconnect
        self._client_class = _counting_attempts(client_class, self._attempt_failed)
        self._failed_attempts = 0  # of the connection being made
        self._links_dropped_on_connect = 0  # tries whose link dropped as it was made, since the last pair() began
        # Of the latest connection made or tried (a poll's, a command's or a tunnel request's, whichever ran last):
        # whether no link came of it (not: a link that failed afterwards, as in service discovery), whether that was
        # for want of a free connection slot on any adapter or proxy that hears the projector, and how many of its
        # tries dropped as they were made.
        self.connect_failed = False
        self.connect_out_of_slots = False
        self.connect_drops = 0
        self._client: BleakClient | None = None
        self._lock = asyncio.Lock()
        self._replies: asyncio.Queue[bytes] = asyncio.Queue()
        self._idle_handle: asyncio.TimerHandle | None = None
        self._idle_task: asyncio.Task[None] | None = None
        self._idle_deadline = 0.0
        self._secure_attempted = False
        self._bonding_retry_at = 0.0
        self._notification_callback: NotificationCallback | None = None
        self._closed = False
        # The last reply, which may still arrive again until this loop time (see DUPLICATE_WINDOW).
        self._last_reply = b""
        self._copy_until = 0.0
        self.stats = LinkStats()
        # Notifications of the tunnel's control point, while a tunnel request runs.
        self._tunnel_replies: asyncio.Queue[bytes] | None = None
        self._tunnel_counter = tunnel.Counter()
        # When the current link was established (event loop time), for how long it stayed open.
        self._connected_at = 0.0

    # --- connection management ----------------------------------------------

    @property
    def address(self) -> str:
        return self._ble_device.address

    @property
    def is_connected(self) -> bool:
        return self._client is not None and self._client.is_connected

    def set_ble_device(self, ble_device: BLEDevice) -> None:
        """Update the device handle (Home Assistant may route through another adapter or proxy)."""
        self._ble_device = ble_device

    def _on_disconnect(self, client: BleakClient) -> None:
        if client is not self._client:
            return  # a connection we already replaced or dropped
        # The lock is held while connecting, pairing or sending a command.
        during = " while in use" if self._lock.locked() else ""
        seconds = self._link_seconds()
        _LOGGER.debug("%s: link lost after %.1f s%s", self.address, seconds, during)
        self.stats.links_lost += 1
        self.stats.last_link_lost = {"at": _now(), "after_seconds": round(seconds, 1), "while_in_use": bool(during)}
        self._client = None
        self._secure_attempted = False
        self._replies.put_nowait(_DISCONNECTED)
        if self._tunnel_replies is not None:
            self._tunnel_replies.put_nowait(_DISCONNECTED)

    def set_notification_callback(self, callback: NotificationCallback | None) -> None:
        """Have ``callback`` called with the projector's change notifications (NotifyOp), or stop with None.

        They arrive only while connected; the client never stays connected longer to wait for them.
        """
        self._notification_callback = callback

    def _on_notify(self, _sender: object, data: bytearray) -> None:
        frame = bytes(data)
        notification = decode_notification(frame)
        if notification is None:
            # A reply, or something else (such as a late reply) that _exchange ignores.
            self._replies.put_nowait(frame)
            return
        # Never a reply (see decode_notification), so it stays out of the reply queue.
        _LOGGER.debug("%s: notification %s (frame %s)", self.address, notification.describe(), frame.hex())
        if self._notification_callback is None:
            return
        try:
            self._notification_callback(notification)
        except Exception:
            _LOGGER.exception("%s: handling notification %s failed", self.address, frame.hex())

    async def _establish(self, *, use_services_cache: bool = True) -> BleakClient:
        return await establish_connection(
            self._client_class,
            self._ble_device,
            self._ble_device.name or self.address,
            disconnected_callback=self._on_disconnect,
            ble_device_callback=lambda: self._ble_device,
            use_services_cache=use_services_cache,
        )

    @staticmethod
    def _missing_characteristics(client: BleakClient) -> list[str]:
        services = client.services
        return [uuid for uuid in REQUIRED_CHARACTERISTICS if services.get_characteristic(uuid) is None]

    async def _connect(self) -> BleakClient:
        if self._closed:
            raise BleakError("connection closed")
        if self._client is not None and self._client.is_connected:
            return self._client
        _LOGGER.debug("%s: connecting", self.address)
        began = asyncio.get_running_loop().time()
        self._failed_attempts = 0
        self.connect_failed = self.connect_out_of_slots = False
        self.connect_drops = 0
        try:
            client = await self._connect_new()
        except Exception as err:
            seconds = asyncio.get_running_loop().time() - began
            error = describe_error(err)
            _LOGGER.debug("%s: connecting failed after %.1f s: %s", self.address, seconds, error)
            self.stats.connection_failures += 1
            self.stats.last_connection_error = {
                "at": _now(),
                "seconds": round(seconds, 1),
                "failed_attempts": self._failed_attempts,
                "error": error,
            }
            raise
        seconds = asyncio.get_running_loop().time() - began
        _LOGGER.debug("%s: connected in %.1f s", self.address, seconds)
        self.stats.connections += 1
        self.stats.last_connection = {
            "at": _now(),
            "seconds": round(seconds, 1),
            "failed_attempts": self._failed_attempts,
        }
        return client

    @property
    def connect_tries_failed(self) -> int:
        """How many tries of the latest connection made or tried failed."""
        return self._failed_attempts

    def _attempt_failed(self, seconds: float, err: Exception) -> None:
        """One attempt to connect failed; bleak-retry-connector may try again (through another adapter or proxy)."""
        _LOGGER.debug("%s: connection attempt failed after %.1f s: %s", self.address, seconds, describe_error(err))
        self._failed_attempts += 1
        if LINK_DROPPED_ON_CONNECT in str(err):
            self._links_dropped_on_connect += 1
            self.connect_drops += 1
        self.stats.attempt_failed(seconds, err)

    def _link_seconds(self) -> float:
        return asyncio.get_running_loop().time() - self._connected_at

    async def _connect_new(self) -> BleakClient:
        try:
            client = await self._establish()
        except BaseException as err:
            # No link; BaseException: one cut short by a timeout around it (CancelledError) too.
            self.connect_failed = True
            self.connect_out_of_slots = isinstance(err, BleakOutOfConnectionSlotsError)
            raise
        self._client = client
        self._connected_at = asyncio.get_running_loop().time()
        self._secure_attempted = False
        try:
            if missing := self._missing_characteristics(client):
                # An outdated or partial service list (seen with BlueZ after the device was
                # re-added): drop the cache and discover the services again.
                _LOGGER.debug("%s: characteristics %s missing, rediscovering services", self.address, missing)
                # Only BleakClientWithServiceCache has a cache to clear.
                clear_cache: Callable[[], Awaitable[object]] | None = getattr(client, "clear_cache", None)
                with contextlib.suppress(AttributeError, BleakError, TimeoutError):
                    if clear_cache is not None:
                        await clear_cache()
                await self._drop()
                client = await self._establish(use_services_cache=False)
                self._client = client
                self._connected_at = asyncio.get_running_loop().time()
                if missing := self._missing_characteristics(client):
                    raise BleakError(f"projector did not expose characteristics {', '.join(missing)}")
            self._drain_replies()  # frames of the link before are no use on this one
            await self._start_command_notifications(client)
            # The projector may send the last frame of the link before again now.
            self._copy_until = asyncio.get_running_loop().time() + DUPLICATE_WINDOW
        except (BleakError, TimeoutError, asyncio.CancelledError):
            # Cancelled (by a timeout around the command) too: a link without notifications would be taken for a
            # working one, and the next command on it would wait for a reply that cannot come.
            await self._drop()
            raise
        return client

    async def _start_command_notifications(self, client: BleakClient) -> None:
        await self._start_notify(client, CHAR_COMMAND, self._on_notify)

    async def _start_notify(
        self, client: BleakClient, char: str, callback: Callable[[BleakGATTCharacteristic, bytearray], None]
    ) -> None:
        # After a connection that reused cached services, BlueZ may not have exported the
        # characteristic objects yet ("Method StartNotify ... doesn't exist"); give it a moment.
        for attempt in range(NOTIFY_RETRIES):
            try:
                await client.start_notify(char, callback)
                return
            except BleakError as err:
                if not client.is_connected or attempt == NOTIFY_RETRIES - 1:
                    raise
                _LOGGER.debug("%s: enabling notifications failed (%s), retrying", self.address, err)
                await asyncio.sleep(NOTIFY_RETRY_DELAY * (attempt + 1))

    async def _drop(self) -> None:
        """Close the current connection. The caller must hold the lock."""
        client, self._client = self._client, None
        self._secure_attempted = False
        if client is not None:
            _LOGGER.debug("%s: disconnecting after %.1f s", self.address, self._link_seconds())
            with contextlib.suppress(BleakError, TimeoutError):
                await client.disconnect()

    async def _secure(self, client: BleakClient, *, force: bool = False) -> None:
        """Make sure the link is encrypted with the stored bond (once per connection).

        CoreBluetooth encrypts a bonded link when an encrypted attribute is accessed;
        BlueZ and ESPHome proxies also accept an explicit pair() for a bonded device.
        A failed attempt is not retried on every command: an ACCESS_DENIED reply from the
        projector triggers a forced retry instead.
        """
        if self._secure_attempted and not force:
            return
        self._secure_attempted = True
        try:
            await client.read_gatt_char(CHAR_SECURITY_PROBE)
            return
        except (BleakError, TimeoutError) as err:
            _LOGGER.debug("%s: security probe read failed: %s", self.address, err)
        with contextlib.suppress(NotImplementedError, BleakError, TimeoutError):
            await client.pair()
        try:
            await client.read_gatt_char(CHAR_SECURITY_PROBE)
        except (BleakError, TimeoutError) as err:
            _LOGGER.debug("%s: link still not encrypted: %s", self.address, err)

    def _schedule_idle_disconnect(self, delay: float) -> None:
        """Disconnect ``delay`` seconds from now, unless a later disconnect is already planned."""
        if not self._idle_disconnect or self._closed:
            return
        loop = asyncio.get_running_loop()
        deadline = loop.time() + delay
        if self._idle_handle is not None and self._idle_deadline >= deadline:
            return
        if self._idle_handle is not None:
            self._idle_handle.cancel()
        self._idle_deadline = deadline
        self._idle_handle = loop.call_at(deadline, self._on_idle)

    def _on_idle(self) -> None:
        self._idle_handle = None
        self._idle_task = asyncio.get_running_loop().create_task(self._idle_disconnect_task())

    async def _idle_disconnect_task(self) -> None:
        async with self._lock:
            # A command may have run (and planned a later disconnect) while we waited for the lock.
            if self._idle_handle is not None or asyncio.get_running_loop().time() < self._idle_deadline:
                return
            await self._drop()

    def linger_at_most(self, delay: float) -> None:
        """Disconnect ``delay`` seconds from now if a later disconnect is planned (to free the link while waiting)."""
        if self._idle_handle is None:
            return
        deadline = asyncio.get_running_loop().time() + delay
        if self._idle_deadline <= deadline:
            return
        self._idle_handle.cancel()
        self._idle_deadline = deadline
        self._idle_handle = asyncio.get_running_loop().call_at(deadline, self._on_idle)

    async def disconnect(self) -> None:
        if self._idle_handle is not None:
            self._idle_handle.cancel()
            self._idle_handle = None
        self._idle_deadline = 0.0
        async with self._lock:
            await self._drop()

    async def close(self) -> None:
        """Disconnect for good (when the entry unloads): a command still running fails instead of waiting.

        A source switch step may wait up to a minute for its reply; this ends the wait rather than sit it out.
        A connection attempt already under way is not cut short: the command fails once it is done.
        """
        self._closed = True
        if self._lock.locked():
            self._replies.put_nowait(_DISCONNECTED)
            if self._tunnel_replies is not None:
                self._tunnel_replies.put_nowait(_DISCONNECTED)
        await self.disconnect()

    # --- raw commands --------------------------------------------------------

    def _drop_stale(self, frame: bytes) -> None:
        if not frame:  # the disconnect marker of a link already gone
            return
        if frame == self._last_reply:
            self._copy_until = 0.0  # the copy has come: nothing more to wait for
            _LOGGER.debug("%s: dropping frame %s, a copy of the last reply", self.address, frame.hex())
        else:
            _LOGGER.debug("%s: dropping frame %s that arrived between commands", self.address, frame.hex())

    def _drain_replies(self) -> None:
        while not self._replies.empty():
            self._drop_stale(self._replies.get_nowait())

    async def _await_copy(self, op: int) -> None:
        """Before sending the last reply's opcode again, let a copy of that reply arrive and drop it.

        Only then: any other command tells its reply by the opcode. Ends as soon as the copy comes (where replies come
        twice), the window is over (where they do not) or the link drops.
        """
        if len(self._last_reply) < 3 or int.from_bytes(self._last_reply[1:3], "big") != op:
            return
        loop = asyncio.get_running_loop()
        while (remaining := self._copy_until - loop.time()) > 0:
            try:
                frame = await asyncio.wait_for(self._replies.get(), remaining)
            except TimeoutError:
                return
            self._drop_stale(frame)
            if frame == _DISCONNECTED:
                return

    async def _exchange(
        self,
        client: BleakClient,
        op: int,
        payload: bytes,
        reply_timeout: float | None = None,
        expected: Collection[int] = (),
    ) -> bytes:
        self._drain_replies()
        await self._await_copy(op)
        if self._closed:  # close() came after this command got the link; its marker was just dropped
            raise BleakError("connection closed")
        return await self._timed(
            describe_op(op),
            self._send_and_wait(client, op, payload, reply_timeout),
            switch=reply_timeout == SWITCH_REPLY_TIMEOUT,  # source switch steps and SetWeather
            expected=expected,
        )

    async def _timed[T](
        self, label: str, call: Awaitable[T], *, switch: bool = False, expected: Collection[int] = ()
    ) -> T:
        """Await one command's ``call``; log how it ended and how long it took, and count it.

        ``switch``: a command that answers only once done (see LinkStats); ``expected``: NAK error codes that are
        what this command is expected to answer, counted apart.
        """
        loop = asyncio.get_running_loop()
        began = loop.time()
        try:
            result = await call
        except asyncio.CancelledError:
            _LOGGER.debug("%s: %s cancelled after %.2f s", self.address, label, loop.time() - began)
            raise
        except Exception as err:
            seconds = loop.time() - began
            _LOGGER.debug("%s: %s failed after %.2f s: %s", self.address, label, seconds, describe_error(err))
            was_expected = isinstance(err, CommandRejected) and err.code in expected
            self.stats.command_done(label, seconds, err, switch=switch, expected=was_expected)
            raise
        seconds = loop.time() - began
        _LOGGER.debug("%s: %s answered in %.2f s", self.address, label, seconds)
        self.stats.command_done(label, seconds, None, switch=switch)
        return result

    async def _send_and_wait(self, client: BleakClient, op: int, payload: bytes, reply_timeout: float | None) -> bytes:
        await client.write_gatt_char(CHAR_COMMAND, encode_command(op, payload), response=True)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + (REPLY_TIMEOUT if reply_timeout is None else reply_timeout)
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise TimeoutError(f"no reply to command {op}")
            frame = await asyncio.wait_for(self._replies.get(), remaining)
            if frame == _DISCONNECTED:
                raise BleakError(f"disconnected while waiting for the reply to command {op}")
            try:
                data = check_reply(op, frame)
            except CommandRejected:
                self._expect_copy(frame)
                raise
            except ProtocolError as err:
                # Late reply to an earlier command or an unsolicited notification.
                _LOGGER.debug("%s: ignoring frame %s (%s)", self.address, frame.hex(), err)
                continue
            self._expect_copy(frame)
            return data

    def _expect_copy(self, frame: bytes) -> None:
        self._last_reply = frame
        self._copy_until = asyncio.get_running_loop().time() + DUPLICATE_WINDOW

    async def command(
        self,
        op: int,
        payload: bytes = b"",
        *,
        linger: float = COMMAND_LINGER,
        reply_timeout: float | None = None,  # REPLY_TIMEOUT by default
        expected: Collection[int] = (),  # NAK error codes counted apart in the link's diagnostics
    ) -> bytes:
        """Send one command and return the reply data."""
        async with self._lock:
            try:
                client = await self._connect()
                await self._secure(client)
                try:
                    return await self._exchange(client, op, payload, reply_timeout, expected)
                except CommandRejected as err:
                    if err.code != ErrorCode.ACCESS_DENIED:
                        raise
                    # The bond may exist but the link is not encrypted yet: secure once more.
                    await self._secure(client, force=True)
                    try:
                        return await self._exchange(client, op, payload, reply_timeout, expected)
                    except CommandRejected as err2:
                        if err2.code == ErrorCode.ACCESS_DENIED:
                            raise NotPairedError(
                                "the projector does not accept commands from this controller; pair again"
                            ) from err2
                        raise
            except CommandRejected as err:
                if err.code == ErrorCode.TIMEOUT:
                    raise ProjectorBusyError(str(err)) from err
                raise
            except NotPairedError:
                # Whether the host holds a bond (BlueZ only) tells a bond the projector forgot from a connection
                # through an adapter that never had one. The link is of no use; the next connection may go through
                # an adapter or proxy that holds the pairing.
                if _LOGGER.isEnabledFor(logging.DEBUG):
                    _LOGGER.debug("%s: rejected; host view: %s", self.address, await bluez_state(client))
                await self._drop()
                raise
            except (BleakError, TimeoutError):
                # Do not reuse a link in an unknown state.
                await self._drop()
                raise
            finally:
                self._schedule_idle_disconnect(linger)

    # --- pairing ----------------------------------------------------------------

    async def pair(self, controller_name: str = "Home Assistant", *, repairing: bool = False) -> None:
        """Register this controller with the projector.

        Each attempt opens the projector's bonding window, writes the controller name and
        then makes the Bluetooth host pair, on a fresh connection:

        1. by an explicit pair() call (the Android app's createBond(); works on BlueZ with
           the temporary pairing agent and on ESPHome proxies, unsupported on macOS);
        2. by reading a characteristic that requires encryption (how iOS and macOS pair);
        3. by reading again (the projector may need a moment after a failed attempt);
        4. only when re-pairing a projector that was set up before: after removing a host-side
           bond the projector may have forgotten, by reading again. (Through a connection, which
           on BlueZ drops the whole device, so it is not done for a first pairing; first BlueZ's
           bond over D-Bus, if links dropped as they were made.)

        When BlueZ holds a bond and the first attempt cannot connect because links dropped as
        they were made, BlueZ's bond is removed without a connection and paired again second,
        for a first pairing too (STALE_BLUEZ_BOND_ATTEMPT).

        The projector drops the link after a failed attempt, so attempts are spaced out.
        """
        async with just_works_agent(self.address):
            await self._pair_attempts(controller_name, repairing=repairing)

    async def _pair_attempts(self, controller_name: str, *, repairing: bool) -> None:
        attempts = list(PAIRING_ATTEMPTS + (REPAIRING_EXTRA_ATTEMPTS if repairing else ()))
        if held := await bluez_bonds(self.address):
            _LOGGER.debug("%s: BlueZ holds a bond (%s)", self.address, ", ".join(held))
        self._links_dropped_on_connect = 0
        failures: list[str] = []
        only_connect_failures = True
        last_error: BaseException | None = None
        index = 0
        while index < len(attempts):
            method, removal = attempts[index]
            index += 1
            label = f"{method}{f' after removing {removal} old pairing' if removal != KEEP_BOND else ''}"
            stage = "connecting"
            try:
                async with self._lock:
                    # Over D-Bus only once links dropped as they were made: a reauth may have begun with rejections
                    # through a proxy without the pairing, and BlueZ's bond may be good (the link held elsewhere).
                    if removal != KEEP_BOND and held and self._links_dropped_on_connect >= LINK_DROPS_BEFORE_REMOVAL:
                        stage = "removing the old pairing"
                        # Every adapter's: each is an entry of its own on the projector, and which one was deleted
                        # cannot be told (several local adapters are rare).
                        if await remove_bluez_bonds(self.address):
                            await asyncio.sleep(UNPAIR_SETTLE)
                        else:
                            _LOGGER.debug("%s: BlueZ's bond could not be removed", self.address)
                        held = []
                        # Still a connection failure if it fails now: the user is told to free the link.
                        stage = "connecting"
                    _LOGGER.debug("%s: [%s] connecting", self.address, label)
                    client = await asyncio.wait_for(self._connect(), CONNECT_TIMEOUT)
                    if removal == REMOVE_ANY_BOND:
                        stage = "removing the old pairing"
                        with contextlib.suppress(NotImplementedError, BleakError, TimeoutError):
                            await client.unpair()
                        await self._drop()
                        await asyncio.sleep(UNPAIR_SETTLE)
                        stage = "reconnecting"
                        client = await asyncio.wait_for(self._connect(), CONNECT_TIMEOUT)
                    stage = "opening the bonding window"
                    _LOGGER.debug("%s: [%s] opening the bonding window", self.address, label)
                    await asyncio.wait_for(self._open_bonding_window(client, controller_name), STEP_TIMEOUT)
                    stage = "pairing"
                    _LOGGER.debug("%s: [%s] bonding window open, pairing", self.address, label)
                    await asyncio.wait_for(self._trigger_pairing(client, method), PAIRING_TIMEOUT)
                    _LOGGER.debug("%s: [%s] pairing step done", self.address, label)
                stage = "checking that the projector accepts commands"
                await asyncio.wait_for(self._verify_authorised(), STEP_TIMEOUT)
                _LOGGER.debug("%s: paired using %s", self.address, label)
                return
            except (NotPairedError, BleakError, TimeoutError) as err:
                last_error = err
                if stage != "connecting":
                    only_connect_failures = False
                failures.append(f"{label} failed while {stage}: {describe_error(err)}")
                if (
                    index == 1
                    and held
                    and stage == "connecting"
                    and self._links_dropped_on_connect >= LINK_DROPS_BEFORE_REMOVAL
                ):
                    attempts.insert(1, STALE_BLUEZ_BOND_ATTEMPT)
                _LOGGER.debug("%s: pairing attempt %s failed while %s", self.address, label, stage, exc_info=True)
                async with self._lock:
                    if self._client is not None:
                        _LOGGER.debug(
                            "%s: host view after the attempt: %s", self.address, await bluez_state(self._client)
                        )
                    await self._drop()
                await asyncio.sleep(PAIRING_RETRY_DELAY)
        if only_connect_failures and last_error is not None:
            raise BleakError(f"connecting: {describe_error(last_error)}") from last_error
        raise LSPXError("; ".join(failures)) from last_error

    async def _open_bonding_window(self, client: BleakClient, controller_name: str) -> None:
        """Ask the projector to accept a new controller and tell it our name. Caller holds the lock."""
        bond_replies: asyncio.Queue[bytes] = asyncio.Queue()
        await client.start_notify(CHAR_BOND_CONTROL, lambda _s, d: bond_replies.put_nowait(bytes(d)))
        try:
            _drop_before_request(self.address, bond_replies)  # an earlier attempt's answer, say
            await client.write_gatt_char(CHAR_BOND_CONTROL, encode_bond_activation(), response=True)
            deadline = asyncio.get_running_loop().time() + 5
            while True:
                try:
                    reply = await asyncio.wait_for(bond_replies.get(), deadline - asyncio.get_running_loop().time())
                except TimeoutError as err:
                    raise LSPXError("projector did not confirm bonding mode") from err
                # An answer to another operation (one sent again on subscribing, say) does not confirm this one.
                if len(reply) < 2 or reply[1] == BOND_ACTIVATE_OPERATION:
                    break
                _LOGGER.debug(
                    "%s: ignoring bonding frame %s while opening the bonding window", self.address, reply.hex()
                )
            if not reply or reply[0] != BOND_RESULT_SUCCESS:
                raise LSPXError(f"projector refused bonding mode (reply {reply.hex()})")
            await client.write_gatt_char(CHAR_BONDING_NAME, controller_name.encode("utf-8")[:32], response=True)
        finally:
            with contextlib.suppress(BleakError, TimeoutError):
                await client.stop_notify(CHAR_BOND_CONTROL)

    async def _trigger_pairing(self, client: BleakClient, method: str) -> None:
        """Make the host pair with the projector. Caller holds the lock."""
        self._secure_attempted = True
        if method == PAIR_BY_CALL:
            try:
                await client.pair()
            except NotImplementedError as err:
                raise BleakError("explicit pairing is not supported by this Bluetooth stack") from err
            try:
                await client.read_gatt_char(CHAR_SECURITY_PROBE)
            except BleakError:
                if client.is_connected:
                    raise
                # The projector drops the link right after a new bond; the check that
                # follows reconnects and proves whether pairing took.
                _LOGGER.debug("%s: projector disconnected after pairing, reconnecting to check", self.address)
            return
        # Reading this characteristic needs an encrypted link and triggers pairing.
        await client.read_gatt_char(CHAR_SECURITY_PROBE)

    async def _verify_authorised(self) -> None:
        # ACCESS_DENIED raises NotPairedError; a busy main board still means we are authorised.
        with contextlib.suppress(ProjectorBusyError):
            await self.command(Op.GET_POWER)

    # --- bonding service: registered controllers and the restriction on adding them ---

    async def _bond_exchange(self, client: BleakClient, op: int, payload: bytes) -> bytes:
        """One ManageBondingControlPoint operation. Caller holds the lock."""
        return await self._timed(f"bonding {describe_op(op, BondOp)}", self._bond_send_and_wait(client, op, payload))

    async def _bond_send_and_wait(self, client: BleakClient, op: int, payload: bytes) -> bytes:
        replies: asyncio.Queue[bytes] = asyncio.Queue()
        await self._start_notify(client, CHAR_BOND_CONTROL, lambda _s, d: replies.put_nowait(bytes(d)))
        try:
            _drop_before_request(self.address, replies)
            await client.write_gatt_char(CHAR_BOND_CONTROL, encode_bond_op(op, payload), response=True)
            loop = asyncio.get_running_loop()
            deadline = loop.time() + REPLY_TIMEOUT
            while True:
                remaining = deadline - loop.time()
                if remaining <= 0:
                    raise TimeoutError(f"no reply to bonding operation {op}")
                frame = await asyncio.wait_for(replies.get(), remaining)
                try:
                    return check_bond_reply(op, frame)
                except ProtocolError as err:
                    _LOGGER.debug("%s: ignoring bonding frame %s (%s)", self.address, frame.hex(), err)
        finally:
            with contextlib.suppress(BleakError, TimeoutError):
                await client.stop_notify(CHAR_BOND_CONTROL)

    async def bond_command(self, op: int, payload: bytes = b"", *, linger: float = COMMAND_LINGER) -> bytes:
        """Run one bonding-control operation on a secured link and return the reply data."""
        async with self._lock:
            try:
                client = await self._connect()
                await self._secure(client)
                return await self._bond_exchange(client, op, payload)
            except (BleakError, TimeoutError):
                await self._drop()
                raise
            finally:
                self._schedule_idle_disconnect(linger)

    async def read_controllers(self, *, linger: float = COMMAND_LINGER) -> list[Controller]:
        """The projector's "Smartphones added" list."""
        async with self._lock:
            try:
                client = await self._connect()
                await self._secure(client)
                return decode_controllers(bytes(await client.read_gatt_char(CHAR_BONDED_LIST)))
            except (BleakError, TimeoutError):
                await self._drop()
                raise
            finally:
                self._schedule_idle_disconnect(linger)

    async def get_restrict_new_controllers(self, *, linger: float = COMMAND_LINGER) -> bool:
        """Whether "Restrict adding smartphones" is on (a new controller then needs a PIN)."""
        data = await self.bond_command(BondOp.GET_PIN_CODE_FLAG, linger=linger)
        if not data:
            raise ProtocolError("empty reply to the restriction flag")
        return data[0] != 0

    async def set_restrict_new_controllers(self, on: bool) -> bool:
        await self.bond_command(BondOp.SET_PIN_CODE_FLAG, payload_bool(on))
        return await self.get_restrict_new_controllers()

    async def get_my_controller_id(self) -> int:
        """The id of this client's own entry in "Smartphones added" (GetBondedCurConDevID)."""
        return decode_u16(await self.bond_command(BondOp.GET_MY_ID))

    async def manage_controller(self, op: BondOp, controller_id: int) -> list[Controller]:
        """Remove, allow or block one entry of "Smartphones added"; return the list afterwards.

        Like the app (which greys out its own entry), this never removes or blocks the controller
        it connects as. The list is read back afterwards; if that read fails, the returned list is
        the one read before with the change applied.
        """
        if op not in CONTROLLER_OPS:
            raise ValueError(f"not an operation on a controller: {op!r}")
        my_id: int | None = None
        if op in SELF_LOCKOUT_OPS:
            try:
                my_id = await self.get_my_controller_id()
            except (BondCommandFailed, ProtocolError) as err:
                raise OwnControllerUnknownError(f"the projector did not tell which entry is this one: {err}") from err
        controllers = await self.read_controllers()
        ids = {c.id for c in controllers}
        if my_id is not None and my_id not in ids:
            # A wrong id (say, misread) could be someone else's or ours: change nothing.
            raise OwnControllerUnknownError(f"the projector says this is controller {my_id}, which is not in the list")
        if controller_id not in ids:
            raise ControllerNotFoundError(f"no controller with id {controller_id}")
        if controller_id == my_id:
            raise OwnControllerError(f"controller {controller_id} is this one")
        await self.bond_command(op, payload_u16(controller_id))
        _LOGGER.debug("%s: bonding operation 0x%02x on controller %d done", self.address, op, controller_id)
        try:
            return await self.read_controllers()
        except (BleakError, TimeoutError) as err:
            _LOGGER.debug("%s: reading the controllers after the change failed: %s", self.address, err)
            return apply_controller_op(controllers, op, controller_id)

    # --- state ------------------------------------------------------------------

    async def _read[T](
        self, op: Op, decoder: Callable[[bytes], T], *, linger: float = COMMAND_LINGER, expected: Collection[int] = ()
    ) -> T:
        return decoder(await self.command(op, linger=linger, expected=expected))

    async def read_state(self, previous: ProjectorState | None = None, *, starting_up: bool = False) -> ProjectorState:
        """Read everything. Static ranges are reused from ``previous`` when available.

        A failed read leaves only its own field unknown (with the error in ``errors``), except the power read, which
        fails the whole poll: without it nothing else means much. While ``starting_up`` (the caller switched the
        projector on or restarted it, or saw it switched on, and the start-up is not over), a power read the projector
        still rejects after its retries keeps the power of ``previous`` instead, with the error in ``errors``: GetPower
        too was seen rejected for a moment then (see ``_read_power``).

        In standby, once a main-board read answers TIMEOUT (0xC0), the main board counts as asleep (one such answer is
        enough; none was seen from one awake): its other reads would each answer the same after about 2 s, so they are
        skipped in this poll and fail the same way. The next poll asks again. That TIMEOUT is expected, and counted
        apart in the link's diagnostics. GetFocus is not asked in standby: it answers MAIN_BOARD_STARTING there, in the
        first half hour as later (one projector, firmware 3.1.15), so focus is unknown in standby either way.
        """
        state = ProjectorState()
        try:
            state.power = await self._read_power()
        except (ProjectorBusyError, CommandRejected) as err:
            if not starting_up or previous is None or previous.power is None:
                raise
            _LOGGER.debug("%s: power read rejected while starting up, keeping the last one: %s", self.address, err)
            state.power = previous.power
            state.errors["power"] = str(err)
        reads = [(attr, op, decoder) for attr, (op, decoder) in STATE_READS.items() if attr != "power"]
        for attr, (op, decoder) in STATIC_READS.items():
            cached = getattr(previous, attr, None) if previous else None
            if cached is None:
                reads.append((attr, op, decoder))
            else:
                setattr(state, attr, cached)
        asleep: str | None = None  # why the main board's other reads are skipped in this poll
        in_standby = state.power is False
        for attr, op, decoder in reads:
            if asleep is not None and op < MAIN_BOARD_OP_LIMIT:
                state.errors[attr] = asleep
                continue
            if in_standby and op == Op.GET_FOCUS:
                state.errors[attr] = FOCUS_IN_STANDBY
                continue
            expected = (ErrorCode.TIMEOUT,) if in_standby and op < MAIN_BOARD_OP_LIMIT else ()
            try:
                setattr(state, attr, await self._read(op, decoder, linger=POLL_LINGER, expected=expected))
            except (ProjectorBusyError, CommandRejected, ProtocolError) as err:
                state.errors[attr] = str(err)
                state.main_board_starting |= main_board_starting(op, err)
                if in_standby and op < MAIN_BOARD_OP_LIMIT and isinstance(err, ProjectorBusyError):
                    state.main_board_asleep = True
                    asleep = f"not asked: the main board is asleep in standby ({err})"
                    _LOGGER.debug("%s: %s; skipping its other reads in this poll", self.address, asleep)
        await self._read_bonding_state(state, previous)
        return state

    async def _read_power(self) -> bool:
        # While switching between standby and on, the projector briefly answers UNKNOWN_COMMAND, TIMEOUT or
        # MAIN_BOARD_STARTING. Retry a few times before giving up. In two power-ons from long standby (one projector,
        # firmware 3.1.15) the poll right after got TIMEOUT to its first two tries (the second sent at +3.7 s, the
        # third at +7.4 s) and on to its third (+7.5 s); in another, MAIN_BOARD_STARTING at +6.3 s. None of these was
        # seen from GetPower in standby or once on, except while the internal link was stuck (every command then answers
        # TIMEOUT).
        for _ in range(TRANSITION_RETRIES - 1):
            try:
                return await self._read(Op.GET_POWER, decode_power, linger=POLL_LINGER)
            except (ProjectorBusyError, CommandRejected) as err:
                if isinstance(err, CommandRejected) and err.code not in POWER_TRANSITION_CODES:
                    raise
                await asyncio.sleep(TRANSITION_RETRY_DELAY)
        return await self._read(Op.GET_POWER, decode_power, linger=POLL_LINGER)

    async def _read_bonding_state(self, state: ProjectorState, previous: ProjectorState | None) -> None:
        """Read the restriction flag and the controller list into ``state``.

        The bonding service is separate from the projector controls: a failure here only makes
        these values unknown, and polls skip them for a while afterwards (keeping the last values).
        """
        bonding_reads = (
            ("restrict_new_controllers", lambda: self.get_restrict_new_controllers(linger=POLL_LINGER)),
            ("controllers", lambda: self.read_controllers(linger=POLL_LINGER)),
        )
        now = asyncio.get_running_loop().time()
        if now < self._bonding_retry_at:
            for attr, _read in bonding_reads:
                setattr(state, attr, getattr(previous, attr, None) if previous else None)
            return
        for attr, read in bonding_reads:
            try:
                setattr(state, attr, await read())
            except (BondCommandFailed, ProtocolError, BleakError, TimeoutError) as err:
                _LOGGER.debug("%s: reading %s failed: %s", self.address, attr, err)
                state.errors[attr] = str(err) or type(err).__name__
                self._bonding_retry_at = now + BONDING_RETRY_INTERVAL

    # --- setters ----------------------------------------------------------------
    # Each returns the value read back from the projector.

    async def _set_and_read[T](self, set_op: Op, payload: bytes, get_op: Op, decoder: Callable[[bytes], T]) -> T:
        await self.command(set_op, payload)
        return await self._read(get_op, decoder)

    async def set_power(self, on: bool) -> None:
        # Reading the power state right after switching is unreliable while the projector
        # goes to standby or boots, so callers should poll later.
        #
        # One switch right after another may be refused: with 0x10, seen once (firmware 3.1.15, off and on within
        # seconds; the moment is from memory, not a log). Perhaps it repeats the value asked for (0x10 is on), so any
        # code the app does not know counts, and those GetPower answers while switching. Sending it again is safe: it
        # sets a state.
        # TIMEOUT (ProjectorBusyError) comes and goes while switching too, but is also what a stuck projector answers.
        for attempt in range(1, POWER_COMMAND_TRIES):
            try:
                await self.command(Op.SET_POWER, payload_power(on))
                return
            except ProjectorBusyError as err:
                if attempt > POWER_COMMAND_BUSY_RETRIES:
                    raise
                _LOGGER.debug("%s: %s; sending it again", self.address, err)
            except CommandRejected as err:
                if err.code in ErrorCode._value2member_map_ and err.code not in POWER_TRANSITION_CODES:
                    raise
                _LOGGER.debug("%s: %s; sending it again", self.address, err)
            await asyncio.sleep(POWER_COMMAND_RETRY_DELAY)
        await self.command(Op.SET_POWER, payload_power(on))

    async def set_volume(self, value: int) -> int:
        return await self._set_and_read(Op.SET_VOLUME, payload_u8(value), Op.GET_VOLUME, decode_u8)

    async def set_xloud(self, on: bool) -> bool:
        return await self._set_and_read(Op.SET_XLOUD, payload_bool(on), Op.GET_XLOUD, decode_bool)

    async def set_auto_brightness(self, on: bool) -> bool:
        return await self._set_and_read(
            Op.SET_AUTO_BRIGHTNESS,
            payload_auto_brightness(on),
            Op.GET_AUTO_BRIGHTNESS,
            decode_auto_brightness,
        )

    async def set_brightness(self, value: int, *, disable_auto: bool = True) -> int:
        if disable_auto and await self._read(Op.GET_AUTO_BRIGHTNESS, decode_auto_brightness):
            await self.set_auto_brightness(False)
        return await self._set_and_read(Op.SET_BRIGHTNESS, payload_u8(value), Op.GET_BRIGHTNESS, decode_u8)

    async def set_focus_assist(self, on: bool) -> bool:
        return await self._set_and_read(Op.SET_FOCUS_ASSIST, payload_bool(on), Op.GET_FOCUS_ASSIST, decode_bool)

    async def set_focus(self, value: int, *, disable_auto: bool = True) -> int:
        if disable_auto and await self._read(Op.GET_FOCUS_ASSIST, decode_bool):
            await self.set_focus_assist(False)
        return await self._set_and_read(Op.SET_FOCUS, payload_focus(value), Op.GET_FOCUS, decode_focus)

    async def set_keystone(self, value: int) -> int:
        return await self._set_and_read(Op.SET_KEYSTONE, payload_keystone(value), Op.GET_KEYSTONE, decode_keystone)

    async def set_auto_direction(self, on: bool) -> bool:
        return await self._set_and_read(Op.SET_AUTO_DIRECTION, payload_bool(on), Op.GET_AUTO_DIRECTION, decode_bool)

    async def set_direction(self, value: int, *, disable_auto: bool = True) -> int:
        if disable_auto and await self._read(Op.GET_AUTO_DIRECTION, decode_bool):
            await self.set_auto_direction(False)
        return await self._set_and_read(Op.SET_DIRECTION, payload_u8(value), Op.GET_DIRECTION, decode_u8)

    async def set_picture_mode(self, mode: int) -> int:
        return await self._set_and_read(
            Op.SET_PICTURE_MODE, payload_u8(PictureMode(mode)), Op.GET_PICTURE_MODE, decode_u8
        )

    async def set_picture_rgb_channel(self, channel: int, value: int) -> tuple[int, int, int]:
        """Set one white balance channel (0 red, 1 green, 2 blue), keeping the other two."""
        rgb = list(await self._read(Op.GET_PICTURE_RGB, decode_rgb))
        rgb[channel] = int(value)
        return await self._set_and_read(Op.SET_PICTURE_RGB, bytes(rgb), Op.GET_PICTURE_RGB, decode_rgb)

    async def set_standby_after_inactivity(self, on: bool) -> tuple[int, int, int]:
        """The app's "Switch to Networked Standby after inactivity", keeping the other auto triggers."""
        flags = list(await self._read(Op.GET_AUTO_STANDBY, decode_auto_standby))
        if on:
            flags[AUTO_STANDBY_INACTIVITY] |= AutoStandby.OFF
        else:
            flags[AUTO_STANDBY_INACTIVITY] &= ~AutoStandby.OFF
        return await self._set_and_read(Op.SET_AUTO_STANDBY, bytes(flags), Op.GET_AUTO_STANDBY, decode_auto_standby)

    async def reset_custom_picture(self, mode: int) -> None:
        """Restore a custom picture mode's defaults (the app's Reset button)."""
        await self.command(Op.RESET_CUSTOM_PICTURE, payload_u8(PictureMode(mode)))

    async def reboot(self) -> str:
        """Restart the projector. Returns how the command ended ("acknowledged", "link dropped", "no reply").

        The app sends the opcode alone and, as the projector may restart before it answers, counts the
        link dropping before the reply as success (BleControl.writeSync); no reply in time counts too.
        Unlike command(), this tells a failure to connect, which fails, from a link lost once the
        command is out.
        """
        async with self._lock:
            try:
                client = await self._connect()
                await self._secure(client)
            except (BleakError, TimeoutError):
                await self._drop()
                raise
            try:
                try:
                    await self._exchange(client, Op.REBOOT, b"")
                except CommandRejected as err:
                    if err.code != ErrorCode.ACCESS_DENIED:
                        raise
                    await self._secure(client, force=True)
                    await self._exchange(client, Op.REBOOT, b"")
                outcome = "acknowledged"
            except CommandRejected as err:
                if err.code == ErrorCode.TIMEOUT:
                    raise ProjectorBusyError(str(err)) from err
                if err.code == ErrorCode.ACCESS_DENIED:
                    raise NotPairedError(
                        "the projector does not accept commands from this controller; pair again"
                    ) from err
                raise
            except TimeoutError:
                outcome = "no reply"
            except BleakError:
                if client.is_connected:
                    raise  # the projector refused the write and is still there
                outcome = "link dropped"
            finally:
                # The old link is of no use once the projector restarts; the next poll reconnects.
                await self._drop()
            _LOGGER.debug("%s: reboot sent, %s", self.address, outcome)
            return outcome

    async def set_picture_value(self, attr: str, value: int) -> int:
        ops = {
            "picture_brightness": (Op.SET_PICTURE_BRIGHTNESS, Op.GET_PICTURE_BRIGHTNESS),
            "picture_contrast": (Op.SET_PICTURE_CONTRAST, Op.GET_PICTURE_CONTRAST),
            "picture_saturation": (Op.SET_PICTURE_SATURATION, Op.GET_PICTURE_SATURATION),
            "picture_sharpness": (Op.SET_PICTURE_SHARPNESS, Op.GET_PICTURE_SHARPNESS),
        }
        set_op, get_op = ops[attr]
        return await self._set_and_read(set_op, payload_u8(value), get_op, decode_u8)

    # --- what the projector shows -------------------------------------------------
    # Both follow the app's Bluetooth-only path. The projector may answer each step only once it is
    # done (or once an earlier switch has settled), so every step waits as long as the app does.

    async def _switch_step(self, op: Op, payload: bytes = b"") -> bytes:
        return await self.command(op, payload, reply_timeout=SWITCH_REPLY_TIMEOUT)

    async def show_hdmi(self) -> None:
        """Switch to the wireless HDMI unit (the app's HDMI button)."""
        await self._switch_step(Op.SET_NET_TOPOLOGY, payload_u8(NetTopology.WIRELESS_HDMI))

    async def show_poster(self, theme: int, *, software_version: str | None = None) -> None:
        """Show a poster theme, leaving HDMI or any other source if needed."""
        topology = decode_u8(await self._switch_step(Op.GET_NET_TOPOLOGY))
        app_state = decode_u8(await self._switch_step(Op.GET_APP_STATE))
        if app_state != AppState.POSTER:
            await self._switch_step(Op.STOP_APP)
            await asyncio.sleep(STOP_APP_SETTLE)
        await self.set_poster(theme)
        if topology == NetTopology.WIRELESS_HDMI:
            # Give the Wi-Fi back to the home network, as the app does after leaving HDMI.
            await self._switch_step(Op.SET_NET_TOPOLOGY, payload_u8(home_topology(software_version)))

    async def set_poster(self, theme: int) -> None:
        """Choose a poster theme (SetPoster) while a poster shows; show_poster also leaves other sources."""
        await self._switch_step(Op.SET_POSTER, payload_u16(theme))

    async def redraw_poster(self, theme: int, *, via: int = REDRAW_POSTER, pause: float | None = None) -> None:
        """Show poster ``theme`` again, as it shows now: ``via`` for ``pause`` seconds (REDRAW_PAUSE), then ``theme``.

        The Weather poster draws a new SetWeather code only when it is shown. Once ``via`` may show (also when
        choosing it failed: it may have been chosen all the same), ``theme`` is chosen again, a second time if the
        first fails, so the projector is not left on ``via``; then the first error, if any, is raised. Not when the
        projector answers that it is off or switching power (RedrawStoppedError): choosing a poster in standby would
        switch it on. A redraw that chose ``theme`` again but failed to choose ``via`` raises RedrawIncompleteError:
        ``theme`` shows, but perhaps not drawn again. Check that ``theme`` shows first (shows_poster).
        """
        first_error: Exception | None = None
        try:
            await self.set_poster(via)
            await asyncio.sleep(REDRAW_PAUSE if pause is None else pause)
        except (LSPXError, CommandRejected, ProtocolError, BleakError, TimeoutError) as err:
            first_error = err
        try:
            on = decode_power(await self.command(Op.GET_POWER))
        except (ProjectorBusyError, CommandRejected) as err:
            raise RedrawStoppedError(f"power read rejected, perhaps switching to standby: {err}") from err
        except (LSPXError, ProtocolError, BleakError, TimeoutError):
            on = True  # a link that failed says nothing about the power: put the poster back if at all possible
        if not on:
            raise RedrawStoppedError("switched to standby", in_standby=True)
        try:
            await self.set_poster(theme)
        except (LSPXError, CommandRejected, ProtocolError, BleakError, TimeoutError) as err:
            _LOGGER.debug("%s: choosing poster %d again failed, once more: %s", self.address, theme, err)
            await self.set_poster(theme)
        if first_error is not None:
            raise RedrawIncompleteError(describe_error(first_error)) from first_error

    async def shows_poster(self, theme: int) -> bool:
        """Whether the projector is on and shows poster ``theme`` now, read from it (not from the last poll)."""
        if not decode_power(await self.command(Op.GET_POWER)):
            return False
        if decode_u8(await self.command(Op.GET_APP_STATE)) != AppState.POSTER:
            return False
        return decode_u16(await self.command(Op.GET_POSTER)) == theme

    async def set_weather(self, code: int) -> None:
        """Tell the projector the weather for its Weather poster (SetWeather, one of WEATHER_CODES).

        From the app's Bluetooth SDK, which the app itself never sends. A projector (firmware 3.1.15) acknowledged
        every code at once and stored it, but drew it only when the Weather poster was next shown (redraw_poster).
        It waits for a reply as long as a poster switch does, in case another projector answers only once it redraws.
        """
        await self.command(Op.SET_WEATHER, payload_u16(code), reply_timeout=SWITCH_REPLY_TIMEOUT)

    async def get_weather(self, *, linger: float = COMMAND_LINGER, expected: Collection[int] = ()) -> int:
        """The weather code the projector holds for its Weather poster (GetWeather)."""
        return await self._read(Op.GET_WEATHER, decode_u16, linger=linger, expected=expected)

    # --- the HTTP API through the Bluetooth tunnel ---------------------------------

    async def web_request(
        self,
        method: tunnel.Method,
        path: str,
        body: str | Callable[[], str] | None = None,
        *,
        linger: float = COMMAND_LINGER,
    ) -> tunnel.Response:
        """One HTTP request through the projector's Bluetooth tunnel (see tunnel.py); raises TunnelError.

        Like the app, it holds the link for the whole request, so no command runs in between, and subscribes to the
        tunnel's notifications for it alone. Any failure but a missing tunnel drops the link (its state is unknown).
        A callable ``body`` is called once the link is connected and secured, just before the request goes out.
        Counted apart from the commands in the link's diagnostics (``tunnel_requests``, ``last_tunnel_request``).
        """
        async with self._lock:
            loop = asyncio.get_running_loop()
            began = loop.time()
            label = f"{method.name} {path}"
            try:
                client = await self._connect()
                await self._secure(client)
                services = client.services
                if any(services.get_characteristic(char) is None for char in tunnel.CHARACTERISTICS):
                    raise tunnel.TunnelMissingError("the projector has no Bluetooth tunnel to its HTTP API")
                began = loop.time()
                text = body() if callable(body) else body
                response = await self._web_request(client, method, path, text)
            except tunnel.TunnelMissingError as err:
                self.stats.tunnel_request_done(label, loop.time() - began, err)
                raise
            except (BleakError, TimeoutError, tunnel.TunnelError) as err:
                self.stats.tunnel_request_done(label, loop.time() - began, err)
                await self._drop()
                raise
            finally:
                self._schedule_idle_disconnect(linger)
            self.stats.tunnel_request_done(label, loop.time() - began, None)
            return response

    async def _web_request(
        self, client: BleakClient, method: tunnel.Method, path: str, body: str | None
    ) -> tunnel.Response:
        replies: asyncio.Queue[bytes] = asyncio.Queue()
        self._tunnel_replies = replies
        try:
            await self._start_notify(client, tunnel.CHAR_CONTROL, lambda _s, d: replies.put_nowait(bytes(d)))
            link = _TunnelLink(self.address, client, replies)
            try:
                async with asyncio.timeout(TUNNEL_TIMEOUT) as timeout:
                    return await tunnel.request(link, method, path, body, counter=self._tunnel_counter)
            except TimeoutError as err:
                if not timeout.expired():
                    raise  # from bleak: the link
                raise tunnel.TunnelError(f"no result within {TUNNEL_TIMEOUT:.0f} s") from err
        finally:
            self._tunnel_replies = None
            with contextlib.suppress(BleakError, TimeoutError):
                await client.stop_notify(tunnel.CHAR_CONTROL)


class _TunnelLink:
    """The tunnel's GATT operations on one link (tunnel.Link), logged at debug level like the commands."""

    def __init__(self, address: str, client: BleakClient, replies: asyncio.Queue[bytes]) -> None:
        self._address = address
        self._client = client
        self._replies = replies

    async def write(self, char: str, data: bytes) -> None:
        _LOGGER.debug("%s: tunnel %s <- %s", self._address, _tunnel_char(char), data.hex())
        await self._client.write_gatt_char(char, data, response=True)

    async def read(self, char: str) -> bytes:
        data = bytes(await self._client.read_gatt_char(char))
        _LOGGER.debug("%s: tunnel %s -> %s", self._address, _tunnel_char(char), data.hex())
        return data

    async def notification(self) -> bytes:
        frame = await self._replies.get()
        if frame == _DISCONNECTED:
            raise BleakError("disconnected during a request through the tunnel")
        _LOGGER.debug("%s: tunnel notification %s", self._address, frame.hex())
        return frame


def _tunnel_char(char: str) -> str:
    return "control" if char == tunnel.CHAR_CONTROL else "param"


def home_topology(software_version: str | None) -> NetTopology:
    """The topology the app returns to from HDMI: HomePoster from firmware 3.0.0 on, Home before."""
    try:
        major = int((software_version or "").split(".")[0])
    except ValueError:
        return NetTopology.HOME
    return NetTopology.HOME_POSTER if major >= 3 else NetTopology.HOME
