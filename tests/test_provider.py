"""DeepSeek provider contracts, exercised through Hermes' real plugin discovery."""

import asyncio
import json
import shutil
import sys
from pathlib import Path

import httpx
import pytest

PLUGIN = "hermes-deepseek-web"
KEY = "sk-deepseek-test-0123456789"
SEARCH_URL = "https://api.deepseek.com/v1/tools/search"
# One cookie for the API host and one for the whole domain, as a CDN would set it.
SET_COOKIES = [("set-cookie", "session=abc; Path=/"),
               ("set-cookie", "__cf_bm=xyz; Path=/; Domain=.deepseek.com; Secure; HttpOnly")]


def install(tmp_path, monkeypatch, web=None):
    """Install this checkout as a user plugin in a throwaway profile and discover it."""
    home = tmp_path / "profile"
    plugin_dir = home / "plugins" / PLUGIN
    plugin_dir.mkdir(parents=True)
    root = Path(__file__).resolve().parents[1]
    for filename in ("plugin.yaml", "__init__.py", "provider.py"):
        shutil.copy2(root / filename, plugin_dir / filename)
    config = {"plugins": {"enabled": [PLUGIN]}}
    if web:
        config["web"] = web
    # JSON is valid YAML; Hermes does not ship PyYAML.
    (home / "config.yaml").write_text(json.dumps(config), encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_BUNDLED_PLUGINS", str(tmp_path / "empty-bundled"))
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    from hermes_cli.plugins import _ensure_plugins_discovered
    from agent.web_search_registry import get_provider

    _ensure_plugins_discovered(force=True)
    return get_provider("deepseek")


@pytest.fixture
def provider(tmp_path, monkeypatch):
    found = install(tmp_path, monkeypatch)
    assert found is not None, "the installed plugin must register the 'deepseek' provider"
    return found


@pytest.fixture
def module(provider):
    """The plugin's provider module, as Hermes loaded it."""
    return sys.modules[type(provider).__module__]


@pytest.fixture(autouse=True)
def instant_retries(request, monkeypatch):
    """Retries wait 0 seconds in tests (Retry-After handling is tested on its own).

    Only tests that use the ``provider`` fixture (directly or through ``keyed``) get this; a test
    that calls ``install()`` itself and makes failing requests would wait the real delays."""
    if "provider" in request.fixturenames:
        mod = request.getfixturevalue("module")
        monkeypatch.setattr(mod, "RETRY_DELAYS", (0.0, 0.0))
        monkeypatch.setattr(mod, "RETRY_AFTER_MAX", 0.0)


@pytest.fixture
def keyed(provider, monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", KEY)
    return provider


@pytest.fixture
def requests(monkeypatch):
    """Route every httpx client through ``handler``; record what was sent."""
    seen = []
    state = {"handler": None}

    def dispatch(request):
        seen.append(request)
        return state["handler"](request)

    mock = httpx.MockTransport(dispatch)
    sync_client, async_client = httpx.Client, httpx.AsyncClient
    monkeypatch.setattr(httpx, "Client", lambda **kw: sync_client(transport=mock, **kw))
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: async_client(transport=mock, **kw))

    def use(handler):
        state["handler"] = handler
        return seen

    return use


def fetch_ok(request):
    url = json.loads(request.content)["url"]
    return httpx.Response(200, json={"title": f"Title of {url}", "content": f"# Page\n\nBody of {url}"})


def deepseek_error(status, message):
    return httpx.Response(status, json={"error": {
        "message": message, "type": "invalid_request_error", "param": None, "code": "invalid_request_error",
    }})


def extract(provider, urls):
    return asyncio.run(provider.extract(urls))


def test_without_a_key_deepseek_is_never_auto_selected(provider):
    from agent.web_search_registry import get_active_extract_provider, get_active_search_provider

    assert not provider.is_available()
    assert not provider.is_keyless_available()
    assert get_active_extract_provider() is not provider
    assert get_active_search_provider() is not provider


def test_a_key_makes_deepseek_available(keyed):
    assert keyed.is_available()


def test_explicit_backends_select_deepseek(tmp_path, monkeypatch):
    from agent.web_search_registry import get_active_extract_provider, get_active_search_provider

    found = install(tmp_path, monkeypatch, web={"search_backend": "deepseek", "extract_backend": "deepseek"})
    assert get_active_search_provider() is found
    assert get_active_extract_provider() is found


def test_extract_posts_the_url_and_returns_markdown(keyed, requests):
    seen = requests(fetch_ok)

    [doc] = extract(keyed, ["https://example.com/a"])

    assert doc["url"] == "https://example.com/a"
    assert doc["title"] == "Title of https://example.com/a"
    assert doc["content"] == doc["raw_content"] == "# Page\n\nBody of https://example.com/a"
    assert "error" not in doc
    [request] = seen
    assert request.method == "POST"
    assert str(request.url) == "https://api.deepseek.com/v1/tools/fetch"
    assert json.loads(request.content) == {"url": "https://example.com/a"}
    assert request.headers["authorization"] == f"Bearer {KEY}"
    assert request.headers["accept"] == "application/json"


def test_extract_without_a_key_fails_every_url_without_a_request(provider, requests):
    seen = requests(lambda r: pytest.fail("no request expected"))

    docs = extract(provider, ["https://example.com/a", "https://example.com/b"])

    assert [d["url"] for d in docs] == ["https://example.com/a", "https://example.com/b"]
    assert all("DEEPSEEK_API_KEY" in d["error"] for d in docs)
    assert seen == []


def test_per_url_failures_keep_order_and_never_raise(keyed, requests):
    def handler(request):
        url = json.loads(request.content)["url"]
        if url.endswith("/limited"):
            return deepseek_error(429, "Fetch QPS limit exceeded")
        if url.endswith("/gone"):
            return deepseek_error(404, "no usable content")
        return fetch_ok(request)

    seen = requests(handler)
    urls = [
        "https://example.com/ok",
        "https://example.com/limited",
        "file:///etc/passwd",
        "https://user:pw@example.com/secret",
        "https://example.com/" + "x" * 8200,
        "https://example.com/gone",
        "https://example.com/ok2",
    ]

    docs = extract(keyed, urls)

    assert [d["url"] for d in docs] == urls
    assert "error" not in docs[0] and "error" not in docs[6]
    assert "HTTP 429" in docs[1]["error"] and "Fetch QPS limit exceeded" in docs[1]["error"]
    assert "http" in docs[2]["error"]
    assert "username or password" in docs[3]["error"]
    assert "8192" in docs[4]["error"]
    assert "HTTP 404" in docs[5]["error"] and "no usable content" in docs[5]["error"].lower()
    # ok, limited (first try + 2 retries), gone (404 is not retried), ok2.
    assert len(seen) == 6, "URLs DeepSeek would reject must not be sent; only 429/408/5xx are retried"


def test_empty_page_is_reported_as_a_per_url_error(keyed, requests):
    requests(lambda r: httpx.Response(200, json={"title": "", "content": "  "}))

    [doc] = extract(keyed, ["https://x.test/"])

    assert doc["error"]
    assert doc["content"] == ""


def test_transport_failures_become_readable_errors(keyed, requests):
    def handler(request):
        raise httpx.ConnectTimeout("boom", request=request)

    seen = requests(handler)

    [doc] = extract(keyed, ["https://example.com/a"])

    # A connect timeout never reached DeepSeek, so it is retried before giving up.
    assert doc["error"] == "DeepSeek request timed out after 3 attempts. Try again later."
    assert len(seen) == 3


def test_search_without_a_key_fails_without_a_request(provider, requests):
    seen = requests(lambda r: pytest.fail("no request expected"))

    result = provider.search("hermes agent")

    assert result["success"] is False
    assert "DEEPSEEK_API_KEY" in result["error"]
    assert seen == []


def test_search_maps_results_and_honours_limit(keyed, requests):
    rows = [{
        "rerank_score": 2.0, "title": f"T{i}", "url": f"https://r{i}.test/", "snippet": f"S{i}",
        "summary": f"Long summary {i}", "content": "", "site_name": None, "site_icon": None,
        "date": None, "authority": -1,
    } for i in range(5)]
    rows.insert(1, {"title": "no url"})
    rows[3]["summary"] = ""
    seen = requests(lambda r: httpx.Response(200, json={"results": rows}))

    result = keyed.search("hermes agent", limit=3)

    assert result == {"success": True, "data": {"web": [
        {"title": "T0", "url": "https://r0.test/", "description": "Long summary 0", "position": 1},
        {"title": "T1", "url": "https://r1.test/", "description": "Long summary 1", "position": 2},
        {"title": "T2", "url": "https://r2.test/", "description": "S2", "position": 3},
    ]}}
    [request] = seen
    assert request.method == "POST"
    assert str(request.url) == "https://api.deepseek.com/v1/tools/search"
    assert json.loads(request.content) == {"query": "hermes agent", "count": 3}
    assert request.headers["authorization"] == f"Bearer {KEY}"


def test_search_clamps_the_limit_to_deepseeks_range(keyed, requests):
    seen = requests(lambda r: httpx.Response(200, json={"results": []}))

    assert keyed.search("q", limit=500) == {"success": True, "data": {"web": []}}
    keyed.search("q", limit=0)

    assert [json.loads(r.content)["count"] for r in seen] == [50, 5]


@pytest.mark.parametrize("limit,count", [
    ("7", 7), (7.9, 7), ("abc", 5), (float("nan"), 5), (float("inf"), 5), ([], 5), ({}, 5), ([3], 5),
    ({"n": 3}, 5), (None, 5), ("0", 5), ("-2", 1), (-3, 1), (True, 1), (10**30, 50),
], ids=repr)
def test_search_copes_with_any_limit(keyed, requests, limit, count):
    """The limit comes from the model's tool call, so it can be anything JSON allows."""
    seen = requests(lambda r: httpx.Response(200, json={"results": []}))

    assert keyed.search("q", limit=limit) == {"success": True, "data": {"web": []}}
    assert [json.loads(r.content)["count"] for r in seen] == [count]


def test_search_refuses_queries_deepseek_would_reject(keyed, requests):
    seen = requests(lambda r: pytest.fail("no request expected"))

    too_long = keyed.search("x" * 129)
    blank = keyed.search("   ")

    assert too_long["success"] is False and "128" in too_long["error"]
    assert blank["success"] is False
    assert seen == []


@pytest.mark.parametrize("status,hint", [
    (401, "DEEPSEEK_API_KEY"),
    (402, "top up"),
    (429, "Rate limit"),
    (504, "status.deepseek.com"),
])
def test_search_errors_explain_what_to_do_but_never_leak_the_key(keyed, requests, status, hint):
    requests(lambda r: deepseek_error(status, "upstream says no"))

    result = keyed.search("q")

    assert result["success"] is False
    assert f"HTTP {status}" in result["error"] and hint in result["error"]
    assert "upstream says no" in result["error"]
    assert KEY not in result["error"]


def test_search_rejects_a_malformed_envelope(keyed, requests):
    requests(lambda r: httpx.Response(200, json={"results": {"not": "a list"}}))

    result = keyed.search("q")

    assert result["success"] is False


def test_search_passes_the_result_date_through_when_deepseek_has_one(keyed, requests):
    rows = [
        {"title": "Dated", "url": "https://d.test/", "summary": "S", "date": "2026-11-03T08:00:00Z"},
        {"title": "Undated", "url": "https://u.test/", "summary": "S", "date": None},
    ]
    requests(lambda r: httpx.Response(200, json={"results": rows}))

    web = keyed.search("q")["data"]["web"]

    assert web[0]["date"] == "2026-11-03T08:00:00Z"
    assert "date" not in web[1]


def test_search_retries_a_rate_limit_then_succeeds(keyed, requests):
    replies = [deepseek_error(429, "slow down"), httpx.Response(200, json={"results": [
        {"title": "T", "url": "https://r.test/", "summary": "S"},
    ]})]
    seen = requests(lambda r: replies.pop(0))

    result = keyed.search("q")

    assert result["success"] is True
    assert len(seen) == 2


@pytest.mark.parametrize("status", [400, 401, 402])
def test_search_does_not_retry_errors_that_need_a_changed_request(keyed, requests, status):
    seen = requests(lambda r: deepseek_error(status, "no"))

    assert keyed.search("q")["success"] is False
    assert len(seen) == 1


def test_search_gives_up_after_the_retries(keyed, requests, module):
    seen = requests(lambda r: deepseek_error(503, "down"))

    result = keyed.search("q")

    assert result["success"] is False and "HTTP 503" in result["error"]
    assert len(seen) == module.MAX_RETRIES + 1


def test_extract_retries_a_server_error_then_succeeds(keyed, requests):
    replies = [deepseek_error(502, "bad gateway"), deepseek_error(408, "slow body")]

    def handler(request):
        return replies.pop(0) if replies else fetch_ok(request)

    seen = requests(handler)

    [doc] = extract(keyed, ["https://example.com/a"])

    assert "error" not in doc
    assert len(seen) == 3


def test_retry_delay_honours_retry_after_up_to_a_cap(module, monkeypatch):
    monkeypatch.setattr(module, "RETRY_DELAYS", (1.0, 3.0))
    monkeypatch.setattr(module, "RETRY_AFTER_MAX", 10.0)

    def reply(**headers):
        return httpx.Response(429, headers=headers)

    assert module._retry_delay(reply(**{"retry-after": "2"}), 0) == 2.0
    assert module._retry_delay(reply(**{"retry-after": "600"}), 0) == 10.0
    assert module._retry_delay(reply(), 0) == 1.0
    assert module._retry_delay(reply(), 1) == 3.0
    # An HTTP-date Retry-After falls back to the fixed backoff.
    assert module._retry_delay(reply(**{"retry-after": "Wed, 21 Oct 2026 07:28:00 GMT"}), 0) == 1.0


@pytest.fixture
def waits(module, monkeypatch):
    """Record each retry wait instead of sleeping, with jitter off and the real backoff values."""
    recorded = []

    def pause(seconds):
        recorded.append(seconds)
        return True

    async def apause(seconds):
        recorded.append(seconds)
        await asyncio.sleep(0)
        return True

    monkeypatch.setattr(module, "_pause", pause)
    monkeypatch.setattr(module, "_apause", apause)
    monkeypatch.setattr(module, "_jitter", lambda delay: delay)
    monkeypatch.setattr(module, "RETRY_DELAYS", (1.0, 3.0))
    monkeypatch.setattr(module, "RETRY_AFTER_MAX", 10.0)
    return recorded


def test_search_waits_as_long_as_retry_after_asks(keyed, requests, waits):
    replies = [httpx.Response(429, headers={"retry-after": "2"}), httpx.Response(200, json={"results": []})]
    requests(lambda r: replies.pop(0))

    assert keyed.search("q")["success"] is True
    assert waits == [2.0]


def test_extract_waits_as_long_as_retry_after_asks(keyed, requests, waits):
    replies = [httpx.Response(429, headers={"retry-after": "4"})]
    requests(lambda r: replies.pop(0) if replies else fetch_ok(r))

    [doc] = extract(keyed, ["https://example.com/a"])

    assert "error" not in doc
    assert waits == [4.0]


def test_retries_back_off_and_never_wait_after_the_last_attempt(keyed, requests, waits):
    seen = requests(lambda r: deepseek_error(503, "down"))

    keyed.search("q")

    assert len(seen) == 3
    assert waits == [1.0, 3.0]


def test_extract_waits_outside_the_concurrency_limit(keyed, requests, module, monkeypatch):
    """While one URL waits to retry, it gives up its slot, so the next URL is fetched meanwhile."""
    monkeypatch.setattr(module, "CONCURRENCY", 1)
    limited_once = []

    def handler(request):
        url = json.loads(request.content)["url"]
        if url.endswith("/a") and not limited_once:
            limited_once.append(url)
            return deepseek_error(429, "slow down")
        return fetch_ok(request)

    seen = requests(handler)
    fetched_during_wait = []

    async def apause(seconds):
        before = len(seen)
        for _ in range(5):
            await asyncio.sleep(0)
        fetched_during_wait.append(len(seen) - before)
        return True

    monkeypatch.setattr(module, "_apause", apause)

    docs = extract(keyed, ["https://example.com/a", "https://example.com/b"])

    assert all("error" not in doc for doc in docs)
    assert fetched_during_wait == [1], "the other URL must be fetched while /a waits to retry"


def test_jitter_only_ever_lengthens_the_wait(module):
    samples = [module._jitter(2.0) for _ in range(200)]

    assert all(2.0 <= s <= 3.0 for s in samples)
    assert len(set(samples)) > 1, "retries must be spread out, not identical"


def test_connection_failures_are_retried(keyed, requests):
    def handler(request):
        if len(seen) == 1:
            raise httpx.ConnectError("refused", request=request)
        return httpx.Response(200, json={"results": []})

    seen = requests(handler)

    assert keyed.search("q")["success"] is True
    assert len(seen) == 2


def test_read_timeouts_are_not_retried(keyed, requests):
    """DeepSeek may still be working on a request whose response timed out; don't pile on."""
    def handler(request):
        raise httpx.ReadTimeout("slow", request=request)

    seen = requests(handler)

    result = keyed.search("q")

    assert result["error"] == "DeepSeek request timed out. Try again later."
    assert len(seen) == 1


def test_a_final_rate_limit_error_says_retries_were_made(keyed, requests):
    requests(lambda r: deepseek_error(429, "QPS limit exceeded"))

    search_error = keyed.search("q")["error"]
    [doc] = extract(keyed, ["https://example.com/a"])

    assert "Tried 3 times." in search_error and "searching again" in search_error
    assert "fetch" not in search_error.lower(), "a search error should only quote the search limit"
    assert "Tried 3 times." in doc["error"] and "fewer pages from the same site" in doc["error"]
    assert "100 searches" not in doc["error"], "a fetch error should only quote the fetch limit"


def test_a_stopped_agent_gets_no_retries_and_no_new_requests(keyed, requests, module, monkeypatch):
    monkeypatch.setattr(module, "_interrupted", lambda: True)
    seen = requests(lambda r: deepseek_error(503, "down"))

    assert keyed.search("q")["success"] is False
    assert len(seen) == 1, "a stopped agent's search is not retried"

    [doc] = extract(keyed, ["https://example.com/a"])

    assert "stopped" in doc["error"]
    assert len(seen) == 1, "no fetch is sent once the agent is stopped"


def test_retries_and_timeouts_stay_within_the_call_budget(keyed, requests, module, monkeypatch, waits):
    monkeypatch.setattr(module, "CALL_BUDGET", 6.0)
    monkeypatch.setattr(module, "MIN_ATTEMPT_TIME", 5.0)
    monkeypatch.setattr(module, "RETRY_DELAYS", (2.0, 2.0))
    seen = requests(lambda r: deepseek_error(503, "down"))

    result = keyed.search("q")

    # Waiting 2 s would leave under 5 s of the 6 s budget, so no retry is attempted.
    assert result["success"] is False and "HTTP 503" in result["error"]
    assert len(seen) == 1 and waits == []
    assert seen[0].extensions["timeout"]["read"] <= 6.0, "an attempt's timeout must fit the budget"


def test_queued_urls_are_skipped_once_the_call_budget_is_spent(keyed, requests, module, monkeypatch):
    monkeypatch.setattr(module, "CALL_BUDGET", 0.0)
    seen = requests(fetch_ok)

    docs = extract(keyed, ["https://example.com/a", "https://example.com/b"])

    assert all("ran out of time" in doc["error"] for doc in docs)
    assert seen == []


def test_the_sync_client_never_stores_a_cookie(module, requests):
    seen = requests(lambda r: httpx.Response(200, headers=SET_COOKIES, json={}))

    with httpx.Client(**module._client_options()) as client:
        client.post(SEARCH_URL, json={})
        client.post(SEARCH_URL, json={})
        assert len(client.cookies.jar) == 0

    assert len(seen) == 2 and "cookie" not in seen[1].headers


def test_the_async_client_never_stores_a_cookie(module, requests):
    seen = requests(lambda r: httpx.Response(200, headers=SET_COOKIES, json={}))

    async def run():
        async with httpx.AsyncClient(**module._client_options()) as client:
            await client.post(SEARCH_URL, json={})
            await client.post(SEARCH_URL, json={})
            return len(client.cookies.jar)

    assert asyncio.run(run()) == 0
    assert len(seen) == 2 and "cookie" not in seen[1].headers


def test_a_retried_search_sends_no_cookie_back(keyed, requests):
    replies = [httpx.Response(429, headers=SET_COOKIES), httpx.Response(200, json={"results": []})]
    seen = requests(lambda r: replies.pop(0))

    assert keyed.search("q")["success"] is True
    assert len(seen) == 2 and "cookie" not in seen[1].headers


def test_extract_sends_no_cookie_back(keyed, requests, module):
    """More URLs than fetch slots, so the later requests go out after cookies were offered."""
    def handler(request):
        return httpx.Response(200, headers=SET_COOKIES, content=fetch_ok(request).content)

    seen = requests(handler)
    urls = [f"https://example.com/{i}" for i in range(module.CONCURRENCY + 3)]

    docs = extract(keyed, urls)

    assert all("error" not in doc for doc in docs)
    assert len(seen) == len(urls) and not any("cookie" in r.headers for r in seen)


def test_user_agent_version_matches_the_manifest(keyed, requests, module):
    manifest = (Path(__file__).resolve().parents[1] / "plugin.yaml").read_text(encoding="utf-8")
    [version] = [line.split(":", 1)[1].strip().strip('"') for line in manifest.splitlines()
                 if line.startswith("version:")]
    seen = requests(lambda r: httpx.Response(200, json={"results": []}))

    keyed.search("q")

    assert module.VERSION == version
    assert seen[0].headers["user-agent"] == f"hermes-deepseek-web/{version}"
