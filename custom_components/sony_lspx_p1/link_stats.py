"""What the client records of its link, as it happens: for diagnostics, and for the Connection sensor's status."""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from .errors import describe_error
from .protocol import BondCommandFailed, CommandRejected, ErrorCode


def now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


@dataclass
class ConnectOutcome:
    """How one connection went, made or tried: a new one for each, so a reference kept stays that connection's."""

    failed: bool = False  # no link came of it (not: a link that failed afterwards, as in service discovery)
    out_of_slots: bool = False  # for want of a free connection slot on any adapter or proxy that hears the projector
    tries_failed: int = 0
    drops: int = 0  # tries whose link dropped as it was made (included in tries_failed)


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
        self.last_tunnel_request = {"at": now_iso(), "request": label, "seconds": round(seconds, 2)}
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
            "at": now_iso(),
            "command": label,
            "seconds": round(seconds, 2),
            "error": describe_error(err),
        }

    def _note_reply(self, label: str, seconds: float, err: Exception | None, *, switch: bool) -> None:
        slowest = self.slowest_switch_reply if switch else self.slowest_reply
        if slowest is not None and seconds <= slowest["seconds"]:
            return
        reply = {"command": label, "seconds": round(seconds, 2), "at": now_iso()}
        if err is not None:
            reply["error"] = describe_error(err)
        if switch:
            self.slowest_switch_reply = reply
        else:
            self.slowest_reply = reply

    def attempt_failed(self, seconds: float, err: Exception) -> None:
        self.failed_attempts += 1
        self.last_failed_attempt = {"at": now_iso(), "seconds": round(seconds, 1), "error": describe_error(err)}

    def as_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


def _rejection_key(err: CommandRejected | BondCommandFailed) -> str:
    if isinstance(err, BondCommandFailed):
        return f"bonding result {err.result}"
    try:
        return ErrorCode(err.code).name
    except ValueError:
        return f"0x{err.code:02x}"
