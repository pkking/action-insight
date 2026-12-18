# ADR-046: Track ms-swift unified CI workflow

## Status

Accepted

## Context

Upstream `modelscope/ms-swift` replaced `citest.yaml` and `citest_npu.yaml` with `ci.yaml`. Its test matrix now separates CUDA, CPU and NPU by accelerator, and a separate compatibility job also runs on GPU. The deleted workflow files cause online inventory validation to fail. The same validation run exposed two more upstream removals: `alibaba/ROLL` deleted `ci-npu-mindspeed.yml` (its `ci-npu-test.yml` / `Tests` is still tracked), and `fla-org/flash-linear-attention` deleted `nvidia-h100.yml`, `nvidia-h100-smoke.yml` and `agent-h100-tests.yml`, leaving only Ascend A2/A5 workflows.

## Decision

Track `ci.yaml` as the single `ci` / `PR` entry in `etl/repos.yaml`, rather than retaining deleted workflow entries. The GPU/NPU split is now a job matrix/accelerator distinction, not a workflow-file distinction.

Drop the deleted `alibaba/ROLL` `ci-npu-mindspeed.yml` entry and the three deleted `fla-org/flash-linear-attention` NVIDIA/H100 entries. Do not substitute renamed or merged replacements without inspecting them: fla's NVIDIA coverage is now absent upstream, so its GPU comparison is no longer available from workflow files.

The NPU matrix leg uses the `linux-aarch64-a2-1` runner label, whereas CUDA and CPU use `gpu`. The former NPU-only workflow had `npu_drilldown: true`, but that flag scopes whole workflow files, not individual matrix legs. Do not apply it to the mixed workflow or set a workflow-wide `static_resources` hint: either would misrepresent other jobs. Job-level NPU drill-down needs a matrix/runner-label path before this workflow can be included safely.

## Consequences

Historical `citest` rows retain their original `workflow_file` and remain history; this change does not rewrite or backfill them. Comparisons across the rename boundary must note the workflow and scope change. ROLL's NPU drill-down count drops from 17 to 16 tracked workflows; historical rows for all removed files stay as history. File-scoped NPU drill-down no longer includes ms-swift until a job-level path is supported.

## Verification

`npm run validate:repos` and `npm run validate:repos:online` both pass: 23 repositories and 66 workflow rules, NPU drill-down 16. This unblocks the online validation job on Dependabot PR #315.

## Update (2026-12-18): upstream removed the NPU leg

The current upstream `ci.yaml` keeps only `accelerator: cuda` in the `test` matrix and states that no Ascend runner is registered, so the NPU leg "sat pending forever" and was dropped. Consequently there is no live ms-swift NPU CI to drill down into; the 68 NPU job rows observed under `ci.yaml` in the local database predate this removal and all lack an assigned runner. Restoring a job-level (runner-label) NPU drill-down selector was evaluated and deferred: it would touch five report scripts for historical rows only. Revisit if upstream re-adds an NPU leg. Historical `citest_npu.yaml` rows remain reportable under the all-jobs rule.
