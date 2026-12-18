# CI 报告领域术语

用于区分 CI 报告中可观测的执行与编排活动；计时和覆盖契约见 [ADR-043](docs/adr/043-workflow-attempt-trigger-evidence.md)。

## 执行与编排

**编排 Job**：已知 Runtime 短于默认 60 秒的 Job，包含真实零时长。

**执行 Job**：已知 Runtime 至少达到默认 60 秒的 Job。

**执行 Attempt**：至少包含一个执行 Job 的 Workflow attempt。

**编排型 Workflow**：在观测到 Job 的 attempt 中，执行 Attempt 占比不足 50% 的 Workflow。
