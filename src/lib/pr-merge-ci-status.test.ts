import { describe, expect, it, vi } from 'vitest';

vi.mock('server-only', () => ({}));
const { acquire, sql, release } = vi.hoisted(() => ({ acquire: vi.fn(), sql: vi.fn(), release: vi.fn() }));
vi.mock('./db', () => ({ getDatabaseClient: acquire }));
import { fetchPrJobConcurrencyCounts, fetchPrMergeCiStatus } from './dashboard-read-model';

const fetchStatus = () => fetchPrMergeCiStatus([{ id: 1, key: 'o/r' }], '2026-01-01', '2026-01-07');

describe('merge CI attempt eligibility', () => {
  it('uses guarded attempt start and deterministic ordering', async () => {
    sql.mockResolvedValue({ rows: [] });
    acquire.mockResolvedValue({ query: sql, release });
    await fetchStatus();
    const text = sql.mock.calls.at(-1)![0] as string;
    expect(text).toContain("WHEN wa.run_attempt = 1 AND NULLIF(wa.run_started_at, '') IS NULL");
    expect(text).toMatch(/THEN CASE WHEN wa\.created_at[\s\S]*ELSE CASE WHEN wa\.run_started_at/);
    expect(text).toContain('timing.effective_start_at <= CASE WHEN pm.merged_at');
    expect(text).toContain('paj.effective_start_at DESC, paj.run_id DESC, paj.run_attempt DESC');
  });

  it.skipIf(!process.env.DASHBOARD_TIMING_TEST_DATABASE_URL)('selects eligible attempts in PostgreSQL', async () => {
    const { Client } = await import('pg');
    const client = new Client({ connectionString: process.env.DASHBOARD_TIMING_TEST_DATABASE_URL });
    await client.connect();
    try {
      await client.query(`CREATE TEMP TABLE pr_metrics (id integer, repo_id integer, merged_at text);
        CREATE TEMP TABLE pr_workflow_attempts (pr_metric_id integer, run_id integer, run_attempt integer);
        CREATE TEMP TABLE workflow_attempts (run_id integer, run_attempt integer, conclusion text, created_at text, run_started_at text);
        CREATE TEMP TABLE runs (id integer, repo_id integer, workflow_file text);
        CREATE TEMP TABLE workflow_jobs (run_id integer, run_attempt integer, resource_model text, labels_json text, job_id integer);`);
      acquire.mockResolvedValue({ query: client.query.bind(client), release });
      const add = async (pr: number, run: number, attempt: number, start: string | null, created: string, conclusion: string, label = 'npu') => {
        await client.query('INSERT INTO pr_metrics SELECT $1, 1, $2 WHERE NOT EXISTS (SELECT 1 FROM pr_metrics WHERE id=$1)', [pr, '2026-01-03T00:00:00Z']);
        await client.query('INSERT INTO runs SELECT $1, 1, $2 WHERE NOT EXISTS (SELECT 1 FROM runs WHERE id=$1)', [run, label]);
        await client.query('INSERT INTO pr_workflow_attempts VALUES ($1,$2,$3)', [pr, run, attempt]);
        await client.query('INSERT INTO workflow_attempts VALUES ($1,$2,$3,$4,$5)', [run, attempt, conclusion, created, start]);
        await client.query('INSERT INTO workflow_jobs VALUES ($1,$2,NULL,$3,1)', [run, attempt, label]);
      };
      const early = '2026-01-01T00:00:00Z', pre = '2026-01-02T00:00:00Z', merge = '2026-01-03T00:00:00Z', late = '2026-01-04T00:00:00Z';
      await add(1, 1, 1, pre, early, 'success'); await add(1, 1, 2, late, early, 'failure');
      await add(2, 2, 1, pre, early, 'failure'); await add(2, 2, 2, merge, early, 'success');
      await add(3, 3, 1, null, early, 'success', 'nvidia');
      await add(4, 4, 1, pre, early, 'success'); await add(4, 4, 2, null, early, 'failure');
      await add(5, 5, 2, null, early, 'failure');
      await add(6, 6, 1, pre, early, 'failure'); await add(6, 7, 1, early, pre, 'success');
      await add(7, 8, 1, pre, early, 'failure'); await add(7, 9, 1, pre, early, 'success');
      await add(8, 10, 1, pre, early, 'failure'); await add(8, 10, 2, pre, early, 'success');
      await add(9, 11, 1, 'bad', early, 'failure');
      const result = await fetchStatus();
      for (const id of [1, 2, 4, 7, 8]) expect(result.get(id)?.npuConclusion).toBe('success');
      expect(result.get(3)?.gpuConclusion).toBe('success');
      expect(result.has(5)).toBe(false); expect(result.has(9)).toBe(false);
      expect(result.get(6)?.npuConclusion).toBe('failure');
    } finally { await client.end(); }
  });
});

describe('PR job concurrency over jobs without timestamps', () => {
  it.skipIf(!process.env.DASHBOARD_TIMING_TEST_DATABASE_URL)('treats empty-string job timestamps as unknown instead of failing', async () => {
    const { Client } = await import('pg');
    const client = new Client({ connectionString: process.env.DASHBOARD_TIMING_TEST_DATABASE_URL });
    await client.connect();
    try {
      // Mirrors what the collector stores when GitHub omits a job clock (ADR-043: '' not a fabricated time).
      await client.query(`CREATE TEMP TABLE pr_metrics (id integer, repo_id integer, merged_at text, created_at text);
        CREATE TEMP TABLE pr_workflow_attempts (pr_metric_id integer, run_id integer, run_attempt integer);
        CREATE TEMP TABLE workflow_jobs (run_id integer, run_attempt integer, job_id integer, created_at text, started_at text, completed_at text);
        CREATE TEMP TABLE runs (id integer, repo_id integer);
        INSERT INTO runs VALUES (1, 1);
        INSERT INTO pr_metrics VALUES (1, 1, '2026-01-03T00:00:00Z', '2026-01-01T00:00:00Z');
        INSERT INTO pr_workflow_attempts VALUES (1, 1, 1);
        INSERT INTO workflow_jobs VALUES (1, 1, 1, '', '', ''), (1, 1, 2, '2026-01-02T00:00:00Z', '2026-01-02T00:01:00Z', '2026-01-02T00:10:00Z');`);
      vi.mocked(acquire).mockResolvedValue({ query: client.query.bind(client), release });
      const counts = await fetchPrJobConcurrencyCounts([{ id: 1, key: 'o/r' }], '2026-01-01', '2026-01-07', ['2026-01-02T00:05:00Z', '2026-01-02T00:20:00Z']);
      expect(counts).toEqual([{ pendingJobs: 0, runningJobs: 1 }, { pendingJobs: 0, runningJobs: 0 }]);
    } finally { await client.end(); }
  });
});
