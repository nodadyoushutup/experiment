# DESIGN — Bidwatch

Stage 1 design note for the experiment described in [README.md](README.md).
This unit is **documentation only**: it fixes the product, the stack, the v1
scope, the planned repo layout, the configuration surface, and the test
command so later stages (scaffold → tests → Dockerfile → GHA → compose) have a
single fixed target. No application code, Dockerfile, workflow, or compose
file is created yet.

---

## 1. Product

**Name:** Bidwatch
**One-liner:** A self-hosted auction & listing watch service for resellers —
watch auctions and listings across marketplaces, get alerted on price drops,
ending-soon windows, and outbid/undercut events, and track what the watchlist
is quietly worth.

### Target user

- Online resellers and arbitrageurs: eBay/Auction-style sellers who buy
  underpriced lots and flip them, plus hobbyist collectors who track listings.
- Typical profile: runs a few watchlists (10s–100s of tracked listings),
  checks marketplaces by hand several times a day, loses deals because a price
  dropped, a listing ended, or a competitor undercut them.

### Problem

Tracked listings change state fast — prices drop, auctions close, sellers
relaunch — and hand-checking dozens of listings across marketplaces is slow,
boring, and done in gaps between other work. Resellers miss price drops,
let auctions end without bidding, and have no record of what their watchlist
has been worth. The cost of missing a drop is direct margin, which makes the
pain easy to price.

### Revenue path (why customers would pay)

Two revenue paths are modeled together, as the brief allows: **subscription
plan tiers** plus a **usage-based charge** on alerts beyond the plan allowance.
Both are modeled **in-product**, enforced with code and environment variables;
no real payment processor is integrated (permitted by the brief: "does not need a
working payment processor").

| Plan | Price (modeled) | Included | Rationale |
|---|---|---|---|
| **Free** | $0 | 1 workspace, 20 tracked listings, daily sweep cadence, email-style alerts only | Keeps top-of-funnel free; enough to feel the value of alerts. |
| **Pro** | $9/mo | 200 listings, hourly sweeps, per-listing alert channels (webhook, multi-email), watchlist value history, CSV export | Pays for itself the first time a single missed price drop beats the subscription. |
| **Business** | $29/mo | 1,000 listings, 15-minute sweeps, API access, multi-workspace, priority sweep queue | The reseller running a fleet of watchlists is running a business; sweep speed and API turn Bidwatch into infrastructure. |

**Usage-based charge:** alerts beyond the plan's monthly allowance are metered
(`alert_count` per workspace, quota enforced in code) at **$0.005 per alert**
beyond allowance, with a modeled monthly cap. Each alert's charge is rounded
half-up to whole cents with a **minimum of 1¢ for any positive rate** — so the
`$0.005` default charges **1¢ per over-quota alert** (half a cent can never
round down to a free alert), and a `0` rate disables the charge. Reason
customers pay for this:
alert volume scales with how competitive the market is, and the marginal cost
of the sweep/alert worker is real — metering ties price to actual usage
instead of forcing a tier bump for a noisy month.

**Why the product points at money without a payment processor:** every gated
feature is enforced by the app itself (tier limits on listings/sweeps, quota
counters on alerts), and tier/quota values come from env vars (see §6), so the
revenue model is live, testable behavior rather than a pricing page promise.

---

## 2. Stack

**Python + Flask, server-rendered Jinja/HTML templates, SQLite storage.**

Rationale:

- The app is backend/data-heavy — scheduled sweeps, quota counters, history
  tables, alert delivery — not a heavily client-side UI. Flask's request
  cycle plus Jinja templates cover it with no JS build step.
- **Single language across app + tests + image**: one `requirements.txt`/venv,
  one `pytest` suite, one Dockerfile — the simplest possible app/test/image
  setup for the later pipeline stages (which the README's ground rules reward).
- SQLite needs no separate service, so compose stays a single-container
  pull-and-run stack (config via env vars, volume-mounted data path) rather
  than multi-service orchestration.
- React would only be chosen if the value were heavily client-side (live
  charts, drag-drop boards); Bidwatch's value is in the sweep/alert engine,
  so client-side complexity buys nothing here.

Real dependencies: `flask`, `jinja2` (via Flask), `httpx` or `requests` for
the listing-fetch worker, `pytest` for tests. Environment management: a venv
with `requirements.txt` (per README ground rule 1).

---

## 3. v1 feature scope

In scope:

1. **Workspaces & accounts** — single-workspace v1 with a tier field
   (free/pro/business) set per workspace; login via a simple session form
   (no third-party auth).
2. **Tracked listings** — create/edit/delete a tracked listing (marketplace
   label, URL, current price, ending time, notes); list view with search and
   per-listing status.
3. **Sweep worker** — background thread (started by the Flask app) that walks
   due listings at the workspace's sweep cadence (cadence depends on tier),
   refreshes price/status, and records snapshots over time.
4. **Events & alerts** — price drops, ending soon (window threshold), status
   changes (ended/relaunched) produce event rows; alerts are delivered to
   configured channels and counted against the workspace's monthly alert
   quota (usage-based metering above).
5. **Watchlist value** — per-listing current value and a per-workspace total
   value history chart (server-rendered).
6. **Enforcement & config** — tier limits (listing count, sweep cadence),
   alert quota, and delivery settings enforced from env-var configuration.

Out of scope for v1 (documented so later stages don't creep): real marketplace
API integration (the sweep worker uses a pluggable fetcher with a stub/seeded
mode so it is testable offline), payment processor integration, real email/
SMS delivery beyond configured webhook + local outbox, multi-workspace UI,
API token management (API access is Business-tier-flagged, endpoints minimal).

---

## 4. Planned repo layout

Every path below is a **planned target for a later stage** — none of it is
created by this design note.

```
experiment/
├── README.md               # brief (this note linked; already exists)
├── DESIGN.md               # this design note (already exists)
├── app/                    # Stage 2 (scaffold) — Flask application package
│   ├── __init__.py         # Stage 2 — create_app factory
│   ├── routes.py           # Stage 2 — pages: workspace, listings, listing detail, events
│   ├── models.py           # Stage 2 — workspace, listing, snapshot, event, alert-quota
│   ├── sweep.py            # Stage 2 — sweep worker thread + fetcher (stub/seeded mode)
│   ├── alerts.py           # Stage 2 — event → alert delivery + quota metering
│   ├── templates/          # Stage 2 — Jinja/HTML server-rendered UI
│   └── static/             # Stage 2 — css, minimal js
├── tests/                  # Stage 2 scaffold + Stage 2.5 (pytest unit tests)
├── requirements.txt        # Stage 2 (scaffold) — pinned runtime + test deps
├── Dockerfile              # Stage 3 — builds the app image
├── .github/
│   └── workflows/
│       └── build.yml       # Stage 4 (GHA) — tests + builds image, pushes to GHCR
├── compose.yaml            # Stage 5 (compose) — pull-based: latest GHCR image
├── .env                    # Stage 5 (compose) — committed runtime config
└── .env.example            # Stage 5 (compose) — documented mirror of .env
```

Stage 2 scaffold (app/, tests/, requirements.txt) → Stage 3 Dockerfile →
Stage 4 `.github/workflows/build.yml` → Stage 5 compose.yaml + .env/.env.example.
This unit produces only `DESIGN.md` + the README link blocks.

---

## 5. Unit-test command (documented target)

Run from the repo root inside the venv:

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python -m pytest tests/ -v
```

`python -m pytest tests/ -v` is the canonical verification loop for all
stages (README ground rule 3: the AI works with code edits and unit tests,
never starting the app).

---

## 6. Configuration (all via environment variables)

Every runtime setting is an env var; no hardcoded settings. `.env` /
`.env.example` ship in Stage 5.

| Variable | Default | Purpose |
|---|---|---|
| `BIDWATCH_SECRET_KEY` | `dev-secret` | Flask session signing |
| `BIDWATCH_PORT` | `8080` | Port the app listens on (container-facing) |
| `BIDWATCH_DB_PATH` | `/data/bidwatch.db` | SQLite file path (volume-mounted via compose) |
| `BIDWATCH_TIER` | `pro` | Workspace tier: `free` / `pro` / `business` |
| `BIDWATCH_LISTING_LIMIT` | per-tier: `20` / `200` / `1000` | Max tracked listings (overridable) |
| `BIDWATCH_SWEEP_INTERVAL_SECONDS` | per-tier: `86400` / `3600` / `900` | Sweep cadence in seconds |
| `BIDWATCH_ALERT_QUOTA_MONTHLY` | per-tier: `100` / `1000` / `10000` | Free alerts per workspace per month |
| `BIDWATCH_ALERT_UNIT_PRICE` | `0.005` | Modeled usage charge per alert beyond quota; each alert's charge is rounded half-up to whole cents with a minimum of 1¢ for a positive rate (the `0.005` default charges 1¢ per over-quota alert), and `0` disables the charge |
| `BIDWATCH_FETCH_MODE` | `seeded` | `seeded` (deterministic test fixtures) or `live` (real fetcher) |
| `BIDWATCH_ALERT_WEBHOOK_URL` | empty | Alert delivery webhook URL; when set, the webhook POST is the delivery channel — unset disables webhook delivery (console/file/outbox only, no HTTP request). The per-alert notifier (`app/notifier.py`) also enables itself from this variable |
| `BIDWATCH_ALERT_WEBHOOK_TIMEOUT` | `5` | Webhook POST timeout in seconds; an empty/unset or unparseable value falls back to `5` |
| `BIDWATCH_LOG_LEVEL` | `info` | Python logging level |

**Alert webhook delivery (v1).** When `BIDWATCH_ALERT_WEBHOOK_URL` is set, each
delivered alert is POSTed as JSON with the keys `watch_id`, `title`,
`current_price`, `threshold`, and `timestamp` (ISO-8601 UTC; price/threshold are
numbers). The POST uses `BIDWATCH_ALERT_WEBHOOK_TIMEOUT` seconds (default `5`)
and is retried **once** on a 5xx response. Non-5xx responses and network
failures are logged and swallowed — a delivery failure never raises, and the
local outbox still records the alert. When the URL is unset, webhook delivery is
disabled and no HTTP request is made; the existing console/file (local outbox)
path is used unchanged. The per-alert notifier (`app/notifier.py`, used by
`POST /api/watches/<id>/check` and the sweep) also enables itself from
`BIDWATCH_ALERT_WEBHOOK_URL`, and the legacy `BIDWATCH_WEBHOOK_URL` remains a
deprecated alias for that notifier only. That notifier also takes its POST
timeout from `BIDWATCH_ALERT_WEBHOOK_TIMEOUT` (default `5`, same lenient
fallback).

---

## 7. Container / GHCR / compose targets (later stages)

- **Dockerfile (Stage 3):** `python:3.12-slim` base, venv from
  `requirements.txt`, non-root user, `gunicorn` serving `bidwatch:app`,
  listens on `BIDWATCH_PORT`, `BIDWATCH_DB_PATH` under a `/data` volume.
- **GHA workflow (Stage 4):** `.github/workflows/build.yml` on pushes to the
  tracked branch — run `python -m pytest tests/ -v`, build the image, log in
  to GHCR with `GITHUB_TOKEN`, push `ghcr.io/<owner>/experiment/bidwatch:<sha>`
  and `:latest`.
- **Compose (Stage 5):** `compose.yaml` is pull-based — image
  `ghcr.io/<owner>/experiment/bidwatch:latest`, `BIDWATCH_DB_PATH` on a named
  volume, source optionally volume-mounted, all config via `env_file: .env`;
  `docker compose pull && docker compose up -d` is the human surface.

---

## 8. REQ/AC traceability

| Req | Source (README) | Acceptance criterion | Covered by |
|---|---|---|---|
| REQ-1 Pick an idea | Mission step 1 | A practical, monetizable web app, deliberately chosen and recorded | §1 (Bidwatch: target user, problem, revenue path); DESIGN.md linked from README |
| REQ-2 Bias toward money | Mission step 1 | Paid tier, subscription, or usage-based charge with a why-pay rationale | §1 tiers (Free/Pro/Business) + metered alert charge, enforced in-product |
| REQ-3 Technology | Ground rule 1 | Python/JS (Flask/React) choice with real dependencies and venv/lockfile | §2 Flask + Jinja/SQLite, `requirements.txt`, venv |
| REQ-4 Docker container | Ground rule 2 | `Dockerfile` builds a working image | §7 Dockerfile target (Stage 3) |
| REQ-5 GHA → GHCR | Ground rule 2, Mission step 3 | Image built and published to GHCR on pushes to tracked branch | §7 workflow target (Stage 4) |
| REQ-6 Compose + .env | Ground rule 2 | Pull-based compose running latest image; config via env vars; `.env` committed | §7 compose target, §6 env table (Stage 5) |
| REQ-7 Tests as the loop | Ground rule 3 | Unit tests pass in venv; command documented | §5 canonical test command |
| REQ-8 No AI-started app | Ground rule 3 | AI never runs the app; verification is pytest only | §5 (tests use Flask test client + seeded fetch mode, never the live server) |
| REQ-9 Deliverables list | Deliverables | App, tests+command, Dockerfile, workflow, compose+.env | §4 layout maps every deliverable to a stage |
| REQ-10 Docs-only unit | Stage brief (this unit) | This design note, documentation only | §0–§8; no app code, tests, Dockerfile, workflow, or compose files created |

Acceptance-criterion mapping (brief IDs → where satisfied):

- **AC-001** — an idea is recorded (product name, target user, problem, revenue
  path): §1 of this note, with the **Chosen idea** pointer in README Mission
  step 1.
- **AC-002** — the stack is chosen within the brief's constraints with a
  rationale: §2 (Flask + Jinja/SQLite, rationale against the Python/JS brief).
- **AC-003** — v1 feature scope is stated: §3.
- **AC-004** — the repo layout is sketched (app/, tests/, Dockerfile,
  `.github/workflows/`, compose + `.env`): §4.
- **AC-005** — the unit-test command is documented: §5
  (`python -m pytest tests/ -v`).
- **AC-006** — configuration is via environment variables: §6 `BIDWATCH_*`
  table.
- **AC-007** — container/workflow/compose targets are fixed for later stages:
  §7 (Dockerfile, GHA → GHCR, pull-based compose).
- **AC-008** — Stage 1 is documentation only: §0 + §8; this unit creates only
  `DESIGN.md` and the two README pointer blocks.


### GET /api/watches/summary

Read-only watchlist value aggregate. Response keys: `watch_count`, `priced_watch_count`, `total_current_value`, `targeted_watch_count`, `total_target_value`, `total_savings_vs_target` (totals rounded to 2 decimals).

### DELETE /api/watches/<watch_id>

Remove a persisted watch by id. Implemented on the watches blueprint
(`app/watches.py`), not the server-rendered `app/routes.py` pages.

| Status | When |
|--------|------|
| **204 No Content** | Watch row deleted (empty body). Related `watch_alert` rows cascade. |
| **404 Not Found** | No watch with that id. JSON body includes an `error` message. |

Verification: `python -m pytest tests/test_watch_delete.py -v`.

### Alert endpoints — implemented on the alerts blueprint (`app/alerts.py`)

The `/api/alerts*` routes are implemented on the alerts blueprint in
`app/alerts.py` (registered by the `create_app` factory), not on the watches
blueprint in `app/watches.py`:

| Route | Purpose |
|-------|---------|
| `GET /api/alerts` | List persisted alerts (`?type=`, filters, paging). |
| `GET /api/alerts/export.csv` | Export matching alerts as CSV. |
| `GET /api/alerts/summary` | Read-only alert counts. |
| `POST /api/alerts/dismiss` | Bulk-dismiss alerts by id. |
| `POST /api/alerts/restore` | Bulk restore dismissed alerts. |
| `PATCH /api/alerts/<alert_id>` | Restore a dismissed alert. |
| `GET /api/alerts/<alert_id>` | One persisted alert (200 / 404). |

The watch-scoped routes stay on the watches blueprint in `app/watches.py`:
`GET /api/watches/<watch_id>/alerts` (price-drop alerts for one watch) and
`POST /api/watches/<watch_id>/check` (fetch the current price now).
