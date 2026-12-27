"""Shared fixtures."""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncGenerator, Callable, Generator
from unittest.mock import PropertyMock, patch

import pytest
from bleak.backends.device import BLEDevice
from bleak.backends.scanner import AdvertisementData
from homeassistant.components.bluetooth import BluetoothServiceInfoBleak
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_ADDRESS
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.sony_lspx_p1.client import make_ble_device
from custom_components.sony_lspx_p1.const import DOMAIN

from .fake_projector import FakeBleakClient, FakeProjector

ADDRESS = "AA:BB:CC:DD:EE:FF"
NAME = "LSPXP1_1A2B"

# What `pytest -n auto` means here. Every worker also drives its own headless Chrome for the card tests, so one
# per core overloads a laptop, the more so when several checkouts run the tests at once.
AUTO_WORKERS = 2


@pytest.hookimpl(optionalhook=True)
def pytest_xdist_auto_num_workers() -> int | None:
    """Cap `-n auto` (and `-n logical`); `-n 6` or PYTEST_XDIST_AUTO_NUM_WORKERS ask for more."""
    # With the variable set, xdist's own hook reads it (and warns about a value that is not a number).
    return None if os.environ.get("PYTEST_XDIST_AUTO_NUM_WORKERS") else AUTO_WORKERS


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations: None) -> None:
    """Load the integration from custom_components."""


@pytest.fixture(autouse=True)
def fast_pairing_retries() -> Generator[None]:
    with (
        patch("custom_components.sony_lspx_p1.client.PAIRING_RETRY_DELAY", 0),
        patch("custom_components.sony_lspx_p1.client.UNPAIR_SETTLE", 0),
        patch("custom_components.sony_lspx_p1.client.STOP_APP_SETTLE", 0),
        patch("custom_components.sony_lspx_p1.coordinator.WARMUP_RETRY_DELAY", 0),
        # Real time, kept short: the fake projector answers at once.
        patch("custom_components.sony_lspx_p1.coordinator.STARTUP_PROBE_INTERVAL", 0.01),
    ):
        yield


@pytest.fixture(autouse=True)
def no_bluez_bonds() -> Generator[None]:
    """Keep the test machine's own BlueZ out of pairing: no bond held (tests that need one patch these again)."""

    async def none(address: str) -> list[str]:
        return []

    with (
        patch("custom_components.sony_lspx_p1.client.bluez_bonds", none),
        patch("custom_components.sony_lspx_p1.client.remove_bluez_bonds", none),
    ):
        yield


@pytest.fixture
def no_retry_delay() -> Generator[None]:
    """No waits between a poll's reads of the power: a rejected one is tried three times, 1.5 s apart."""
    with patch("custom_components.sony_lspx_p1.client.TRANSITION_RETRY_DELAY", 0):
        yield


@pytest.fixture
def ble_device() -> BLEDevice:
    return make_ble_device(ADDRESS, NAME)


async def until(condition: Callable[[], bool]) -> None:
    """Let the event loop run until ``condition`` holds (real time: a slow runner may take longer, up to 5 s)."""
    async with asyncio.timeout(5):
        while not condition():  # noqa: ASYNC110 - the fake projector offers nothing to wait on
            await asyncio.sleep(0.005)


def make_service_info(
    ble_device: BLEDevice, name: str = NAME, service_uuids: list[str] | None = None, rssi: int = -60
) -> BluetoothServiceInfoBleak:
    if service_uuids is None:
        service_uuids = ["000000ee-0000-1000-8000-00805f9b34fb"]
    adv = AdvertisementData(
        local_name=name,
        manufacturer_data={0x012D: bytes.fromhex("ee005ab8446b2a0fe1c55a6d871f00")},
        service_data={},
        service_uuids=service_uuids,
        tx_power=None,
        rssi=rssi,
        platform_data=(),
    )
    return BluetoothServiceInfoBleak(
        name=name,
        address=ADDRESS,
        rssi=rssi,
        manufacturer_data=adv.manufacturer_data,
        service_data={},
        service_uuids=adv.service_uuids,
        source="local",
        device=ble_device,
        advertisement=adv,
        connectable=True,
        time=0,
        tx_power=None,
    )


@pytest.fixture
def service_info(ble_device: BLEDevice) -> BluetoothServiceInfoBleak:
    return make_service_info(ble_device)


@pytest.fixture
def projector() -> FakeProjector:
    return FakeProjector()


@pytest.fixture
def fake_connection(projector: FakeProjector) -> Generator[list[FakeBleakClient]]:
    """Make establish_connection return fake clients bound to ``projector``."""
    clients: list[FakeBleakClient] = []

    async def establish_connection(client_class, device, name, disconnected_callback=None, **kwargs):
        client = FakeBleakClient(
            projector,
            disconnected_callback=disconnected_callback,
            use_services_cache=kwargs.get("use_services_cache", True),
        )
        clients.append(client)
        return client

    with patch("custom_components.sony_lspx_p1.client.establish_connection", establish_connection):
        yield clients


@pytest.fixture
def mock_ble_lookup(ble_device: BLEDevice) -> Generator[None]:
    with (
        patch("homeassistant.components.bluetooth.async_ble_device_from_address", return_value=ble_device),
        patch("custom_components.sony_lspx_p1.config_flow.async_ble_device_from_address", return_value=ble_device),
    ):
        yield


@pytest.fixture
def entity_registry_enabled_by_default() -> Generator[None]:
    """Every entity enabled when added, as if the user had enabled those disabled by default (named as in Home
    Assistant's own tests)."""
    with patch(
        "homeassistant.helpers.entity.Entity.entity_registry_enabled_default",
        new_callable=PropertyMock,
        return_value=True,
    ):
        yield


@pytest.fixture
def config_entry() -> MockConfigEntry:
    return MockConfigEntry(domain=DOMAIN, unique_id=ADDRESS, data={CONF_ADDRESS: ADDRESS}, title="LSPX-P1 1A2B")


@pytest.fixture
async def loaded(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mock_bluetooth: None,
    mock_ble_lookup: None,
    fake_connection: list[FakeBleakClient],
) -> AsyncGenerator[MockConfigEntry]:
    """The integration set up with ``projector``, and unloaded after the test (which may have unloaded it itself).

    It asks for the Bluetooth fixtures itself: a test's own usefixtures could otherwise set it up before a module's.
    """
    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    assert config_entry.state is ConfigEntryState.LOADED
    yield config_entry
    assert await hass.config_entries.async_unload(config_entry.entry_id)
    await hass.async_block_till_done()
