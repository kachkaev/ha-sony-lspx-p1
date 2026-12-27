"""Standby when HDMI has no signal: kept by Home Assistant, which switches the projector to standby itself."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from datetime import timedelta
from unittest.mock import AsyncMock, PropertyMock, patch

import pytest
from bleak.exc import BleakError
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import ATTR_ENTITY_ID, ATTR_OPTION, STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant, State
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed, mock_restore_cache
from pytest_homeassistant_custom_component.components.diagnostics import get_diagnostics_for_config_entry
from pytest_homeassistant_custom_component.typing import ClientSessionGenerator

from custom_components.sony_lspx_p1.coordinator import LSPXCoordinator
from custom_components.sony_lspx_p1.hdmi_standby import HDMI_STANDBY_RETRIES
from custom_components.sony_lspx_p1.protocol import AppState

from .fake_projector import FakeProjector

pytestmark = pytest.mark.usefixtures("mock_bluetooth", "mock_ble_lookup", "fake_connection")

SELECT = "select.lspx_p1_1a2b_standby_when_hdmi_has_no_signal"
MP = "media_player.lspx_p1_1a2b"
ON = 0x10
NO_SIGNAL = [1, 2]
UNPLUGGED = [1, 1]
CONNECTED = [1, 4]


@pytest.fixture
async def loaded(hass: HomeAssistant, config_entry: MockConfigEntry):
    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    assert config_entry.state is ConfigEntryState.LOADED
    yield config_entry
    assert await hass.config_entries.async_unload(config_entry.entry_id)
    await hass.async_block_till_done()


async def _after(hass: HomeAssistant, minutes: float) -> None:
    """Fire what is due this long from now (Home Assistant's timers count from the real time, not earlier jumps)."""
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=minutes))
    await hass.async_block_till_done()


async def _select(hass: HomeAssistant, option: str) -> None:
    await hass.services.async_call(
        "select", "select_option", {ATTR_ENTITY_ID: SELECT, ATTR_OPTION: option}, blocking=True
    )


async def _show(loaded: MockConfigEntry, projector: FakeProjector, hdmi: list[int]) -> None:
    projector.hdmi = hdmi
    await loaded.runtime_data.async_refresh()


async def test_off_by_default(hass: HomeAssistant, loaded: MockConfigEntry, projector: FakeProjector) -> None:
    state = hass.states.get(SELECT)
    assert state.state == "off"
    assert state.attributes["options"] == ["off", "5_min", "15_min", "30_min", "60_min"]
    await _show(loaded, projector, NO_SIGNAL)
    await _after(hass, 120)
    assert projector.power == ON


async def test_standby_after_the_delay_without_a_picture(
    hass: HomeAssistant, loaded: MockConfigEntry, projector: FakeProjector, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, "custom_components.sony_lspx_p1.select")
    await _select(hass, "5_min")
    assert hass.states.get(SELECT).state == "5_min"
    await _after(hass, 10)
    assert projector.power == ON  # a picture all along
    await _show(loaded, projector, NO_SIGNAL)
    await _after(hass, 4)
    assert projector.power == ON
    await _after(hass, 5)
    assert projector.power != ON
    assert hass.states.get(MP).state == "off"
    # From the select platform's logger, which users' logger settings may name.
    messages = [r.message for r in caplog.records if r.name == "custom_components.sony_lspx_p1.select"]
    assert any("HDMI has had no picture for 5 minutes: switching to standby" in message for message in messages)


@pytest.mark.parametrize("hdmi", [UNPLUGGED, [1, 0], [0, 0]], ids=["unplugged", "disconnected", "not set up"])
async def test_other_statuses_without_a_picture(
    hass: HomeAssistant, loaded: MockConfigEntry, projector: FakeProjector, hdmi: list[int]
) -> None:
    await _select(hass, "15_min")
    await _show(loaded, projector, hdmi)
    await _after(hass, 15)
    assert projector.power != ON


async def test_a_picture_meanwhile_counts_again(
    hass: HomeAssistant, loaded: MockConfigEntry, projector: FakeProjector
) -> None:
    await _select(hass, "5_min")
    await _show(loaded, projector, NO_SIGNAL)
    await _show(loaded, projector, CONNECTED)
    await _after(hass, 10)
    assert projector.power == ON  # the count stopped
    await _show(loaded, projector, UNPLUGGED)
    await _after(hass, 4)
    assert projector.power == ON
    await _after(hass, 5)
    assert projector.power != ON


async def test_only_while_hdmi_shows(hass: HomeAssistant, loaded: MockConfigEntry, projector: FakeProjector) -> None:
    await _select(hass, "5_min")
    projector.app_state, projector.poster = AppState.POSTER, 1
    await _show(loaded, projector, NO_SIGNAL)
    await _after(hass, 30)
    assert projector.power == ON


async def test_changing_the_option_counts_again(
    hass: HomeAssistant, loaded: MockConfigEntry, projector: FakeProjector
) -> None:
    await _select(hass, "5_min")
    await _show(loaded, projector, NO_SIGNAL)
    await _select(hass, "30_min")
    await _after(hass, 29)
    assert projector.power == ON
    await _after(hass, 30)
    assert projector.power != ON


async def test_switching_it_off_stops_the_count(
    hass: HomeAssistant, loaded: MockConfigEntry, projector: FakeProjector
) -> None:
    await _select(hass, "5_min")
    await _show(loaded, projector, NO_SIGNAL)
    await _select(hass, "off")
    await _after(hass, 60)
    assert projector.power == ON


async def test_a_failed_poll_stops_the_count(
    hass: HomeAssistant, loaded: MockConfigEntry, projector: FakeProjector
) -> None:
    await _select(hass, "5_min")
    coordinator = loaded.runtime_data
    await _show(loaded, projector, NO_SIGNAL)
    with patch.object(coordinator.client, "read_state", side_effect=BleakError("gone")):
        await coordinator.async_refresh()
        await hass.async_block_till_done()
        assert hass.states.get(MP).state == STATE_UNAVAILABLE
        assert coordinator.hdmi_standby["counting_since"] is None
        await _after(hass, 10)
    assert projector.power == ON
    await coordinator.async_refresh()
    assert coordinator.last_update_success
    await _after(hass, 4)
    assert projector.power == ON  # counted from the poll that got through
    await _after(hass, 5)
    assert projector.power != ON


async def test_changeable_while_the_projector_does_not_answer(hass: HomeAssistant, loaded: MockConfigEntry) -> None:
    coordinator = loaded.runtime_data
    with patch.object(coordinator.client, "read_state", side_effect=BleakError("gone")):
        await coordinator.async_refresh()
        await hass.async_block_till_done()
        assert hass.states.get(MP).state == STATE_UNAVAILABLE
        await _select(hass, "15_min")
        assert hass.states.get(SELECT).state == "15_min"
        await _select(hass, "15_min")  # the same again: nothing changes
        assert hass.states.get(SELECT).state == "15_min"


@pytest.mark.parametrize(
    "hdmi",
    [[1, 3], [1, 5], [1, 6], [1, 16], [1, 7], [1, 4]],
    ids=["connecting", "changing resolution", "changing source", "updating", "unknown", "connected"],
)
async def test_statuses_that_do_not_count(
    hass: HomeAssistant, loaded: MockConfigEntry, projector: FakeProjector, hdmi: list[int]
) -> None:
    await _select(hass, "5_min")
    await _show(loaded, projector, hdmi)
    await _after(hass, 30)
    assert projector.power == ON


async def test_an_hdmi_status_not_read_does_not_count(
    hass: HomeAssistant, loaded: MockConfigEntry, projector: FakeProjector
) -> None:
    await _select(hass, "5_min")
    coordinator = loaded.runtime_data
    await _show(loaded, projector, NO_SIGNAL)
    coordinator.data.hdmi_status = None  # as a per-field read error leaves it
    coordinator.async_update_listeners()
    with patch.object(coordinator.client, "read_state", AsyncMock(return_value=coordinator.data)):
        await _after(hass, 30)
    assert projector.power == ON


async def test_not_while_starting_up(hass: HomeAssistant, loaded: MockConfigEntry, projector: FakeProjector) -> None:
    await _select(hass, "5_min")
    coordinator = loaded.runtime_data
    with patch.object(LSPXCoordinator, "shows_starting_up", new_callable=PropertyMock, return_value=True):
        await _show(loaded, projector, NO_SIGNAL)
        assert coordinator.hdmi_standby["counting_since"] is None
    coordinator.async_update_listeners()  # as the end of a start-up does
    assert coordinator.hdmi_standby["counting_since"] is not None
    await _after(hass, 4)
    assert projector.power == ON
    await _after(hass, 5)
    assert projector.power != ON


async def test_a_source_shown_meanwhile_is_kept(
    hass: HomeAssistant, loaded: MockConfigEntry, projector: FakeProjector
) -> None:
    await _select(hass, "5_min")
    await _show(loaded, projector, NO_SIGNAL)
    projector.app_state, projector.poster = AppState.POSTER, 1  # chosen in Sony's app: no poll has seen it
    await _after(hass, 5)
    assert projector.power == ON
    assert hass.states.get(MP).attributes["source"] != "HDMI"  # the poll before the standby saw it


async def test_a_source_shown_by_the_time_up_poll_is_recorded(
    hass: HomeAssistant, loaded: MockConfigEntry, projector: FakeProjector
) -> None:
    await _select(hass, "5_min")
    coordinator = loaded.runtime_data
    await _show(loaded, projector, NO_SIGNAL)
    projector.hdmi = CONNECTED  # plugged in again: no poll has seen it
    await _after(hass, 5)
    assert projector.power == ON
    assert coordinator.hdmi_standby["last_standby"]["outcome"].startswith("skipped: no longer wanted")


@pytest.mark.parametrize("option", ["off", "60_min"])
async def test_an_option_chosen_while_the_link_is_busy_wins(
    hass: HomeAssistant, loaded: MockConfigEntry, projector: FakeProjector, option: str
) -> None:
    await _select(hass, "5_min")
    coordinator = loaded.runtime_data
    await _show(loaded, projector, NO_SIGNAL)
    stack = contextlib.ExitStack()
    async with coordinator._switching:  # a source switch or tunnel request under way: the standby waits for it
        # The poll at time-up is not what this is about (and the time jump can drop the fake link): it sees the same.
        stack.enter_context(patch.object(coordinator, "async_refresh", AsyncMock()))
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=5))
        for _ in range(200):  # until the poll at time-up is done and the standby waits for the link
            if coordinator._switching._waiters:
                break
            await asyncio.sleep(0.001)
        assert coordinator._switching._waiters
        await _select(hass, option)
    await hass.async_block_till_done()
    stack.close()
    assert projector.power == ON
    record = coordinator.hdmi_standby
    assert record["last_standby"]["outcome"].startswith("skipped: no longer wanted")
    if option == "60_min":
        assert record["counting_since"] is not None  # counted again with the new delay


async def test_power_only_if_still_wanted_once_the_link_is_free(
    hass: HomeAssistant, loaded: MockConfigEntry, projector: FakeProjector
) -> None:
    coordinator = loaded.runtime_data
    wanted = True
    async with coordinator._switching:  # a source switch under way
        task = hass.async_create_task(coordinator.async_set_power(False, only_if=lambda: wanted))
        await asyncio.sleep(0)
        wanted = False  # what the switch showed
    assert await task is False
    assert projector.power == ON
    assert await coordinator.async_set_power(False, only_if=lambda: True) is True
    assert projector.power != ON


async def test_a_failed_standby_is_tried_again(
    hass: HomeAssistant, loaded: MockConfigEntry, projector: FakeProjector, caplog: pytest.LogCaptureFixture
) -> None:
    await _select(hass, "5_min")
    coordinator = loaded.runtime_data
    await _show(loaded, projector, NO_SIGNAL)
    with patch.object(coordinator, "async_set_power", AsyncMock(side_effect=HomeAssistantError("busy"))) as failing:
        await _after(hass, 5)
        assert failing.await_count == 1
    assert "could not switch to standby (trying again in 60 s): busy" in caplog.text
    await _after(hass, HDMI_STANDBY_RETRIES[0] / 60)
    assert projector.power != ON


async def test_a_failing_standby_is_given_up(
    hass: HomeAssistant,
    loaded: MockConfigEntry,
    projector: FakeProjector,
    caplog: pytest.LogCaptureFixture,
    hass_client: ClientSessionGenerator,
) -> None:
    await _select(hass, "5_min")
    coordinator = loaded.runtime_data
    await _show(loaded, projector, NO_SIGNAL)
    failure = HomeAssistantError(f"busy via {coordinator.client.address}")
    with patch.object(coordinator, "async_set_power", AsyncMock(side_effect=failure)) as failing:
        await _after(hass, 5)
        await _after(hass, 5 + HDMI_STANDBY_RETRIES[0] / 60)
        await _after(hass, 5 + sum(HDMI_STANDBY_RETRIES) / 60)
        assert failing.await_count == 3
        await _after(hass, 60)
        assert failing.await_count == 3
    assert "not trying again for now" in caplog.text
    diagnostics = await get_diagnostics_for_config_entry(hass, hass_client, loaded)
    assert diagnostics["hdmi_standby"]["option"] == "5_min"
    assert coordinator.client.address not in diagnostics["hdmi_standby"]["last_error"]


async def test_diagnostics_record_the_standby(
    hass: HomeAssistant, loaded: MockConfigEntry, projector: FakeProjector, hass_client: ClientSessionGenerator
) -> None:
    await _select(hass, "5_min")
    await _show(loaded, projector, NO_SIGNAL)
    diagnostics = await get_diagnostics_for_config_entry(hass, hass_client, loaded)
    assert diagnostics["hdmi_standby"]["counting_since"] is not None
    await _after(hass, 5)
    diagnostics = await get_diagnostics_for_config_entry(hass, hass_client, loaded)
    record = diagnostics["hdmi_standby"]
    assert record["last_standby"]["outcome"] == "switched to standby"
    assert record["counting_since"] is None
    assert record["last_error"] is None


async def test_a_standby_meanwhile_is_not_sent_again(
    hass: HomeAssistant, loaded: MockConfigEntry, projector: FakeProjector
) -> None:
    await _select(hass, "5_min")
    coordinator = loaded.runtime_data
    await _show(loaded, projector, NO_SIGNAL)
    await coordinator.async_set_power(False)
    with patch.object(coordinator, "async_set_power", AsyncMock()) as set_power:
        await _after(hass, 10)
    set_power.assert_not_awaited()


async def test_the_setting_is_restored(hass: HomeAssistant, config_entry: MockConfigEntry) -> None:
    mock_restore_cache(hass, [State(SELECT, "30_min")])
    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get(SELECT).state == "30_min"
    assert await hass.config_entries.async_unload(config_entry.entry_id)
    await hass.async_block_till_done()


async def test_an_unknown_restored_state_is_off(hass: HomeAssistant, config_entry: MockConfigEntry) -> None:
    mock_restore_cache(hass, [State(SELECT, STATE_UNAVAILABLE)])
    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get(SELECT).state == "off"
    assert await hass.config_entries.async_unload(config_entry.entry_id)
    await hass.async_block_till_done()


async def test_a_restored_setting_counts_from_setup(
    hass: HomeAssistant, config_entry: MockConfigEntry, projector: FakeProjector
) -> None:
    mock_restore_cache(hass, [State(SELECT, "5_min")])
    projector.hdmi = NO_SIGNAL
    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    await _after(hass, 4)
    assert projector.power == ON
    await _after(hass, 5)
    assert projector.power != ON
    assert await hass.config_entries.async_unload(config_entry.entry_id)
    await hass.async_block_till_done()


async def test_still_works_after_its_entity_id_is_changed(
    hass: HomeAssistant, loaded: MockConfigEntry, projector: FakeProjector
) -> None:
    renamed = "select.renamed_hdmi_standby"
    er.async_get(hass).async_update_entity(SELECT, new_entity_id=renamed)
    await hass.async_block_till_done()
    await hass.services.async_call(
        "select", "select_option", {ATTR_ENTITY_ID: renamed, ATTR_OPTION: "5_min"}, blocking=True
    )
    await _show(loaded, projector, NO_SIGNAL)
    await _after(hass, 5)
    assert projector.power != ON
