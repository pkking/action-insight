#!/usr/bin/env python3
"""
CI 效率分析报告生成器

从 Action Insight 本地 PostgreSQL 读取 GitHub Actions 数据，生成 CI 效率分析报告（Excel + HTML）。
支持按仓库配置进行多项目对比，全程不调用 GitHub API。

用法:
  # 单仓库（默认 vllm-ascend，最近 30 天）
  python ci_analyze.py

  # 指定仓库
  python ci_analyze.py --repo vllm-project/vllm-ascend

  # 多仓库对比
  python ci_analyze.py --repo vllm-project/vllm-ascend --repo vllm-project/vllm

  # 指定时间范围
  python ci_analyze.py --repo vllm-project/vllm-ascend --from 2026-05-01 --to 2026-05-23

  # 仅列出可用仓库
  python ci_analyze.py --list-repos

  # 自定义 step 分类映射
  python ci_analyze.py --step-names my-step-names.json

  # 只分析指定工作流（名称子串匹配，可多次指定）
  python ci_analyze.py --repo vllm-project/vllm-ascend --workflow "build" --workflow "test"

  # 跳过 Excel 输出（仅打印到终端）
  python ci_analyze.py --no-excel

  # 下钻 HTML（默认生成）：列出 >60min 的 run，点击下钻查看 job 条形图与 step 明细
  python ci_analyze.py
  python ci_analyze.py --drilldown-min 30        # 改阈值
  python ci_analyze.py --no-drilldown            # 跳过下钻 HTML
"""

import argparse
import json
import math
import sys
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

# ─── 配置 ──────────────────────────────────────────────────────────────

SCRIPT_DIR = Path(__file__).parent
SKILL_DIR = SCRIPT_DIR.parent
REPO_ROOT = SKILL_DIR.parents[2]
ENV_FILE = REPO_ROOT / ".env"
DEFAULT_CONFIG = REPO_ROOT / "etl" / "repos.yaml"

DEFAULT_STEP_NAMES = SKILL_DIR / "references" / "step-names.json"
DEFAULT_PG_URL = "postgresql://action_insight:action_insight@localhost:5433/action_insight"
DEFAULT_DAYS = 30

# Also works when this script is loaded directly via importlib in tests.
if str(SKILL_DIR) not in sys.path:
    sys.path.insert(0, str(SKILL_DIR))
from scripts.runner_resource_evidence import resource_evidence


def load_env(path: Path) -> dict:
    env = {}
    if path.exists():
        for line in path.read_text().splitlines():
            line = line.strip()
            if "=" in line and not line.startswith("#"):
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip('"')
    return env


# ─── 本地 PostgreSQL 客户端 ────────────────────────────────────────────

class PostgresClient:
    """只读 PostgreSQL 查询客户端。连接串来自 PG_DATABASE_URL。"""

    def __init__(self, db_url: str):
        try:
            import pg8000.dbapi
        except ImportError:
            print("[ERROR] 缺少 pg8000；请用 `uv run` 执行本脚本")
            sys.exit(1)
        self._pg8000 = pg8000.dbapi
        self.db_url = db_url
        self._conn = None

    @staticmethod
    def _parse_dsn(url: str) -> dict:
        """解析 postgresql://user:pass@host:port/db 连接串为 pg8000 关键字参数。"""
        from urllib.parse import urlparse, unquote
        p = urlparse(url)
        return {
            "user": unquote(p.username) if p.username else None,
            "password": unquote(p.password) if p.password else None,
            "host": p.hostname or "localhost",
            "port": p.port or 5432,
            "database": p.path.lstrip("/") or None,
        }

    def query(self, sql: str, params: tuple | None = None) -> list[dict]:
        try:
            if self._conn is None:
                self._conn = self._pg8000.connect(**self._parse_dsn(self.db_url))
                cur = self._conn.cursor()
                cur.execute("SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY")
                self._conn.commit()
            cur = self._conn.cursor()
            cur.execute(sql, params or ())
            cols = [d[0] for d in cur.description] if cur.description else []
            return [dict(zip(cols, row)) for row in cur.fetchall()]
        except self._pg8000.Error as e:
            print(f"[ERROR] PostgreSQL query failed: {e}")
            snippet = sql[:200] + "..." if len(sql) > 200 else sql
            print(f"  SQL: {snippet}")
            sys.exit(1)

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None


# ─── 数据获取 ──────────────────────────────────────────────────────────

def get_repo_ids(client: PostgresClient) -> dict[str, int]:
    """Return {owner/repo: id} for all non-test repos."""
    rows = client.query(
        "SELECT id, owner, repo FROM repos WHERE owner NOT LIKE 'big-%' AND owner NOT LIKE 'perf-%' AND owner NOT LIKE 'test-%' ORDER BY id"
    )
    return {f"{r['owner']}/{r['repo']}": r["id"] for r in rows}


def _workflow_match_clause(patterns: list[str] | None) -> str:
    """runs.name 精确、不区分大小写匹配的 SQL AND 子句。"""
    if not patterns:
        return ""
    def esc(p: str) -> str:
        return p.replace("'", "''")
    clauses = " OR ".join(f"name ILIKE '{esc(p)}'" for p in patterns)
    return f" AND ({clauses})"


def _workflow_file_clause(files: list[str] | None) -> str:
    """workflow 文件名过滤的 SQL AND 子句。

    runs.workflow_file 在部分 DB 为空（ETL 未回填），workflow_attempts 表也未必覆盖
    所有 run。故同时匹配 workflow_file/workflow_path 列 + workflow_attempts 子查询。
    调用方还应配合 _resolve_workflow_names 动态拿显示名做 name 兜底过滤。
    """
    if not files:
        return ""
    def esc(p: str) -> str:
        return p.replace("'", "''")
    clauses = " OR ".join(
        f"r.workflow_file = '{esc(p)}' OR r.workflow_path LIKE '%/{esc(p)}'"
        f" OR id IN (SELECT run_id FROM workflow_attempts WHERE workflow_file = '{esc(p)}')"
        for p in files
    )
    return f" AND ({clauses})"


def _resolve_workflow_names(client, files: list[str]) -> list[str]:
    """从 DB 查 workflow_file→显示名映射，返回 name 列表供 name LIKE 兜底过滤。

    workflow_attempts JOIN runs 拿 file→name；查不到则返回空（调用方不过滤）。
    """
    if not files:
        return []
    def esc(p: str) -> str:
        return p.replace("'", "''")
    names = set()
    for f in files:
        rows = client.query(
            f"SELECT DISTINCT r.name FROM workflow_attempts wa JOIN runs r ON wa.run_id=r.id "
            f"WHERE wa.workflow_file = '{esc(f)}'"
        )
        for row in rows:
            n = row.get("name")
            if n and "/" not in n:  # 排除 path 脏值（如 .github/workflows/xxx）
                names.add(n)
    return list(names)


def parse_config_entries(path: str, drilldown_only: bool = False) -> dict[str, list[dict]]:
    """读取项目对比配置，保留 workflow 显示名和稳定文件名。

    drilldown_only：ADR-042 起下钻范围直接来自统一 inventory 中带 npu_drilldown
    标志的 workflow，不再维护独立的 config/drilldown-workflows.yaml。"""

    try:
        import yaml
    except ImportError:
        print("[ERROR] 缺少 PyYAML；请用 `uv run` 执行本脚本")
        sys.exit(1)
    data = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    unified = "repos" in data
    repositories = data.get("repos", data.get("repositories", []))
    entries = {}
    for item in repositories:
        if not item.get("repo"):
            continue
        workflows = []
        for workflow in item.get("workflows", []):
            if unified and drilldown_only and not workflow.get("npu_drilldown"):
                continue
            name = workflow.get("report_name") if unified else workflow.get("name")
            if not name:
                continue
            entry = {**workflow, "name": name}
            workflows.append(entry)
        if workflows:
            entries[item["repo"]] = workflows
    return entries


def parse_resource_pools(path: str) -> dict[str, int]:
    import yaml
    data = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    return {str(kind).upper(): int(cards) for kind, cards in data.get("resource_pools", {}).items() if int(cards) > 0}


def parse_config(path: str) -> dict[str, list[str]]:
    """读取项目对比配置，返回 {owner/repo: [workflow display name]}。"""
    return {
        repo: [workflow["name"] for workflow in workflows]
        for repo, workflows in parse_config_entries(path).items()
    }


def workflow_group_key(run: dict, repo: str = "", workflows: list[dict] | None = None) -> tuple:
    """Stable file identity and event cohort; names never imply Nightly."""
    filename = run.get("workflow_file") or Path(run.get("workflow_path") or "").name or ""
    entry = next((w for w in (workflows or []) if filename and w.get("file") == filename), None)
    name = (entry or {}).get("name") or run.get("name") or filename or "未知"
    event = run.get("event") or "未知"
    nightly = bool(entry and entry.get("comparison_name") == "Nightly")
    scope = (f"历史记录（{event}）" if run.get("timing_source") == "parent_fallback" else event) if nightly else "全部触发"
    return repo, filename, name, scope


def cohort_label(scope: str) -> str:
    if scope == "全部触发" or scope.startswith("历史记录"):
        return scope
    return "定时 Nightly" if scope == "schedule" else f"其他触发（{scope}）"


def normalize_configured_workflows(runs: list[dict], workflows: list[dict]) -> None:
    """用稳定 workflow_file 修正动态 run-name，供统计按 workflow 聚合。"""
    names_by_file = {w["file"]: w["name"] for w in workflows if w.get("file")}
    for run in runs:
        configured_name = names_by_file.get(run.get("workflow_file"))
        if configured_name:
            run["run_name"] = run.get("name")
            run["name"] = configured_name


def resolve_workflow_file(workflow_name: str, runs: list[dict], workflows: list[dict]) -> str:
    """配置未写 file 时，从命中 runs 中取最常见的 workflow_file。"""
    configured = next(
        (w.get("file") for w in workflows if w["name"] == workflow_name and w.get("file")),
        None,
    )
    if configured:
        return configured
    counts = defaultdict(int)
    for run in runs:
        if run.get("workflow_file"):
            counts[run["workflow_file"]] += 1
    return max(counts, key=counts.get) if counts else ""


def fetch_runs(client: PostgresClient, repo_ids: list[int], date_from: str, date_to: str, workflow_patterns: list[str] | None = None, workflow_files: list[str] | None = None) -> list[dict]:
    repo_id_list = ",".join(str(x) for x in repo_ids)
    clauses = [
        clause.removeprefix(" AND ")
        for clause in (
            _workflow_match_clause(workflow_patterns),
            _workflow_file_clause(workflow_files),
        ) if clause
    ]
    wf_clause = f" AND ({' OR '.join(clauses)})" if clauses else ""
    # Fix 2.2: 使用独占上界范围查询，允许查询优化器使用索引扫描
    date_to_next = (datetime.strptime(date_to, "%Y-%m-%d") + timedelta(days=1)).strftime("%Y-%m-%d")
    runs = client.query(
        f"SELECT r.id, r.repo_id, r.name, r.head_branch, r.head_sha, r.event, "
        f"CASE WHEN wa.run_id IS NULL THEN r.status ELSE wa.status END AS status, "
        f"CASE WHEN wa.run_id IS NULL THEN r.conclusion ELSE wa.conclusion END AS conclusion, "
        f"r.created_at, r.updated_at, r.html_url, "
        f"wa.run_attempt, wa.run_started_at AS attempt_started_at, wa.completed_at AS attempt_completed_at, "
        f"to_jsonb(wa)->'timing_evidence' AS timing_evidence, "
        f"CASE WHEN wa.run_id IS NULL THEN 'parent_fallback' ELSE 'attempt' END AS timing_source, "
        f"r.date, COALESCE(NULLIF(wa.workflow_file, ''), NULLIF(r.workflow_file, ''), NULLIF(regexp_replace(r.workflow_path, '^.*/', ''), '')) AS workflow_file "
        f"FROM runs r "
        f"LEFT JOIN workflow_attempts wa ON wa.run_id = r.id "
        f"WHERE r.repo_id IN ({repo_id_list}) "
        f"AND r.date >= '{date_from}' AND r.date < '{date_to_next}'"
        f"{wf_clause} "
        f"ORDER BY r.created_at DESC"
    )
    for run in runs:
        evidence = run.pop("timing_evidence", None)
        if isinstance(evidence, str):
            try:
                evidence = json.loads(evidence)
            except (TypeError, ValueError):
                evidence = None
        if not isinstance(evidence, dict) or type(evidence.get("version")) is not int or evidence["version"] != 1:
            evidence = {}
        for field, source in (("queue_duration_seconds", "queue_duration_seconds"),
                              ("attempt_runtime_seconds", "runtime_seconds"),
                              ("duration_seconds", "total_duration_seconds")):
            value = evidence.get(source)
            run[field] = value if type(value) in (int, float) and math.isfinite(value) and value >= 0 else None
    return runs


def _timing_values(value):
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (TypeError, ValueError):
            return {}
    if not isinstance(value, dict) or type(value.get("version")) is not int or value["version"] != 1:
        return {}
    return {key: val for key, val in value.items()
            if key in ("queue_duration_seconds", "runtime_seconds", "total_duration_seconds")
            and type(val) in (int, float) and math.isfinite(val) and val >= 0}


def fetch_jobs(client: PostgresClient, run_ids: list[int]) -> list[dict]:
    if not run_ids:
        return []
    run_ids = list(dict.fromkeys(run_ids))
    all_jobs = []
    # 分批限制单次查询和返回集大小。
    # 缩小批次至 500 run_ids（≈ 2500 jobs），避免静默截断
    for i in range(0, len(run_ids), 500):
        batch = run_ids[i : i + 500]
        id_list = ",".join(str(x) for x in batch)
        jobs = client.query(
            f"SELECT wj.job_id AS id, wj.run_id, wj.run_attempt, wj.name, wj.status, wj.conclusion, "
            f"wj.created_at, wj.started_at, wj.completed_at, wj.html_url, "
            f"wj.queue_duration_seconds, wj.duration_seconds, wj.labels_json, "
            f"wj.resource_model AS card_model, wj.resource_count AS card_count, "
            f"to_jsonb(wj)->'timing_evidence' AS timing_evidence "
            f"FROM workflow_jobs wj WHERE wj.run_id IN ({id_list}) "
            f"UNION ALL "
            f"SELECT j.id, j.run_id, NULL AS run_attempt, j.name, j.status, j.conclusion, "
            f"j.created_at, j.started_at, j.completed_at, j.html_url, "
            f"j.queue_duration_seconds, j.duration_seconds, j.labels_json, "
            f"j.resource_model AS card_model, j.resource_count AS card_count, NULL AS timing_evidence "
            f"FROM jobs j WHERE j.run_id IN ({id_list}) "
            f"AND NOT EXISTS (SELECT 1 FROM workflow_jobs wj WHERE wj.run_id = j.run_id AND wj.job_id = j.id)"
        )
        for job in jobs:
            evidence = _timing_values(job.pop("timing_evidence", None)) if job.get("run_attempt") is not None else {}
            job["historical_clocks"] = {k: job.get(k) for k in ("created_at", "started_at", "completed_at")}
            job["total_duration_seconds"] = evidence.get("total_duration_seconds")
            job["queue_duration_seconds"] = evidence.get("queue_duration_seconds")
            job["duration_seconds"] = evidence.get("runtime_seconds")
            # Clocks are used by timelines and machine-hours. Retain only pairs
            # corroborated by the corresponding evidence, never legacy clocks.
            def matches(start, end, seconds):
                if seconds is None or not start or not end:
                    return False
                try:
                    a = datetime.fromisoformat(str(start).replace("Z", "+00:00"))
                    b = datetime.fromisoformat(str(end).replace("Z", "+00:00"))
                    return abs((b - a).total_seconds() - seconds) < 0.001
                except (ValueError, TypeError, OverflowError):
                    return False
            queue_ok = matches(job.get("created_at"), job.get("started_at"), job["queue_duration_seconds"])
            runtime_ok = matches(job.get("started_at"), job.get("completed_at"), job["duration_seconds"])
            if job.get("created_at") and job.get("started_at") and not queue_ok:
                job["queue_duration_seconds"] = None
            if job.get("started_at") and job.get("completed_at") and not runtime_ok:
                job["duration_seconds"] = None
            if not matches(job.get("created_at"), job.get("completed_at"), job["total_duration_seconds"]):
                job["total_duration_seconds"] = None
            if not queue_ok:
                job["created_at"] = None
            if not runtime_ok:
                job["completed_at"] = None
            if not queue_ok and not runtime_ok:
                job["started_at"] = None
            try:
                job["labels"] = json.loads(job.get("labels_json") or "[]")
            except (TypeError, json.JSONDecodeError):
                job["labels"] = []
        all_jobs.extend(jobs)
    return all_jobs


def fetch_recent_resource_jobs(client: PostgresClient, repo_id: int, entries: list[dict]) -> dict[str, list[dict]]:
    """Use the latest stored runner labels when the reporting window has no jobs."""
    hints = {}
    for entry in entries:
        name = entry["name"]
        field, value = ("workflow_file", entry["file"]) if entry.get("file") else ("name", name)
        escaped = str(value).replace("'", "''")
        rows = client.query(
            f"SELECT j.id, j.run_id, j.name, j.labels_json, j.resource_model AS card_model, j.resource_count AS card_count "
            f"FROM jobs j JOIN runs r ON r.id=j.run_id WHERE r.repo_id={repo_id} AND r.{field}='{escaped}' "
            f"AND (j.labels_json IS NOT NULL OR j.resource_model IS NOT NULL) ORDER BY r.created_at DESC LIMIT 100"
        )
        for job in rows:
            try:
                job["labels"] = json.loads(job.get("labels_json") or "[]")
            except (TypeError, json.JSONDecodeError):
                job["labels"] = []
        hints[name] = rows
    return hints


def fetch_steps(client: PostgresClient, job_ids: list[int]) -> list[dict]:
    """Fetch attempt-scoped steps, with legacy rows only as a migration fallback."""
    if not job_ids:
        return []
    job_ids = list(dict.fromkeys(job_ids))
    all_steps = []
    # 每批 500 个 job_id，避免响应过大被截断
    batch_size = 500
    total = len(job_ids)
    for i in range(0, total, batch_size):
        batch = job_ids[i : i + batch_size]
        id_list = ",".join(str(x) for x in batch)
        steps = client.query(
            f"SELECT ws.run_id, ws.run_attempt, ws.job_id, ws.step_number AS number, ws.name, ws.status, ws.conclusion, "
            f"ws.started_at, ws.completed_at, ws.duration_seconds "
            f"FROM workflow_steps ws WHERE ws.job_id IN ({id_list}) "
            f"UNION ALL "
            f"SELECT j.run_id, NULL AS run_attempt, s.job_id, s.number, s.name, s.status, s.conclusion, "
            f"s.started_at, s.completed_at, s.duration_seconds "
            f"FROM steps s JOIN jobs j ON j.id=s.job_id WHERE s.job_id IN ({id_list}) "
            f"AND NOT EXISTS (SELECT 1 FROM workflow_steps ws WHERE ws.run_id=j.run_id AND ws.job_id=s.job_id AND ws.step_number=s.number)"
        )
        all_steps.extend(steps)
        if (i // batch_size + 1) % 20 == 0 or i + batch_size >= total:
            print(f"    Steps 进度: {min(i + batch_size, total)}/{total} jobs ({len(all_steps)} steps fetched)")
    return all_steps


def fetch_pr_metrics(client: PostgresClient, repo_ids: list[int], date_from: str, date_to: str) -> list[dict]:
    repo_id_list = ",".join(str(x) for x in repo_ids)
    # Fix 2.2: 使用独占上界范围查询，允许查询优化器使用索引扫描
    date_to_next = (datetime.strptime(date_to, "%Y-%m-%d") + timedelta(days=1)).strftime("%Y-%m-%d")
    return client.query(
        f"SELECT id, repo_id, pr_number, title, branch, author, state, "
        f"html_url, created_at, ci_started_at, ci_completed_at, "
        f"merged_at, time_to_ci_start_seconds, ci_duration_seconds, "
        f"time_to_merge_seconds, merge_lead_time_seconds, "
        f"workflow_count, successful_workflow_count, conclusion "
        f"FROM pr_metrics "
        f"WHERE repo_id IN ({repo_id_list}) "
        f"AND created_at >= '{date_from}' AND created_at < '{date_to_next}' "
        f"ORDER BY created_at DESC"
    )


def fetch_pr_workflows(client: PostgresClient, pr_metric_ids: list[int], run_id_filter: set[int] | None = None) -> list[dict]:
    """Fetch PR-workflow links, attempt-scoped first (ADR-008/011).

    pr_workflow_attempts 是 attempt 级主来源，rerun 行保留；run 级 pr_workflows 仅在
    无 attempt 链接时回退，避免同一 (pr, run) 重复计数。
    run_id_filter: 若指定，则在 SQL 层过滤 run_id，避免 Python 端冗余过滤大量数据（Fix 2.3）。
    """
    if not pr_metric_ids:
        return []
    all_links = []
    # Fix 2.1: 缩小批次至 1000，减少单次结果集超限风险
    for i in range(0, len(pr_metric_ids), 1000):
        batch = pr_metric_ids[i : i + 1000]
        id_list = ",".join(str(x) for x in batch)
        # Fix 2.3: 将 run_id 过滤下推到 SQL 层
        run_filter = ""
        if run_id_filter:
            run_ids_sql = ",".join(str(x) for x in run_id_filter)
            run_filter = f" AND run_id IN ({run_ids_sql})"
        links = client.query(
            f"SELECT pr_metric_id, run_id, run_attempt "
            f"FROM pr_workflow_attempts WHERE pr_metric_id IN ({id_list}){run_filter} "
            f"UNION ALL "
            f"SELECT pr_metric_id, run_id, NULL AS run_attempt "
            f"FROM pr_workflows WHERE pr_metric_id IN ({id_list}){run_filter} "
            f"AND NOT EXISTS (SELECT 1 FROM pr_workflow_attempts pa "
            f"WHERE pa.pr_metric_id = pr_workflows.pr_metric_id AND pa.run_id = pr_workflows.run_id)"
        )
        all_links.extend(links)
    return all_links


# ─── 统计工具 ──────────────────────────────────────────────────────────

def percentile(values: list[float], p: float) -> float | None:
    """Percentile, p in 0-1 range (0.5=P50, 0.9=P90). 统一 0-1 制（ADR-005）。"""
    clean = sorted(v for v in values if v is not None)
    if not clean:
        return None
    if len(clean) == 1:
        return round(clean[0], 3)
    k = (len(clean) - 1) * p
    f, c = math.floor(k), math.ceil(k)
    if f == c:
        return round(clean[f], 3)
    return round(clean[f] * (c - k) + clean[c] * (k - f), 3)


def sec_to_min(s) -> float | None:
    """Convert seconds to minutes, handling string values from DB."""
    if s is None:
        return None
    try:
        return round(float(s) / 60.0, 3)
    except (ValueError, TypeError):
        return None


def safe_div(a: float, b: float) -> float:
    return round(float(a) / float(b), 3) if b else 0.0


def _resource_type_and_cards(job: dict) -> tuple[str, float] | None:
    evidence = resource_evidence({
        "labels_json": json.dumps(job.get("labels") or []),
        "resource_model": job.get("card_model"),
        "resource_count": job.get("card_count"),
        "repo": job.get("repo"), "workflow": job.get("workflow"),
    })
    if evidence[0] in ("npu", "conflict"):
        if evidence[0] != "npu" or evidence[2] is None:
            return None
        model = evidence[1].removeprefix("linux-aarch64-").upper()
        kind = "A2" if "A2" in model else "A3" if "A3" in model else model
        return kind, evidence[2]
    model, count = job.get("card_model"), job.get("card_count")
    if not isinstance(model, str) or not isinstance(count, int) or count <= 0:
        for label in job.get("labels") or []:
            match = _re.match(r"^linux-aarch64-(.+)-(\d+)$", label) if isinstance(label, str) else None
            if match:
                model, count = f"linux-aarch64-{match.group(1)}", int(match.group(2))
                break
    if not isinstance(model, str) or not isinstance(count, int) or count <= 0:
        return None
    kind = model.removeprefix("linux-aarch64-").upper()
    kind = "A2" if "A2" in kind else "A3" if "A3" in kind else kind
    return kind, count / 2 if kind == "A3" else count


def _card_hours(job: dict) -> float | None:
    """NPU card-hours, converting A3's two dies per physical card."""
    resource = _resource_type_and_cards(job)
    if not resource:
        return None
    _, cards = resource
    started, completed = job.get("started_at"), job.get("completed_at")
    if not started or not completed:
        return None
    try:
        start = datetime.fromisoformat(str(started).replace("Z", "+00:00"))
        end = datetime.fromisoformat(str(completed).replace("Z", "+00:00"))
        seconds = (end - start).total_seconds()
        return round(seconds / 3600 * cards, 6) if seconds >= 0 else None
    except (ValueError, TypeError):
        return None


def _elapsed_job_hours(job: dict) -> float | None:
    started, completed = job.get("started_at"), job.get("completed_at")
    if not started or not completed:
        return None
    try:
        start = datetime.fromisoformat(str(started).replace("Z", "+00:00"))
        end = datetime.fromisoformat(str(completed).replace("Z", "+00:00"))
        seconds = (end - start).total_seconds()
        return seconds / 3600 if seconds >= 0 else None
    except (ValueError, TypeError):
        return None


def _machine_hour_resource(job: dict) -> tuple[str, int, str] | None:
    """Return known resource quantities with an explicit unit, never a guessed runner."""
    for label in job.get("labels") or []:
        match = _re.search(r"(?:^|-)cpu-(\d+)(?:-|$)", label, _re.IGNORECASE) if isinstance(label, str) else None
        if match:
            cores = int(match.group(1))
            return ("CPU", cores, "CPU核时") if cores > 0 else None
    # Reject explicit corrupt quantities instead of turning zero/boolean data
    # into measurable accelerator work through a fallback label.
    count = job.get("card_count")
    if count is not None and (type(count) is not int or count <= 0):
        return None
    resource = _resource_type_and_cards(job)
    if not resource:
        return None
    kind, cards = resource
    if not kind.strip() or "CPU" in kind or kind in {"UNKNOWN", "UNSPECIFIED"} or cards <= 0:
        return None
    return kind, cards, "加速卡机时"


def build_machine_hours_rows(repos_data: dict[str, dict]) -> list[dict]:
    """Separate accelerator machine-hours from CPU core-hours and coverage gaps.

    Parent rows are per-unit subtotals; children must not be summed again.
    Only completed jobs contribute. Unknown cost is not zero or one runner-hour.
    """
    rows = []
    for repo, data in sorted(repos_data.items()):
        totals = {"加速卡机时": 0.0, "CPU核时": 0.0}
        unknown = invalid = nonterminal = 0
        resources: dict[tuple[str, str], float] = defaultdict(float)
        for job in data.get("jobs", []):
            if job.get("status") != "completed":
                nonterminal += 1
                continue
            elapsed = _elapsed_job_hours(job)
            if elapsed is None:
                invalid += 1
                unknown += 1
                continue
            resource = _machine_hour_resource(job)
            if resource is None:
                unknown += 1
                continue
            kind, quantity, unit = resource
            hours = elapsed * quantity
            totals[unit] += hours
            resources[(kind, unit)] += hours
        rows.append({"仓库": repo, "资源类型": "小计（已知资源）",
                     **{unit: round(hours, 3) for unit, hours in totals.items()},
                     "未知成本样本": unknown, "无效时间样本": invalid, "非终态样本": nonterminal})
        for (kind, unit), hours in sorted(resources.items()):
            rows.append({"仓库": repo, "资源类型": kind,
                         "加速卡机时": round(hours, 3) if unit == "加速卡机时" else None,
                         "CPU核时": round(hours, 3) if unit == "CPU核时" else None,
                         "未知成本样本": None, "无效时间样本": None, "非终态样本": None})
    return rows


def _is_cpu_job(job: dict) -> bool:
    """A job whose runner labels indicate a CPU-only machine (no accelerator)."""
    labels = job.get("labels") or []
    return any(isinstance(l, str) and "cpu" in l.lower() for l in labels)


def _cpu_hours(job: dict) -> float | None:
    """CPU wall-clock hours for CPU-only jobs; NPU jobs return None."""
    if not _is_cpu_job(job):
        return None
    started, completed = job.get("started_at"), job.get("completed_at")
    if not started or not completed:
        return None
    try:
        start = datetime.fromisoformat(str(started).replace("Z", "+00:00"))
        end = datetime.fromisoformat(str(completed).replace("Z", "+00:00"))
        seconds = (end - start).total_seconds()
        return round(seconds / 3600, 6) if seconds >= 0 else None
    except (ValueError, TypeError):
        return None


def _model_summary(jobs: list[dict]) -> dict[str, float]:
    """Total physical cards per model without changing the raw job rows."""
    out: dict[str, float] = {}
    for j in jobs:
        model = j.get("card_model")
        resource = _resource_type_and_cards(j)
        if isinstance(model, str) and resource:
            out[model] = out.get(model, 0) + resource[1]
    return out


def workflow_resource_summary(jobs: list[dict], static_resources: dict[str, int] | None = None) -> str:
    """Static workflow requirements win; otherwise infer the maximum from job labels."""
    if static_resources:
        return "；".join(
            f"{kind} × {count}{'核' if kind == 'x86 CPU' else '卡'}"
            for kind, count in sorted(static_resources.items())
            if isinstance(count, int) and count > 0
        ) or "未识别"

    resources_by_run: dict[object, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    for job in jobs:
        run_resources = resources_by_run[(job.get("run_id"), job.get("run_attempt"))]
        resource = _resource_type_and_cards(job)
        if resource:
            kind, cards = resource
            run_resources[kind] += cards
        for label in job.get("labels") or []:
            if not isinstance(label, str):
                continue
            match = _re.match(r"^linux-amd64(?:-.+)?-cpu-(\d+)(?:-|$)", label)
            if match:
                run_resources["x86 CPU"] += int(match.group(1))
                break
    maximums: dict[str, int] = defaultdict(int)
    for resources in resources_by_run.values():
        for kind, count in resources.items():
            maximums[kind] = max(maximums[kind], count)
    return "；".join(
        f"{kind} × {count:g}{'核' if kind == 'x86 CPU' else '卡'}"
        for kind, count in sorted(maximums.items())
    ) or "未识别"


def _timing_causes(rjobs: list[dict]) -> list[dict]:
    """Forensic timing causes computed from already-collected run/job/step data.

    Ported from github-workflow-forensics; 0 additional API calls."""
    def _sec(a, b):
        if not a or not b: return None
        try:
            da = datetime.fromisoformat(str(a).replace("Z", "+00:00"))
            db = datetime.fromisoformat(str(b).replace("Z", "+00:00"))
            return (db - da).total_seconds() if db >= da else None
        except (ValueError, TypeError):
            return None

    findings = []
    # build job timing from the JSON payload jobs (with nested steps)
    jnorm = []
    for j in rjobs:
        jc = j.get("created")
        js = j.get("started")
        je = j.get("completed")
        queue = _sec(jc, js)
        execution = _sec(js, je)
        step_durs = [s.get("dur") for s in j.get("steps", []) if s.get("dur") is not None]
        covered = sum(s * 60 for s in step_durs)  # steps store dur in minutes
        overhead = max(0, (execution or 0) - covered) if execution else None
        jnorm.append({"name": j.get("name", ""), "queue": queue, "execution": execution,
                      "overhead": overhead, "steps": j.get("steps", [])})
    # wall clock from run
    ends = [j.get("completed") for j in rjobs if j.get("completed")]
    wall = sum((e2 - e1).total_seconds() for e1, e2 in [])  # placeholder
    # compute wall from min(created) to max(completed)
    starts = [j.get("created") for j in rjobs if j.get("created")]
    if starts and ends:
        try:
            t0 = min(datetime.fromisoformat(s.replace("Z", "+00:00")) for s in starts)
            t1 = max(datetime.fromisoformat(e.replace("Z", "+00:00")) for e in ends)
            wall = (t1 - t0).total_seconds()
        except (ValueError, TypeError):
            wall = None
    # longest queue
    lq = max(jnorm, key=lambda x: x["queue"] or -1, default=None)
    if lq and lq["queue"]:
        findings.append({"kind": "Job startup wait", "subject": lq["name"], "dur": lq["queue"], "wall": wall, "evidence": "job created_at -> started_at (not pure scheduling queue)", "strength": "direct"})
    # longest execution
    le = max(jnorm, key=lambda x: x["execution"] or -1, default=None)
    if le and le["execution"]:
        findings.append({"kind": "Job execution", "subject": le["name"], "dur": le["execution"], "wall": wall, "evidence": "started_at -> completed_at", "strength": "direct"})
    # longest step
    all_steps = [(j, s) for j in jnorm for s in j["steps"] if s.get("dur") is not None]
    if all_steps:
        lj, ls = max(all_steps, key=lambda p: (p[1]["dur"] or 0) * 60)
        if ls["dur"]:
            findings.append({"kind": "Step execution", "subject": f"{lj['name']} / {ls['name']}", "dur": ls["dur"] * 60, "wall": wall, "evidence": "step timestamps", "strength": "direct"})
    # parallel tail
    completed_ends = sorted([e for e in ends if e], reverse=True)
    if len(completed_ends) > 1:
        try:
            t1 = datetime.fromisoformat(completed_ends[0].replace("Z", "+00:00"))
            t2 = datetime.fromisoformat(completed_ends[1].replace("Z", "+00:00"))
            tail_gap = (t1 - t2).total_seconds()
            if tail_gap >= 1:
                # find the job that finished last
                tail_job = next((j for j in rjobs if j.get("completed") == completed_ends[0]), {})
                findings.append({"kind": "Parallel tail", "subject": tail_job.get("name", ""), "dur": tail_gap, "wall": wall, "evidence": "gap between final and penultimate Job completion", "strength": "proxy"})
        except (ValueError, TypeError):
            pass
    # uninstrumented job time
    if jnorm:
        oh_job = max(jnorm, key=lambda x: x["overhead"] or -1)
        if oh_job["overhead"] and oh_job["overhead"] >= 1:
            findings.append({"kind": "Uninstrumented Job time", "subject": oh_job["name"], "dur": oh_job["overhead"], "wall": wall, "evidence": "Job execution minus summed Step durations", "strength": "proxy"})
    findings.sort(key=lambda f: -(f["dur"] or 0))
    return findings


def _calc_queue_min(job: dict, _run: dict | None = None) -> float | None:
    """Job 排队时间 = job.started_at - job.created_at。

    从 workflow run 创建时刻计算会把 `needs` 上游任务的执行时间误报为 runner 排队。
    """
    started = job.get("started_at")
    created = job.get("created_at")
    if not started or not created:
        return None
    try:
        s = datetime.fromisoformat(str(started).replace("Z", "+00:00"))
        c = datetime.fromisoformat(str(created).replace("Z", "+00:00"))
        seconds = (s - c).total_seconds()
        return round(seconds / 60.0, 3) if seconds >= 0 else None
    except (ValueError, TypeError):
        return None


# ─── 分析逻辑 ──────────────────────────────────────────────────────────

import re as _re

# step 分类正则兜底（ADR-005）：step-names.json 漏映射时用正则，避免"其他"失真
_STEP_RE_BUILD = _re.compile(r"install|checkout|cache|setup|compile|build|rebase|restore|get\s+(csrc|arch)|csrc", _re.I)
_STEP_RE_TEST = _re.compile(r"run\s+.*test|pre-commit|mypy|linkcheck|flake8|ruff|e2e", _re.I)
_STEP_RE_EXCLUDE = _re.compile(r"post\s|stop\s+(container|runner)|complete\s+job|clean\s+up", _re.I)


def classify_step(name: str, step_map: dict[str, str] | None = None) -> str:
    """优先查静态映射；未命中则正则兜底。统一两脚本的 step 分类（ADR-005）。"""
    if step_map:
        t = step_map.get(name)
        if t:
            return t
    if _STEP_RE_EXCLUDE.search(name):
        return "排除"
    if _STEP_RE_TEST.search(name):
        return "执行测试"
    if _STEP_RE_BUILD.search(name):
        return "构建"
    return "CI启动"


def _sp(prefix: str | None, name: str) -> str:
    """Sheet name with optional repo prefix, sanitized for Excel."""
    # Excel sheet names cannot contain: \ / * ? : [ ]
    safe_prefix = prefix.replace("/", "_").replace("\\", "").replace("*", "") if prefix else None
    if safe_prefix:
        combined = f"{safe_prefix} - {name}"
        return combined[:31]  # Excel sheet name limit
    return name[:31]


def _infer_resource_type(job_name: str) -> str:
    n = job_name.lower()
    if "310p" in n or "singlecard" in n or "single-card" in n or "single_node" in n:
        return "单卡 (310P)"
    if "multicard" in n or "multi-card" in n or "multi_node" in n:
        if "multicard-2" in n or "multi-card-2" in n or "2card" in n:
            return "2卡"
        if "4" in n:
            return "4卡"
        return "多卡"
    if "nvidia" in n or "cuda" in n or "gpu" in n:
        return "NVIDIA GPU"
    if "e2e" in n:
        return "E2E"
    if "unittest" in n or "unit_test" in n or "ut_" in n:
        return "单元测试"
    if "lint" in n or "flake8" in n or "ruff" in n or "mypy" in n:
        return "代码检查"
    return "其他"


# Evidence-backed Job runtimes below this threshold are orchestration.
EXECUTION_JOB_MIN_SECONDS = 60


def is_execution_job(job):
    duration = job.get("duration_seconds")  # populated only from validated v1 evidence
    return isinstance(duration, (int, float)) and not isinstance(duration, bool) and duration >= EXECUTION_JOB_MIN_SECONDS


def classify_execution(runs, jobs):
    """Classify observed attempts without removing unknowns from denominators."""
    keys = {(r["id"], r.get("run_attempt")) for r in runs}
    execution_jobs = [j for j in jobs if (j["run_id"], j.get("run_attempt")) in keys and is_execution_job(j)]
    job_keys = {(j["run_id"], j.get("run_attempt")) for j in jobs} & keys
    execution_keys = {(j["run_id"], j.get("run_attempt")) for j in execution_jobs}
    execution_runs = [r for r in runs if (r["id"], r.get("run_attempt")) in execution_keys]
    return execution_jobs, execution_runs, job_keys


def is_orchestration_workflow(execution_runs, job_keys):
    """编排型：有 Job 的 attempt 中，执行 Attempt（含 ≥1 个执行 Job）占比 < 50%。

    分母只含观测到 Job 的 attempt；无 Job 的 attempt（被路径过滤跳过、取消）不属于编排判定，
    否则正常项目会因大量空运行被误标。无 Job attempt 时返回 None。
    """
    if not job_keys:
        return None
    return len(execution_runs) * 2 < len(job_keys)


def analyze_workflow_stats(runs, jobs, success_only=False, min_duration=0, repo="", workflows=None):
    # ADR-048: attempt duration is the primary metric; each attempt is independent.
    run_map = {(r["id"], r.get("run_attempt")): r for r in runs}
    wf_groups = defaultdict(lambda: {
        "durations": [], "total": 0, "below_threshold": 0, "unknown": 0,
        "queues": [], "events": defaultdict(int), "created_ats": {}
    })

    selected_runs = [r for r in runs if not success_only or r.get("conclusion") == "success"]
    _, execution_runs, job_keys = classify_execution(selected_runs, jobs)
    execution_keys = {(r["id"], r.get("run_attempt")) for r in execution_runs}

    # 1. Run-level: duration、event、created_at
    for run in runs:
        # success_only: 只统计 success run 的耗时（ADR-005）
        if success_only and run.get("conclusion") != "success":
            continue
        wf = workflow_group_key(run, repo, workflows)
        group = wf_groups[wf]
        group.setdefault("conclusions", defaultdict(int))[run.get("conclusion") or "unknown"] += 1
        group["total"] += 1
        group["execution"] = group.get("execution", 0) + ((run["id"], run.get("run_attempt")) in execution_keys)
        group["with_jobs"] = group.get("with_jobs", 0) + ((run["id"], run.get("run_attempt")) in job_keys)
        runtime = sec_to_min(run.get("attempt_runtime_seconds"))
        if runtime is None:
            group["unknown"] += 1
        elif min_duration > 0 and runtime < min_duration:
            group["below_threshold"] += 1
        else:
            group["durations"].append(runtime)
        wf_groups[wf]["events"][run.get("event") or "unknown"] += 1
        if run.get("created_at"):
            wf_groups[wf]["created_ats"][run["id"]] = run["created_at"]

    # 2. Job-level: queue duration only
    for j in jobs:
        run = run_map.get((j["run_id"], j.get("run_attempt")))
        if not run or (success_only and run.get("conclusion") != "success"):
            continue
        group = wf_groups[workflow_group_key(run, repo, workflows)]
        group["eligible_queues"] = group.get("eligible_queues", 0) + 1
        q_dur = _calc_queue_min(j, run)
        if q_dur is not None:
            group["queues"].append(q_dur)

    for entry in workflows or []:
        if entry.get("comparison_name") == "Nightly" and entry.get("file"):
            wf_groups[workflow_group_key({"workflow_file": entry["file"], "event": "schedule"}, repo, workflows)]
    rows = []
    for wf, data in sorted(wf_groups.items(), key=lambda x: -len(x[1]["durations"])):
        durs = data["durations"]
        queues = data["queues"]

        # Fix 4.2: 调度周期 = 相邻 run 时间间隔的平均值，而非 duration 极差
        schedule_cycle = None
        created_ats = data["created_ats"]
        if len(created_ats) >= 2:
            try:
                sorted_times = sorted(
                    datetime.fromisoformat(t.replace("Z", "+00:00"))
                    for t in created_ats.values() if t
                )
                intervals = [
                    (sorted_times[i + 1] - sorted_times[i]).total_seconds() / 60
                    for i in range(len(sorted_times) - 1)
                ]
                schedule_cycle = round(sum(intervals) / len(intervals), 3) if intervals else None
            except (ValueError, TypeError):
                schedule_cycle = None

        rows.append({
            "工作流": wf[2], "工作流文件": wf[1], "统计范围": cohort_label(wf[3]),
            "触发类型": "；".join(f"{k}: {v}" for k, v in sorted(data["events"].items())) if wf[3] == "全部触发" else (wf[3][5:-1] if wf[3].startswith("历史记录（") else wf[3]),
            "结论分布": "；".join(f"{k}: {v}" for k, v in sorted(data.get("conclusions", {}).items())),
            "运行次数": data["total"],
            "编排型Workflow(是/否)": (None if not data.get("with_jobs") else
                                    "是" if data.get("execution", 0) * 2 < data["with_jobs"] else "否"),
            "执行Attempt覆盖": f"{data.get('execution', 0)}/{data['total']}",
            "Attempt耗时覆盖": f"{len(durs)}/{data['total']}",
            "Attempt耗时未达门槛": data["below_threshold"],
            "Attempt耗时未知": data["unknown"],
            "平均Attempt耗时(分钟)": safe_div(sum(durs), len(durs)) if durs else None,
            "P50 Attempt耗时(分钟)": percentile(durs, 0.5),
            "P90 Attempt耗时(分钟)": percentile(durs, 0.9),
            "平均排队(分钟)": safe_div(sum(queues), len(queues)) if queues else None,
            "排队覆盖": f"{len(queues)}/{data.get('eligible_queues', 0)}",
            "P50 排队(分钟)": percentile(queues, 0.5),
            "P90 排队(分钟)": percentile(queues, 0.9),
            "调度周期(分钟)": schedule_cycle,
        })
    return rows


def analyze_job_stats(runs, jobs, success_only=False, min_duration=0, repo="", workflows=None):
    run_map = {(r["id"], r.get("run_attempt")): r for r in runs}
    groups = defaultdict(lambda: {"durations": [], "queues": [], "total": 0})

    for j in jobs:
        # success_only: 只统计 success job 的耗时（ADR-005）
        if success_only and j.get("conclusion") != "success":
            continue
        run = run_map.get((j["run_id"], j.get("run_attempt")))
        if not run:
            continue
        res_type = _infer_resource_type(j["name"])
        key = (workflow_group_key(run, repo, workflows), j["name"], res_type)
        groups[key]["total"] += 1
        d = sec_to_min(j.get("duration_seconds"))
        # min_duration: 排除耗时过短的样本，避免 0min job 污染统计
        if d is not None and d >= min_duration:
            groups[key]["durations"].append(d)
        q = _calc_queue_min(j, run)
        if q is not None:
            groups[key]["queues"].append(q)

    rows = []
    for (wf, job_name, res), data in sorted(groups.items(), key=lambda x: -len(x[1]["durations"])):
        durs = data["durations"]
        queues = data["queues"]
        rows.append({
            "工作流/任务": f"{wf[2]} / {job_name}",
            "工作流文件": wf[1], "统计范围": cohort_label(wf[3]), "触发类型": wf[3],
            "资源类型": res,
            "执行次数": data["total"],
            "耗时覆盖": f"{len(durs)}/{data['total']}",
            "平均耗时(分钟)": safe_div(sum(durs), len(durs)) if durs else None,
            "P50 耗时(分钟)": percentile(durs, 0.5),
            "P90 耗时(分钟)": percentile(durs, 0.9),
            "平均排队(分钟)": safe_div(sum(queues), len(queues)) if queues else None,
            "排队覆盖": f"{len(queues)}/{data['total']}",
            "P50 排队(分钟)": percentile(queues, 0.5),
            "P90 排队(分钟)": percentile(queues, 0.9),
        })
    return rows


def analyze_step_stats(steps, step_names_map=None, success_only=False, min_duration=0):
    groups = defaultdict(lambda: {"durations": [], "success": 0, "total": 0})

    for s in steps:
        # success_only: 只统计 success step 的耗时（ADR-005）
        if success_only and s.get("conclusion") != "success":
            continue
        name = s["name"]
        stype = classify_step(name, step_names_map)
        if stype == "排除":
            continue
        key = (name, stype)
        d = sec_to_min(s.get("duration_seconds"))
        # min_duration: 排除耗时过短的样本（默认 0 仍排除 0/None）
        if d is not None and d >= min_duration:
            groups[key]["durations"].append(d)
        groups[key]["total"] += 1
        if s.get("conclusion") == "success":
            groups[key]["success"] += 1

    rows = []
    for (name, stype), data in sorted(groups.items(), key=lambda x: -sum(x[1]["durations"])):
        durs = data["durations"]
        rows.append({
            "步骤名称": name,
            "步骤类型": stype,
            "执行次数": data["total"],
            "平均耗时(分钟)": safe_div(sum(durs), len(durs)) if durs else 0,
            "P50 耗时(分钟)": percentile(durs, 0.5),
            "P90 耗时(分钟)": percentile(durs, 0.9),
            "成功率": round(data["success"] / data["total"] * 100, 1) if data["total"] else 0,
        })
    return rows


def _calc_review_min(pm):
    if pm.get("merged_at") and pm.get("ci_completed_at"):
        try:
            merged = datetime.fromisoformat(pm["merged_at"].replace("Z", "+00:00"))
            ci_done = datetime.fromisoformat(pm["ci_completed_at"].replace("Z", "+00:00"))
            return sec_to_min((merged - ci_done).total_seconds())
        except (ValueError, TypeError):
            pass
    return None


def _calc_pr_e2e_min(pm):
    """Fix 4.1: PR E2E = merged_at - created_at，覆盖完整 PR 生命周期（含评审等待）。

    原来使用 ci_duration_seconds 仅表示 CI 执行时长，语义不符。
    """
    if pm.get("merged_at") and pm.get("created_at"):
        try:
            merged = datetime.fromisoformat(pm["merged_at"].replace("Z", "+00:00"))
            created = datetime.fromisoformat(pm["created_at"].replace("Z", "+00:00"))
            return sec_to_min((merged - created).total_seconds())
        except (ValueError, TypeError):
            pass
    return None


def analyze_pr_stats(pr_metrics, pr_workflows):
    # attempt 级链接：rerun 计入工作流数量（ADR-005）
    pr_wf_map = defaultdict(list)
    for pw in pr_workflows:
        pr_wf_map[pw["pr_metric_id"]].append(pw["run_id"])

    rows = []
    for pm in pr_metrics:
        wf_count = len(pr_wf_map.get(pm["id"], []))
        rows.append({
            "PR编号": pm.get("pr_number"),
            "标题": pm.get("title", ""),
            "作者": pm.get("author", ""),
            "创建时间": pm.get("created_at", ""),
            "合并时间": pm.get("merged_at") or "",
            "CI完成时间": pm.get("ci_completed_at") or "",
            # Fix 4.1: 使用 merged_at - created_at 计算完整 PR 生命周期
            "PR E2E(分钟)": _calc_pr_e2e_min(pm),
            "CI E2E(分钟)": sec_to_min(pm.get("ci_duration_seconds")),
            "CI后评审(分钟)": _calc_review_min(pm),
            "工作流数量": wf_count,
            "链接": pm.get("html_url", ""),
            "CI结论": pm.get("conclusion", ""),
        })
    return rows


def build_pr_details(pr_metrics, pr_workflows, runs, jobs, steps):
    run_map = {(r["id"], r.get("run_attempt")): r for r in runs}
    run_jobs = defaultdict(list)
    for j in jobs:
        run_jobs[(j["run_id"], j.get("run_attempt"))].append(j)
    job_steps = defaultdict(list)
    for s in steps:
        job_steps[(s.get("run_id"), s.get("run_attempt"), s["job_id"])].append(s)
    pr_wf_map = defaultdict(list)
    for pw in pr_workflows:
        pr_wf_map[pw["pr_metric_id"]].append((pw["run_id"], pw.get("run_attempt")))

    _COMMON_KEYS = [
        "层级", "PR编号", "PR标题", "PR作者", "PR创建时间", "PR合并时间",
        "PR E2E(分钟)", "CI E2E(分钟)", "CI后评审(分钟)",
        "工作流名称", "工作流运行ID", "工作流尝试次数", "工作流状态", "工作流结论",
        "工作流创建时间", "工作流开始时间", "工作流完成时间", "工作流耗时(分钟)",
        "任务名称", "任务ID", "任务状态", "任务结论",
        "任务创建时间", "任务开始时间", "任务完成时间",
        "任务排队(分钟)", "任务耗时(分钟)",
        "步骤序号", "步骤名称", "步骤状态", "步骤结论",
        "步骤开始时间", "步骤完成时间", "步骤耗时(分钟)",
        "链接",
    ]

    def _base(level, pm, pr_e2e, review):
        return {k: None for k in _COMMON_KEYS} | {
            "层级": level,
            "PR编号": pm.get("pr_number"),
            "PR标题": pm.get("title", ""),
            "PR作者": pm.get("author", ""),
            "PR创建时间": pm.get("created_at", ""),
            "PR合并时间": pm.get("merged_at") or "",
            "PR E2E(分钟)": pr_e2e,
            "CI E2E(分钟)": sec_to_min(pm.get("ci_duration_seconds")),
            "CI后评审(分钟)": review,
        }

    all_rows = []
    for pm in pr_metrics:
        # Fix 4.1: 使用 merged_at - created_at 计算完整 PR 生命周期
        pr_e2e = _calc_pr_e2e_min(pm)
        review = _calc_review_min(pm)
        # attempt 级链接下同一 run 可能命中多次（rerun）；run 级明细按 run 去重
        wf_run_ids = list(dict.fromkeys(pr_wf_map.get(pm["id"], [])))

        all_rows.append(_base("PR", pm, pr_e2e, review) | {"链接": pm.get("html_url", "")})

        for run_id, attempt in wf_run_ids:
            run = run_map.get((run_id, attempt))
            if not run:
                continue
            wf_dur = sec_to_min(run.get("attempt_runtime_seconds"))
            rjobs = run_jobs.get((run_id, attempt), [])
            all_rows.append(_base("WORKFLOW", pm, pr_e2e, review) | {
                "工作流名称": run.get("name"),
                "工作流运行ID": run_id,
                "工作流尝试次数": attempt,
                "工作流状态": run.get("status"),
                "工作流结论": run.get("conclusion"),
                "工作流创建时间": run.get("created_at"),
                "工作流开始时间": run.get("attempt_started_at"),
                "工作流完成时间": run.get("attempt_completed_at"),
                "工作流耗时(分钟)": wf_dur,
                "链接": run.get("html_url", ""),
            })

            for j in rjobs:
                all_rows.append(_base("JOB", pm, pr_e2e, review) | {
                    "工作流名称": run.get("name"),
                    "工作流运行ID": run_id,
                    "工作流状态": run.get("status"),
                    "工作流结论": run.get("conclusion"),
                    "工作流创建时间": run.get("created_at"),
                    "工作流开始时间": run.get("attempt_started_at"),
                    "工作流完成时间": run.get("attempt_completed_at"),
                    "工作流耗时(分钟)": wf_dur,
                    "任务名称": j.get("name"),
                    "任务ID": j.get("id"),
                    "任务状态": j.get("status"),
                    "任务结论": j.get("conclusion"),
                    "任务创建时间": j.get("created_at"),
                    "任务开始时间": j.get("started_at"),
                    "任务完成时间": j.get("completed_at"),
                    "任务排队(分钟)": _calc_queue_min(j, run),
                    "任务耗时(分钟)": sec_to_min(j.get("duration_seconds")),
                    "链接": j.get("html_url", ""),
                })

                # Fix 1.4: x.get("number", 0) 在 number 键存在但值为 None 时返回 None 而非 0
                matching_steps = job_steps.get((run_id, attempt, j["id"]), [])
                if attempt is None:
                    matching_steps = matching_steps + job_steps.get((None, None, j["id"]), [])
                for s in sorted(matching_steps, key=lambda x: x.get("number") if x.get("number") is not None else 0):
                    all_rows.append(_base("STEP", pm, pr_e2e, review) | {
                        "工作流名称": run.get("name"),
                        "工作流运行ID": run_id,
                        "工作流状态": run.get("status"),
                        "工作流结论": run.get("conclusion"),
                        "工作流创建时间": run.get("created_at"),
                        "工作流开始时间": run.get("attempt_started_at"),
                        "工作流完成时间": run.get("attempt_completed_at"),
                        "工作流耗时(分钟)": wf_dur,
                        "任务名称": j.get("name"),
                        "任务ID": j.get("id"),
                        "任务状态": j.get("status"),
                        "任务结论": j.get("conclusion"),
                        "任务创建时间": j.get("created_at"),
                        "任务开始时间": j.get("started_at"),
                        "任务完成时间": j.get("completed_at"),
                        "任务排队(分钟)": _calc_queue_min(j, run),
                        "任务耗时(分钟)": sec_to_min(j.get("duration_seconds")),
                        "步骤序号": s.get("number"),
                        "步骤名称": s.get("name"),
                        "步骤状态": s.get("status"),
                        "步骤结论": s.get("conclusion"),
                        "步骤开始时间": s.get("started_at"),
                        "步骤完成时间": s.get("completed_at"),
                        "步骤耗时(分钟)": sec_to_min(s.get("duration_seconds")),
                    })

    return all_rows


def analyze_comparison(repos_data: dict[str, dict], configured_entries=None) -> list[dict]:
    rows = []
    for repo_name, data in repos_data.items():
        runs = data.get("runs", [])
        jobs = data.get("jobs", [])
        pr_metrics = data.get("pr_metrics", [])

        # Fix 1.4: 使用 sec_to_min() 代替裸 float()，避免空字符串或畸形数据崩溃
        wf_durs = [v for v in (sec_to_min(r.get("attempt_runtime_seconds")) for r in runs) if v is not None]
        job_durs = [v for v in (sec_to_min(j.get("duration_seconds")) for j in jobs) if v is not None]
        # Job 排队：job.started_at - job.created_at
        run_map = {r["id"]: r for r in runs}
        job_queues = [v for v in (_calc_queue_min(j, run_map.get(j["run_id"], {})) for j in jobs) if v is not None]

        conclusions = defaultdict(int)
        for j in jobs:
            conclusions[j.get("conclusion") or "unknown"] += 1
        total = len(jobs)

        merged_prs = sum(1 for pm in pr_metrics if pm.get("merged_at"))
        ci_durations = [float(pm["ci_duration_seconds"]) / 60.0 for pm in pr_metrics if pm.get("ci_duration_seconds") is not None]

        events = defaultdict(int)
        cohorts = defaultdict(int)
        for r in runs:
            events[r.get("event") or "unknown"] += 1
            cohorts[workflow_group_key(r, repo_name, (configured_entries or {}).get(repo_name, []))] += 1

        first_attempts = sum(1 for r in runs if r.get("run_attempt") == 1)
        rerun_attempts = sum(1 for r in runs if r.get("run_attempt") is not None and r["run_attempt"] > 1)
        unknown_attempts = len(runs) - first_attempts - rerun_attempts
        # ADR-048：Runtime=0 且无 Job 的 attempt 是真实的"空运行"（如被路径过滤跳过的
        # PR 检查），真实 0 保留在覆盖里；但对比各项目实际 CI 耗时时应单列"有 Job 执行"
        # 的样本，避免大量空运行把 P50 拉到 0 而误读。
        attempts_with_jobs = {(j["run_id"], j.get("run_attempt")) for j in jobs}
        executed_runs = [r for r in runs if (r["id"], r.get("run_attempt")) in attempts_with_jobs]
        exec_runtimes = [v for v in (sec_to_min(r.get("attempt_runtime_seconds")) for r in executed_runs) if v is not None]
        execution_jobs, execution_runs, job_keys = classify_execution(runs, jobs)
        execution_job_durs = [sec_to_min(j["duration_seconds"]) for j in execution_jobs]
        execution_runtimes = [v for v in (sec_to_min(r.get("attempt_runtime_seconds")) for r in execution_runs) if v is not None]

        rows.append({
            "仓库": repo_name,
            "统计范围": "全部触发",
            "Workflow cohort 分布": "；".join(f"{file} / {name} / {cohort_label(scope)}: {count}" for (_, file, name, scope), count in sorted(cohorts.items())),
            "总 Run 数": len(runs),
            "首跑/重跑/未知构成": f"{first_attempts}/{rerun_attempts}/{unknown_attempts}",
            "有Job执行的Run数": len(executed_runs),
            "执行Job数": len(execution_jobs),
            "执行Job P50 耗时(分钟)": percentile(execution_job_durs, 0.5),
            "执行Job P90 耗时(分钟)": percentile(execution_job_durs, 0.9),
            "执行Attempt数": len(execution_runs),
            "执行Attempt覆盖": f"{len(execution_runs)}/{len(runs)}",
            "执行Attempt Runtime覆盖": f"{len(execution_runtimes)}/{len(execution_runs)}",
            "Workflow Runtime P50(执行Attempt)": percentile(execution_runtimes, 0.5),
            "Workflow Runtime P90(执行Attempt)": percentile(execution_runtimes, 0.9),
            "有Job的Attempt数": len(job_keys),
            "编排型Workflow(是/否)": (None if is_orchestration_workflow(execution_runs, job_keys) is None
                                   else ("是" if is_orchestration_workflow(execution_runs, job_keys) else "否")),
            "总 Job 数": total,
            "Attempt耗时覆盖": f"{len(wf_durs)}/{len(runs)}",
            "Attempt耗时未知": len(runs) - len(wf_durs),
            "Job 耗时覆盖": f"{len(job_durs)}/{total}",
            "平均 Attempt耗时(分钟)": safe_div(sum(wf_durs), len(wf_durs)) if wf_durs else None,
            "P50 Attempt耗时(分钟)": percentile(wf_durs, 0.5),
            "P90 Attempt耗时(分钟)": percentile(wf_durs, 0.9),
            "有效执行Run数(Runtime覆盖)": f"{len(exec_runtimes)}/{len(executed_runs)}",
            "有效执行 P50 Runtime(分钟)": percentile(exec_runtimes, 0.5),
            "有效执行 P90 Runtime(分钟)": percentile(exec_runtimes, 0.9),
            "平均 Job 耗时(分钟)": safe_div(sum(job_durs), len(job_durs)) if job_durs else None,
            "P50 Job 耗时(分钟)": percentile(job_durs, 0.5),
            "P90 Job 耗时(分钟)": percentile(job_durs, 0.9),
            "平均排队(分钟)": safe_div(sum(job_queues), len(job_queues)) if job_queues else None,
            "Job 成功率": round(conclusions.get("success", 0) / total * 100, 1) if total else 0,
            "Job 失败率": round(conclusions.get("failure", 0) / total * 100, 1) if total else 0,
            "PR 数量": len(pr_metrics),
            "已合并 PR": merged_prs,
            "平均 CI 时长(分钟)": safe_div(sum(ci_durations), len(ci_durations)) if ci_durations else None,
            "主要触发类型": max(events, key=events.get) if events else "N/A",
            "仓库全部工作流触发类型分布": "；".join(f"{event}: {count}" for event, count in sorted(events.items())),
        })
    return rows


# ─── 自动洞察 + HTML 输出（ADR-005: 从 ci_duration_analysis 合并）────────

def _norm_job_name(name: str) -> str:
    """去矩阵变体/分片号。复用 workflow_runs_on_date.norm_job_name 逻辑。"""
    import re
    s = re.sub(r'\s*card-\([^)]*\)', '', name)
    s = re.sub(r'\s*\([^)]*\)', '', s)
    s = re.sub(r'\s+', ' ', s).strip(' /')
    parts = [p.strip() for p in s.split('/') if p.strip()]
    if len(parts) >= 2:
        return f"{parts[0]} / {parts[-1]}"
    return parts[0] if parts else name


def generate_top_issues(runs, jobs, steps, step_map, min_duration=0):
    """返回 Top 问题列表，每项 {title, summary, evidence, severity}。

    接收 ci_analyze 的 dict 模型（runs/jobs/steps 平坦列表）。
    只分析 success job 的耗时，与 --success-only 口径一致。
    """
    issues = []
    n_runs = len(runs) or 1
    run_by_id = {(r["id"], r.get("run_attempt")): r for r in runs}
    jobs_by_run = defaultdict(list)
    for j in jobs:
        jobs_by_run[(j["run_id"], j.get("run_attempt"))].append(j)

    longest_job_counter = defaultdict(int)
    job_dur = defaultdict(list)
    job_queue = defaultdict(list)
    step_dur = defaultdict(list)
    worst_queue_run = {}

    for rid, run_jobs in jobs_by_run.items():
        # min_duration: 短 job 不参与"最长 job"统计，避免 0min label job 被选为关键路径
        succ = [(j, dm) for j in run_jobs if j.get("conclusion") == "success"
                for dm in [sec_to_min(j.get("duration_seconds"))]
                if dm is not None and dm >= min_duration]
        if succ:
            longest, _ = max(succ, key=lambda x: x[1])
            longest_job_counter[_norm_job_name(longest["name"])] += 1
        for j in run_jobs:
            if j.get("conclusion") != "success":
                continue
            key = _norm_job_name(j["name"])
            dm = sec_to_min(j.get("duration_seconds"))
            if dm is not None and dm >= min_duration:
                job_dur[key].append(dm)
            qm = _calc_queue_min(j, run_by_id.get(rid, {}))
            # 启动前等待独立于执行时长及其门槛。
            if qm is not None:
                job_queue[key].append(qm)
                if key not in worst_queue_run or qm > worst_queue_run[key][1]:
                    worst_queue_run[key] = (rid[0], qm)

    # steps 按成功 job 归属
    succ_job_ids = {(j["run_id"], j.get("run_attempt"), j["id"]) for j in jobs if j.get("conclusion") == "success"}
    legacy_job_ids = {j["id"] for j in jobs if j.get("conclusion") == "success" and j.get("run_attempt") is None}
    def belongs_to_successful_job(step):
        return ((step.get("run_id"), step.get("run_attempt"), step.get("job_id")) in succ_job_ids
                or (step.get("run_id") is None and step.get("run_attempt") is None and step.get("job_id") in legacy_job_ids))
    for s in steps:
        if not belongs_to_successful_job(s):
            continue
        dm = sec_to_min(s.get("duration_seconds"))
        if dm and dm > 0:
            step_dur[s["name"]].append(dm)

    # 问题1: 排队瓶颈
    queue_issues = []
    for key, qs in job_queue.items():
        if len(qs) < 3:
            continue
        avg_q = sum(qs)/len(qs) if qs else 0
        p90_q = percentile(qs, 0.9) or 0
        avg_exec = sum(job_dur[key]) / len(job_dur[key]) if job_dur[key] else 0
        if (avg_exec > 0 and avg_q / avg_exec > 0.5) or p90_q > 30:
            queue_issues.append((key, avg_q, p90_q, avg_exec, len(qs)))
    if queue_issues:
        queue_issues.sort(key=lambda x: -x[2])
        k, aq, p90q, ae, cnt = queue_issues[0]
        ev_run, ev_q = worst_queue_run.get(k, (None, None))
        evidence = [
            f"{k}：平均排队 {aq:.0f}min / P90 排队 {p90q:.0f}min，但平均执行仅 {ae:.0f}min（{cnt} 次）",
            f"{k}：平均执行 {ae:.0f}min，排队占比 {aq/(ae+aq)*100:.0f}%" if (ae+aq) else "",
        ]
        if ev_run:
            evidence.append(f"典型证据：run {ev_run} 中该 job 排队 {ev_q:.0f}min 才开始")
        issues.append({
            "title": "排队瓶颈：硬件池容量不足",
            "summary": f"『{k}』平均排队 {aq:.0f}min、P90 排队 {p90q:.0f}min（执行才 {ae:.0f}min），是拉长 run 墙钟的头号根因。",
            "evidence": [e for e in evidence if e],
            "severity": 100,
        })

    # 问题2: 关键路径 job
    if longest_job_counter:
        top_cp, top_cp_cnt = max(longest_job_counter.items(), key=lambda x: x[1])
        rate = top_cp_cnt / n_runs * 100
        cp_durs = job_dur.get(top_cp, [])
        cp_avg = sum(cp_durs)/len(cp_durs) if cp_durs else 0
        cp_p90 = percentile(cp_durs, 0.9) or 0
        issues.append({
            "title": f"关键路径：{top_cp}",
            "summary": f"『{top_cp}』在 {top_cp_cnt}/{n_runs} 个 run（{rate:.0f}%）中是最长 job，矩阵并行下它决定 run 墙钟。",
            "evidence": [
                f"{top_cp}：平均执行 {cp_avg:.0f}min / P90 {cp_p90:.0f}min（{len(cp_durs)} 次）",
                f"作为最长 job 出现 {top_cp_cnt} 次，占比 {rate:.0f}%",
            ],
            "severity": 80,
        })

    # 问题3: 最耗时 step
    if step_dur:
        top_step, top_durs = max(step_dur.items(), key=lambda x: sum(x[1]))
        type_dur = defaultdict(list)
        for s in steps:
            if not belongs_to_successful_job(s):
                continue
            dm = sec_to_min(s.get("duration_seconds"))
            if dm and dm > 0:
                type_dur[classify_step(s["name"], step_map)].append(dm)
        type_totals = [(t, sum(v)) for t, v in type_dur.items() if t != "排除"]
        grand = sum(x[1] for x in type_totals) or 1
        test_pct = next((v / grand * 100 for t, v in type_totals if t == "执行测试"), 0)
        issues.append({
            "title": f"step 热点：{top_step}",
            "summary": f"『{top_step}』总耗时 {sum(top_durs):.0f}min、均 {sum(top_durs)/len(top_durs):.0f}min，执行测试类 step 占总耗时 {test_pct:.0f}%。",
            "evidence": [
                f"{top_step}：执行 {len(top_durs)} 次，均 {sum(top_durs)/len(top_durs):.0f}min，总 {sum(top_durs):.0f}min",
                "step 类型占比：执行测试 " + f"{test_pct:.0f}%、" + "、".join(f"{t} {v/grand*100:.0f}%" for t, v in type_totals if t != "执行测试"),
            ],
            "severity": 60,
        })

    issues.sort(key=lambda x: -x["severity"])
    return issues[:3]


def write_html_report(filepath, repo, date_from, date_to, runs, jobs, steps,
                      step_map, success_only, min_duration, api_info, workflows=None):
    """输出 HTML 洞察报告：Top 问题 + 汇总卡片 + 统计表（ADR-005）。"""
    import html as html_lib
    top_issues = generate_top_issues(runs, jobs, steps, step_map, min_duration=min_duration)
    job_rows = analyze_job_stats(runs, jobs, success_only=success_only, min_duration=min_duration, repo=repo, workflows=workflows)
    step_rows = analyze_step_stats(steps, step_map, success_only=success_only, min_duration=min_duration)

    # attempt 耗时汇总（success only；ADR-048：attempt_runtime_seconds）
    run_durs = [d for r in runs if r.get("conclusion") == "success"
                for d in [sec_to_min(r.get("attempt_runtime_seconds"))] if d is not None]
    if min_duration > 0:
        run_durs = [d for d in run_durs if d >= min_duration]

    def _fmt(v):
        return f"{v:.1f}" if isinstance(v, float) else str(v) if v is not None else "-"

    cards = ""
    if run_durs:
        cards = f'''<div class="cards">
          <div class="card"><div class="num">{len(run_durs)}</div><div class="lab">命中 run 数</div></div>
          <div class="card"><div class="num">{_fmt(sum(run_durs)/len(run_durs))}</div><div class="lab">平均耗时(分钟)</div></div>
          <div class="card"><div class="num">{_fmt(percentile(run_durs, 0.5))}</div><div class="lab">P50(分钟)</div></div>
          <div class="card"><div class="num">{_fmt(percentile(run_durs, 0.9))}</div><div class="lab">P90(分钟)</div></div>
          <div class="card"><div class="num">{_fmt(max(run_durs))}</div><div class="lab">最大(分钟)</div></div>
        </div>'''

    issue_cards = []
    for idx, issue in enumerate(top_issues, 1):
        sev_cls = f"issue-sev{min(idx, 3)}"
        ev_lis = "".join(f"<li>{html_lib.escape(e)}</li>" for e in issue.get("evidence", []))
        issue_cards.append(f'''
        <div class="issue">
          <div class="issue-head {sev_cls}">#{idx} {html_lib.escape(issue['title'])}</div>
          <div class="issue-body">
            <div class="issue-summary">{html_lib.escape(issue['summary'])}</div>
            <ul class="issue-evidence">{ev_lis}</ul>
          </div>
        </div>''')
    issues_html = f'<h2>🚨 Top 问题（按严重度）</h2><div class="issues">{chr(10).join(issue_cards)}</div>' if issue_cards else ""

    def _table(title, rows, note=""):
        if not rows:
            return f"<h3>{html_lib.escape(title)}</h3><p class='muted'>无数据</p>"
        headers = list(rows[0].keys())
        th = "".join(f"<th>{html_lib.escape(str(h))}</th>" for h in headers)
        trs = []
        for r in rows[:50]:
            tds = "".join(f"<td>{html_lib.escape(_fmt(r.get(h)))}</td>" for h in headers)
            trs.append(f"<tr>{tds}</tr>")
        note_html = f"<p class='muted'>{html_lib.escape(note)}</p>" if note else ""
        return f"<h3>{html_lib.escape(title)}</h3>{note_html}<table><thead><tr>{th}</tr></thead><tbody>{''.join(trs)}</tbody></table>"

    doc = f'''<!DOCTYPE html>
<html lang="zh"><head><meta charset="utf-8"><title>CI 耗时分析 - {html_lib.escape(repo)}</title>
<style>
  body {{ font-family: -apple-system, "Segoe UI", Roboto, sans-serif; margin: 24px auto; max-width: 1200px; color: #1f2328; }}
  h1 {{ border-bottom: 2px solid #4472C4; padding-bottom: 8px; }}
  h2 {{ color: #4472C4; margin-top: 32px; }}
  h3 {{ margin-top: 24px; }}
  .meta {{ color: #6b7280; font-size: 14px; margin-bottom: 16px; }}
  .cards {{ display: flex; flex-wrap: wrap; gap: 12px; margin: 16px 0; }}
  .card {{ background: #f0f5ff; border-radius: 8px; padding: 12px 20px; min-width: 110px; text-align: center; }}
  .card .num {{ font-size: 24px; font-weight: 700; color: #2c5cc5; }}
  .card .lab {{ font-size: 12px; color: #6b7280; margin-top: 4px; }}
  .issues {{ display: flex; flex-direction: column; gap: 14px; margin: 16px 0 24px; }}
  .issue {{ border: 1px solid #e1e4e8; border-radius: 8px; overflow: hidden; }}
  .issue-head {{ padding: 12px 16px; color: #fff; font-weight: 600; font-size: 15px; }}
  .issue-sev1 {{ background: #dc2626; }} .issue-sev2 {{ background: #ea580c; }} .issue-sev3 {{ background: #ca8a04; }}
  .issue-body {{ padding: 12px 16px; background: #fff; }}
  .issue-summary {{ font-size: 14px; line-height: 1.7; margin-bottom: 8px; }}
  .issue-evidence {{ margin: 6px 0 0; padding-left: 20px; }}
  .issue-evidence li {{ font-size: 13px; color: #475569; line-height: 1.6; margin: 3px 0; }}
  table {{ border-collapse: collapse; width: 100%; margin: 8px 0 24px; font-size: 13px; }}
  th {{ background: #4472C4; color: #fff; padding: 8px 10px; text-align: left; }}
  td {{ border: 1px solid #e1e4e8; padding: 6px 10px; }}
  tbody tr:nth-child(even) {{ background: #f6f8fa; }}
  .muted {{ color: #6b7280; font-size: 13px; }}
  .filter {{ background: #e6f4ea; padding: 8px 14px; border-radius: 4px; display: inline-block; margin-bottom: 16px; }}
</style></head><body>
<h1>CI 耗时分析报告（全部触发）</h1>
<div class="meta">仓库：<b>{html_lib.escape(repo)}</b> ｜ 时间范围：{html_lib.escape(date_from)} ~ {html_lib.escape(date_to)}</div>
<div class="filter">过滤：success={'on' if success_only else 'off'} min-duration={min_duration}min</div>
{cards}
{issues_html}
<h2>📊 统计数据</h2>
{_table("Job 耗时统计（仅成功 job）", job_rows, "全量见 Excel")}
{_table("Step 耗时统计（仅成功 step）", step_rows, "全量见 Excel")}
<p class="muted">{api_info}</p>
</body></html>'''
    from pathlib import Path as _P
    _P(filepath).write_text(doc, encoding="utf-8")
    print(f"✅ HTML 洞察报告: {filepath}", file=sys.stderr)


# ─── 下钻 HTML（ADR-009: >min 分钟 run 列表 → job 耗时条形图 → step 明细）──

def build_drilldown_data(repos_data: dict, step_map: dict | None = None, min_minutes: float = 60) -> dict:
    """组装下钻 HTML 所需的紧凑数据结构。

    纯函数（除 sec_to_min/_calc_queue_min/classify_step 外无副作用），便于单测。
    提交人经 pr_workflows → pr_metrics.author 关联；非 PR run 无作者，返回空串。
    """
    run_author: dict[tuple, str] = {}
    for repo, data in repos_data.items():
        pm_by_id = {pm["id"]: pm for pm in data.get("pr_metrics", [])}
        for pw in data.get("pr_workflows", []):
            pm = pm_by_id.get(pw["pr_metric_id"])
            if pm and pm.get("author"):
                run_author.setdefault((repo, pw["run_id"], pw.get("run_attempt")), pm["author"])

    out = []
    all_runs: list[dict] = []
    stats: dict[str, dict] = {}
    # ponytail: 有效阈值 10min（<10min 视为无效脏样本，约定）；min_minutes 是表格显示阈值（默认 60）
    VALID_MIN = 10.0
    for repo, data in repos_data.items():
        jobs_by_run = defaultdict(list)
        for j in data.get("jobs", []):
            jobs_by_run[(j["run_id"], j.get("run_attempt"))].append(j)

        def attempt_bounds(run, rjobs):
            """Attempt endpoints for display/gantt; never span parent run idle gaps."""
            job_created = [j.get("created_at") for j in rjobs if j.get("created_at")]
            job_completed = [j.get("completed_at") for j in rjobs if j.get("completed_at")]
            started = run.get("attempt_started_at") or (min(job_created) if job_created else None) or run.get("created_at") or ""
            completed = run.get("attempt_completed_at") or (max(job_completed) if job_completed else None) or run.get("updated_at") or ""
            return started, completed

        # all_runs: run-level summary for CSV export, no threshold filter
        for r in data.get("runs", []):
            rjobs = jobs_by_run.get((r["id"], r.get("run_attempt")), [])
            started, completed = attempt_bounds(r, rjobs)
            all_runs.append({
                "repo": repo,
                "author": run_author.get((repo, r["id"], r.get("run_attempt")), ""),
                "created": started,
                "updated": completed,
                "run_attempt": r.get("run_attempt"),
                "wf": r.get("name", ""),
                "event": r.get("event", ""),
                "dur": sec_to_min(r.get("attempt_runtime_seconds")),
                "card_hours": sum(v for v in (_card_hours(j) for j in rjobs) if v is not None),
                "cpu_hours": sum(v for v in (_cpu_hours(j) for j in rjobs) if v is not None),
                "card_models": _model_summary(rjobs),
                "status": r.get("status", ""),
                "conclusion": r.get("conclusion", ""),
                "url": r.get("html_url", ""),
            })
        steps_by_job = defaultdict(list)
        for s in data.get("steps", []):
            steps_by_job[(s.get("run_id"), s.get("run_attempt"), s["job_id"])].append(s)
        for r in data.get("runs", []):
            dur = sec_to_min(r.get("attempt_runtime_seconds"))
            if dur is not None and dur <= min_minutes:
                continue
            # 按真实开始时间排序（chronological），揭示串/并行关系；缺失时间回退 created_at
            rjobs = sorted(
                jobs_by_run.get((r["id"], r.get("run_attempt")), []),
                key=lambda j: (j.get("started_at") or j.get("created_at") or ""),
            )
            jobs_json = []
            for j in rjobs:
                jsteps = sorted(
                    steps_by_job.get((r["id"], r.get("run_attempt"), j["id"]), []) + (steps_by_job.get((None, None, j["id"]), []) if r.get("run_attempt") is None else []),
                    key=lambda s: s.get("number") if s.get("number") is not None else 9999,
                )
                jobs_json.append({
                    "name": j.get("name", ""),
                    "dur": sec_to_min(j.get("duration_seconds")),
                    "card_count": j.get("card_count"),
                    "card_hours": _card_hours(j),
                    "cpu_hours": _cpu_hours(j),
                    "queue": _calc_queue_min(j, r),
                    "created": j.get("created_at", ""),
                    "started": j.get("started_at", ""),
                    "completed": j.get("completed_at", ""),
                    "status": j.get("status", ""),
                    "conclusion": j.get("conclusion", ""),
                    "url": j.get("html_url", ""),
                    "steps": [{
                        "n": s.get("number"),
                        "name": s.get("name", ""),
                        "dur": sec_to_min(s.get("duration_seconds")),
                        "status": s.get("status", ""),
                        "conclusion": s.get("conclusion", ""),
                        "type": classify_step(s.get("name", ""), step_map),
                    } for s in jsteps],
                })
            started, completed = attempt_bounds(r, rjobs)
            out.append({
                "repo": repo,
                "author": run_author.get((repo, r["id"], r.get("run_attempt")), ""),
                "created": started,
                "updated": completed,
                "run_attempt": r.get("run_attempt"),
                "wf": r.get("name", ""),
                "event": r.get("event", ""),
                "dur": dur,
                "card_hours": sum(v for v in (_card_hours(j) for j in rjobs) if v is not None),
                "cpu_hours": sum(v for v in (_cpu_hours(j) for j in rjobs) if v is not None),
                "card_models": _model_summary(rjobs),
                "timing_causes": _timing_causes(jobs_json),
                "status": r.get("status", ""),
                "conclusion": r.get("conclusion", ""),
                "url": r.get("html_url", ""),
                "jobs": jobs_json,
            })
    out.sort(key=lambda x: -(x["dur"] if x["dur"] is not None else -1))
    # Attempt 耗时统计基于 >10min 样本；Job 启动前等待独立于耗时门槛（ADR-048）。
    for repo, data in repos_data.items():
        _jobs_by_run = defaultdict(list)
        for j in data.get("jobs", []):
            _jobs_by_run[(j["run_id"], j.get("run_attempt"))].append(j)
        valid: list[float] = []
        queues: list[float] = []
        for r in data.get("runs", []):
            d = sec_to_min(r.get("attempt_runtime_seconds"))
            if d is not None and d > VALID_MIN:
                valid.append(d)
            rq = [_calc_queue_min(j, r) for j in _jobs_by_run.get((r["id"], r.get("run_attempt")), [])]
            rq = [q for q in rq if q is not None]
            if rq:
                queues.append(max(rq))
        card_hours_by_run = {
            (r["id"], r.get("run_attempt")): sum(v for v in (_card_hours(j) for j in _jobs_by_run.get((r["id"], r.get("run_attempt")), [])) if v is not None)
            for r in data.get("runs", [])
        }
        cpu_hours_by_run = {
            (r["id"], r.get("run_attempt")): sum(v for v in (_cpu_hours(j) for j in _jobs_by_run.get((r["id"], r.get("run_attempt")), [])) if v is not None)
            for r in data.get("runs", [])
        }
        npu_by_resource: dict[str, float] = {}
        for j in data.get("jobs", []):
            resource, ch = _resource_type_and_cards(j), _card_hours(j)
            if resource and ch is not None:
                kind, _ = resource
                npu_by_resource[kind] = npu_by_resource.get(kind, 0) + ch
        stats[repo] = {
            "npu_hours": sum(card_hours_by_run.values()),
            "npu_failure_hours": sum(
                card_hours_by_run[(r["id"], r.get("run_attempt"))] for r in data.get("runs", [])
                if r.get("conclusion") in ("failure", "cancelled")
            ),
            "cpu_hours": sum(cpu_hours_by_run.values()),
            "cpu_failure_hours": sum(
                cpu_hours_by_run[(r["id"], r.get("run_attempt"))] for r in data.get("runs", [])
                if r.get("conclusion") in ("failure", "cancelled")
            ),
            "p50": percentile(valid, 0.5),
            "p90": percentile(valid, 0.9),
            "q_p50": percentile(queues, 0.5),
            "q_p90": percentile(queues, 0.9),
            "pass_rate": safe_div(len(valid) - sum(1 for d in valid if d > min_minutes), len(valid)) if valid else None,
            "npu_by_resource": npu_by_resource,
            "valid": len(valid),  # 有效运行数（>10min）
            "total": len(data.get("runs", [])),
            "over60": sum(1 for d in valid if d > min_minutes),  # > 显示阈值（默认60min）
        }
    return {"from": None, "to": None, "min": min_minutes, "validMin": VALID_MIN, "stats": stats, "runs": out, "all_runs": all_runs}


def write_drilldown_html(filepath, repos_data, date_from, date_to, step_map, api_info, min_minutes=60, resource_pools=None):
    """输出单文件下钻 HTML：首页 >min 分钟 run 表格，下钻 job 条形图，再下钻 step 明细。

    原生 HTML/CSS + 极少 JS（表格展开 + 按需渲染），无外部依赖（ADR-009）。
    """
    import json as _json
    payload = build_drilldown_data(repos_data, step_map, min_minutes)
    payload["from"] = date_from
    payload["to"] = date_to
    pool_summary, pool_timeline = build_resource_pool_rows(repos_data, date_from, date_to, resource_pools or {})
    payload["resourcePool"] = {"summary": pool_summary, "timeline": pool_timeline}
    n = len(payload["runs"])
    blob = _json.dumps(payload, ensure_ascii=False).replace("</", "<\\/")

    doc = f'''<!DOCTYPE html>
<html lang="zh"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>CI 效率报告 - {date_from} ~ {date_to}</title>
<style>
  body {{ font-family: -apple-system, "Segoe UI", Roboto, sans-serif; margin: 20px auto; max-width: 1400px; color: #1f2328; }}
  h1 {{ border-bottom: 2px solid #4472C4; padding-bottom: 8px; }}
  h2 {{ color: #1f2328; margin: 0 0 10px; font-size: 18px; }}
  .meta {{ color: #6b7280; font-size: 14px; margin-bottom: 12px; }}
  .tabs {{ display: flex; flex-wrap: wrap; gap: 6px; border-bottom: 2px solid #4472C4; margin-bottom: 14px; }}
  .tab {{ cursor: pointer; border: 1px solid #c3cddb; border-bottom: none; background: #eef2f7; color: #475569; padding: 8px 16px; border-radius: 6px 6px 0 0; font-size: 14px; font-weight: 600; }}
  .tab.active {{ background: #4472C4; color: #fff; border-color: #4472C4; }}
  .repo-panel {{ margin-bottom: 24px; }}
  .stats {{ margin: 10px 0 14px; }}
  .stats-table {{ border-collapse: collapse; width: 100%; font-size: 13px; }}
  .stats-table th {{ background: #4472C4; color: #fff; padding: 6px 10px; text-align: center; white-space: nowrap; }}
  .stats-table td {{ border: 1px solid #e1e4e8; padding: 6px 10px; text-align: right; font-variant-numeric: tabular-nums; white-space: nowrap; }}
  .stats-table .row-label {{ font-weight: 600; text-align: center; background: #f0f5ff; color: #2c5cc5; }}
  .stats-table .pass-cell {{ text-align: center; font-weight: 700; font-size: 16px; color: #2c5cc5; }}
  .model-breakdown {{ margin: 6px 0; font-size: 12px; color: #475569; }}
  .timing-causes {{ margin: 10px 0; padding: 8px 0; }}
  .timing-causes h4 {{ font-size: 12px; color: #6b7280; margin: 0 0 6px; text-transform: uppercase; letter-spacing: 0.08em; }}
  .tc-list {{ display: flex; flex-wrap: wrap; gap: 8px; }}
  .tc-item {{ display: grid; grid-template-columns: auto 1fr auto auto; gap: 6px; align-items: center; background: #f6f8fa; border: 1px solid #e1e4e8; border-radius: 4px; padding: 4px 10px; font-size: 12px; }}
  .tc-kind {{ font-weight: 600; color: #2c5cc5; }}
  .tc-subject {{ color: #374151; }}
  .tc-dur {{ font: 700 13px ui-monospace, monospace; color: #dc2626; }}
  .tc-pct {{ color: #6b7280; font-size: 11px; }}
  .tc-ev {{ grid-column: 1 / -1; color: #9ca3af; font-size: 10px; }}
  .table-wrap {{ overflow-x: auto; }}
  .table-wrap > table {{ min-width: 1300px; }}
  table {{ border-collapse: collapse; width: 100%; font-size: 13px; margin-bottom: 8px; }}
  th {{ background: #4472C4; color: #fff; padding: 8px 10px; text-align: left; white-space: nowrap; }}
  td {{ border: 1px solid #e1e4e8; padding: 6px 10px; vertical-align: top; }}
  tbody tr:nth-child(even) {{ background: #f6f8fa; }}
  .toggle {{ cursor: pointer; user-select: none; width: 28px; text-align: center; color: #4472C4; font-weight: 700; }}
  .arrow {{ display: inline-block; transition: transform .12s; }}
  .arrow.open {{ transform: rotate(90deg); }}
  tr.detail {{ display: none; }}
  tr.detail > td {{ background: #fff; padding: 14px 16px; }}
  .num {{ text-align: right; font-variant-numeric: tabular-nums; white-space: nowrap; }}
  .pill {{ border-radius: 99px; padding: 2px 9px; font-size: 11px; font-weight: 600; color: #fff; }}
  .pill.success {{ background: #16a34a; }} .pill.failure {{ background: #dc2626; }}
  .pill.cancelled {{ background: #6b7280; }} .pill.in_progress {{ background: #2563eb; }}
  a {{ color: #2c5cc5; }}
  /* job Gantt 甘特图（统一时间轴 + 时刻刻度） */
  .gantt {{ background: #fff; min-width: 1260px; padding: 4px 0; }}
  .gantt-meta {{ color: #6b7280; font-size: 12px; margin: 2px 0 6px; }}
  .gantt-ruler, .gjob > summary {{ display: grid; grid-template-columns: 180px minmax(120px, 1fr) 220px; align-items: center; gap: 8px; padding: 4px 8px; }}
  .gantt-ruler {{ border-bottom: 1px solid #d1d5db; color: #6b7280; font: 11px ui-monospace, monospace; }}
  .gantt-track {{ position: relative; height: 20px; border-radius: 3px; min-width: 120px; }}
  .gtick {{ position: absolute; top: 0; transform: translateX(-50%); font-size: 10px; color: #6b7280; white-space: nowrap; }}
  .gtick::after {{ content: ''; position: absolute; top: 14px; left: 50%; width: 1px; height: 4px; background: #9ca3af; }}
  .gjob {{ border-bottom: 1px solid #eef2f7; }}
  .gjob:last-of-type {{ border-bottom: none; }}
  .gjob > summary {{ cursor: pointer; list-style: none; }}
  .gjob > summary::-webkit-details-marker {{ display: none; }}
  .gjob-label {{ overflow: hidden; text-overflow: ellipsis; white-space: nowrap; font-size: 12px; text-decoration: none; color: #2c5cc5; }}
  .gjob-label:hover {{ text-decoration: underline; }}
  .gjob-dur {{ text-align: right; font-variant-numeric: tabular-nums; color: #374151; font-size: 11px; white-space: nowrap; }}
  .gjob[open] > summary {{ background: #f0f5ff; }}
  .bar {{ position: absolute; top: 3px; height: 14px; border-radius: 2px; min-width: 2px; box-shadow: 0 0 0 1px rgba(0,0,0,.08) inset; }}
  .bar.queue {{ background: #f0a33a; }}
  .bar.run {{ background: #4472C4; }}
  .bar[data-tip]:hover::after {{ content: attr(data-tip); position: absolute; left: 50%; bottom: 120%; transform: translateX(-50%); white-space: nowrap; background: #1f2328; color: #fff; font: 11px ui-monospace, monospace; padding: 4px 8px; border-radius: 4px; pointer-events: none; z-index: 10; }}
  .missing {{ position: absolute; left: 6px; top: 4px; color: #d84a3a; font: 700 10px ui-monospace, monospace; }}
  .steps {{ overflow-x: auto; padding: 6px 10px 10px; }}
  .steps table {{ font-size: 12px; table-layout: fixed; }}
  .steps td:nth-child(2) {{ overflow-wrap: anywhere; }}
  .steps th {{ background: #6b7280; }}
  .muted {{ color: #6b7280; font-size: 13px; }}
  .legend {{ font-size: 12px; color: #6b7280; margin: 6px 0 10px; display: flex; gap: 18px; }}
  .legend i {{ display: inline-block; width: 14px; height: 10px; margin-right: 5px; vertical-align: middle; border-radius: 2px; }}
  .btn-export {{ cursor: pointer; background: #4472C4; color: #fff; border: none; border-radius: 4px; padding: 6px 16px; font-size: 13px; font-weight: 600; }}
  .btn-export:hover {{ background: #2c5cc5; }}
</style></head><body>
<h1>CI 效率报告</h1><div>统计范围：全部触发</div>
<div class="meta">时间范围：<b>{date_from} ~ {date_to}</b> ｜ Attempt耗时 &gt;{min_minutes}min 或 unknown ｜ 显示 <b>{n}</b> 个 run</div>
<div class="legend"><span><i style="background:#f0a33a"></i>排队</span><span><i style="background:#4472C4"></i>运行</span><span style="color:#9ca3af">点 job 展开 step</span></div>
<div class="tabs" id="tabs"></div>
<div id="panels"></div>
<p class="muted">{api_info}</p>
<script>const DATA={blob};
function esc(s){{return String(s==null?'':s).replace(/&/g,'&amp;').replace(/</g,'&lt;');}}
function fmt(v){{return v==null?'-':(typeof v==='number'?v.toFixed(1):v);}}
function fmtDurMS(ms){{const m=(ms||0)/60000;return isNaN(m)||m<0?'-':m.toFixed(1)+'min';}}
function fmtT(iso){{const d=new Date(iso);return isNaN(d)?'-':d.getHours().toString().padStart(2,'0')+':'+d.getMinutes().toString().padStart(2,'0')+':'+d.getSeconds().toString().padStart(2,'0');}}
function pill(c){{return '<span class="pill '+(c||'')+'">'+esc(c||'-')+'</span>';}}
const REPOS=Object.keys(DATA.stats||{{}});
const BY_REPO=REPOS.map(repo=>DATA.runs.filter(r=>r.repo===repo));
let activeRepo=0;
function renderTabs(){{let h='';REPOS.forEach((repo,i)=>{{h+='<button class="tab'+(i===activeRepo?' active':'')+'" onclick="selectTab('+i+')">'+esc(repo)+'</button>';}});document.getElementById('tabs').innerHTML=h;}}
function selectTab(i){{activeRepo=i;renderTabs();renderPanels();}}
function renderPanels(){{
  const ri=activeRepo;
  let h='<div class="repo-panel" id="panel'+ri+'">';
  h+='<h2>'+esc(REPOS[ri])+' CI效率报告</h2>';
  h+=renderStats(REPOS[ri])+renderResourcePool(REPOS[ri]);
  h+='<div class="table-wrap"><table><thead><tr><th class="toggle"></th><th>代码仓</th><th>提交人</th><th>Attempt开始</th><th>Attempt完成</th><th>Workflow</th><th>Attempt</th><th>Attempt耗时(min)</th><th>NPU卡时</th><th>CPU耗时</th><th>状态</th><th>Run URL</th></tr></thead><tbody id="rows'+ri+'"></tbody></table>'
  +'<div style="margin:8px 0"><button class="btn-export" onclick="exportCSV('+ri+')">导出 CSV</button></div></div>';
  document.getElementById('panels').innerHTML=h;
  renderRows(ri);
}}
function renderStats(repo){{
  const s=DATA.stats&&DATA.stats[repo];
  if(!s)return '';
  const pct=(v)=>(v==null?'-':(v*100).toFixed(0)+'%');
  return '<div class="stats"><table class="stats-table">'
    +'<thead><tr><th></th><th>总机时</th><th>失败机时</th><th>P50耗时</th><th>P90耗时</th><th>P50排队</th><th>P90排队</th><th>达标率（有效/总数）</th></tr></thead>'
    +'<tbody>'
    +'<tr><td class="row-label">NPU</td><td>'+fmt(s.npu_hours)+'</td><td>'+fmt(s.npu_failure_hours)+'</td>'
    +'<td class="pass-cell" rowspan="2">'+fmt(s.p50)+'</td><td class="pass-cell" rowspan="2">'+fmt(s.p90)+'</td><td class="pass-cell" rowspan="2">'+fmt(s.q_p50)+'</td><td class="pass-cell" rowspan="2">'+fmt(s.q_p90)+'</td><td class="pass-cell" rowspan="2">'+pct(s.pass_rate)+' ('+s.valid+'/'+s.total+')</td></tr>'
    +'<tr><td class="row-label">CPU</td><td>'+fmt(s.cpu_hours)+'</td><td>'+fmt(s.cpu_failure_hours)+'</td></tr>'
    +'</tbody></table>'
    +(s.npu_by_resource&&Object.keys(s.npu_by_resource).length?'<div class="model-breakdown">资源卡时: '+Object.entries(s.npu_by_resource).sort((a,b)=>b[1]-a[1]).map(([m,h])=>m+' '+fmt(h)+'卡时').join(' ｜ ')+'</div>':'')
    +'</div>';
}}
function renderResourcePool(repo){{
  const p=DATA.resourcePool||{{}}, rows=(p.summary||[]).filter(r=>r.项目===repo), hours=(p.timeline||[]).filter(r=>r.项目===repo);
  if(!rows.length)return '';
  let h='<div class="stats"><h3>资源池利用率</h3><table class="stats-table"><thead><tr><th>资源</th><th>消耗卡时</th><th>有效窗口(h)</th><th>时间校正后总卡时</th><th>利用率</th></tr></thead><tbody>';
  rows.forEach(r=>{{h+='<tr><td>'+esc(r.资源类型)+'</td><td>'+fmt(r.消耗卡时)+'</td><td>'+fmt(r['有效窗口(小时)'])+'</td><td>'+fmt(r.时间校正后总卡时)+'</td><td>'+((r.利用率||0)*100).toFixed(2)+'%</td></tr>';}});
  h+='</tbody></table><details><summary>每小时卡时（'+hours.length+' 条）</summary><table><thead><tr><th>小时</th><th>消耗卡时</th></tr></thead><tbody>';
  hours.forEach(r=>{{h+='<tr><td>'+esc(r.小时)+'</td><td>'+fmt(r.消耗卡时)+'</td></tr>';}});
  return h+'</tbody></table></details></div>';
}}
function renderRows(ri){{
  const runs=BY_REPO[ri];let h='';
  runs.forEach((r,li)=>{{
    h+='<tr class="run-row"><td class="toggle" onclick="toggleRun('+ri+','+li+')"><span class="arrow" id="ar'+ri+'_'+li+'">▶</span></td>'
      +'<td>'+esc(r.repo)+'</td><td>'+(r.author?esc(r.author):'<span class="muted">'+esc(r.event||'-')+'</span>')+'</td>'
      +'<td>'+esc(r.created)+'</td><td>'+esc(r.updated)+'</td><td>'+esc(r.wf)+'</td><td class="num">'+esc(r.run_attempt==null?'-':r.run_attempt)+'</td><td class="num">'+fmt(r.dur)+'</td><td class="num">'+fmt(r.card_hours)+'</td><td class="num">'+fmt(r.cpu_hours)+'</td>'
      +'<td>'+pill(r.conclusion||r.status)+'</td><td><a href="'+esc(r.url)+'" target="_blank">打开 ↗</a></td></tr>'
      +'<tr class="detail" id="det'+ri+'_'+li+'"><td colspan="12" id="dc'+ri+'_'+li+'"></td></tr>';
  }});
  document.getElementById('rows'+ri).innerHTML=h;
}}
function toggleRun(ri,li){{
  const det=document.getElementById('det'+ri+'_'+li),ar=document.getElementById('ar'+ri+'_'+li);
  const open=det.style.display==='table-row';
  if(open){{det.style.display='none';ar.classList.remove('open');return;}}
  if(!det.dataset.d){{document.getElementById('dc'+ri+'_'+li).innerHTML=renderJobs(ri,li);det.dataset.d='1';}}
  det.style.display='table-row';ar.classList.add('open');
}}
function renderJobs(ri,li){{
  const r=BY_REPO[ri][li];if(!r.jobs.length)return '<p class="muted">无 job 数据</p>';
  // 共享时间轴：使用 attempt 端点（r.created/r.updated），缺失时才回退 Job 时间
  const ends=r.jobs.map(j=>j.completed).filter(Boolean).sort();
  let aStart=r.created||r.jobs.map(j=>j.started||j.created).filter(Boolean).sort()[0];
  let aEnd=r.updated||ends[ends.length-1]||aStart;
  const t0=Date.parse(aStart),t1=Date.parse(aEnd),span=(t1-t0)||1;
  // 自适应刻度间隔：≈8-12 根线
  const hrs=span/3600000;
  let step=3600000;
  if(hrs>12)step=2*3600000; if(hrs>36)step=4*3600000; if(hrs>96)step=8*3600000; if(hrs>240)step=24*3600000;
  // 时刻刻度 + 网格线（对齐到所有 track）
  let ticks=[],stops=[];
  for(let t=Math.ceil(t0/step)*step;t<=t1;t+=step){{
    const p=(t-t0)/span*100; if(p<0.5||p>99.5)continue;
    ticks.push({{p:p,l:new Date(t).toLocaleTimeString('zh-CN',{{hour:'2-digit',minute:'2-digit'}})}});
    stops.push(p);
  }}
  let gp=['transparent 0'];
  stops.forEach(p=>{{p=Math.max(0,Math.min(100,p));gp.push('#e5e7eb '+(p-0.12).toFixed(2)+'%','#e5e7eb '+(p+0.12).toFixed(2)+'%','transparent '+(p+0.12).toFixed(2)+'%');}});
  gp.push('transparent 100%');
  const gb='linear-gradient(90deg,'+gp.join(',')+')';
  // 标尺行
  let ruler='<div class="gantt-ruler"><span></span><div class="gantt-track" style="background:'+gb+'">';
  ticks.forEach(t=>{{ruler+='<span class="gtick" style="left:'+t.p.toFixed(2)+'%">'+esc(t.l)+'</span>';}});
  ruler+='</div><span></span></div>';
  // 作业按真实开始时间排序（chronological），揭示串/并行
  const jobs=[...r.jobs].sort((a,b)=>(Date.parse(a.started||a.created||0))-(Date.parse(b.started||b.created||0)));
  let rows='';
  jobs.forEach((j)=>{{
    const jc=Date.parse(j.created),js=Date.parse(j.started),je=Date.parse(j.completed);
    const qL=(jc&&jc>=t0)?((jc-t0)/span*100):null;
    const qW=(js&&jc&&jc>=t0)?((js-jc)/span*100):0;
    const rL=(js&&js>=t0)?((js-t0)/span*100):null;
    const rW=(js&&je&&je>=js)?((je-js)/span*100):0;
    let bars='';
    const tip='启动 '+fmtT(j.started)+'  结束 '+fmtT(j.completed)+'  排队 '+fmtDurMS(js-jc)+'  运行 '+fmtDurMS(je-js);
    if(qL!=null)bars+='<span class="bar queue" style="left:'+qL.toFixed(2)+'%;width:'+Math.max(0.3,qW).toFixed(2)+'%" data-tip="'+esc(tip)+'"></span>';
    if(rL!=null)bars+='<span class="bar run" style="left:'+rL.toFixed(2)+'%;width:'+Math.max(0.3,rW).toFixed(2)+'%" data-tip="'+esc(tip)+'"></span>';
    if(!bars)bars='<span class="missing">时间缺失</span>';
    const jlabel=j.url?'<a class="gjob-label" href="'+esc(j.url)+'" target="_blank" rel="noopener" title="'+esc(j.name)+' (打开 job)" onclick="event.stopPropagation()">'+esc(j.name)+'</a>':'<span class="gjob-label" title="'+esc(j.name)+'">'+esc(j.name)+'</span>';
    rows+='<details class="gjob"><summary>'+jlabel
      +'<div class="gantt-track" style="background:'+gb+'">'+bars+'</div>'
      +'<span class="gjob-dur">排队 '+fmtDurMS(js-jc)+' · 运行 '+fmtDurMS(je-js)+' · '+(j.card_count!=null?('NPU卡时 '+fmt(j.card_hours)):('CPU耗时 '+fmt(j.cpu_hours)))+'</span></summary>'
      +renderSteps(j)+'</details>';
  }});
  let tc='';
  if(r.timing_causes&&r.timing_causes.length){{
    tc='<div class="timing-causes"><h4>Timing Causes</h4><div class="tc-list">';
    r.timing_causes.forEach(c=>{{
      const pct=c.wall?((c.dur/c.wall*100).toFixed(0)+'%'):'-';
      tc+='<div class="tc-item"><span class="tc-kind">'+esc(c.kind)+'</span><span class="tc-subject">'+esc(c.subject)+'</span><span class="tc-dur">'+fmtDurMS(c.dur*1000)+'</span><span class="tc-pct">'+pct+'</span><span class="tc-ev">'+esc(c.evidence)+'</span></div>';
    }});
    tc+='</div></div>';
  }}
  return '<div class="gantt"><div class="gantt-meta">时间轴：'+fmtT(aStart)+' → '+fmtT(aEnd)+'（共 '+((t1-t0)/60000).toFixed(0)+' min）</div>'+ruler+'<div class="gantt-body">'+rows+'</div>'+tc+'</div>';
}}
function renderSteps(j){{
  if(!j.steps.length)return '<p class="muted" style="padding:6px 10px">无 step 数据</p>';
  let h='<div class="steps"><table><thead><tr><th>#</th><th>步骤名称</th><th>类型</th><th>耗时(min)</th><th>状态</th></tr></thead><tbody>';
  j.steps.forEach(s=>{{h+='<tr><td>'+esc(s.n)+'</td><td>'+esc(s.name)+'</td><td>'+esc(s.type)+'</td>'
      +'<td class="num">'+fmt(s.dur)+'</td><td>'+pill(s.conclusion||s.status)+'</td></tr>';}});
  h+='</tbody></table></div>';return h;
}}
function csvCell(v){{v=String(v==null?'':v);return v.includes(',')||v.includes('"')||v.includes('\\n')?'"'+v.replace(/"/g,'""')+'"':v;}}
function exportCSV(ri){{
  const repo=REPOS[ri];const s=DATA.stats&&DATA.stats[repo]||{{}};
  const runs=DATA.all_runs||[];
  const rows=runs.filter(r=>r.repo===repo);
  let csv='';
  // stats header
  csv+='# 统计\\n';
  csv+='NPU总机时,'+csvCell(s.npu_hours)+'\\n';
  csv+='NPU失败机时,'+csvCell(s.npu_failure_hours)+'\\n';
  csv+='CPU总机时,'+csvCell(s.cpu_hours)+'\\n';
  csv+='CPU失败机时,'+csvCell(s.cpu_failure_hours)+'\\n';
  csv+='P50耗时,'+csvCell(s.p50)+'\\n';
  csv+='P90耗时,'+csvCell(s.p90)+'\\n';
  csv+='P50排队,'+csvCell(s.q_p50)+'\\n';
  csv+='P90排队,'+csvCell(s.q_p90)+'\\n';
  csv+='达标率,'+csvCell(s.pass_rate)+'\\n';
  csv+='# run 明细 ('+rows.length+' 条)\\n';
  csv+='代码仓,提交人,Attempt开始,Attempt完成,Workflow,Attempt,触发事件,耗时(min),NPU卡时,CPU耗时,型号卡数,状态,结论,Run URL\\n';
  rows.forEach(r=>{{
    const ms=r.card_models?Object.entries(r.card_models).map(([m,c])=>m+'x'+c).join(' '):'';
    csv+=[r.repo,r.author,r.created,r.updated,r.wf,r.run_attempt,r.event,r.dur,r.card_hours,r.cpu_hours,ms,r.status,r.conclusion,r.url].map(csvCell).join(',')+'\\n';
  }});
  const blob=new Blob(['\uFEFF'+csv],{{type:'text/csv;charset=utf-8'}});
  const a=document.createElement('a');
  a.href=URL.createObjectURL(blob);
  a.download=repo.replace('/','_')+'-'+DATA.from+'_to_'+DATA.to+'.csv';
  a.click();
  URL.revokeObjectURL(a.href);
}}
renderTabs();renderPanels();
</script>
</body></html>'''
    from pathlib import Path as _P
    _P(filepath).write_text(doc, encoding="utf-8")
    print(f"✅ CI 效率报告: {filepath} ({n} runs)", file=sys.stderr)


# ─── Excel 输出 ─────────────────────────────────────────────────────────

def collect_workflow_job_queues(jobs: list[dict], run_map: dict, run_ids: set[int]) -> list[float]:
    """Queue samples from successful jobs, regardless of final workflow conclusion."""
    return [
        queue for queue in (
            _calc_queue_min(job, run_map.get(job["run_id"], {}))
            for job in jobs
            if job["run_id"] in run_ids and job.get("conclusion") == "success"
        ) if queue is not None
    ]


def overview_missing_reason(data: dict, durations: list, queues: list) -> str:
    """Explain every intentionally blank overview metric with source counts."""
    total_runs = data.get("total_run_count", 0)
    success_runs = data.get("success_run_count", 0)
    total_jobs = data.get("total_job_count", 0)
    success_jobs = data.get("success_job_count", 0)
    reasons = []
    if total_runs == 0:
        return "窗口内无 Run，Attempt耗时与排队均无法计算"
    if not durations:
        if success_runs == 0:
            reasons.append(f"总 Run={total_runs}，成功 Run=0，Attempt耗时不计算")
        else:
            threshold = data.get("min_duration", 0)
            reasons.append(f"成功 Run={success_runs}，但无耗时≥{threshold:g}分钟的有效样本")
    if not queues:
        if total_jobs == 0:
            reasons.append("Jobs=0，缺少排队时间源数据")
        elif success_jobs == 0:
            reasons.append(f"Jobs={total_jobs}，成功 Jobs=0，排队不计算")
        else:
            reasons.append(f"成功 Jobs={success_jobs}，但缺少可用 started_at/created_at")
    return "；".join(reasons)


def build_resource_pool_rows(repos_data: dict, date_from: str, date_to: str, pools: dict[str, int]) -> tuple[list[dict], list[dict]]:
    start = datetime.fromisoformat(f"{date_from}T00:00:00+00:00")
    end = datetime.fromisoformat(f"{(datetime.strptime(date_to, '%Y-%m-%d') + timedelta(days=1)).date()}T00:00:00+00:00")
    usage, bounds, hourly = defaultdict(float), {}, defaultdict(float)
    for repo, data in repos_data.items():
        for job in data.get("jobs", []):
            resource = _resource_type_and_cards(job)
            if not resource or resource[0] not in pools or not job.get("started_at") or not job.get("completed_at"):
                continue
            kind, cards = resource
            try:
                left = max(start, datetime.fromisoformat(str(job["started_at"]).replace("Z", "+00:00")))
                right = min(end, datetime.fromisoformat(str(job["completed_at"]).replace("Z", "+00:00")))
            except ValueError:
                continue
            if right <= left:
                continue
            key = (repo, kind)
            usage[key] += (right - left).total_seconds() / 3600 * cards
            old = bounds.get(key)
            bounds[key] = (min(old[0], left), max(old[1], right)) if old else (left, right)
            cursor = left.replace(minute=0, second=0, microsecond=0)
            while cursor < right:
                nxt = cursor + timedelta(hours=1)
                hourly[(cursor.isoformat(), repo)] += max(0, (min(right, nxt) - max(left, cursor)).total_seconds()) / 3600 * cards
                cursor = nxt
    summary = []
    for (repo, kind), hours in sorted(usage.items()):
        first, last = bounds[(repo, kind)]
        active_hours = (last - first).total_seconds() / 3600
        available = pools[kind] * active_hours
        summary.append({"项目": repo, "资源类型": kind, "资源池卡数": pools[kind], "消耗卡时": round(hours, 3), "有效窗口(小时)": round(active_hours, 3), "时间校正后总卡时": round(available, 3), "利用率": round(hours / available, 6) if available else 0})
    timeline = [{"小时": hour, "项目": repo, "消耗卡时": round(hours, 3)} for (hour, repo), hours in sorted(hourly.items())]
    return summary, timeline


def build_overview(overview_data: list[dict]) -> list[dict]:
    """总览页：每个仓库/workflow 一行，展示 Attempt耗时 与 Job 启动前等待（ADR-048）。"""
    rows = []
    for d in overview_data:
        durs = d.get("durations", [])
        queues = d.get("queues", [])
        rows.append({
            "仓库": d["repo"],
            "Workflow": d.get("workflow_file", ""),
            "Workflow显示名": d.get("workflow_name", ""),
            "工作流文件": d.get("workflow_file", ""), "统计范围": d.get("scope", "全部触发"), "触发类型": d.get("event", "全部触发"),
            "资源需求": d.get("resource_requirement", "未识别"),
            "总Run数": d.get("total_run_count", len(durs)),
            "成功Run数": d.get("success_run_count", len(durs)),
            "有效成功Run数": len(durs),
            "成功Run耗时未知": d.get("unknown_success_count", 0),
            "成功Run耗时未达门槛": d.get("below_threshold_success_count", 0),
            "Attempt耗时 P50(分钟)": percentile(durs, 0.5),
            "Attempt耗时 平均(分钟)": safe_div(sum(durs), len(durs)) if durs else None,
            "Attempt耗时 P90(分钟)": percentile(durs, 0.9),
            "排队覆盖率": f"{len(queues)}/{d.get('success_job_count', 0)}",
            "排队 P50(分钟)": percentile(queues, 0.5),
            "排队 平均(分钟)": safe_div(sum(queues), len(queues)) if queues else None,
            "排队 P90(分钟)": percentile(queues, 0.9),
            "空值判断依据": overview_missing_reason(d, durs, queues),
        })
    return rows



def _report_pr_by_run(data: dict) -> dict[int, dict]:
    """Map an in-scope run to its PR metric when the ETL resolved the link."""
    metrics = {metric["id"]: metric for metric in data.get("pr_metrics", [])}
    return {
        (link["run_id"], link.get("run_attempt")): metrics[link["pr_metric_id"]]
        for link in data.get("pr_workflows", [])
        if link.get("pr_metric_id") in metrics
    }


def _management_metrics_rows(pr_count: int, runtime_samples: list[float], job_raw: list[dict], distribution: list[dict]) -> list[dict]:
    """月报管理摘要行；任何空指标都带可核验原因（ADR-009 空值契约）。

    判定口径迁移自原效率技能：达标率>=80 且 >240m 占比<=5 为达标，
    达标率<50 或 >240m 占比>=10 为长尾严重；排队/执行 P90 对比定瓶颈。
    Attempt耗时达标率/分布按成功 attempt 计数（达到有效阈值；ADR-048）；
    排队/执行保持 job 级口径（ADR-009/ADR-048）。
    """
    linked_jobs = [row for row in job_raw if row.get("关联状态") == "matched"]
    queues = [row["queue_minutes"] for row in linked_jobs if row.get("queue_minutes") is not None]
    executions = [row["execution_minutes"] for row in linked_jobs if row.get("execution_minutes") is not None]
    sla = round(sum(1 for value in runtime_samples if value < 60) / len(runtime_samples) * 100, 1) if runtime_samples else None
    severe = next((bucket for bucket in distribution if bucket["bucket"] == ">240m"), None)
    severe_pct = severe["percentage"] if severe and severe.get("percentage") is not None else None
    q_p90, e_p90 = percentile(queues, 0.9), percentile(executions, 0.9)

    def cell(value, reason):
        return {"数值": value if value is not None else "", "说明": reason if value is None else ""}

    rows = [
        {"指标": "统计PR数", **cell(pr_count, "")},
        {"指标": "成功Run数(有效)", "数值": len(runtime_samples), "说明": "成功且 Attempt耗时≥有效阈值的 Run 数"},
        {"指标": "Attempt耗时 达标率(%)", "数值": sla if sla is not None else "",
         "说明": "按成功 attempt 计数" if sla is not None else "按成功 attempt 计数；窗口内无成功 attempt 样本，达标率不计算"},
        {"指标": "Attempt耗时 P50(分钟)", **cell(percentile(runtime_samples, 0.5), "窗口内无成功 attempt 样本")},
        {"指标": "Attempt耗时 P90(分钟)", **cell(percentile(runtime_samples, 0.9), "窗口内无成功 attempt 样本")},
        {"指标": "排队 P90(分钟)", **cell(q_p90, "窗口内无可用 Job 排队样本")},
        {"指标": "执行 P90(分钟)", **cell(e_p90, "窗口内无可用 Job 执行样本")},
        {"指标": ">240m 长尾占比(%)", "数值": severe_pct if severe_pct is not None else "",
         "说明": "按成功 attempt 计数" if severe_pct is not None else "窗口内无有效成功 attempt 样本，占比不计算"},
    ]

    if sla is None:
        health, health_note = "无法判定", "窗口内无成功 attempt 样本"
    elif sla >= 80 and severe_pct is not None and severe_pct <= 5:
        health, health_note = "达标", ""
    elif sla < 50 or (severe_pct is not None and severe_pct >= 10):
        health, health_note = "长尾严重", ""
    else:
        health, health_note = "不达标", ""
    bottleneck = ""
    if q_p90 is not None or e_p90 is not None:
        bottleneck = "排队" if (q_p90 or 0) >= (e_p90 or 0) else "执行"
    rows.append({"指标": "月度判定", "数值": health,
                 "说明": f"主要矛盾在{bottleneck}阶段" if bottleneck else health_note})

    anomalies = []
    if sla is not None and sla < 80:
        anomalies.append(f"Attempt耗时达标率仅 {sla}%，低于 60 分钟目标")
    if severe_pct is not None and severe_pct >= 10:
        anomalies.append(f">240 分钟长尾占比达到 {severe_pct}%，长尾问题明显")
    if q_p90 is not None and q_p90 >= 30:
        anomalies.append(f"排队耗时 P90 为 {q_p90} 分钟，runner 等待已影响体验")
    if e_p90 is not None and e_p90 >= 120:
        anomalies.append(f"CI 执行时长 P90 为 {e_p90} 分钟，主要瓶颈仍在执行阶段")
    rows.extend({"指标": "异常", "数值": "", "说明": finding} for finding in anomalies)

    rows.extend({"指标": f"全部触发 Attempt耗时分布 {bucket['bucket']}", "数值": bucket["run_count"],
                 "说明": f"{bucket['percentage']}%" if bucket["percentage"] is not None else ""} for bucket in distribution)
    return rows


def build_report_mode_data(repos_data: dict[str, dict], configured_entries: dict[str, list[dict]] | None = None, min_duration: float = 5.0) -> dict[str, list[dict]]:
    """Build monthly/daily report views exclusively from the existing query result.

    Raw appendix rows deliberately start from runs (rather than PR links), so every
    collected execution in the selected window remains traceable, including push
    and scheduled workflows that do not have a PR artifact.
    """
    workflow_raw, job_raw, step_raw = [], [], []
    configured_entries = configured_entries or {}
    for repo, data in repos_data.items():
        static_resources_by_workflow = {
            entry["name"].lower(): entry["static_resources"]
            for entry in configured_entries.get(repo, [])
            if entry.get("name") and entry.get("static_resources")
        }
        pr_by_run = _report_pr_by_run(data)
        matched_jobs, matched_steps = set(), set()
        jobs_by_run, steps_by_job = defaultdict(list), defaultdict(list)
        raw_jobs = data.get("raw_jobs", data.get("jobs", []))
        raw_steps = data.get("raw_steps", data.get("steps", []))
        linked_job_ids = {id(job) for job in data.get("jobs", [])} if "raw_jobs" in data else None
        linked_step_ids = {id(step) for step in data.get("steps", [])} if "raw_steps" in data else None
        for job in raw_jobs:
            jobs_by_run[(job["run_id"], job.get("run_attempt"))].append(job)
        for step in raw_steps:
            steps_by_job[(step.get("run_id"), step.get("run_attempt"), step["job_id"])].append(step)

        for run in data.get("runs", []):
            key = (run["id"], run.get("run_attempt"))
            _, workflow_file, workflow_name, scope = workflow_group_key(run, repo, configured_entries.get(repo, []))
            pr = pr_by_run.get(key, {})
            jobs = jobs_by_run.get(key, [])
            if linked_job_ids is not None:
                jobs = [job for job in jobs if id(job) in linked_job_ids]
            queues = [_calc_queue_min(job, run) for job in jobs]
            queues = [value for value in queues if value is not None]
            workflow_raw.append({
                "repository": repo, "pr_number": pr.get("pr_number"), "pr_title": pr.get("title", ""),
                "pr_url": pr.get("html_url", ""), "pr_created_at": pr.get("created_at", ""),
                "pr_merged_at": pr.get("merged_at", ""), "workflow_run_id": run["id"],
                "workflow_name": workflow_name, "workflow_file": workflow_file, "scope": cohort_label(scope), "workflow_status": run.get("status", ""),
                "workflow_conclusion": run.get("conclusion", ""), "branch": run.get("head_branch", ""),
                "head_sha": run.get("head_sha", ""), "event": run.get("event", ""),
                "created_at": run.get("created_at", ""), "completed_at": run.get("updated_at", ""),
                "attempt_runtime_minutes": sec_to_min(run.get("attempt_runtime_seconds")),
                "run_attempt": run.get("run_attempt"),
                "timing_source": run.get("timing_source", ""),
                "attempt_started_at": run.get("attempt_started_at"),
                "attempt_completed_at": run.get("attempt_completed_at"),
                "max_job_queue_minutes": max(queues) if queues else None, "workflow_url": run.get("html_url", ""),
            })
            for job in jobs:
                matched_jobs.add(id(job))
                queue = _calc_queue_min(job, run)
                job_raw.append({
                    "关联状态": "matched",
                    "repository": repo, "pr_number": pr.get("pr_number"), "pr_title": pr.get("title", ""),
                    "pr_url": pr.get("html_url", ""), "workflow_run_id": run["id"],
                    "workflow_name": workflow_name, "workflow_file": workflow_file, "scope": cohort_label(scope), "run_attempt": run.get("run_attempt"), "branch": run.get("head_branch", ""),
                    "head_sha": run.get("head_sha", ""), "event": run.get("event", ""), "job_id": job["id"],
                    "job_name": job.get("name", ""), "job_status": job.get("status", ""),
                    "job_conclusion": job.get("conclusion", ""), "runner_labels": ", ".join(job.get("labels", [])),
                    "resource_requirement": workflow_resource_summary(
                        [job], static_resources_by_workflow.get(str(run.get("name", "")).lower())
                    ), "created_at": job.get("created_at", ""),
                    "started_at": job.get("started_at", ""), "completed_at": job.get("completed_at", ""),
                    "queue_minutes": queue, "execution_minutes": sec_to_min(job.get("duration_seconds")),
                    "html_url": job.get("html_url", ""),
                })
                matching_steps = steps_by_job.get((run["id"], run.get("run_attempt"), job["id"]), [])
                if linked_step_ids is not None:
                    matching_steps = [step for step in matching_steps if id(step) in linked_step_ids]
                for index, step in enumerate(matching_steps, 1):
                    matched_steps.add(id(step))
                    step_raw.append({
                        "关联状态": "matched",
                        "repository": repo, "pr_number": pr.get("pr_number"), "workflow_run_id": run["id"],
                        "workflow_name": workflow_name, "workflow_file": workflow_file, "scope": cohort_label(scope), "event": run.get("event", ""), "run_attempt": run.get("run_attempt"), "job_id": job["id"], "job_name": job.get("name", ""),
                        "step_number": step.get("number"), "step_name": step.get("name", ""),
                        "step_status": step.get("status", ""), "step_conclusion": step.get("conclusion", ""),
                        "started_at": step.get("started_at", ""), "completed_at": step.get("completed_at", ""),
                        "execution_minutes": sec_to_min(step.get("duration_seconds")), "raw_step_index": index,
                        "step_timing_missing": step.get("duration_seconds") is None,
                    })

        for job in raw_jobs:
            if id(job) not in matched_jobs:
                job_raw.append({"关联状态": "unmatched_parent_only", "repository": repo,
                                "workflow_run_id": job.get("run_id"), "run_attempt": job.get("run_attempt"),
                                "job_id": job.get("id"), "job_name": job.get("name", ""),
                                "job_status": job.get("status", ""), "job_conclusion": job.get("conclusion", ""),
                                "runner_labels": ", ".join(job.get("labels") or []),
                                "created_at": job.get("created_at"), "started_at": job.get("started_at"),
                                "completed_at": job.get("completed_at"), "queue_minutes": _calc_queue_min(job, {}),
                                "execution_minutes": sec_to_min(job.get("duration_seconds")), "html_url": job.get("html_url", "")})
        for step in raw_steps:
            if id(step) not in matched_steps:
                step_raw.append({"关联状态": "unmatched_parent_only", "repository": repo,
                                 "workflow_run_id": step.get("run_id"), "run_attempt": step.get("run_attempt"),
                                 "job_id": step.get("job_id"), "step_number": step.get("number"),
                                 "step_name": step.get("name", ""), "step_status": step.get("status", ""),
                                 "step_conclusion": step.get("conclusion", ""), "started_at": step.get("started_at"),
                                 "completed_at": step.get("completed_at"), "execution_minutes": sec_to_min(step.get("duration_seconds")),
                                 "step_timing_missing": step.get("duration_seconds") is None})

    # Excel derives headers from the first row; preserve every raw field even if the first row is unmatched.
    for rows in (job_raw, step_raw):
        keys = list(dict.fromkeys(key for row in rows for key in row))
        for row in rows:
            for key in keys:
                row.setdefault(key, None)

    def rank(rows, keys, value_key):
        grouped = defaultdict(list)
        for row in rows:
            if row.get("关联状态") == "unmatched_parent_only":
                continue
            grouped[tuple(row.get(key, "") for key in keys)].append(row.get(value_key))
        result = []
        for key, candidates in grouped.items():
            values = [v for v in candidates if v is not None]
            average = sum(values) / len(values) if values else None
            maximum = max(values) if values else None
            result.append(dict(zip(keys, key)) | {
                "run_count": len(candidates), "timing_coverage": f"{len(values)}/{len(candidates)}",
                "max_runtime_minutes": round(maximum, 3) if values else None,
                "avg_runtime_minutes": round(average, 3) if values else None,
                "total_runtime_minutes": round(sum(values), 3) if values else None,
                "drag_type": "高频拖慢项" if len(values) >= 3 and average >= 30 else ("偶发长尾" if values and len(values) <= 2 and maximum >= 60 else "需要观察")})
        return result

    workflow_rank = rank(workflow_raw, ["repository", "workflow_name", "workflow_file", "scope"], "attempt_runtime_minutes")
    workflow_classification = {}
    for repo, data in repos_data.items():
        for row in analyze_workflow_stats(data.get("runs", []), data.get("jobs", []), repo=repo, workflows=configured_entries.get(repo, [])):
            workflow_classification[(repo, row["工作流"], row["工作流文件"], row["统计范围"])] = row
    for row in workflow_rank:
        classification = workflow_classification[(row["repository"], row["workflow_name"], row["workflow_file"], row["scope"])]
        row["编排型Workflow(是/否)"] = classification["编排型Workflow(是/否)"]
        row["执行Attempt覆盖"] = classification["执行Attempt覆盖"]
    job_rank = rank([row for row in job_raw if row.get("关联状态") == "matched"], ["repository", "workflow_name", "workflow_file", "scope", "job_name"], "execution_minutes")
    step_rank = rank([row for row in step_raw if row.get("关联状态") == "matched"], ["repository", "workflow_name", "workflow_file", "scope", "job_name", "step_name"], "execution_minutes")
    for rows in (workflow_rank, job_rank, step_rank):
        rows.sort(key=lambda row: (row["total_runtime_minutes"] if row["total_runtime_minutes"] is not None else -1, row["max_runtime_minutes"] if row["max_runtime_minutes"] is not None else -1), reverse=True)

    # Attempt-duration distribution (ADR-048): independent attempt samples,
    # success + validity-thresholded; PR-side envelope stays separate (ADR-020).
    eligible = [run for data in repos_data.values() for run in data.get("runs", [])
                if run.get("conclusion") == "success"]
    known = [d for run in eligible for d in [sec_to_min(run.get("attempt_runtime_seconds"))] if d is not None]
    runtime_samples = [d for d in known if d >= min_duration]
    nightly_eligible = [run for repo, data in repos_data.items() for run in data.get("runs", [])
                        if workflow_group_key(run, repo, configured_entries.get(repo, []))[3] == "schedule"
                        and run.get("conclusion") == "success"]
    nightly_known = [d for run in nightly_eligible for d in [sec_to_min(run.get("attempt_runtime_seconds"))] if d is not None]
    nightly_samples = [d for d in nightly_known if d >= min_duration]
    pr_count = sum(len(data.get("pr_metrics", [])) for data in repos_data.values())

    buckets = [("<60m", lambda value: value < 60), ("60-120m", lambda value: 60 <= value < 120),
               ("120-240m", lambda value: 120 <= value < 240), (">240m", lambda value: value >= 240)]
    distribution = []
    for label, predicate in buckets:
        matched = [value for value in runtime_samples if predicate(value)]
        distribution.append({"bucket": label, "run_count": len(matched),
                             "percentage": round(safe_div(len(matched) * 100, len(runtime_samples)), 1) if runtime_samples else None})
    coverage_rows = [
        {"指标": "Attempt耗时覆盖", "数值": f"{len(runtime_samples)}/{len(eligible)}",
         "说明": f"成功 attempt；门槛≥{min_duration:g}分钟；未达门槛 {len(known) - len(runtime_samples)}，未知 {len(eligible) - len(known)}；按父 run 日期选窗"},
    ]
    coverage_rows.append({"指标": "定时 Nightly Attempt耗时覆盖", "数值": f"{len(nightly_samples)}/{len(nightly_eligible)}", "说明": f"成功 attempt；门槛≥{min_duration:g}分钟；未达门槛 {len(nightly_known) - len(nightly_samples)}，未知 {len(nightly_eligible) - len(nightly_known)}"})
    for label, predicate in buckets:
        count = sum(predicate(value) for value in nightly_samples)
        coverage_rows.append({"指标": f"定时 Nightly Attempt耗时分布 {label}", "数值": count,
                              "说明": f"{round(count * 100 / len(nightly_samples), 1)}%" if nightly_samples else "无达标样本，不计算占比"})
    coverage_rows.append({"指标": "执行分类口径", "数值": f"Job Runtime ≥{EXECUTION_JOB_MIN_SECONDS}秒",
                          "说明": "执行Attempt至少含一个执行Job；有Job执行及有效执行Runtime包含任意Job，与执行Attempt口径不同；仓库标记按所有Workflow的attempt合并计算。"})
    for (repo, workflow, filename, scope), row in workflow_classification.items():
        coverage_rows.append({"指标": f"{repo} / {workflow} / {filename} / {scope} 执行Attempt覆盖",
                              "数值": row["执行Attempt覆盖"],
                              "说明": f"编排型Workflow：{row['编排型Workflow(是/否)']}；分母包含未知和编排attempt"})
    return {"Workflow Raw": workflow_raw, "Job Raw": job_raw, "Step Raw": step_raw,
            "Attempt Duration Distribution": distribution, "Workflow Drag Ranking": workflow_rank,
            "Longest Job Summary": job_rank, "Step Hotspots": step_rank,
            "Management Metrics": coverage_rows + _management_metrics_rows(pr_count, runtime_samples, job_raw, distribution)}


def build_report_mode_sheets(repos_data: dict[str, dict], report_mode: str, configured_entries: dict[str, list[dict]] | None = None, min_duration: float = 5.0) -> dict[str, list[dict]]:
    """Presentation-only views; timing calculations remain the ADR-009 query contract."""
    data = build_report_mode_data(repos_data, configured_entries, min_duration)
    common = {name: data[name] or [{"说明": "窗口内无可用数据；原始附录仍保留。"}]
              for name in ("Workflow Drag Ranking", "Longest Job Summary", "Step Hotspots")}
    raw = {name: data[name] or [{"说明": "窗口内无原始记录。"}]
           for name in ("Workflow Raw", "Job Raw", "Step Raw")}
    if report_mode == "monthly_summary":
        return {"Management Summary": data["Management Metrics"], "Diagnostic Appendix": common["Workflow Drag Ranking"],
                "Longest Job Summary": common["Longest Job Summary"], "Step Hotspots": common["Step Hotspots"]} | raw
    # Daily mode begins with actionable, run-count-aware hotspots.
    current = data["Workflow Drag Ranking"] + data["Longest Job Summary"] + data["Step Hotspots"]
    if current:
        keys = list(dict.fromkeys(key for row in current for key in row))
        current = [{key: row.get(key) for key in keys} for row in current]
    return {"Current Problems": current or [{"说明": "窗口内无当前问题。"}], "Daily Drill-down": common["Workflow Drag Ranking"],
            "Longest Job Summary": common["Longest Job Summary"], "Step Hotspots": common["Step Hotspots"]} | raw

def write_excel(filepath: str, sheets: dict[str, list[dict]]):
    try:
        import openpyxl
        from openpyxl.comments import Comment
        from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
        from openpyxl.utils import get_column_letter
    except ImportError:
        print("  ⚠ openpyxl 未安装，跳过 Excel 输出")
        print("    安装: pip install openpyxl")
        return

    wb = openpyxl.Workbook()
    body_font = Font(name="Arial", size=11)
    header_fill = PatternFill(start_color="4472C4", end_color="4472C4", fill_type="solid")
    header_font = Font(name="Arial", bold=True, size=11, color="FFFFFF")
    alt_fill = PatternFill(start_color="D9E2F3", end_color="D9E2F3", fill_type="solid")
    thin_border = Border(
        left=Side(style="thin"), right=Side(style="thin"),
        top=Side(style="thin"), bottom=Side(style="thin"),
    )

    overview_comments = {
        "仓库": "GitHub 仓库，格式为 owner/repo。",
        "Workflow": "工作流文件名；未配置或不可得时为空。",
        "Workflow显示名": "报告配置中的工作流显示名称。",
        "资源需求": "当前窗口的最大单次 Run 资源需求；窗口无 Job 时使用最近采集的 runner label，仅用于识别，不计入卡时。",
        "加速卡机时": "已完成 Job 运行时长 × 已知正数加速卡数量（小时）；沿用现有 A3 双 die 折算物理卡规则。与 CPU 核时不可相加；资源子行已包含在仓库小计中，不可重复相加。零表示已知样本的零机时，不代表未知样本成本为零。",
        "CPU核时": "已完成 CPU Job 运行时长 × runner label 明示的正数 CPU 核数（小时）；独立于加速卡机时，不可混合相加或称为加速卡机时。",
        "未知成本样本": "已完成 Job 缺少有效运行时间或已知正数资源数量的样本数；不猜测为 1 台，不计入机时/核时小计。",
        "无效时间样本": "已完成 Job 的开始/完成时间缺失、格式错误或运行时长为负的样本数；包含在未知成本样本中。",
        "非终态样本": "状态不是 completed 的 Job 数；不计入正式机时/核时。小计基于当前窗口所选 runs 的 Job，不使用历史资源提示。",
        "总Run数": "统计窗口内匹配该工作流的全部 Run 数。",
        "成功Run数": "结论为 success 的 Run 数。",
        "有效成功Run数": "结论为 success 且 Attempt耗时≥5 分钟的 Run 数；单位为 Run（attempt），用于 Attempt耗时统计。",
        "Attempt耗时 P50(分钟)": "有效成功 attempt 的耗时中位数（run_started_at → 完成）。",
        "Attempt耗时 平均(分钟)": "有效成功 attempt 的平均耗时。",
        "Attempt耗时 P90(分钟)": "有效成功 attempt 的耗时 P90。",
        "排队 P50(分钟)": "Job 从创建到启动的排队时长中位数。",
        "排队 平均(分钟)": "Job 从创建到启动的平均排队时长。",
        "排队 P90(分钟)": "Job 从创建到启动的排队时长 P90。",
        "空值判断依据": "Attempt耗时或排队为空时，对应的可核验原因。",
    }
    for sheet_name, rows in sheets.items():
        if not rows:
            continue
        ws = wb.create_sheet(title=sheet_name[:31])
        headers = list(rows[0].keys())

        for ci, h in enumerate(headers, 1):
            cell = ws.cell(row=1, column=ci, value=h)
            cell.font = header_font
            cell.fill = header_fill
            cell.alignment = Alignment(horizontal="center", wrap_text=True)
            cell.border = thin_border
            if sheet_name in {"总览", "仓库机时"} and h in overview_comments:
                cell.comment = Comment(overview_comments[h], "Action Insight")

        for ri, row_data in enumerate(rows, 2):
            for ci, h in enumerate(headers, 1):
                cell = ws.cell(row=ri, column=ci, value=row_data.get(h))
                cell.font = body_font
                cell.border = thin_border
                if ri % 2 == 0:
                    cell.fill = alt_fill

        for ci in range(1, len(headers) + 1):
            max_len = len(str(headers[ci - 1]))
            for row in range(2, min(len(rows) + 2, 100)):
                val = ws.cell(row=row, column=ci).value
                if val:
                    max_len = max(max_len, min(len(str(val)), 50))
            ws.column_dimensions[get_column_letter(ci)].width = min(max_len + 4, 55)

    if "资源池利用率" in wb.sheetnames:
        from openpyxl.chart import PieChart, Reference
        ws = wb["资源池利用率"]
        chart = PieChart()
        chart.title = "项目/资源消耗卡时"
        chart.add_data(Reference(ws, min_col=4, min_row=1, max_row=ws.max_row), titles_from_data=True)
        chart.set_categories(Reference(ws, min_col=1, min_row=2, max_row=ws.max_row))
        chart.height, chart.width = 8, 14
        ws.add_chart(chart, "I2")

    if "Sheet" in wb.sheetnames:
        del wb["Sheet"]

    wb.save(filepath)
    print(f"  ✅ 已保存: {filepath}")


# ─── 终端输出 ──────────────────────────────────────────────────────────

def print_summary(repos_data: dict[str, dict], configured_entries=None):
    for repo_name, data in repos_data.items():
        runs = data.get("runs", [])
        jobs = data.get("jobs", [])
        pr_metrics = data.get("pr_metrics", [])

        conclusions = defaultdict(int)
        for j in jobs:
            conclusions[j.get("conclusion") or "unknown"] += 1
        total = len(jobs)

        job_durs = [float(j["duration_seconds"]) for j in jobs if j.get("duration_seconds") is not None]
        run_map = {r["id"]: r for r in runs}
        job_queues = [v for v in (_calc_queue_min(j, run_map.get(j["run_id"], {})) for j in jobs) if v is not None]
        # ponytail: print_summary 用秒展示，转回秒
        job_queues = [v * 60 for v in job_queues]

        print(f"\n{'='*60}")
        print(f"📊 {repo_name}（全部触发）")
        print(f"{'='*60}")
        print(f"  Runs:          {len(runs)}")
        print(f"  Jobs:          {total}")
        print(f"  PRs:           {len(pr_metrics)}")
        if total:
            print(f"  Job 成功率:    {conclusions.get('success', 0)}/{total} ({round(conclusions['success']/total*100, 1)}%)")
            print(f"  Job 失败率:    {conclusions.get('failure', 0)}/{total} ({round(conclusions.get('failure',0)/total*100, 1)}%)")
        if job_durs:
            avg_dur = sum(job_durs)/len(job_durs)
            print(f"  Job 平均耗时:  {avg_dur/60:.1f} 分钟")
            print(f"  Job P50 耗时:  {percentile(job_durs, 0.5)/60:.1f} 分钟")
            print(f"  Job P90 耗时:  {percentile(job_durs, 0.9)/60:.1f} 分钟")
        if job_queues:
            avg_q = sum(job_queues)/len(job_queues)
            print(f"  平均排队:      {avg_q/60:.1f} 分钟")
            print(f"  P90 排队:      {percentile(job_queues, 0.9)/60:.1f} 分钟")

        # Top 5 slowest jobs
        if job_durs:
            sorted_jobs = sorted(jobs, key=lambda j: float(j.get("duration_seconds", 0) or 0), reverse=True)[:5]
            print(f"\n  最慢的 5 个 Job:")
            for j in sorted_jobs:
                d = float(j.get("duration_seconds", 0) or 0) / 60
                print(f"    {j['name']}: {d:.1f} 分钟")

        # Top 5 workflows by run count
        wf_counts = defaultdict(int)
        for r in runs:
            wf_counts[workflow_group_key(r, repo_name, (configured_entries or {}).get(repo_name, []))] += 1
        print(f"\n  最频繁的 5 个 Workflow:")
        for (_, file, name, scope), cnt in sorted(wf_counts.items(), key=lambda x: -x[1])[:5]:
            print(f"    {name} / {file} / {cohort_label(scope)}: {cnt} 次")


# ─── 主流程 ─────────────────────────────────────────────────────────────

def fetch_all_for_repo(client: PostgresClient, repo_id: int, date_from: str, date_to: str, skip_steps: bool = False, step_run_ids: set[int] | None = None, workflow_patterns: list[str] | None = None, workflow_files: list[str] | None = None):
    """Fetch all data for a single repo.

    传入 workflow_patterns 时，runs 在 DB 层按工作流名过滤；传入 workflow_files 时
    按 repos.yaml 文件名过滤（workflow_file/workflow_path 列）；PR 链接/指标收窄到
    只保留命中过该工作流的 PR，保证各 sheet 口径一致。
    """
    runs = fetch_runs(client, [repo_id], date_from, date_to, workflow_patterns, workflow_files)
    if not runs:
        return {"runs": [], "jobs": [], "steps": [], "pr_metrics": [], "pr_workflows": []}

    run_ids = [r["id"] for r in runs]
    raw_jobs = fetch_jobs(client, run_ids)
    run_keys = {(r["id"], r.get("run_attempt")) for r in runs}
    jobs = [j for j in raw_jobs if (j["run_id"], j.get("run_attempt")) in run_keys]
    selected_raw_jobs = [j for j in raw_jobs if step_run_ids is None or j["run_id"] in step_run_ids]
    raw_steps = [] if skip_steps else fetch_steps(client, [j["id"] for j in selected_raw_jobs])
    job_keys = {(j["run_id"], j.get("run_attempt"), j["id"]) for j in jobs
                if step_run_ids is None or j["run_id"] in step_run_ids}
    steps = [s for s in raw_steps if (s.get("run_id"), s.get("run_attempt"), s["job_id"]) in job_keys]

    pr_metrics = fetch_pr_metrics(client, [repo_id], date_from, date_to)
    pr_ids = [pm["id"] for pm in pr_metrics]
    # Fix 2.3: 将 run_id 过滤下推到 SQL 层，避免 Python 端冗余过滤大量数据
    run_id_filter = set(run_ids) if workflow_patterns or workflow_files else None
    pr_workflows = fetch_pr_workflows(client, pr_ids, run_id_filter=run_id_filter)

    if workflow_patterns:
        kept_pr_ids = {pw["pr_metric_id"] for pw in pr_workflows}
        pr_metrics = [pm for pm in pr_metrics if pm["id"] in kept_pr_ids]

    return {
        "runs": runs,
        "jobs": jobs,
        "steps": steps,
        "raw_jobs": raw_jobs,
        "raw_steps": raw_steps,
        "pr_metrics": pr_metrics,
        "pr_workflows": pr_workflows,
    }


def main():
    parser = argparse.ArgumentParser(description="CI 效率分析报告生成器")
    parser.add_argument("--repo", action="append", help="仓库名 owner/repo（可多次指定）")
    parser.add_argument("--from", dest="date_from", help="起始日期 YYYY-MM-DD")
    parser.add_argument("--to", dest="date_to", help="结束日期 YYYY-MM-DD")
    parser.add_argument("--list-repos", action="store_true", help="列出所有可用仓库")
    parser.add_argument("--step-names", help="Step 分类映射 JSON 文件路径")
    parser.add_argument("--workflow", action="append", help="只统计指定工作流（名称精确匹配、不区分大小写；可多次指定）")
    parser.add_argument("--no-excel", action="store_true", help="跳过 Excel 输出")
    parser.add_argument("--skip-steps", action="store_true", help="跳过 steps 数据（加速查询）")
    parser.add_argument("--output", "-o", help="输出 Excel 文件路径（默认自动生成）")
    parser.add_argument("--config", default=str(DEFAULT_CONFIG), help="统一仓库/workflow 配置（默认 etl/repos.yaml）")

    parser.add_argument("--pg-url", help="PostgreSQL 连接串；默认读取 PG_DATABASE_URL")
    parser.add_argument("--success-only", action="store_true", help="job/workflow 耗时统计只算 conclusion=success 的样本（目的2 口径，ADR-005）")
    parser.add_argument("--min-duration", type=float, default=5, help="耗时下限(分钟)：低于此值的 run/job/step 不计入统计(avg/p50/p90)与关键路径，默认 5")
    parser.add_argument("--insights", action="store_true", help="额外输出 HTML 洞察报告（Top 问题+证据，ADR-005）")
    parser.add_argument("--report-mode", choices=["monthly_summary", "daily_diagnostic"], help="单一报告出口的管理月报或每日诊断模式")
    parser.add_argument("--no-drilldown", action="store_true", help="跳过下钻 HTML 报告（默认生成：>阈值分钟 run 列表 → job 条形图 → step 明细，ADR-009）")
    parser.add_argument("--drilldown-min", type=float, default=60, help="下钻报告的 run 耗时阈值(分钟)，默认 60")
    # 配置文件用于批量项目对比；--repo 可用于临时选择单个或多个仓库。
    args = parser.parse_args()

    import os
    env = load_env(ENV_FILE)
    pg_url = args.pg_url or os.getenv("PG_DATABASE_URL") or env.get("PG_DATABASE_URL") or DEFAULT_PG_URL
    client = PostgresClient(pg_url)
    all_repos = get_repo_ids(client)

    def _resolve(repo_name: str):
        if repo_name not in all_repos:
            print(f"⚠ 仓库 {repo_name} 不在本地 PostgreSQL 中")
            sys.exit(1)
        return client, all_repos[repo_name]

    # Load step names map
    step_names_path = Path(args.step_names) if args.step_names else DEFAULT_STEP_NAMES
    step_names_map = {}
    if step_names_path.exists():
        with open(step_names_path) as f:
            step_names_map = json.load(f)
        print(f"📂 加载 step 分类: {step_names_path} ({len(step_names_map)} 条映射)")

    # List repos mode
    if args.list_repos:
        print(f"\n📋 可用仓库 (共 {len(all_repos)} 个):")
        for name, rid in sorted(all_repos.items(), key=lambda x: x[1]):
            print(f"  {rid:>5}: {name}")
        return

    configured_entries = parse_config_entries(args.config) if Path(args.config).exists() else {}
    resource_pools = parse_resource_pools(args.config) if Path(args.config).exists() else {}
    configured_workflows = {
        repo: [workflow["name"] for workflow in workflows]
        for repo, workflows in configured_entries.items()
    }
    if args.repo:
        repo_names = args.repo
    else:
        missing = [name for name in configured_workflows if name not in all_repos]
        if missing:
            print(f"⚠ 配置中的仓库尚无本地数据，跳过: {', '.join(missing)}")
        repo_names = [name for name in configured_workflows if name in all_repos]
    if not repo_names:
        print(f"❌ 配置仓库均无本地数据: {args.config}")
        sys.exit(1)

    # Date range
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    date_from = args.date_from or (datetime.now(timezone.utc) - timedelta(days=DEFAULT_DAYS)).strftime("%Y-%m-%d")
    date_to = args.date_to or today
    try:
        start = datetime.strptime(date_from, "%Y-%m-%d")
        end = datetime.strptime(date_to, "%Y-%m-%d")
    except ValueError:
        parser.error("--from/--to 必须是 YYYY-MM-DD")
    if start > end:
        parser.error("--from 不能晚于 --to")
    print(f"\n📅 时间范围: {date_from} → {date_to}")
    print(f"📦 仓库: {', '.join(repo_names)}")
    if args.workflow:
        print(f"🔍 工作流过滤: {', '.join(args.workflow)}")
    if configured_workflows and not args.workflow:
        print(f"🔍 配置 workflow 过滤: {configured_workflows}")

    # Fetch data：一个只读 PostgreSQL 连接配置服务所有仓库。
    repos_data = {}
    overview_data = []
    active_entries_by_repo = {}
    wanted_workflows = {name.lower() for name in args.workflow} if args.workflow else None
    for repo_name in repo_names:
        client, repo_id = _resolve(repo_name)
        entries = configured_entries.get(repo_name, [])
        wf_patterns = args.workflow or [w["name"] for w in entries if not w.get("file")] or None
        wf_files = None if args.workflow else ([w["file"] for w in entries if w.get("file")] or None)
        selected = args.workflow or [w["name"] for w in entries]
        print(f"\n⏳ 获取 {repo_name} (id={repo_id}) 数据..." + (f" workflow={selected}" if selected else ""))
        # Terminal-only output has no consumer for step rows. Drill-down only
        # needs steps belonging to slow runs, not the complete range.
        no_step_consumer = args.no_excel and args.no_drilldown and not args.insights
        step_run_ids = None
        if not no_step_consumer and args.no_excel and not args.insights:
            preview_runs = fetch_runs(client, [repo_id], date_from, date_to, wf_patterns, wf_files)
            step_run_ids = {r["id"] for r in preview_runs if sec_to_min(r.get("attempt_runtime_seconds")) is not None and sec_to_min(r.get("attempt_runtime_seconds")) >= args.drilldown_min}
        data = fetch_all_for_repo(
            client, repo_id, date_from, date_to,
            skip_steps=args.skip_steps or no_step_consumer,
            step_run_ids=step_run_ids,
            workflow_patterns=wf_patterns,
            workflow_files=wf_files,
        )
        normalize_configured_workflows(data["runs"], entries)
        data["resource_hints"] = fetch_recent_resource_jobs(client, repo_id, entries)
        repos_data[repo_name] = data
        print(f"  ✅ Runs: {len(data['runs'])}, Jobs: {len(data['jobs'])}, "
              f"Steps: {len(data['steps'])}, PRs: {len(data['pr_metrics'])}")
        if wanted_workflows:
            fetched_files = {r.get("workflow_file") for r in data["runs"] if r.get("workflow_file")}
            active_entries = [w for w in entries
                              if w.get("name", "").lower() in wanted_workflows
                              or (w.get("file") and w["file"] in fetched_files)]
        else:
            active_entries = entries
        active_entries_by_repo[repo_name] = active_entries
        # Preserve file and attempt identities when computing each cohort.
        groups = defaultdict(list)
        for run in data["runs"]:
            groups[workflow_group_key(run, repo_name, active_entries)].append(run)
        for entry in active_entries:
            if entry.get("comparison_name") == "Nightly" and entry.get("file"):
                groups[workflow_group_key({"workflow_file": entry["file"], "event": "schedule"}, repo_name, active_entries)]
            elif entry.get("comparison_name") != "Nightly" and entry.get("name"):
                entry_file = entry.get("file") or ""
                exists = any(key[2] == entry["name"] and (not entry_file or key[1] == entry_file) for key in groups)
                if not exists:
                    groups[workflow_group_key({"workflow_file": entry_file, "name": entry["name"]}, repo_name, active_entries)]
        if wanted_workflows:
            existing_names = {key[2].lower() for key in groups}
            configured_selected = {w.get("name", "").lower() for w in active_entries}
            for workflow_name in args.workflow:
                if workflow_name.lower() not in existing_names and workflow_name.lower() not in configured_selected:
                    groups[workflow_group_key({"name": workflow_name}, repo_name, active_entries)]
        for (_, workflow_file, workflow_name, scope), workflow_runs in groups.items():
            keys = {(r["id"], r.get("run_attempt")) for r in workflow_runs}
            workflow_jobs = [j for j in data["jobs"] if (j["run_id"], j.get("run_attempt")) in keys]
            successful_jobs = [j for j in workflow_jobs if j.get("conclusion") == "success"]
            run_durs = [d for r in workflow_runs if r.get("conclusion") == "success"
                        for d in [sec_to_min(r.get("attempt_runtime_seconds"))] if d is not None and d >= args.min_duration]
            job_queues = [q for j in successful_jobs for q in [_calc_queue_min(j)] if q is not None]
            static_resources = next((e.get("static_resources") for e in active_entries if e.get("file") == workflow_file), None)
            overview_data.append({
                "repo": repo_name, "workflow_file": workflow_file, "workflow_name": workflow_name,
                "scope": cohort_label(scope), "event": scope,
                "resource_requirement": workflow_resource_summary(workflow_jobs or data.get("resource_hints", {}).get(workflow_name, []), static_resources),
                "total_run_count": len(workflow_runs),
                "success_run_count": sum(r.get("conclusion") == "success" for r in workflow_runs),
                "unknown_success_count": sum(r.get("conclusion") == "success" and sec_to_min(r.get("attempt_runtime_seconds")) is None for r in workflow_runs),
                "below_threshold_success_count": sum(r.get("conclusion") == "success" and sec_to_min(r.get("attempt_runtime_seconds")) is not None and sec_to_min(r.get("attempt_runtime_seconds")) < args.min_duration for r in workflow_runs),
                "total_job_count": len(workflow_jobs), "success_job_count": len(successful_jobs),
                "min_duration": args.min_duration, "durations": run_durs, "queues": job_queues,
            })

    if not any(d["runs"] for d in repos_data.values()):
        print("\n⚠ 指定时间范围内没有数据")
        return

    # Terminal summary
    print_summary(repos_data, active_entries_by_repo)

    # Build analysis sheets
    sheets = {}

    # 总览页
    if overview_data:
        sheets["总览"] = build_overview(overview_data)

    # Repository-level resource-weighted machine hours with one child row per resource.
    sheets["仓库机时"] = build_machine_hours_rows(repos_data)

    # Multi-repo comparison
    if len(repo_names) > 1:
        sheets["仓库对比"] = analyze_comparison(repos_data, active_entries_by_repo)

    # Per-repo analysis
    for repo_name, data in repos_data.items():
        runs, jobs, steps = data["runs"], data["jobs"], data["steps"]
        pr_metrics, pr_workflows = data["pr_metrics"], data["pr_workflows"]

        sheet_prefix = repo_name if len(repo_names) > 1 else None

        if len(runs) == 0:
            continue

        wf = analyze_workflow_stats(runs, jobs, success_only=args.success_only, min_duration=args.min_duration, repo=repo_name, workflows=active_entries_by_repo.get(repo_name, []))
        sheets[_sp(sheet_prefix, "工作流统计")] = wf

        js = analyze_job_stats(runs, jobs, success_only=args.success_only, min_duration=args.min_duration, repo=repo_name, workflows=active_entries_by_repo.get(repo_name, []))
        sheets[_sp(sheet_prefix, "任务统计")] = js

        if steps:
            ss = analyze_step_stats(steps, step_names_map, success_only=args.success_only, min_duration=args.min_duration)
            sheets[_sp(sheet_prefix, "步骤统计")] = ss

        ps = analyze_pr_stats(pr_metrics, pr_workflows)
        sheets[_sp(sheet_prefix, "PR统计")] = ps

        pd_rows = build_pr_details(pr_metrics, pr_workflows, runs, jobs, steps)
        sheets[_sp(sheet_prefix, "PR详情")] = pd_rows

    if resource_pools:
        pool_summary, pool_timeline = build_resource_pool_rows(repos_data, date_from, date_to, resource_pools)
        sheets["资源池利用率"] = pool_summary
        sheets["资源池时序"] = pool_timeline

    # Report modes reuse the already fetched local PostgreSQL rows; they never collect or clone.
    # Report-mode sheets lead the workbook (monthly starts with Management Summary,
    # daily starts with Current Problems, per ADR-013).
    if args.report_mode:
        report_sheets = build_report_mode_sheets(repos_data, args.report_mode, active_entries_by_repo, args.min_duration)
        sheets = {**report_sheets, **sheets}

    # Write Excel
    if not args.no_excel and sheets:
        if args.output:
            outfile = args.output
        else:
            date_tag = f"{date_from}_to_{date_to}"
            repo_tag = "_vs_".join(r.replace("/", "_") for r in repo_names)
            outfile = f"{repo_tag}-ci-report-{date_tag}.xlsx"
        write_excel(outfile, sheets)
        print(f"\n📊 共生成 {len(sheets)} 个 sheet: {', '.join(sheets.keys())}")

    # HTML 洞察报告（--insights，ADR-005）
    if args.insights:
        for repo_name, data in repos_data.items():
            runs, jobs, steps = data["runs"], data["jobs"], data["steps"]
            html_out = outfile.replace(".xlsx", "-insights.html") if len(repo_names) == 1 else f"{repo_name.replace('/', '_')}-insights-{date_from}_to_{date_to}.html"
            api_info = "数据源：Action Insight 本地 PostgreSQL"
            write_html_report(html_out, repo_name, date_from, date_to, runs, jobs, steps,
                              step_names_map, args.success_only, args.min_duration, api_info, active_entries_by_repo.get(repo_name, []))

    # 下钻 HTML uses a separate, explicit workflow allowlist. This prevents
    # scheduled and GPU workflows from entering a PR/NPU diagnostic by name.
    if not args.no_drilldown:
        # ADR-042: drilldown scope derives from the unified inventory flags.
        drilldown_entries = parse_config_entries(args.config, drilldown_only=True)
        if not drilldown_entries:
            parser.error(f"统一配置 {args.config} 中没有任何 npu_drilldown workflow")
        drilldown_repos_data = {}
        for repo_name in repo_names:
            entries = drilldown_entries.get(repo_name, [])
            if not entries:
                continue
            _, repo_id = _resolve(repo_name)
            wf_patterns = [w["name"] for w in entries if not w.get("file")] or None
            wf_files = [w["file"] for w in entries if w.get("file")] or None
            preview_runs = fetch_runs(client, [repo_id], date_from, date_to, wf_patterns, wf_files)
            slow_run_ids = {r["id"] for r in preview_runs if sec_to_min(r.get("attempt_runtime_seconds")) is not None and sec_to_min(r.get("attempt_runtime_seconds")) >= args.drilldown_min}
            data = fetch_all_for_repo(
                client, repo_id, date_from, date_to,
                step_run_ids=slow_run_ids,
                workflow_patterns=wf_patterns,
                workflow_files=wf_files,
            )
            normalize_configured_workflows(data["runs"], entries)
            drilldown_repos_data[repo_name] = data
        date_tag = f"{date_from}_to_{date_to}"
        repo_tag = "_vs_".join(r.replace("/", "_") for r in repo_names)
        drill_out = (args.output.replace(".xlsx", "-drilldown.html") if args.output
                     else f"{repo_tag}-drilldown-{date_tag}.html")
        api_info = "数据源：Action Insight 本地 PostgreSQL；按 npu_drilldown 配置白名单选取 workflow，不按事件过滤"
        write_drilldown_html(drill_out, drilldown_repos_data, date_from, date_to, step_names_map, api_info, min_minutes=args.drilldown_min, resource_pools=resource_pools)


if __name__ == "__main__":
    main()