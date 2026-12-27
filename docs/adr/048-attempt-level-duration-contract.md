# ADR-048: Attempt-level duration contract

**Status**: Accepted (2026-12-27)
**Supersedes**: [ADR-043](043-workflow-attempt-trigger-evidence.md) (full).
**Updates**: [ADR-015](015-queue-metric-boundaries.md)'s Workflow Queue definition and
[ADR-023](023-attempt-duration-rerun-semantics.md)'s rerun special case.

## Context

ADR-043 defined Workflow E2E as `trigger → completed` and Workflow queue as
`trigger → first Job started`, and required a provenance-verified trigger for reruns. GitHub
does not expose a rerun request timestamp: `run.created_at` stays at the first attempt's creation,
while `run_started_at` resets on rerun but means "this attempt started", not "this attempt was
requested". As a result, trigger-based E2E and queue became unknown for every rerun, which made
coverage low on rerun-heavy workflows.

A workflow run is a sequence of one or more attempts. The idle gap between attempts is not CI
runtime and must never be included in a duration. Conversely, each attempt has its own execution
interval; for analysis we do not need to reconstruct a combined multi-attempt workflow timeline.
The unit of analysis is the attempt itself:

`(repo, run_id, run_attempt)`

GitHub's `run_started_at` resets on rerun and is the beginning of that attempt's execution. It is
the correct start endpoint for attempt-level duration, but it must not be relabeled as the trigger
request time.

## Decision

### 1. Primary metric: Attempt duration

For every observed workflow attempt (first run and reruns alike):

```text
attempt_runtime_seconds = run_started_at → verified completion
```

- The interval is scoped to one attempt. Inter-attempt idle time is excluded by definition.
- Completion evidence follows the existing evidence rules: explicit `completed_at`
  (`github_run.completed_at`) is preferred; when the same completed-attempt response omits it,
  `updated_at` may be used only as a marked proxy (`github_run.updated_at_proxy`). The response
  must be bound to the same `(repo, run_id, run_attempt)` and status must be `completed`.
- The duration value is read from validated `timing_evidence` version 1 `runtime_seconds` (or an
  equivalent validated evidence field). Legacy columns, parent-run timestamps, unverified
  `total_duration_seconds`, and missing/invalid/reversed endpoints are unknown—not zero.
- All attempts are independent samples. Reports, rankings, distributions, and comparisons use
  attempt duration as the workflow/attempt-level duration; they do not combine attempts into a
  workflow-level timeline.
- A report may apply a `min_duration` threshold. It must then show the denominator, the number of
  known-but-below-threshold attempts, and the number of unknown attempts separately; only valid
  samples enter means/percentiles, and unknown is never treated as zero or as a short attempt.

### 2. Auxiliary metric: Job startup wait

- Per Job: `job.created_at → job.started_at`.
- It may be aggregated per attempt (for example, max or distribution over the attempt's Jobs) and
  used to explain startup delay.
- It is available for first runs and reruns without a trigger.
- It may include dependency waiting and is **not** pure runner queue time; do not label it
  Workflow trigger wait or runner queue.

### 3. Deprecated trigger-based metrics

The following are no longer report or comparison targets:

- Workflow E2E `trigger → completed` (legacy `total_duration_seconds`);
- Workflow trigger queue `trigger → first Job started` (legacy attempt-level
  `queue_duration_seconds`);
- requiring `trigger_at` or a verified rerun trigger to compute an attempt's duration.

Existing database columns and `timing_evidence` keys may remain for backward compatibility and
audit, but new reports, comparisons, dashboards, and APIs must not consume them as duration or
wait evidence. `run_started_at` is never reported as a trigger time.

## Coverage and comparison

- Each timing metric has its own coverage: `valid samples / eligible samples`, deduplicated by its
  own sample key (attempt key for attempt duration, Job key for Job startup wait). The denominator
  includes observations whose value is unknown; cards, rankings, charts, and comparison reports
  each show their own coverage and missing reasons.
- Date-window anchoring must state whether it is the parent run date or attempt start; event type
  is not timing evidence.
- Comparison reports must state date anchor/timezone, filters, sample unit, first-run/rerun
  composition, valid/total counts, and missing reasons. If coverage or attempt composition differs
  between sides, show the difference or comparable slices; do not claim speedup. Do not truncate or
  winsorize real long-tail attempts.
- **Nightly cohorts**: workflows marked `comparison_name: Nightly` in `etl/repos.yaml` still split
  `event = 'schedule'` attempts from other event cohorts (each other event separately; missing
  event labeled unknown). Identification is by configured file, never filename/display-name
  inference, and event is not timing evidence. Other workflows retain all-event scope.
- PR CI lifecycle envelope (`pr_metrics.ci_duration_seconds`, earliest run creation → latest run
  completion) remains PR-only per ADR-020 and is not mixed with attempt duration.

## Consequences

- Reruns participate in the primary attempt-duration metric without needing an unknowable trigger
  timestamp; attempt-duration coverage rises substantially on rerun-heavy workflows.
- Trigger-based Workflow E2E and Workflow queue disappear from the target contract. Existing
  reports that still display them are legacy outputs from ADR-043 and must be migrated before their
  numbers are quoted as attempt durations.
- Job startup wait remains available as an auxiliary metric, with the existing caveat that it
  includes dependency waiting and is not pure runner queue time.

## Implementation status and migration

This ADR establishes the contract; it does not claim the current report or dashboard code has
already migrated.

- **Deprecated ADR**: ADR-043 is marked superseded and kept as a historical snapshot. ADR-023's
  idle-gap exclusion remains valid and is generalized here to every attempt; ADR-015's Job Queue
  definition remains as the auxiliary Job startup wait.
- **Migrated (2026-12-27)**: `.agents/skills/ci-effective-report/scripts/ci_analyze.py` now uses
  validated `timing_evidence.runtime_seconds` as the primary workflow/attempt duration in workflow
  stats, overview, management summary, Workflow Raw, drag rankings, comparison, HTML report, and
  drilldown selection/metrics. Trigger-based Workflow E2E labels/fields and the trigger-based
  Workflow queue PR-detail column were removed; Job startup wait remains per-Job.
- **Still legacy until migrated**: dashboard/PR read-model paths may still consume legacy
  `total_duration_seconds`/`queue_duration_seconds` fields and display Workflow E2E labels; they
  must be switched to validated `runtime_seconds` before they implement this ADR.
- **Migration target**: dashboard/API consumers read `timing_evidence.runtime_seconds` (validated)
  for attempt duration and Job evidence for Job startup wait; output labels distinguish attempt
  duration from legacy trigger E2E; tests cover rerun inclusion, unknown/zero separation, threshold
  accounting, and coverage denominators.
- **Backfill**: existing runtime evidence is reusable. Missing runtime evidence can be filled by
  the existing timing-evidence backfill tool using attempt-bound payloads; no trigger recovery is
  required or attempted.

## Verification (for the migration work)

- A first run and a rerun with a multi-hour inter-attempt gap both report their own
  `run_started_at → completed_at` durations; the gap is absent from all metrics.
- Missing/invalid completion evidence yields unknown with `0/N` coverage, never zero duration or a
  fabricated trigger-based value.
- Nightly cohort split and Job startup wait coverage remain unchanged in behavior while their
  labels/docs follow this ADR.
