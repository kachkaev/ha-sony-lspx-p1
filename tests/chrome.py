"""A headless Chrome for the card tests (test_card_ui.py): finds it, starts it and drives it.

It speaks the DevTools protocol on a pipe, so no ports; tools/screenshots/capture.py has a client of its own, over a
WebSocket.
"""

from __future__ import annotations

import fcntl
import importlib.util
import json
import os
import select
import shutil
import subprocess
import sys
import tempfile
import time
import warnings
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parent.parent
HARNESS = (REPO / "tests" / "card" / "harness.html").as_uri()
TIMEOUT = 15  # for each reply once Chrome is up
# The first reply waits for Chrome to start. On a fresh CI runner, Chrome's files have to come off a cold disk first:
# probes on 20 GitHub runners took 0.7 to 31 s for the first start (as long as `google-chrome --version` took 0.1 to
# 12 s), and 0.2 s for every start after it. If Chrome is still silent, it is started once more before failing.
START_TIMEOUT = 60
START_ATTEMPTS = 2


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
