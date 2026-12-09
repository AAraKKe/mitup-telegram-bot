import asyncio
import hashlib
import time
from collections import OrderedDict

from mitup_bot.patreon import oauth

MAX_TRACKED_CODES = 256

# Resolves to whether the exchange succeeded.
ExchangeAttempt = asyncio.Future[bool]


class CodeExchanges:
    """The Patreon authorization codes this process has exchanged, keyed by a hash of the code.

    Patreon accepts a code once, so a browser that replays the callback must be answered from the first
    attempt. In-process memory is enough because the web server runs exactly one worker in one task.
    """

    def __init__(self, max_entries: int = MAX_TRACKED_CODES, lifetime_seconds: float = oauth.STATE_TTL_SECONDS):
        self.max_entries = max_entries
        self.lifetime_seconds = lifetime_seconds
        self.attempts: OrderedDict[str, tuple[ExchangeAttempt, float]] = OrderedDict()

    @staticmethod
    def key_for(code: str) -> str:
        return hashlib.sha256(code.encode()).hexdigest()

    def earlier_attempt(self, code: str) -> ExchangeAttempt | None:
        entry = self.attempts.get(self.key_for(code))
        if entry is None or entry[1] <= time.monotonic():
            return None
        return entry[0]

    def begin(self, code: str) -> ExchangeAttempt:
        attempt: ExchangeAttempt = asyncio.get_running_loop().create_future()
        self.attempts[self.key_for(code)] = (attempt, time.monotonic() + self.lifetime_seconds)
        while len(self.attempts) > self.max_entries:
            self.attempts.popitem(last=False)
        return attempt

    def finish(self, code: str, attempt: ExchangeAttempt, succeeded: bool):
        """Settle the attempt for waiting duplicates; a failed one is forgotten so a retry can run."""
        if not attempt.done():
            attempt.set_result(succeeded)
        key = self.key_for(code)
        if not succeeded and key in self.attempts and self.attempts[key][0] is attempt:
            del self.attempts[key]


CODE_EXCHANGES = CodeExchanges()
