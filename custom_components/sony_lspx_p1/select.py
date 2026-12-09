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
# Not while it connects, changes resolution or source, or updates its firmware.
HDMI_NO_PICTURE = frozenset({HdmiStatus.DISCONNECTED, HdmiStatus.UNPLUGGED, HdmiStatus.NO_SIGNAL})
# After a failed switch to standby, how long until the next try (seconds).
HDMI_STANDBY_RETRY = 60.0


def hdmi_without_picture(state: ProjectorState) -> bool:
    """Whether the projector is on and shows HDMI with no picture (wireless HDMI not set up counts too)."""
    if not state.power or state.app_state != AppState.HDMI or state.hdmi_status is None:
        return False
    enabled, status = state.hdmi_status
    return not enabled or status in HDMI_NO_PICTURE


class LSPXHdmiStandbySelect(LSPXEntity, SelectEntity, RestoreEntity):
    """Switch the projector to standby once HDMI has shown no picture for a while.

    Counted from the first poll that sees it (polls come once a minute, and the HDMI status is read on each), and
    from scratch after anything else shows, after a poll fails, after the option changes and after Home Assistant
    starts. A setting of Home Assistant's: available, and kept, while the projector does not answer.
    """

    _attr_entity_category = EntityCategory.CONFIG
    _attr_translation_key = "hdmi_standby"
    _attr_options = list(HDMI_STANDBY_DELAYS)
    _attr_current_option = "off"

    def __init__(self, coordinator: LSPXCoordinator) -> None:
        super().__init__(coordinator, "hdmi_standby")
        self._unsub_timer: CALLBACK_TYPE | None = None

    @property
    def available(self) -> bool:
        return True

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last = await self.async_get_last_state()
        if last is not None and last.state in HDMI_STANDBY_DELAYS:
            self._attr_current_option = last.state
        self.async_on_remove(self._cancel_timer)
        self._follow()

    async def async_select_option(self, option: str) -> None:
        self._attr_current_option = option
        self._cancel_timer()  # counted again with the new delay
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

    @callback
    def _follow(self) -> None:
        """Start counting when HDMI has just been seen without a picture; stop when anything else is seen."""
        minutes = HDMI_STANDBY_DELAYS.get(self._attr_current_option or "off")
        if minutes is None or not self._without_picture():
            self._cancel_timer()
        elif self._unsub_timer is None:
            self._unsub_timer = async_call_later(self.hass, minutes * 60, self._async_standby)

    @callback
    def _cancel_timer(self) -> None:
        if self._unsub_timer is not None:
            self._unsub_timer()
            self._unsub_timer = None

    async def _async_standby(self, _now: Any) -> None:
        self._unsub_timer = None
        if not self._without_picture():
            return  # changed since the last poll; that poll's update counts again if need be
        _LOGGER.info(
            "%s: HDMI has had no picture for %s minutes: switching to standby",
            self.coordinator.client.address,
            HDMI_STANDBY_DELAYS.get(self._attr_current_option or "off"),
        )
        try:
            await self.coordinator.async_set_power(False)
        except HomeAssistantError as err:
            _LOGGER.warning("%s: could not switch to standby: %s", self.coordinator.client.address, err)
            if self._unsub_timer is None and self._without_picture():
                self._unsub_timer = async_call_later(self.hass, HDMI_STANDBY_RETRY, self._async_standby)
