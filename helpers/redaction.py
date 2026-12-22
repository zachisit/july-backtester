"""helpers/redaction.py

Keeps the Polygon API key out of log lines (#578).

Every Polygon request carries the key in its query string as ``apiKey=...``.
requests and urllib3 copy the full request URL into their exception messages
("429 Client Error: Too Many Requests for url: ...", "Max retries exceeded
with url: ...") and into some of urllib3's own log records, so logging the
exception logs the key. ``redact_api_key`` replaces only the key's value and
keeps the host, path, status and other query parameters for debugging.
"""

import logging
import re

_API_KEY = re.compile(r"(apiKey=)[^&\s'\"]+")

# The urllib3 loggers whose records print a request URL (urllib3 2.8):
# connectionpool when it retries a broken connection (WARNING, so main.py's
# run log keeps it) and for every request and status retry (DEBUG);
# connection when it cannot parse a response's headers (WARNING); util.retry
# for every retry it counts (DEBUG).
_URLLIB3_LOGGERS = ("urllib3.connection", "urllib3.connectionpool", "urllib3.util.retry")


def redact_api_key(text) -> str:
    """``str(text)`` with every ``apiKey=`` value replaced by ``***``.

    ``text`` can be an exception, a URL or any other object.
    """
    return _API_KEY.sub(r"\1***", str(text))


class _RedactApiKey(logging.Filter):
    """Applies :func:`redact_api_key` to a record's formatted message."""

    def filter(self, record):
        message = record.getMessage()
        redacted = redact_api_key(message)
        if redacted != message:
            record.msg, record.args = redacted, ()
        return True


_FILTER = _RedactApiKey()


def install_urllib3_redaction():
    """Add the redaction filter to the urllib3 loggers that print request URLs.

    A logger holds a filter only once, so calling this again changes nothing.
    """
    for name in _URLLIB3_LOGGERS:
        logging.getLogger(name).addFilter(_FILTER)
