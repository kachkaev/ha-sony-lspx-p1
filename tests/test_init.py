"""Setup and entity tests against the fake projector."""

from __future__ import annotations

import asyncio
from collections.abc import Generator
from datetime import timedelta
from unittest.mock import patch

import pytest
from bleak.backends.device import BLEDevice
from bleak.exc import BleakError
from homeassistant.components.bluetooth import async_get_advertisement_callback
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import ATTR_ENTITY_ID, STATE_OFF, STATE_ON, STATE_UNAVAILABLE, EntityCategory
from homeassistant.core import Event, EventStateChangedData, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed
from pytest_homeassistant_custom_component.components.diagnostics import get_diagnostics_for_config_entry

from custom_components.sony_lspx_p1.client import make_ble_device
from custom_components.sony_lspx_p1.const import DOMAIN
from custom_components.sony_lspx_p1.coordinator import STUCK_POLLS_BEFORE_ISSUE
from custom_components.sony_lspx_p1.protocol import BondOp, ErrorCode, Op
from custom_components.sony_lspx_p1.sensor import LSPXSensor

from .conftest import ADDRESS, make_service_info
from .fake_projector import FakeBleakClient, FakeProjector

pytestmark = pytest.mark.usefixtures("mock_bluetooth", "mock_ble_lookup", "fake_connection")

MP = "media_player.lspx_p1_1a2b"
USAGE = "sensor.lspx_p1_1a2b_usage_time"


@pytest.fixture
def usage_enabled() -> Generator[None]:
    """Usage time enabled, as a user would do on the device page (the other sensors are enabled anyway)."""
    with patch.object(LSPXSensor, "_attr_entity_registry_enabled_default", True, create=True):
        yield


@pytest.fixture
async def loaded(hass: HomeAssistant, config_entry: MockConfigEntry):
    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    assert config_entry.state is ConfigEntryState.LOADED
    yield config_entry
    assert await hass.config_entries.async_unload(config_entry.entry_id)
    await hass.async_block_till_done()


async def test_entities_reflect_projector(hass: HomeAssistant, loaded: MockConfigEntry) -> None:
    mp = hass.states.get(MP)
    assert mp.state == STATE_ON
    assert mp.attributes["volume_level"] == 0.67
    assert mp.attributes["source"] == "HDMI"
    assert hass.states.get("number.lspx_p1_1a2b_brightness").state == "81"
    focus = hass.states.get("number.lspx_p1_1a2b_focus")
    assert focus.state == "-370"
    assert focus.attributes["min"] == -383
    assert focus.attributes["max"] == 149
    assert hass.states.get("number.lspx_p1_1a2b_keystone").state == "5"
    assert hass.states.get("switch.lspx_p1_1a2b_auto_focus").state == STATE_ON
    assert hass.states.get("switch.lspx_p1_1a2b_auto_brightness").state == STATE_OFF
    assert hass.states.get("select.lspx_p1_1a2b_screen_rotation").state == "normal"
    assert hass.states.get("select.lspx_p1_1a2b_picture_mode").state == "preset_1"
    assert hass.states.get("sensor.lspx_p1_1a2b_battery").state == "100"
    assert hass.states.get("sensor.lspx_p1_1a2b_charge_state").state == "full"
    # Picture parameters only apply to the custom modes.
    assert hass.states.get("number.lspx_p1_1a2b_picture_contrast").state == STATE_UNAVAILABLE


async def test_power_and_volume(hass: HomeAssistant, loaded: MockConfigEntry, projector: FakeProjector) -> None:
    await hass.services.async_call("media_player", "turn_off", {ATTR_ENTITY_ID: MP}, blocking=True)
    assert projector.power == 0
    assert hass.states.get(MP).state == STATE_OFF

    await hass.services.async_call("media_player", "turn_on", {ATTR_ENTITY_ID: MP}, blocking=True)
    assert projector.power == 0x10
    assert hass.states.get(MP).state == STATE_ON

    await hass.services.async_call(
        "media_player", "volume_set", {ATTR_ENTITY_ID: MP, "volume_level": 0.3}, blocking=True
    )
    assert projector.volume == 30
    assert hass.states.get(MP).attributes["volume_level"] == 0.3


async def test_overlapping_volume_steps_each_count(
    hass: HomeAssistant, loaded: MockConfigEntry, projector: FakeProjector
) -> None:
    """Steps made while one is still being sent (two taps on + in the details dialog, a voice assistant repeating
    itself) each move the volume, from where the one before left it."""

    async def steps(service: str, count: int) -> None:
        calls = [
            hass.async_create_task(
                hass.services.async_call("media_player", service, {ATTR_ENTITY_ID: MP}, blocking=True)
            )
            for _ in range(count)
        ]
        async with asyncio.timeout(5):
            await asyncio.gather(*calls)

    await steps("volume_up", 2)
    assert projector.volume == 77
    await steps("volume_down", 3)
    assert projector.volume == 62
    assert hass.states.get(MP).attributes["volume_level"] == 0.62
    # At the top, a step more sends nothing.
    await hass.services.async_call(
        "media_player", "volume_set", {ATTR_ENTITY_ID: MP, "volume_level": 0.98}, blocking=True
    )
    log_start = len(projector.log)
    await steps("volume_up", 2)
    assert projector.volume == 100
    assert [op for op, _ in projector.log[log_start:]].count(Op.SET_VOLUME) == 1


async def test_sources(hass: HomeAssistant, loaded: MockConfigEntry, projector: FakeProjector) -> None:
    assert hass.states.get(MP).attributes["source_list"] == [
        "HDMI",
        "Weather",
        "Clock 1",
        "Clock 2",
        "Clock 3",
        "Clock 4",
        "A day",
        "Journey",
        "Night dreams",
        "Window",
    ]
    await hass.services.async_call(
        "media_player", "select_source", {ATTR_ENTITY_ID: MP, "source": "Clock 2"}, blocking=True
    )
    assert (projector.app_state, projector.poster) == (0x10, 9)
    assert hass.states.get(MP).attributes["source"] == "Clock 2"

    await hass.services.async_call(
        "media_player", "select_source", {ATTR_ENTITY_ID: MP, "source": "HDMI"}, blocking=True
    )
    assert projector.topology == 0x30
    assert hass.states.get(MP).attributes["source"] == "HDMI"

    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            "media_player", "select_source", {ATTR_ENTITY_ID: MP, "source": "Netflix"}, blocking=True
        )


async def test_hdmi_status_and_inactivity(
    hass: HomeAssistant, loaded: MockConfigEntry, projector: FakeProjector
) -> None:
    hdmi = "sensor.lspx_p1_1a2b_hdmi_status"
    assert hass.states.get(hdmi).state == "connected"
    projector.hdmi = [1, 2]
    await loaded.runtime_data.async_refresh()
    assert hass.states.get(hdmi).state == "no_signal"
    projector.hdmi = [0, 0]
    await loaded.runtime_data.async_refresh()
    assert hass.states.get(hdmi).state == "off"

    switch = "switch.lspx_p1_1a2b_standby_when_idle_in_the_dark"
    assert hass.states.get(switch).state == STATE_ON
    await hass.services.async_call("switch", "turn_off", {ATTR_ENTITY_ID: switch}, blocking=True)
    assert projector.auto_standby == [3, 0, 0]
    assert hass.states.get(switch).state == STATE_OFF


async def test_poster_outside_the_list_shows_as_poster(
    hass: HomeAssistant, loaded: MockConfigEntry, projector: FakeProjector
) -> None:
    projector.app_state, projector.poster = 0x10, 13  # My slideshow
    await loaded.runtime_data.async_refresh()
    assert hass.states.get(MP).attributes["source"] == "Poster"


async def test_source_chosen_in_standby_switches_on_first(
    hass: HomeAssistant, loaded: MockConfigEntry, projector: FakeProjector
) -> None:
    await hass.services.async_call("media_player", "turn_off", {ATTR_ENTITY_ID: MP}, blocking=True)
    await hass.services.async_call(
        "media_player", "select_source", {ATTR_ENTITY_ID: MP, "source": "Window"}, blocking=True
    )
    assert projector.power == 0x10
    assert projector.poster == 10  # not yet: the poster is chosen once a poll sees the projector on
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=4))
    await hass.async_block_till_done()
    assert (projector.app_state, projector.poster) == (0x10, 6)
    assert hass.states.get(MP).attributes["source"] == "Window"


async def test_manual_focus_turns_auto_focus_off(
    hass: HomeAssistant, loaded: MockConfigEntry, projector: FakeProjector
) -> None:
    await hass.services.async_call(
        "number", "set_value", {ATTR_ENTITY_ID: "number.lspx_p1_1a2b_focus", "value": -200}, blocking=True
    )
    assert projector.focus == -200
    assert projector.focus_assist == 0
    assert hass.states.get("switch.lspx_p1_1a2b_auto_focus").state == STATE_OFF


async def test_rotation_turns_auto_rotation_off(
    hass: HomeAssistant, loaded: MockConfigEntry, projector: FakeProjector
) -> None:
    await hass.services.async_call(
        "select",
        "select_option",
        {ATTR_ENTITY_ID: "select.lspx_p1_1a2b_screen_rotation", "option": "rotate_180"},
        blocking=True,
    )
    assert projector.direction == 1
    assert projector.auto_direction == 0
    assert hass.states.get("switch.lspx_p1_1a2b_auto_rotation").state == STATE_OFF


async def test_custom_picture_mode_enables_picture_controls(
    hass: HomeAssistant, loaded: MockConfigEntry, projector: FakeProjector
) -> None:
    await hass.services.async_call(
        "select",
        "select_option",
        {ATTR_ENTITY_ID: "select.lspx_p1_1a2b_picture_mode", "option": "custom_1"},
        blocking=True,
    )
    assert projector.picture_mode == 16
    contrast = "number.lspx_p1_1a2b_picture_contrast"
    assert hass.states.get(contrast).state == "32"
    await hass.services.async_call("number", "set_value", {ATTR_ENTITY_ID: contrast, "value": 20}, blocking=True)
    assert projector.picture["contrast"] == 20


async def test_switches(hass: HomeAssistant, loaded: MockConfigEntry, projector: FakeProjector) -> None:
    await hass.services.async_call(
        "switch", "turn_on", {ATTR_ENTITY_ID: "switch.lspx_p1_1a2b_auto_brightness"}, blocking=True
    )
    assert projector.auto_brightness == [1, 1]
    await hass.services.async_call("switch", "turn_off", {ATTR_ENTITY_ID: "switch.lspx_p1_1a2b_xloud"}, blocking=True)
    assert projector.xloud == 0


async def test_usage_time_disabled_by_default(hass: HomeAssistant, loaded: MockConfigEntry) -> None:
    entry = er.async_get(hass).async_get(USAGE)
    assert entry is not None
    assert entry.disabled_by is er.RegistryEntryDisabler.INTEGRATION
    assert hass.states.get(USAGE) is None


@pytest.mark.usefixtures("usage_enabled")
async def test_usage_time_changes_every_6_minutes(
    hass: HomeAssistant, loaded: MockConfigEntry, projector: FakeProjector, hass_client
) -> None:
    before = hass.states.get(USAGE)
    assert before.state == "412.5"
    projector.usage += 2 * 60
    await loaded.runtime_data.async_refresh()
    await hass.async_block_till_done()
    # The poll's data changed, the rounded state did not: nothing new is written for the recorder.
    assert loaded.runtime_data.data.usage_hours == 412.53
    assert hass.states.get(USAGE).last_updated == before.last_updated
    assert hass.states.get(USAGE).state == "412.5"
    projector.usage += 2 * 60
    await loaded.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get(USAGE).state == "412.6"
    # Diagnostics keep the decoded value.
    diagnostics = await get_diagnostics_for_config_entry(hass, hass_client, loaded)
    assert diagnostics["state"]["usage_hours"] == 412.57


async def test_restrict_adding_smartphones(
    hass: HomeAssistant, loaded: MockConfigEntry, projector: FakeProjector
) -> None:
    switch = "switch.lspx_p1_1a2b_restrict_adding_smartphones"
    assert hass.states.get(switch).state == STATE_OFF
    await hass.services.async_call("switch", "turn_on", {ATTR_ENTITY_ID: switch}, blocking=True)
    assert projector.restrict == 1
    assert hass.states.get(switch).state == STATE_ON


async def test_smartphones_added(hass: HomeAssistant, loaded: MockConfigEntry, projector: FakeProjector) -> None:
    sensor = hass.states.get("sensor.lspx_p1_1a2b_smartphones_added")
    assert sensor.state == "1"
    assert sensor.attributes["smartphones"] == ["iPhone"]
    assert sensor.attributes["blocked_smartphones"] == []
    assert sensor.attributes["smartphone_ids"] == {0: "iPhone"}
    assert hass.states.get("sensor.lspx_p1_1a2b_smartphone_names").state == "iPhone"


async def test_bonding_failure_only_affects_its_entities(
    hass: HomeAssistant, loaded: MockConfigEntry, projector: FakeProjector
) -> None:
    projector.bond_failures = 1
    await loaded.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get("switch.lspx_p1_1a2b_restrict_adding_smartphones").state == STATE_UNAVAILABLE
    assert hass.states.get(MP).state == STATE_ON


def _reauth_started(hass: HomeAssistant) -> bool:
    return any(f["context"]["source"] == "reauth" for f in hass.config_entries.flow.async_progress())


async def test_lost_pairing_starts_reauth(
    hass: HomeAssistant, loaded: MockConfigEntry, projector: FakeProjector, fake_connection: list[FakeBleakClient]
) -> None:
    projector.bonded = False
    for client in fake_connection:
        client.connected = False
    coordinator = loaded.runtime_data
    # One rejected connection may have gone through an adapter or proxy without the pairing: not yet.
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert not _reauth_started(hass)
    assert hass.states.get(MP).state == STATE_UNAVAILABLE
    assert coordinator.last_exception.translation_key == "not_accepted"
    assert not coordinator.client.is_connected  # the rejected link is dropped, so the next one can go elsewhere

    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert _reauth_started(hass)


async def test_rejection_followed_by_a_good_poll_does_not_start_reauth(
    hass: HomeAssistant, loaded: MockConfigEntry, projector: FakeProjector, fake_connection: list[FakeBleakClient]
) -> None:
    coordinator = loaded.runtime_data
    for _ in range(3):
        projector.bonded = False  # a connection through an adapter without the pairing
        await coordinator.async_refresh()
        assert hass.states.get(MP).state == STATE_UNAVAILABLE
        projector.bonded = True  # the next one through the adapter that holds it
        await coordinator.async_refresh()
        assert hass.states.get(MP).state == STATE_ON
    # Neither do other failures in between count as an answer: only a poll that worked starts the count again.
    projector.bonded = False
    await coordinator.async_refresh()
    with patch("homeassistant.components.bluetooth.async_ble_device_from_address", return_value=None):
        await coordinator.async_refresh()
    assert not _reauth_started(hass)
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert _reauth_started(hass)


async def test_busy_projector_marks_entities_unavailable(
    hass: HomeAssistant, loaded: MockConfigEntry, projector: FakeProjector
) -> None:
    projector.busy = True
    await loaded.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get(MP).state == STATE_UNAVAILABLE


async def test_stuck_projector_raises_repair_issue(
    hass: HomeAssistant, loaded: MockConfigEntry, projector: FakeProjector
) -> None:
    issue_id = f"projector_stuck_{loaded.entry_id}"
    issues = ir.async_get(hass)
    projector.busy = True
    for _ in range(STUCK_POLLS_BEFORE_ISSUE - 1):
        await loaded.runtime_data.async_refresh()
    # Out of range in between: not a sign of a stuck link, but no reason to start counting again either.
    with patch("homeassistant.components.bluetooth.async_ble_device_from_address", return_value=None):
        await loaded.runtime_data.async_refresh()
    assert issues.async_get_issue(DOMAIN, issue_id) is None

    await loaded.runtime_data.async_refresh()
    issue = issues.async_get_issue(DOMAIN, issue_id)
    assert issue is not None
    assert (issue.translation_key, issue.severity, issue.is_fixable) == (
        "projector_stuck",
        ir.IssueSeverity.WARNING,
        True,  # by trying Restart (tests/test_repairs.py)
    )
    assert issue.translation_placeholders == {"name": "LSPX-P1 1A2B"}
    assert issue.data == {"entry_id": loaded.entry_id}

    projector.busy = False  # RESET pressed
    await loaded.runtime_data.async_refresh()
    assert issues.async_get_issue(DOMAIN, issue_id) is None
    assert hass.states.get(MP).state == STATE_ON


async def test_repair_issue_removed_on_unload(
    hass: HomeAssistant, config_entry: MockConfigEntry, projector: FakeProjector
) -> None:
    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    projector.busy = True
    for _ in range(STUCK_POLLS_BEFORE_ISSUE):
        await config_entry.runtime_data.async_refresh()
    issue_id = f"projector_stuck_{config_entry.entry_id}"
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is not None
    assert await hass.config_entries.async_unload(config_entry.entry_id)
    await hass.async_block_till_done()
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None


async def test_diagnostics(hass: HomeAssistant, loaded: MockConfigEntry, hass_client) -> None:
    diag = await get_diagnostics_for_config_entry(hass, hass_client, loaded)
    assert diag["title"] == "LSPX-P1 1A2B"
    assert diag["state"]["volume"] == 67
    assert diag["state"]["errors"] == {}
    assert diag["state"]["controllers"] == [{"id": 0, "name": "**REDACTED**", "allowed": True}]


async def test_command_on_forgotten_pairing_starts_reauth(
    hass: HomeAssistant, loaded: MockConfigEntry, projector: FakeProjector, fake_connection: list[FakeBleakClient]
) -> None:
    projector.bonded = False
    for client in fake_connection:
        client.drop()
    with pytest.raises(HomeAssistantError) as err:
        await hass.services.async_call(
            "media_player", "volume_set", {ATTR_ENTITY_ID: MP, "volume_level": 0.2}, blocking=True
        )
    assert err.value.translation_key == "not_accepted"
    await hass.async_block_till_done()
    assert not _reauth_started(hass)

    with pytest.raises(HomeAssistantError) as err:
        await hass.services.async_call(
            "media_player", "volume_set", {ATTR_ENTITY_ID: MP, "volume_level": 0.2}, blocking=True
        )
    assert err.value.translation_key == "not_paired"
    await hass.async_block_till_done()
    assert _reauth_started(hass)


async def test_command_on_busy_projector_raises(
    hass: HomeAssistant, loaded: MockConfigEntry, projector: FakeProjector
) -> None:
    projector.busy = True
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            "number", "set_value", {ATTR_ENTITY_ID: "number.lspx_p1_1a2b_keystone", "value": 3}, blocking=True
        )


async def test_power_change_polls_again_while_settling(
    hass: HomeAssistant, loaded: MockConfigEntry, projector: FakeProjector
) -> None:
    await hass.services.async_call("media_player", "turn_off", {ATTR_ENTITY_ID: MP}, blocking=True)
    reads_before = sum(1 for op, _ in projector.log if op == 0x0801)
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=4))
    await hass.async_block_till_done()
    assert sum(1 for op, _ in projector.log if op == 0x0801) > reads_before


async def test_loads_while_projector_is_out_of_range(
    hass: HomeAssistant, config_entry: MockConfigEntry, ble_device: BLEDevice
) -> None:
    """A projector that is off or away at startup leaves the entities unavailable, not missing."""
    config_entry.add_to_hass(hass)
    with patch("homeassistant.components.bluetooth.async_ble_device_from_address", return_value=None):
        assert await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done()
    assert config_entry.state is ConfigEntryState.LOADED
    placeholder = config_entry.runtime_data.client._ble_device  # built by hand: bleak's API differs by version
    assert (placeholder.address, placeholder.name, placeholder.details) == (ADDRESS, config_entry.title, None)
    assert hass.states.get(MP).state == STATE_UNAVAILABLE
    assert hass.states.get("sensor.lspx_p1_1a2b_battery").state == STATE_UNAVAILABLE
    with patch("homeassistant.components.bluetooth.async_ble_device_from_address", return_value=None):
        await config_entry.runtime_data.async_refresh()
    (device,) = dr.async_entries_for_config_entry(dr.async_get(hass), config_entry.entry_id)
    assert device.sw_version is None  # not known before a poll reaches the projector

    # The projector comes back: the next poll brings everything up, firmware version included.
    await config_entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get(MP).state == STATE_ON
    (device,) = dr.async_entries_for_config_entry(dr.async_get(hass), config_entry.entry_id)
    assert device.sw_version == "3.1.15"


async def test_loads_when_connecting_times_out(hass: HomeAssistant, config_entry: MockConfigEntry) -> None:
    async def failing_connection(*args, **kwargs):
        raise BleakError("LSPXP1_1A2B - AA:BB: Failed to connect after 4 attempt(s): TimeoutError")

    config_entry.add_to_hass(hass)
    with patch("custom_components.sony_lspx_p1.client.establish_connection", failing_connection):
        assert await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done()
    assert config_entry.state is ConfigEntryState.LOADED
    assert hass.states.get(MP).state == STATE_UNAVAILABLE


async def test_white_balance_and_picture_reset(
    hass: HomeAssistant, loaded: MockConfigEntry, projector: FakeProjector
) -> None:
    red = "number.lspx_p1_1a2b_white_balance_red"
    reset = "button.lspx_p1_1a2b_reset_picture_settings"
    assert hass.states.get(red).state == STATE_UNAVAILABLE  # preset mode
    assert hass.states.get(reset).state == STATE_UNAVAILABLE
    await hass.services.async_call(
        "select",
        "select_option",
        {ATTR_ENTITY_ID: "select.lspx_p1_1a2b_picture_mode", "option": "custom_2"},
        blocking=True,
    )
    assert hass.states.get(red).state == "100"
    assert hass.states.get(red).attributes["min"] == 70
    await hass.services.async_call("number", "set_value", {ATTR_ENTITY_ID: red, "value": 85}, blocking=True)
    assert projector.rgb == [85, 100, 100]
    assert hass.states.get("number.lspx_p1_1a2b_white_balance_green").state == "100"

    await hass.services.async_call("button", "press", {ATTR_ENTITY_ID: reset}, blocking=True)
    await hass.async_block_till_done()
    assert projector.resets == [17]
    assert hass.states.get(red).state == "100"


async def test_keystone_reset(hass: HomeAssistant, loaded: MockConfigEntry, projector: FakeProjector) -> None:
    await hass.services.async_call(
        "button", "press", {ATTR_ENTITY_ID: "button.lspx_p1_1a2b_reset_keystone"}, blocking=True
    )
    assert projector.keystone == 0
    assert hass.states.get("number.lspx_p1_1a2b_keystone").state == "0"


async def test_changes_right_after_power_on_wait_for_the_projector(
    hass: HomeAssistant, loaded: MockConfigEntry, projector: FakeProjector
) -> None:
    await hass.services.async_call("media_player", "turn_off", {ATTR_ENTITY_ID: MP}, blocking=True)
    await hass.services.async_call("media_player", "turn_on", {ATTR_ENTITY_ID: MP}, blocking=True)
    projector.transition_replies = 3  # still starting up: commands are rejected for a moment
    await hass.services.async_call(
        "media_player", "volume_set", {ATTR_ENTITY_ID: MP, "volume_level": 0.25}, blocking=True
    )
    assert projector.volume == 25


async def test_source_switch_right_after_power_on_waits_through_0xe0(
    hass: HomeAssistant, loaded: MockConfigEntry, projector: FakeProjector
) -> None:
    """0xE0 (MAIN_BOARD_STARTING) right after switching on waits for the main board, then the switch goes through."""
    await hass.services.async_call("media_player", "turn_off", {ATTR_ENTITY_ID: MP}, blocking=True)
    await hass.services.async_call("media_player", "turn_on", {ATTR_ENTITY_ID: MP}, blocking=True)
    projector.transition_code = 0xE0
    projector.transition_replies = 3
    await hass.services.async_call(
        "media_player", "select_source", {ATTR_ENTITY_ID: MP, "source": "Window"}, blocking=True
    )
    assert hass.states.get(MP).attributes["source"] == "Window"
    assert projector.transition_replies == 0


async def test_rejected_command_fails_when_not_starting_up(
    hass: HomeAssistant, loaded: MockConfigEntry, projector: FakeProjector
) -> None:
    projector.transition_replies = 1  # UNKNOWN_COMMAND, with no power-on to blame it on
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            "media_player", "volume_set", {ATTR_ENTITY_ID: MP, "volume_level": 0.25}, blocking=True
        )


RESTART = "button.lspx_p1_1a2b_restart"


async def test_restart(hass: HomeAssistant, loaded: MockConfigEntry, projector: FakeProjector) -> None:
    state = hass.states.get(RESTART)
    assert state.attributes["device_class"] == "restart"
    entry = er.async_get(hass).async_get(RESTART)
    assert entry.entity_category is EntityCategory.CONFIG
    reads_before = projector.log.count((0x0801, b""))

    # The fake projector drops the link instead of answering, as a restarting one may.
    await hass.services.async_call("button", "press", {ATTR_ENTITY_ID: RESTART}, blocking=True)
    assert projector.log.count((0x0F00, b"")) == 1

    # Its main board starts up again: the probe polls once it says what it shows (at once here).
    await hass.async_block_till_done(wait_background_tasks=True)
    assert projector.log.count((0x0801, b"")) > reads_before
    assert hass.states.get(MP).state == STATE_ON


async def test_restart_available_while_polls_fail(
    hass: HomeAssistant, loaded: MockConfigEntry, projector: FakeProjector
) -> None:
    projector.busy = True
    await loaded.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get(MP).state == STATE_UNAVAILABLE
    assert hass.states.get(RESTART).state != STATE_UNAVAILABLE


async def test_failing_restart_raises(hass: HomeAssistant, loaded: MockConfigEntry, projector: FakeProjector) -> None:
    projector.busy = True
    with pytest.raises(HomeAssistantError) as err:
        await hass.services.async_call("button", "press", {ATTR_ENTITY_ID: RESTART}, blocking=True)
    assert err.value.translation_key == "projector_busy"

    async def failing_connection(*args, **kwargs):
        raise BleakError("Failed to connect")

    with (
        patch("custom_components.sony_lspx_p1.client.establish_connection", failing_connection),
        pytest.raises(HomeAssistantError) as err,
    ):
        await hass.services.async_call("button", "press", {ATTR_ENTITY_ID: RESTART}, blocking=True)
    assert err.value.translation_key == "communication_error"


async def test_follows_the_adapter_or_proxy_that_sees_the_projector(
    hass: HomeAssistant, loaded: MockConfigEntry
) -> None:
    proxy_device = make_ble_device("AA:BB:CC:DD:EE:FF", "LSPXP1_1A2B", details={"source": "esphome-proxy"})
    async_get_advertisement_callback(hass)(make_service_info(proxy_device))
    await hass.async_block_till_done()
    assert loaded.runtime_data.client._ble_device is proxy_device


async def _choose_window_in_standby(hass: HomeAssistant) -> None:
    await hass.services.async_call("media_player", "turn_off", {ATTR_ENTITY_ID: MP}, blocking=True)
    await hass.services.async_call(
        "media_player", "select_source", {ATTR_ENTITY_ID: MP, "source": "Window"}, blocking=True
    )


async def test_source_chosen_in_standby_is_dropped_when_it_takes_too_long(
    hass: HomeAssistant, loaded: MockConfigEntry, projector: FakeProjector
) -> None:
    with patch("custom_components.sony_lspx_p1.coordinator.PENDING_SOURCE_TIMEOUT", -1):
        await _choose_window_in_standby(hass)
    await loaded.runtime_data.async_refresh()
    assert projector.power == 0x10
    assert projector.poster == 10  # not switched long after it was chosen


async def test_source_chosen_in_standby_that_fails_leaves_the_poll_alone(
    hass: HomeAssistant, loaded: MockConfigEntry, projector: FakeProjector, caplog: pytest.LogCaptureFixture
) -> None:
    await _choose_window_in_standby(hass)
    projector.rejections = {Op.SET_POSTER: ErrorCode.INVALID_ARGUMENT}
    await loaded.runtime_data.async_refresh()
    assert loaded.runtime_data.last_update_success
    assert hass.states.get(MP).state == STATE_ON
    assert projector.poster == 10
    assert "switching the source after power-on failed" in caplog.text


async def test_unreadable_firmware_version_leaves_the_device_alone(
    hass: HomeAssistant, config_entry: MockConfigEntry, projector: FakeProjector
) -> None:
    projector.rejections = {Op.GET_SOC_SOFTWARE_VERSION: ErrorCode.RUNTIME_ERROR}
    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    projector.volume = 50  # a poll with news (unchanged data does not notify the listeners)
    await config_entry.runtime_data.async_refresh()
    assert hass.states.get(MP).attributes["volume_level"] == 0.5
    (device,) = dr.async_entries_for_config_entry(dr.async_get(hass), config_entry.entry_id)
    assert device.sw_version is None
    assert config_entry.runtime_data.data.errors.keys() == {"software_version"}


PHONES = "sensor.lspx_p1_1a2b_smartphones_added"


@pytest.fixture
async def phones(hass: HomeAssistant, loaded: MockConfigEntry, projector: FakeProjector) -> str:
    """Two entries named Home Assistant, as after pairing again through another adapter; 0xB31D is in use.

    Returns the projector's device id.
    """
    projector.controllers = {0x6531: "iPhone", 0xB31D: "Home Assistant", 0x0C07: "Home Assistant"}
    projector.my_id = 0xB31D
    await loaded.runtime_data.async_refresh()
    await hass.async_block_till_done()
    (device,) = dr.async_entries_for_config_entry(dr.async_get(hass), loaded.entry_id)
    return device.id


async def _smartphone_action(hass: HomeAssistant, service: str, device_id: str, smartphone_id: int) -> None:
    await hass.services.async_call(
        DOMAIN, service, {"device_id": device_id, "smartphone_id": smartphone_id}, blocking=True
    )


async def test_smartphone_ids_attribute(hass: HomeAssistant, phones: str) -> None:
    assert hass.states.get(PHONES).attributes["smartphone_ids"] == {
        0x6531: "iPhone",
        0xB31D: "Home Assistant",
        0x0C07: "Home Assistant",
    }


async def test_remove_smartphone(hass: HomeAssistant, phones: str, projector: FakeProjector) -> None:
    await _smartphone_action(hass, "remove_smartphone", phones, 0x0C07)
    assert set(projector.controllers) == {0x6531, 0xB31D}
    # The sensors show the list read back at once, without waiting for the next poll.
    sensor = hass.states.get(PHONES)
    assert sensor.state == "2"
    assert sensor.attributes["smartphone_ids"] == {0x6531: "iPhone", 0xB31D: "Home Assistant"}
    assert hass.states.get("sensor.lspx_p1_1a2b_smartphone_names").state == "iPhone, Home Assistant"


async def test_block_and_allow_smartphone(hass: HomeAssistant, phones: str, projector: FakeProjector) -> None:
    await _smartphone_action(hass, "block_smartphone", phones, 0x6531)
    assert projector.blocked == {0x6531}
    assert hass.states.get(PHONES).attributes["blocked_smartphones"] == ["iPhone"]

    await _smartphone_action(hass, "allow_smartphone", phones, 0x6531)
    assert projector.blocked == set()
    assert hass.states.get(PHONES).attributes["blocked_smartphones"] == []


@pytest.mark.parametrize("service", ["remove_smartphone", "block_smartphone"])
async def test_refuses_to_cut_home_assistant_off(
    hass: HomeAssistant, phones: str, projector: FakeProjector, service: str
) -> None:
    with pytest.raises(ServiceValidationError) as err:
        await _smartphone_action(hass, service, phones, 0xB31D)
    assert err.value.translation_key == "own_smartphone"
    assert err.value.translation_placeholders == {"smartphone_id": str(0xB31D)}
    assert 0xB31D in projector.controllers
    assert projector.blocked == set()


async def test_refuses_unknown_smartphone(hass: HomeAssistant, phones: str, projector: FakeProjector) -> None:
    with pytest.raises(ServiceValidationError) as err:
        await _smartphone_action(hass, "remove_smartphone", phones, 0x4242)
    assert err.value.translation_key == "unknown_smartphone"
    assert len(projector.controllers) == 3


async def test_refuses_when_home_assistant_entry_unknown(
    hass: HomeAssistant, phones: str, projector: FakeProjector
) -> None:
    projector.my_id = None
    with pytest.raises(HomeAssistantError) as err:
        await _smartphone_action(hass, "remove_smartphone", phones, 0x0C07)
    assert err.value.translation_key == "own_smartphone_unknown"
    assert len(projector.controllers) == 3


async def test_failed_smartphone_change(hass: HomeAssistant, phones: str, projector: FakeProjector) -> None:
    projector.failing_bond_ops = {BondOp.DELETE_CONTROLLER}
    with pytest.raises(HomeAssistantError) as err:
        await _smartphone_action(hass, "remove_smartphone", phones, 0x0C07)
    assert err.value.translation_key == "smartphone_change_failed"
    assert err.value.translation_placeholders["smartphone_id"] == str(0x0C07)
    # Everything else keeps working.
    assert hass.states.get(PHONES).state == "3"
    assert hass.states.get(MP).state == STATE_ON
    await hass.services.async_call(
        "media_player", "volume_set", {ATTR_ENTITY_ID: MP, "volume_level": 0.2}, blocking=True
    )
    assert projector.volume == 20
    await hass.config_entries.async_entries(DOMAIN)[0].runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get(PHONES).state == "3"


async def test_smartphone_action_on_unconnected_projector(
    hass: HomeAssistant, phones: str, fake_connection: list[FakeBleakClient]
) -> None:
    for client in fake_connection:
        client.drop()
    with (
        patch("custom_components.sony_lspx_p1.client.establish_connection", side_effect=BleakError("out of range")),
        pytest.raises(HomeAssistantError) as err,
    ):
        await _smartphone_action(hass, "allow_smartphone", phones, 0x6531)
    assert err.value.translation_key == "communication_error"


async def test_smartphone_action_needs_a_loaded_projector(
    hass: HomeAssistant, phones: str, loaded: MockConfigEntry
) -> None:
    with pytest.raises(ServiceValidationError) as err:
        await _smartphone_action(hass, "remove_smartphone", "not-a-device", 0x0C07)
    assert err.value.translation_key == "invalid_device"

    assert await hass.config_entries.async_unload(loaded.entry_id)
    with pytest.raises(ServiceValidationError):
        await _smartphone_action(hass, "remove_smartphone", phones, 0x0C07)
    assert await hass.config_entries.async_setup(loaded.entry_id)  # the fixture unloads it again


# --- commands during a poll ------------------------------------------------------------------------------------
# A poll is many commands; one from an entity can land between two of them. The poll may have read the old value
# first, and it must not show that once the command is done. Real time: the fake projector delays a reply.


def _sent(projector: FakeProjector, op: Op) -> asyncio.Event:
    """An event set once the fake projector receives ``op``."""
    event = asyncio.Event()
    handle = projector.handle

    def spy(frame: bytes, encrypted: bool) -> bytes:
        if int.from_bytes(frame[:2], "big") == op:
            event.set()
        return handle(frame, encrypted)

    projector.handle = spy  # type: ignore[method-assign]
    return event


async def _poll_waiting_for(hass: HomeAssistant, projector: FakeProjector, op: Op):
    """Start a poll and return it once it waits for the reply to ``op``, which comes half a second later."""
    projector.reply_delays[op] = 0.5
    sent = _sent(projector, op)
    poll = hass.async_create_task(hass.config_entries.async_entries(DOMAIN)[0].runtime_data.async_refresh())
    await sent.wait()
    del projector.reply_delays[op]
    return poll


def _track(hass: HomeAssistant, entity_id: str, attribute: str | None = None) -> list[object]:
    """What ``entity_id`` shows (its state or an attribute) from now on, one entry per change."""
    seen: list[object] = []

    @callback
    def changed(event: Event[EventStateChangedData]) -> None:
        if (state := event.data["new_state"]) is not None:
            seen.append(state.state if attribute is None else state.attributes.get(attribute))

    async_track_state_change_event(hass, entity_id, changed)
    return seen


def _track_power(hass: HomeAssistant) -> list[tuple[str, object]]:
    """The media player's state and starting_up from now on, one entry per change."""
    seen: list[tuple[str, object]] = []

    @callback
    def changed(event: Event[EventStateChangedData]) -> None:
        if (state := event.data["new_state"]) is not None:
            seen.append((state.state, state.attributes.get("starting_up")))

    async_track_state_change_event(hass, MP, changed)
    return seen


@pytest.mark.parametrize("on", [False, True], ids=["off", "on"])
async def test_power_changed_during_a_poll_stays(
    hass: HomeAssistant, loaded: MockConfigEntry, projector: FakeProjector, on: bool
) -> None:
    if on:
        projector.power = 0
        await loaded.runtime_data.async_refresh()
    assert hass.states.get(MP).state == (STATE_OFF if on else STATE_ON)
    poll = await _poll_waiting_for(hass, projector, Op.GET_VOLUME)  # power already read
    seen = _track_power(hass)
    # The probe would see the main board up while the poll waits, and end the start-up.
    with patch("custom_components.sony_lspx_p1.coordinator.STARTUP_PROBE_INTERVAL", 30):
        await hass.services.async_call(
            "media_player", "turn_on" if on else "turn_off", {ATTR_ENTITY_ID: MP}, blocking=True
        )
        await poll
    assert projector.power == (0x10 if on else 0)
    # Written once, by the command: not back to what the poll read before it. Switched on, the start-up stays under
    # way: the poll began before it, so what it read may be from before.
    assert seen == [(STATE_ON, True) if on else (STATE_OFF, False)]
    assert loaded.runtime_data.starting_up is on


async def test_volume_set_during_a_poll_stays(
    hass: HomeAssistant, loaded: MockConfigEntry, projector: FakeProjector
) -> None:
    poll = await _poll_waiting_for(hass, projector, Op.GET_BRIGHTNESS)  # volume already read
    seen = _track(hass, MP, "volume_level")
    await hass.services.async_call(
        "media_player", "volume_set", {ATTR_ENTITY_ID: MP, "volume_level": 0.3}, blocking=True
    )
    await poll
    assert projector.volume == 30
    assert seen == [0.3]


async def test_source_switched_during_a_poll_stays(
    hass: HomeAssistant, loaded: MockConfigEntry, projector: FakeProjector
) -> None:
    await hass.services.async_call(
        "media_player", "select_source", {ATTR_ENTITY_ID: MP, "source": "Clock 2"}, blocking=True
    )
    poll = await _poll_waiting_for(hass, projector, Op.GET_BRIGHTNESS)  # what it shows already read
    seen = _track(hass, MP, "source")
    await hass.services.async_call(
        "media_player", "select_source", {ATTR_ENTITY_ID: MP, "source": "HDMI"}, blocking=True
    )
    await poll
    assert projector.app_state == 0x60
    assert seen == ["HDMI"]


async def test_both_overlapping_polls_keep_a_command(
    hass: HomeAssistant, loaded: MockConfigEntry, projector: FakeProjector
) -> None:
    coordinator = loaded.runtime_data
    first = await _poll_waiting_for(hass, projector, Op.GET_BRIGHTNESS)
    second = hass.async_create_task(coordinator.async_refresh())  # queued behind the first one's reads
    await asyncio.sleep(0)
    seen = _track(hass, MP, "volume_level")
    await hass.services.async_call(
        "media_player", "volume_set", {ATTR_ENTITY_ID: MP, "volume_level": 0.3}, blocking=True
    )
    await first
    await second
    assert seen == [0.3]
    assert coordinator._applied == []


async def test_failed_poll_keeps_a_command_and_forgets_it(
    hass: HomeAssistant, loaded: MockConfigEntry, projector: FakeProjector
) -> None:
    coordinator = loaded.runtime_data
    read_state = coordinator.client.read_state

    async def failing_read_state(previous, **kwargs):
        await read_state(previous, **kwargs)
        raise BleakError("link lost")

    with patch.object(coordinator.client, "read_state", failing_read_state):
        poll = await _poll_waiting_for(hass, projector, Op.GET_BRIGHTNESS)
        await hass.services.async_call(
            "media_player", "volume_set", {ATTR_ENTITY_ID: MP, "volume_level": 0.3}, blocking=True
        )
        await poll
    assert not coordinator.last_update_success
    assert coordinator.data.volume == 30
    assert coordinator._applied == []
    await coordinator.async_refresh()
    assert hass.states.get(MP).attributes["volume_level"] == 0.3


@pytest.mark.parametrize("during_a_poll", [False, True], ids=["between_polls", "during_a_poll"])
async def test_source_chosen_after_one_in_standby_wins(
    hass: HomeAssistant, loaded: MockConfigEntry, projector: FakeProjector, during_a_poll: bool
) -> None:
    await _choose_window_in_standby(hass)
    poll = await _poll_waiting_for(hass, projector, Op.GET_BRIGHTNESS) if during_a_poll else None
    await hass.services.async_call(
        "media_player", "select_source", {ATTR_ENTITY_ID: MP, "source": "HDMI"}, blocking=True
    )
    if poll is not None:
        await poll
    await loaded.runtime_data.async_refresh()
    assert projector.app_state == 0x60
    assert hass.states.get(MP).attributes["source"] == "HDMI"


async def test_source_chosen_in_standby_is_dropped_when_switched_off_while_waiting(
    hass: HomeAssistant, loaded: MockConfigEntry, projector: FakeProjector
) -> None:
    coordinator = loaded.runtime_data
    await _choose_window_in_standby(hass)
    async with coordinator._switching:  # a switch in flight, as from the weather poster
        poll = hass.async_create_task(coordinator.async_refresh())
        await asyncio.sleep(0.2)  # the poll has read everything and waits to switch
        turn_off = hass.async_create_task(
            hass.services.async_call("media_player", "turn_off", {ATTR_ENTITY_ID: MP}, blocking=True)
        )
        await asyncio.sleep(0.05)
    await poll
    await turn_off
    assert (projector.power, projector.poster) == (0, 10)


async def test_source_chosen_in_standby_lands_in_the_order_it_finished(
    hass: HomeAssistant, loaded: MockConfigEntry, projector: FakeProjector
) -> None:
    """A poll that switches to the source chosen in standby, after a command it replays, shows what it switched to."""
    coordinator = loaded.runtime_data
    await _choose_window_in_standby(hass)
    poll = await _poll_waiting_for(hass, projector, Op.GET_BRIGHTNESS)
    await hass.services.async_call(
        "media_player", "volume_set", {ATTR_ENTITY_ID: MP, "volume_level": 0.3}, blocking=True
    )
    await poll
    assert (projector.app_state, projector.poster, projector.volume) == (0x10, 6, 30)
    assert hass.states.get(MP).attributes["source"] == "Window"
    assert hass.states.get(MP).attributes["volume_level"] == 0.3
    assert coordinator._pending_source is None


async def test_source_chosen_in_standby_is_forgotten_when_switching_on_fails(
    hass: HomeAssistant, loaded: MockConfigEntry, projector: FakeProjector
) -> None:
    await hass.services.async_call("media_player", "turn_off", {ATTR_ENTITY_ID: MP}, blocking=True)
    projector.rejections = {Op.SET_POWER: ErrorCode.INVALID_ARGUMENT}
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            "media_player", "select_source", {ATTR_ENTITY_ID: MP, "source": "Window"}, blocking=True
        )
    projector.rejections, projector.power = {}, 0x10  # switched on later by its own button
    await loaded.runtime_data.async_refresh()
    assert hass.states.get(MP).state == STATE_ON
    assert projector.poster == 10  # not the Window chosen before


async def test_unload_cuts_a_source_switch_short(
    hass: HomeAssistant, config_entry: MockConfigEntry, projector: FakeProjector
) -> None:
    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    await hass.services.async_call(
        "media_player", "select_source", {ATTR_ENTITY_ID: MP, "source": "Clock 2"}, blocking=True
    )
    projector.reply_delays[Op.SET_NET_TOPOLOGY] = 1.0  # a switch step answers only once it is done
    sent = _sent(projector, Op.SET_NET_TOPOLOGY)
    switch = hass.async_create_task(
        hass.services.async_call("media_player", "select_source", {ATTR_ENTITY_ID: MP, "source": "HDMI"}, blocking=True)
    )
    await sent.wait()
    async with asyncio.timeout(0.5):  # not the whole wait for the reply
        assert await hass.config_entries.async_unload(config_entry.entry_id)
    with pytest.raises(HomeAssistantError):
        await switch
    await asyncio.sleep(1.0)  # the fake projector's late reply, into a closed link
