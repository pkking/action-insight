import { describe, it, expect, vi } from 'vitest';
const { query, release, getDatabaseClient, resolveGitHubTokens } = vi.hoisted(() => {
  const query = vi.fn(); const release = vi.fn();
  return { query, release, getDatabaseClient: vi.fn(async () => ({ query, release })), resolveGitHubTokens: vi.fn() };
});
vi.mock('../../src/lib/db.ts', () => ({ getDatabaseClient }));
vi.mock('./github', () => ({ resolveGitHubTokens }));
import { parseArgs, isCompleteAttempt, classifyCoverage, estimatePages, main } from './backfill-timing-evidence.ts';
const args = ['--repo', 'a/b', '--start-date', '2024-02-28', '--end-date', '2024-02-29'];
const full = { version: 1, trigger_at: 'start', queue_duration_seconds: 0, runtime_seconds: 1, total_duration_seconds: 2, completed_at: 'end', completion_source: 'github_run.completed_at' };
describe('timing evidence backfill', () => {
  it('classifies attempts and rejects legacy and invalid metrics', () => {
    const row = { run_attempt: 1, created_at: 'start', timing_evidence: full, job_count: 0 };
    expect(isCompleteAttempt(row)).toBe(true);
    expect(isCompleteAttempt({ ...row, created_at: 'other' })).toBe(false);
    expect(isCompleteAttempt({ ...row, run_attempt: 2, timing_evidence: { version: 1, runtime_seconds: 0, completed_at: 'end', completion_source: 'github_run.updated_at_proxy' } })).toBe(true);
    expect(isCompleteAttempt({ ...row, run_attempt: 2, timing_evidence: { version: 1, runtime_seconds: 0, completed_at: 'end', completion_source: 'unrelated' } })).toBe(false);
    expect(isCompleteAttempt({ ...row, timing_evidence: { ...full, version: 0 } })).toBe(false);
    expect(isCompleteAttempt({ ...row, timing_evidence: { ...full, runtime_seconds: NaN } })).toBe(false);
    expect(classifyCoverage({ version: 1, runtime_seconds: -1, queue_duration_seconds: '1' })).toEqual({ queue: false, runtime: false, total: false });
    expect(estimatePages([0, 99, 100].map(job_count => ({ ...row, job_count })))).toBe(4);
  });
  it('validates execution and dates', () => {
    expect(() => parseArgs([...args, '--execute'])).toThrow();
    expect(() => parseArgs([...args, '--execute', '--max', '1'])).toThrow();
    expect(() => parseArgs([...args, '--end-date', '2024-02-30'])).toThrow();
  });
  it('help returns without database or exit', async () => {
    getDatabaseClient.mockClear(); const exit = vi.spyOn(process, 'exit').mockImplementation(() => { throw new Error('exit'); });
    await main(['--help']); expect(getDatabaseClient).not.toHaveBeenCalled(); expect(exit).not.toHaveBeenCalled(); exit.mockRestore();
  });
  it('lists with scoped read-only queries and exclusive end', async () => {
    query.mockReset(); query.mockResolvedValueOnce({ rows: [] }).mockResolvedValueOnce({ rows: [{ total: 0, queue_duration_seconds: 0, runtime_seconds: 0, total_duration_seconds: 0 }] });
    const exit = vi.spyOn(process, 'exit').mockImplementation(() => { throw new Error('exit'); });
    await main([...args, '--list-only']);
    expect(query).toHaveBeenCalledTimes(2);
    for (const [sql, params] of query.mock.calls) {
      expect(params).toEqual(['a', 'b', '2024-02-28', '2024-03-01']);
      expect(sql).toContain('p.owner = $1'); expect(sql).toContain('p.repo = $2'); expect(sql).toContain('wa.tracked = 1'); expect(sql).toContain("wa.status = 'completed'");
    }
    expect(release).toHaveBeenCalled(); expect(resolveGitHubTokens).not.toHaveBeenCalled(); expect(exit).not.toHaveBeenCalled(); exit.mockRestore();
  });
});
