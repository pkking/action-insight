import path from 'node:path';
import { fileURLToPath } from 'node:url';
import fs from 'node:fs';
import { createOctokit, isGitHubRateLimitError, resolveGitHubTokens } from './github.ts';
import { fetchAdaptiveJobsForRunAttempt, InvalidJobsResponseError } from './github-jobs.ts';
import { normalizeJobs } from './job-normalize.ts';
import { parseReposConfig } from './repos-config.ts';
import { buildWorkflowAttempts, enrichRunWithWorkflowMetadata, type TimingEvidence } from './workflow-attempts.ts';
import type { Run } from '../../src/lib/types.ts';
import { getDatabaseClient } from '../../src/lib/db.ts';

interface Args { repo: string; startDate: string; endDate: string; help: boolean; execute: boolean; max?: number; checkpoint?: string; force: boolean }
interface Attempt {
  run_id: number; run_attempt: number; status: string; conclusion: string | null;
  created_at: string | null; run_started_at: string | null; updated_at: string | null;
  workflow_file: string | null; workflow_ref: string | null; workflow_path: string | null;
  workflow_parse_status: string | null; timing_evidence: unknown; job_count: string | number;
  name: string | null; head_branch: string | null; head_sha: string | null; event: string | null; html_url: string | null; completed_at_stored?: string | null;
}
type Outcome = 'verified' | 'partial' | 'empty_no_start' | 'unsupported_source' | 'conflict';
const TERMINAL = new Set<Outcome>(['verified', 'partial', 'empty_no_start', 'unsupported_source', 'conflict']);
const metrics = ['queue_duration_seconds', 'runtime_seconds', 'total_duration_seconds'] as const;
function validDate(s: string): boolean {
  const d = new Date(`${s}T00:00:00Z`);
  return /^\d{4}-\d{2}-\d{2}$/.test(s) && Number.isFinite(d.getTime()) && d.toISOString().slice(0, 10) === s;
}
export function parseArgs(argv: string[]): Args {
  const args: Args = { repo: '', startDate: '', endDate: '', help: false, execute: false, force: false };
  for (let i = 0; i < argv.length; i++) {
    const arg = argv[i];
    if (arg === '--help' || arg === '-h') { args.help = true; continue; }
    if (arg === '--execute') { args.execute = true; continue; }
    if (arg === '--list-only' || arg === '--dry-run') { args.execute = false; continue; }
    if (arg === '--force') { args.force = true; continue; }
    if (['--repo', '--start-date', '--end-date', '--max', '--checkpoint'].includes(arg)) {
      const value = argv[++i];
      if (!value || value.startsWith('--')) throw new Error(`${arg} requires a value`);
      if (arg === '--repo') args.repo = value;
      if (arg === '--start-date') args.startDate = value;
      if (arg === '--end-date') args.endDate = value;
      if (arg === '--checkpoint') args.checkpoint = value;
      if (arg === '--max') { args.max = Number(value); if (!Number.isSafeInteger(args.max) || args.max <= 0) throw new Error('--max must be a positive integer'); }
      continue;
    }
    throw new Error(`Unknown option: ${arg}`);
  }
  if (args.help) return args;
  if (!/^[^/\s]+\/[^/\s]+$/.test(args.repo)) throw new Error('--repo requires owner/repo');
  if (!validDate(args.startDate) || !validDate(args.endDate) || args.startDate > args.endDate) throw new Error('Invalid date range');
  if (args.execute && (!args.max || !args.checkpoint)) throw new Error('--execute requires --max and --checkpoint');
  return args;
}
function evidence(value: unknown): Record<string, unknown> | null {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return null;
  const e = value as Record<string, unknown>;
  return e.version === 1 ? e : null;
}
export function classifyCoverage(value: unknown): { queue: boolean; runtime: boolean; total: boolean } {
  const e = evidence(value);
  const valid = (key: string) => typeof e?.[key] === 'number' && Number.isFinite(e[key]) && (e[key] as number) >= 0;
  return { queue: valid(metrics[0]), runtime: valid(metrics[1]), total: valid(metrics[2]) };
}
export function isCompleteAttempt(row: Attempt): boolean {
  const e = evidence(row.timing_evidence);
  const c = classifyCoverage(e);
  const sources = new Set(['github_run.completed_at', 'github_run.updated_at_proxy']);
  if (!e || typeof e.completion_source !== 'string' || !sources.has(e.completion_source) || typeof e.completed_at !== 'string' || !e.completed_at || !c.runtime) return false;
  if (row.completed_at_stored != null && e.completed_at !== row.completed_at_stored) return false;
  return Number(row.run_attempt) > 1 || (c.queue && c.total && typeof row.created_at === 'string' && e.trigger_at === row.created_at);
}
export function estimatePages(rows: Attempt[]): number { return rows.reduce((sum, row) => sum + Math.floor(Number(row.job_count) / 100) + 1, 0); }
const scope = `FROM workflow_attempts wa JOIN runs r ON r.id = wa.run_id JOIN repos p ON p.id = r.repo_id
 WHERE p.owner = $1 AND p.repo = $2 AND r.date >= $3 AND r.date < $4 AND wa.tracked = 1 AND wa.status = 'completed'`;

async function withRetry<T>(fn: () => Promise<T>, maxRetries = 3): Promise<T> {
  let lastErr: unknown;
  for (let attempt = 0; attempt <= maxRetries; attempt += 1) {
    try { return await fn(); } catch (err) { lastErr = err;
      const status = typeof err === 'object' && err !== null ? (err as { status?: number }).status : undefined;
      const transient = err instanceof InvalidJobsResponseError || (typeof status === 'number' && status >= 500 && status < 600);
      if (!transient || attempt === maxRetries) throw err;
      await new Promise(resolve => setTimeout(resolve, 2000 * 2 ** attempt));
    }
  }
  throw lastErr;
}

function validEvidence(value: unknown): Record<string, unknown> | null { return evidence(value); }
function mergedEvidence(prior: unknown, fresh: TimingEvidence | undefined, runAttempt: number): TimingEvidence | null {
  const base: Record<string, unknown> = { ...validEvidence(prior) };
  if (fresh) for (const [k, v] of Object.entries(fresh)) if (v !== undefined) base[k] = v;
  if (Number(runAttempt) > 1) delete base.queue_duration_seconds;
  if (Object.keys(base).length <= 1) return null;
  return base as TimingEvidence;
}

/** Refresh workflow attempts' verified timing evidence (ADR-043). Writes only timing_evidence. */
export async function executeBackfill(args: Args): Promise<void> {
  const [owner, repoName] = args.repo.split('/');
  const end = new Date(`${args.endDate}T00:00:00Z`); end.setUTCDate(end.getUTCDate() + 1);
  const params = [owner, repoName, args.startDate, end.toISOString().slice(0, 10)];
  const client = await getDatabaseClient();
  try {
    const { rows: [cap] } = await client.query(`SELECT
      EXISTS (SELECT 1 FROM pg_attribute WHERE attrelid = to_regclass('workflow_attempts') AND attname = 'timing_evidence' AND NOT attisdropped) AS a,
      EXISTS (SELECT 1 FROM pg_attribute WHERE attrelid = to_regclass('workflow_jobs') AND attname = 'timing_evidence' AND NOT attisdropped) AS j`);
    if (!cap?.a || !cap?.j) throw new Error('Both workflow_attempts and workflow_jobs require a timing_evidence column');
    const config = parseReposConfig(fs.readFileSync(path.join(process.cwd(), 'etl/repos.yaml'), 'utf8'));
    const repoConfig = config.repos.find(entry => entry.repo === args.repo) ?? { repo: args.repo, workflows: [] };
    const selected = await client.query(`SELECT wa.run_id, wa.run_attempt, wa.status, wa.conclusion, wa.created_at, wa.run_started_at, wa.updated_at, wa.completed_at AS completed_at_stored,
        wa.workflow_file, wa.workflow_ref, r.workflow_path, r.workflow_parse_status, r.name, r.head_branch, r.head_sha, r.event, r.html_url, wa.timing_evidence,
        (SELECT count(*) FROM workflow_jobs j WHERE j.run_id = wa.run_id AND j.run_attempt = wa.run_attempt) AS job_count
      ${scope} ORDER BY r.date, wa.run_id, wa.run_attempt`, params);
    const all: Attempt[] = selected.rows;
    const done = new Set<string>();
    let header: string | undefined;
    // Read directly and treat ENOENT as a fresh campaign; a prior existsSync
    // check would open a time-of-check/time-of-use window on the file.
    try {
      const lines = fs.readFileSync(args.checkpoint!, 'utf8').split('\n').filter(Boolean);
      header = lines[0];
      for (const line of lines.slice(1)) { try { const e = JSON.parse(line); if (TERMINAL.has(e.outcome)) done.add(`${e.run_id}:${e.run_attempt}`); } catch { /* skip */ } }
    } catch (err) {
      if ((err as NodeJS.ErrnoException).code !== 'ENOENT') throw err;
    }
    const expectedHeader = JSON.stringify({ db: (process.env.PG_DATABASE_URL ?? 'local').replace(/\/\/[^@]*@/, '//***@'), repo: args.repo, startDate: args.startDate, endDate: args.endDate, force: args.force });
    if (header && header !== expectedHeader && !args.force) throw new Error(`Checkpoint ${args.checkpoint} belongs to a different campaign`);
    // 'wx' creates the header exclusively: a concurrent writer either wins the
    // header or fails here instead of both processes appending to one file.
    if (!header) {
      try { fs.writeFileSync(args.checkpoint!, expectedHeader + '\n', { flag: 'wx' }); }
      catch (err) {
        if ((err as NodeJS.ErrnoException).code !== 'EEXIST') throw err;
        const existing = fs.readFileSync(args.checkpoint!, 'utf8').split('\n')[0];
        if (existing !== expectedHeader && !args.force) throw new Error(`Checkpoint ${args.checkpoint} belongs to a different campaign`);
      }
    }
    const pending = all.filter(row => !isCompleteAttempt(row) || args.force).filter(row => args.force || !done.has(`${row.run_id}:${row.run_attempt}`));
    const list = pending.slice(0, args.max);
    console.log(`${args.repo}: ${all.length} in scope, ${all.length - pending.length} protected-complete/recorded, processing ${list.length} of ${pending.length} pending (max ${args.max})`);

    const tokens = resolveGitHubTokens({ env: process.env });
    if (tokens.length === 0) throw new Error('No GitHub token available');
    const octokit = createOctokit(tokens[0]);
    const reserve = Number(process.env.GITHUB_RATE_LIMIT_RESERVE ?? 700);
    let remaining = Infinity; let checkedAt = 0;
    const checkBudget = async (need: number) => {
      if (Date.now() - checkedAt > 60_000) {
        const r = await octokit.request('GET /rate_limit') as { data: { resources?: { core?: { remaining?: number; reset?: number } } } };
        remaining = r.data.resources?.core?.remaining ?? 0; checkedAt = Date.now();
      }
      if (remaining <= reserve + need) throw new Error(`Rate-limit reserve reached (remaining=${remaining}, reserve=${reserve}); stopping`);
    };
    const outcomes: Record<string, number> = {};
    const record = (row: Attempt, outcome: Outcome) => {
      outcomes[outcome] = (outcomes[outcome] ?? 0) + 1;
      fs.appendFileSync(args.checkpoint!, JSON.stringify({ run_id: row.run_id, run_attempt: row.run_attempt, outcome }) + '\n', { flag: 'a', mode: 0o600 });
    };

    for (const row of list) {
      if (isCompleteAttempt(row) && !args.force) { record(row, 'verified'); continue; }
      try {
        await checkBudget(2);
        const { jobs: raw } = await fetchAdaptiveJobsForRunAttempt(octokit, owner, repoName, row.run_id, row.run_attempt, op => withRetry(op));
        const jobs = normalizeJobs({ jobs: raw }, { runId: row.run_id, runAttempt: row.run_attempt });
        const runId = Number(row.run_id);
        if (jobs.some(job => Number((job.githubPayload as { run_id?: unknown })?.run_id) !== runId)) { record(row, 'conflict'); continue; }
        const jobsFetchedAt = new Date().toISOString();
        const c = classifyCoverage(row.timing_evidence);
        const e = validEvidence(row.timing_evidence);
        const needsCompletion = !c.runtime || !(Number(row.run_attempt) > 1 || c.total) || typeof e?.completion_source !== 'string';
        const githubPayload: Record<string, unknown> = { id: Number(row.run_id), run_attempt: Number(row.run_attempt), status: row.status, run_started_at: row.run_started_at };
        let supported = true;
        if (needsCompletion) {
          await checkBudget(1);
          let d: Record<string, unknown>;
          try {
            const detail = await octokit.request('GET /repos/{owner}/{repo}/actions/runs/{run_id}/attempts/{attempt_number}', { owner, repo: repoName, run_id: row.run_id, attempt_number: row.run_attempt }) as { data: Record<string, unknown> };
            d = detail.data;
          } catch (err) {
            // A deleted or inaccessible attempt is a terminal conflict, not a campaign failure.
            const status = (err as { status?: number }).status;
            if (status === 404 || status === 410) { record(row, 'conflict'); continue; }
            throw err;
          }
          if (Number(d.id) !== runId || Number(d.run_attempt) !== Number(row.run_attempt) || d.status !== 'completed') { record(row, 'conflict'); continue; }
          if (Number(row.run_attempt) === 1 && typeof d.created_at === 'string' && d.created_at === row.created_at) githubPayload.created_at = d.created_at;
          if (typeof d.run_started_at === 'string') githubPayload.run_started_at = d.run_started_at;
          if (typeof d.completed_at === 'string' && d.completed_at) githubPayload.completed_at = d.completed_at;
          // ADR-043：同一响应 status=completed 时，updated_at 作为带标记的完成代理。
          else if (typeof d.updated_at === 'string' && d.updated_at) githubPayload.updated_at = d.updated_at;
          else supported = false;
        }
        const run: Run & { jobsFetchedAt?: string } = {
          id: Number(row.run_id), runAttempt: Number(row.run_attempt), name: row.name ?? row.workflow_file ?? '', head_branch: row.head_branch ?? '', head_sha: row.head_sha ?? undefined,
          status: row.status, conclusion: row.conclusion ?? '', event: row.event ?? undefined, created_at: row.created_at ?? '', updated_at: row.updated_at ?? '',
          html_url: row.html_url ?? '', durationInSeconds: 0, pull_requests: [], jobs, jobsFetchedAt, workflowPath: row.workflow_path ?? undefined,
          workflowParseStatus: (row.workflow_parse_status as Run['workflowParseStatus']) ?? undefined, githubPayload: githubPayload as Run['githubPayload'],
        };
        const [assembled] = buildWorkflowAttempts([enrichRunWithWorkflowMetadata(run, config, repoConfig)], config, repoConfig);
        if (!assembled) { record(row, 'conflict'); continue; }
        const merged = mergedEvidence(row.timing_evidence, assembled.timing_evidence, row.run_attempt);
        await client.query('BEGIN');
        try {
          if (merged) {
            const evidenceCompletedAt = (merged as TimingEvidence | null)?.completed_at ?? null;
            const upd = await client.query(`UPDATE workflow_attempts SET timing_evidence = $1::jsonb,
                completed_at = CASE WHEN $5::text IS NOT NULL AND run_started_at IS NOT DISTINCT FROM $6::text THEN $5::text ELSE completed_at END
              WHERE run_id = $2 AND run_attempt = $3 AND timing_evidence IS NOT DISTINCT FROM $4::jsonb`, [JSON.stringify(merged), row.run_id, row.run_attempt, row.timing_evidence == null ? null : JSON.stringify(row.timing_evidence), evidenceCompletedAt, row.run_started_at]);
            if (upd.rowCount !== 1) { await client.query('ROLLBACK'); record(row, 'conflict'); continue; }
          }
          for (const job of assembled.jobs) {
            if (!job.timing_evidence) continue;
            await client.query('UPDATE workflow_jobs SET timing_evidence = $1::jsonb WHERE run_id = $2 AND run_attempt = $3 AND job_id = $4', [JSON.stringify(job.timing_evidence), row.run_id, row.run_attempt, job.job_id]);
          }
          await client.query('COMMIT');
        } catch (err) { await client.query('ROLLBACK').catch(() => {}); throw err; }
        const after = classifyCoverage(merged);
        record(row, !supported ? 'unsupported_source' : jobs.length === 0 && !merged ? 'empty_no_start' : (Number(row.run_attempt) > 1 ? after.runtime : after.queue && after.runtime && after.total) ? 'verified' : 'partial');
      } catch (err) {
        if (isGitHubRateLimitError(err)) { console.error(`Rate limited at run ${row.run_id} attempt ${row.run_attempt}; stopping (resume with the same checkpoint)`); break; }
        // Transient upstream failures leave the attempt pending; the same checkpoint resumes.
        const status = (err as { status?: number }).status;
        if (typeof status === 'number' && status >= 500) { console.error(`Upstream ${status} at run ${row.run_id} attempt ${row.run_attempt}; stopping (resume with the same checkpoint)`); break; }
        throw err;
      }
    }
    console.log(`${args.repo}: outcomes ${JSON.stringify(outcomes)}`);
    const refreshed = await client.query(`SELECT wa.run_id, wa.run_attempt, wa.created_at, wa.timing_evidence ${scope} ORDER BY r.date, wa.run_id, wa.run_attempt`, params);
    await printCoverage(client, args, params, refreshed.rows as Attempt[], 'AFTER');
  } finally { client.release(); }
}

async function printCoverage(client: { query: (text: string, params?: unknown[]) => Promise<{ rows: Record<string, unknown>[] }> }, args: Args, params: string[], rows: Attempt[], phase: string): Promise<void> {
  const conditions = metrics.map(key => `count(*) FILTER (WHERE jsonb_typeof(j.timing_evidence) = 'object' AND j.timing_evidence->'version' = '1'::jsonb AND CASE WHEN jsonb_typeof(j.timing_evidence->'${key}') = 'number' THEN (j.timing_evidence->>'${key}')::numeric >= 0 ELSE false END) AS ${key}`);
  const jobs = await client.query(`SELECT count(*) AS total, ${conditions.join(', ')} FROM workflow_jobs j JOIN workflow_attempts wa ON j.run_id = wa.run_id AND j.run_attempt = wa.run_attempt JOIN runs r ON r.id = wa.run_id JOIN repos p ON p.id = r.repo_id WHERE p.owner = $1 AND p.repo = $2 AND r.date >= $3 AND r.date < $4 AND wa.tracked = 1 AND wa.status = 'completed'`, params);
  const coverage = rows.map(row => classifyCoverage(row.timing_evidence));
  const j = jobs.rows[0];
  console.log(`coverage ${phase} attempts: queue=${coverage.filter(c => c.queue).length}, runtime=${coverage.filter(c => c.runtime).length}, total=${coverage.filter(c => c.total).length}`);
  console.log(`coverage ${phase} jobs (total=${j.total}): queue=${j.queue_duration_seconds}, runtime=${j.runtime_seconds}, total=${j.total_duration_seconds}`);
}

export async function main(argv: string[]): Promise<void> {
  const args = parseArgs(argv);
  if (args.help) { console.log('Usage: backfill-timing-evidence.ts --repo <owner/repo> --start-date YYYY-MM-DD --end-date YYYY-MM-DD [--list-only|--dry-run|--execute] [--max N] [--checkpoint PATH] [--force] [--help]'); return; }
  if (args.execute) return executeBackfill(args);
  const end = new Date(`${args.endDate}T00:00:00Z`); end.setUTCDate(end.getUTCDate() + 1);
  const params = [...args.repo.split('/'), args.startDate, end.toISOString().slice(0, 10)];
  const client = await getDatabaseClient();
  try {
    const result = await client.query(`SELECT wa.run_id, wa.run_attempt, wa.run_started_at, wa.created_at, wa.timing_evidence,
      (SELECT count(*) FROM workflow_jobs j WHERE j.run_id = wa.run_id AND j.run_attempt = wa.run_attempt) AS job_count
      ${scope} ORDER BY r.date, wa.run_id, wa.run_attempt`, params);
    const rows: Attempt[] = result.rows;
    const complete = rows.filter(isCompleteAttempt).length;
    console.log(`${args.repo}: total in scope: ${rows.length}`);
    console.log(`protected-complete: ${complete}; pending: ${rows.length - complete}`);
    await printCoverage(client, args, params, rows, 'BEFORE');
    console.log(`page estimate: ${estimatePages(rows)}`);
    console.log('Note: runs.date is the parent-run date.');
  } finally { client.release(); }
}
if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  main(process.argv.slice(2)).catch(error => { console.error(error); process.exitCode = 1; });
}
