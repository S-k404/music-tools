"""
Ask Shazam about one song at a time, at a pace it accepts.

Shazam answers a burst of requests with HTTP 429 and then refuses everything for a while (8 requests at once get 6
refusals). shazamio's own default is to retry a 429 up to 20 times, which keeps that block going and outlasts any
timeout, so its retries are switched off here and the pacing is done in one place: requests are spaced out, a refusal
makes the next one wait (longer each time), and the spacing widens after a refusal and narrows while things go well.
"""

import asyncio
import time
from contextlib import asynccontextmanager

from common import STOP, log, yellow

# Measured: when strict, about 4 requests get through and then roughly one every 30 seconds
MIN_GAP = 3.0            # seconds between requests while Shazam is answering
MAX_GAP = 45.0
STRICT_GAP = 35.0        # what a song costs when it's strict, for the time estimate
FIRST_PAUSE = 30.0       # after a refusal; doubles while refusals keep coming
MAX_PAUSE = 120.0
PATIENCE = 10 * 60.0     # nothing but refusals for this long: stop asking for the rest of this run
RETRY_PAUSE = 5.0        # after a network error
GIVE_UP_AFTER = 4        # network errors in a row: offline, or Shazam is down
TIMEOUT = 30             # seconds for one request


class Unavailable(Exception):
    """Shazam couldn't be asked about this song. The message says why, in plain words."""


class Unreadable(Exception):
    """This file couldn't be turned into a fingerprint (damaged, or not audio)."""


def _named(error: BaseException, name: str) -> bool:
    return any(kind.__name__ == name for kind in type(error).__mro__)


@asynccontextmanager
async def open_shazam():
    """A shazamio client that reports a refusal at once instead of retrying it on its own."""
    import shazamio
    if not hasattr(shazamio, "HTTPClient"):   # an older shazamio: no way to switch its retries off
        async with shazamio.Shazam() as shazam:
            yield shazam
        return
    from aiohttp_retry import ExponentialRetry
    async with shazamio.HTTPClient(retry_options=ExponentialRetry(attempts=1)) as http:
        async with shazamio.Shazam(http_client=http) as shazam:
            yield shazam


def _span(seconds: float) -> str:
    return f"{max(1, round(seconds / 60))} min" if seconds < 90 * 60 else f"{seconds / 3600:.1f} hours"


def estimate(songs: int) -> str:
    """How long asking about this many songs takes, from Shazam keeping up to Shazam being strict."""
    return f"{_span(songs * MIN_GAP)} if it keeps up, {_span(songs * STRICT_GAP)} if it's strict"


class Pacer:
    def __init__(self, shazam, clock=time.monotonic, sleep=asyncio.sleep, say=log):
        self.shazam, self.clock, self.sleep, self.say = shazam, clock, sleep, say
        self.gap = MIN_GAP
        self.pause = FIRST_PAUSE
        self.next_at = clock()
        self.refused_since = None
        self.errors = 0          # network errors in a row
        self.stopped = ""        # why nothing more is asked in this run

    async def _wait(self) -> None:
        """Until the next request is due, in short steps so Ctrl-C is noticed."""
        while not STOP.is_set():
            left = self.next_at - self.clock()
            if left <= 0:
                return
            await self.sleep(min(left, 0.5))
        raise Unavailable("stopped")

    def _refused(self) -> None:
        now = self.clock()
        self.refused_since = now if self.refused_since is None else self.refused_since
        if now - self.refused_since >= PATIENCE:
            self.stopped = f"Shazam kept refusing for {int(PATIENCE // 60)} minutes (rate limit)"
            raise Unavailable(self.stopped)
        self.gap = min(MAX_GAP, self.gap * 1.5)
        self.next_at = now + self.pause
        self.say(yellow(f"  Shazam asked us to slow down: waiting {self.pause:.0f}s "
                        "(Ctrl-C stops; songs already looked up are remembered)"))
        self.pause = min(MAX_PAUSE, self.pause * 2)

    def _answered(self) -> None:
        self.refused_since, self.errors, self.pause = None, 0, FIRST_PAUSE
        self.gap = max(MIN_GAP, self.gap * 0.95)

    async def recognize(self, path) -> dict:
        """Shazam's answer for one file. Raises Unreadable or Unavailable."""
        tried = 0
        while True:
            if self.stopped:
                raise Unavailable(self.stopped)
            await self._wait()
            self.next_at = self.clock() + self.gap
            try:
                answer = await asyncio.wait_for(self.shazam.recognize(str(path)), TIMEOUT)
            except Exception as e:
                if _named(e, "SignatureError"):
                    raise Unreadable(str(e)) from e
                if _named(e, "RateLimited"):
                    self._refused()
                    continue
                self.errors += 1
                tried += 1
                if self.errors >= GIVE_UP_AFTER:
                    self.stopped = "no answer from Shazam (offline, or the service is down)"
                    raise Unavailable(self.stopped) from e
                if tried >= 2:
                    raise Unavailable(f"no answer from Shazam ({type(e).__name__})") from e
                self.next_at = self.clock() + RETRY_PAUSE
                continue
            self._answered()
            return answer
