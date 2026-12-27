"""What can go wrong between the client and the projector, beyond the protocol's own errors (protocol.py)."""

from __future__ import annotations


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


def describe_error(err: BaseException) -> str:
    """Readable text for an exception whose message may be empty (e.g. TimeoutError)."""
    text = str(err).strip()
    return f"{type(err).__name__}: {text}" if text else type(err).__name__
