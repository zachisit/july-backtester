"""helpers/redaction.py

Keeps the Polygon API key out of log lines (#578).

Every Polygon request carries the key in its query string as ``apiKey=...``.
requests and urllib3 copy the full request URL into their exception messages
("429 Client Error: Too Many Requests for url: ...", "Max retries exceeded
with url: ..."), so logging the exception logs the key. ``redact_api_key``
replaces only the key's value and keeps the host, path, status and other
query parameters for debugging.
"""

import re

_API_KEY = re.compile(r"(apiKey=)[^&\s'\"]+")


def redact_api_key(text) -> str:
    """``str(text)`` with every ``apiKey=`` value replaced by ``***``.

    ``text`` can be an exception, a URL or any other object.
    """
    return _API_KEY.sub(r"\1***", str(text))
