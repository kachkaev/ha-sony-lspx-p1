"""Select entities: screen rotation, picture mode, the mode the projector starts in (experimental) and standby
when HDMI has no signal (kept by Home Assistant)."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from homeassistant.components.select import SelectEntity, SelectEntityDescription
from homeassistant.const import EntityCategory
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.util import dt as dt_util

from .client import LSPXClient
from .coordinator import LSPXConfigEntry, LSPXCoordinator
from .entity import LSPXEntity, LSPXWebEntity
from .protocol import AppState, Direction, HdmiStatus, PictureMode, ProjectorState
from .web_settings import POSTER_RESUME, WebSettingsCoordinator

PARALLEL_UPDATES = 1
_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True, kw_only=True)
class LSPXSelectDescription(SelectEntityDescription):
    attr: str
    values: dict[str, int]
    set_fn: Callable[[LSPXClient, int], Awaitable[int]]
    after_set: Callable[[ProjectorState], None] | None = None
    # Re-read everything afterwards (picture values differ per picture mode).
    refresh_after_set: bool = False


def _disable_auto_direction(state: ProjectorState) -> None:
    state.auto_direction = False


ROTATION = {
    d.name.lower(): d.value
    for d in (Direction.NORMAL, Direction.ROTATE_180, Direction.MIRROR_HORIZONTAL, Direction.MIRROR_VERTICAL)
}
PICTURE_MODES = {m.name.lower(): m.value for m in PictureMode}

SELECTS: tuple[LSPXSelectDescription, ...] = (
    LSPXSelectDescription(
        key="rotation",
        translation_key="rotation",
        attr="direction",
        values=ROTATION,
        options=list(ROTATION),
        set_fn=lambda c, v: c.set_direction(v),
        after_set=_disable_auto_direction,
    ),
    LSPXSelectDescription(
        key="picture_mode",
        translation_key="picture_mode",
        attr="picture_mode",
        values=PICTURE_MODES,
        options=list(PICTURE_MODES),
        entity_category=EntityCategory.CONFIG,
        set_fn=lambda c, v: c.set_picture_mode(v),
        refresh_after_set=True,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant, entry: LSPXConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    coordinator = entry.runtime_data
    async_add_entities(LSPXSelect(coordinator, d) for d in SELECTS)
    web_settings = coordinator.web_settings
    assert web_settings is not None  # set up with the coordinator
    async_add_entities([LSPXInitialModeSelect(web_settings), LSPXHdmiStandbySelect(coordinator)])


class LSPXSelect(LSPXEntity, SelectEntity):
    entity_description: LSPXSelectDescription

    def __init__(self, coordinator: LSPXCoordinator, description: LSPXSelectDescription) -> None:
        super().__init__(coordinator, description.key)
        self.entity_description = description
        self._state_attr = description.attr

    @property
    def current_option(self) -> str | None:
        raw = getattr(self.coordinator.data, self.entity_description.attr)
        for option, value in self.entity_description.values.items():
            if value == raw:
                return option
        return None

    async def async_select_option(self, option: str) -> None:
        desc = self.entity_description

        def apply(state: ProjectorState, result: int) -> None:
            setattr(state, desc.attr, result)
            if desc.after_set:
                desc.after_set(state)

        value = desc.values[option]
        await self.coordinator.async_command(lambda: desc.set_fn(self.coordinator.client, value), apply)
        if desc.refresh_after_set:
            await self.coordinator.async_request_refresh()


# The app's Settings → "Initial mode" (posterResume): what the projector shows when switched on or woken from
# Networked Standby.
INITIAL_MODES = {"last_mode": False, "poster": True}


class LSPXInitialModeSelect(LSPXWebEntity, SelectEntity):
    # Enabled: the app sends it through the Bluetooth tunnel too.
    _attr_entity_registry_enabled_default = True
    _attr_translation_key = "initial_mode"
    _attr_options = list(INITIAL_MODES)

    def __init__(self, coordinator: WebSettingsCoordinator) -> None:
        super().__init__(coordinator, "initial_mode", POSTER_RESUME)

    @property
    def current_option(self) -> str | None:
        value = self.coordinator.data.poster_resume
        return None if value is None else next(o for o, poster in INITIAL_MODES.items() if poster == value)

    async def async_select_option(self, option: str) -> None:
        await self.coordinator.async_set_poster_resume(INITIAL_MODES[option])


# Standby when HDMI has no signal: the projector has no such setting (its own inactivity standby covers posters only),
# so Home Assistant keeps it and switches the projector to standby itself. Minutes; None is off.
HDMI_STANDBY_DELAYS: dict[str, int | None] = {"off": None, "5_min": 5, "15_min": 15, "30_min": 30, "60_min": 60}
# HDMI shows no picture: no link to the wireless unit, no source plugged into it, or a source that sends nothing.
# Not while it connects, changes resolution or source, or updates its firmware, nor for a status not known.
HDMI_NO_PICTURE = frozenset({HdmiStatus.DISCONNECTED, HdmiStatus.UNPLUGGED, HdmiStatus.NO_SIGNAL})
# After a failed switch to standby, how long until the next try (seconds); after the last, it waits for HDMI to be
# seen without a picture again.
HDMI_STANDBY_RETRIES = (60.0, 300.0)


def hdmi_without_picture(state: ProjectorState) -> bool:
    """Whether the projector is on and shows HDMI with no picture (wireless HDMI not set up counts too)."""
    if not state.power or state.app_state != AppState.HDMI or state.hdmi_status is None:
        return False
    enabled, status = state.hdmi_status
    return not enabled or status in HDMI_NO_PICTURE


class LSPXHdmiStandbySelect(LSPXEntity, SelectEntity, RestoreEntity):
    """Switch the projector to standby once HDMI has shown no picture for a while.

    Counted from the first poll (or HDMI status read between polls) that sees it, and from scratch after anything
    else shows, after a poll fails, after the option changes and after Home Assistant starts. When the time is up, a
    fresh poll checks first, so a source chosen meanwhile (in the app too) is not switched off. A setting of Home
    Assistant's: available, and kept, while the projector does not answer.
    """

    _attr_entity_category = EntityCategory.CONFIG
    _attr_translation_key = "hdmi_standby"
    _attr_options = list(HDMI_STANDBY_DELAYS)
    _attr_current_option = "off"

    def __init__(self, coordinator: LSPXCoordinator) -> None:
        super().__init__(coordinator, "hdmi_standby")
        self._unsub_timer: CALLBACK_TYPE | None = None
        self._attempting = False  # the time is up: polling, then switching to standby
        self._attempt_option: str | None = None  # the option the time was up for; another one starts again
        self._failures = 0
        self._removed = False
        self._record: dict[str, Any] = coordinator.hdmi_standby
        self._record.update(option="off", counting_since=None, last_standby=None, last_error=None)

    @property
    def available(self) -> bool:
        return True

    async def async_added_to_hass(self) -> None:
        # Also after a change of entity ID, which removes the entity and adds it again.
        self._removed = False
        await super().async_added_to_hass()
        last = await self.async_get_last_state()
        if last is not None and last.state in HDMI_STANDBY_DELAYS:
            self._attr_current_option = last.state
        self._record["option"] = self._attr_current_option
        self._follow()

    async def async_will_remove_from_hass(self) -> None:
        self._removed = True
        self._stop()
        await super().async_will_remove_from_hass()

    async def async_select_option(self, option: str) -> None:
        if option == self._attr_current_option:
            return
        self._attr_current_option = self._record["option"] = option
        self._stop()  # counted again with the new delay
        self._follow()
        self.async_write_ha_state()

    @callback
    def _handle_coordinator_update(self) -> None:
        self._follow()
        super()._handle_coordinator_update()

    def _without_picture(self) -> bool:
        coordinator = self.coordinator
        data = coordinator.data
        return (
            coordinator.last_update_success
            and not coordinator.shows_starting_up  # what a starting projector shows is not settled yet
            and data is not None
            and hdmi_without_picture(data)
        )

    def _wanted(self) -> bool:
        """Whether to switch to standby now, when the time is up: still on, and HDMI still without a picture."""
        return not self._removed and self._attr_current_option == self._attempt_option and self._without_picture()

    @callback
    def _follow(self) -> None:
        """Start counting when HDMI has just been seen without a picture; stop when anything else is seen."""
        if self._attempting or self._removed:
            return
        minutes = HDMI_STANDBY_DELAYS.get(self._attr_current_option or "off")
        if minutes is None or not self._without_picture():
            self._stop()
        elif self._record["counting_since"] is None:
            self._record["counting_since"] = dt_util.utcnow().isoformat()
            self._failures = 0
            self._schedule(minutes * 60)

    @callback
    def _schedule(self, seconds: float) -> None:
        self._cancel_timer()
        self._unsub_timer = async_call_later(self.hass, seconds, self._async_standby)

    @callback
    def _stop(self) -> None:
        self._cancel_timer()
        self._record["counting_since"] = None

    @callback
    def _cancel_timer(self) -> None:
        if self._unsub_timer is not None:
            self._unsub_timer()
            self._unsub_timer = None

    async def _async_standby(self, _now: Any) -> None:
        self._unsub_timer = None
        self._attempting = True
        self._attempt_option = self._attr_current_option
        try:
            error = await self._async_try_standby()
        finally:
            self._attempting = False
            self._record["counting_since"] = None
        if self._removed:
            return
        if error is None or self._attr_current_option != self._attempt_option:
            self._follow()  # what the attempt saw (no update may come for unchanged data): counted again if need be
            return
        address = self.coordinator.client.address
        self._record["last_error"] = str(error)
        if self._failures < len(HDMI_STANDBY_RETRIES):
            retry = HDMI_STANDBY_RETRIES[self._failures]
            self._failures += 1
            _LOGGER.warning("%s: could not switch to standby (trying again in %d s): %s", address, retry, error)
            if self._without_picture():
                self._record["counting_since"] = dt_util.utcnow().isoformat()
                self._schedule(retry)
            return
        # Given up: counted again from scratch at the next update of the projector's state.
        _LOGGER.warning("%s: could not switch to standby, not trying again for now: %s", address, error)

    async def _async_try_standby(self) -> HomeAssistantError | None:
        """Poll, then switch to standby if it is still wanted; the error if it failed."""
        coordinator = self.coordinator
        done = False
        outcome = "failed"  # also if cancelled (at shutdown)
        try:
            await coordinator.async_refresh()  # what it shows now, not up to a minute ago
            if self._wanted():
                _LOGGER.info(
                    "%s: HDMI has had no picture for %s minutes: switching to standby",
                    coordinator.client.address,
                    HDMI_STANDBY_DELAYS.get(self._attr_current_option or "off"),
                )
                # Checked again once a source switch that holds the link is done: a source chosen meanwhile wins.
                done = await coordinator.async_set_power(False, only_if=self._wanted)
        except HomeAssistantError as err:
            return err
        else:
            if done:
                outcome = "switched to standby"
            elif not coordinator.last_update_success:
                outcome = "skipped: the poll before it failed"
            else:
                outcome = "skipped: no longer wanted (another source, picture or option)"
            return None
        finally:
            self._record["last_standby"] = {"at": dt_util.utcnow().isoformat(), "outcome": outcome}
