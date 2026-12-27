"""The dashboard card in a real browser, without Home Assistant.

tests/card/harness.html loads the card with a fake `hass` and fake timers; these tests drive it
from headless Chrome over the DevTools protocol (on a pipe, so no ports). Skipped when no Chrome
is found (set CHROME=/path/to/chrome; tools/screenshots/capture.py's find_chrome() looks for one).
"""

from __future__ import annotations

import fcntl
import importlib.util
import itertools
import json
import os
import select
import shutil
import subprocess
import sys
import tempfile
import time
import warnings
from collections.abc import Generator
from pathlib import Path
from typing import Any

import pytest

from custom_components.sony_lspx_p1.protocol import POSTER_NAMES
from custom_components.sony_lspx_p1.select import ROTATION

REPO = Path(__file__).resolve().parent.parent
HARNESS = (REPO / "tests" / "card" / "harness.html").as_uri()
TRANSLATIONS = REPO / "custom_components" / "sony_lspx_p1" / "translations"
SOURCES = ["HDMI", *POSTER_NAMES.values()]  # as in the harness
TIMEOUT = 15  # for each reply once Chrome is up
# The first reply waits for Chrome to start. On a fresh CI runner, Chrome's files have to come off a cold disk first:
# probes on 20 GitHub runners took 0.7 to 31 s for the first start (as long as `google-chrome --version` took 0.1 to
# 12 s), and 0.2 s for every start after it. If Chrome is still silent, it is started once more before failing.
START_TIMEOUT = 60
START_ATTEMPTS = 2


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations() -> None:
    """Override the conftest fixture: these tests need no Home Assistant instance."""


def find_chrome() -> str | None:
    spec = importlib.util.spec_from_file_location("capture", REPO / "tools" / "screenshots" / "capture.py")
    assert spec and spec.loader
    capture = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(capture)
    try:
        return capture.find_chrome()
    except SystemExit:
        return None


class ChromeExitedError(RuntimeError):
    """Chrome closed its end of the pipe."""


class ChromeNotStartedError(Exception):
    """Chrome gave no first answer (or exited first); `output` is the end of what it printed."""

    def __init__(self, reason: str, output: str) -> None:
        super().__init__(reason)
        self.output = output


class Browser:
    """Just enough of the DevTools protocol, over --remote-debugging-pipe (fd 3 in, fd 4 out)."""

    def __init__(self, chrome: str) -> None:
        self.profile = tempfile.mkdtemp(prefix="lspx-card-tests-")
        self.log = tempfile.TemporaryFile()  # noqa: SIM115 - closed in close(); Chrome's output, shown if it does not start
        cmd_r, self.cmd_w = os.pipe()
        self.reply_r, reply_w = os.pipe()

        def child_fds() -> None:
            # Move the pipe ends out of the way before placing them on 3 and 4.
            high_r = fcntl.fcntl(cmd_r, fcntl.F_DUPFD, 10)
            high_w = fcntl.fcntl(reply_w, fcntl.F_DUPFD, 10)
            os.dup2(high_r, 3)
            os.dup2(high_w, 4)

        args = [
            chrome,
            "--headless=new",
            "--remote-debugging-pipe",
            f"--user-data-dir={self.profile}",
            "--hide-scrollbars",
            "--no-first-run",
            "--allow-file-access-from-files",
        ]
        if sys.platform.startswith("linux"):
            args.append("--no-sandbox")  # CI runners may not allow Chrome's sandbox
        self.proc = subprocess.Popen(
            args,
            preexec_fn=child_fds,  # noqa: PLW1509 - the simplest way to set fds 3 and 4; no threads here
            close_fds=False,  # keep fds 3 and 4 (the pipes themselves are not inherited)
            stdout=self.log,
            stderr=self.log,
        )
        os.close(cmd_r)
        os.close(reply_w)
        self.buffer = b""
        self.next_id = 0
        self.session: str | None = None
        self.exceptions: list[str] = []
        self.timeout = START_TIMEOUT
        try:
            try:
                target = self.send("Target.createTarget", url="about:blank")["targetId"]
            except (TimeoutError, ChromeExitedError, BrokenPipeError) as err:
                raise ChromeNotStartedError(str(err), self.output()) from err
            self.timeout = TIMEOUT
            self.session = self.send("Target.attachToTarget", targetId=target, flatten=True)["sessionId"]
            self.send("Runtime.enable")
            self.send("Page.enable")
        except BaseException:
            self.close()
            raise

    def send(self, method: str, **params: Any) -> dict:
        self.next_id += 1
        msg: dict[str, Any] = {"id": self.next_id, "method": method, "params": params}
        if self.session and not method.startswith("Target."):
            msg["sessionId"] = self.session
        os.write(self.cmd_w, json.dumps(msg).encode() + b"\0")
        while True:
            reply = self._receive()
            if reply.get("method") == "Runtime.exceptionThrown":
                details = reply["params"]["exceptionDetails"]
                self.exceptions.append(details.get("exception", {}).get("description") or details["text"])
            if reply.get("id") == self.next_id:
                if "error" in reply:
                    raise RuntimeError(f"{method}: {reply['error']}")
                return reply.get("result", {})

    def _receive(self) -> dict:
        while b"\0" not in self.buffer:
            if not select.select([self.reply_r], [], [], self.timeout)[0]:
                raise TimeoutError(f"Chrome did not answer in {self.timeout} s")
            chunk = os.read(self.reply_r, 1 << 16)
            if not chunk:
                try:
                    code = f"code {self.proc.wait(2)}"
                except subprocess.TimeoutExpired:
                    code = "still running"
                raise ChromeExitedError(f"Chrome closed its pipe ({code})")
            self.buffer += chunk
        message, self.buffer = self.buffer.split(b"\0", 1)
        return json.loads(message)

    def js(self, expression: str) -> Any:
        """Evaluate `expression` in the page (awaiting it if it is a promise) and return its value."""
        result = self.send("Runtime.evaluate", expression=expression, awaitPromise=True, returnByValue=True)
        if "exceptionDetails" in result:
            details = result["exceptionDetails"]
            raise RuntimeError(details.get("exception", {}).get("description") or details["text"])
        return result["result"].get("value")

    def open_harness(self) -> None:
        self.send("Page.navigate", url=HARNESS)
        for _ in range(100):
            if self.js("window.T?.ready === true"):
                return
            time.sleep(0.05)
        raise TimeoutError("The harness did not load the card")

    def output(self) -> str:
        """The end of what Chrome printed."""
        self.log.seek(0)
        return self.log.read().decode(errors="replace")[-3000:]

    def close(self) -> None:
        self.proc.terminate()
        try:
            self.proc.wait(5)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait(5)
        os.close(self.cmd_w)
        os.close(self.reply_r)
        self.log.close()
        shutil.rmtree(self.profile, ignore_errors=True)


def start_browser(chrome: str) -> Browser:
    """Chrome, started once more if it does not answer at first (see START_TIMEOUT); fails with what it printed."""
    errors: list[str] = []
    output = ""
    for attempt in range(1, START_ATTEMPTS + 1):
        try:
            browser = Browser(chrome)
        except ChromeNotStartedError as err:
            errors.append(f"start {attempt}: {err}")
            output = err.output
            continue
        if errors:
            warnings.warn(f"Chrome answered only on start {attempt} ({'; '.join(errors)})", stacklevel=2)
        return browser
    raise RuntimeError(f"Chrome did not start ({'; '.join(errors)}). The end of what it printed last:\n{output}")


@pytest.fixture(scope="module")
def browser() -> Generator[Browser]:
    chrome = find_chrome()
    if not chrome:
        if os.environ.get("CI"):
            pytest.fail("No Chrome found in CI: set CHROME=/path/to/chrome")
        pytest.skip("No Chrome found: set CHROME=/path/to/chrome")
    b = start_browser(chrome)
    yield b
    b.close()


@pytest.fixture
def page(browser: Browser) -> Generator[Browser]:
    """A freshly loaded harness; fails the test on any uncaught error in the page."""
    browser.open_harness()
    browser.exceptions.clear()
    yield browser
    assert browser.exceptions == []


def mount(page: Browser, **options: Any) -> None:
    page.js(f"T.mount({json.dumps(options)})")


def shown(page: Browser) -> dict:
    return page.js("T.shown()")


def calls(page: Browser) -> list[tuple[str, str, dict]]:
    """The service calls so far, as (domain.service, status, data without entity_id)."""
    return [
        (f"{c['domain']}.{c['service']}", c["status"], {k: v for k, v in c["data"].items() if k != "entity_id"})
        for c in page.js("T.calls")
    ]


# --- source chips -----------------------------------------------------------------------------------


def edge_cuts(left: float, strip: dict, shown: float, hidden: float) -> bool:
    """With the strip scrolled to `left`, every edge that hides chips cuts through a chip: one that shows at
    least `shown` px inside the strip and hides at least `hidden` px past its edge."""
    spans = [(c["left"] + strip["scrollLeft"], c["right"] + strip["scrollLeft"]) for c in strip["chips"]]
    right = left + strip["width"]
    if left > 0.5 and not any(a <= left - hidden and b >= left + shown for a, b in spans):
        return False
    return not (
        left < strip["maxScroll"] - 0.5 and not any(b >= right + hidden and a <= right - shown for a, b in spans)
    )


@pytest.mark.parametrize("source", SOURCES)
@pytest.mark.parametrize(("width", "language"), [(320, "en"), (420, "en"), (600, "en"), (420, "ru"), (1200, "en")])
def test_selected_chip_in_view(page: Browser, width: int, language: str, source: str) -> None:
    """The selected chip shows in full and edges that hide chips cut through one (centerSelected)."""
    mount(page, width=width, language=language, source=source)
    strip = page.js("T.chips()")
    edge, shown, hidden = page.js("[EDGE, CUT_SHOWN, CUT_HIDDEN]")
    view = strip["width"]
    chips = strip["chips"]
    (selected,) = (c for c in chips if c["selected"])
    assert selected["source"] == source
    assert selected["left"] >= edge - 0.5, strip
    assert selected["right"] <= view - edge + 0.5, strip

    # Where some scroll position shows the selected chip in full and cuts a chip at each edge that hides
    # chips, the card picks such a position. (For the first and last chips the strip has to sit at its
    # end, and whether the other edge then cuts a chip depends on the chip widths.)
    start = selected["left"] + strip["scrollLeft"]
    end = selected["right"] + strip["scrollLeft"]
    lefts = [x for x in range(int(strip["maxScroll"]) + 1) if start >= x + edge and end <= x + view - edge]
    if any(edge_cuts(x, strip, shown, hidden) for x in lefts):
        assert edge_cuts(strip["scrollLeft"], strip, shown, hidden), strip

    # The fades are on exactly the edges that hide chips.
    hidden_left = any(c["left"] < -0.5 for c in chips)
    hidden_right = any(c["right"] > view + 0.5 for c in chips)
    assert strip["fl"] == (f"{edge}px" if hidden_left else "0px"), strip
    assert strip["fr"] == (f"{edge}px" if hidden_right else "0px"), strip


def test_chips_follow_source_change(page: Browser) -> None:
    """After the projector switches source, the newly selected chip scrolls into view."""
    mount(page, width=320, source="HDMI")
    page.js("T.set({'media_player.lspx_p1': {attributes: {source: 'Window'}}})")
    strip = page.js("T.chips()")
    (selected,) = (c for c in strip["chips"] if c["selected"])
    assert selected["source"] == "Window"
    assert selected["right"] <= strip["width"] - page.js("EDGE") + 0.5, strip
    assert strip["fl"] != "0px"


def test_mouse_wheel_scrolls_the_chips(page: Browser) -> None:
    """Sideways, instead of the page; a sideways wheel is left to the browser."""
    mount(page, width=320, source="HDMI")
    wheel = "T.q('.chips').dispatchEvent(new WheelEvent('wheel', {{cancelable: true, {}}}))"
    assert page.js(wheel.format("deltaX: 60")) is True
    assert page.js("T.q('.chips').scrollLeft") == 0
    assert page.js(wheel.format("deltaY: 60")) is False
    assert page.js("T.q('.chips').scrollLeft") == 60
    mount(page, width=1600)  # every chip fits: the page scrolls
    strip = page.js("T.chips()")
    assert strip["maxScroll"] == 0, strip
    assert page.js(wheel.format("deltaY: 60")) is True


# --- optimistic updates -----------------------------------------------------------------------------


def test_choice_shows_at_once_and_survives_unrelated_updates(page: Browser) -> None:
    mount(page, manual=True)
    page.js("T.click('[data-source=\"Weather\"]')")
    assert shown(page)["source"] == "Weather"
    assert calls(page) == [("media_player.select_source", "pending", {"source": "Weather"})]

    page.js("T.set({'sensor.lspx_p1_battery': {state: '79'}})")
    assert shown(page)["source"] == "Weather"
    page.js("T.resolve(0)")
    page.js("T.set({'media_player.lspx_p1': {attributes: {volume_level: 0.31}}})")
    assert shown(page)["source"] == "Weather"


def test_choice_settles_on_matching_state(page: Browser) -> None:
    mount(page)
    page.js("T.click('[data-source=\"Weather\"]')")
    assert shown(page)["pending"] == ["source"]
    page.js("T.set({'media_player.lspx_p1': {attributes: {source: 'Weather'}}})")
    assert shown(page)["pending"] == []
    # No longer held: the next state from the projector shows straight away.
    page.js("T.set({'media_player.lspx_p1': {attributes: {source: 'HDMI'}}})")
    assert shown(page)["source"] == "HDMI"


@pytest.mark.parametrize(
    ("act", "key", "before", "hold"),
    [
        ("T.click('[data-source=\"Weather\"]')", "source", "HDMI", "SOURCE_HOLD_MS"),
        ("T.slide('volume', 60)", "volume", "30", "HOLD_MS"),
    ],
)
def test_choice_reverts_after_hold(page: Browser, act: str, key: str, before: str, hold: str) -> None:
    """Held while the call runs, then for the hold time, then back to the projector's value."""
    mount(page, manual=True)
    hold_ms = page.js(hold)
    page.js(act)
    chosen = shown(page)[key]
    assert chosen != before
    page.js("T.tick(60000)")  # the call is still running: keep the choice
    assert shown(page)[key] == chosen
    page.js("T.resolve(0)")
    page.js(f"T.tick({hold_ms} - 100)")
    assert shown(page)[key] == chosen
    page.js("T.tick(200)")
    assert shown(page)[key] == before
    assert shown(page)["pending"] == []


def test_failed_call_reverts_and_notifies(page: Browser) -> None:
    mount(page, manual=True)
    page.js("T.click('[data-source=\"Weather\"]')")
    page.js("T.reject(0, 'Projector did not answer')")
    assert shown(page)["source"] == "HDMI"
    assert shown(page)["pending"] == []
    assert page.js("T.notifications") == ["Projector did not answer"]


def test_a_failed_call_is_reported_once_in_the_users_language(page: Browser) -> None:
    mount(page, manual=True)
    page.js(
        "T.card._hass.loadBackendTranslation = async (category, domain) =>"
        " (key, placeholders) => `${category} ${domain} ${key} ${placeholders.error}`"
    )
    page.js("T.click('[data-source=\"Weather\"]')")
    page.js(
        "T.settle[0][1](Object.assign(new Error('English'), {translation_domain: 'sony_lspx_p1',"
        " translation_key: 'communication_error', translation_placeholders: {error: '0x10'}})); T.idle()"
    )
    assert page.js("T.notifications") == [
        "exceptions sony_lspx_p1 component.sony_lspx_p1.exceptions.communication_error.message 0x10"
    ]


# --- lanes ------------------------------------------------------------------------------------------


def test_burst_sends_first_and_last(page: Browser) -> None:
    mount(page, manual=True)
    for source in ["Weather", "Clock 1", "Clock 2", "Window"]:
        page.js(f"T.click('[data-source=\"{source}\"]')")
    assert shown(page)["source"] == "Window"
    assert calls(page) == [("media_player.select_source", "pending", {"source": "Weather"})]
    page.js("T.resolve(0)")
    page.js("T.resolve(1)")
    assert calls(page) == [
        ("media_player.select_source", "resolved", {"source": "Weather"}),
        ("media_player.select_source", "resolved", {"source": "Window"}),
    ]
    assert shown(page)["source"] == "Window"


def test_auto_off_goes_before_the_value(page: Browser) -> None:
    """Unticking Auto focus and then moving focus sends the switch first; other lanes do not wait."""
    mount(page, manual=True)
    page.js("T.toggle('auto_focus', false)")
    page.js("T.slide('focus', 10)")
    page.js("T.slide('volume', 50)")
    state = shown(page)
    assert (state["auto_focus"], state["focus"], state["volume"]) == (False, "10", "50")
    assert calls(page) == [
        ("switch.turn_off", "pending", {}),
        ("media_player.volume_set", "pending", {"volume_level": 0.5}),
    ]
    page.js("T.resolve(0)")
    assert calls(page)[2:] == [("number.set_value", "pending", {"value": 10})]


def test_power_off_waits_and_drops_other_choices(page: Browser) -> None:
    mount(page, manual=True)
    page.js("T.slide('volume', 60)")
    page.js("T.slide('volume', 70)")  # waits behind the first volume call
    page.js("T.click('[data-source=\"Weather\"]')")  # in flight in its own lane
    page.js("T.click('[data-action=power]')")
    assert shown(page)["power"] is False
    assert shown(page)["source"] is None
    assert shown(page)["pending"] == ["power"]
    assert [c[0] for c in calls(page)] == ["media_player.volume_set", "media_player.select_source"]

    page.js("T.resolve(0)")
    assert len(calls(page)) == 2  # the source call is still in flight
    page.js("T.resolve(1)")
    assert calls(page)[2:] == [("media_player.turn_off", "pending", {})]
    page.js("T.resolve(2)")
    assert len(calls(page)) == 3  # the dropped volume (70) is never sent


def test_power_on_goes_first(page: Browser) -> None:
    mount(page, manual=True)
    page.js("T.set({'media_player.lspx_p1': {state: 'off'}})")
    page.js("T.click('[data-action=power]')")
    page.js("T.slide('volume', 60)")
    assert shown(page)["volume"] == "60"
    assert calls(page) == [("media_player.turn_on", "pending", {})]
    page.js("T.resolve(0)")
    assert calls(page)[1:] == [("media_player.volume_set", "pending", {"volume_level": 0.6})]


# --- sources and power ------------------------------------------------------------------------------


def chips_enabled(page: Browser) -> bool:
    """Whether the source chips can be clicked (all of them, or none: anything else fails the test)."""
    states = set(page.js("[...T.card.shadowRoot.querySelectorAll('.chips button')].map((b) => !b.disabled)"))
    assert len(states) == 1, states
    return states.pop()


def test_sources_disabled_in_standby(page: Browser) -> None:
    """In standby the chips are disabled, as volume is: choosing a source does not switch the projector on."""
    mount(page)
    page.js("T.set({'media_player.lspx_p1': {state: 'off'}})")
    assert not chips_enabled(page)
    assert page.js("T.q('input[data-slider=\"volume\"]').disabled")
    page.js("T.click('[data-source=\"Weather\"]')")
    assert calls(page) == []
    assert shown(page)["source"] is None


def test_sources_wait_for_the_projector_after_power_on(page: Browser) -> None:
    """After pressing power the chips stay disabled until the projector reports it is on."""
    mount(page, manual=True)
    page.js("T.set({'media_player.lspx_p1': {state: 'off'}})")
    page.js("T.click('[data-action=power]')")
    assert shown(page)["power"] is True
    assert not page.js("T.q('input[data-slider=\"volume\"]').disabled")  # other controls: at once, as before
    assert not chips_enabled(page)
    page.js("T.click('[data-source=\"Weather\"]')")
    assert calls(page) == [("media_player.turn_on", "pending", {})]

    page.js("T.resolve(0)")
    # Simulated gap: in Home Assistant the media player reports on before the call returns.
    assert not chips_enabled(page)
    page.js("T.set({'media_player.lspx_p1': {state: 'on'}})")
    assert chips_enabled(page)
    page.js("T.click('[data-source=\"Weather\"]')")
    assert calls(page)[1:] == [("media_player.select_source", "pending", {"source": "Weather"})]


def test_sources_disabled_at_once_on_power_off(page: Browser) -> None:
    mount(page, manual=True)
    assert chips_enabled(page)
    page.js("T.click('[data-action=power]')")
    assert calls(page) == [("media_player.turn_off", "pending", {})]
    assert not chips_enabled(page)


def test_sources_disabled_while_unavailable(page: Browser) -> None:
    mount(page)
    page.js("T.set({'media_player.lspx_p1': {state: 'unavailable'}})")
    assert not chips_enabled(page)


def test_source_choice_dropped_when_projector_goes_to_standby(page: Browser) -> None:
    """A source still waiting is not sent once the projector reports standby: it would switch it on."""
    mount(page, manual=True)
    page.js("T.click('[data-source=\"Weather\"]')")
    page.js("T.click('[data-source=\"Window\"]')")  # waits behind Weather
    page.js("T.set({'media_player.lspx_p1': {state: 'off'}})")  # switched off elsewhere
    assert shown(page)["pending"] == []
    page.js("T.resolve(0)")
    assert calls(page) == [("media_player.select_source", "resolved", {"source": "Weather"})]
    page.js("T.set({'media_player.lspx_p1': {state: 'on'}})")
    assert shown(page)["source"] == "HDMI"
    assert len(calls(page)) == 1


def test_source_choice_kept_while_unavailable(page: Browser) -> None:
    """A failed poll (unavailable) does not drop a source still waiting; only standby does."""
    mount(page, manual=True)
    page.js("T.click('[data-source=\"Weather\"]')")
    page.js("T.click('[data-source=\"Window\"]')")  # waits behind Weather
    page.js("T.set({'media_player.lspx_p1': {state: 'unavailable'}})")
    assert shown(page)["pending"] == ["source"]
    page.js("T.set({'media_player.lspx_p1': {state: 'on'}})")
    page.js("T.resolve(0)")
    assert calls(page)[1:] == [("media_player.select_source", "pending", {"source": "Window"})]


# --- translations -----------------------------------------------------------------------------------


def test_every_language_has_every_word(page: Browser) -> None:
    words = page.js("WORDS")
    assert set(words) == {p.stem for p in TRANSLATIONS.glob("*.json")}
    posters = {"clock" if name.startswith("Clock ") else name for name in POSTER_NAMES.values()}
    for language, table in words.items():
        assert set(table) - {"posters"} == set(words["en"]), language
        if language != "en":
            assert set(table["posters"]) == posters, language
            assert "{n}" in table["posters"]["clock"], language


# --- screen rotation --------------------------------------------------------------------------------

ROTATIONS = ["normal", "rotate_180", "mirror_horizontal", "mirror_vertical"]  # the select's options, as in the harness
ROTATION_JS = """[...T.card.shadowRoot.querySelectorAll('[data-segments=rotation] button')].map((b) => {
  const icon = b.querySelector('ha-icon'), r = b.getBoundingClientRect(), g = icon.getBoundingClientRect();
  return {option: b.dataset.option, selected: b.classList.contains('selected'),
    pressed: b.getAttribute('aria-pressed'), title: b.title,
    label: b.getAttribute('aria-label'), left: r.left, right: r.right, icon: [g.left, g.right],
    name: icon.getAttribute('icon'), transform: getComputedStyle(icon).transform};
})"""


def rotation(page: Browser) -> list[dict]:
    return page.js(ROTATION_JS)


def set_rotation(page: Browser, option: str) -> None:
    page.js(f"T.set({{'select.lspx_p1_screen_rotation': {{state: {json.dumps(option)}}}}})")


def test_rotation_offers_every_option(page: Browser) -> None:
    """The select's four options in its order, each with its own icon, named by the entity's translations."""
    names = json.loads((TRANSLATIONS / "en.json").read_text())["entity"]["select"]["rotation"]["state"]
    page.js(f"const h = T.hass; T.hass = () => ({{...h(), formatEntityState: (s, o) => ({json.dumps(names)})[o]}})")
    mount(page)
    buttons = rotation(page)
    assert [b["option"] for b in buttons] == ROTATIONS == list(ROTATION)
    assert [b["title"] for b in buttons] == [names[o] for o in ROTATIONS]
    assert [b["label"] for b in buttons] == [names[o] for o in ROTATIONS]
    turned = "matrix(-1, 0, 0, -1, 0, 0)"  # rotate(180deg); MDI has no icon for a half turn
    assert [(b["name"], b["transform"]) for b in buttons] == [
        ("mdi:image-outline", "none"),
        ("mdi:image-outline", turned),
        ("mdi:flip-horizontal", "none"),
        ("mdi:flip-vertical", "none"),
    ]


def test_rotation_names_without_translations(page: Browser) -> None:
    mount(page)
    assert [b["title"] for b in rotation(page)] == ["Normal", "Rotate 180", "Mirror horizontal", "Mirror vertical"]


@pytest.mark.parametrize("option", ROTATIONS)
def test_rotation_selectable(page: Browser, option: str) -> None:
    mount(page, manual=True)
    set_rotation(page, "rotate_180" if option == "normal" else "normal")
    page.js(f"T.click('[data-segments=rotation] [data-option={option}]')")
    assert [b["option"] for b in rotation(page) if b["selected"]] == [option]
    assert calls(page) == [("select.select_option", "pending", {"option": option})]


@pytest.mark.parametrize("option", ROTATIONS)
def test_rotation_shows_state(page: Browser, option: str) -> None:
    """Including the mirrored states, which used to leave no button selected."""
    mount(page)
    set_rotation(page, option)
    buttons = rotation(page)
    assert [b["option"] for b in buttons if b["selected"]] == [option]
    assert [b["pressed"] for b in buttons] == ["true" if b["option"] == option else "false" for b in buttons]


@pytest.mark.parametrize("layout", ["standard", "full"])
@pytest.mark.parametrize("width", [280, 320, 420])
def test_rotation_fits(page: Browser, layout: str, width: int) -> None:
    """At phone width the four buttons share one row and each icon stays inside its button."""
    mount(page, layout=layout, width=width)
    buttons = rotation(page)
    left, right = page.js("(() => { const r = T.card.getBoundingClientRect(); return [r.left, r.right]; })()")
    assert buttons[0]["left"] >= left
    assert buttons[-1]["right"] <= right
    for b in buttons:
        assert b["right"] - b["left"] >= 44, b  # a comfortable touch target
        assert b["left"] < b["icon"][0] < b["icon"][1] < b["right"], b


def test_compact_has_no_rotation(page: Browser) -> None:
    mount(page, layout="compact")
    assert rotation(page) == []


# --- picture mode -----------------------------------------------------------------------------------

PICTURE_MODES = ["preset_1", "preset_2", "preset_3", "custom_1", "custom_2"]  # the select's options, as in the harness
PICTURE_MODES_JS = """[...T.card.shadowRoot.querySelectorAll('[data-segments=picture_mode] button')].map((b) => [
  b.dataset.option, b.classList.contains('selected'), b.getAttribute('aria-pressed')])"""


def picture_modes_with(selected: str) -> list[list]:
    return [[o, o == selected, str(o == selected).lower()] for o in PICTURE_MODES]


def test_picture_mode_selected_for_screen_readers(page: Browser) -> None:
    """Like the rotation buttons: the selected mode is pressed, including a choice still waiting."""
    mount(page, layout="full", manual=True)
    assert page.js(PICTURE_MODES_JS) == picture_modes_with("preset_1")
    page.js("T.set({'select.lspx_p1_picture_mode': {state: 'custom_1'}})")
    assert page.js(PICTURE_MODES_JS) == picture_modes_with("custom_1")
    page.js("T.click('[data-segments=picture_mode] [data-option=preset_2]')")
    assert calls(page) == [("select.select_option", "pending", {"option": "preset_2"})]
    assert page.js(PICTURE_MODES_JS) == picture_modes_with("preset_2")


# The picture sliders, each with a value it can have (their ranges are in the harness).
PICTURE_SLIDERS = {
    "picture_saturation": 60,
    "picture_brightness": 130,
    "picture_contrast": 25,
    "picture_sharpness": 5,
    "white_balance_red": 90,
    "white_balance_green": 91,
    "white_balance_blue": 92,
}
PICTURE_MODE = "select.lspx_p1_picture_mode"
PICTURE_RESET = "button.lspx_p1_reset_picture_settings"


def set_state(page: Browser, entity: str, state: str) -> None:
    page.js(f"T.set({json.dumps({entity: {'state': state}})})")


def disabled(page: Browser, selector: str) -> bool:
    """Whether everything that matches is disabled (or nothing is: a mix fails the test)."""
    states = page.js(f"[...T.card.shadowRoot.querySelectorAll({json.dumps(selector)})].map((e) => e.disabled)")
    assert len(set(states)) == 1, (selector, states)
    return states[0]


def displayed(page: Browser, selector: str) -> bool:
    return page.js(f"T.q({json.dumps(selector)}).getClientRects().length > 0")


def set_custom_mode(page: Browser, mode: str = "custom_1") -> None:
    """A custom picture mode, as the integration reports it: its settings are available."""
    changes = {PICTURE_MODE: {"state": mode}, PICTURE_RESET: {"state": "unknown"}}
    changes |= {f"number.lspx_p1_{key}": {"state": str(value)} for key, value in PICTURE_SLIDERS.items()}
    page.js(f"T.set({json.dumps(changes)})")


def test_picture_settings_only_in_custom_modes(page: Browser) -> None:
    """The sliders and their reset show for a custom picture mode, a choice still waiting included."""
    mount(page, layout="full", manual=True)
    assert page.js("[...T.card.shadowRoot.querySelectorAll('.sliders input')].map((i) => i.dataset.slider)") == list(
        PICTURE_SLIDERS
    )
    parts = [*(f'input[data-slider="{key}"]' for key in PICTURE_SLIDERS), "[data-action=picture_reset]"]
    assert not any(displayed(page, part) for part in parts)
    page.js("T.click('[data-segments=picture_mode] [data-option=custom_2]')")
    assert all(displayed(page, part) for part in parts)
    assert all(disabled(page, part) for part in parts)  # until the projector is in that mode
    page.js("T.reject(0)")
    assert not any(displayed(page, part) for part in parts)
    set_custom_mode(page)
    assert all(displayed(page, part) for part in parts)
    assert not any(disabled(page, part) for part in parts)
    values = {key: page.js(f"T.q('[data-value={key}]').textContent") for key in PICTURE_SLIDERS}
    assert values == {key: str(value) for key, value in PICTURE_SLIDERS.items()}


@pytest.mark.parametrize("key", PICTURE_SLIDERS)
def test_picture_slider_waits_for_the_mode(page: Browser, key: str) -> None:
    """Picture settings share a lane: a slider moved right after choosing the other custom mode goes out after it."""
    mount(page, layout="full", manual=True)
    set_custom_mode(page, "custom_1")
    page.js("T.click('[data-segments=picture_mode] [data-option=custom_2]')")
    assert not disabled(page, f"input[data-slider={key}]")
    highest = int(page.js(f"T.q('[data-slider={key}]').max"))
    page.js(f"T.slide('{key}', {highest})")
    assert [c[0] for c in calls(page)] == ["select.select_option"]
    page.js("T.resolve(0)")
    assert calls(page)[1:] == [("number.set_value", "pending", {"value": highest})]
    assert page.js("T.calls[1].data.entity_id") == f"number.lspx_p1_{key}"


def test_picture_reset(page: Browser) -> None:
    mount(page, layout="full", manual=True)
    set_custom_mode(page)
    reset = "[data-action=picture_reset]"
    assert not disabled(page, reset)
    page.js(f"T.click('{reset}')")
    assert page.js("T.calls.map((c) => [c.domain, c.service, c.data])") == [
        ["button", "press", {"entity_id": PICTURE_RESET}]
    ]
    page.js("T.reject(0, 'Projector did not answer')")
    assert page.js("T.notifications") == ["Projector did not answer"]
    set_state(page, PICTURE_RESET, "unavailable")
    assert disabled(page, reset)


# --- sliders, step buttons and Auto -----------------------------------------------------------------

KEYSTONE = "number.lspx_p1_keystone"


@pytest.mark.parametrize(
    ("key", "start", "direction", "expected"),
    [
        ("volume", 30, 1, 35),
        ("volume", 30, -1, 25),
        ("volume", 98, 1, 100),
        ("volume", 3, -1, 0),
        ("brightness", 70, 1, 75),
        ("brightness", 42, -1, 40),
        ("focus", 0, -1, -5),
        ("focus", 147, 1, 149),
        ("keystone", 0, 1, 1),
        ("keystone", -29, -1, -30),
    ],
)
def test_step_buttons(page: Browser, key: str, start: int, direction: int, expected: int) -> None:
    """Each step button moves its setting by its step, within the setting's range."""
    mount(page, manual=True)
    if key == "volume":
        page.js(f"T.set({{'media_player.lspx_p1': {{attributes: {{volume_level: {start / 100}}}}}}})")
    else:
        set_state(page, f"number.lspx_p1_{key}", str(start))
    page.js(f"T.click('[data-step={key}][data-dir=\"{direction}\"]')")
    assert page.js(f"T.q('[data-value={key}]').textContent") == str(expected)
    assert page.js(f"T.q('input[data-slider={key}]').value") == str(expected)
    if key == "volume":
        assert calls(page) == [("media_player.volume_set", "pending", {"volume_level": expected / 100})]
    else:
        assert calls(page) == [("number.set_value", "pending", {"value": expected})]
        assert page.js("T.calls[0].data.entity_id") == f"number.lspx_p1_{key}"


def test_step_button_at_the_end_of_the_range(page: Browser) -> None:
    """Nothing is sent when the setting is already there."""
    mount(page, manual=True)
    set_state(page, KEYSTONE, "-30")
    page.js("T.click('[data-step=keystone][data-dir=\"-1\"]')")
    assert page.js("T.q('[data-value=keystone]').textContent") == "-30"
    assert shown(page)["pending"] == []
    assert calls(page) == []


def test_slider_fill(page: Browser) -> None:
    """The track is coloured up to the knob."""
    mount(page)
    fill = "T.q('input[data-slider={}]').style.getPropertyValue('--pct')"
    assert page.js(fill.format("volume")) == "30%"
    assert page.js(fill.format("brightness")) == "50%"  # 70 in 40 to 100
    page.js("T.slide('brightness', 100)")
    assert page.js(fill.format("brightness")) == "100%"


def test_compact_volume(page: Browser) -> None:
    """The compact layout's volume has step buttons too; at 0 the quieter one shows a muted speaker."""
    mount(page, layout="compact", manual=True)
    icon = "T.q('[data-ref=volume-down]').icon"
    assert page.js(icon) == "mdi:volume-medium"
    page.js("T.set({'media_player.lspx_p1': {attributes: {volume_level: 0.05}}})")
    page.js("T.click('[data-step=volume][data-dir=\"-1\"]')")
    assert calls(page) == [("media_player.volume_set", "pending", {"volume_level": 0})]
    assert page.js(icon) == "mdi:volume-mute"
    set_state(page, "media_player.lspx_p1", "off")
    assert page.js(icon) == "mdi:volume-medium"


def test_keystone_reset(page: Browser) -> None:
    """Reset shows 0 at once and presses the integration's button; there is nothing to reset at 0."""
    mount(page, manual=True)
    reset = "[data-action=keystone_reset]"
    assert disabled(page, reset)
    set_state(page, KEYSTONE, "7")
    assert not disabled(page, reset)
    page.js(f"T.click('{reset}')")
    assert page.js("T.q('[data-value=keystone]').textContent") == "0"
    assert disabled(page, reset)
    assert page.js("T.calls.map((c) => [c.domain, c.service, c.data])") == [
        ["button", "press", {"entity_id": "button.lspx_p1_reset_keystone"}]
    ]
    page.js("T.reject(0)")
    assert page.js("T.q('[data-value=keystone]').textContent") == "7"
    set_state(page, "button.lspx_p1_reset_keystone", "unavailable")
    assert disabled(page, reset)


@pytest.mark.parametrize("key", ["brightness", "focus", "keystone"])
def test_unavailable_setting_is_disabled(page: Browser, key: str) -> None:
    """One setting that cannot be read is disabled on its own, with a dash for its value."""
    mount(page)
    set_state(page, f"number.lspx_p1_{key}", "unavailable")
    assert disabled(page, f"input[data-slider={key}]")
    assert disabled(page, f"[data-step={key}]")
    assert page.js(f"T.q('[data-value={key}]').textContent") == "\N{EN DASH}"
    assert not disabled(page, "input[data-slider=volume]")


def test_nothing_but_power_works_in_standby(page: Browser) -> None:
    """Every control is disabled in standby and while the projector is unreachable, and works again once it is on."""
    mount(page, layout="full")
    set_custom_mode(page)
    set_state(page, KEYSTONE, "7")  # so that there is something to reset
    controls = {
        "input[data-slider]": 4 + len(PICTURE_SLIDERS),
        "button[data-step]": 8,
        "input[data-toggle]": 4,
        "[data-segments] button": 9,
        "[data-action=keystone_reset]": 1,
        "[data-action=picture_reset]": 1,
    }
    for selector, count in controls.items():
        assert page.js(f"T.card.shadowRoot.querySelectorAll('{selector}').length") == count, selector
    for state in ("off", "on", "unavailable"):
        set_state(page, "media_player.lspx_p1", state)
        for selector in controls:
            assert disabled(page, selector) is (state != "on"), (state, selector)
        assert disabled(page, "[data-action=power]") is (state == "unavailable")


@pytest.mark.parametrize("key", ["auto_brightness", "auto_focus", "auto_rotation", "xloud"])
def test_toggles(page: Browser, key: str) -> None:
    mount(page, manual=True)
    entity = f"switch.lspx_p1_{key}"
    box = f'input[data-toggle="{key}"]'
    for state, service in (("off", "turn_on"), ("on", "turn_off")):
        set_state(page, entity, state)
        assert page.js(f"T.q('{box}').checked") is (state == "on")
        page.js(f"T.click('{box}')")
        assert page.js(f"T.q('{box}').checked") is (state == "off")
        assert page.js("(({domain, service, data}) => [domain, service, data])(T.calls.at(-1))") == [
            "switch",
            service,
            {"entity_id": entity},
        ]
        page.js("T.reject(T.calls.length - 1)")
        assert page.js(f"T.q('{box}').checked") is (state == "on")
    set_state(page, entity, "unavailable")
    assert disabled(page, box)


@pytest.mark.parametrize("key", ["brightness", "focus"])
def test_auto_dims_its_slider(page: Browser, key: str) -> None:
    """While Auto is on its slider is dimmed, but still works (moving it switches Auto off)."""
    mount(page)
    slider = f"input[data-slider={key}]"
    for state in ("on", "off"):
        set_state(page, f"switch.lspx_p1_auto_{key}", state)
        assert page.js(f"T.q('{slider}').classList.contains('dim')") is (state == "on")
        assert not disabled(page, slider)


# --- entities, languages and the dashboard's grid ---------------------------------------------------


def test_every_entity_key_exists_in_the_integration(page: Browser) -> None:
    """The card finds entities by translation key, or by the end of the entity id made from the English name."""
    entities = json.loads((TRANSLATIONS / "en.json").read_text())["entity"]
    names = {key: entity.get("name") for platform in entities.values() for key, entity in platform.items()}
    keys = page.js("KEYS")
    assert keys.pop("projector") == []  # the card's own entity
    assert keys.pop("battery") == ["_battery"]  # no translation key (see the next test)
    for key, suffixes in keys.items():
        assert key in names, key
        assert f"_{names[key].lower().replace(' ', '_')}" in suffixes, key


def test_battery_found_by_device_class(page: Browser) -> None:
    """The battery has no translation key; it is found whatever its entity id."""
    page.js("ENTITIES.find(([id]) => id === 'sensor.lspx_p1_battery')[0] = 'sensor.renamed'")
    mount(page, layout="compact")
    assert page.js("T.q('[data-ref=battery] .level').textContent") == "80%"


@pytest.mark.parametrize(
    ("language", "volume", "clock"),
    [
        ("de", "Lautstärke", "Uhr 1"),
        ("de-AT", "Lautstärke", "Uhr 1"),
        ("pt-BR", "Volume", "Relógio 1"),
        ("xx", "Volume", "Clock 1"),
    ],
)
def test_language_fallback(page: Browser, language: str, volume: str, clock: str) -> None:
    """A regional variant uses its language's words, an unknown language the English ones."""
    mount(page, language=language)
    assert page.js("T.q('.section:not(.sources) .title').textContent") == volume
    assert page.js("T.q('[data-source=\"Clock 1\"]').textContent") == clock


@pytest.mark.parametrize(("layout", "rows"), [("compact", 3), ("standard", 7), ("full", 12)])
def test_grid_size(page: Browser, layout: str, rows: int) -> None:
    mount(page, layout=layout)
    assert page.js("T.card.getCardSize()") == rows
    assert page.js("T.card.getGridOptions()") == {"columns": 12, "min_columns": 6, "rows": rows, "min_rows": rows}


def test_grid_size_before_configuration(page: Browser) -> None:
    assert page.js("document.createElement('sony-lspx-p1-card').getCardSize()") == 7


# --- the media player's state arriving late ---------------------------------------------------------

PROJECTOR = "media_player.lspx_p1"
FULL_STATE = {"state": "on", "attributes": {"source": "HDMI", "source_list": SOURCES, "volume_level": 0.3}}
CHIPS_JS = "[...T.card.shadowRoot.querySelectorAll('.chips button')].map((b) => b.dataset.source)"


def set_projector(page: Browser, change: dict) -> None:
    page.js(f"T.set({json.dumps({PROJECTOR: change})})")


def warning(page: Browser) -> str | None:
    return page.js("T.q('.warning')?.textContent ?? null")


def mark(page: Browser) -> None:
    """Tag the rendered card, to tell whether it is built again (see rebuilt)."""
    page.js("T.q('ha-card').dataset.mark = '1'")


def rebuilt(page: Browser) -> bool:
    return page.js("T.q('ha-card').dataset.mark !== '1'")


def test_card_recovers_when_state_arrives(page: Browser) -> None:
    """While Home Assistant starts, the media player can have a registry entry but no state yet."""
    mount(page, states={PROJECTOR: None})
    assert warning(page) == f"Entity not found: {PROJECTOR}"
    set_projector(page, FULL_STATE)
    assert warning(page) is None
    assert page.js(CHIPS_JS) == SOURCES
    assert shown(page)["source"] == "HDMI"
    assert shown(page)["volume"] == "30"


def test_chips_appear_with_source_list(page: Browser) -> None:
    """A restored or unavailable state can lack the source list; the chips appear once it arrives."""
    mount(page, states={PROJECTOR: {"state": "unavailable", "attributes": {"restored": True}}})
    assert page.js(CHIPS_JS) == []
    assert page.js("T.q('.section.sources')") is None
    set_projector(page, FULL_STATE)
    assert page.js(CHIPS_JS) == SOURCES
    assert shown(page)["source"] == "HDMI"
    page.js("T.click('[data-source=\"Weather\"]')")
    assert calls(page) == [("media_player.select_source", "resolved", {"source": "Weather"})]


def test_chips_follow_source_list_change_and_keep_pending_choice(page: Browser) -> None:
    mount(page, manual=True)
    page.js("T.click('[data-source=\"Weather\"]')")
    page.js("T.click('[data-source=\"Window\"]')")  # waits behind Weather
    sources = ["HDMI", "Weather", "Window"]
    set_projector(page, {"attributes": {"source_list": sources}})
    assert page.js(CHIPS_JS) == sources
    assert shown(page)["source"] == "Window"
    assert shown(page)["pending"] == ["source"]
    page.js("T.resolve(0)")
    assert calls(page)[1:] == [("media_player.select_source", "pending", {"source": "Window"})]


def test_ordinary_updates_do_not_rebuild(page: Browser) -> None:
    """A rebuild resets scrolling and interaction, so state updates only refresh the card."""
    mount(page)
    mark(page)
    set_projector(page, {"attributes": {"volume_level": 0.5, "source": "Weather"}})
    set_projector(page, {"state": "unavailable"})
    set_projector(page, {"state": "on"})
    page.js("T.set({'sensor.lspx_p1_battery': {state: '79'}})")
    assert not rebuilt(page)
    set_projector(page, {"attributes": {"source_list": ["HDMI"]}})
    assert rebuilt(page)


def test_rebuild_lets_go_of_open_dialog(page: Browser) -> None:
    """The details dialog goes with a rebuild, and its card stops getting updates."""
    mount(page)
    page.js("T.click('[data-action=details]')")
    assert page.js("T.q('dialog').open && !!T.card._dialogCard")
    set_projector(page, {"attributes": {"source_list": ["HDMI"]}})
    assert page.js("T.q('dialog') === null && T.card._dialogCard === null")


def test_the_page_does_not_scroll_under_the_open_dialog(page: Browser) -> None:
    mount(page)
    overflow = "document.documentElement.style.overflow"
    page.js("document.documentElement.style.overflow = 'clip'")  # whatever it was comes back
    page.js("T.click('[data-action=details]')")
    assert page.js(overflow) == "hidden"
    page.js(f"{INNER}.querySelector('[data-dialog=close]').click(); T.idle()")
    assert page.js(overflow) == "clip"
    # Rebuilt while open, or gone with its view: no close event, but the page scrolls again.
    page.js("T.click('[data-action=details]')")
    set_projector(page, {"attributes": {"source_list": ["HDMI"]}})
    assert page.js(overflow) == "clip"
    page.js("T.click('[data-action=details]')")
    assert page.js(overflow) == "hidden"
    page.js("T.card.remove()")
    assert page.js(overflow) == "clip"
    page.js("document.documentElement.style.overflow = ''")


def test_no_vertical_swipes_on_a_dialog_that_fits(page: Browser) -> None:
    """They would scroll what is under it; sideways ones (the sources) and a dialog that scrolls are left alone."""
    mount(page)
    page.js("T.click('[data-action=details]')")
    content = "T.q('dialog .dialog-content')"
    chips = f"{INNER}.querySelector('.chips')"
    frames = (
        "new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(() => requestAnimationFrame(done))))"
    )
    page.js(f"{content}.style.cssText = 'flex: none; height: 5000px'; {frames}")
    for element in (content, chips):
        assert page.js(f"getComputedStyle({element}).touchAction") == "pan-x pinch-zoom"
    page.js(f"{content}.style.cssText = 'flex: none; height: 100px'; {frames}")
    for element in (content, chips):
        assert page.js(f"getComputedStyle({element}).touchAction") == "auto"
    page.js("T.q('dialog').close()")
    assert page.js("getComputedStyle(T.q('.chips')).touchAction") == "auto"  # on the dashboard, always


def test_a_lost_connection_is_reported_in_words(page: Browser) -> None:
    mount(page, manual=True)
    page.js("T.click('[data-source=\"Weather\"]')")
    page.js("T.settle[0][1]({type: 'result', success: false, error: {code: 3, message: 'Connection lost'}}); T.idle()")
    assert page.js("T.notifications") == ["Connection lost"]


def test_entity_id_shown_as_text(page: Browser) -> None:
    """The warning shows the configured entity id as it is, even one with markup in it."""
    mount(page)
    entity = 'media_player.x<img src=x onerror="window.ran = true">'
    page.js(f"T.card.setConfig({{entity: {json.dumps(entity)}}}); T.idle()")
    assert warning(page) == f"Entity not found: {entity}"
    assert page.js("T.q('img')") is None
    assert page.js("window.ran ?? false") is False


# --- state word and the details dialog's bar --------------------------------------------------------


def state_word(page: Browser, root: str = "T.card.shadowRoot") -> str:
    return page.js(f"{root}.querySelector('[data-ref=state]').textContent")


@pytest.mark.parametrize("layout", ["compact", "standard", "full"])
def test_state_word_under_name(page: Browser, layout: str) -> None:
    """Always a word: the card's own while on, in standby and while unreachable."""
    mount(page, layout=layout)
    assert state_word(page) == "On"
    set_projector(page, {"state": "off"})
    assert state_word(page) == "Standby"
    set_projector(page, {"state": "unavailable"})
    assert state_word(page) == "Unavailable"
    set_projector(page, {"state": "on"})
    assert state_word(page) == "On"
    # Anything else is not standby: Home Assistant's word for it (the harness has none, hence the raw state).
    set_projector(page, {"state": "unknown"})
    assert state_word(page) == "unknown"


def test_state_word_follows_chosen_power(page: Browser) -> None:
    """Like the controls, the word follows the power state the user chose, before the projector confirms."""
    mount(page, manual=True)
    page.js("T.click('[data-action=power]')")
    assert state_word(page) == "Standby"
    page.js("T.reject(0)")
    assert state_word(page) == "On"
    set_projector(page, {"state": "off"})
    page.js("T.click('[data-action=power]')")
    assert state_word(page) == "On"
    assert page.js("T.q('[data-action=power]').title") == "On"  # the power button's tooltip says the same
    assert not chips_enabled(page)  # the chips still wait for the projector to report on


def test_state_word_while_starting_up(page: Browser) -> None:
    """While the main board starts up the word says so; a source chosen meanwhile stays chosen (and pulses) until
    the projector shows it, however long that takes, as the integration answers only then."""
    mount(page, manual=True)
    set_projector(page, {"attributes": {"source": None, "starting_up": True}})
    assert state_word(page) == "Starting up"
    assert page.js("T.q('[data-action=power]').title") == "Starting up"
    assert chips_enabled(page)
    page.js("T.click('[data-source=\"Clock 2\"]')")
    page.js("T.tick(60000)")
    assert shown(page)["source"] == "Clock 2"
    assert page.js("T.q('[data-source=\"Clock 2\"]').classList.contains('pending')")
    # Another source while waiting: the latest choice shows and goes out at once (the integration then answers
    # the first call without sending it); the first call's answer neither ends the choice nor notifies.
    page.js("T.click('[data-source=\"Window\"]')")
    assert shown(page)["source"] == "Window"
    assert calls(page) == [
        ("media_player.select_source", "pending", {"source": "Clock 2"}),
        ("media_player.select_source", "pending", {"source": "Window"}),
    ]
    page.js("T.resolve(0)")
    page.js("T.tick(60000)")
    assert shown(page)["source"] == "Window"
    assert page.js("T.notifications") == []
    set_projector(page, {"attributes": {"source": "Window", "starting_up": False}})
    page.js("T.resolve(1)")
    assert state_word(page) == "On"
    assert shown(page)["source"] == "Window"
    assert shown(page)["pending"] == []
    assert len(calls(page)) == 2
    # In standby the word is Standby, whatever starting_up says.
    set_projector(page, {"state": "off", "attributes": {"starting_up": True}})
    assert state_word(page) == "Standby"


def test_overtaken_source_call_while_starting_up(page: Browser) -> None:
    """An earlier call failing neither ends the later choice nor notifies: the choice it sent was replaced, and the
    latest call reports how the latest choice went."""
    mount(page, manual=True)
    set_projector(page, {"attributes": {"source": None, "starting_up": True}})
    for source in ["Clock 2", "Window", "Clock 2"]:
        page.js(f"T.click('[data-source=\"{source}\"]')")
    assert [c[2]["source"] for c in calls(page)] == ["Clock 2", "Window", "Clock 2"]
    page.js("T.reject(1, 'Projector did not answer')")
    assert page.js("T.notifications") == []
    page.js("T.resolve(0)")  # same value as the latest choice, but an earlier call: no hold
    page.js("T.tick(60000)")
    assert shown(page)["source"] == "Clock 2"
    assert shown(page)["pending"] == ["source"]
    page.js("T.reject(2, 'Still starting up')")
    assert page.js("T.notifications") == ["Still starting up"]
    assert shown(page)["pending"] == []


def test_power_off_does_not_wait_for_sources_while_starting_up(page: Browser) -> None:
    """Switching off goes out without waiting for a source call held until the main board is up (up to two minutes):
    the integration switches off at once and then answers that call without sending it. Other calls in flight are
    still waited for, and outside a start-up a source call too (test_power_off_waits_and_drops_other_choices)."""
    mount(page, manual=True)
    set_projector(page, {"attributes": {"source": None, "starting_up": True}})
    page.js("T.click('[data-source=\"Window\"]')")
    page.js("T.slide('volume', 60)")
    page.js("T.click('[data-action=power]')")
    assert shown(page)["power"] is False
    assert shown(page)["source"] is None
    assert shown(page)["pending"] == ["power"]
    assert [c[0] for c in calls(page)] == ["media_player.select_source", "media_player.volume_set"]
    page.js("T.resolve(1)")
    assert calls(page)[2:] == [("media_player.turn_off", "pending", {})]
    set_projector(page, {"state": "off", "attributes": {"source": None, "starting_up": False}})
    page.js("T.resolve(2)")
    page.js("T.click('[data-action=power]')")  # on again: waits for the source call, as power does in standby
    assert len(calls(page)) == 3
    page.js("T.resolve(0)")  # answered once in standby, without error
    assert calls(page)[3:] == [("media_player.turn_on", "pending", {})]
    assert page.js("T.notifications") == []


def test_dialog_shares_the_cards_choices(page: Browser) -> None:
    """A source chosen on the card shows as chosen in the details dialog, and the other way round."""
    mount(page, manual=True)
    set_projector(page, {"attributes": {"source": None, "starting_up": True}})
    page.js("T.click('[data-source=\"Clock 2\"]')")
    open_dialog(page)
    inner = f"{INNER}.querySelector('.chips button.selected')?.dataset.source"
    assert page.js(inner) == "Clock 2"
    assert state_word(page, INNER) == "Starting up"
    page.js(f"{INNER}.querySelector('[data-source=\"Window\"]').click()")
    page.js("T.idle()")
    assert page.js(inner) == "Window"
    assert shown(page)["source"] == "Window"
    # While starting up, the dialog's choice goes out at once, as a second one on the card does (that the two share a
    # lane shows in test_choice_from_a_closed_dialog_goes_out_with_the_latest_hass).
    assert [c[2]["source"] for c in calls(page)] == ["Clock 2", "Window"]


DIALOG_CARD = "T.q('dialog').querySelector('sony-lspx-p1-card')"


def close_dialog(page: Browser) -> None:
    page.js(f"{INNER}.querySelector('[data-dialog=close]').click(); T.idle()")
    assert page.js(f"{DIALOG}.open") is False


def test_choice_from_a_closed_dialog_still_reports_its_error(page: Browser) -> None:
    """A source chosen in the dialog during a start-up may wait a minute or two: closing the dialog meanwhile
    still shows why it failed, and so does a choice on the card queued behind it."""
    mount(page, manual=True)
    set_projector(page, {"attributes": {"source": None, "starting_up": True}})
    open_dialog(page)
    page.js(f"{INNER}.querySelector('[data-source=\"Clock 2\"]').click()")
    page.js("T.idle()")
    close_dialog(page)
    page.js("T.reject(0, 'Still starting up')")
    assert page.js("T.notifications") == ["Still starting up"]
    # Chosen in the dialog again, then on the card once it is closed: the card's choice goes out after the dialog's.
    open_dialog(page)
    page.js(f"{INNER}.querySelector('[data-source=\"Clock 2\"]').click()")
    page.js("T.idle()")
    close_dialog(page)
    page.js("T.click('[data-source=\"Window\"]')")
    page.js("T.resolve(1)")
    assert [c[2]["source"] for c in calls(page)] == ["Clock 2", "Clock 2", "Window"]
    page.js("T.reject(2, 'Did not answer')")
    assert page.js("T.notifications") == ["Still starting up", "Did not answer"]


def test_choice_from_a_closed_dialog_goes_out_with_the_latest_hass(page: Browser) -> None:
    """The dialog's card gets no new hass once closed: a choice made in it and sent later goes through the card's."""
    mount(page, manual=True)
    page.js("T.click('[data-source=\"Clock 2\"]')")
    open_dialog(page)
    page.js(f"{INNER}.querySelector('[data-source=\"Window\"]').click()")
    page.js("T.idle()")  # waits for the card's call
    close_dialog(page)
    set_projector(page, {"attributes": {"volume_level": 0.5}})  # a new hass for the card only
    page.js("T.resolve(0)")
    assert calls(page)[1] == ("media_player.select_source", "pending", {"source": "Window"})
    assert page.js("T.calls[1].hass") == page.js("T.card._hass.serial")


def test_closed_dialog_does_not_settle_with_an_old_state(page: Browser) -> None:
    """The dialog's card gets no new states once closed: a choice made later on the card is not dropped by it."""
    mount(page, manual=True)
    set_projector(page, {"attributes": {"volume_level": 0.3}})
    open_dialog(page)
    page.js(f"{DIALOG_CARD}._setValue('volume', 40); T.idle()")
    close_dialog(page)
    set_projector(page, {"attributes": {"volume_level": 0.5}})  # changed elsewhere
    page.js("T.card._setValue('volume', 30); T.idle()")  # waits for the dialog's call
    page.js("T.tick(1000)")
    page.js("T.resolve(0)")
    assert [c[2] for c in calls(page)] == [{"volume_level": 0.4}, {"volume_level": 0.3}]


@pytest.mark.parametrize(
    ("language", "word"), [("de", "Nicht verfügbar"), ("ru", "Недоступно"), ("sv", "Inte tillgänglig")]
)
def test_state_word_translated_and_never_cut(page: Browser, language: str, word: str) -> None:
    """The word has a line of its own: a long name is cut, the word is not."""
    mount(page, layout="compact", width=320, language=language)
    page.js("T.card.setConfig({...T.card._config, name: 'Living room projector by the big window'}); T.idle()")
    set_projector(page, {"state": "unavailable"})
    assert state_word(page) == word
    sizes = page.js(
        "(() => { const n = T.q('[data-ref=name]'), s = T.q('[data-ref=state]');"
        " return {name: [n.scrollWidth, n.clientWidth], state: [s.scrollWidth, s.clientWidth]}; })()"
    )
    assert sizes["name"][0] > sizes["name"][1], sizes  # the name is cut (ellipsis)
    assert sizes["state"][0] <= sizes["state"][1], sizes


@pytest.mark.parametrize("width", [240, 200])
def test_state_word_stays_clear_of_battery(page: Browser, width: int) -> None:
    """On a very narrow card the word, on its own line, is cut with an ellipsis instead of running over the
    battery."""
    mount(page, layout="compact", width=width, language="de")
    set_projector(page, {"state": "unavailable"})
    edges = page.js(
        "(() => { const s = T.q('[data-ref=state]').getBoundingClientRect(),"
        " b = T.q('[data-ref=battery]').getBoundingClientRect(); return [s.right, b.left]; })()"
    )
    assert edges[0] <= edges[1], edges


HEADER = """(() => {
  const q = (s) => T.q(s), shown = (s) => { const e = q(s); return !!e && e.getClientRects().length > 0; };
  const box = (s) => {
    if (!shown(s)) return null;
    const b = q(s).getBoundingClientRect();
    return {left: b.left, right: b.right, top: b.top, bottom: b.bottom};
  };
  const n = q('[data-ref=name]'), s = q('[data-ref=state]');
  return {header: box('.header'), icon: box('[data-ref=icon]'), titles: box('.titles'), name: box('[data-ref=name]'),
    state: s.textContent ? box('[data-ref=state]') : null, battery: box('[data-ref=battery]'),
    power: box('[data-action=power]'), level: shown('[data-ref=battery] .level'), nameShown: n.clientWidth};
})()"""


@pytest.mark.parametrize("width", [150, 160, 170, 180, 200, 220, 240, 250, 280, 320])
@pytest.mark.parametrize(("language", "state"), [("en", "on"), ("en", "off"), ("de", "unavailable"), ("ru", "off")])
def test_narrow_header_keeps_its_parts_apart(page: Browser, width: int, language: str, state: str) -> None:
    """Down to a half-width card on a small phone, the header's parts never overlap, the power button stays
    inside the card and, on a narrow card, some of the name always shows."""
    mount(page, layout="compact", width=width, language=language)
    page.js("T.card.setConfig({...T.card._config, name: 'Living room projector'}); T.idle()")
    set_projector(page, {"state": state})
    h = page.js(HEADER)
    parts = [h[k] for k in ("icon", "titles", "battery", "power") if h[k]]
    for a, b in itertools.pairwise(parts):
        assert a["right"] <= b["left"] + 0.5, h
    assert h["power"]["right"] <= h["header"]["right"], h
    assert h["nameShown"] >= 30, h
    assert h["state"]["top"] >= h["name"]["bottom"] - 1, h  # the word has a line of its own
    assert h["state"]["right"] <= h["titles"]["right"] + 0.5, h


@pytest.mark.parametrize(("width", "level", "icon"), [(320, True, True), (239, False, True), (199, False, False)])
def test_narrow_header_gives_way_in_order(page: Browser, width: int, level: bool, icon: bool) -> None:
    """First the battery percentage goes, then the projector icon."""
    mount(page, layout="compact", width=width)
    set_projector(page, {"state": "off"})
    h = page.js(HEADER)
    assert h["level"] is level
    assert (h["icon"] is not None) is icon


BATTERY = "sensor.lspx_p1_battery"
CONNECTION = "sensor.lspx_p1_connection"
# Every state the header shows, with the battery levels that make its percentage widest and narrowest; while polls
# fail, every entity is unavailable, the battery too.
HEADER_STATES = {
    "on": {
        PROJECTOR: {"state": "on", "attributes": {"source": "HDMI", "starting_up": False}},
        BATTERY: {"state": "100"},
    },
    "starting": {
        PROJECTOR: {"state": "on", "attributes": {"source": None, "starting_up": True}},
        BATTERY: {"state": "5"},
    },
    "standby": {PROJECTOR: {"state": "off", "attributes": {"starting_up": False}}, BATTERY: {"state": "80"}},
    "unavailable": {PROJECTOR: {"state": "unavailable"}, BATTERY: {"state": "unavailable"}},
    # Why, in place of "Unavailable" (the longest English one, cut with an ellipsis on a narrow card).
    "in use elsewhere": {
        PROJECTOR: {"state": "unavailable"},
        BATTERY: {"state": "unavailable"},
        CONNECTION: {"state": "in_use_elsewhere"},
    },
    "unknown": {PROJECTOR: {"state": "unknown"}, BATTERY: {"state": "unknown"}, CONNECTION: {"state": "ok"}},
}
# Where each part of the header is, and whether it shows, rounded to a tenth of a pixel.
LAYOUT = """((root) => {
  const q = (s) => root.querySelector(s);
  const box = (s) => {
    const e = q(s);
    if (!e || !e.getClientRects().length) return null;
    const b = e.getBoundingClientRect(), r = (x) => Math.round(x * 10) / 10;
    return [r(b.left), r(b.top), r(b.width), r(b.height)];
  };
  return {header: box('.header'), icon: box('[data-ref=icon]'), name: box('[data-ref=name]'),
    state: box('[data-ref=state]'), battery: box('[data-ref=battery]'), level: box('[data-ref=battery] .level'),
    power: box('[data-action=power]'), nameShown: q('[data-ref=name]').clientWidth,
    word: q('[data-ref=state]').textContent};
})"""


def header_layouts(page: Browser, root: str) -> dict[str, dict]:
    layouts = {}
    for state, changes in HEADER_STATES.items():
        page.js(f"T.set({json.dumps(changes)})")
        layouts[state] = page.js(f"{LAYOUT}({root})")
    return layouts


def assert_same_layout(layouts: dict[str, dict]) -> None:
    words = {state: layout.pop("word") for state, layout in layouts.items()}
    assert all(words.values()), words  # a word in every state
    first, *others = layouts.values()
    for state, layout in layouts.items():
        assert layout == first, (state, words[state], layout, first)
    assert others


@pytest.mark.parametrize("width", [400, 320, 290, 250, 220, 200, 180, 160, 150])
@pytest.mark.parametrize("language", ["en", "de"])
@pytest.mark.parametrize("layout", ["compact", "full"])
def test_header_layout_ignores_the_state(page: Browser, width: int, language: str, layout: str) -> None:
    """The header's layout depends only on the card's width: whatever the state, its word and the battery level,
    the name and everything else keep their place and size, and the header its height."""
    for name in ["LSPX-P1", "Living room projector by the big window"]:
        mount(page, layout=layout, width=width, language=language)
        page.js(f"T.card.setConfig({{...T.card._config, name: {json.dumps(name)}}}); T.idle()")
        assert_same_layout(header_layouts(page, "T.card.shadowRoot"))


@pytest.mark.parametrize("width", [320, 400, 600])
def test_dialog_bar_layout_ignores_the_state(page: Browser, width: int) -> None:
    """So does the dialog's bar."""
    page.send("Emulation.setDeviceMetricsOverride", width=width, height=700, deviceScaleFactor=1, mobile=False)
    try:
        mount(page, layout="compact", language="de")
        page.js("T.card.setConfig({...T.card._config, name: 'Living room projector'}); T.idle()")
        open_dialog(page)
        assert_same_layout(header_layouts(page, INNER))
    finally:
        page.send("Emulation.clearDeviceMetricsOverride")


def test_unavailable_tells_why(page: Browser) -> None:
    """The Connection sensor's state stands in for "Unavailable" while it knows why, with the whole text as tooltip."""
    mount(page, layout="compact")
    state = "T.q('[data-ref=state]')"
    page.js(f"T.set({json.dumps({PROJECTOR: {'state': 'unavailable'}, CONNECTION: {'state': 'in_use_elsewhere'}})})")
    assert page.js(f"{state}.textContent") == "Probably in use elsewhere"
    assert page.js(f"{state}.title") == "Probably in use elsewhere"
    assert page.js("T.q('[data-action=power]').title") == "Probably in use elsewhere"
    # OK (the poll that failed has not been classified yet), or no word from the sensor: just Unavailable.
    for connection in ("ok", "unavailable", "unknown"):
        page.js(f"T.set({json.dumps({CONNECTION: {'state': connection}})})")
        assert page.js(f"{state}.textContent") == "Unavailable"
    page.js(f"T.set({json.dumps({PROJECTOR: {'state': 'on'}, CONNECTION: {'state': 'not_heard'}})})")
    assert page.js(f"{state}.textContent") == "On"
    assert page.js(f"{state}.title") == ""
    # A card on an older integration, without the sensor.
    mount(page, layout="compact", states={CONNECTION: None})
    page.js(f"T.set({json.dumps({PROJECTOR: {'state': 'unavailable'}})})")
    assert page.js(f"{state}.textContent") == "Unavailable"


def test_battery_unavailable_keeps_its_place(page: Browser) -> None:
    """An unavailable battery shows as unknown; only a battery without a state (disabled) has no chip."""
    mount(page, layout="compact")
    page.js(f"T.set({json.dumps({BATTERY: {'state': 'unavailable'}})})")
    assert page.js("T.q('[data-ref=battery] ha-icon').getAttribute('icon')") == "mdi:battery-unknown"
    assert page.js("T.q('[data-ref=battery] .level').textContent") == "\N{EN DASH}"
    mount(page, layout="compact", states={BATTERY: None})
    assert page.js("T.q('[data-ref=battery]').childElementCount") == 0


@pytest.mark.parametrize(
    ("level", "charge", "icon"),
    [
        ("80", "discharging", "mdi:battery-80"),
        ("84", "charging", "mdi:battery-charging-80"),
        ("100", "full", "mdi:battery-charging-100"),
        ("100", "discharging", "mdi:battery"),
        ("3", "discharging", "mdi:battery-outline"),
        ("3", "charging", "mdi:battery-charging-outline"),
    ],
)
def test_battery_icon(page: Browser, level: str, charge: str, icon: str) -> None:
    mount(page, layout="compact")
    page.js(f"T.set({json.dumps({BATTERY: {'state': level}, 'sensor.lspx_p1_charge_state': {'state': charge}})})")
    assert page.js("T.q('[data-ref=battery] ha-icon').getAttribute('icon')") == icon


def test_dialog_bar_keeps_battery_percentage(page: Browser) -> None:
    """The narrow-card rules leave the dialog's bar alone."""
    page.send("Emulation.setDeviceMetricsOverride", width=320, height=700, deviceScaleFactor=1, mobile=False)
    try:
        mount(page, layout="compact", width=150)
        open_dialog(page)
        assert page.js(f"{INNER}.querySelector('[data-ref=battery] .level').getClientRects().length") == 1
    finally:
        page.send("Emulation.clearDeviceMetricsOverride")


DIALOG = "T.q('dialog')"
INNER = f"{DIALOG}.querySelector('sony-lspx-p1-card').shadowRoot"


def open_dialog(page: Browser) -> None:
    page.js("window.moreInfo = []; document.addEventListener('hass-more-info', (e) => moreInfo.push(e.detail))")
    page.js("T.click('[data-action=details]')")
    assert page.js(f"{DIALOG}.open") is True


def test_dialog_bar_holds_battery_and_power(page: Browser) -> None:
    """In the dialog, the card's first line is the dialog's bar: no separate row for battery and power."""
    mount(page, layout="standard")
    open_dialog(page)
    bar = page.js(
        f"[...{INNER}.querySelector('.header').querySelectorAll('[data-dialog], [data-ref], [data-action]')]"
        ".map((el) => el.dataset.dialog || el.dataset.ref || el.dataset.action)"
    )
    assert bar == ["close", "details", "name", "state", "battery", "power", "history", "settings"]
    assert page.js(f"{INNER}.querySelector('[data-ref=name]').textContent") == "LSPX-P1"
    assert page.js(f"{INNER}.querySelector('[data-ref=icon]')") is None
    assert page.js(f"{INNER}.querySelectorAll('.header').length") == 1
    # The dialog draws nothing above the card inside.
    assert page.js(f"{DIALOG}.firstElementChild.className") == "dialog-content"
    set_projector(page, {"state": "off"})
    assert state_word(page, INNER) == "Standby"


def test_dialog_bar_stays_put(page: Browser) -> None:
    mount(page, layout="standard")
    open_dialog(page)
    page.js(f"{DIALOG}.style.maxHeight = '300px'")  # a short window
    content = f"{DIALOG}.querySelector('.dialog-content')"
    assert page.js(f"{content}.scrollHeight > {content}.clientHeight + 100")
    page.js(f"{content}.scrollTop = 100")
    assert page.js(f"{content}.scrollTop") == 100
    tops = page.js(
        f"[{content}.getBoundingClientRect().top, {INNER}.querySelector('.header').getBoundingClientRect().top]"
    )
    assert abs(tops[0] - tops[1]) < 1, tops
    assert page.js(f"{content}.scrollWidth <= {content}.clientWidth")  # nothing sticks out sideways


@pytest.mark.parametrize("width", [320, 360, 390])
@pytest.mark.parametrize(("state", "word"), [("off", "Standby"), ("unavailable", "Nicht verfügbar")])
def test_dialog_bar_fits_on_a_phone(page: Browser, width: int, state: str, word: str) -> None:
    """At phone width the word goes under the name, which keeps the bar's width for the name, and nothing
    spills out. Whether the name and word fit depends on the font: the harness's is wider than Home
    Assistant's (Roboto), which fits both at 320 px, so only the usual phone width is checked for that."""
    page.send("Emulation.setDeviceMetricsOverride", width=width, height=700, deviceScaleFactor=1, mobile=False)
    try:
        mount(page, layout="compact", language="de")
        set_projector(page, {"state": state})
        open_dialog(page)
        sizes = page.js(
            f"(() => {{ const r = {INNER}, rect = (s) => r.querySelector(s).getBoundingClientRect();"
            " const n = r.querySelector('[data-ref=name]'), s = r.querySelector('[data-ref=state]');"
            " return {name: [n.scrollWidth, n.clientWidth], state: [s.scrollWidth, s.clientWidth],"
            " nameBottom: rect('[data-ref=name]').bottom, stateTop: rect('[data-ref=state]').top,"
            " right: rect('[data-dialog=settings]').right, width: rect('.header').right}; })()"
        )
        assert sizes["stateTop"] >= sizes["nameBottom"] - 1, sizes
        assert sizes["right"] <= sizes["width"], sizes
        if width >= 390:
            assert sizes["name"][0] <= sizes["name"][1], sizes
            assert sizes["state"][0] <= sizes["state"][1], sizes
        assert state_word(page, INNER) == word
    finally:
        page.send("Emulation.clearDeviceMetricsOverride")


@pytest.mark.parametrize("button", ["close", "history", "settings"])
def test_dialog_bar_buttons(page: Browser, button: str) -> None:
    """Close closes the dialog; history and settings close it and open Home Assistant's dialog there."""
    mount(page, layout="compact")
    open_dialog(page)
    page.js(f"{INNER}.querySelector('[data-dialog={button}]').click()")
    assert page.js(f"{DIALOG}.open") is False
    expected = [] if button == "close" else [{"entityId": "media_player.lspx_p1", "view": button}]
    assert page.js("moreInfo") == expected


def test_dialog_opens_on_close_button(page: Browser) -> None:
    """showModal() does not look into the card's shadow root: the card puts focus on Close itself."""
    mount(page, layout="standard")
    open_dialog(page)
    assert page.js(f"{INNER}.activeElement?.dataset.dialog") == "close"
    assert page.js(f"{DIALOG}.getAttribute('aria-label')") == "LSPX-P1"
    assert page.js(f"{INNER}.querySelector('[data-dialog=close]').getAttribute('aria-label')") == "Close"


@pytest.mark.parametrize("how", ["click", "Enter"])
def test_dialog_name_opens_entity_dialog(page: Browser, how: str) -> None:
    mount(page, layout="standard")
    open_dialog(page)
    name = f"{INNER}.querySelector('[data-action=details]')"
    if how == "click":
        page.js(f"{name}.click()")
    else:
        page.js(f"{name}.dispatchEvent(new KeyboardEvent('keydown', {{key: 'Enter', bubbles: true}}))")
    assert page.js(f"{DIALOG}.open") is False
    assert page.js("moreInfo") == [{"entityId": "media_player.lspx_p1", "view": "info"}]


def test_dialog_battery_opens_battery_dialog(page: Browser) -> None:
    mount(page, layout="standard")
    open_dialog(page)
    page.js(f"{INNER}.querySelector('[data-ref=battery]').click()")
    assert page.js(f"{DIALOG}.open") is False
    assert page.js("moreInfo") == [{"entityId": "sensor.lspx_p1_battery"}]


@pytest.mark.parametrize("key", ["Enter", " ", "a"])
@pytest.mark.parametrize("part", ["details", "battery"])
def test_header_works_from_the_keyboard(page: Browser, part: str, key: str) -> None:
    """The name and the battery act as buttons: Enter and Space press them (without scrolling the page)."""
    mount(page, layout="full")
    page.js("window.moreInfo = []; document.addEventListener('hass-more-info', (e) => moreInfo.push(e.detail))")
    selector = "[data-action=details]" if part == "details" else "[data-ref=battery]"
    init = json.dumps({"key": key, "bubbles": True, "cancelable": True})
    not_prevented = page.js(f"T.q('{selector}').dispatchEvent(new KeyboardEvent('keydown', {init}))")
    opened = {"entityId": PROJECTOR, "view": "info"} if part == "details" else {"entityId": BATTERY}
    assert not_prevented is (key == "a")
    assert page.js("moreInfo") == ([] if key == "a" else [opened])


def test_dialog_power_button(page: Browser) -> None:
    """Power in the bar is the card's own (optimistic, through the lanes), as on the dashboard."""
    mount(page, layout="standard", manual=True)
    open_dialog(page)
    page.js(f"{INNER}.querySelector('[data-action=power]').click()")
    assert calls(page) == [("media_player.turn_off", "pending", {})]
    assert state_word(page, INNER) == "Standby"
    assert page.js(f"{INNER}.querySelector('input[data-slider=volume]').disabled")
