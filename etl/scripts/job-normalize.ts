/**
 * Shared normalization of attempt-scoped GitHub Jobs API responses into the
 * internal Job shape. Used by the collector and by provenance repair tools so
 * both produce byte-identical job records and timing evidence (ADR-043).
 */
import type { Job, Step } from '../../src/lib/types.ts';
import { jobWithAttemptScope, type GitHubRunJobsResponse } from './github-jobs.ts';

function duration(start: unknown, end: unknown): number | undefined {
  if (typeof start !== 'string' || typeof end !== 'string') return undefined;
  const milliseconds = Date.parse(end) - Date.parse(start);
  return Number.isFinite(milliseconds) && milliseconds >= 0 ? milliseconds / 1000 : undefined;
}

/** Extract the NPU model and card count from the repository's runner-label convention. */
export function parseRunnerResourceLabels(labels?: string[]): Pick<Job, 'resource_model' | 'resource_count'> {
  for (const label of labels ?? []) {
    const match = /^linux-aarch64-(.+)-([1-9]\d*)$/.exec(label);
    if (match) return { resource_model: `linux-aarch64-${match[1]}`, resource_count: Number(match[2]) };
  }
  return {};
}

export function normalizeJobs(jobsData: GitHubRunJobsResponse, scope: { runId: number; runAttempt: number }): Job[] {
  return jobsData.jobs.map(j => {
    const queue = duration(j.created_at, j.started_at);
    const runtime = j.status === 'completed' ? duration(j.started_at, j.completed_at) : undefined;
    const total = j.status === 'completed' ? duration(j.created_at, j.completed_at) : undefined;
    // The attempt-specific endpoint supplies scope only when the job's own run ID agrees.
    const githubPayload = jobWithAttemptScope(j, scope.runId, scope.runAttempt);
    const labels = Array.isArray(j.labels) && j.labels.every((label): label is string => typeof label === 'string') ? j.labels : undefined;
    const steps: Step[] | undefined = Array.isArray(j.steps) ? j.steps.flatMap((rawStep, index) => {
      if (!rawStep || typeof rawStep !== 'object') return [];
      const step = rawStep as Record<string, unknown>;
      const started_at = typeof step.started_at === 'string' ? step.started_at : undefined;
      const completed_at = typeof step.completed_at === 'string' ? step.completed_at : undefined;
      return [{ name: typeof step.name === 'string' ? step.name : `Step ${index + 1}`, status: typeof step.status === 'string' ? step.status : 'unknown', conclusion: typeof step.conclusion === 'string' ? step.conclusion : 'unknown', started_at, completed_at, number: typeof step.number === 'number' ? step.number : index + 1, duration_seconds: duration(started_at, completed_at) }];
    }) : undefined;
    return { id: j.id, name: j.name, status: j.status, conclusion: j.conclusion ?? 'unknown', created_at: j.created_at ?? '', started_at: j.started_at ?? '', completed_at: j.completed_at ?? '', html_url: j.html_url, queueDurationInSeconds: queue ?? 0, durationInSeconds: runtime ?? 0, runtimeInSeconds: runtime, totalDurationInSeconds: total, labels, runner_id: typeof j.runner_id === 'number' ? j.runner_id : undefined, runner_name: typeof j.runner_name === 'string' ? j.runner_name : undefined, runner_group_id: typeof j.runner_group_id === 'number' ? j.runner_group_id : undefined, runner_group_name: typeof j.runner_group_name === 'string' ? j.runner_group_name : undefined, ...parseRunnerResourceLabels(labels), githubPayload, steps: steps?.length ? steps : undefined };
  });
}
