"""Tiny JSON-over-HTTPS helper on top of urllib (runs in the sync worker thread)."""

import email.utils
import http.client
import json
import time
import urllib.error
import urllib.parse
import urllib.request


# Google also reports exhausted quotas as 403 with one of these reasons
LIMIT_REASONS = ("ratelimitexceeded", "quotaexceeded", "dailylimitexceeded", "resource_exhausted",
                 "rate_limit_exceeded")


def is_rate_limit(status, body=""):
    return status == 429 or (status == 403 and any(r in body.lower() for r in LIMIT_REASONS))


def parse_retry_after(value):
    """Seconds to wait from a Retry-After header (a number or a date), or None."""
    if not value:
        return None
    try:
        return max(0, int(value))
    except ValueError:
        pass
    try:
        return max(0, email.utils.parsedate_to_datetime(value).timestamp() - time.time())
    except (TypeError, ValueError):
        return None


class HttpError(Exception):
    def __init__(self, status: int, message: str, body: str = "", retry_after=None):
        super().__init__(f"HTTP {status}: {message}")
        self.status = status
        self.body = body
        self.retry_after = retry_after

    @property
    def retryable(self) -> bool:
        """The trouble is with the connection, the server, the account or the quota, not with
        this one request: the sync stops, and everything else waits too."""
        return (self.status in (0, 401, 408) or self.status >= 500
                or is_rate_limit(self.status, self.body))


class AuthError(HttpError):
    pass


def request(method: str, url: str, token: str, params=None, body=None, timeout=30):
    if params:
        clean = {k: v for k, v in params.items() if v is not None}
        url += "?" + urllib.parse.urlencode(clean)
    data = None
    headers = {"Authorization": "Bearer " + token, "Accept": "application/json"}
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as e:
        text = e.read().decode(errors="replace")
        message = text
        try:
            message = json.loads(text)["error"]["message"]
        except Exception:
            pass
        cls = AuthError if e.code == 401 else HttpError
        raise cls(e.code, message, text,
                  parse_retry_after(e.headers.get("Retry-After"))) from None
    except (urllib.error.URLError, TimeoutError, ConnectionError, OSError,
            http.client.HTTPException) as e:
        raise HttpError(0, f"network error: {e}") from None
    if not raw:
        return None
    try:
        return json.loads(raw)
    except ValueError:  # the sign-in page of a public Wi-Fi, for example
        raise HttpError(0, "not an answer from Google") from None
