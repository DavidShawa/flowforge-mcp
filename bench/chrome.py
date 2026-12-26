"""One page in a headless Chrome, driven with the Chrome DevTools Protocol.

It goes through a pair of pipes, so it needs no open port and no library for web sockets.
"""

import fcntl
import json
import os
import select
import shutil
import subprocess
import tempfile
import time
from base64 import b64decode
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from bench.dataset import Refused

PLACES = (
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "google-chrome",
    "chromium",
)
SECONDS_TO_ANSWER = 30


@dataclass(frozen=True)
class Box:
    """A part of the page, in CSS pixels."""

    x: float
    y: float
    width: float
    height: float


def find_chrome() -> str:
    for place in PLACES:
        if found := shutil.which(place):
            return found
    raise Refused(f"Chrome is missing. Install Google Chrome. Looked for: {', '.join(PLACES)}.")


class Page:
    """Not for several threads at once."""

    def __init__(self, commands: int, answers: int) -> None:
        self._commands, self._answers = commands, answers
        self._read = b""
        self._last = 0
        self._session: str | None = None
        target = self.ask("Target.createTarget", url="about:blank")["targetId"]
        attached = self.ask("Target.attachToTarget", targetId=target, flatten=True)
        self._session = attached["sessionId"]

    def ask(self, method: str, **params: Any) -> dict[str, Any]:
        self._last += 1
        command = {"id": self._last, "method": method, "params": params}
        if self._session:
            command["sessionId"] = self._session
        left = json.dumps(command).encode() + b"\0"
        while left:
            left = left[os.write(self._commands, left) :]
        until = time.monotonic() + SECONDS_TO_ANSWER
        while True:
            message = self._next_message(until, method)
            if message.get("id") != self._last:
                continue  # an event
            if "error" in message:
                raise RuntimeError(f"Chrome refused {method}: {message['error']['message']}")
            result: dict[str, Any] = message["result"]
            return result

    def _next_message(self, until: float, method: str) -> dict[str, Any]:
        while b"\0" not in self._read:
            ready, _, _ = select.select([self._answers], [], [], max(until - time.monotonic(), 0))
            if not ready:
                raise RuntimeError(f"Chrome did not answer {method} in {SECONDS_TO_ANSWER} s")
            more = os.read(self._answers, 1 << 20)
            if not more:
                raise RuntimeError(f"Chrome ended before it answered {method}")
            self._read += more
        text, _, self._read = self._read.partition(b"\0")
        message: dict[str, Any] = json.loads(text)
        return message

    def evaluate(self, script: str) -> Any:
        answer = self.ask("Runtime.evaluate", expression=script, awaitPromise=True)
        if failure := answer.get("exceptionDetails"):
            raise RuntimeError(f"{script} failed: {failure}")
        return answer["result"].get("value")

    def wait_for(self, condition: str, seconds: float = 15) -> None:
        until = time.monotonic() + seconds
        while not self.evaluate(f"Boolean({condition})"):
            if time.monotonic() > until:
                raise RuntimeError(f"The page never came to: {condition}")
            time.sleep(0.05)

    def resize(self, width: int, height: int, scale: float) -> None:
        self.ask(
            "Emulation.setDeviceMetricsOverride",
            width=width,
            height=height,
            deviceScaleFactor=scale,
            mobile=False,
        )

    def picture(self, box: Box | None = None) -> bytes:
        """A PNG of what is in view, or of a part of the page."""
        clip = {"clip": vars(box) | {"scale": 1}} if box else {}
        return b64decode(self.ask("Page.captureScreenshot", format="png", **clip)["data"])


@contextmanager
def chrome() -> Iterator[Page]:
    """With a profile of its own, which is deleted at the end. Raises Refused without Chrome."""
    program = find_chrome()
    # Chrome reads its commands from descriptor 3 and answers on 4. Higher ones here cannot be in
    # the way of these two when the shell puts them there.
    theirs_in, commands = os.pipe()
    answers, theirs_out = os.pipe()
    give_in, give_out = (fcntl.fcntl(end, fcntl.F_DUPFD, 10) for end in (theirs_in, theirs_out))
    os.close(theirs_in)
    os.close(theirs_out)
    with tempfile.TemporaryDirectory(
        prefix="flowforge-chrome-", ignore_cleanup_errors=True
    ) as profile:
        process = subprocess.Popen(
            [
                "/bin/bash",
                "-c",
                f'exec "$@" 3<&{give_in} 4>&{give_out}',
                "chrome",
                program,
                "--headless",
                "--remote-debugging-pipe",
                f"--user-data-dir={Path(profile)}",
                "--no-first-run",
                "--hide-scrollbars",
                "--force-color-profile=srgb",
            ],
            pass_fds=(give_in, give_out),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        os.close(give_in)
        os.close(give_out)
        try:
            yield Page(commands, answers)
        finally:
            process.terminate()
            try:
                process.wait(10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
            os.close(commands)
            os.close(answers)
