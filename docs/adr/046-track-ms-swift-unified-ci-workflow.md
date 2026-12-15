# ADR-046: Track ms-swift unified CI workflow

## Status

Accepted

## Context

Upstream `modelscope/ms-swift` replaced `citest.yaml` and `citest_npu.yaml` with `ci.yaml`. Its test matrix now separates CUDA, CPU and NPU by accelerator, and a separate compatibility job also runs on GPU. The deleted workflow files cause online inventory validation to fail.

## Decision

Track `ci.yaml` as the single `ci` / `PR` entry in `etl/repos.yaml`, rather than retaining deleted workflow entries. The GPU/NPU split is now a job matrix/accelerator distinction, not a workflow-file distinction.

The NPU matrix leg uses the `linux-aarch64-a2-1` runner label, whereas CUDA and CPU use `gpu`. The former NPU-only workflow had `npu_drilldown: true`, but that flag scopes whole workflow files, not individual matrix legs. Do not apply it to the mixed workflow or set a workflow-wide `static_resources` hint: either would misrepresent other jobs. Job-level NPU drill-down needs a matrix/runner-label path before this workflow can be included safely.

## Consequences

Historical `citest` rows retain their original `workflow_file` and remain history; this change does not rewrite or backfill them. Comparisons across the rename boundary must note the workflow and scope change. File-scoped NPU drill-down no longer includes ms-swift until a job-level path is supported.

## Verification

`npm run validate:repos` passes offline. `npm run validate:repos:online` matches ms-swift `ci.yaml`, but fails on unrelated missing workflows in `alibaba/ROLL` and `fla-org/flash-linear-attention`; those require separate investigation.
