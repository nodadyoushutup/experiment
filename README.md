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
- The repo ships a **docker compose file** and a **`.env` file** that run the
  image. The compose file always uses the latest image build when you
  `down`/`up` (pull-based, not rebuild-based).
- The app may be configured via environment variables; keep `.env` as the
  single place for runtime configuration.
- **`.env` is committed to the repo**, like everything else. Secrets exposure
  is acceptable for this experiment — this repo never leaves this machine and
  keys are expected to be cycled eventually. Do not add a secrets store, a
  secret manager, or gitignore the env file "to be safe." The goal is that the
  human can simply `git pull` where the code lives, then `compose up` /
  `compose down` and watch the thing.

### 3. How the AI works (and does not work)

- The AI **never starts the app**. No `docker compose up`, no long-running
  dev server. Starting containers is a human step that happens at the end,
  when the human is satisfied.
- The AI works **exclusively with code edits and unit tests** — run the test
  suite in a proper local environment (venv for Python, node for JS) as part
  of the build loop. That is the entire verification loop.
- Source may be mounted into the running container via compose volume mounts,
  so a human restarting containers sees code changes without a rebuild. Keep
  that in mind when wiring the compose file — but do not rely on it to
  "run" anything yourself.

## Configuration

All runtime configuration is environment variables (`BIDWATCH_*`); the full
table with defaults is [DESIGN.md §6](DESIGN.md) and the commented, committed
reference is [`.env.example`](.env.example) (the live stack reads `.env`). The
the alert-delivery knob added for webhook support:

| Variable | Default | Behavior |
|---|---|---|
| `BIDWATCH_WEBHOOK_URL` | (empty) | When set, each newly created alert is POSTed to this URL as JSON. When unset or empty, webhook delivery is **disabled** — no HTTP request is made and the existing console/file (local outbox) delivery path is used unchanged. |

When the webhook URL is set, each alert POSTs JSON with the keys `id`,
`watch_id`, `type`, `price`, and `created` (`created` is ISO-8601 UTC and
`price` is a number; missing fields serialize as `null`). The POST uses a
5-second timeout and is **not** retried; non-2xx responses, timeouts, and
network failures are logged and swallowed so delivery never raises, and the
alert still lands in the local outbox.

## Watch list query params

`GET /api/watches` supports optional filters/sort (combine freely):

- `active` — `1`/`true` (default), `0`/`false`, or `all`
- `q` — case-insensitive substring match on `url` (empty ignored)
- `sort` — `created_at` (default), `target_price`, or `url`
- `order` — `desc` (default) or `asc`
- `limit` — optional page size `1..100`
- `offset` — optional skip count `>= 0` (with `limit`)

## Health check

`GET /api/health` (alias `/api/health/`) is a liveness probe for container
healthchecks and uptime monitors. It runs `SELECT 1` against the app database
and returns `200 {"status": "ok", "tier": "<app tier>"}`. If the database check
fails it returns `503 {"status": "error"}`. Other methods get the JSON 405
error.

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
- A **docker-compose** file + **`.env`** that run the published image
  (latest image on up, config via environment).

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
