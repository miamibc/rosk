"""How long to leave a service alone after a failed sync.

Every kind of trouble slows Rosk down: repeated failures wait longer and longer, and when Google
itself says "too many requests" the wait is long from the start and nothing shortens it."""

import random
import time

from .http import HttpError, is_rate_limit

FIRST, LONGEST = 60, 60 * 60                 # server and account errors
OFFLINE_LONGEST = 15 * 60                    # no connection
LIMITED_FIRST, LIMITED_LONGEST = 15 * 60, 6 * 60 * 60  # Google asked to slow down
RETRY_AFTER_LONGEST = 24 * 60 * 60
RECONNECT_GAP = 30                           # a flapping network does not cause more than this


def as_http_error(e):
    """The HttpError that describes any exception of a sync, looking through wrappers.
    Status 0 is "no connection"; None is returned when the trouble is not an HTTP one."""
    seen = 0
    while e is not None and seen < 5:
        if isinstance(e, HttpError):
            return e
        code = getattr(e, "code", None)  # gkeepapi's APIException, urllib's HTTPError
        if isinstance(code, int):
            return HttpError(code, str(e), str(e))
        if isinstance(e, OSError):  # includes requests' exceptions and timeouts
            return HttpError(0, str(e))
        e, seen = e.__cause__, seen + 1
    return None


class Backoff:
    def __init__(self):
        self.failures = 0
        self.until = 0       # no requests before this time
        self.limited = False  # Google asked for the pause: the user cannot skip it either
        self.offline = False
        self.failed_at = 0

    def failed(self, error):
        """Counts a failure and returns the pause in seconds."""
        http = as_http_error(error)
        self.failures += 1
        self.limited = http is not None and is_rate_limit(http.status, http.body)
        self.offline = http is not None and http.status == 0
        if self.limited:
            first, longest = LIMITED_FIRST, LIMITED_LONGEST
        else:
            first, longest = FIRST, OFFLINE_LONGEST if self.offline else LONGEST
        pause = min(first * 2 ** min(self.failures - 1, 20), longest)
        pause *= random.uniform(1, 1.2)  # never in step with other clients
        if http is not None and http.retry_after:
            self.limited = True
            pause = max(pause, min(http.retry_after, RETRY_AFTER_LONGEST))
        self.failed_at = time.time()
        self.until = self.failed_at + pause
        return pause

    def ok(self):
        self.__init__()

    def waiting(self):
        return time.time() < self.until

    def skip(self):
        """The user pressed Refresh: try now, unless Google asked to wait."""
        if not self.limited:
            self.until = 0

    def reconnected(self):
        """The network is back: no reason to wait out a pause caused by its absence."""
        if self.offline and not self.limited:
            self.until = min(self.until, self.failed_at + RECONNECT_GAP)
