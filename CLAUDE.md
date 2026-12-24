# CLAUDE.md

`hermes-deepseek-web` is a Hermes Agent web backend, provider name `deepseek`. It sends `web_search` to DeepSeek Search (`POST https://api.deepseek.com/v1/tools/search`) and `web_extract` to DeepSeek Fetch (`POST https://api.deepseek.com/v1/tools/fetch`, one request per URL, returning the page as Markdown).

This repo (`lpf23/hermes-deepseek-web`) is a **fork** of `Adolanium/hermes-deepseek-web`. The fork's changes are the 0.2.0 rate-limit, retry and dates work, the 0.2.1 search-limit and cookie fixes, and the CI setup. Keep Adolanium's credits: the copyright line in `LICENSE`, `author` and `homepage` in `plugin.yaml`, and the README's attribution. PRs go to this fork, not upstream, unless the maintainer asks.

Installs use `hermes plugins install lpf23/hermes-deepseek-web` (no `--ref`), so they track `main`. An installed copy moves to the newest `main` when `hermes plugins update hermes-deepseek-web` runs, or on its own if the profile turned on `plugins.auto_apply` (off by default; otherwise the gateway only checks once a day and logs that an update exists). **Treat every merge to `main` as able to reach production.**

## Layout

| Path | What it is |
|---|---|
| `provider.py` | Everything: constants, retry machinery, search, extract |
| `__init__.py` | `register(ctx)`; registers `DeepSeekWebSearchProvider` |
| `plugin.yaml` | Manifest. `version` must equal `VERSION` in `provider.py` (a test checks) |
| `tests/test_provider.py` | All tests, with the harness at the top: `install()`, fixtures `provider`, `module`, `keyed`, `requests`, `waits`, autouse `instant_retries` |
| `scripts/test.sh` | Wraps Hermes's `scripts/run_tests.sh` |
| `assets/catalog-banner.png` | The README's banner (upstream's catalog listing) |

There are no recorded API fixtures and no live tests: every test uses mocked responses.

## Running the tests

They need **Python 3.14** (Hermes's core dependencies require it) and a Hermes Agent source checkout. They never touch the network.

```sh
# Once: Hermes at a pinned ref, installed from its lockfile (as CI does)
git clone https://github.com/NousResearch/hermes-agent.git ../hermes
cd ../hermes && git checkout 064c0c9df2d1df27a813b5978bcd11fd757dcb2d   # v1.1.0
UV_PROJECT_ENVIRONMENT=../hermes-venv uv sync --frozen --group dev --python 3.14
cd -

# Every time
HERMES_SOURCE=../hermes HERMES_PYTHON=../hermes-venv/bin/python HERMES_HOME=$(mktemp -d) bash scripts/test.sh
(cd ../hermes && ../hermes-venv/bin/python -m hermes_cli.main plugins validate "$OLDPWD" --install-deps)
```

- CI (`.github/workflows/tests.yml`) runs both commands against Hermes **v0.21.6** (the `requires_hermes` floor) and **v1.1.0** (the version in production). Both must pass. Plain pip can't resolve Hermes v1.0+; use `uv sync --frozen`.
- On v1.1.0 the validator warns about the private `tools.context.is_interrupted` import. It fails safe (if the import goes, only fast `/stop` is lost), and Hermes's own bundled web backends use it too. Leave it unless the maintainer decides otherwise.

## Rules for changes

**Secrets and privacy**
- The key is `DEEPSEEK_API_KEY`, the same one Hermes uses for DeepSeek models. It is read only through `agent.secret_scope.get_secret` (per profile). Never log it, put it in an error, or send it anywhere but `api.deepseek.com`.
- **Secret check:** `.githooks/pre-commit` stops commits that look like they contain a secret. Git leaves it off in a new clone until you run `git config core.hooksPath .githooks` there. Never use `--no-verify` to get past it; show Lee the match instead. `.githooks/secret-patterns` and `.claude/hooks/guard.sh` hold the same patterns, so add a new key format to both.
- Every `httpx` client is built with `**_client_options()`, whose cookie jar refuses all cookies.
- Headers: only `Accept`, `Authorization` and `User-Agent: hermes-deepseek-web/<version>`.
- Error text shown to the model is short, says what to do, and is capped at 300 characters (`_MESSAGE_MAX`).

**Requests and billing**
- DeepSeek bills each successful request ($0.75 per 1,000), so anything it would reject is refused locally, without a request: empty queries, queries over 128 characters (`QUERY_MAX`), and URLs that aren't http(s), have no host, carry a username or password, or exceed 8,192 characters.
- Payloads: search `{query, count}` (count 1–50, `SEARCH_LIMIT_MAX`; `_limit` turns anything that isn't a number into 5; `need_content` deliberately off); fetch `{url}`. Tests assert the exact body; update them with any payload change.
- Fetch runs at most `CONCURRENCY` (5) requests at once: DeepSeek allows 25 a second per account but also limits each site at an unpublished rate.

**Time budget and retries**
- One call, all attempts and waits included, ends within `CALL_BUDGET` (100 s), under Hermes's 120 s `web.extract_timeout`, which would otherwise discard every page in the call. Don't add waits or requests outside it.
- Retries: 408, 429, 5xx and connect errors, at most twice (`RETRY_DELAYS` 1 s then 3 s, or `Retry-After` up to 10 s, lengthened by 0–50% jitter); never read timeouts or other 4xx. A retry is skipped if it would leave less than `MIN_ATTEMPT_TIME`. A waiting retry gives up its concurrency slot. Respect `/stop` (`_interrupted()`).
- A final error says how many attempts were made.

**Results**
- Search hits: `title`, `url`, `description` (DeepSeek's `summary`, else `snippet`), `position`, plus `date` when it's a non-empty string. Rows without a URL are dropped.
- Extract: one document per requested URL, in request order; a URL that fails gets its own `error` and never stops the others. Empty content is an error, not an empty page.

**Naming**
- Provider name `deepseek`. Hermes doesn't bundle one with that name today; check before release that it still doesn't, since its registry lets one provider replace another of the same name.
- Because the key is shared with DeepSeek models, any profile with it sees this backend as available. Profiles that use it set `web.search_backend` / `web.extract_backend: deepseek` explicitly; the README says so.

## Tests: conventions

- Mock the network with the `requests` fixture (`httpx.MockTransport`); never call the real API.
- `instant_retries` (autouse) zeroes the waits; `waits` records retry waits without sleeping. Timing tests patch the budget constants instead of sleeping.
- A test that needs a feature only some Hermes versions have must skip on the others (`pytest.importorskip` / `hasattr`), so the suite passes on both pins. None does yet.
- When a change matters, check the tests catch it: break the code and confirm something fails.

## Workflow

- Work on a branch and push it; the maintainer reviews and merges the PR. Don't merge, and don't push to `main`.
- Before pushing: tests and validation pass on both Hermes pins, and `ruff check --select F,E9,B` is clean.
- A behaviour change updates the README (it documents costs, limits and privacy) and, for a release, `version` in both `plugin.yaml` and `provider.py`.
- Hermes CLI commands in docs and instructions are written as plain `hermes …` (the maintainer's shell wraps it), e.g. `hermes plugins update hermes-deepseek-web`.
