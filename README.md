# Action Insight

Monitor GitHub Actions CI/CD metrics with a clean, interactive dashboard.

## Architecture

This project uses a local/self-hosted **PostgreSQL** database (via Docker Compose) with GitHub Actions for data collection:

- **Frontend**: Next.js app container in Docker Compose, connected to PostgreSQL through `PG_DATABASE_URL` (`src/lib/db.ts` defaults to `postgresql://action_insight:action_insight@localhost:5433/action_insight` when unset)
- **ETL Pipeline**: GitHub Actions collect runs/jobs/steps data and write directly to PostgreSQL
- **Data**: Stored in PostgreSQL (`pg/schema.sql`; runs, jobs, steps, workflow attempts, PR metrics, etc.)
- **Collection state**: Tracked in PostgreSQL `collection_state` table (backfill cursor, history completion)

```
┌─────────────────────────────────────────────────────────────┐
│                     GitHub Actions                          │
│  ┌────────────────────────┐  ┌──────────────────────────┐   │
│  │ collect-all-repos.yml  │  │ collect-repo-template.yml│   │
│  │ (per-repo jobs, manual │  │ (template for standalone │   │
│  │  workflow_dispatch)    │  │  per-repo workflow)      │   │
│  └───────────┬────────────┘  └────────────┬─────────────┘   │
└──────────────┼────────────────────────────┼─────────────────┘
               │ writes runs/jobs/steps      │
               ▼                             ▼
      ┌──────────────────────────────────────────────┐
      │  PostgreSQL (local / Docker Compose)         │
      │  pg/schema.sql · runs, jobs, steps,          │
      │  workflow_attempts/jobs/steps, pr_metrics... │
      └───────────────────┬──────────────────────────┘
                          │ PG_DATABASE_URL
                          ▼
      ┌──────────────────────────────────────────────┐
      │  Next.js app (Docker Compose `app` service)  │
      │  http://localhost:3000                       │
      └──────────────────────────────────────────────┘
```

Collection workflows are defined in `.github/workflows/collect-all-repos.yml` (per-repo collection jobs for the 7 repositories currently wired into the workflow plus PR artifact rebuild; its `schedule` cron is commented out and `workflow_dispatch` is active) and `.github/workflows/collect-repo-template.yml` (template for a standalone per-repo workflow).

**Required secrets** (configure in repository Settings → Secrets):
- `<OWNER>_<REPO>` — GitHub token for each repo's collection job (uppercase, hyphens → underscores; e.g. `VLLM_PROJECT_VLLM_ASCEND`). `collect-all-repos.yml` also passes these as `GITHUB_TOKEN_PER_REPO_<OWNER>_<REPO>` to the PR artifact rebuild job.
- `PG_DATABASE_URL` — PostgreSQL connection string used by collection/rebuild workflows; the Docker Compose app service sets it in `docker-compose.yml`.

## Getting Started

### Frontend (main branch)

```bash
npm install
npm run dev
```

Open [http://localhost:3000](http://localhost:3000).

> **Note**: The frontend reads data from PostgreSQL. Set `PG_DATABASE_URL` in `.env.local` (or use the default local Docker Compose connection at `localhost:5433`). Start PostgreSQL first with `docker compose up -d postgres`.

### Collection workflows

Actual workflow files are `.github/workflows/collect-all-repos.yml` and `.github/workflows/collect-repo-template.yml`.

- `collect-all-repos.yml` defines per-repo collection jobs for the 7 repositories currently wired into the workflow and a PR artifact rebuild job. Its hourly `schedule` cron is commented out; it runs via manual `workflow_dispatch`.
- `collect-repo-template.yml` is the template for a standalone per-repo workflow (replace `{{OWNER}}`, `{{REPO}}`, `{{REPO_SLUG}}`, and `{{TOKEN_SECRET_NAME}}`).

### Default collection behavior

Collection order is **newest-first by default** (`--reverse` is the default); pass `--forward` to walk oldest-first.

- If a repo has missing history inside the retained window, collection resumes from the earliest missing retained day.
- Progress is persisted in the PostgreSQL `collection_state` table through `backfill_cursor`.
- If history is already complete, normal incremental collection continues.
- Runs with cached jobs in PostgreSQL skip the per-run jobs API call; missing jobs are refetched even when the run row already exists.
- Raw collection persists workflow runs plus attempt-scoped `workflow_attempts`, `workflow_jobs`, `workflow_steps`, and collection state. PR artifact rebuilding is a separate step that reads existing PostgreSQL `runs` rows and writes `pr_metrics`, `pr_workflows`, and `pr_workflow_attempts`.
- PR artifact rebuilding resolves missing run-to-PR links from, in order: run payload refs, PostgreSQL's `pr_resolution_cache`, the commits API, and a small Search API fallback. Set `PR_ARTIFACT_SEARCH_RESOLUTION_LIMIT` to tune the fallback budget; the default is `20`.

### Run a workflow manually

1. Go to **Actions** → **Collect CI Data (All Repos)**.
2. Click **Run workflow**.
3. Optionally fill the workflow inputs:
   - `repo`: collect a single `owner/repo` (leave empty for all configured repos)
   - `force`: restart history backfill from the earliest retained day
   - `reverse`: collect from today backward (already the default CLI behavior)
   - `skip_rebuild`: skip the PR artifact rebuild job
   - `start_date` / `end_date`: rebuild window (`yyyy-mm-dd`)

To rebuild PR metrics from already-collected raw runs, use **Actions** → **Rebuild PR Artifacts** and provide `repo`, plus optional `start_date` and `end_date` inputs.

### Run locally

```bash
docker compose up -d postgres
export PG_DATABASE_URL="${PG_DATABASE_URL:-postgresql://action_insight:action_insight@localhost:5433/action_insight}"
# Fresh volumes apply pg/schema.sql automatically via docker-entrypoint-initdb.d.
# Existing databases replay the idempotent schema:
psql "$PG_DATABASE_URL" -v ON_ERROR_STOP=1 -f pg/schema.sql

npm install
npm run dev
```

Collect raw runs/jobs:

```bash
GITHUB_TOKEN=your_token \
PG_DATABASE_URL=postgresql://action_insight:action_insight@localhost:5433/action_insight \
npx tsx etl/scripts/collect.ts --repo owner/repo
```

Restart retained backfill from the earliest day:

```bash
GITHUB_TOKEN=your_token PG_DATABASE_URL=postgresql://action_insight:action_insight@localhost:5433/action_insight npx tsx etl/scripts/collect.ts --repo owner/repo --force-full-backfill
```

Collect newest-first (default; `--reverse` is equivalent and optional):

```bash
GITHUB_TOKEN=your_token PG_DATABASE_URL=postgresql://action_insight:action_insight@localhost:5433/action_insight npx tsx etl/scripts/collect.ts --repo owner/repo --reverse
```

Collect oldest-first (`--forward`):

```bash
GITHUB_TOKEN=your_token PG_DATABASE_URL=postgresql://action_insight:action_insight@localhost:5433/action_insight npx tsx etl/scripts/collect.ts --repo owner/repo --forward
```

Rebuild PR artifacts from existing PostgreSQL runs:

```bash
GITHUB_TOKEN=your_token PG_DATABASE_URL=postgresql://action_insight:action_insight@localhost:5433/action_insight npm run rebuild:pr-artifacts -- --repo owner/repo --start-date 2026-05-01 --end-date 2026-05-24
```

### Local maintenance tools

Use these scripts for local recovery, backfills, and validation:

| Tool | Use when | Command |
| --- | --- | --- |
| Schema init/replay | Schema changed, a fresh database is being prepared, or an existing database needs the latest tables/columns. | Fresh DB: `docker compose up -d postgres` (auto initdb). Existing DB: `psql "$PG_DATABASE_URL" -v ON_ERROR_STOP=1 -f pg/schema.sql` |
| Raw CI collection | `runs` or `jobs` are stale or missing. This fetches GitHub Actions runs/jobs and writes raw records only. | `GITHUB_TOKEN=... PG_DATABASE_URL=... npx tsx etl/scripts/collect.ts --repo owner/repo` |
| PR artifact rebuild | Raw runs already exist but PR metrics are stale, missing, or partially resolved. Prefer a bounded date range. | `GITHUB_TOKEN=... PG_DATABASE_URL=... npm run rebuild:pr-artifacts -- --repo owner/repo --start-date yyyy-mm-dd --end-date yyyy-mm-dd` |
| Legacy PR rebuild entry | Existing local notes still reference the old filename. It delegates to the new rebuild script. | `npx tsx etl/scripts/rebuild-pr-artifacts-local.ts --repo owner/repo` |
| Verification | Before handing off code changes. | `npm run lint` and `npm test` |

Operational guidance:

- Prefer `npm run rebuild:pr-artifacts` over rerunning raw collection when only `pr_metrics` or `pr_workflows` are stale.
- Use `--start-date` and `--end-date` for rebuilds whenever possible to reduce PostgreSQL reads and GitHub PR lookup calls.
- Use `collect.ts --force-full-backfill` only when the retained raw history should be rebuilt from the earliest retained day.
- Collection is newest-first by default (`--reverse` is the default); use `collect.ts --forward` only when oldest-first order is needed.
- `GITHUB_TOKEN` is optional for PR artifact rebuilds, but without it the rebuild can only use embedded run payload PR refs and `pr_resolution_cache`.

## Deploy with Docker Compose

Deployment is self-hosted with Docker Compose:

```bash
docker compose up -d --build
```

This starts:

- `postgres` — PostgreSQL 16 on host port 5433 with the `pgdata` volume; fresh volumes apply `pg/schema.sql` via `docker-entrypoint-initdb.d`
- `app` — Next.js standalone container on [http://localhost:3000](http://localhost:3000), connected with `PG_DATABASE_URL=postgresql://action_insight:action_insight@postgres:5432/action_insight`

Optional `GITHUB_TOKEN` from the environment is passed through to the `app` service. Existing database volumes do not re-run initdb, so replay schema changes with `psql "$PG_DATABASE_URL" -v ON_ERROR_STOP=1 -f pg/schema.sql`.

## Database Schema

Data is stored in PostgreSQL. The schema source is `pg/schema.sql` (mounted into Docker Compose `postgres` initdb as `/docker-entrypoint-initdb.d/01-schema.sql`).

- **repos** — Repository registry (owner, repo)
- **runs** — Workflow runs (GitHub run ID, name, branch, status, duration, date)
- **jobs**, **steps** — Legacy job/step rows retained for historical compatibility (attempt-scoped tables are primary)
- **pr_metrics** — PR-level CI metrics summaries
- **pr_workflows** — Run-level linking table between PR metrics and runs (compatibility fallback; `pr_workflow_attempts` is primary)
- **pr_resolution_cache** — Cached commit SHA to PR resolution state, including resolved PRs, not-found SHAs, failed lookups, and rate-limited attempts used to reduce GitHub API calls
- **collection_state** — Per-repo collection state (backfill cursor, history completion, latest date)
- **run_list_validators** — Durable ETag validators for recent tracked-workflow run lists
- **test_case_stats** — Per-repo test case counts by date window
- **workflow_attempts** — Attempt-scoped workflow executions keyed by `run_id` + `run_attempt` (reruns are separate attempts); includes `timing_evidence JSONB` (ADR-048 verified duration evidence) and ADR-040 cancel-annotation evidence columns
- **workflow_jobs** — Attempt-scoped jobs keyed by `run_id` + `run_attempt` + `job_id`; includes `timing_evidence JSONB` (ADR-048 verified duration evidence)
- **workflow_steps** — Attempt-scoped steps keyed by `run_id` + `run_attempt` + `job_id` + `step_number`
- **pr_workflow_attempts** — Attempt-level links between PR metrics and workflow attempts (`pr_workflows` remains for compatibility)

### Schema initialization and replay

Docker Compose mounts `pg/schema.sql` into `docker-entrypoint-initdb.d/01-schema.sql`, so fresh `pgdata` volumes get the full schema on first start. There is no automatic migration command or prebuild migration step. For an existing database, replay the idempotent schema file:

```bash
psql "$PG_DATABASE_URL" -v ON_ERROR_STOP=1 -f pg/schema.sql
```

Inside Docker (when `psql` is not installed on the host):

```bash
docker compose exec -T postgres psql -v ON_ERROR_STOP=1 -U action_insight -d action_insight -f - < pg/schema.sql
```

All statements use `IF NOT EXISTS` / `ADD COLUMN IF NOT EXISTS`, so replaying against a live database is safe (see ADR-040).

### Adding a new repository

1. Add the repo to `etl/repos.yaml`.
2. Add a collection job to `.github/workflows/collect-all-repos.yml`, or instantiate `.github/workflows/collect-repo-template.yml` with `{{OWNER}}/{{REPO}}`, `{{REPO_SLUG}}`, and `{{TOKEN_SECRET_NAME}}`.
3. Add the corresponding `<OWNER>_<REPO>` secret to the repository (and `PG_DATABASE_URL` if not already configured).
4. The PostgreSQL `repos` table is auto-populated on first collection.
