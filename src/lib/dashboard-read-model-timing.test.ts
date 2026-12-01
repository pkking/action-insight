import { beforeEach, describe, expect, it, vi } from 'vitest';

vi.mock('server-only', () => ({}));
const { sql } = vi.hoisted(() => ({ sql: vi.fn() }));
vi.mock('./db', () => ({
  query: vi.fn(),
  getDatabaseClient: async () => ({ query: sql, release: vi.fn() }),
}));

import { buildJobCards, buildQueueCards, fetchJobGroupRows, fetchJobPopulationStats, fetchQueueDailyP90, fetchQueueGroupRows, fetchQueuePopulationStats, fetchWorkflowGroupRows } from './dashboard-read-model';

const repos = [{ id: 1, key: 'o/r' }];
const start = '2026-01-01';
const end = '2026-01-07';

beforeEach(() => { sql.mockReset(); });

describe('timing coverage aggregation', () => {
  it('counts workflow evidence once per group attempt and maps independent counts', async () => {
    sql.mockImplementation(async (text: string) => text.includes('WITH tracked AS') ? {
      rows: [{ repo_id: 1, resource_model: 'cpu', machine_hours: '1', unknown_cost_count: '0', attempt_count: '4', success_count: '2', terminal_count: '3', avg_total_duration: '100', total_duration_samples: '2', total_duration_eligible_count: '4', latest_date: start }],
    } : { rows: [] });
    const [group] = await fetchWorkflowGroupRows(repos, start, end);
    expect(group).toMatchObject({ totalDurationSamples: 2, totalDurationEligibleCount: 4 });
    const text = sql.mock.calls.find(([query]) => query.includes('WITH tracked AS'))![0] as string;
    expect(text).toContain('COUNT(total_duration_seconds) AS total_duration_samples');
    expect(text).toContain('COUNT(*) AS total_duration_eligible_count');
    expect(text).toContain('FROM per_group_attempt');
    expect(text).not.toMatch(/LIMIT|OFFSET/);
  });

  it('keeps jobless attempts in the workflow group denominator', async () => {
    sql.mockImplementation(async (text: string) => text.includes('WITH tracked AS') ? {
      rows: [{ repo_id: 1, resource_model: 'unknown', machine_hours: '0', unknown_cost_count: '0', attempt_count: '2', success_count: '1', terminal_count: '2', avg_total_duration: null, total_duration_samples: '1', total_duration_eligible_count: '2', latest_date: start }],
    } : { rows: [] });
    const [group] = await fetchWorkflowGroupRows(repos, start, end);
    expect(group).toMatchObject({ totalDurationSamples: 1, totalDurationEligibleCount: 2 });
    const text = sql.mock.calls.find(([query]) => query.includes('WITH tracked AS'))![0] as string;
    expect(text).toContain('LEFT JOIN workflow_jobs');
    expect(text).not.toMatch(/(?<!LEFT )JOIN workflow_jobs/);
    // The eligible population is every tracked attempt, not only ones with jobs.
    expect(text).toContain('COUNT(*) AS total_duration_eligible_count');
    expect(text).toContain('FROM per_group_attempt');
  });

  it('maps job group coverage counts alongside averages', async () => {
    sql.mockImplementation(async (text: string) => text.includes('FROM workflow_jobs wj') ? {
      rows: [{ repo_id: 1, workflow_file: 'ci.yml', workflow_ref: 'main', job_name: 'test', resource_model: 'cpu', execution_count: '6', avg_total_duration: '100', total_duration_samples: '2', total_duration_eligible_count: '6', machine_hours: '1', unknown_cost_count: '0', success_count: '5', terminal_count: '6', latest_date: start }],
    } : { rows: [] });
    const [group] = await fetchJobGroupRows(repos, start, end);
    expect(group).toMatchObject({ totalDurationSamples: 2, totalDurationEligibleCount: 6, avgJobTotalDuration: 100 });
    const text = sql.mock.calls.map(([q]) => q).find((q) => typeof q === 'string' && q.includes('FROM workflow_jobs wj')) as string;
    expect(text).toContain('AS total_duration_samples');
    expect(text).toContain('COUNT(*) AS total_duration_eligible_count');
  });

  it('maps queue group and daily coverage with unknown P90 kept out of series values', async () => {
    sql.mockImplementation(async (text: string) => text.includes('percentile_disc(0.9)') ? {
      rows: [{ repo_id: 1, workflow_file: 'ci.yml', workflow_ref: 'main', job_name: 'test', resource_model: 'cpu', execution_count: '4', queue_p90: '20', queue_samples: '3', queue_eligible_count: '4', success_count: '4', terminal_count: '4', latest_date: start }],
    } : { rows: [] });
    const [group] = await fetchQueueGroupRows(repos, start, end);
    expect(group).toMatchObject({ queueSamples: 3, queueEligibleCount: 4, queueP90: 20 });

    sql.mockReset();
    sql.mockImplementation(async (text: string) => text.includes('percentile_disc(0.9)') ? {
      rows: [{ date: start, resource_model: 'cpu', p90: null, queue_samples: '0', queue_eligible_count: '2' }],
    } : { rows: [] });
    const [point] = await fetchQueueDailyP90(repos, start, end);
    expect(point).toMatchObject({ date: start, resourceModel: 'cpu', p90: null, queueSamples: 0, queueEligibleCount: 2 });
    const daily = sql.mock.calls.map(([q]) => q).find((q) => typeof q === 'string' && q.includes('percentile_disc(0.9)')) as string;
    expect(daily).toContain('AS queue_samples');
    expect(daily).not.toMatch(/queue_duration_seconds'\) IS NOT NULL/);
  });

  it('maps job and queue population counts independently of timing values', async () => {
    sql.mockResolvedValueOnce({ rows: [{ total_jobs: '8', terminal_count: '7', success_count: '5', successful_total_duration_samples: '2', p50_total_duration: '100', p90_total_duration: '200', unknown_resource_samples: '0' }] });
    sql.mockResolvedValueOnce({ rows: [{ sample_count: '3', eligible_count: '8', p50_queue: '10', p90_queue: '20', max_queue: '20', over_one_hour_count: '0', invalid_timing_samples: '5', distinct_resource_models: '1', unknown_resource_samples: '0' }] });
    const job = await fetchJobPopulationStats(repos, start, end);
    const queue = await fetchQueuePopulationStats(repos, start, end);
    expect(buildJobCards(job, [], false)).toMatchObject({ successfulTotalDurationSamples: 2, successfulTotalDurationEligibleCount: 5 });
    expect(buildQueueCards(queue)).toMatchObject({ queueDurationSamples: 3, queueDurationEligibleCount: 8 });
    expect(sql.mock.calls[0][0]).toMatch(/AS successful_total_duration_samples/);
    expect(sql.mock.calls[1][0]).toContain('COUNT(*) AS eligible_count');
    for (const [text] of sql.mock.calls) expect(text).not.toMatch(/LIMIT|OFFSET/);
  });

  it('returns zero counts for an empty repository population', async () => {
    expect(buildJobCards(await fetchJobPopulationStats([], start, end), [], false)).toMatchObject({ successfulTotalDurationSamples: 0, successfulTotalDurationEligibleCount: 0 });
    expect(buildQueueCards(await fetchQueuePopulationStats([], start, end))).toMatchObject({ queueDurationSamples: 0, queueDurationEligibleCount: 0 });
    expect(sql).not.toHaveBeenCalled();
  });
});
