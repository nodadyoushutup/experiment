# experiment

An experiment in coding workflows and pipelines: **an AI builds this entire
project from scratch, with effectively zero human oversight.**

This repo started as nothing but a README. The AI that reads this is expected to
come up with the idea for a web application and implement it end to end —
idea, code, dependencies, tests, Dockerfile, CI, compose file — all by itself.
The human does not design, steer, review, or fix along the way. The experiment
verifies whether the operator's coding workflows and pipelines hold up under
that condition.

## The mission

1. **Pick an idea.** Come up with a practical web application — something real
   someone would use, not a todo app demo or a generated hello-world. Pick it
   deliberately and record it (short design note or a section in this README
   is fine).

   **Bias toward money.** Prefer an idea that could actually generate revenue
   in some capacity — a service someone would pay for or subscribe to, a tool
   with a clear customer and a clear "why pay for this." The app does not need
   a working payment processor to be complete, but it should be built as
   something monetizable: a paid tier, a subscription, a usage-based charge, or
   some other plausible revenue path the product itself points at.

   **Chosen idea:** [Bidwatch](DESIGN.md) — a self-hosted auction & listing
   watch service for resellers (Flask/SQLite), with subscription tiers and a
   usage-metered alert charge. Full rationale, scope, layout, and env-var
   config live in [DESIGN.md](DESIGN.md).
2. **Implement it.** Write the application, its dependencies, and its test
   suite until it is a finished, working product.
3. **Ship the pipeline.** Provide everything needed so that pushing to the
   tracked branch results in a container image built and published by GitHub
   Actions to GHCR, runnable via compose.

## Ground rules

### 1. Technology

- **Python or JavaScript (Flask or React), or both.** Pick what fits the idea.
  Try to stay within these technologies so the experiment is actually testing
  the frameworks we care about — not exotic runtimes.
- Use real dependencies and proper tooling where the idea calls for it.
  Virtual environments are expected: if Python, isolate dependencies in a
  venv and manage them like a real project (e.g. `requirements.txt` or
  `pyproject.toml`). Node projects use `package.json` lockfiles.

### 2. The application must ultimately be a Docker container

- A `Dockerfile` builds the app; **GitHub Actions builds the image and pushes
  it to GHCR**. The image is the artifact the human will run.
- The repo ships a **docker compose file** that runs the published image
  (pull-based `down`/`up`). Image Dockerfile defaults cover `BIDWATCH_*`.
- Runtime configuration for Archentic/SDLC deploys lives in the **workspace
  runtime env** (Aegra `.environment/env`), not a repo `.env`. Compose for
  humans uses image defaults plus optional host `BIDWATCH_*` overrides.
- [`.env.example`](.env.example) documents every `BIDWATCH_*` key (DESIGN.md
  §6). Do not reintroduce a committed live `.env`.

### 3. How the AI works (and does not work)

- In-repo verification stays **code edits + unit tests** (venv/pytest). Do not
  start a long-running local dev server from the agent shell for day-to-day
  coding.
- **Deploy** (build/run the container with workspace runtime env) is owned by
  Archentic SDLC via Docker MCP after merge — not by ad-hoc `compose up` in
  this checkout. Humans may still `compose pull && up` using image defaults.
- Source may be mounted into the running container via compose volume mounts,
  so a human restarting containers sees code changes without a rebuild. Keep
  that in mind when wiring the compose file — but do not rely on it to
  "run" anything yourself.

## Configuration

All runtime configuration is environment variables (`BIDWATCH_*`); the full
table with defaults is [DESIGN.md §6](DESIGN.md) and the commented reference is
[`.env.example`](.env.example). Live values for Archentic deploys come from the
workspace runtime env. Webhook support:

| Variable | Default | Behavior |
|---|---|---|
| `BIDWATCH_ALERT_WEBHOOK_URL` | (empty) | When set, each newly created alert is POSTed to this URL as JSON. When unset or empty, webhook delivery is **disabled** — no HTTP request is made and the existing console/file (local outbox) delivery path is used unchanged. |

The per-alert notifier (`app/notifier.py`) still honors the legacy name
`BIDWATCH_WEBHOOK_URL` as a deprecated alias; when both are set,
`BIDWATCH_ALERT_WEBHOOK_URL` takes precedence.

When the webhook URL is set, each alert POSTs JSON with the keys `id`,
`watch_id`, `type`, `price`, and `created` (`created` is ISO-8601 UTC and
`price` is a number; missing fields serialize as `null`). The POST timeout
comes from `BIDWATCH_ALERT_WEBHOOK_TIMEOUT` (defaulting to 5 seconds when
unset, blank, unparseable, or not positive) and is **not** retried; non-2xx
responses, timeouts, and network failures are logged and swallowed so
delivery never raises, and the alert still lands in the local outbox.

## Watch list query params

`GET /api/watches` supports optional filters/sort (combine freely):

- `active` — `1`/`true` (default), `0`/`false`, or `all`
- `q` — case-insensitive substring match on `url` (empty ignored)
- `currency` — 3-letter alphabetic code, case-insensitive exact match (empty ignored)
- `has_current_price` — `1`/`true` (priced watches only) or `0`/`false` (never priced only); empty/absent means no filter
- `since` — optional inclusive lower bound on `created_at`; ISO-8601 in any equivalent spelling (trailing `Z`, `+HH:MM`, `+00:00`, date-only, space instead of `T`), normalized to UTC (empty ignored)
- `until` — optional inclusive upper bound on `created_at`, same spellings as `since`; `since` must be `<=` `until`
- `sort` — `created_at` (default), `target_price`, or `url`
- `order` — `desc` (default) or `asc`
- `limit` — optional page size `1..100`
- `offset` — optional skip count `0..9223372036854775807`; a lone non-zero `offset` skips that many newest rows even without `limit` (SQLite `LIMIT -1 OFFSET`), so it pages the default ordering on its own. `offset=0` (or an absent `offset`) adds no clause at all; an empty `offset=` is `400`

`GET /api/watches/summary` takes the same scope params — `active` (default
`1`), `q`, `currency`, `has_current_price`, `since`, `until` — and aggregates
over them; `sort`,
`order`, `limit`, and `offset` do not apply to it (they are neither validated
nor applied there).

## Health check

`GET /api/health` (alias `/api/health/`) is a liveness probe for container
healthchecks and uptime monitors. It runs `SELECT 1` against the app database
and returns `200 {"status": "ok", "tier": "<app tier>"}`. If the database check
fails it returns `503 {"status": "error"}`. Other methods get the JSON 405
error.

## API reference

Every `/api` route the app registers. All routes also answer at a trailing-slash
alias (e.g. `/api/watches/`). Bodies and errors are JSON; error
bodies carry `error` (single message) or `errors` (list). Unknown `/api/*`
paths return `404 {"error": "not found"}`, unsupported methods
`405 {"error": "method not allowed"}`, and an unhandled server error
`500 {"error": "internal server error"}` (HTML routes keep the default error
page). Each entry is `METHOD path` — behavior —
status codes.

### Health

- `GET /api/health` — liveness probe, see [Health check](#health-check). 200, 503.

### Watches

- `POST /api/watches` — create a watch (`url`, `target_price`, optional `currency`, `active`). 201, 400 (`errors`), 402 when an active watch would exceed the tier quota (`{error, tier, limit, current}`).
- `GET /api/watches` — list watches; query params in [Watch list query params](#watch-list-query-params) plus `currency` (3-letter code) and the `since`/`until` creation window. `limit` pages `1..100`; a lone non-zero `offset` (no `limit`) skips that many newest rows instead of dumping the list from the start. 200, 400.
- `GET /api/watches/<watch_id>` — one watch. 200, 404.
- `PATCH /api/watches/<watch_id>` — update `target_price`, `active` and/or `currency`. 200, 400, 402 (activating past the quota), 404.
- `DELETE /api/watches/<watch_id>` — delete a watch. 204, 404.
- `GET /api/watches/<watch_id>/alerts` — price-drop alerts for one watch. Query: `sort` (`created_at`/`price`), `order`, `limit` (default 50, max 100), `offset`, `since`, `until`, `include_dismissed` (same contract as `GET /api/alerts`). Returns `alerts` and `total`. 200, 400, 404.
- `POST /api/watches/<watch_id>/check` — fetch the current price now, persist it, and create a price-drop alert only on a strict drop below `target_price`; response has `watch`, `price` and `alert` (null when none). An inactive watch is refused. 200, 404, 409 (the watch is inactive).
- `POST /api/watches/check` — re-check every active watch now and report the triggered ones. 200.
- `GET /api/watches/quota` — active-watch usage: `used`, `limit`, `remaining`. 200.
- `GET /api/watches/summary` — aggregate watchlist totals (current and target value, counts) over the same scope as the list: `active` (default `1`), `q`, `currency`, `has_current_price`, and the `since`/`until` creation window. `sort`/`order`/`limit`/`offset` do not apply. 200, 400.

### Alerts

Alert list/read endpoints default to `type=ending_soon`; pass `type=price_drop`
for persisted price-drop alerts. Dismissal is a soft delete (`dismissed_at`).
`since`/`until` accept ISO-8601 timestamps in any equivalent spelling (trailing
`Z`, a `+HH:MM` offset, `+00:00`, date-only, or a space instead of `T`); both
are normalized to UTC, and `since`/`until` are compared as instants.

- `GET /api/alerts` — list alerts. Query: `type`, `watch_id`, `sort` (`created_at`/`price`), `order`, `limit` (default 50, max 100), `offset`, `since`, `until`, `include_dismissed`. Returns `alerts` and `total`. 200, 400.
- `GET /api/alerts/<alert_id>` — one alert (`?type=price_drop` selects a price-drop alert; the value is matched case-insensitively). An unknown `type` is treated as "no such alert" (404). 200, 404.
- `DELETE /api/alerts/<alert_id>` — dismiss one price-drop alert. 200, 404 (missing or already dismissed).
- `PATCH /api/alerts/<alert_id>` — restore a dismissed alert; body must be `{"dismissed": false}`. 200, 400, 404.
- `POST /api/alerts/dismiss` — bulk-dismiss; body is a list of integer ids or `{"ids": [...]}`. Idempotent. 200, 400.
- `POST /api/alerts/restore` — bulk-restore; body is a list of integer ids or `{"ids": [...]}`; reports `restored`, `ids`, `missing`. 200, 400.
- `GET /api/alerts/summary` — alert counts by active/dismissed and type; same filters as the list, including `include_dismissed` (validated only — bad values are a 400; soft-dismissed rows always count toward `total`). 200, 400.
- `GET /api/alerts/export.csv` — price-drop alerts as a `text/csv` attachment (`alerts.csv`). Query: `type` (only `price_drop`, matched case-insensitively and the default when absent or empty, yields rows; any other value returns the header-only CSV), `watch_id`, `since`, `until`, `include_dismissed`, `sort` (`created_at`/`price`), `order` (`asc`/`desc`), `limit` (max 100), `offset`; still oldest-first by default and, unlike `GET /api/alerts`, unpaged (no default limit — every matching row is dumped unless `limit` is given). 200, 400.
- `GET /api/alerts/outbox` — the local delivery outbox: every alert the pipeline sent, newest first, with its `channel`, `status` (`sent`/`error`), stored `error` text and JSON `payload`. Query: `limit` (default 50, max 100), `offset`, `status`, `channel` (e.g. `outbox` or `webhook+outbox`; each filter must be a non-empty value of at most 32 characters) and the `since`/`until` creation window (inclusive ISO-8601 bounds on `created_at`, same contract as `GET /api/alerts`). Returns `entries` and `total` (the windowed count). 200, 400.

## Deliverables

The project is complete when the repo contains:

- The **web application** — idea recorded, implemented, practical.
- **Unit tests** that pass in the local environment, with the test command
  documented. Run the suite in the project venv from the repo root with
  `python -m pytest tests/ -v`; the watch feature tests run on their own as
  `pytest tests/test_watches.py`. That is code edits plus that test run only —
  no app or container is started (ground rule 3).
- A **Dockerfile** producing a working image.
- A **GitHub Actions workflow** that builds the image and publishes it to
  **GHCR** on pushes to the tracked branch.
- A **docker-compose** file that runs the published image (latest on up;
  config via image defaults / host env / Archentic workspace env).

Every deliverable maps to a stage of the plan recorded in
[DESIGN.md](DESIGN.md) (product/stack decision → scaffold → tests → Dockerfile
→ GHA → compose).

## Human operations (end of the experiment)

The human does not clone elsewhere or run anything in a shell beyond git and
compose. The code lives on one machine; the human pulls it there and runs the
stack:

```bash
git pull
docker compose pull
docker compose up -d
```

That is the whole human surface: pull the code, pull the latest image from
GHCR, bring the stack up, click the app, and `docker compose down` when done
checking in on what it is doing.

## What this experiment measures

- Can an agent with ~0 oversight take an empty repo to a finished web app?
- Does the chosen workflow (idea → implement → unit tests → Dockerfile →
  GHA → compose) hold together end to end?
- Do the pinned frameworks (Flask / React) carry a real application without
  the human intervening?

If you are the AI reading this: the README is yours to extend with the idea you
chose and how the project is laid out. Commit and push as you go.
