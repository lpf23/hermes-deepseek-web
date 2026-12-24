"""DeepSeek Search & Fetch as a Hermes web backend.

- ``search``: ``POST https://api.deepseek.com/v1/tools/search`` with ``{"query", "count"}``.
- ``extract``: ``POST https://api.deepseek.com/v1/tools/fetch`` with ``{"url"}``, one request
  per URL, run concurrently.

Both need ``DEEPSEEK_API_KEY`` (https://platform.deepseek.com/api_keys), read through Hermes'
secret scope. It is the same key Hermes uses for DeepSeek models.

DeepSeek bills each successful request ($0.75 per 1,000), so inputs the API would reject are
refused here, before a request is made. Failed requests are not billed, so the statuses DeepSeek
says to retry (408, 429, 5xx) and connection failures are retried a couple of times before the
error reaches the agent. Every attempt in one call fits a time budget that ends before Hermes'
own extract timeout, so a slow page never costs the pages already fetched.

Rate limits are per account, across all keys: Search 100 requests a second, Fetch 25 a second
plus an unpublished per-domain limit.
"""

from __future__ import annotations

import asyncio
import logging
import random
import time
from http.cookiejar import CookieJar, DefaultCookiePolicy
from typing import Any, Union
from urllib.parse import urlsplit

import httpx

from agent.secret_scope import get_secret
from agent.web_search_provider import WebSearchProvider

logger = logging.getLogger(__name__)

VERSION = "0.2.1"
KEY_ENV = "DEEPSEEK_API_KEY"
KEY_URL = "https://platform.deepseek.com/api_keys"
TOP_UP_URL = "https://platform.deepseek.com/top_up"
STATUS_URL = "https://status.deepseek.com/"
SEARCH_URL = "https://api.deepseek.com/v1/tools/search"
FETCH_URL = "https://api.deepseek.com/v1/tools/fetch"

TIMEOUT = 60.0
SEARCH_LIMIT_DEFAULT = 5
SEARCH_LIMIT_MAX = 50
QUERY_MAX = 128
URL_MAX = 8192
# Fetch allows 25 requests a second per account but also limits each domain, at a rate DeepSeek
# does not publish; agents often read several pages from one site, so stay modest.
CONCURRENCY = 5
# DeepSeek's guidance: retry 408, 429 and 5xx after waiting; other 4xx need a changed request.
MAX_RETRIES = 2
RETRY_DELAYS = (1.0, 3.0)
RETRY_AFTER_MAX = 10.0
# Hermes cancels an extract() call that runs past web.extract_timeout (120 s by default) and
# replaces every page in it with a timeout error, even pages already fetched. All attempts in one
# call, waits included, end within this budget so the call always returns first.
CALL_BUDGET = 100.0
# A retry is skipped when less time than this would be left for it.
MIN_ATTEMPT_TIME = 5.0
# How often a wait checks whether the user stopped the agent.
_POLL = 0.25
# These failures happen before DeepSeek receives the request, so sending it again is safe.
_CONNECT_ERRORS = (httpx.ConnectError, httpx.ConnectTimeout)
_MESSAGE_MAX = 300

_BASE_HEADERS = {
    "Accept": "application/json",
    "User-Agent": f"hermes-deepseek-web/{VERSION}",
}

MISSING_KEY = f"DeepSeek Search and Fetch require {KEY_ENV}. Get a key at {KEY_URL} and set it with `hermes tools`."

# What one attempt produced: DeepSeek's response, or the transport error that stopped it.
Outcome = Union[httpx.Response, httpx.HTTPError]


class DeepSeekError(Exception):
    """A failure whose message is safe to hand to the model."""


def _api_key() -> str:
    return (get_secret(KEY_ENV, "") or "").strip()


def _limit(value: Any) -> int:
    """The result count to ask for: 1-50, with 0, ``None`` or anything that isn't a number meaning 5."""
    try:
        count = int(value)
    except (TypeError, ValueError, OverflowError):
        count = 0
    return max(1, min(count or SEARCH_LIMIT_DEFAULT, SEARCH_LIMIT_MAX))


def _headers(api_key: str) -> dict[str, str]:
    return {**_BASE_HEADERS, "Authorization": f"Bearer {api_key}"}


def _client_options() -> dict[str, Any]:
    """Keyword arguments for every ``httpx`` client. The jar refuses all cookies, so nothing
    DeepSeek or a CDN in front of it sets can tie one request to the next."""
    return {"timeout": TIMEOUT, "cookies": CookieJar(policy=DefaultCookiePolicy(allowed_domains=[]))}


def _interrupted() -> bool:
    """True when the user stopped the agent (``/stop``) while this call was running."""
    try:
        from tools.context import is_interrupted
    except ImportError:
        return False
    return is_interrupted()


def _deepseek_message(response: httpx.Response) -> str:
    """DeepSeek's own error text (it never contains the request's credentials), shortened."""
    try:
        body = response.json()
    except ValueError:
        return ""
    error = body.get("error") if isinstance(body, dict) else None
    message = error.get("message") if isinstance(error, dict) else ""
    return str(message or "").strip()[:_MESSAGE_MAX]


def _status_error(response: httpx.Response, kind: str, attempts: int = 1) -> DeepSeekError:
    """``kind`` is ``"search"`` or ``"fetch"``; ``attempts`` counts the tries already made, so the
    agent knows retrying straight away is pointless."""
    code = response.status_code
    tried = f"Tried {attempts} times." if attempts > 1 else ""
    if code == 401:
        hints = [f"Check {KEY_ENV}."]
    elif code == 402:
        hints = [f"The DeepSeek account is out of balance; top up at {TOP_UP_URL}."]
    elif code == 403:
        hints = ["DeepSeek's security policy refused this page."]
    elif code == 404:
        hints = ["DeepSeek found no usable content at this URL."]
    elif code == 429 and kind == "search":
        hints = ["Rate limit reached (100 searches a second per account).", tried,
                 "Wait a little before searching again."]
    elif code == 429:
        hints = ["Rate limit reached (25 page fetches a second per account, and a lower limit per site).",
                 tried, "Wait a little before trying again, and fetch fewer pages from the same site at once."]
    elif code == 408 or code >= 500:
        hints = [tried, f"Try again later or check {STATUS_URL}."]
    else:
        hints = []
    parts = [f"DeepSeek returned HTTP {code}.", *hints, _deepseek_message(response)]
    return DeepSeekError(" ".join(part for part in parts if part))


def _retryable(response: httpx.Response) -> bool:
    code = response.status_code
    return code in (408, 429) or code >= 500


def _retry_delay(response: httpx.Response, attempt: int) -> float:
    """Seconds to wait before retry number ``attempt + 1``.

    If DeepSeek's response has a ``Retry-After`` header giving a number of seconds, wait that long,
    up to ``RETRY_AFTER_MAX``. If the header is missing, or gives a date instead of seconds, use
    the fixed wait from ``RETRY_DELAYS``."""
    header = response.headers.get("retry-after", "").strip()
    try:
        seconds = float(header)
    except ValueError:
        seconds = -1.0
    if seconds >= 0:
        return min(seconds, RETRY_AFTER_MAX)
    return _backoff(attempt)


def _backoff(attempt: int) -> float:
    return RETRY_DELAYS[min(attempt, len(RETRY_DELAYS) - 1)]


def _jitter(delay: float) -> float:
    """Spread retries out, so requests rate-limited together (several pages from one site) don't
    all retry at the same moment. Only ever lengthens the wait, so a Retry-After is never cut short."""
    return delay * random.uniform(1.0, 1.5)


def _retry_wait(outcome: Outcome, attempt: int, deadline: float) -> float | None:
    """Seconds to wait before trying again after attempt number ``attempt`` (from 0), or ``None``
    to stop: the outcome is final, retries are used up, the user stopped the agent, or the call's
    time budget would not leave room for another attempt."""
    if attempt >= MAX_RETRIES or _interrupted():
        return None
    if isinstance(outcome, httpx.Response):
        if not _retryable(outcome):
            return None
        delay = _retry_delay(outcome, attempt)
    elif isinstance(outcome, _CONNECT_ERRORS):
        delay = _backoff(attempt)
    else:  # a read timeout or a broken response: DeepSeek may still be working on it
        return None
    delay = _jitter(delay)
    if deadline - time.monotonic() - delay < MIN_ATTEMPT_TIME:
        return None
    return delay


def _attempt_timeout(deadline: float) -> float:
    """The HTTP timeout for one attempt: the usual one, cut short to end within the call's budget."""
    return max(0.1, min(TIMEOUT, deadline - time.monotonic()))


def _describe(outcome: Outcome) -> str:
    if isinstance(outcome, httpx.Response):
        return f"HTTP {outcome.status_code}"
    return type(outcome).__name__


def _pause(seconds: float) -> bool:
    """Wait ``seconds``, waking early if the user stops the agent. False when interrupted."""
    end = time.monotonic() + seconds
    while not _interrupted():
        left = end - time.monotonic()
        if left <= 0:
            return True
        time.sleep(min(_POLL, left))
    return False


async def _apause(seconds: float) -> bool:
    """:func:`_pause` for the event loop."""
    end = time.monotonic() + seconds
    while not _interrupted():
        left = end - time.monotonic()
        if left <= 0:
            return True
        await asyncio.sleep(min(_POLL, left))
    return False


def _send(client: httpx.Client, url: str, body: dict[str, Any], headers: dict[str, str],
          deadline: float, kind: str) -> tuple[Outcome, int]:
    """POST with retries. Returns the last outcome and how many attempts were made."""
    attempt = 0
    while True:
        try:
            outcome: Outcome = client.post(url, json=body, headers=headers, timeout=_attempt_timeout(deadline))
        except httpx.HTTPError as exc:
            outcome = exc
        wait = _retry_wait(outcome, attempt, deadline)
        if wait is None:
            return outcome, attempt + 1
        logger.info("DeepSeek %s %s, retrying in %.1fs", kind, _describe(outcome), wait)
        if not _pause(wait):
            return outcome, attempt + 1
        attempt += 1


async def _asend(client: httpx.AsyncClient, url: str, body: dict[str, Any], headers: dict[str, str],
                 deadline: float, kind: str, semaphore: asyncio.Semaphore) -> tuple[Outcome, int]:
    """:func:`_send` for the event loop. Each attempt holds a ``semaphore`` slot only while its
    request is in flight, so other URLs keep going during the wait. Raises :class:`DeepSeekError`
    when the URL's turn comes after the user stopped the agent or too late in the time budget."""
    attempt = 0
    while True:
        async with semaphore:
            if attempt == 0:
                if _interrupted():
                    raise DeepSeekError("Not fetched: the agent was stopped.")
                if deadline - time.monotonic() < MIN_ATTEMPT_TIME:
                    raise DeepSeekError("Not fetched: this extract call ran out of time. "
                                        "Extract this URL again on its own.")
            try:
                outcome: Outcome = await client.post(url, json=body, headers=headers,
                                                     timeout=_attempt_timeout(deadline))
            except httpx.HTTPError as exc:
                outcome = exc
        wait = _retry_wait(outcome, attempt, deadline)
        if wait is None:
            return outcome, attempt + 1
        logger.info("DeepSeek %s %s, retrying in %.1fs", kind, _describe(outcome), wait)
        if not await _apause(wait):
            return outcome, attempt + 1
        attempt += 1


def _transport_error(exc: Exception, attempts: int = 1) -> DeepSeekError:
    tried = f" after {attempts} attempts" if attempts > 1 else ""
    if isinstance(exc, httpx.TimeoutException):
        return DeepSeekError(f"DeepSeek request timed out{tried}. Try again later.")
    if isinstance(exc, httpx.RequestError):
        return DeepSeekError(f"Could not reach DeepSeek{tried}. Check your network connection.")
    return DeepSeekError("DeepSeek returned an invalid response.")


def _payload(outcome: Outcome, kind: str, attempts: int = 1) -> dict[str, Any]:
    """The JSON object of a successful response, or raise :class:`DeepSeekError`."""
    if not isinstance(outcome, httpx.Response):
        raise _transport_error(outcome, attempts)
    if outcome.status_code >= 400:
        raise _status_error(outcome, kind, attempts)
    try:
        body = outcome.json()
    except ValueError as exc:
        raise DeepSeekError("DeepSeek returned a response that is not JSON.") from exc
    if not isinstance(body, dict):
        raise DeepSeekError("DeepSeek returned an invalid response.")
    return body


def _url_problem(url: str) -> str:
    """Why DeepSeek Fetch would reject ``url``, or ``""`` when it is acceptable."""
    if len(url) > URL_MAX:
        return f"URLs longer than {URL_MAX} characters cannot be extracted."
    try:
        parts = urlsplit(url)
    except ValueError:
        parts = None
    if parts is None or parts.scheme not in ("http", "https") or not parts.hostname:
        return "Only http:// and https:// URLs can be extracted."
    if parts.username is not None or parts.password is not None:
        return "URLs with a username or password cannot be extracted."
    return ""


def _failed(url: str, error: str) -> dict[str, Any]:
    return {"url": url, "title": "", "content": "", "raw_content": "", "error": error, "metadata": {"sourceURL": url}}


def _document(url: str, body: dict[str, Any]) -> dict[str, Any]:
    content = body.get("content") or ""
    if not isinstance(content, str) or not content.strip():
        return _failed(url, "DeepSeek returned no content for this page.")
    title = body.get("title") or ""
    if not isinstance(title, str):
        title = ""
    return {"url": url, "title": title, "content": content, "raw_content": content,
            "metadata": {"sourceURL": url, "title": title}}


def _hit(row: dict[str, Any], position: int) -> dict[str, Any]:
    # ``summary`` is DeepSeek's longer, model-oriented abstract; ``snippet`` is the UI blurb.
    hit = {
        "title": row.get("title") or "",
        "url": row["url"],
        "description": row.get("summary") or row.get("snippet") or "",
        "position": position,
    }
    # The publication date (UTC, RFC 3339) lets the agent judge how current a result is. Hermes
    # hands the result JSON to the model as-is, so an extra key reaches it; omitted when unknown.
    date = row.get("date")
    if isinstance(date, str) and date.strip():
        hit["date"] = date.strip()
    return hit


class DeepSeekWebSearchProvider(WebSearchProvider):
    """DeepSeek Search + Fetch."""

    @property
    def name(self) -> str:
        return "deepseek"

    @property
    def display_name(self) -> str:
        return "DeepSeek Search"

    def is_available(self) -> bool:
        return bool(_api_key())

    def supports_search(self) -> bool:
        return True

    def supports_extract(self) -> bool:
        return True

    def get_setup_schema(self) -> dict[str, Any]:
        return {
            "name": "DeepSeek Search",
            "badge": "paid · $0.75 / 1k requests",
            "tag": "Search and page fetch on api.deepseek.com; uses your DEEPSEEK_API_KEY.",
            "env_vars": [{
                "key": KEY_ENV,
                "prompt": "DeepSeek API key",
                "url": KEY_URL,
            }],
        }

    def search(self, query: str, limit: int = 5) -> dict[str, Any]:
        api_key = _api_key()
        if not api_key:
            return {"success": False, "error": MISSING_KEY}
        query = (query or "").strip()
        if not query:
            return {"success": False, "error": "The search query is empty."}
        if len(query) > QUERY_MAX:
            return {"success": False, "error": (
                f"DeepSeek search queries are limited to {QUERY_MAX} characters; this one has {len(query)}. "
                "Shorten it and search again."
            )}
        limit = _limit(limit)
        logger.info("DeepSeek search (limit=%d)", limit)
        deadline = time.monotonic() + CALL_BUDGET
        try:
            with httpx.Client(**_client_options()) as client:
                # need_content stays off: summaries are enough, and full pages cost tokens and time.
                outcome, attempts = _send(client, SEARCH_URL, {"query": query, "count": limit},
                                          _headers(api_key), deadline, "search")
            rows = _payload(outcome, "search", attempts).get("results")
        except DeepSeekError as exc:
            return {"success": False, "error": str(exc)}
        except httpx.HTTPError as exc:
            return {"success": False, "error": str(_transport_error(exc))}
        if not isinstance(rows, list):
            return {"success": False, "error": "DeepSeek returned an invalid search response."}
        hits = [row for row in rows if isinstance(row, dict) and row.get("url")][:limit]
        return {"success": True, "data": {"web": [_hit(row, i + 1) for i, row in enumerate(hits)]}}

    async def extract(self, urls: list[str], **kwargs: Any) -> list[dict[str, Any]]:
        api_key = _api_key()
        if not api_key:
            return [_failed(url, MISSING_KEY) for url in urls]
        logger.info("DeepSeek extract: %d URL(s)", len(urls))
        semaphore = asyncio.Semaphore(CONCURRENCY)
        headers = _headers(api_key)
        # One budget for the whole call: Hermes' timeout covers all URLs together.
        deadline = time.monotonic() + CALL_BUDGET

        async def one(client: httpx.AsyncClient, url: str) -> dict[str, Any]:
            problem = _url_problem(url)
            if problem:
                return _failed(url, problem)
            try:
                outcome, attempts = await _asend(client, FETCH_URL, {"url": url}, headers, deadline,
                                                 "fetch", semaphore)
                return _document(url, _payload(outcome, "fetch", attempts))
            except DeepSeekError as exc:
                return _failed(url, str(exc))

        async with httpx.AsyncClient(**_client_options()) as client:
            return list(await asyncio.gather(*(one(client, url) for url in urls)))
