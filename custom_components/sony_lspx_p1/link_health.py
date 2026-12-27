"""What the polls say of the link to the projector, kept from poll to poll: the Connection sensor's status, the repair
issues, and when to ask for pairing again.

The coordinator tells how each poll went (and of every connection the projector rejected) and raises the errors. A poll
that was rejected or timed out has its status here; what any other failed poll means is worked out in link_status.py.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from datetime import datetime

from homeassistant.components import bluetooth
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util

from .bluez_agent import bluez_bonds
from .client import LINK_DROPS_BEFORE_REMOVAL, LSPXClient, describe_error
from .const import DOMAIN
from .link_status import LOW_BATTERY, LinkStatus, Observation, classify
from .protocol import Battery, ChargeState

_LOGGER = logging.getLogger(__name__)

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


class LinkHealth:
    """Counts what goes wrong with the link, and says so in the status and the repair issues.

    ``battery`` returns the battery as last read; ``on_change`` is called, once the poll has ended, when the status or
    its error changed.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        client: LSPXClient,
        *,
        battery: Callable[[], Battery | None],
        on_change: Callable[[], None],
    ) -> None:
        self._hass = hass
        self._entry = entry
        self._client = client
        self._battery = battery
        self._on_change = on_change
        # The connection sensor's status (None until the first poll ends), since when, and the last poll's error.
        self.status: LinkStatus | None = None
        self.status_since: datetime | None = None
        self.error: str | None = None
        # Polls in a row that timed out with 0xC0. Other failures (out of range, connection errors) say
        # nothing about the link and leave it as is; only a successful poll resets it.
        self._busy_polls = 0
        # Connections in a row the projector rejected (see REJECTIONS_BEFORE_REAUTH).
        self._rejections = 0
        self._stale_bond_polls = 0  # in a row (see STALE_BOND_POLLS_BEFORE_REAUTH)
        # Since when (event loop time) the status has been one of UNREACHABLE_ISSUES, whichever: None while it is not.
        self._unreachable_since: float | None = None
        self._stuck_issue_id = f"projector_stuck_{entry.entry_id}"
        self._unreachable_issue_id = f"projector_unreachable_{entry.entry_id}"
        # The last advertisement any adapter or proxy passed on (Home Assistant forgets a device that goes quiet):
        # MONOTONIC_TIME and dBm.
        self._last_heard: tuple[float, int] | None = None
        self._poll_began_heard_clock = 0.0  # MONOTONIC_TIME when the poll in flight began
        # Shutting down: a poll still in flight must not raise an issue or ask to pair again for a gone entry.
        self._closing = False

    # --- how a poll went ------------------------------------------------------------------------------------------

    def poll_began(self) -> None:
        self._poll_began_heard_clock = bluetooth.MONOTONIC_TIME()
        self._note_heard()

    def poll_succeeded(self, *, power_read: bool) -> None:
        """The poll reached the projector; ``power_read`` unless it kept the last power (starting up), which is no sign
        of an answer."""
        self._rejections = 0
        self._stale_bond_polls = 0
        self._set_status(LinkStatus.OK)
        if power_read and self._busy_polls:
            self._busy_polls = 0
            ir.async_delete_issue(self._hass, DOMAIN, self._stuck_issue_id)

    def poll_not_heard(self) -> None:
        """No adapter or proxy that can connect hears the projector, so the poll had nothing to connect to."""
        self._stale_bond_polls = 0
        self._set_status(
            classify(self._observe(connect_failed=True)), "no adapter or proxy that can connect hears it lately"
        )

    def poll_rejected(self, err: Exception) -> bool:
        """The projector rejected Home Assistant; whether it is time to ask for pairing again."""
        self._stale_bond_polls = 0
        self._set_status(LinkStatus.NOT_PAIRED, err)
        return self.count_rejection() and not self._closing

    def poll_timed_out(self, err: Exception) -> None:
        """The projector was busy (0xC0): connected, but it did not answer."""
        self._stale_bond_polls = 0
        self._set_status(LinkStatus.NOT_RESPONDING, err)
        self._busy_polls += 1
        if self._busy_polls == STUCK_POLLS_BEFORE_ISSUE and not self._closing:
            ir.async_create_issue(
                self._hass,
                DOMAIN,
                self._stuck_issue_id,
                is_fixable=True,  # by trying Restart (repairs.py), with RESET as the fallback
                severity=ir.IssueSeverity.WARNING,
                translation_key="projector_stuck",
                translation_placeholders={"name": self._entry.title},
                data={"entry_id": self._entry.entry_id},
            )

    async def poll_failed(self, err: Exception) -> bool:
        """The poll failed in any other way; whether it is time to ask for pairing again."""
        # Every try dropped as it was made, while BlueZ holds a bond: the projector forgot it (its entry deleted
        # in Sony's app), and pairing again removes it (client.STALE_BLUEZ_BOND_ATTEMPT). Which adapter or proxy
        # the tries went through is not checked: the text matched is BlueZ's (ESPHome proxies word theirs
        # differently), so they went through this host's adapter.
        # Read before awaiting: a command may connect meanwhile and reset them.
        client = self._client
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
        self._set_status(classify(seen), err)
        if self._stale_bond_polls >= STALE_BOND_POLLS_BEFORE_REAUTH and not self._closing:
            self._stale_bond_polls = 0
            return True
        return False

    def count_rejection(self) -> bool:
        """Count a connection the projector rejected; whether it is time to ask for pairing again.

        Only a successful poll starts the count again: a command that succeeds says less (see the coordinator's
        ``power_read_at``).
        """
        self._rejections += 1
        _LOGGER.debug(
            "%s: the projector rejected Home Assistant (%d of %d connections in a row before asking to pair again)",
            self._client.address,
            self._rejections,
            REJECTIONS_BEFORE_REAUTH,
        )
        return self._rejections >= REJECTIONS_BEFORE_REAUTH

    def close(self) -> None:
        """The entry unloads: take the issues back and raise no more."""
        self._closing = True
        ir.async_delete_issue(self._hass, DOMAIN, self._stuck_issue_id)
        ir.async_delete_issue(self._hass, DOMAIN, self._unreachable_issue_id)

    # --- the status -----------------------------------------------------------------------------------------------

    def _note_heard(self) -> None:
        """Keep when the projector was last heard and how strongly, by an adapter or proxy that can connect (a passive
        one hearing it says nothing about whether Home Assistant could connect): Home Assistant forgets it soon after
        it goes quiet, maybe before a poll fails."""
        if (last := bluetooth.async_last_service_info(self._hass, self._client.address, connectable=True)) is not None:
            self._last_heard = (last.time, last.rssi)

    def _observe(self, **seen: bool) -> Observation:
        """What a failed poll saw, with when the projector was last heard and how strongly."""
        self._note_heard()
        battery = self._battery()
        return Observation(
            heard_ago=max(0.0, self._poll_began_heard_clock - self._last_heard[0]) if self._last_heard else None,
            last_signal=self._last_heard[1] if self._last_heard else None,
            battery_low=battery is not None
            and battery.level <= LOW_BATTERY
            and battery.charge_state == ChargeState.ON_BATTERY,
            **seen,
        )

    def _set_status(self, status: LinkStatus, error: BaseException | str | None = None) -> None:
        """Keep the connection sensor's status and error, and the repair issue that goes with a lasting status."""
        if self._closing:
            return
        now = asyncio.get_running_loop().time()
        text = describe_error(error) if isinstance(error, BaseException) else error
        if (status, text) != (self.status, self.error):
            if status != self.status:
                _LOGGER.debug("%s: connection status %s (%s)", self._client.address, status, text)
                self.status_since = dt_util.utcnow()
            self.status, self.error = status, text
            # Failed polls in a row notify no listeners: the sensor is told here (once this poll has ended).
            self._hass.loop.call_soon(self._on_change)
        issue = UNREACHABLE_ISSUES.get(status)
        battery = self._battery()
        if status == LinkStatus.IN_USE_ELSEWHERE and (
            battery is None or battery.charge_state == ChargeState.ON_BATTERY
        ):
            issue = None
        if issue is None:
            self._unreachable_since = None
            ir.async_delete_issue(self._hass, DOMAIN, self._unreachable_issue_id)
            return
        if self._unreachable_since is None:
            self._unreachable_since = now
        # Updated on every poll past the threshold, so its text follows the status at once.
        if now - self._unreachable_since >= UNREACHABLE_ISSUE_AFTER:
            ir.async_create_issue(
                self._hass,
                DOMAIN,
                self._unreachable_issue_id,
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key=issue,
                translation_placeholders={"name": self._entry.title},
            )
