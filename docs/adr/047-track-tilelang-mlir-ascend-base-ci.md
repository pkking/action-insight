# ADR-047: Track tilelang-mlir-ascend Base CI workflow

## Status

Accepted (2026-12-27)

## Context

`tile-ai/tilelang-mlir-ascend` changed workflows more than once during November–December 2026.
ADR-042 recorded that upstream deleted `base_ci.yml` and moved the Ascend job into `ci.yml`, so
`etl/repos.yaml` switched to tracking `ci.yml` as `Base CI` / `PR`.

On 2026-12-27 a data-gap check found that:

- the local database has no runs for this repository after 2026-12-01;
- upstream has `base_ci.yml` active again and ran it on 2026-12-17, 12-18, 12-19, 12-21, 12-23
  and 12-25 (39 runs since 2026-11-20), while `ci.yml` last ran on 2026-12-01;
- hourly collection logs report `collect tile-ai/tilelang-mlir-ascend OK`, so this was a config
  drift blind spot rather than a failed collection;
- the current `base_ci.yml` test job uses the reusable `test_npuir_wheel.yml` workflow with runner
  label `linux-aarch64-a3-800i-2`, so it still requires NPU drill-down coverage.

## Decision

1. Track `base_ci.yml` as the report target for `tile-ai/tilelang-mlir-ascend`:
   `npu_drilldown: true`, `report_name: Base CI`, `comparison_name: PR`, `comparison_group: tilelang`.
2. Keep `ci.yml` as a collection-only workflow rule (no `report_name` / `npu_drilldown`). It still
   exists upstream and last produced runs on 2026-12-01; retaining it preserves residual/history
   collection if it is re-enabled, without adding a second `Base CI` row to comparison reports.
3. Backfill the new workflow for the recent comparison window with a scoped
   `collect.ts --repo tile-ai/tilelang-mlir-ascend --days N --reverse` run, then rebuild PR
   artifacts for that repository.

## Consequences

- The recent 2026-12-13..2026-12-26 comparison report gains the missing tilelang-mlir Base CI data
  after backfill.
- Historical `ci.yml` rows remain in PostgreSQL under their original `workflow_file`; they are not
  counted under the `Base CI` report row. Reports comparing across the switch must note the
  workflow-file change.
- NPU drill-down count stays unchanged: the flag moves from `ci.yml` to `base_ci.yml`.
- Tracking drift should be re-checked when the repository's daily volume collapses; the
  2026-11-26 audit method remains the template (per-workflow recent totals vs config).

## Verification

- `npm run validate:repos` and `npm run validate:repos:online` pass.
- Scoped collection for `tile-ai/tilelang-mlir-ascend` fills the recommended window.
