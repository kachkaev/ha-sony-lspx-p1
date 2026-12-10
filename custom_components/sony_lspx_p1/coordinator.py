"""Data update coordinator for the Sony LSPX-P1."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections import deque
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any

from bleak.exc import BleakError
from homeassistant.components import bluetooth
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError, ServiceValidationError
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from . import tunnel
from .bluez_agent import bluez_bonds
from .client import (
    LINK_DROPS_BEFORE_REMOVAL,
    POLL_LINGER,
    REDRAW_POSTER,
    ControllerNotFoundError,
    LSPXClient,
    LSPXError,
    NotPairedError,
    OwnControllerError,
    OwnControllerUnknownError,
    ProjectorBusyError,
    RedrawIncompleteError,
    RedrawStoppedError,
    describe_error,
    main_board_starting,
)
from .const import DOMAIN, POWER_SETTLE_REFRESH_DELAYS, UPDATE_INTERVAL
from .link_status import LOW_BATTERY, LinkStatus, Observation, classify
from .protocol import (
    POSTER_NAMES,
    AppState,
    BondCommandFailed,
    BondOp,
    ChargeState,
    CommandRejected,
    Controller,
    ErrorCode,
    Notification,
    NotifyOp,
    Op,
    Poster,
    ProjectorState,
    ProtocolError,
    decode_hdmi_status,
    decode_u8,
)

if TYPE_CHECKING:
    from .clock import ClockSync
    from .weather import WeatherPoster
    from .web_settings import WebSettingsCoordinator

_LOGGER = logging.getLogger(__name__)

type LSPXConfigEntry = ConfigEntry[LSPXCoordinator]

# Switched on after a while in standby, the projector's main board starts up again: until it is up, every command it
# handles (the source, HDMI status, firmware versions, the Wi-Fi address) answers MAIN_BOARD_STARTING, while the
# system controller's (power, volume, picture...) work. On one projector (firmware 3.1.15) that lasted 34-48 s and
# 39-46 s after the power-on was acknowledged after half an hour in standby, 32-96 s after days; after six minutes
# there was none. What decides it is unknown, so every power-on counts as a start-up until the main board answers;
# after Restart (tried twice: the board back about 46-50 s after the acknowledgement, once then 13 s of app state 0)
# until it says what it shows.
# Commands it rejects wait for it, for this long at most since the start-up was noticed: 96 s with a margin. Waiting
# ends as soon as the board is up, so the margin costs nothing then.
STARTUP_TIMEOUT = 120.0
# Meanwhile one read the main board handles (GetAppState) is sent this often, on a link dropped soon after each, so
# the smartphone app and proxies still get their turn; once the board is up, a poll fills in what it reports.
STARTUP_PROBE_INTERVAL = 10.0
# Right after switching power the projector may also answer UNKNOWN_COMMAND for a moment, to any command. Those are
# retried every WARMUP_RETRY_DELAY for this long after the start-up began.
POWER_ON_WARMUP = 30.0
WARMUP_RETRY_DELAY = 1.0
# A source chosen in standby is applied once a poll sees the projector on and its main board up, if that happens
# this soon.
PENDING_SOURCE_TIMEOUT = STARTUP_TIMEOUT + 30.0
# A stuck internal link makes every poll time out until RESET is pressed. A few busy polls in a row
# (about five minutes) are not just a slow start-up, so a repair issue then explains the button and offers Restart.
STUCK_POLLS_BEFORE_ISSUE = 5
# The projector rejects a controller it does not know (ACCESS_DENIED twice, NotPairedError), and also one that reaches
# it through a Bluetooth adapter or proxy without the pairing: Home Assistant picks one for each connection attempt,
# and the next may go through the one that holds it. So pairing again is asked for (reauthentication, which stops the
# polls) only after this many rejected connections with no successful poll in between (other failed polls do not
# count, nor do commands).
REJECTIONS_BEFORE_REAUTH = 2
# A projector unreachable this long for a reason the user can do something about (another client connected, or
# connections refused while it is heard) gets a repair issue saying what may be going on (seconds). Not sooner: a
# phone's app in use for a few minutes is how the projector is meant to be used.
UNREACHABLE_ISSUE_AFTER = 20 * 60.0
# Polls in a row whose every try to connect dropped as it was made, while BlueZ holds a bond, before pairing again is
# asked for (reauthentication, which stops the polls until it is done): the projector then most likely forgot the bond
# (its entry deleted in Sony's app). Polls are a minute apart, and a good bond at the edge of range drops a try now
# and then, not every one, poll after poll.
STALE_BOND_POLLS_BEFORE_REAUTH = 3
# The statuses with such an issue (one per entry; its translation key follows the status). The first only for a
# projector last seen on its charger: one on battery may simply have been carried off or switched off.
UNREACHABLE_ISSUES = {
    LinkStatus.IN_USE_ELSEWHERE: "projector_in_use_elsewhere",
    LinkStatus.NOT_ACCEPTING: "projector_not_accepting",
}
# Change notifications that make a poll worthwhile (power, and what the projector shows); others are only logged.
REFRESH_NOTIFICATIONS = frozenset({NotifyOp.POWER, NotifyOp.NET_TOPOLOGY, NotifyOp.APP_STATE})
# The HDMI status follows a source being plugged in and out within a few seconds (one projector, firmware 3.1.15),
# so once a minute misses short changes and lags behind the rest. While HDMI shows, it alone is read again this long
# after each poll ends (the next poll comes a minute after), each time on a link dropped POLL_LINGER after the read,
# so the smartphone app and proxies keep most of each 20 s. Only while the HDMI status sensor is enabled (it listens
# with this context). A read that fails (the app holding the link, say) stops them until the next poll.
HDMI_STATUS_CONTEXT = "hdmi_status"
HDMI_STATUS_READ_DELAYS = (20.0, 40.0)

type Apply = Callable[[ProjectorState, Any], None]
type SourceCall = tuple[Callable[[], Awaitable[Any]], Apply]

# Polls kept for diagnostics: ten minutes at the usual interval.
RECENT_POLLS = 10

# No redraw left the poster in between up (see LSPXCoordinator._left_on_redraw_poster).
_NOTHING_LEFT = object()
# How long after a redraw failed, leaving Clock 1 up, a poll beginning then that finds Clock 1 puts the Weather
# poster back: the poll made at once after the failure and the regular one after it (UPDATE_INTERVAL after the first
# ends), with 30 s for the refresh debouncer and the first poll's own time. Later, Clock 1 is more likely chosen.
PUT_BACK_WINDOW = UPDATE_INTERVAL.total_seconds() + 30.0


def _show_weather_poster(state: ProjectorState, _result: Any) -> None:
    """What a redraw or putting back the Weather poster applies, also to a poll that read the poster in between."""
    state.app_state, state.poster = AppState.POSTER, Poster.WEATHER


COMMUNICATION_ERRORS = (LSPXError, CommandRejected, BondCommandFailed, ProtocolError, BleakError, TimeoutError)


class _Dropped(Exception):
    """A source choice not sent yet: replaced by a later one, or the projector went to standby."""


class _InStandby(_Dropped):
    """The projector went to standby before the source chosen was sent."""


@dataclass
class _StartUp:
    """The projector is on and its main board may still be starting up."""

    began: float  # event loop time
    deadline: float
    ended: asyncio.Event = field(default_factory=asyncio.Event)
    # A main-board command answered MAIN_BOARD_STARTING: not a start-up that was over at once (a warm one).
    confirmed: bool = False
    # Begun by Restart: the board is up only once it says what it shows (not app state 0).
    after_restart: bool = False
    # Ended because the projector went to standby.
    in_standby: bool = False
    probe: asyncio.Task[None] | None = None


class LSPXCoordinator(DataUpdateCoordinator[ProjectorState]):
    """Polls the projector and serialises commands."""

    config_entry: LSPXConfigEntry

    def __init__(self, hass: HomeAssistant, entry: LSPXConfigEntry, client: LSPXClient) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN} {entry.unique_id}",
            update_interval=UPDATE_INTERVAL,
            always_update=False,
        )
        self.client = client
        self._settle_unsubs: list[Callable[[], None]] = []
        self._pending_source: tuple[SourceCall, float] | None = None
        self._startup: _StartUp | None = None
        # UNKNOWN_COMMAND is retried until then (POWER_ON_WARMUP after a start-up began), whether or not it is over.
        self._warmup_until = 0.0
        # The last start-up ended without the main board answering: MAIN_BOARD_STARTING does not start another
        # until power goes off and on, Restart or the board answers, so a board that never comes up is not waited for
        # forever.
        self._startup_spent = False
        # When the last start-up ended because the main board answered (event loop time).
        self._board_up_at = float("-inf")
        # A source switch is several commands; a power change must not land between them. The media player's actions
        # may run at the same time (PARALLEL_UPDATES = 0, so a later source can replace one waiting for a start-up);
        # this also covers a source chosen in standby, which a poll applies once the projector is on.
        self._switching = asyncio.Lock()
        # A switch of ours holds _switching (_own_switch): the notifications meanwhile are its own, and it polls when
        # done (or applies what it switched to). Other holders (tunnel requests, the Weather checks, the put-back) are
        # not switches: a notification during them polls as at any other time.
        self._switch_of_ours = False
        # Notifications that called for a poll: a background task of several requests stops when this changes, so
        # that it does not keep the link from a projector going to standby (see web_settings).
        self.changes_notified = 0
        # The latest source chosen (see async_select_source).
        self._source_choice: object | None = None
        # Polls in a row that timed out with 0xC0. Other failures (out of range, connection errors) say
        # nothing about the link and leave it as is; only a successful poll resets it.
        self._busy_polls = 0
        # Connections in a row the projector rejected (see REJECTIONS_BEFORE_REAUTH).
        self._rejections = 0
        self._stuck_issue_id = f"projector_stuck_{entry.entry_id}"
        self._unreachable_issue_id = f"projector_unreachable_{entry.entry_id}"
        # The connection sensor's status (None until the first poll ends), since when, and the last poll's error.
        self.link_status: LinkStatus | None = None
        self.link_status_since: datetime | None = None
        # Since when (event loop time) the status has been one of UNREACHABLE_ISSUES, whichever: None while it is not.
        self._unreachable_since: float | None = None
        self.link_error: str | None = None
        self._stale_bond_polls = 0  # in a row (see STALE_BOND_POLLS_BEFORE_REAUTH)
        # Shutting down: a poll still in flight must not raise an issue or ask to pair again for a gone entry.
        self._closing = False
        # The last advertisement any adapter or proxy passed on (Home Assistant forgets a device that goes quiet):
        # MONOTONIC_TIME and dBm.
        self._last_heard: tuple[float, int] | None = None
        self._poll_began_heard_clock = 0.0  # MONOTONIC_TIME when the poll in flight began
        # When a poll last read the power (event loop time): the projector answered then. Commands that succeed
        # say less, as the bonding service answers apart from the projector controls.
        self.power_read_at: float | None = None
        # Keeps the Weather poster in sync with a weather entity, when one is chosen in the options.
        self.weather: WeatherPoster | None = None
        # Keeps the projector's clock in sync, through the Bluetooth tunnel.
        self.clock: ClockSync | None = None
        # Settings of the projector's HTTP API, through the Bluetooth tunnel too (experimental).
        self.web_settings: WebSettingsCoordinator | None = None
        # What the "Standby when HDMI has no signal" select recorded, for diagnostics (select.py).
        self.hdmi_standby: dict[str, Any] = {}
        # The last frame of each kind of notification since a poll last saw power or the source change, so that a
        # projector repeating itself cannot set off poll after poll.
        self._notified: dict[int, tuple[int, bytes]] = {}
        # A poll is about twenty commands, and one from an entity may run between any two of them. What such a
        # command changed is replayed onto the poll's result, which may hold the value read before it: a poll must
        # not undo a command that finished while it ran (power above all, which the card's source chips follow).
        # The log is kept only while polls are in flight. Known limit: a field the poll read after the command is
        # replaced by the command's read-back too, so a change made elsewhere in between shows at the next poll.
        self._polls_in_flight = 0
        self._applied: list[tuple[Apply, Any]] = []
        # How the last polls went, for diagnostics.
        self.recent_polls: deque[dict[str, Any]] = deque(maxlen=RECENT_POLLS)
        # Start-ups over whose last poll is still running (see _refresh_ending_startup).
        self._startups_ending = 0
        # The Weather poster is being redrawn (async_set_weather): a poll that read the poster shown in between shows
        # the Weather poster instead, so the source does not flicker.
        self._redrawing = False
        # A redraw that failed may have left the poster in between up: the source choice it failed under, to put the
        # Weather poster back while no other source is chosen (_restore_after_redraw).
        self._left_on_redraw_poster: object | None = _NOTHING_LEFT
        self._restoring: asyncio.Task[None] | None = None
        self._left_at = 0.0  # when (event loop time)
        # The HDMI status reads planned between polls (HDMI_STATUS_READ_DELAYS).
        self._hdmi_read_unsubs: list[Callable[[], None]] = []
        client.set_notification_callback(self._async_on_notification)

    async def _async_update_data(self) -> ProjectorState:
        self._cancel_hdmi_status_reads()  # planned again once this poll has read the state
        self._polls_in_flight += 1
        start = len(self._applied)
        began = asyncio.get_running_loop().time()
        try:
            state = await self._async_read_state()
            # On what the projector said, not on what a command made of it: one just switched on is starting up.
            # While its main board is, the source waits for the poll made once the board is up.
            board_starting = (
                (state.app_state is None and (state.main_board_starting or self._startup is not None))
                or self._shows_nothing_yet(state.app_state)
                or self._began_since(began)
            )
            if (pending := self._pending_source) is not None and state.power and not board_starting:
                await self._apply_pending_source(pending)
            # In the order they finished, the pending source included.
            for apply, result in self._applied[start:]:
                apply(state, result)
            if self._redrawing and state.power and state.app_state == AppState.POSTER and state.poster == REDRAW_POSTER:
                state.poster = Poster.WEATHER
        except Exception as err:
            self._record_poll(began, err)
            raise
        finally:
            self._polls_in_flight -= 1
            if not self._polls_in_flight:
                self._applied.clear()
        previous = self.data
        was_starting_up = self.shows_starting_up
        self._track_startup(state, previous, began)
        if self.shows_starting_up != was_starting_up:
            # Once this poll's state is stored: the base class writes the entities only if the state changed.
            self.hass.loop.call_soon(self.async_update_listeners)
        if previous is None or (state.power, state.app_state, state.net_topology) != (
            previous.power,
            previous.app_state,
            previous.net_topology,
        ):
            self._notified.clear()
        # Only starts a background task, if any; first, as it tells whether Clock 1 is the redraw's.
        left_by_redraw = self._restore_after_redraw(state, began)
        if self.clock is not None:
            self.clock.async_poll_done(state, left_by_redraw=left_by_redraw)  # likewise
        if self.web_settings is not None:
            self.web_settings.async_poll_done(state)  # likewise
        if self._watches_hdmi_status(state):
            self._cancel_hdmi_status_reads()  # those of a poll that overlapped this one
            self._hdmi_read_unsubs = [
                async_call_later(self.hass, delay, self._async_read_hdmi_status) for delay in HDMI_STATUS_READ_DELAYS
            ]
        self._record_poll(began, None)
        return state

    def _watches_hdmi_status(self, state: ProjectorState | None) -> bool:
        """Whether the HDMI status is read between polls: the sensor enabled, HDMI shown and the main board up."""
        return (
            state is not None
            and state.power is True
            and state.app_state == AppState.HDMI
            and self._startup is None
            and HDMI_STATUS_CONTEXT in self.async_contexts()
        )

    @callback
    def _cancel_hdmi_status_reads(self) -> None:
        for unsub in self._hdmi_read_unsubs:
            unsub()
        self._hdmi_read_unsubs = []

    async def _async_read_hdmi_status(self, _now: Any) -> None:
        """Read the HDMI status alone, between polls (HDMI_STATUS_READ_DELAYS), and show it if it changed.

        Skipped while a poll (which reads it too), a source switch or a power change is under way, and once the last
        poll failed or no longer sees HDMI. It is one command, so nothing lands in the middle of it; a switch or poll
        that begins meanwhile sends its first command after it, so it does not hold ``_switching``. What it read is
        dropped if a switch began meanwhile; a poll that did reads the status again and shows that. A failed read
        changes nothing shown (the status from before is at most as old as without these reads) and stops the others
        until the next poll: the app may be holding the link.
        """
        if not self.last_update_success or not self._watches_hdmi_status(self.data):
            return
        if self._polls_in_flight or self._switching.locked():
            return
        try:
            status = decode_hdmi_status(await self.client.command(Op.GET_HDMI_STATUS, linger=POLL_LINGER))
        except COMMUNICATION_ERRORS as err:
            _LOGGER.debug("%s: HDMI status not read between polls, until the next poll: %s", self.client.address, err)
            self._cancel_hdmi_status_reads()
            return
        state = self.data
        if self._switching.locked() or not self._watches_hdmi_status(state) or state.hdmi_status == status:
            return
        _LOGGER.debug("%s: HDMI status changed between polls: %s", self.client.address, status)
        state.hdmi_status = status
        state.errors.pop("hdmi_status", None)
        # Not async_set_updated_data: that would put the next poll off by a minute.
        self.async_update_listeners()

    def _record_poll(self, began: float, err: Exception | None) -> None:
        """Remember how long the poll took and how it ended, for diagnostics (Home Assistant logs it too)."""
        cause = err.__cause__ if isinstance(err, UpdateFailed) and isinstance(err.__cause__, Exception) else err
        self.recent_polls.append(
            {
                "at": dt_util.utcnow().isoformat(timespec="seconds"),
                "seconds": round(asyncio.get_running_loop().time() - began, 2),
                "result": "ok" if cause is None else describe_error(cause),
            }
        )

    def _note_heard(self) -> None:
        """Keep when the projector was last heard and how strongly, by an adapter or proxy that can connect (a passive
        one hearing it says nothing about whether Home Assistant could connect): Home Assistant forgets it soon after
        it goes quiet, maybe before a poll fails."""
        if (last := bluetooth.async_last_service_info(self.hass, self.client.address, connectable=True)) is not None:
            self._last_heard = (last.time, last.rssi)

    def _observe(self, **seen: bool) -> Observation:
        """What a failed poll saw, with when the projector was last heard and how strongly."""
        self._note_heard()
        battery = self.data.battery if self.data is not None else None
        return Observation(
            heard_ago=max(0.0, self._poll_began_heard_clock - self._last_heard[0]) if self._last_heard else None,
            last_signal=self._last_heard[1] if self._last_heard else None,
            battery_low=battery is not None
            and battery.level <= LOW_BATTERY
            and battery.charge_state == ChargeState.ON_BATTERY,
            **seen,
        )

    def _set_link_status(self, status: LinkStatus, error: BaseException | str | None = None) -> None:
        """Keep the connection sensor's status and error, and the repair issue that goes with a lasting status."""
        if self._closing:
            return
        now = asyncio.get_running_loop().time()
        text = describe_error(error) if isinstance(error, BaseException) else error
        if (status, text) != (self.link_status, self.link_error):
            if status != self.link_status:
                _LOGGER.debug("%s: connection status %s (%s)", self.client.address, status, text)
                self.link_status_since = dt_util.utcnow()
            self.link_status, self.link_error = status, text
            # Failed polls in a row notify no listeners: the sensor is told here (once this poll has ended).
            self.hass.loop.call_soon(self.async_update_listeners)
        issue = UNREACHABLE_ISSUES.get(status)
        battery = self.data.battery if self.data is not None else None
        if status == LinkStatus.IN_USE_ELSEWHERE and (
            battery is None or battery.charge_state == ChargeState.ON_BATTERY
        ):
            issue = None
        if issue is None:
            self._unreachable_since = None
            ir.async_delete_issue(self.hass, DOMAIN, self._unreachable_issue_id)
            return
        if self._unreachable_since is None:
            self._unreachable_since = now
        # Updated on every poll past the threshold, so its text follows the status at once.
        if now - self._unreachable_since >= UNREACHABLE_ISSUE_AFTER:
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                self._unreachable_issue_id,
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key=issue,
                translation_placeholders={"name": self.config_entry.title},
            )

    async def _async_read_state(self) -> ProjectorState:
        self._poll_began_heard_clock = bluetooth.MONOTONIC_TIME()
        self._note_heard()
        ble_device = bluetooth.async_ble_device_from_address(self.hass, self.client.address, connectable=True)
        if ble_device is None:
            self._stale_bond_polls = 0
            self._set_link_status(
                classify(self._observe(connect_failed=True)), "no adapter or proxy that can connect hears it lately"
            )
            raise UpdateFailed(translation_domain=DOMAIN, translation_key="device_not_found")
        self.client.set_ble_device(ble_device)
        try:
            # A start-up is bounded (STARTUP_TIMEOUT): a power read that keeps being rejected fails polls after it.
            state = await self.client.read_state(self.data, starting_up=self._startup is not None)
        except NotPairedError as err:
            self._stale_bond_polls = 0
            self._set_link_status(LinkStatus.NOT_PAIRED, err)
            if self._rejected() and not self._closing:
                raise ConfigEntryAuthFailed(translation_domain=DOMAIN, translation_key="not_paired") from err
            raise UpdateFailed(translation_domain=DOMAIN, translation_key="not_accepted") from err
        except ProjectorBusyError as err:
            self._stale_bond_polls = 0
            self._set_link_status(LinkStatus.NOT_RESPONDING, err)
            self._busy_polls += 1
            if self._busy_polls == STUCK_POLLS_BEFORE_ISSUE and not self._closing:
                ir.async_create_issue(
                    self.hass,
                    DOMAIN,
                    self._stuck_issue_id,
                    is_fixable=True,  # by trying Restart (repairs.py), with RESET as the fallback
                    severity=ir.IssueSeverity.WARNING,
                    translation_key="projector_stuck",
                    translation_placeholders={"name": self.config_entry.title},
                    data={"entry_id": self.config_entry.entry_id},
                )
            raise UpdateFailed(translation_domain=DOMAIN, translation_key="projector_busy") from err
        except COMMUNICATION_ERRORS as err:
            # Every try dropped as it was made, while BlueZ holds a bond: the projector forgot it (its entry deleted
            # in Sony's app), and pairing again removes it (client.STALE_BLUEZ_BOND_ATTEMPT). Which adapter or proxy
            # the tries went through is not checked: the text matched is BlueZ's (ESPHome proxies word theirs
            # differently), so they went through this host's adapter.
            # Read before awaiting: a command may connect meanwhile and reset them.
            client = self.client
            failed, out_of_slots, drops = client.connect_failed, client.connect_out_of_slots, client.connect_drops
            stale_bond = (
                failed
                and drops >= LINK_DROPS_BEFORE_REMOVAL
                and drops == client.connect_tries_failed
                and bool(await bluez_bonds(client.address))
            )
            self._stale_bond_polls = self._stale_bond_polls + 1 if stale_bond else 0
            # Needs pairing only once it is asked for: before, a good bond at the edge of range may be dropping.
            seen = self._observe(
                connect_failed=failed,
                out_of_slots=out_of_slots,
                stale_bond=self._stale_bond_polls >= STALE_BOND_POLLS_BEFORE_REAUTH,
            )
            self._set_link_status(classify(seen), err)
            if self._stale_bond_polls >= STALE_BOND_POLLS_BEFORE_REAUTH and not self._closing:
                self._stale_bond_polls = 0
                raise ConfigEntryAuthFailed(translation_domain=DOMAIN, translation_key="not_paired") from err
            raise UpdateFailed(
                translation_domain=DOMAIN,
                translation_key="communication_error",
                translation_placeholders={"error": str(err) or type(err).__name__},
            ) from err
        self._rejections = 0
        self._stale_bond_polls = 0
        self._set_link_status(LinkStatus.OK)
        # Not when the power read failed and the poll kept the last one (starting up): that is no sign of an answer.
        if "power" not in state.errors:
            self.power_read_at = asyncio.get_running_loop().time()
            if self._busy_polls:
                self._busy_polls = 0
                ir.async_delete_issue(self.hass, DOMAIN, self._stuck_issue_id)
        return state

    async def _apply_pending_source(self, pending: tuple[SourceCall, float]) -> None:
        """Switch to the source chosen in standby, from a poll, which replays the result onto what it read."""
        (func, apply), deadline = pending
        if asyncio.get_running_loop().time() > deadline:
            self._pending_source = None
            return
        try:
            async with self._switching:
                if self._pending_source is not pending:
                    return  # another source chosen or power switched off since, while waiting for the lock
                self._pending_source = None
                with self._own_switch():
                    result = await self._through_warmup(func)
        except COMMUNICATION_ERRORS as err:
            _LOGGER.warning("%s: switching the source after power-on failed: %s", self.client.address, err)
            return
        self._applied.append((apply, result))
        self._schedule_settle_refreshes()

    async def async_select_source(
        self, func: Callable[[], Awaitable[Any]], apply: Callable[[ProjectorState, Any], None]
    ) -> None:
        """Switch what the projector shows; from standby, switch it on first (as the app does).

        Only the latest choice is sent: one still waiting (for the main board to start up, or for a switch in
        progress) when another is made is dropped, and its call returns without error. One already sent finishes
        first.
        """
        choice = self._source_choice = object()
        if self.data is not None and self.data.power is False:
            deadline = asyncio.get_running_loop().time() + PENDING_SOURCE_TIMEOUT
            pending = self._pending_source = ((func, apply), deadline)
            try:
                # Not again if another action switched it on meanwhile (a choice or turn_on made at the same time).
                await self.async_set_power(True, unless_on=True)
            except BaseException:
                # Not to be switched to once the projector is on some other way. A power-on that timed out may
                # still switch it on; the user was told it failed, so the choice is dropped all the same.
                if self._pending_source is pending:
                    self._pending_source = None
                raise
            return
        # A start-up known to be a cold one: the main board would reject the switch, or, after Restart while it
        # answers app state 0, may take it and then go back to what it showed before. Sent once it is up, without
        # holding the lock meanwhile, so Restart and the background updates are not held up; dropped if the
        # projector goes to standby meanwhile. (One not known yet to be cold waits after a rejection, in
        # async_command, likewise without the lock.)
        self._pending_source = None  # the latest choice wins over one made in standby, which a poll may apply meanwhile
        while (startup := self._startup) is not None and startup.confirmed:
            self.client.linger_at_most(POLL_LINGER)
            await startup.ended.wait()
            if self._source_choice is not choice:
                _LOGGER.debug(
                    "%s: source choice dropped before it was sent: another source chosen since", self.client.address
                )
                return
            if startup.in_standby:
                self._warn_source_dropped_in_standby()
                return

        async def send() -> Any:
            # Before each attempt, holding the lock: also the one after waiting for the main board in async_command.
            if self._source_choice is not choice:
                raise _Dropped("another source chosen since")
            if self.data is not None and self.data.power is False:
                raise _InStandby  # sent now, the switch would switch it on
            with self._own_switch():
                return await func()

        try:
            await self.async_command(send, apply, lock=self._switching)
        except _InStandby:
            self._warn_source_dropped_in_standby()
            return
        except _Dropped as err:
            _LOGGER.debug("%s: source choice dropped before it was sent: %s", self.client.address, err)
            return
        self._schedule_settle_refreshes()

    def _warn_source_dropped_in_standby(self) -> None:
        """The latest source chosen, not sent yet when the projector went (or is being switched) to standby."""
        _LOGGER.warning("%s: switched to standby before it was sent: the source chosen is dropped", self.client.address)

    async def async_command(
        self,
        func: Callable[[], Awaitable[Any]],
        apply: Callable[[ProjectorState, Any], None] | None = None,
        *,
        before_apply: Callable[[], None] | None = None,
        lock: asyncio.Lock | None = None,
    ) -> None:
        """Run a client call from an entity and merge its read-back into the state.

        ``before_apply`` runs once the call succeeded, before the state is applied and the entities are written: for
        bookkeeping the entities show too, so that they are written once with both. With ``lock``, each attempt holds
        it, not the waits between them (see _through_warmup).
        """
        try:
            result = await self._through_warmup(func, lock=lock)
        except NotPairedError as err:
            if self._rejected():
                self.config_entry.async_start_reauth(self.hass)
                raise HomeAssistantError(translation_domain=DOMAIN, translation_key="not_paired") from err
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="not_accepted") from err
        except ProjectorBusyError as err:
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="projector_busy") from err
        except COMMUNICATION_ERRORS as err:
            starting = self._startup is not None or self._startup_spent
            if isinstance(err, CommandRejected) and err.code == ErrorCode.MAIN_BOARD_STARTING and starting:
                raise HomeAssistantError(translation_domain=DOMAIN, translation_key="starting_up") from err
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="communication_error",
                translation_placeholders={"error": str(err) or type(err).__name__},
            ) from err
        if before_apply is not None:
            before_apply()
        if apply is not None:
            self._apply(apply, result)

    def _apply(self, apply: Apply, result: Any) -> None:
        """Apply what a command changed, now and to the polls in flight (which may have read the state before it)."""
        if self._polls_in_flight:
            self._applied.append((apply, result))
        if self.data is not None:
            apply(self.data, result)
            self.async_set_updated_data(self.data)

    def _rejected(self) -> bool:
        """Count a connection the projector rejected; whether it is time to ask for pairing again.

        Only a successful poll starts the count again: a command that succeeds says less (see ``power_read_at``).
        """
        self._rejections += 1
        _LOGGER.debug(
            "%s: the projector rejected Home Assistant (%d of %d connections in a row before asking to pair again)",
            self.client.address,
            self._rejections,
            REJECTIONS_BEFORE_REAUTH,
        )
        return self._rejections >= REJECTIONS_BEFORE_REAUTH

    async def _through_warmup(self, func: Callable[[], Awaitable[Any]], *, lock: asyncio.Lock | None = None) -> Any:
        """Run ``func``, waiting for the projector while it is still starting up after being switched on.

        MAIN_BOARD_STARTING waits until the main board is up or the start-up times out, then tries once more;
        UNKNOWN_COMMAND and TIMEOUT soon after switching on (seen from the system controller too) are retried every
        second. With ``lock``, each attempt holds it but the waits between attempts do not.
        """
        loop = asyncio.get_running_loop()
        waited = False
        while True:
            try:
                async with lock if lock is not None else contextlib.nullcontext():
                    return await func()
            except (ProjectorBusyError, CommandRejected) as err:
                if isinstance(err, ProjectorBusyError) or err.code == ErrorCode.UNKNOWN_COMMAND:
                    if loop.time() + WARMUP_RETRY_DELAY > self._warmup_until:
                        raise
                    _LOGGER.debug("%s: still switching on, retrying: %s", self.client.address, err)
                    await asyncio.sleep(WARMUP_RETRY_DELAY)
                    continue
                if err.code != ErrorCode.MAIN_BOARD_STARTING or waited:
                    raise
                waited = True
                startup = self._startup
                if startup is None and loop.time() < self._board_up_at + STARTUP_PROBE_INTERVAL:
                    # The board answered just now, after this command was rejected: once more, with no new start-up.
                    continue
                if startup is None and self._may_start_up():
                    startup = self._begin_startup()
                if startup is None:
                    raise
                startup.confirmed = True
                _LOGGER.debug("%s: waiting for the main board to start up: %s", self.client.address, err)
                self.client.linger_at_most(POLL_LINGER)  # the probe reconnects; nothing needs the link till then
                await startup.ended.wait()

    def _may_start_up(self) -> bool:
        """Whether MAIN_BOARD_STARTING with no start-up under way starts one (switched on some other way).

        Not in standby (where it is no sign of a start-up), and not again after one timed out.
        """
        return not self._startup_spent and (self.data is None or self.data.power is not False)

    @property
    def starting_up(self) -> bool:
        """Whether the projector is on and its main board has not shown what it shows since it was switched on."""
        return self._startup is not None

    @property
    def shows_starting_up(self) -> bool:
        """What the media player says: starting up, or the poll made as the start-up ended still running.

        So that it says the start-up is over only with what that poll read.
        """
        return self.starting_up or self._startups_ending > 0

    def _shows_nothing_yet(self, app_state: int | None) -> bool:
        """Whether ``app_state`` is the main board's answer while it still starts up after Restart.

        After Restart (one projector, tried twice) it once answered app state and topology 0 for about 13 s before
        what it showed before came back (the other time not). Only after Restart: no power-on was seen to do that, and
        app state 0 is also what the projector reports after StopApp, so a power-on does not wait for something else.
        """
        startup = self._startup
        return app_state == AppState.UNKNOWN and startup is not None and startup.after_restart

    @callback
    def _begin_startup(self, *, confirmed: bool = True, notify: bool = True) -> _StartUp:
        if (startup := self._startup) is not None:
            startup.confirmed |= confirmed
            return startup
        now = asyncio.get_running_loop().time()
        startup = self._startup = _StartUp(began=now, deadline=now + STARTUP_TIMEOUT, confirmed=confirmed)
        self._warmup_until = now + POWER_ON_WARMUP
        _LOGGER.debug("%s: start-up: waiting up to %.0f s for the main board", self.client.address, STARTUP_TIMEOUT)
        startup.probe = self.config_entry.async_create_background_task(
            self.hass, self._probe_main_board(startup), f"{DOMAIN} wait for the main board"
        )
        if notify:
            self.async_update_listeners()  # the media player's starting_up
        return startup

    @callback
    def _end_startup(self, *, notify: bool = True) -> None:
        startup, self._startup = self._startup, None
        if startup is None:
            return
        startup.ended.set()
        if startup.probe is not None and startup.probe is not asyncio.current_task():
            startup.probe.cancel()
        if notify:
            self.async_update_listeners()  # the media player's starting_up

    def _began_since(self, poll_began: float) -> bool:
        """Whether the start-up under way began after a poll that began then (its reads may be from before it)."""
        startup = self._startup
        return startup is not None and startup.began > poll_began

    @callback
    def _track_startup(self, state: ProjectorState, previous: ProjectorState | None, poll_began: float) -> None:
        """Follow the start-up from a poll: its end, or one after the projector was switched on some other way."""
        if state.power and self._began_since(poll_began):
            return  # switched on or restarted while this poll ran: what it read may be from before
        # In standby, or the main board shows what it shows.
        if not state.power or (state.app_state is not None and not self._shows_nothing_yet(state.app_state)):
            if self._startup is not None and not state.power:
                self._startup.in_standby = True
                # Switched off some other way (its button, the app, a timer): not for when it is on again.
                if self._pending_source is not None:
                    self._pending_source = None
                    self._warn_source_dropped_in_standby()
            if self._startup is not None:
                _LOGGER.debug("%s: start-up over (%s)", self.client.address, "main board up" if state.power else "off")
                if state.power:
                    self._board_up_at = asyncio.get_running_loop().time()
            self._startup_spent = False
            self._end_startup(notify=False)
        elif previous is not None and previous.power is False:  # switched on by its button, the app or a timer
            self._startup_spent = False
            self._begin_startup(confirmed=state.main_board_starting, notify=False)
        elif (
            state.main_board_starting
            and self._board_up_at < poll_began  # not read before the board came up while this poll ran
            and (self._startup is not None or self._may_start_up())
        ):
            self._begin_startup(notify=False)  # or mark the one under way as a cold start

    async def _probe_main_board(self, startup: _StartUp) -> None:
        """Ask the main board now and then until it shows what it shows, then poll; end the start-up at its deadline.

        At the deadline a board that answers, if only with app state 0 after Restart, counts as up; one that does
        not answer at all as not starting, and a poll then shows how the projector is.
        """
        loop = asyncio.get_running_loop()
        while True:
            await asyncio.sleep(max(0.0, min(STARTUP_PROBE_INTERVAL, startup.deadline - loop.time())))
            began = startup.began
            try:
                app_state = decode_u8(await self.client.command(Op.GET_APP_STATE, linger=POLL_LINGER))
            except COMMUNICATION_ERRORS as err:
                _LOGGER.debug("%s: main board not up yet: %s", self.client.address, err)
                startup.confirmed |= main_board_starting(Op.GET_APP_STATE, err)
                if loop.time() < startup.deadline:
                    continue
                dropped = " (dropping the source chosen in standby)" if self._pending_source else ""
                self._pending_source = None
                _LOGGER.warning(
                    "%s: the projector did not finish starting up within %.0f s%s",
                    self.client.address,
                    STARTUP_TIMEOUT,
                    dropped,
                )
                self._startup_spent = True
                self._end_startup(notify=False)
                await self._refresh_ending_startup()  # settle polls may have been skipped meanwhile
                return
            if startup.began != began:
                continue  # restarted while this was asked: the answer may be from before
            if self._shows_nothing_yet(app_state) and loop.time() < startup.deadline:
                _LOGGER.debug("%s: main board answers, showing nothing yet", self.client.address)
                continue
            elapsed = loop.time() - startup.began
            _LOGGER.debug("%s: main board up %.0f s into the start-up, polling", self.client.address, elapsed)
            self._startup_spent = False
            self._board_up_at = loop.time()
            self._end_startup(notify=False)
            # Now, not after the debouncer's cooldown from the settle polls; it switches to a source chosen meanwhile.
            await self._refresh_ending_startup()
            return

    async def _refresh_ending_startup(self) -> None:
        """Poll as a start-up ends; only then write the entities with starting_up off.

        Not before, with the state from before: an automation waiting for starting_up to turn off would read the
        source shown before the one it chose in standby, which the poll switches to (up to a minute). Commands that
        finish while it runs (say, ones woken by the end of the start-up) still say it is starting up. Known limit: a
        source chosen while the projector was on and starting up is switched to outside the poll, and may show only
        after starting_up has turned off.
        """
        self._startups_ending += 1
        try:
            await self.async_refresh()
        finally:
            self._startups_ending -= 1
        # Also when the poll failed (the entities unavailable) or was skipped for a shutdown.
        self.async_update_listeners()

    async def async_set_power(
        self, on: bool, *, unless_on: bool = False, only_if: Callable[[], bool] | None = None
    ) -> bool:
        """Switch on or to standby; False if skipped (``unless_on``, or ``only_if`` false once it is this one's turn).

        Both are checked after a source switch or other holder of _switching is done, with what it left.
        """

        def apply(state: ProjectorState, _result: Any) -> None:
            state.power = on

        def follow_startup() -> None:
            # Before the power is applied, so that the media player is written once, with its starting_up.
            self._startup_spent = False
            if on:
                self._begin_startup(confirmed=False, notify=False)
            else:
                if self._startup is not None:
                    self._startup.in_standby = True
                self._end_startup(notify=False)
                self._warmup_until = 0.0

        if not on and self._pending_source is not None:
            self._pending_source = None  # chosen in standby, waiting for the main board
            self._warn_source_dropped_in_standby()
        async with self._switching:
            on_already = unless_on and self.data is not None and self.data.power  # switched on while this waited
            unwanted = not on_already and only_if is not None and not only_if()
            if not (on_already or unwanted):
                with self._own_switch():
                    await self.async_command(lambda: self.client.set_power(on), apply, before_apply=follow_startup)
        if not unwanted:
            # Also when on already: switched on another way (seen by a poll), nothing may have scheduled them.
            self._schedule_settle_refreshes()
        return not (on_already or unwanted)

    @property
    def weather_poster_shown(self) -> bool:
        """Whether the last poll reached the projector and it is on, showing the Weather poster."""
        data = self.data
        return bool(
            self.last_update_success
            and data is not None
            and data.power
            and data.app_state == AppState.POSTER
            and data.poster == Poster.WEATHER
        )

    async def async_set_weather(self, code: int, *, redraw: bool = False, unless_held: bool = False) -> bool:
        """Send the Weather poster's code while it is shown; False if it is not. Raises HomeAssistantError.

        Only then: what SetWeather does while HDMI or another poster shows is unknown (it might switch to the
        Weather poster). The projector draws the code only when the poster is next shown, so with ``redraw`` the
        poster is shown again (client.redraw_poster) while the source switches wait, once a fresh read shows it is
        still on, showing the Weather poster (the last poll may be a minute old); the source still shows the
        Weather poster meanwhile, also in a poll that read the poster shown in between. With ``unless_held``, nothing
        is sent if the projector holds the code already (GetWeather). For background updates: it waits for a source
        switch or power change in progress and for the start-up after switching on. A projector that does not know
        the command answers like one still starting up, so the waits between attempts do not hold up power changes
        and source switches.
        """
        sent = redrawn = False

        async def attempt() -> None:
            nonlocal sent, redrawn
            if not self.weather_poster_shown:
                return
            if unless_held and await self.client.get_weather() == code:
                sent = True
                return
            if redraw and not await self.client.shows_poster(Poster.WEATHER):
                # The last poll is out of date (its power button, the app): a redraw would switch the projector
                # on, or away from what it shows now.
                self._refresh_soon("the Weather poster no longer shows")
                return
            await self.client.set_weather(code)
            if redraw:
                await self._redraw_weather_poster()
                redrawn = True
            sent = True

        await self.async_command(attempt, lock=self._switching)
        if redrawn:
            self._apply(_show_weather_poster, None)
        return sent

    @contextlib.contextmanager
    def _own_switch(self) -> Iterator[None]:
        """Mark a switch of ours while it holds ``_switching``: notifications meanwhile are its own (see
        _async_on_notification)."""
        outer, self._switch_of_ours = self._switch_of_ours, True
        try:
            yield
        finally:
            self._switch_of_ours = outer

    def _refresh_soon(self, why: str) -> None:
        _LOGGER.debug("%s: polling again: %s", self.client.address, why)
        self.config_entry.async_create_background_task(
            self.hass, self.async_request_refresh(), f"{DOMAIN} refresh: {why}"
        )

    async def _redraw_weather_poster(self) -> None:
        self._redrawing = True
        try:
            # A switch of ours: what it switches to is applied when done, and a failure polls.
            with self._own_switch():
                await self.client.redraw_poster(Poster.WEATHER)
        except RedrawIncompleteError as err:
            _LOGGER.warning(
                "%s: redrawing the Weather poster failed; it may still show the picture from before: %s",
                self.client.address,
                describe_error(err),
            )
            # The Weather poster was chosen again: so a poll that read the poster in between shows it too.
            self._apply(_show_weather_poster, None)
            self._refresh_soon("a redraw failed")
            raise
        except COMMUNICATION_ERRORS as err:
            # What it shows is not known now; the next poll tells, and the entities show it. If that is the poster in
            # between, the Weather poster is put back (_restore_after_redraw).
            if isinstance(err, RedrawStoppedError) and err.in_standby:
                # Not put back when switched on again, maybe much later: by then the clock may be what is wanted.
                _LOGGER.info(
                    "%s: switched to standby while the Weather poster was redrawn; it shows %s when switched on",
                    self.client.address,
                    POSTER_NAMES[REDRAW_POSTER],
                )
            else:
                self._left_on_redraw_poster = self._source_choice
                self._left_at = asyncio.get_running_loop().time()
                _LOGGER.warning(
                    "%s: redrawing the Weather poster failed; it may show %s instead until it can be put back: %s",
                    self.client.address,
                    POSTER_NAMES[REDRAW_POSTER],
                    describe_error(err),
                )
            self._refresh_soon("a redraw failed")
            raise
        finally:
            self._redrawing = False

    @callback
    def _restore_after_redraw(self, state: ProjectorState, poll_began: float) -> bool:
        """After a poll: put back the Weather poster if a redraw that failed left the poster in between up.

        The poster in between is Clock 1, which people also choose themselves (in the app, which Home Assistant
        cannot tell apart), so only for PUT_BACK_WINDOW after the failure, while no source was chosen in Home
        Assistant since and every poll since that read what shows read the poster in between. A poll that began
        before the redraw failed may have read the poster from before it, and one that could not read the poster
        says nothing: neither ends the wait. Returns whether this poll's Clock 1 is the one the redraw left (so it
        is not a clock poster appearing, for the clock sync).
        """
        if self._left_on_redraw_poster is _NOTHING_LEFT:
            return False
        left_up = bool(state.power) and (state.app_state, state.poster) == (AppState.POSTER, REDRAW_POSTER)
        if self._left_on_redraw_poster is not self._source_choice:
            self._left_on_redraw_poster = _NOTHING_LEFT
            # A poll that read it while the source chosen is still being switched to: not appearing either.
            return left_up and self._switching.locked()
        if poll_began > self._left_at + PUT_BACK_WINDOW or (poll_began >= self._left_at and state.power is False):
            # Too late to put back, but every poll since read the same Clock 1: still not a clock poster appearing.
            # Or switched to standby since: as after a standby during the redraw, nothing is put back, and switching
            # on onto Clock 1 is a clock poster appearing (left_up is False in standby).
            self._left_on_redraw_poster = _NOTHING_LEFT
            return left_up
        if poll_began < self._left_at or not state.power or state.app_state is None or state.poster is None:
            return left_up
        if not left_up:
            self._left_on_redraw_poster = _NOTHING_LEFT
            return False
        if self._restoring is None or self._restoring.done():
            self._restoring = self.config_entry.async_create_background_task(
                self.hass, self._async_put_back_weather_poster(), f"{DOMAIN} put back the Weather poster"
            )
        return True

    async def _async_put_back_weather_poster(self) -> None:
        token = self._left_on_redraw_poster
        put = False

        async def put_back() -> None:
            nonlocal put
            # Not if chosen since, nor if it no longer shows the poster in between (switched off again, say):
            # the next poll decides.
            if self._source_choice is token and await self.client.shows_poster(REDRAW_POSTER):
                await self.client.set_poster(Poster.WEATHER)
                put = True

        try:
            await self.async_command(put_back, lock=self._switching)
        except HomeAssistantError as err:
            _LOGGER.debug("%s: putting back the Weather poster failed: %s", self.client.address, err)
            return  # tried again after the next poll that shows the poster in between
        if put:
            _LOGGER.debug("%s: Weather poster put back after a failed redraw", self.client.address)
            self._left_on_redraw_poster = _NOTHING_LEFT
            self._apply(_show_weather_poster, None)

    async def async_web_request(
        self, method: tunnel.Method, path: str, body: Callable[[], str] | None = None
    ) -> tunnel.Response:
        """One HTTP request through the Bluetooth tunnel, for background use. Raises TunnelError or
        COMMUNICATION_ERRORS.

        Like async_set_weather: waits for a source switch or power change in progress and for the start-up
        after switching on (as the link or its securing tells; a refusal by the tunnel itself is raised as it is);
        disconnects soon after, as after a poll. ``body`` is called once the link is
        ours, connected and secured, before each attempt (so a time in it is not aged by the wait).
        """

        async def send() -> tunnel.Response:
            return await self.client.web_request(method, path, body, linger=POLL_LINGER)

        response: tunnel.Response = await self._through_warmup(send, lock=self._switching)
        return response

    async def async_reboot(self) -> None:
        """Restart the projector: its main board starts up again, as after a cold power-on (tried twice).

        Counted as a cold start-up from the start (confirmed), so a source chosen meanwhile waits even if nothing
        sees MAIN_BOARD_STARTING before the board answers app state 0. The settle polls still run (they show the
        source going unknown at once), and the probe polls once the board is up (within 10 s, also if Restart did
        not restart it), or when it gives up.
        """
        async with self._switching:
            with self._own_switch():
                await self.async_command(self.client.reboot)
        # A start-up that timed out (perhaps why it was restarted) does not keep this one from being waited for.
        self._startup_spent = False
        if self.data is None or self.data.power is not False:
            startup = self._begin_startup()
            startup.after_restart = True
            startup.began = asyncio.get_running_loop().time()
            startup.deadline = startup.began + STARTUP_TIMEOUT
            self._warmup_until = startup.began + POWER_ON_WARMUP
        self._schedule_settle_refreshes()

    async def async_manage_controller(self, op: BondOp, controller_id: int) -> None:
        """Remove, allow or block an entry of "Smartphones added", then show the list as it is now."""
        placeholders = {"smartphone_id": str(controller_id)}

        async def run() -> list[Controller]:
            try:
                return await self.client.manage_controller(op, controller_id)
            except ControllerNotFoundError as err:
                raise ServiceValidationError(
                    translation_domain=DOMAIN,
                    translation_key="unknown_smartphone",
                    translation_placeholders=placeholders,
                ) from err
            except OwnControllerError as err:
                raise ServiceValidationError(
                    translation_domain=DOMAIN, translation_key="own_smartphone", translation_placeholders=placeholders
                ) from err
            except OwnControllerUnknownError as err:
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="own_smartphone_unknown",
                    translation_placeholders={"error": str(err)},
                ) from err
            except BondCommandFailed as err:
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="smartphone_change_failed",
                    translation_placeholders={**placeholders, "error": str(err)},
                ) from err

        def apply(state: ProjectorState, controllers: list[Controller]) -> None:
            state.controllers = controllers
            state.errors.pop("controllers", None)

        await self.async_command(run, apply)

    @callback
    def _async_on_notification(self, notification: Notification) -> None:
        """Poll soon after the projector says its power or what it shows changed (say, by its power button).

        The client logs every notification. These only arrive while the link is open anyway (right after a poll or a
        command), and the poll they cause disconnects as soon as any other. Which values they carry is not confirmed
        yet, so they are not applied directly.
        """
        if notification.op not in REFRESH_NOTIFICATIONS:
            return
        frame = (notification.result, notification.data)
        if self._notified.get(notification.op) == frame:
            _LOGGER.debug("%s: notification repeated, not polling again", self.client.address)
            return
        self._notified[notification.op] = frame
        if self._switch_of_ours:
            # Our own power change or source switch, which polls when done. (Not just any holder of _switching: a
            # tunnel request, say, does not poll afterwards.)
            _LOGGER.debug("%s: notification during a switch, polling when it is done", self.client.address)
            return
        self.changes_notified += 1
        if notification.op == NotifyOp.POWER:
            # Reads fail for a few seconds after switching power: poll as after switching it from here.
            self._schedule_settle_refreshes()
            return
        self.config_entry.async_create_background_task(
            self.hass, self.async_request_refresh(), f"{DOMAIN} refresh after a notification"
        )

    @callback
    def _schedule_settle_refreshes(self) -> None:
        for unsub in self._settle_unsubs:
            unsub()
        self._settle_unsubs = [
            async_call_later(self.hass, delay, self._settle_refresh) for delay in POWER_SETTLE_REFRESH_DELAYS
        ]

    async def _settle_refresh(self, _now: Any) -> None:
        if (startup := self._startup) is not None and startup.confirmed and not startup.after_restart:
            # The main board is still starting up: nothing new before it answers, and the probe polls then. (After
            # Restart they run: the source shown before is otherwise kept until the board is up.)
            return
        await self.async_request_refresh()

    async def async_shutdown(self) -> None:
        self._closing = True
        self.client.set_notification_callback(None)
        for unsub in self._settle_unsubs:
            unsub()
        self._settle_unsubs = []
        self._cancel_hdmi_status_reads()
        self._end_startup()
        ir.async_delete_issue(self.hass, DOMAIN, self._stuck_issue_id)
        ir.async_delete_issue(self.hass, DOMAIN, self._unreachable_issue_id)
        await super().async_shutdown()
        # Cuts short a source switch in flight rather than wait up to a minute for its reply.
        await asyncio.shield(self.client.close())
