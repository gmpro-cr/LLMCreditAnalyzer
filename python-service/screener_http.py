"""One polite GET for Screener.in. Retries a rate limit, then says so.

A 429 on a detail request used to be logged and skipped, and the memo was built
on what was left: a missing debt split read as "no repayments" and a missing
consolidated page silently became the standalone accounts.
"""
import logging
import time

import httpx

logger = logging.getLogger(__name__)

_WAITS = (3, 8)  # seconds before the second and third tries


class SourceBusy(Exception):
    """Screener is limiting requests or not answering. Retryable, and not the same
    thing as "this company has no accounts"."""


def get(url: str, **kw):
    """The response for any status except a persistent 429 / 5xx / network failure, which raise."""
    why = ""
    for wait in (*_WAITS, None):
        retry_after = ""
        try:
            r = httpx.get(url, follow_redirects=True, **kw)
            if r.status_code != 429 and r.status_code < 500:
                return r
            why = f"HTTP {r.status_code}"
            retry_after = r.headers.get("retry-after") or ""
        except httpx.HTTPError as e:
            why = type(e).__name__
        if wait is not None:
            time.sleep(min(int(retry_after), 15) if retry_after.isdigit() else wait)
    logger.warning(f"[Screener] giving up on {url}: {why}")
    raise SourceBusy("Screener is limiting requests")
