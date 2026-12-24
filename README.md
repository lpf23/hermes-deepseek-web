<div align="center">

  <a href="https://github.com/NousResearch/hermes-agent">
    <img src="https://github.com/user-attachments/assets/ac2f5702-c842-4b2e-9340-737481fa0ece" width="96" height="96" alt="Nous Research Hermes mark" />
  </a>

  # Hermes DeepSeek Web

  **Search and read the live web with the DeepSeek key you already have.**

  Hermes DeepSeek Web plugs [DeepSeek Search & Fetch](https://api-docs.deepseek.com/guides/search) into the `web_search` and `web_extract` tools Hermes already has.
  Search returns ranked results with model-ready summaries. Fetch returns any page as Markdown.

  <sub>POWERED BY <a href="https://github.com/NousResearch/hermes-agent">HERMES AGENT</a> &nbsp;·&nbsp; COMMUNITY PLUGIN &nbsp;·&nbsp; VERSION 0.2.1</sub>

  <br /><br />

  [What it does](#search-and-fetch) &nbsp;·&nbsp; [Install it](#make-it-yours) &nbsp;·&nbsp; [Where your data goes](#privacy-you-can-explain-in-one-breath)

</div>

![A marble Hermes lowers a line into deep water and pulls up a search-result window beside a fetched page](assets/catalog-banner.png)

## Powered by Hermes

Hermes DeepSeek Web is a community-built web backend for [Hermes Agent](https://github.com/NousResearch/hermes-agent). It adds no tools of its own. It registers a provider named `deepseek` through Hermes's web provider API, so the agent keeps calling `web_search` and `web_extract` exactly as before, and Hermes routes those calls to DeepSeek when you choose it.

It works in the CLI, Hermes Desktop, the messaging gateway, cron jobs and subagents: anywhere the web tools run.

## Search and fetch

| | |
| --- | --- |
| **Search**<br />`web_search` calls DeepSeek Search and returns titles, URLs and DeepSeek's long summary of each result, written for models to read. | **Read**<br />`web_extract` calls DeepSeek Fetch for each URL and returns the page as Markdown, with its title. |
| **One key**<br />Uses `DEEPSEEK_API_KEY`, the same key Hermes uses for DeepSeek models. | **Fail per page**<br />One broken URL comes back with its own error. The rest of the batch still arrives. |

## Small decisions, already made

- Results carry DeepSeek's long summary (about 600 to 800 characters), falling back to the short snippet when a result has no summary. Full page text is not requested, to save tokens.
- Each result also carries its publication date, `date` (UTC, RFC 3339), when DeepSeek knows it, so the agent can tell how current the result is.
- Search returns at most 50 results, DeepSeek's maximum. Price is per request, not per result.
- Queries longer than 128 characters, DeepSeek's limit, are refused with a message asking the agent to shorten them. No request is sent, so nothing is billed.
- Only `http://` and `https://` URLs of up to 8,192 characters, without a username or password, are sent to Fetch. Anything else is refused before a request is made.
- Several URLs are read in parallel, 5 at a time. Fetch allows 25 requests a second per account, but also limits each site at an unpublished rate, and agents often read several pages from one site.
- Rate limits (429), slow request bodies (408), server errors (5xx) and failed connections are retried up to twice, waiting about 1 then 3 seconds, or DeepSeek's `Retry-After` up to 10 seconds. Each wait is lengthened by a random 0 to 50%, so pages rate-limited together don't all retry at the same moment. Failed requests are not billed, so retries cost nothing. Other errors, including a response that timed out, are returned at once.
- If the error is still there after the retries, the message says how many tries were made, so the agent waits instead of trying again straight away.
- A stopped agent (`/stop`) ends any wait at once and sends no further requests.
- DeepSeek's query operators work as written: `site:`, `-site:`, `"exact phrase"`, `-term`, `lang:zh,en`, `after:2025-01-01`, `before:2026-06-01`.
- Errors say what to do next: check the key, top up the balance, wait out the rate limit, or check DeepSeek's status page.
- Each request times out after 60 seconds. One search or extract call, retries and waits included, finishes within 100 seconds: requests are cut short and retries skipped to fit. That stays under Hermes' `web.extract_timeout` (120 seconds by default), which would otherwise discard every page of a slow extract call, including pages already fetched. URLs still waiting their turn when the time runs out come back with an error asking the agent to extract them again on their own. If you lower `web.extract_timeout` below about 110 seconds, lower `CALL_BUDGET` in `provider.py` to match.

## Make it yours

### Install

```sh
hermes plugins install lpf23/hermes-deepseek-web
```

This is a fork of [Adolanium/hermes-deepseek-web](https://github.com/Adolanium/hermes-deepseek-web), with the 0.2.0 rate-limit, retry and date fixes and the 0.2.1 search-limit and no-cookie fixes.

The installer asks for `DEEPSEEK_API_KEY` unless Hermes already has it.

Hermes DeepSeek Web needs Hermes Agent 0.21.6 or later.

### Choose it

Pick **DeepSeek Search** in `hermes tools`, or set the backends in `~/.hermes/config.yaml`:

```yaml
web:
  search_backend: deepseek   # web_search through DeepSeek Search
  extract_backend: deepseek  # web_extract through DeepSeek Fetch
```

Set only one of them to keep your current provider for the other.

If you set neither and DeepSeek is the only web backend with a key, Hermes uses it on its own. Because many Hermes users already have a DeepSeek key for models, set `web.search_backend` and `web.extract_backend` explicitly if you want a different backend.

### Add a key

Get one at [platform.deepseek.com/api_keys](https://platform.deepseek.com/api_keys). If you already use DeepSeek models in Hermes, there is nothing to add.

Set it with `hermes tools`, or as `DEEPSEEK_API_KEY` in your Hermes environment. The plugin reads it through Hermes's secret scope, so each profile keeps its own key.

### What it costs

DeepSeek charges $0.75 per 1,000 successful requests, for Search and for Fetch, from your DeepSeek balance. Failed requests, empty results and timeouts are not billed. See [DeepSeek's billing notes](https://api-docs.deepseek.com/guides/search).

### Test

The tests use Hermes's real plugin discovery with a mocked HTTP transport, so they make no network calls and cost nothing:

```sh
HERMES_SOURCE=/path/to/hermes-agent bash scripts/test.sh
```

Check the plugin the same way the catalog does:

```sh
hermes plugins validate . --install-deps
```

CI runs both on every push, against Hermes 0.21.6 and 1.1.0 on Python 3.14.

## Privacy you can explain in one breath

```text
Hermes web_search / web_extract  →  api.deepseek.com (DeepSeek)  →  the results or the page
```

- **What leaves your machine.** The agent's search queries and the URLs it reads go to `api.deepseek.com`. DeepSeek runs the search and fetches the pages on its own servers. See [DeepSeek's privacy policy](https://cdn.deepseek.com/policies/en-US/deepseek-privacy-policy.html).
- **Your key.** Sent to DeepSeek as a bearer token. The plugin reads it only through Hermes. It never stores, logs or writes it, and it is never echoed back in an error.
- **No cookies.** The plugin's HTTP client refuses every cookie, so nothing links one request to the next.
- **Nothing else.** No files read or written, no shell commands, no background processes, no telemetry.

## Compatibility

| Hermes Agent | Python | Status |
| --- | --- | --- |
| 1.1.0 | 3.14 | Tested in CI |
| 0.21.6 (minimum) | 3.14 | Tested in CI |

Hermes's own core dependencies need Python 3.14 at both versions, so older Pythons aren't tested.

The plugin depends only on `httpx`, which Hermes already ships.

## Limits

- Both search and fetch need a DeepSeek key with a positive balance.
- DeepSeek allows 100 search and 25 fetch requests a second per account, across all your keys. Fetch is also limited per site, so many URLs from one site can still hit a rate limit after the retries.
- Pages behind a login, a paywall, a bot wall, or DeepSeek's security policy come back as a per-page error, not a crash.
- DeepSeek has no batch fetch endpoint, so a long list of URLs is read a few at a time.

<br />

<div align="center">
  <strong>Hermes DeepSeek Web</strong><br />
  <sub>The live web, through the key you already have.</sub>
</div>

<br />

## License

[MIT](LICENSE).

> **Community project**
>
> Hermes DeepSeek Web is an independent community plugin. It is not affiliated with, endorsed by, sponsored by, or officially associated with [Nous Research](https://github.com/NousResearch), the [Hermes Agent project](https://github.com/NousResearch/hermes-agent), or [DeepSeek](https://www.deepseek.com). Hermes, Hermes Agent, Nous Research and DeepSeek are names and marks belonging to their respective owners.
