"""What each way of using the link leaves behind: how often a command goes out, on how many connections, whether the
link is dropped and when the idle disconnect is planned."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Awaitable, Callable

import pytest
from bleak.backends.device import BLEDevice
from bleak.exc import BleakError

from custom_components.sony_lspx_p1 import client as client_module
from custom_components.sony_lspx_p1.client import LSPXClient, NotPairedError, ProjectorBusyError
from custom_components.sony_lspx_p1.protocol import (
    CHAR_BOND_CONTROL,
    CHAR_BONDED_LIST,
    CHAR_COMMAND,
    RESULT_NAK,
    BondCommandFailed,
    BondOp,
    CommandRejected,
    ErrorCode,
    Op,
    ProtocolError,
)

from .fake_projector import FakeBleakClient, FakeProjector

LINGER = 50.0

# Every operation on a secured link that leaves it open for a while: how to run it, and the characteristic it uses.
OPERATIONS: dict[str, tuple[Callable[[LSPXClient], Awaitable[object]], str]] = {
    "command": (lambda c: c.command(Op.GET_VOLUME, linger=LINGER), CHAR_COMMAND),
    "bond_command": (lambda c: c.bond_command(BondOp.GET_PIN_CODE_FLAG, linger=LINGER), CHAR_BOND_CONTROL),
    "read_controllers": (lambda c: c.read_controllers(linger=LINGER), CHAR_BONDED_LIST),
}
each_operation = pytest.mark.parametrize(("run", "char"), OPERATIONS.values(), ids=OPERATIONS)


@pytest.fixture(autouse=True)
def no_wait_for_copies(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(client_module, "DUPLICATE_WINDOW", 0)


@pytest.fixture
async def client(ble_device: BLEDevice, fake_connection: list[FakeBleakClient]) -> AsyncGenerator[LSPXClient]:
    client = LSPXClient(ble_device)  # with its idle disconnect
    yield client
    await client.disconnect()


@pytest.fixture
def drops(client: LSPXClient, monkeypatch: pytest.MonkeyPatch) -> list[tuple[bool, bool]]:
    """For each link the client drops: whether it held the lock, and whether a disconnect was planned already."""
    seen: list[tuple[bool, bool]] = []
    disconnect = FakeBleakClient.disconnect

    async def watched(self: FakeBleakClient) -> bool:
        seen.append((client._lock.locked(), client._idle_handle is not None))
        return await disconnect(self)

    monkeypatch.setattr(FakeBleakClient, "disconnect", watched)
    return seen


def answer(projector: FakeProjector, monkeypatch: pytest.MonkeyPatch, *codes: int) -> None:
    """Reject the next commands with ``codes``, one each; then answer as usual."""
    left, handle = list(codes), projector.handle

    def rejecting(frame: bytes, encrypted: bool) -> bytes:
        if not left:
            return handle(frame, encrypted)
        projector.log.append((int.from_bytes(frame[:2], "big"), frame[2:]))
        return bytes([RESULT_NAK]) + frame[:2] + bytes([left.pop(0)])

    monkeypatch.setattr(projector, "handle", rejecting)


def on_gatt(monkeypatch: pytest.MonkeyPatch, char: str, act: Callable[[], Awaitable[None]]) -> None:
    """Have reads and writes of ``char`` do ``act`` first (to raise or hang)."""
    read, write = FakeBleakClient.read_gatt_char, FakeBleakClient.write_gatt_char

    async def read_gatt_char(self: FakeBleakClient, uuid: str) -> bytearray:
        if uuid == char:
            await act()
        return await read(self, uuid)

    async def write_gatt_char(self: FakeBleakClient, uuid: str, data: bytes, response: bool = True) -> None:
        if uuid == char:
            await act()
        await write(self, uuid, data, response)

    monkeypatch.setattr(FakeBleakClient, "read_gatt_char", read_gatt_char)
    monkeypatch.setattr(FakeBleakClient, "write_gatt_char", write_gatt_char)


async def cancel_when(entered: asyncio.Event, operation: Awaitable[object]) -> None:
    task = asyncio.ensure_future(operation)
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


def hang() -> tuple[asyncio.Event, Callable[..., Awaitable[None]]]:
    entered = asyncio.Event()

    async def act(*_args: object, **_kwargs: object) -> None:
        entered.set()
        await asyncio.Event().wait()

    return entered, act


def assert_disconnect_planned(client: LSPXClient) -> None:
    assert not client._lock.locked()
    assert client._idle_handle is not None
    assert LINGER - 10 < client._idle_deadline - asyncio.get_running_loop().time() <= LINGER


def ops(projector: FakeProjector) -> list[int]:
    return [op for op, _payload in projector.log]


# --- command, bond_command and read_controllers -------------------------------------------------------------------


@each_operation
async def test_done(client: LSPXClient, drops: list, run: Callable[[LSPXClient], Awaitable[object]], char: str) -> None:
    await run(client)
    assert client.is_connected
    assert drops == []
    assert_disconnect_planned(client)


@each_operation
async def test_no_connection(
    client: LSPXClient,
    drops: list,
    monkeypatch: pytest.MonkeyPatch,
    run: Callable[[LSPXClient], Awaitable[object]],
    char: str,
) -> None:
    async def unreachable(*_args: object, **_kwargs: object) -> None:
        raise BleakError("out of range")

    monkeypatch.setattr(client_module, "establish_connection", unreachable)
    with pytest.raises(BleakError, match="out of range"):
        await run(client)
    assert not client.is_connected
    assert drops == []
    assert_disconnect_planned(client)


@pytest.mark.parametrize("error", [BleakError("write failed"), TimeoutError("no answer")], ids=["bleak", "timeout"])
@each_operation
async def test_link_fails(
    client: LSPXClient,
    *,
    drops: list,
    fake_connection: list[FakeBleakClient],
    monkeypatch: pytest.MonkeyPatch,
    run: Callable[[LSPXClient], Awaitable[object]],
    char: str,
    error: Exception,
) -> None:
    async def fail() -> None:
        raise error

    with monkeypatch.context() as patched:
        on_gatt(patched, char, fail)
        with pytest.raises(type(error)) as raised:
            await run(client)
    assert raised.value is error
    assert not client.is_connected
    assert not fake_connection[0].connected
    assert drops == [(True, False)]  # dropped before anyone else gets the link, then the disconnect is planned
    assert_disconnect_planned(client)
    await run(client)  # on a new link
    assert len(fake_connection) == 2


@each_operation
async def test_refused_or_unreadable_answer_keeps_the_link(
    client: LSPXClient,
    *,
    drops: list,
    projector: FakeProjector,
    monkeypatch: pytest.MonkeyPatch,
    run: Callable[[LSPXClient], Awaitable[object]],
    char: str,
) -> None:
    def unreadable(_data: bytes) -> None:
        raise ProtocolError("unreadable list")

    projector.rejections = {Op.GET_VOLUME: ErrorCode.INVALID_ARGUMENT}
    projector.failing_bond_ops = {BondOp.GET_PIN_CODE_FLAG}
    monkeypatch.setattr(client_module, "decode_controllers", unreadable)
    with pytest.raises((CommandRejected, BondCommandFailed, ProtocolError)):
        await run(client)
    assert client.is_connected
    assert drops == []
    assert_disconnect_planned(client)


@each_operation
async def test_cancelled_while_running_keeps_the_link(
    client: LSPXClient,
    drops: list,
    monkeypatch: pytest.MonkeyPatch,
    run: Callable[[LSPXClient], Awaitable[object]],
    char: str,
) -> None:
    entered, act = hang()
    on_gatt(monkeypatch, char, act)
    await cancel_when(entered, run(client))
    assert client.is_connected
    assert drops == []
    assert_disconnect_planned(client)


@each_operation
async def test_cancelled_while_securing_keeps_the_link(
    client: LSPXClient,
    drops: list,
    monkeypatch: pytest.MonkeyPatch,
    run: Callable[[LSPXClient], Awaitable[object]],
    char: str,
) -> None:
    entered, act = hang()
    monkeypatch.setattr(client, "_secure", act)
    await cancel_when(entered, run(client))
    assert client.is_connected
    assert drops == []
    assert_disconnect_planned(client)


# --- answers to a command ------------------------------------------------------------------------------------------


async def test_command_denied_once_secures_the_link_and_goes_out_again(
    client: LSPXClient,
    drops: list,
    projector: FakeProjector,
    fake_connection: list[FakeBleakClient],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    answer(projector, monkeypatch, ErrorCode.ACCESS_DENIED)
    assert await client.command(Op.GET_VOLUME, linger=LINGER) == b"\x43"
    assert ops(projector) == [Op.GET_VOLUME] * 2
    assert [link.probe_reads for link in fake_connection] == [2]
    assert drops == []
    assert_disconnect_planned(client)


async def test_command_denied_once_goes_out_again_as_it_was(
    client: LSPXClient, projector: FakeProjector, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With its payload, its own reply timeout and the rejections it expects."""
    monkeypatch.setattr(client_module, "REPLY_TIMEOUT", 0.01)
    projector.reply_delays = {Op.SET_VOLUME: 0.1}
    answer(projector, monkeypatch, ErrorCode.ACCESS_DENIED)
    await client.command(Op.SET_VOLUME, b"\x1e", reply_timeout=5)
    assert projector.log == [(Op.SET_VOLUME, b"\x1e")] * 2
    assert projector.volume == 30

    projector.reply_delays = {}
    answer(projector, monkeypatch, ErrorCode.ACCESS_DENIED, ErrorCode.TIMEOUT)
    with pytest.raises(ProjectorBusyError):
        await client.command(Op.GET_VOLUME, reply_timeout=5, expected=(ErrorCode.TIMEOUT,))
    assert client.stats.expected_rejections == {"TIMEOUT": 1}


async def test_command_denied_twice_drops_the_link(
    client: LSPXClient,
    *,
    drops: list,
    projector: FakeProjector,
    fake_connection: list[FakeBleakClient],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    connected: list[bool] = []

    async def host_view(link: FakeBleakClient) -> None:
        connected.append(link.is_connected)

    caplog.set_level("DEBUG", client_module.__name__)
    monkeypatch.setattr(client_module, "bluez_state", host_view)
    answer(projector, monkeypatch, ErrorCode.ACCESS_DENIED, ErrorCode.ACCESS_DENIED)
    with pytest.raises(NotPairedError, match="pair again") as raised:
        await client.command(Op.GET_VOLUME, linger=LINGER)
    assert isinstance(raised.value.__cause__, CommandRejected)
    assert ops(projector) == [Op.GET_VOLUME] * 2
    assert [link.probe_reads for link in fake_connection] == [2]
    assert connected == [True]  # asked while the link is still there
    assert not client.is_connected
    assert drops == [(True, False)]
    assert_disconnect_planned(client)


@pytest.mark.parametrize("codes", [(ErrorCode.TIMEOUT,), (ErrorCode.ACCESS_DENIED, ErrorCode.TIMEOUT)])
async def test_command_to_a_busy_projector_keeps_the_link(
    client: LSPXClient,
    drops: list,
    projector: FakeProjector,
    monkeypatch: pytest.MonkeyPatch,
    codes: tuple[int, ...],
) -> None:
    answer(projector, monkeypatch, *codes)
    with pytest.raises(ProjectorBusyError) as raised:
        await client.command(Op.GET_VOLUME, linger=LINGER)
    assert isinstance(raised.value.__cause__, CommandRejected)
    assert ops(projector) == [Op.GET_VOLUME] * len(codes)
    assert client.is_connected
    assert drops == []
    assert_disconnect_planned(client)


# --- reboot: always drops the link, and plans no disconnect --------------------------------------------------------


@pytest.mark.parametrize(
    ("drops_link", "outcome"), [(True, "link dropped"), (False, "acknowledged")], ids=["link_lost", "acknowledged"]
)
@pytest.mark.parametrize("codes", [(), (ErrorCode.ACCESS_DENIED,)], ids=["accepted", "denied_once"])
async def test_reboot_done(
    client: LSPXClient,
    *,
    projector: FakeProjector,
    fake_connection: list[FakeBleakClient],
    monkeypatch: pytest.MonkeyPatch,
    codes: tuple[int, ...],
    drops_link: bool,
    outcome: str,
) -> None:
    projector.reboot_drops_link = drops_link
    answer(projector, monkeypatch, *codes)
    assert await client.reboot() == outcome
    assert ops(projector) == [Op.REBOOT] * (len(codes) + 1)
    assert [link.probe_reads for link in fake_connection] == [len(codes) + 1]
    assert not client.is_connected
    assert not fake_connection[0].connected
    assert client._idle_handle is None


@pytest.mark.parametrize(
    ("codes", "error"),
    [
        ((ErrorCode.ACCESS_DENIED, ErrorCode.ACCESS_DENIED), NotPairedError),
        ((ErrorCode.TIMEOUT,), ProjectorBusyError),
        ((ErrorCode.ACCESS_DENIED, ErrorCode.TIMEOUT), ProjectorBusyError),
        ((ErrorCode.UNKNOWN_COMMAND,), CommandRejected),
        ((ErrorCode.ACCESS_DENIED, ErrorCode.UNKNOWN_COMMAND), CommandRejected),
    ],
    ids=["denied_twice", "timeout", "denied_then_timeout", "rejected", "denied_then_rejected"],
)
async def test_reboot_refused(
    client: LSPXClient,
    *,
    drops: list,
    projector: FakeProjector,
    fake_connection: list[FakeBleakClient],
    monkeypatch: pytest.MonkeyPatch,
    codes: tuple[int, ...],
    error: type[Exception],
) -> None:
    answer(projector, monkeypatch, *codes)
    with pytest.raises(error):
        await client.reboot()
    assert ops(projector) == [Op.REBOOT] * len(codes)
    assert [link.probe_reads for link in fake_connection] == [len(codes)]
    assert not client.is_connected
    assert drops == [(True, False)]
    assert client._idle_handle is None


async def test_reboot_that_cannot_be_written_fails(
    client: LSPXClient, drops: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The link is still there, so the projector did not restart."""

    async def fail() -> None:
        raise BleakError("write refused")

    on_gatt(monkeypatch, CHAR_COMMAND, fail)
    with pytest.raises(BleakError, match="write refused"):
        await client.reboot()
    assert drops == [(True, False)]
    assert client._idle_handle is None


async def test_reboot_cancelled_drops_the_link(
    client: LSPXClient, drops: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    entered, act = hang()
    on_gatt(monkeypatch, CHAR_COMMAND, act)
    await cancel_when(entered, client.reboot())
    assert not client.is_connected
    assert drops == [(True, False)]
    assert client._idle_handle is None


async def test_reboot_cancelled_while_securing_drops_the_link(
    client: LSPXClient, drops: list, projector: FakeProjector, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No idle disconnect is planned, so the link would stay open, and the projector serves only one."""
    entered, act = hang()
    monkeypatch.setattr(client, "_secure", act)
    await cancel_when(entered, client.reboot())
    assert ops(projector) == []
    assert not client.is_connected
    assert drops == [(True, False)]
    assert client._idle_handle is None


async def test_reboot_cancelled_while_connecting_leaves_no_link(
    client: LSPXClient, drops: list, fake_connection: list[FakeBleakClient], monkeypatch: pytest.MonkeyPatch
) -> None:
    entered, act = hang()
    monkeypatch.setattr(FakeBleakClient, "start_notify", act)
    await cancel_when(entered, client.reboot())
    assert not client.is_connected
    assert not fake_connection[0].connected
    assert drops == [(True, False)]
    assert client._idle_handle is None
