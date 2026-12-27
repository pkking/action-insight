import importlib.util
import json
import sys
import unittest
from pathlib import Path

SCRIPT = Path(__file__).parents[1] / "scripts" / "ci_analyze.py"
SPEC = importlib.util.spec_from_file_location("ci_analyze", SCRIPT)
MODULE = importlib.util.module_from_spec(SPEC)
assert SPEC.loader
sys.modules["ci_analyze"] = MODULE
SPEC.loader.exec_module(MODULE)

DUR_MIN = 60  # 测试阈值与默认一致


def _run(rid, name, dur_sec, event="push", created="2026-07-15T10:00:00Z", conclusion="success"):
    return {
        "id": rid, "repo_id": 1, "name": name, "head_branch": "main", "head_sha": "abc",
        "event": event, "status": "completed", "conclusion": conclusion,
        "created_at": created, "updated_at": "2026-07-15T11:30:00Z",
        "html_url": f"https://github.com/o/r/actions/runs/{rid}",
        "duration_seconds": dur_sec, "attempt_runtime_seconds": dur_sec, "date": "2026-07-15", "workflow_file": "e2e.yml",
    }


def _job(jid, run_id, name, dur_sec, started="2026-07-15T10:05:00Z"):
    return {
        "id": jid, "run_id": run_id, "name": name, "status": "completed", "conclusion": "success",
        "created_at": "2026-07-15T10:00:00Z", "started_at": started, "completed_at": "2026-07-15T11:00:00Z",
        "html_url": f"https://github.com/o/r/jobs/{jid}", "queue_duration_seconds": 300, "duration_seconds": dur_sec,
    }


def _step(job_id, num, name, dur_sec, conclusion="success"):
    return {
        "job_id": job_id, "number": num, "name": name, "status": "completed", "conclusion": conclusion,
        "started_at": "2026-07-15T10:10:00Z", "completed_at": "2026-07-15T10:40:00Z", "duration_seconds": dur_sec,
    }


class ExecutionClassificationTests(unittest.TestCase):
    def test_boundary_and_attempt_identity(self):
        self.assertFalse(MODULE.is_execution_job(_job(1, 1, 'zero', 0)))
        self.assertFalse(MODULE.is_execution_job(_job(2, 1, 'short', 59.9)))
        self.assertFalse(MODULE.is_execution_job(_job(3, 1, 'unknown', None)))
        self.assertTrue(MODULE.is_execution_job(_job(4, 1, 'boundary', 60)))
        runs = [_run(1, 'CI', 10), _run(1, 'CI', 10)]
        runs[0]['run_attempt'], runs[1]['run_attempt'] = 1, 2
        job = _job(4, 1, 'boundary', 60)
        job['run_attempt'] = 2
        execution_jobs, execution_runs, job_keys = MODULE.classify_execution(runs, [job])
        self.assertEqual(execution_jobs, [job])
        self.assertEqual(execution_runs, [runs[1]])
        self.assertEqual(job_keys, {(1, 2)})
        stats = MODULE.analyze_workflow_stats(runs, [job])[0]
        self.assertEqual(stats['执行Attempt覆盖'], '1/2')
        self.assertEqual(stats['编排型Workflow(是/否)'], '否')
        # 无 Job 的 attempt（被跳过/取消）不进入编排型分母：正常项目不会被误标。
        runs.extend([_run(3, 'CI', 10), _run(4, 'CI', 10)])
        self.assertEqual(MODULE.analyze_workflow_stats(runs, [job])[0]['编排型Workflow(是/否)'], '否')
        short = _job(9, 1, 'short', 5)
        short['run_attempt'] = 1
        self.assertEqual(MODULE.analyze_workflow_stats(runs, [job, short])[0]['编排型Workflow(是/否)'], '否')
        self.assertTrue(MODULE.is_orchestration_workflow([], {(1, 1)}))
        self.assertIsNone(MODULE.is_orchestration_workflow([], set()))

    def test_comparison_all_repos_and_empty(self):
        run = _run(1, 'CI', 100)
        run['attempt_runtime_seconds'] = 120
        repos = {'empty': {'runs': [run], 'jobs': [_job(1, 1, 'short', 0)]},
                 'execution': {'runs': [run], 'jobs': [_job(2, 1, 'test', 60)]}}
        rows = MODULE.analyze_comparison(repos)
        columns = {'执行Job数', '执行Job P50 耗时(分钟)', '执行Job P90 耗时(分钟)', '执行Attempt数',
                   'Workflow Runtime P50(执行Attempt)', 'Workflow Runtime P90(执行Attempt)', '编排型Workflow(是/否)'}
        self.assertTrue(all(columns <= row.keys() for row in rows))
        self.assertEqual(rows[0]['执行Attempt覆盖'], '0/1')
        self.assertIsNone(rows[0]['执行Job P50 耗时(分钟)'])
        self.assertIsNone(rows[0]['Workflow Runtime P50(执行Attempt)'])
        self.assertEqual(rows[1]['执行Attempt数'], 1)
        self.assertEqual(rows[1]['Workflow Runtime P50(执行Attempt)'], 2)
        metrics = MODULE.build_report_mode_data(repos)['Management Metrics']
        self.assertTrue(any(row['数值'] == '0/1' and '编排型Workflow：是' in row['说明'] for row in metrics))


class JobEvidenceTests(unittest.TestCase):
    def test_legacy_reversed_and_equal_clocks(self):
        t = "2026-01-01T00:00:00Z"
        later = "2026-01-01T00:01:00Z"
        def row(attempt, created, started, completed, evidence):
            return {"id": attempt or 9, "run_id": 1, "run_attempt": attempt,
                    "created_at": created, "started_at": started, "completed_at": completed,
                    "duration_seconds": 60, "queue_duration_seconds": 60,
                    "timing_evidence": evidence}
        rows = [row(None, t, later, later, None),
                row(1, later, t, t, {"version": 1, "queue_duration_seconds": 0}),
                row(2, t, t, t, {"version": 1, "queue_duration_seconds": 0,
                                  "runtime_seconds": 0, "total_duration_seconds": 0})]
        class Client:
            def query(self, sql):
                return rows
        legacy, reversed_job, equal = MODULE.fetch_jobs(Client(), [1])
        self.assertIsNone(legacy["duration_seconds"])
        self.assertEqual(legacy["historical_clocks"]["created_at"], t)
        self.assertIsNone(reversed_job["queue_duration_seconds"])
        self.assertEqual(equal["duration_seconds"], 0)
        self.assertEqual(equal["total_duration_seconds"], 0)

    def test_job_execution_count_not_duration_count(self):
        runs = [_run(1, "CI", 60)]
        jobs = [_job(1, 1, "test", None), _job(2, 1, "test", 60)]
        result = MODULE.analyze_job_stats(runs, jobs)[0]
        self.assertEqual(result["执行次数"], 2)
        self.assertEqual(result["耗时覆盖"], "1/2")


class FetchRunsTests(unittest.TestCase):
    def test_shared_attempt_fixture_and_coverage(self):
        fixture = json.loads((MODULE.REPO_ROOT / "tests/fixtures/attempt-timing-40h.json").read_text())
        rows = []
        for attempt in fixture["attempts"]:
            row = _run(fixture["run_id"], "CI", 999999)
            row.update(run_attempt=attempt["run_attempt"], status="completed",
                       conclusion="success", timing_source="attempt",
                       attempt_started_at=attempt["run_started_at"],
                       attempt_completed_at=attempt["completed_at"])
            row["timing_evidence"] = ({"version": 1, "queue_duration_seconds": 60,
                                       "runtime_seconds": 43200, "total_duration_seconds": 43260}
                                      if attempt["run_attempt"] == 1 else
                                      {"version": 1, "runtime_seconds": fixture["expected"]["rerun_runtime_seconds"]})
            rows.append(row)

        class Client:
            def query(self, sql):
                self.sql = sql
                return rows

        client = Client()
        runs = MODULE.fetch_runs(client, [1], "2026-10-01", "2026-10-01")
        self.assertIn("LEFT JOIN workflow_attempts wa ON wa.run_id = r.id", client.sql)
        self.assertNotIn("DISTINCT ON", client.sql)
        self.assertIn("ELSE wa.status END AS status", client.sql)
        self.assertIn("ELSE wa.conclusion END AS conclusion", client.sql)
        self.assertIn("'parent_fallback'", client.sql)
        self.assertIn("to_jsonb(wa)->'timing_evidence'", client.sql)
        self.assertNotIn("r.duration_seconds", client.sql)
        self.assertEqual([r["run_attempt"] for r in runs], [1, 2])
        self.assertEqual(runs[1]["attempt_runtime_seconds"], 5358)
        self.assertIsNone(runs[1]["duration_seconds"])
        stats = MODULE.analyze_workflow_stats(runs, [])[0]
        self.assertEqual(stats["运行次数"], 2)
        self.assertEqual(stats["Attempt耗时覆盖"], "2/2")
        self.assertEqual(stats["Attempt耗时未达门槛"], 0)
        self.assertEqual(stats["Attempt耗时未知"], 0)
        self.assertAlmostEqual(stats["P90 Attempt耗时(分钟)"], 656.93)
        jobs = [{"id": 101, "run_id": fixture["run_id"], "run_attempt": 1, "name": "first"},
                {"id": 201, "run_id": fixture["run_id"], "run_attempt": 2, "name": "rerun"}]
        data = {"o/r": {"runs": runs, "jobs": jobs, "steps": [], "pr_metrics": [], "pr_workflows": []}}
        report = MODULE.build_report_mode_data(data)
        self.assertEqual([(j["run_attempt"], j["job_id"]) for j in report["Job Raw"]], [(1, 101), (2, 201)])
        coverage = {r["指标"]: r["数值"] for r in report["Management Metrics"]}
        self.assertEqual(coverage["Attempt耗时覆盖"], "2/2")
        self.assertNotIn("Workflow Runtime覆盖", coverage)

        import tempfile
        from unittest.mock import patch
        from openpyxl import load_workbook
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "report.xlsx"
            with patch.object(MODULE, "PostgresClient"), patch.object(MODULE, "get_repo_ids", return_value={"o/r": 1}), \
                 patch.object(MODULE, "fetch_all_for_repo", return_value=data["o/r"]), \
                 patch.object(MODULE, "fetch_recent_resource_jobs", return_value={}), \
                 patch.object(sys, "argv", ["ci_analyze.py", "--repo", "o/r", "--from", "2026-10-01", "--to", "2026-10-01", "--skip-steps", "--no-drilldown", "--report-mode", "monthly_summary", "--output", str(output)]):
                MODULE.main()
            workbook = load_workbook(output, data_only=True)
            metrics = {row[0]: row[1] for row in list(workbook["Management Summary"].values)[1:]}
            self.assertEqual(metrics["Attempt耗时覆盖"], "2/2")
            self.assertNotIn("Workflow Runtime覆盖", metrics)
            rows = list(workbook["Workflow Raw"].values)
            raw = [dict(zip(rows[0], row)) for row in rows[1:]]
            rerun = next(row for row in raw if row["run_attempt"] == 2)
            self.assertAlmostEqual(rerun["attempt_runtime_minutes"] * 60, 5358)
            self.assertNotIn("run_e2e_minutes", rerun)
            self.assertFalse(any("speedup" in str(cell).lower() or "delta" in str(cell).lower() for sheet in workbook for row in sheet.values for cell in row if cell is not None))
            workbook.close()

            # Exercise the actual embedded JavaScript against the generated artifact.
            # A rerun-only slice still has a valid Attempt耗时 sample (ADR-048).
            import subprocess
            html_path = Path(directory) / "drilldown.html"
            MODULE.write_drilldown_html(html_path, {"o/r": {"runs": [runs[1]], "jobs": jobs}},
                                        "2026-10-01", "2026-10-01", None, "", 60)
            script = html_path.read_text().split('<script>', 1)[1].split('</script>', 1)[0]
            harness = """\nconst elements = {};\nglobalThis.document = {getElementById: id => elements[id] ||= {innerHTML:''}};\n""" + script + "\nconsole.log(JSON.stringify({stats: renderStats('o/r'), rows: elements.rows0.innerHTML}));"
            rendered = json.loads(subprocess.run(["node", "-e", harness], check=True, capture_output=True, text=True).stdout)
            self.assertIn('0% (1/1)', rendered['stats'])
            self.assertIn('<td class="num">89.3</td>', rendered['rows'])

    def test_untrusted_evidence_and_parent_fallback_are_unknown(self):
        rows = []
        for evidence in (None, {"version": 2, "runtime_seconds": 1},
                         {"version": 1, "runtime_seconds": "1", "total_duration_seconds": -1},
                         {"version": 1, "runtime_seconds": 0, "total_duration_seconds": True}):
            rows.append({"timing_evidence": evidence, "duration_seconds": 999})
        class Client:
            def query(self, sql):
                return rows
        result = MODULE.fetch_runs(Client(), [1], "2026-10-01", "2026-10-01")
        self.assertEqual([r["attempt_runtime_seconds"] for r in result], [None, None, None, 0])
        self.assertTrue(all(r["duration_seconds"] is None for r in result))


class IssueTimingTests(unittest.TestCase):
    def test_unknown_and_zero_duration_and_independent_wait(self):
        runs = [_run(i, "CI", 100) for i in range(1, 4)]
        jobs = [_job(i, i, "waiter", None, started="2026-07-15T11:00:00Z") for i in range(1, 4)]
        issues = MODULE.generate_top_issues(runs, jobs, [], None, min_duration=0)
        self.assertFalse(any('关键路径' in i['title'] for i in issues))
        self.assertTrue(any('排队瓶颈' in i['title'] for i in issues))
        jobs[0]['duration_seconds'] = 0
        issues = MODULE.generate_top_issues(runs, jobs, [], None, min_duration=0)
        cp = next(i for i in issues if '关键路径' in i['title'])
        self.assertIn('（1 次）', cp['evidence'][0])
        self.assertTrue(any('排队瓶颈' in i['title'] for i in MODULE.generate_top_issues(runs, jobs, [], None, min_duration=60)))

    def test_comparison_empty_ci_average(self):
        result = MODULE.analyze_comparison({'o/r': {'runs': [], 'jobs': [], 'pr_metrics': []}})
        self.assertIsNone(result[0]['平均 CI 时长(分钟)'])


class ConfigTests(unittest.TestCase):
    def test_parse_config_reads_all_workflows_per_repo(self):
        config = Path("/tmp/ci-effective-config.yaml")
        config.write_text("""repositories:\n  - repo: o/r\n    workflows:\n      - name: E2E\n        file: e2e.yml\n      - name: Nightly\n""")
        self.assertEqual(MODULE.parse_config(str(config)), {"o/r": ["E2E", "Nightly"]})
        self.assertEqual(MODULE.parse_config_entries(str(config))["o/r"][0]["file"], "e2e.yml")


    def test_workflow_file_normalizes_dynamic_run_name(self):
        runs = [{"name": "PR #123 - dynamic title", "workflow_file": "pr-test.yml"}]
        MODULE.normalize_configured_workflows(
            runs,
            [{"name": "PR Test Base", "file": "pr-test.yml"}],
        )
        self.assertEqual(runs[0]["name"], "PR Test Base")
        self.assertEqual(runs[0]["run_name"], "PR #123 - dynamic title")

    def test_workflow_file_falls_back_to_most_common_run_metadata(self):
        runs = [
            {"workflow_file": "ci.yml"},
            {"workflow_file": "ci.yml"},
            {"workflow_file": "old.yml"},
        ]
        self.assertEqual(MODULE.resolve_workflow_file("CI", runs, [{"name": "CI"}]), "ci.yml")

    def test_queue_samples_include_successful_jobs_from_failed_workflows(self):
        runs = {1: _run(1, "Nightly", 60, conclusion="failure")}
        jobs = [_job(10, 1, "setup", 30, started="2026-07-15T10:05:00Z")]
        self.assertEqual(MODULE.collect_workflow_job_queues(jobs, runs, {1}), [5.0])

    def test_drilldown_waits_independent_of_e2e_and_unknown_pass_rate(self):
        runs = [_run(1, "CI", None), _run(2, "CI", 60)]
        jobs = [_job(10, 1, "a", 30, started="2026-07-15T10:00:00Z"),
                _job(20, 2, "b", 30, started="2026-07-15T10:02:00Z")]
        stats = MODULE.build_drilldown_data({"o/r": {"runs": runs, "jobs": jobs}})["stats"]["o/r"]
        self.assertEqual(stats["q_p50"], 1)
        self.assertIsNone(stats["pass_rate"])
        self.assertEqual(stats["valid"], 0)

    def test_shared_rerun_fixture_job_wait_is_not_parent_gap(self):
        fixture = json.loads((MODULE.REPO_ROOT / "tests/fixtures/attempt-timing-40h.json").read_text())
        rerun = fixture["attempts"][1]
        self.assertIsNone(rerun["trigger"])
        self.assertEqual(MODULE._calc_queue_min(rerun["jobs"][0]), 1.0)

    def test_queue_reversed_is_unknown_but_equal_is_zero(self):
        job = _job(10, 1, "test", 300, started="2026-07-15T09:59:00Z")
        self.assertIsNone(MODULE._calc_queue_min(job))
        job["started_at"] = job["created_at"]
        self.assertEqual(MODULE._calc_queue_min(job), 0)

    def test_queue_excludes_upstream_job_execution_time(self):
        run = _run(1, "E2E", 14_400)
        job = _job(10, 1, "dependent test", 300, started="2026-07-15T14:05:00Z")
        job["created_at"] = "2026-07-15T14:00:00Z"
        self.assertEqual(MODULE._calc_queue_min(job, run), 5.0)

    def test_workflow_resource_summary_groups_models_and_uses_maximum_single_run(self):
        jobs = [
            {"run_id": 1, "card_model": "linux-aarch64-a3", "card_count": 4},
            {"run_id": 1, "card_model": "linux-aarch64-a2b3", "card_count": 1},
            {"run_id": 1, "card_model": "linux-aarch64-a2", "card_count": 2},
            {"run_id": 1, "labels": ["linux-amd64-xx-cpu-4"]},
            {"run_id": 2, "card_model": "linux-aarch64-a3", "card_count": 2},
        ]
        self.assertEqual(MODULE.workflow_resource_summary(jobs), "A2 × 3卡；A3 × 2卡；x86 CPU × 4核")

    def test_workflow_resource_summary_prefers_static_workflow_requirements(self):
        jobs = [{"run_id": 1, "card_model": "linux-aarch64-a3", "card_count": 64}]
        static = {"L20": 8}
        self.assertEqual(MODULE.workflow_resource_summary(jobs, static), "L20 × 8卡")

    def test_overview_distinguishes_total_runs_from_valid_successes(self):
        row = MODULE.build_overview([{
            "repo": "o/r",
            "workflow_name": "GPU",
            "total_run_count": 54,
            "success_run_count": 0,
            "total_job_count": 16,
            "success_job_count": 0,
            "min_duration": 5,
            "durations": [],
            "queues": [],
        }])[0]
        self.assertEqual(row["总Run数"], 54)
        self.assertEqual(row["成功Run数"], 0)
        self.assertEqual(row["有效成功Run数"], 0)
        self.assertIsNone(row["Attempt耗时 平均(分钟)"])
        self.assertEqual(
            row["空值判断依据"],
            "总 Run=54，成功 Run=0，Attempt耗时不计算；Jobs=16，成功 Jobs=0，排队不计算",
        )

    def test_resource_pool_usage_is_clipped_to_window_and_hour(self):
        job = _job(1, 1, "a3", 7_200, started="2026-07-15T00:30:00Z")
        job.update({"completed_at": "2026-07-15T02:30:00Z", "card_model": "linux-aarch64-a3", "card_count": 4})
        summary, timeline = MODULE.build_resource_pool_rows({"o/r": {"jobs": [job]}}, "2026-07-15", "2026-07-15", {"A3": 10})
        self.assertEqual(summary[0]["消耗卡时"], 4.0)
        self.assertEqual(summary[0]["时间校正后总卡时"], 20.0)
        self.assertEqual([row["消耗卡时"] for row in timeline], [1.0, 2.0, 1.0])

    def test_overview_explains_workflow_with_no_runs(self):
        reason = MODULE.overview_missing_reason(
            {"total_run_count": 0}, [], [],
        )
        self.assertEqual(reason, "窗口内无 Run，Attempt耗时与排队均无法计算")

    def test_workflow_filter_is_exact_and_case_insensitive(self):
        clause = MODULE._workflow_match_clause(["E2E"])
        self.assertIn("ILIKE 'E2E'", clause)
        self.assertNotIn("%E2E%", clause)

    def test_unified_config_drives_report_and_includes_llamafactory_cpu_workflow(self):
        root = Path(__file__).parents[4]
        config_path = root / "etl" / "repos.yaml"
        entries = MODULE.parse_config_entries(str(config_path))
        self.assertIn("tests", [item["name"] for item in entries["hiyouga/LlamaFactory"]])
        cpu = next(item for item in entries["hiyouga/LlamaFactory"] if item["name"] == "tests")
        self.assertEqual(cpu["file"], "tests.yml")
        self.assertEqual(
            set(entries),
            {item["repo"] for item in __import__("yaml").safe_load(config_path.read_text())["repos"]
             if any(workflow.get("report_name") for workflow in item.get("workflows", []))},
        )

    def test_ascend_pytorch_workflow_inventory_and_report_names(self):
        import yaml
        config_path = Path(__file__).parents[4] / "etl" / "repos.yaml"
        config = yaml.safe_load(config_path.read_text())
        workflows = next(repo["workflows"] for repo in config["repos"] if repo["repo"] == "ascend/pytorch")
        expected = [
            ("nightly.yml", "Nightly Build Integration", "Nightly"),
            ("nightly-a3.yml", "Nightly Build and Test A3", "Nightly"),
            ("a5-torch-npu-test.yml", "A5 torch_npu Test", "A5"),
            ("nightly-upstream-release-a5.yml", "Nightly Upstream Release A5", "Nightly"),
            ("nightly-upstream-release-a3.yml", "Nightly Upstream Release A3", "Nightly"),
            ("pytorch_ci_trigger_pr.yml", "PyTorch CI Trigger (PR)", "PR Trigger"),
            ("pytorch_ci_trigger_push.yml", "PyTorch CI Trigger (Push)", "Push Trigger"),
        ]
        self.assertEqual([(w["file"], w["report_name"], w["comparison_name"]) for w in workflows], expected)
        self.assertNotIn("npu-test.yml", {w["file"] for w in workflows})
        # ADR-042: drilldown scope derives from npu_drilldown flags in the unified
        # inventory; the standalone config/drilldown-workflows.yaml no longer exists.
        drilldown = {w["file"] for w in workflows if w.get("npu_drilldown")}
        self.assertNotIn("npu-test.yml", drilldown)
        self.assertIn("pytorch_ci_trigger_pr.yml", drilldown)
        self.assertEqual(len(workflows), len({w["file"] for w in workflows}))
        self.assertEqual(len(workflows), len({w["report_name"] for w in workflows}))
        entries = MODULE.parse_config_entries(str(config_path))["ascend/pytorch"]
        self.assertEqual([(w["file"], w["name"], w["comparison_name"]) for w in entries], expected)
        drilldown_entries = MODULE.parse_config_entries(str(config_path), drilldown_only=True)["ascend/pytorch"]
        self.assertEqual({w["file"] for w in drilldown_entries}, {"pytorch_ci_trigger_pr.yml"})

    def test_ms_swift_unified_ci_inventory(self):
        config_path = Path(__file__).parents[4] / "etl" / "repos.yaml"
        entries = MODULE.parse_config_entries(str(config_path))
        self.assertEqual(
            [(w["file"], w["name"], w["comparison_name"]) for w in entries["modelscope/ms-swift"]],
            [("ci.yaml", "ci", "PR")],
        )
        self.assertNotIn("modelscope/ms-swift", MODULE.parse_config_entries(str(config_path), drilldown_only=True))

    def test_unified_config_preserves_resources_and_drilldown_inventory(self):
        import yaml
        root = Path(__file__).parents[4]
        config_path = root / "etl" / "repos.yaml"
        config = yaml.safe_load(config_path.read_text())
        entries = MODULE.parse_config_entries(str(config_path))
        self.assertEqual(MODULE.DEFAULT_CONFIG, config_path)
        self.assertEqual(MODULE.parse_resource_pools(str(config_path)), {"A3": 364, "A2": 104})
        veomni = {workflow["file"]: workflow for workflow in entries["ByteDance-Seed/VeOmni"]}
        self.assertEqual(veomni["gpu_e2e_test.yml"]["static_resources"], {"L20": 8})
        self.assertEqual(veomni["npu_e2e_test.yml"]["static_resources"], {"Ascend 910B": 8})
        self.assertEqual(veomni["gpu_e2e_test.yml"]["comparison_name"], "E2E")
        self.assertNotIn("sgl-project/sglang-omni", entries)  # collection only
        self.assertNotIn("verl-project/verl-SpeCo", entries)
        files = {repo["repo"]: {workflow["file"] for workflow in repo["workflows"]} for repo in config["repos"]}
        # ADR-042: drilldown scope lives in the inventory flags; every flagged
        # workflow must exist in the collection inventory (same file by construction).
        flagged = {(repo["repo"], workflow["file"])
                   for repo in config["repos"] for workflow in repo["workflows"] if workflow.get("npu_drilldown")}
        self.assertEqual(len(flagged), 16)
        for repo_name, workflow_file in flagged:
            self.assertIn((repo_name, workflow_file), {(r, w) for r, wlist in files.items() for w in wlist})
        # Every drilldown entry must also be a report target.
        self.assertTrue(all(
            workflow.get("report_name")
            for repo in config["repos"] for workflow in repo["workflows"] if workflow.get("npu_drilldown")
        ))

    def test_unified_reports_require_explicit_report_name(self):
        import tempfile
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "repos.yaml"
            config.write_text("repos:\n  - repo: o/r\n    workflows:\n      - file: ci.yml\n        report_name: CI\n      - file: hidden.yml\n        name: not-a-report-name\n")
            self.assertEqual(MODULE.parse_config(str(config)), {"o/r": ["CI"]})

    def test_excel_uses_arial(self):
        from openpyxl import load_workbook
        output = "/tmp/ci-effective-font.xlsx"
        MODULE.write_excel(output, {"Summary": [{"repo": "o/r"}]})
        ws = load_workbook(output)["Summary"]
        self.assertEqual(ws["A1"].font.name, "Arial")
        self.assertEqual(ws["A2"].font.name, "Arial")

    def test_overview_headers_have_metric_comments(self):
        from openpyxl import load_workbook
        output = "/tmp/ci-effective-overview.xlsx"
        MODULE.write_excel(output, {"总览": [{"仓库": "o/r", "Attempt耗时 P90(分钟)": 10}]})
        ws = load_workbook(output)["总览"]
        self.assertIn("P90", ws["B1"].comment.text)

    def test_resource_pool_sheet_has_pie_chart(self):
        from openpyxl import load_workbook
        output = "/tmp/ci-effective-resource-pool.xlsx"
        MODULE.write_excel(output, {"资源池利用率": [{"项目": "o/r", "资源类型": "A3", "资源池卡数": 10, "消耗卡时": 5}]})
        self.assertEqual(len(load_workbook(output)["资源池利用率"]._charts), 1)


class MachineHoursTests(unittest.TestCase):
    def job(self, **changes):
        return {"status": "completed", "started_at": "2026-07-15T10:00:00Z",
                "completed_at": "2026-07-15T11:00:00Z",
                "card_model": "linux-aarch64-a2", "card_count": 2, "labels": [], **changes}

    def rows(self, jobs):
        return MODULE.build_machine_hours_rows({"o/r": {"jobs": jobs}})

    def test_different_units_have_separate_subtotals_and_children(self):
        rows = self.rows([self.job(), self.job(card_model=None, card_count=None, labels=["linux-amd64-runner-cpu-4"])])
        parent, card, cpu = rows
        self.assertEqual((parent["加速卡机时"], parent["CPU核时"], parent["未知成本样本"]), (2, 4, 0))
        self.assertEqual((card["资源类型"], card["加速卡机时"], card["CPU核时"]), ("A2", 2, None))
        self.assertEqual((cpu["资源类型"], cpu["加速卡机时"], cpu["CPU核时"]), ("CPU", None, 4))
        self.assertTrue(all(row["仓库"] == "o/r" for row in rows))
        self.assertNotIn("机时", parent)  # no mixed-unit total
        self.assertEqual(parent["加速卡机时"], sum(row["加速卡机时"] or 0 for row in rows[1:]))

    def test_unknown_quantity_is_not_guessed_as_one_runner(self):
        parent, = self.rows([self.job(card_model=None, card_count=None, labels=["ubuntu-latest"])])
        self.assertEqual((parent["加速卡机时"], parent["CPU核时"], parent["未知成本样本"]), (0, 0, 1))

    def test_invalid_quantities_and_cpu_models_are_excluded(self):
        for count in (0, -1, True, 1.5, "2"):
            with self.subTest(count=count):
                parent, = self.rows([self.job(card_count=count, labels=["linux-aarch64-a2-4"])])
                self.assertEqual(parent["未知成本样本"], 1)
                self.assertEqual(parent["加速卡机时"], 0)
        parent, = self.rows([self.job(card_model="linux-aarch64-cpu"), self.job(card_model="unknown"),
                            self.job(card_model=None, card_count=None, labels=["linux-aarch64-a2-0"]),
                            self.job(card_model=None, card_count=None, labels=["linux-amd64-cpu-0"])])
        self.assertEqual(parent["未知成本样本"], 4)

    def test_bad_timestamps_are_counted_and_excluded(self):
        jobs = [self.job(started_at=None), self.job(completed_at="garbage"),
                self.job(completed_at="2026-07-15T09:00:00Z"),
                self.job(completed_at="2026-07-15T11:00:00")]
        parent, = self.rows(jobs)
        self.assertEqual((parent["无效时间样本"], parent["未知成本样本"], parent["加速卡机时"]), (4, 4, 0))

    def test_zero_duration_is_valid_and_nonterminal_jobs_are_separate(self):
        parent, child = self.rows([self.job(completed_at="2026-07-15T10:00:00Z"), self.job(status="in_progress")])
        self.assertEqual((parent["加速卡机时"], parent["未知成本样本"], parent["非终态样本"]), (0, 0, 1))
        self.assertEqual(child["加速卡机时"], 0)

    def test_empty_repositories_and_a3_physical_card_convention(self):
        self.assertEqual(MODULE.build_machine_hours_rows({}), [])
        parent, = MODULE.build_machine_hours_rows({"o/empty": {"jobs": []}})
        self.assertEqual(parent["加速卡机时"], 0)
        parent, child = self.rows([self.job(card_model="linux-aarch64-a3", card_count=4)])
        self.assertEqual((parent["加速卡机时"], child["加速卡机时"]), (2, 2))

    def test_main_writes_resource_hours_sheet_with_unit_comments(self):
        import tempfile
        from unittest.mock import patch
        from openpyxl import load_workbook
        data = {"runs": [_run(1, "E2E", 3600)],
                "jobs": [{**_job(10, 1, "test", 3600), **self.job()}],
                "steps": [], "pr_metrics": [], "pr_workflows": []}
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "report.xlsx"
            with patch.object(MODULE, "PostgresClient"), patch.object(MODULE, "get_repo_ids", return_value={"o/r": 1}), \
                 patch.object(MODULE, "fetch_all_for_repo", return_value=data), \
                 patch.object(MODULE, "fetch_recent_resource_jobs", return_value={}), \
                 patch.object(sys, "argv", ["ci_analyze.py", "--repo", "o/r", "--from", "2026-07-15", "--to", "2026-07-15", "--skip-steps", "--no-drilldown", "--output", str(output)]):
                MODULE.main()
            workbook = load_workbook(output)
            sheet = workbook["仓库机时"]
            self.assertEqual(sheet["C1"].value, "加速卡机时")
            self.assertEqual(sheet["D1"].value, "CPU核时")
            self.assertEqual(sheet["C2"].value, 2)
            self.assertIn("不可相加", sheet["C1"].comment.text)
            self.assertEqual(sheet["D2"].value, 0)
            workbook.close()


class FetchJobsTests(unittest.TestCase):
    def test_recent_resource_hints_use_latest_job_labels(self):
        class Client:
            def query(self, _sql):
                return [{"id": 1, "run_id": 2, "labels_json": '["linux-aarch64-a2-1"]', "card_model": None, "card_count": None}]

        hints = MODULE.fetch_recent_resource_jobs(Client(), 1, [{"name": "CI", "file": "ci.yml"}])
        self.assertEqual(MODULE.workflow_resource_summary(hints["CI"]), "A2 × 1卡")

    def test_fetch_jobs_falls_back_to_attempt_scoped_storage(self):
        class Client:
            sql = ""

            def query(self, sql):
                self.sql = sql
                return []

        client = Client()
        MODULE.fetch_jobs(client, [1])
        self.assertIn("FROM workflow_jobs", client.sql)
        self.assertIn("FROM workflow_jobs wj", client.sql)
        self.assertIn("wj.run_id = j.run_id AND wj.job_id = j.id", client.sql)

    def test_job_evidence_guards_stale_clocks_and_preserves_resources(self):
        class Client:
            def query(self, sql):
                self.sql = sql
                base = _job(10, 1, "test", 999)
                return [{**base, "run_attempt": 1, "card_count": 4, "labels_json": "[]",
                         "timing_evidence": {"version": 1, "queue_duration_seconds": 300, "runtime_seconds": 3300}},
                        {**base, "run_attempt": 2, "card_count": 4, "labels_json": "[]",
                         "timing_evidence": None}]
        client = Client()
        good, stale = MODULE.fetch_jobs(client, [1])
        self.assertIn("to_jsonb(wj)->'timing_evidence'", client.sql)
        self.assertEqual((good["duration_seconds"], MODULE._calc_queue_min(good)), (3300, 5))
        self.assertEqual(good["card_count"], 4)
        self.assertEqual(stale["card_count"], 4)
        self.assertIsNone(stale["duration_seconds"])
        self.assertIsNone(MODULE._calc_queue_min(stale))
        self.assertIsNone(stale["completed_at"])


class FetchPrWorkflowsTests(unittest.TestCase):
    def test_sql_prefers_attempt_scoped_links_with_legacy_fallback(self):
        class Client:
            sql = ""

            def query(self, sql):
                self.sql = sql
                return []

        client = Client()
        MODULE.fetch_pr_workflows(client, [1, 2], run_id_filter={3})
        self.assertIn("FROM pr_workflow_attempts", client.sql)
        self.assertIn("FROM pr_workflows", client.sql)
        self.assertIn("NOT EXISTS (SELECT 1 FROM pr_workflow_attempts pa", client.sql)
        # UNION 两侧都要应用 run_id 过滤
        self.assertEqual(client.sql.count("run_id IN (3)"), 2)

    def test_pr_details_dedupe_rerun_attempt_links(self):
        pr = {"id": 5, "pr_number": 1, "title": "t", "author": "a", "created_at": "2026-07-15T09:00:00Z",
              "merged_at": "", "html_url": "", "conclusion": "success"}
        runs = [_run(1, "E2E", 60 * 60)]
        links = [{"pr_metric_id": 5, "run_id": 1}, {"pr_metric_id": 5, "run_id": 1}]
        rows = MODULE.build_pr_details([pr], links, runs, [], [])
        self.assertEqual([row["层级"] for row in rows], ["PR", "WORKFLOW"])


class BuildDrilldownDataTests(unittest.TestCase):
    def _repos_data(self):
        # run1: 90min keep; run2: 40min drop; run3: 120min keep (schedule, no PR author)
        runs = [_run(1, "E2E <prod>", 90 * 60), _run(2, "Short", 40 * 60),
                _run(3, "Nightly & CI", 120 * 60, event="schedule")]
        jobs = [_job(10, 1, "build", 70 * 60), _job(11, 1, "test", 30 * 60),
                _job(12, 3, "nightly-1", 110 * 60)]
        # step number 2 sorts after number 1; None-number sorts last
        steps = [_step(10, 2, "Run <tests>", 65 * 60), _step(10, 1, "checkout", 5 * 60),
                 _step(12, None, "no-number step", 100 * 60)]
        pr_metrics = [{"id": 99, "author": "alice", "html_url": "https://github.com/o/r/pull/1",
                       "pr_number": 1, "title": "t", "created_at": "2026-07-15T09:00:00Z",
                       "merged_at": "2026-07-15T12:00:00Z", "ci_completed_at": "2026-07-15T11:30:00Z",
                       "conclusion": "success"}]
        pr_workflows = [{"pr_metric_id": 99, "run_id": 1}]
        return {"o/r": {"runs": runs, "jobs": jobs, "steps": steps,
                        "pr_metrics": pr_metrics, "pr_workflows": pr_workflows}}

    def test_threshold_excludes_short_runs(self):
        data = MODULE.build_drilldown_data(self._repos_data(), None, min_minutes=DUR_MIN)
        self.assertEqual([r["dur"] for r in data["runs"]], [120.0, 90.0])

    def test_rerun_drilldown_uses_attempt_bounds_without_idle_gap(self):
        run = _run(1, "CI", 5358, created="2026-12-01T10:00:00Z")
        run.update(run_attempt=2, updated_at="2026-12-03T11:29:18Z",
                   attempt_started_at="2026-12-03T10:00:00Z",
                   attempt_completed_at="2026-12-03T11:29:18Z",
                   attempt_runtime_seconds=5358)
        job = _job(10, 1, "test", 5280)
        job.update(created_at="2026-12-03T10:00:00Z", started_at="2026-12-03T10:01:00Z",
                   completed_at="2026-12-03T11:29:00Z")
        repos = {"o/r": {"runs": [run], "jobs": [job], "steps": [], "pr_metrics": [], "pr_workflows": []}}
        data = MODULE.build_drilldown_data(repos, None, min_minutes=DUR_MIN)
        row = data["runs"][0]
        self.assertEqual(row["run_attempt"], 2)
        self.assertEqual(row["created"], "2026-12-03T10:00:00Z")
        self.assertEqual(row["updated"], "2026-12-03T11:29:18Z")
        self.assertAlmostEqual(row["dur"], 5358 / 60)
        span_minutes = (MODULE.datetime.fromisoformat(row["updated"].replace("Z", "+00:00"))
                        - MODULE.datetime.fromisoformat(row["created"].replace("Z", "+00:00"))).total_seconds() / 60
        self.assertAlmostEqual(span_minutes, row["dur"])
        self.assertEqual(data["all_runs"][0]["run_attempt"], 2)
        self.assertEqual(data["all_runs"][0]["created"], "2026-12-03T10:00:00Z")

    def test_runs_sorted_desc_by_duration(self):
        data = MODULE.build_drilldown_data(self._repos_data(), None, min_minutes=DUR_MIN)
        self.assertEqual(data["runs"][0]["dur"], 120.0)
        self.assertEqual(data["runs"][1]["dur"], 90.0)

    def test_author_joined_via_pr_workflows_and_empty_for_non_pr(self):
        data = MODULE.build_drilldown_data(self._repos_data(), None, min_minutes=DUR_MIN)
        by_id = {r["url"]: r for r in data["runs"]}
        self.assertEqual(by_id["https://github.com/o/r/actions/runs/1"]["author"], "alice")
        self.assertEqual(by_id["https://github.com/o/r/actions/runs/3"]["author"], "")

    def test_jobs_chronological_and_steps_sorted_by_number_none_last(self):
        data = MODULE.build_drilldown_data(self._repos_data(), None, min_minutes=DUR_MIN)
        run1 = next(r for r in data["runs"] if r["dur"] == 90.0)
        # jobs sorted by started_at ascending (build 10:05 before test 10:30)
        self.assertEqual([j["name"] for j in run1["jobs"]], ["build", "test"])
        # job timestamps are carried through for the Gantt timeline
        self.assertEqual(run1["jobs"][0]["started"], "2026-07-15T10:05:00Z")
        self.assertEqual(run1["jobs"][0]["created"], "2026-07-15T10:00:00Z")
        self.assertEqual(run1["jobs"][0]["completed"], "2026-07-15T11:00:00Z")
        steps = run1["jobs"][0]["steps"]
        self.assertEqual([s["n"] for s in steps], [1, 2])

    def test_step_type_classification(self):
        data = MODULE.build_drilldown_data(self._repos_data(), None, min_minutes=DUR_MIN)
        run1 = next(r for r in data["runs"] if r["dur"] == 90.0)
        types = {s["name"]: s["type"] for s in run1["jobs"][0]["steps"]}
        self.assertEqual(types["checkout"], "构建")
        self.assertEqual(types["Run <tests>"], "执行测试")

    def test_missing_duration_renders_as_none_not_zero(self):
        runs = [_run(1, "E2E", 90 * 60)]
        jobs = [_job(10, 1, "build", 70 * 60)]
        steps = [_step(10, 1, "broken", None)]
        repos = {"o/r": {"runs": runs, "jobs": jobs, "steps": steps, "pr_metrics": [], "pr_workflows": []}}
        data = MODULE.build_drilldown_data(repos, None, min_minutes=DUR_MIN)
        self.assertIsNone(data["runs"][0]["jobs"][0]["steps"][0]["dur"])

    def test_stats_based_on_valid_runs_over_10min(self):
        # runs: 5min(无效<10), 25min(有效但<60), 90min(有效且>60); 显示阈值=60
        # job 排队：run1 的 job 排队 5min、run2 的 job 排队 20min、run3 的 job 排队 1min
        runs = [_run(1, "a", 5 * 60), _run(2, "b", 25 * 60), _run(3, "c", 90 * 60)]
        jobs = [
            {"id": 1, "run_id": 2, "name": "j", "status": "completed", "conclusion": "success",
             "created_at": "2026-07-15T10:00:00Z", "started_at": "2026-07-15T10:20:00Z",
             "completed_at": "2026-07-15T10:25:00Z", "html_url": "", "queue_duration_seconds": 1200, "duration_seconds": 300},
            {"id": 2, "run_id": 3, "name": "j", "status": "completed", "conclusion": "success",
             "created_at": "2026-07-15T10:00:00Z", "started_at": "2026-07-15T10:01:00Z",
             "completed_at": "2026-07-15T11:30:00Z", "html_url": "", "queue_duration_seconds": 60, "duration_seconds": 5340},
        ]
        repos = {"o/r": {"runs": runs, "jobs": jobs, "steps": [], "pr_metrics": [], "pr_workflows": []}}
        data = MODULE.build_drilldown_data(repos, None, min_minutes=DUR_MIN)
        # 表格只入 >60 的
        self.assertEqual([r["dur"] for r in data["runs"]], [90.0])
        # 统计基于 >10（有效）
        s = data["stats"]["o/r"]
        self.assertEqual(s["valid"], 2)   # 25 + 90
        self.assertEqual(s["over60"], 1) # 90
        self.assertNotIn("avg", s)
        self.assertNotIn("q_avg", s)
        self.assertNotIn("card_hours", s)
        self.assertNotIn("npu_p50", s)
        self.assertNotIn("npu_pass_rate", s)
        # P50/P90 and queue stats are run-level
        self.assertIn("p50", s)
        self.assertIn("q_p50", s)
        self.assertIn("pass_rate", s)
        self.assertEqual(s["npu_hours"], 0)

    def test_all_runs_includes_every_run_not_just_threshold_runs(self):
        # 3 runs: 5min, 25min, 90min; display threshold=60 -> table shows only 90min
        runs = [_run(1, "a", 5 * 60), _run(2, "b", 25 * 60), _run(3, "c", 90 * 60)]
        jobs = [_job(10, 3, "j", 80 * 60)]
        repos = {"o/r": {"runs": runs, "jobs": jobs, "steps": [], "pr_metrics": [], "pr_workflows": []}}
        data = MODULE.build_drilldown_data(repos, None, min_minutes=DUR_MIN)
        # table only shows >60
        self.assertEqual(len(data["runs"]), 1)
        # all_runs has all 3
        self.assertEqual(len(data["all_runs"]), 3)
        self.assertEqual({r["wf"] for r in data["all_runs"]}, {"a", "b", "c"})
        # all_runs entries have run-level fields, no nested jobs/steps
        r0 = data["all_runs"][0]
        for key in ("repo", "author", "created", "updated", "wf", "event", "dur",
                    "card_hours", "cpu_hours", "status", "conclusion", "url"):
            self.assertIn(key, r0)
        self.assertNotIn("unknown_card_jobs", r0)

    def test_card_hours_cover_all_runs_independent_of_table_threshold(self):
        runs = [
            _run(1, "long", 90 * 60),
            _run(2, "short failure", 5 * 60, conclusion="failure"),
        ]
        known = _job(10, 1, "eight-card", 55 * 60)
        known["card_count"] = 8
        known["card_model"] = "310p"
        failed = _job(11, 2, "two-card", 55 * 60)
        failed["card_count"] = 2
        failed["card_model"] = "a3"
        unknown = _job(12, 1, "unknown", 55 * 60)
        never_started = _job(13, 1, "not-started", 55 * 60)
        never_started["card_count"] = 4
        never_started["started_at"] = ""
        cpu = _job(14, 1, "pre-commit", 10 * 60)
        cpu["labels"] = ["linux-amd64-cpu-8-hk"]
        repos = {"o/r": {"runs": runs, "jobs": [known, failed, unknown, never_started, cpu],
                          "steps": [], "pr_metrics": [], "pr_workflows": []}}

        data = MODULE.build_drilldown_data(repos, None, min_minutes=DUR_MIN)
        self.assertEqual([r["wf"] for r in data["runs"]], ["long"])
        # NPU card-hours: 8×55min + 1×55min (A3 has two dies/card) = 495min; CPU hours: 10min
        stats = data["stats"]["o/r"]
        self.assertAlmostEqual(stats["npu_hours"], 495 / 60, places=5)
        self.assertAlmostEqual(stats["npu_failure_hours"], 55 / 60, places=5)
        self.assertAlmostEqual(stats["npu_by_resource"]["310P"], 440 / 60, places=5)
        self.assertAlmostEqual(stats["npu_by_resource"]["A3"], 55 / 60, places=5)
        self.assertAlmostEqual(stats["cpu_hours"], 55 / 60, places=5)
        self.assertNotIn("unknown_card_jobs", stats)
        self.assertNotIn("avg", stats)
        self.assertNotIn("q_avg", stats)
        self.assertNotIn("card_hours", stats)
        long_run = data["runs"][0]
        self.assertAlmostEqual(long_run["card_hours"], 440 / 60, places=5)
        self.assertAlmostEqual(long_run["cpu_hours"], 55 / 60, places=5)
        job_hours = {job["name"]: job["card_hours"] for job in long_run["jobs"]}
        self.assertAlmostEqual(job_hours["eight-card"], 440 / 60, places=5)
        self.assertIsNone(job_hours["unknown"])

    def test_run_with_no_jobs_and_failed_cancelled_conclusions(self):
        # run with zero jobs, plus a run whose job failed and another cancelled
        runs = [_run(1, "no-jobs", 90 * 60), _run(2, "mixed", 90 * 60, conclusion="failure")]
        jobs = [_job(20, 2, "failed-job", 70 * 60)]
        jobs[0]["conclusion"] = "failure"
        cancelled = _job(21, 2, "cancelled-job", 5 * 60)
        cancelled["conclusion"] = "cancelled"
        jobs.append(cancelled)
        steps = [_step(20, 1, "s", 65 * 60, conclusion="failure")]
        repos = {"o/r": {"runs": runs, "jobs": jobs, "steps": steps, "pr_metrics": [], "pr_workflows": []}}
        data = MODULE.build_drilldown_data(repos, None, min_minutes=DUR_MIN)
        nojobs = next(r for r in data["runs"] if r["wf"] == "no-jobs")
        self.assertEqual(nojobs["jobs"], [])  # run with no jobs → empty list, renderJobs shows "无 job 数据"
        mixed = next(r for r in data["runs"] if r["wf"] == "mixed")
        conclusions = {j["name"]: j["conclusion"] for j in mixed["jobs"]}
        self.assertEqual(conclusions["failed-job"], "failure")
        self.assertEqual(conclusions["cancelled-job"], "cancelled")
        self.assertEqual(mixed["conclusion"], "failure")  # run-level failure preserved



class WriteDrilldownHtmlTests(unittest.TestCase):
    def test_html_escapes_names_and_has_no_premature_script_close(self):
        runs = [_run(1, "E2E </script><img>", 90 * 60)]
        jobs = [_job(10, 1, "job</script>x", 70 * 60)]
        steps = [_step(10, 1, "step </script> y", 65 * 60)]
        repos = {"o/r": {"runs": runs, "jobs": jobs, "steps": steps, "pr_metrics": [], "pr_workflows": []}}
        out = "/tmp/test-drilldown.html"
        MODULE.write_drilldown_html(out, repos, "2026-07-01", "2026-07-31", {}, "test", min_minutes=DUR_MIN)
        html = Path(out).read_text(encoding="utf-8")
        blob = html.split("const DATA=", 1)[1].split(";\nfunction esc", 1)[0]
        # our guard turns </ into <\/ so a malicious </script> never closes the tag early
        self.assertNotIn("</script>", blob)
        # the table headers are present and server-rendered
        self.assertIn("代码仓", html)
        self.assertIn("提交人", html)
        self.assertIn("Attempt开始", html)
        self.assertIn("Attempt完成", html)
        self.assertIn("Run URL", html)
        self.assertIn("NPU", html)
        self.assertIn("CPU", html)
        self.assertIn("失败机时", html)
        self.assertIn("资源卡时", html)
        self.assertIn("达标率", html)
        self.assertNotIn("未知卡数 Job", html)
        self.assertNotIn("平均耗时", html)
        self.assertNotIn("平均排队", html)
        # round-trip: undo the guard and the JSON is valid
        import json
        parsed = json.loads(blob.replace("<\\/", "</"))
        self.assertEqual(parsed["runs"][0]["wf"], "E2E </script><img>")
        self.assertEqual(parsed["runs"][0]["jobs"][0]["name"], "job</script>x")

    def test_empty_repos_data_produces_valid_html(self):
        MODULE.write_drilldown_html("/tmp/test-drilldown-empty.html", {}, "2026-07-01", "2026-07-31", {}, "t", min_minutes=DUR_MIN)
        html = Path("/tmp/test-drilldown-empty.html").read_text(encoding="utf-8")
        self.assertIn("显示 <b>0</b> 个 run", html)

    def test_title_and_tab_structure_per_repo(self):
        # two repos -> two tabs, each with a per-project header, no "下钻" wording in title
        repos = {"o/r": {"runs": [_run(1, "E2E", 90 * 60)], "jobs": [], "steps": [], "pr_metrics": [], "pr_workflows": []},
                 "a/b": {"runs": [_run(2, "CI", 80 * 60)], "jobs": [], "steps": [], "pr_metrics": [], "pr_workflows": []}}
        MODULE.write_drilldown_html("/tmp/test-drilldown-tabs.html", repos, "2026-07-01", "2026-07-31", {}, "t", min_minutes=DUR_MIN)
        html = Path("/tmp/test-drilldown-tabs.html").read_text(encoding="utf-8")
        self.assertIn("<h1>CI 效率报告</h1>", html)
        self.assertNotIn("下钻报告", html)
        # per-project header is built by JS at runtime; assert the template fragment, not a static literal
        self.assertIn(" CI效率报告</h2>", html)
        self.assertIn('class="tabs"', html)
        # JS groups by repo and renders per-repo panels
        self.assertIn("const REPOS=", html)
        self.assertIn("BY_REPO=", html)
        self.assertIn("const ri=activeRepo", html)
        self.assertIn("renderRows(ri);", html)

    def test_gantt_timeline_has_queue_and_run_bars(self):
        # renderJobs must emit a shared-axis timeline with orange queue + blue run bars
        runs = [_run(1, "E2E", 90 * 60)]
        jobs = [_job(10, 1, "build", 70 * 60)]
        steps = [_step(10, 1, "checkout", 5 * 60)]
        repos = {"o/r": {"runs": runs, "jobs": jobs, "steps": steps, "pr_metrics": [], "pr_workflows": []}}
        MODULE.write_drilldown_html("/tmp/test-drilldown-gantt.html", repos, "2026-07-01", "2026-07-31", {}, "t", min_minutes=DUR_MIN)
        html = Path("/tmp/test-drilldown-gantt.html").read_text(encoding="utf-8")
        self.assertIn('class="gantt"', html)
        self.assertIn('class="gantt-ruler"', html)
        self.assertIn('class="bar queue"', html)   # 橙色排队段
        self.assertIn('class="bar run"', html)     # 蓝色运行段
        self.assertIn('class="gantt-track"', html)
        self.assertIn(".steps { overflow-x: auto; padding", html)
        self.assertIn("overflow-wrap: anywhere", html)
        self.assertIn("grid-template-columns: 180px minmax(120px, 1fr) 220px", html)
        self.assertIn(".gantt { background: #fff; min-width: 1260px", html)
        self.assertIn("fmtT(", html)  # axis timestamp formatting

    def test_timing_causes_in_run_detail(self):
        runs = [_run(1, "E2E", 90 * 60)]
        # job1: 5min queue, 70min execution; job2: 2min queue, 30min execution
        j1 = _job(10, 1, "long-job", 70 * 60, started="2026-07-15T10:05:00Z")
        j2 = _job(11, 1, "short-job", 30 * 60, started="2026-07-15T10:02:00Z")
        steps = [_step(10, 1, "checkout", 5 * 60), _step(10, 2, "build", 60 * 60)]
        repos = {"o/r": {"runs": runs, "jobs": [j1, j2], "steps": steps, "pr_metrics": [], "pr_workflows": []}}
        data = MODULE.build_drilldown_data(repos, None, min_minutes=DUR_MIN)
        r = data["runs"][0]
        self.assertIn("timing_causes", r)
        tc = r["timing_causes"]
        self.assertGreater(len(tc), 0)
        # longest job execution should be present
        kinds = [c["kind"] for c in tc]
        self.assertIn("Job execution", kinds)
        # should be sorted by duration desc
        self.assertEqual(tc, sorted(tc, key=lambda x: -x["dur"]))

    def test_csv_export_button_and_function_present(self):
        repos = {"o/r": {"runs": [_run(1, "E2E", 90 * 60)], "jobs": [], "steps": [], "pr_metrics": [], "pr_workflows": []}}
        MODULE.write_drilldown_html("/tmp/test-drilldown-csv.html", repos, "2026-07-01", "2026-07-31", {}, "t", min_minutes=DUR_MIN)
        html = Path("/tmp/test-drilldown-csv.html").read_text(encoding="utf-8")
        self.assertIn("导出 CSV", html)
        self.assertIn("exportCSV(", html)

    def test_toggle_uses_table_row_not_empty_string(self):
        # regression: setting display='' falls back to CSS display:none, hiding the row forever
        runs = [_run(1, "E2E", 90 * 60)]
        jobs = [_job(10, 1, "build", 70 * 60)]
        steps = [_step(10, 1, "checkout", 5 * 60)]
        repos = {"o/r": {"runs": runs, "jobs": jobs, "steps": steps, "pr_metrics": [], "pr_workflows": []}}
        MODULE.write_drilldown_html("/tmp/test-drilldown-toggle.html", repos, "2026-07-01", "2026-07-31", {}, "t", min_minutes=DUR_MIN)
        html = Path("/tmp/test-drilldown-toggle.html").read_text(encoding="utf-8")
        # showing must set an explicit display that beats the .detail{display:none} rule
        self.assertIn("table-row", html)
        self.assertIn("const open=det.style.display==='table-row'", html)


class RerunTimingTests(unittest.TestCase):
    def test_drilldown_author_is_attempt_scoped(self):
        runs = [{**_run(1, "CI", 7200), "run_attempt": n} for n in (1, 2)]
        data = {"o/r": {"runs": runs, "jobs": [], "steps": [],
                        "pr_metrics": [{"id": 5, "author": "alice"}],
                        "pr_workflows": [{"pr_metric_id": 5, "run_id": 1, "run_attempt": 2}]}}
        result = MODULE.build_drilldown_data(data)
        self.assertEqual([r["author"] for r in result["runs"]], ["", "alice"])

    def test_same_job_id_is_joined_only_to_its_attempt(self):
        runs = [{**_run(1, "CI", 7200), "run_attempt": n} for n in (1, 2)]
        jobs = [{**_job(10, 1, f"job-{n}", 3600), "run_attempt": n} for n in (1, 2)]
        steps = [{**_step(10, 1, f"step-{n}", 300), "run_id": 1, "run_attempt": n} for n in (1, 2)]
        steps.append({**_step(10, 2, "wrong-run", 300), "run_id": 2, "run_attempt": 1})
        data = {"o/r": {"runs": runs, "jobs": jobs, "steps": steps, "pr_metrics": [], "pr_workflows": []}}
        report = MODULE.build_report_mode_data(data)
        self.assertEqual([(s["run_attempt"], s["step_name"], s["关联状态"]) for s in report["Step Raw"]], [(1, "step-1", "matched"), (2, "step-2", "matched"), (1, "wrong-run", "unmatched_parent_only")])
        drilldown = MODULE.build_drilldown_data(data)
        self.assertEqual([[j["name"] for j in r["jobs"]] for r in drilldown["runs"]], [["job-1"], ["job-2"]])
        self.assertEqual([r["jobs"][0]["steps"][0]["name"] for r in drilldown["runs"]], ["step-1", "step-2"])

    def test_coverage_distinguishes_threshold_and_unknown_without_zero_speedup(self):
        runs = [_run(1, "CI", 600), _run(2, "CI", 120), _run(3, "CI", None)]
        data = {"known": {"runs": runs, "jobs": []}, "unknown": {"runs": [_run(4, "CI", None)], "jobs": []}}
        report = MODULE.build_report_mode_data(data, min_duration=5)
        metrics = {row["指标"]: row for row in report["Management Metrics"]}
        self.assertEqual(metrics["Attempt耗时覆盖"]["数值"], "1/4")
        self.assertIn("未达门槛 1，未知 2", metrics["Attempt耗时覆盖"]["说明"])
        comparison = {row["仓库"]: row for row in MODULE.analyze_comparison(data)}
        self.assertEqual(comparison["unknown"]["Attempt耗时覆盖"], "0/1")
        self.assertIsNone(comparison["unknown"]["平均 Attempt耗时(分钟)"])

    def test_comparison_reports_first_and_rerun_composition(self):
        first = _run(1, "CI", 600)
        first.update(run_attempt=1)
        rerun = _run(1, "CI", 600)
        rerun.update(run_attempt=2)
        legacy = _run(2, "CI", None)
        data = {"o/r": {"runs": [first, rerun, legacy], "jobs": [], "steps": [], "pr_metrics": [], "pr_workflows": []}}
        comparison = {row["仓库"]: row for row in MODULE.analyze_comparison(data)}
        self.assertEqual(comparison["o/r"]["首跑/重跑/未知构成"], "1/1/1")
        self.assertEqual(comparison["o/r"]["总 Run 数"], 3)

    def test_comparison_emits_no_speedup_claim_when_coverage_or_composition_differs(self):
        covered = _run(1, "CI", 600)
        rerun = _run(1, "CI", 600)
        rerun.update(run_attempt=2, duration_seconds=None, attempt_runtime_seconds=None)
        data = {
            "a/full": {"runs": [covered, covered], "jobs": []},
            "b/partial": {"runs": [covered, rerun], "jobs": []},
            "c/unknown": {"runs": [_run(4, "CI", None)], "jobs": []},
        }
        rows = MODULE.analyze_comparison(data)
        for row in rows:
            for key in row:
                self.assertNotRegex(key, r"提速|提升|变化率|Δ|快|慢")
        by_repo = {row["仓库"]: row for row in rows}
        # 部分覆盖与全未知两侧都不派生可比均值，只保留各自覆盖与构成。
        self.assertEqual(by_repo["b/partial"]["Attempt耗时覆盖"], "1/2")
        self.assertEqual(by_repo["c/unknown"]["Attempt耗时覆盖"], "0/1")
        self.assertIsNone(by_repo["c/unknown"]["平均 Attempt耗时(分钟)"])
        self.assertIsNone(by_repo["c/unknown"]["P50 Attempt耗时(分钟)"])
        self.assertIsNone(by_repo["c/unknown"]["P90 Attempt耗时(分钟)"])

    def test_rerun_runtime_is_separate_from_e2e_without_database(self):
        rows = []
        for rid, start, end in [(1, '2026-07-15T10:00:00Z', '2026-07-15T11:29:18Z'),
                                (2, None, '2026-07-15T11:29:18Z'),
                                (3, '2026-07-15T10:00:00Z', None)]:
            row = _run(rid, 'E2E', 5358)
            row.update(run_attempt=2, attempt_started_at=start, attempt_completed_at=end,
                       timing_evidence={"version": 1, "runtime_seconds": 5358} if rid == 1 else None)
            rows.append(row)

        class FakeClient:
            def query(self, sql):
                return rows

        runs = MODULE.fetch_runs(FakeClient(), [1], '2026-07-01', '2026-07-31')
        self.assertEqual([r['attempt_runtime_seconds'] for r in runs], [5358, None, None])
        self.assertTrue(all(r['duration_seconds'] is None for r in runs))
        data = {'o/r': {'runs': runs, 'jobs': [], 'steps': [], 'pr_metrics': [], 'pr_workflows': []}}
        report = MODULE.build_report_mode_data(data)
        self.assertEqual([r['attempt_runtime_minutes'] for r in report['Workflow Raw']], [5358 / 60, None, None])
        self.assertTrue(all('run_e2e_minutes' not in r for r in report['Workflow Raw']))


class ReportModeTests(unittest.TestCase):
    def _repos_data(self):
        run = _run(1, "E2E", 90 * 60)
        job = _job(10, 1, "integration", 70 * 60)
        step = _step(10, 1, "Run tests", 60 * 60)
        pr = {"id": 99, "pr_number": 7, "title": "test PR", "html_url": "https://example/pr/7", "created_at": "2026-07-15T09:00:00Z", "merged_at": "2026-07-15T12:00:00Z", "ci_duration_seconds": 5400}
        return {"o/r": {"runs": [run], "jobs": [job], "steps": [step], "pr_metrics": [pr], "pr_workflows": [{"pr_metric_id": 99, "run_id": 1}]}}

    def test_report_modes_use_local_rows_and_include_all_raw_appendices(self):
        repos_data = self._repos_data()
        # Scheduled/push work has no PR link but must remain in the raw appendix.
        repos_data["o/r"]["runs"].append(_run(2, "Nightly", 30 * 60, event="schedule"))
        monthly = MODULE.build_report_mode_sheets(repos_data, "monthly_summary")
        self.assertIn("Management Summary", monthly)
        self.assertIn("Diagnostic Appendix", monthly)
        self.assertEqual({row["workflow_run_id"] for row in monthly["Workflow Raw"]}, {1, 2})
        self.assertEqual(monthly["Workflow Raw"][0]["workflow_run_id"], 1)
        self.assertEqual(monthly["Job Raw"][0]["job_id"], 10)
        self.assertEqual(monthly["Step Raw"][0]["step_name"], "Run tests")
        self.assertEqual([row["数值"] for row in monthly["Management Summary"] if str(row["指标"]).startswith("全部触发 Attempt耗时分布")], [1, 1, 0, 0])
        judgment = next(row for row in monthly["Management Summary"] if row["指标"] == "月度判定")
        self.assertEqual(judgment["数值"], "不达标")  # run 级达标率 50%（90min + 30min 成功 run）
        self.assertEqual(judgment["说明"], "主要矛盾在执行阶段")
        self.assertIn("异常", [row["指标"] for row in monthly["Management Summary"]])
        output = "/tmp/ci-effective-monthly-mode.xlsx"
        MODULE.write_excel(output, monthly)
        from openpyxl import load_workbook
        workbook = load_workbook(output, read_only=True)
        self.assertTrue({"Management Summary", "Diagnostic Appendix", "Workflow Raw", "Job Raw", "Step Raw"}.issubset(workbook.sheetnames))

    def test_workflow_e2e_distribution_counts_success_runs_per_run(self):
        repos_data = self._repos_data()
        repos_data["o/r"]["runs"].append(_run(2, "E2E", 30 * 60))                          # success 30min -> <60m
        repos_data["o/r"]["runs"].append(_run(3, "E2E", 200 * 60, conclusion="failure"))  # failed runs excluded
        repos_data["o/r"]["runs"].append(_run(4, "E2E", 2 * 60))                           # below validity threshold
        monthly = MODULE.build_report_mode_sheets(repos_data, "monthly_summary")
        summary = {row["指标"]: row for row in monthly["Management Summary"]}
        self.assertEqual([summary[f"全部触发 Attempt耗时分布 {b}"]["数值"] for b in ("<60m", "60-120m", "120-240m", ">240m")], [1, 1, 0, 0])
        self.assertEqual(summary["Attempt耗时 达标率(%)"].get("数值"), 50.0)

    def test_pr_stats_uses_envelope_ci_e2e_from_pr_metrics(self):
        pr = {"id": 5, "pr_number": 1, "title": "t", "author": "a", "created_at": "2026-07-15T09:00:00Z",
              "merged_at": "2026-07-15T12:00:00Z", "html_url": "", "conclusion": "success", "ci_duration_seconds": 5400}
        rows = MODULE.analyze_pr_stats([pr], [])
        self.assertEqual(rows[0]["CI E2E(分钟)"], 90.0)
        self.assertEqual(rows[0]["PR E2E(分钟)"], 180.0)

    def test_report_mode_raw_resource_requirement_prefers_static_configuration(self):
        monthly = MODULE.build_report_mode_sheets(
            self._repos_data(),
            "monthly_summary",
            {"o/r": [{"name": "E2E", "static_resources": {"L20": 8}}]},
        )
        self.assertEqual(monthly["Job Raw"][0]["resource_requirement"], "L20 × 8卡")

    def test_daily_mode_starts_with_current_problems_and_classifies_drag(self):
        data = self._repos_data()
        # Three executions make the job a frequent drag rather than a rare outlier.
        for index in (2, 3):
            data["o/r"]["runs"].append(_run(index, "E2E", 90 * 60))
            data["o/r"]["jobs"].append(_job(index * 10, index, "integration", 70 * 60))
        daily = MODULE.build_report_mode_sheets(data, "daily_diagnostic")
        self.assertEqual(next(iter(daily)), "Current Problems")
        self.assertIn("高频拖慢项", [row.get("drag_type") for row in daily["Current Problems"]])


if __name__ == "__main__":
    unittest.main()


class ReviewRegressionTests(unittest.TestCase):
    def test_unmatched_raw_rows_do_not_change_aggregates(self):
        from unittest.mock import patch
        run = {**_run(1, "CI", 600), "run_attempt": 1}
        job = {**_job(10, 1, "test", 3600), "run_attempt": 1, "labels": [], "card_model": "linux-aarch64-a2", "card_count": 2}
        step = {**_step(10, 1, "Run tests", 300), "run_id": 1, "run_attempt": 1}
        lost_job = {**_job(11, 1, "lost", 60), "run_attempt": 2, "labels": []}
        lost_step = {**_step(11, 2, "lost step", 60), "run_id": 1, "run_attempt": 2}

        def fetch(extra):
            with patch.object(MODULE, "fetch_runs", return_value=[run]), patch.object(MODULE, "fetch_jobs", return_value=[job] + ([lost_job] if extra else [])), patch.object(MODULE, "fetch_steps", return_value=[step] + ([lost_step] if extra else [])), patch.object(MODULE, "fetch_pr_metrics", return_value=[]), patch.object(MODULE, "fetch_pr_workflows", return_value=[]):
                return MODULE.fetch_all_for_repo(None, 1, "2026-07-01", "2026-07-31")

        baseline, extended = fetch(False), fetch(True)
        def aggregates(data):
            repos = {"o/r": data}
            return (MODULE.analyze_step_stats(data["steps"]), MODULE.build_machine_hours_rows(repos),
                    MODULE.analyze_workflow_stats(data["runs"], data["jobs"]),
                    MODULE.analyze_job_stats(data["runs"], data["jobs"]),
                    MODULE.analyze_comparison(repos))
        self.assertEqual(aggregates(baseline), aggregates(extended))
        a, b = (MODULE.build_report_mode_data({"o/r": data}) for data in (baseline, extended))
        for sheet in ("Workflow Drag Ranking", "Longest Job Summary", "Step Hotspots", "Management Metrics"):
            self.assertEqual(a[sheet], b[sheet])
        for sheet, key, expected in (("Job Raw", "job_id", 11), ("Step Raw", "job_id", 11)):
            self.assertEqual(len(b[sheet]), len(a[sheet]) + 1)
            row = b[sheet][-1]
            self.assertEqual((row[key], row["workflow_run_id"], row["run_attempt"], row["关联状态"]), (expected, 1, 2, "unmatched_parent_only"))
        self.assertEqual(b["Step Raw"][-1]["step_number"], 2)

    def test_cohort_key_is_consistent_for_missing_and_unnormalized_values(self):
        cases = [({"workflow_file": None, "workflow_path": None, "name": None}, [], ("未知", "")),
                 ({"workflow_file": "", "workflow_path": "", "name": "CI"}, [], ("CI", "")),
                 ({"workflow_file": "e2e.yml", "name": "dynamic name"}, [{"file": "e2e.yml", "name": "Canonical", "comparison_name": "Nightly"}], ("Canonical", "e2e.yml"))]
        for updates, entries, expected in cases:
            with self.subTest(updates=updates):
                run = {**_run(1, "CI", 600, "schedule"), **updates}
                data = {"o/r": {"runs": [run], "jobs": [], "steps": []}}
                report = MODULE.build_report_mode_sheets(data, "monthly_summary", {"o/r": entries})
                raw, ranked = report["Workflow Raw"][0], report["Diagnostic Appendix"][0]
                stats = MODULE.analyze_workflow_stats([run], [], repo="o/r", workflows=entries)[0]
                self.assertEqual((raw["workflow_name"], raw["workflow_file"]), expected)
                self.assertEqual((ranked["workflow_name"], ranked["workflow_file"], ranked["scope"]), (raw["workflow_name"], raw["workflow_file"], raw["scope"]))
                self.assertEqual((stats["工作流"], stats["工作流文件"], stats["统计范围"]), (raw["workflow_name"], raw["workflow_file"], raw["scope"]))

    def test_cohort_surfaces_and_timing(self):
        import contextlib
        import io
        import tempfile
        entries = {"o/r": [{"name": "CI", "file": "e2e.yml", "comparison_name": "Nightly"},
                           {"name": "CI", "file": "other.yml"}]}
        runs = [{**_run(1, "CI", None, "schedule"), "run_attempt": 1},
                {**_run(1, "CI", None, "schedule"), "run_attempt": 2},
                {**_run(2, "CI", None, "pull_request"), "run_attempt": 1},
                {**_run(3, "CI", None, "pull_request"), "run_attempt": None, "timing_source": "parent_fallback"},
                {**_run(4, "CI", None, "push"), "workflow_file": "other.yml", "run_attempt": 1}]
        jobs = [{**_job(i, r["id"], "test", None), "run_attempt": r["run_attempt"], "queue_duration_seconds": None, "created_at": None} for i, r in enumerate(runs, 1)]
        data = {"o/r": {"runs": runs, "jobs": jobs, "steps": []}}
        stats = MODULE.analyze_workflow_stats(runs, jobs, repo="o/r", workflows=entries["o/r"])
        scheduled = next(r for r in stats if r["工作流文件"] == "e2e.yml" and r["统计范围"] == "定时 Nightly")
        self.assertIsNone(scheduled["调度周期(分钟)"])
        self.assertEqual(scheduled["排队覆盖"], "0/2")
        for column in ("平均排队(分钟)", "P50 排队(分钟)", "P90 排队(分钟)"):
            self.assertIsNone(scheduled[column])
        pr = next(r for r in stats if r["统计范围"] == "其他触发（pull_request）")
        self.assertEqual(pr["运行次数"], 1)
        self.assertEqual(next(r for r in stats if r["统计范围"] == "历史记录（pull_request）")["运行次数"], 1)
        later = {**runs[0], "id": 9, "created_at": "2026-07-16T10:00:00Z"}
        self.assertEqual(next(r for r in MODULE.analyze_workflow_stats(runs + [later], jobs, repo="o/r", workflows=entries["o/r"]) if r["统计范围"] == "定时 Nightly")["调度周期(分钟)"], 1440)
        comparison = MODULE.analyze_comparison(data, entries)[0]
        self.assertEqual(comparison["统计范围"], "全部触发")
        self.assertEqual(sum(int(part.rsplit(": ", 1)[1]) for part in comparison["Workflow cohort 分布"].split("；")), comparison["总 Run 数"])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            MODULE.print_summary(data, entries)
        self.assertIn("CI / e2e.yml / 定时 Nightly: 2 次", out.getvalue())
        self.assertIn("CI / other.yml / 全部触发: 1 次", out.getvalue())
        daily = MODULE.build_report_mode_sheets(data, "daily_diagnostic", entries)
        row = next(r for r in daily["Daily Drill-down"] if r["scope"] == "定时 Nightly")
        self.assertEqual(row["timing_coverage"], "0/2")
        self.assertIsNone(row["avg_runtime_minutes"])
        self.assertTrue(all(set(r) == set(daily["Current Problems"][0]) for r in daily["Current Problems"]))
        job_row = MODULE.analyze_job_stats(runs, jobs, repo="o/r", workflows=entries["o/r"])[0]
        self.assertIsNone(job_row["平均排队(分钟)"])
        self.assertEqual(job_row["排队覆盖"], "0/2")
        with tempfile.TemporaryDirectory() as d:
            path = str(Path(d) / "out.html")
            MODULE.write_html_report(path, "o/r", "2026-07-01", "2026-07-31", runs, jobs, [], None, False, 0, "", entries["o/r"])
            html = Path(path).read_text()
            self.assertIn("定时 Nightly", html)
            self.assertIn("其他触发（pull_request）", html)

    def test_event_distribution_and_raw_unmatched(self):
        from unittest.mock import patch
        runs = [{**_run(i, "CI", 600, event), "run_attempt": 1} for i, event in enumerate(("schedule", "pull_request", None), 1)]
        unmatched = {**_job(10, 1, "lost", 60), "run_attempt": 2}
        step = {**_step(10, 1, "lost step", 60), "run_id": 1, "run_attempt": 2}
        with patch.object(MODULE, "fetch_runs", return_value=runs), patch.object(MODULE, "fetch_jobs", return_value=[unmatched]), patch.object(MODULE, "fetch_steps", return_value=[step]), patch.object(MODULE, "fetch_pr_metrics", return_value=[]), patch.object(MODULE, "fetch_pr_workflows", return_value=[]):
            fetched = MODULE.fetch_all_for_repo(None, 1, "2026-07-01", "2026-07-31")
        report = MODULE.build_report_mode_data({"o/r": fetched})
        self.assertEqual((report["Job Raw"][0]["run_attempt"], report["Job Raw"][0]["关联状态"]), (2, "unmatched_parent_only"))
        self.assertEqual((report["Step Raw"][0]["run_attempt"], report["Step Raw"][0]["关联状态"]), (2, "unmatched_parent_only"))
        self.assertEqual(MODULE.analyze_workflow_stats(runs, [])[0]["触发类型"], "pull_request: 1；schedule: 1；unknown: 1")

    def test_nightly_flag_does_not_change_independent_totals(self):
        runs = [{**_run(i, "CI", 600, event), "run_attempt": 1} for i, event in enumerate(("schedule", "pull_request", "push"), 1)]
        jobs = [{**_job(i, i, "test", 3600), "run_attempt": 1, "labels": [], "card_model": "linux-aarch64-a2", "card_count": 2} for i in range(1, 4)]
        steps = [{**_step(i, 1, "Run tests", 300), "run_id": i, "run_attempt": 1} for i in range(1, 4)]
        prs = [{"id": 10, "pr_number": 1, "ci_duration_seconds": 5400}]
        data = {"o/r": {"runs": runs, "jobs": jobs, "steps": steps, "pr_metrics": prs}}
        plain = {"o/r": [{"name": "CI", "file": "e2e.yml"}]}
        nightly = {"o/r": [{"name": "CI", "file": "e2e.yml", "comparison_name": "Nightly"}]}
        a, b = MODULE.analyze_comparison(data, plain)[0], MODULE.analyze_comparison(data, nightly)[0]
        self.assertEqual((a["平均 CI 时长(分钟)"], a["总 Job 数"]), (b["平均 CI 时长(分钟)"], b["总 Job 数"]))
        a_report = MODULE.build_report_mode_data(data, plain)
        b_report = MODULE.build_report_mode_data(data, nightly)
        self.assertEqual(sum(row["execution_minutes"] for row in a_report["Step Raw"]), 15)
        self.assertEqual(sum(row["execution_minutes"] for row in a_report["Step Raw"]), sum(row["execution_minutes"] for row in b_report["Step Raw"]))
        self.assertEqual(sum(row["execution_minutes"] for row in a_report["Job Raw"]), sum(row["execution_minutes"] for row in b_report["Job Raw"]))
        self.assertEqual(a["平均 CI 时长(分钟)"], 90)
        def totals(config):
            # Match the report pipeline: classification uses config; resource and generic
            # step aggregation consume the same original all-event inputs.
            MODULE.build_report_mode_data(data, config)
            return (MODULE.analyze_comparison(data, config)[0]["平均 CI 时长(分钟)"],
                    MODULE.build_machine_hours_rows(data)[0]["加速卡机时"],
                    MODULE.analyze_step_stats(steps)[0]["执行次数"])
        self.assertEqual(totals(plain), (90, 5.5, 3))
        self.assertEqual(totals(plain), totals(nightly))

    def test_daily_union_schema_without_workflows(self):
        from unittest.mock import patch
        fake = {"Workflow Drag Ranking": [], "Longest Job Summary": [{"job_name": "j", "run_count": 1}], "Step Hotspots": [{"step_name": "s", "run_count": 1}], "Workflow Raw": [], "Job Raw": [], "Step Raw": []}
        with patch.object(MODULE, "build_report_mode_data", return_value=fake):
            rows = MODULE.build_report_mode_sheets({}, "daily_diagnostic")["Current Problems"]
        self.assertEqual(len(rows), 2)
        self.assertEqual(set(rows[0]), set(rows[1]))
        self.assertEqual(rows[1]["step_name"], "s")

    def test_step_without_run_identity_never_enters_aggregates(self):
        run = {**_run(1, "CI", 600), "run_attempt": None}
        job = {**_job(10, 1, "test", 300), "run_attempt": None}
        linked_step = {**_step(10, 1, "linked", 60), "run_id": 1, "run_attempt": None}
        orphan_step = {**_step(10, 2, "orphan", 60), "run_id": None, "run_attempt": None}
        data = {"o/r": {"runs": [run], "jobs": [job], "steps": [linked_step, orphan_step]}}
        report = MODULE.build_report_mode_data(data)
        self.assertEqual([(s["step_name"], s["关联状态"]) for s in report["Step Raw"]],
                         [("linked", "matched"), ("orphan", "unmatched_parent_only")])
        self.assertEqual([row["step_name"] for row in report["Step Hotspots"]], ["linked"])

    def test_all_trigger_unknown_distribution_is_blank(self):
        report = MODULE.build_report_mode_data({"o/r": {"runs": [], "jobs": []}})
        metrics = {row["指标"]: row for row in report["Management Metrics"]}
        self.assertEqual(metrics[">240m 长尾占比(%)"]["数值"], "")
        for bucket in ("<60m", "60-120m", "120-240m", ">240m"):
            self.assertEqual(metrics[f"全部触发 Attempt耗时分布 {bucket}"]["说明"], "")

    def test_exact_threshold_is_eligible_everywhere(self):
        run = _run(1, "CI", 300, event="schedule")
        run["run_attempt"] = 1
        entries = {"o/r": [{"name": "CI", "file": "e2e.yml", "comparison_name": "Nightly"}]}
        stats = MODULE.analyze_workflow_stats([run], [], min_duration=5, repo="o/r", workflows=entries["o/r"])[0]
        self.assertEqual((stats["Attempt耗时覆盖"], stats["Attempt耗时未达门槛"]), ("1/1", 0))
        metrics = {row["指标"]: row for row in MODULE.build_report_mode_data(
            {"o/r": {"runs": [run], "jobs": []}}, entries, 5)["Management Metrics"]}
        self.assertEqual(metrics["定时 Nightly Attempt耗时覆盖"]["数值"], "1/1")

    def test_overview_reports_queue_coverage(self):
        row = MODULE.build_overview([{
            "repo": "o/r", "workflow_name": "CI", "total_run_count": 1, "success_run_count": 1,
            "total_job_count": 3, "success_job_count": 2, "min_duration": 5,
            "durations": [10], "queues": [1],
        }])[0]
        self.assertEqual(row["排队覆盖率"], "1/2")

    def test_default_workflow_stats_do_not_add_runtime_average(self):
        stats = MODULE.analyze_workflow_stats([_run(1, "CI", 600)], [], repo="o/r",
                                              workflows=[{"name": "CI", "file": "e2e.yml"}])[0]
        self.assertIn("平均Attempt耗时(分钟)", stats)
        self.assertNotIn("E2E覆盖", stats)


class AttemptDurationContractTests(unittest.TestCase):
    def test_attempt_duration_uses_own_runtime_and_excludes_idle_gap(self):
        first = {**_run(1, "CI", 600, created="2026-12-01T10:00:00Z"),
                 "run_attempt": 1, "attempt_runtime_seconds": 600,
                 "duration_seconds": 86400, "queue_duration_seconds": 7200}
        rerun = {**_run(1, "CI", 300, created="2026-12-01T10:00:00Z"),
                 "run_attempt": 2, "attempt_runtime_seconds": 300,
                 "duration_seconds": 86400, "queue_duration_seconds": 7200,
                 "attempt_started_at": "2026-12-03T10:00:00Z"}
        stats = MODULE.analyze_workflow_stats([first, rerun], [], min_duration=0, repo="o/r",
                                              workflows=[{"name": "CI", "file": "e2e.yml"}])[0]
        self.assertEqual(stats["运行次数"], 2)
        self.assertEqual(stats["Attempt耗时覆盖"], "2/2")
        self.assertEqual(stats["Attempt耗时未知"], 0)
        self.assertAlmostEqual(stats["平均Attempt耗时(分钟)"], 7.5)
        self.assertAlmostEqual(stats["P50 Attempt耗时(分钟)"], 7.5)

        thresholded = MODULE.analyze_workflow_stats([first, rerun], [], min_duration=6, repo="o/r",
                                                   workflows=[{"name": "CI", "file": "e2e.yml"}])[0]
        self.assertEqual(thresholded["Attempt耗时覆盖"], "1/2")
        self.assertEqual(thresholded["Attempt耗时未达门槛"], 1)
        self.assertEqual(thresholded["Attempt耗时未知"], 0)
        report = MODULE.build_report_mode_data(
            {"o/r": {"runs": [first, rerun], "jobs": []}},
            {"o/r": [{"name": "CI", "file": "e2e.yml"}]}, min_duration=0)
        self.assertEqual([row["attempt_runtime_minutes"] for row in report["Workflow Raw"]], [10.0, 5.0])
        self.assertTrue(all("run_e2e_minutes" not in row for row in report["Workflow Raw"]))

    def test_missing_and_zero_attempt_runtime_are_separate(self):
        missing = {**_run(1, "CI", None), "run_attempt": 1, "attempt_runtime_seconds": None}
        zero = {**_run(2, "CI", 0), "run_attempt": 1, "attempt_runtime_seconds": 0}
        stats = MODULE.analyze_workflow_stats([missing, zero], [], min_duration=5, repo="o/r",
                                              workflows=[{"name": "CI", "file": "e2e.yml"}])[0]
        self.assertEqual(stats["Attempt耗时覆盖"], "0/2")
        self.assertEqual(stats["Attempt耗时未达门槛"], 1)
        self.assertEqual(stats["Attempt耗时未知"], 1)
        self.assertIsNone(stats["平均Attempt耗时(分钟)"])
        zero_ok = MODULE.analyze_workflow_stats([zero], [], min_duration=0, repo="o/r",
                                                workflows=[{"name": "CI", "file": "e2e.yml"}])[0]
        self.assertEqual(zero_ok["Attempt耗时覆盖"], "1/1")
        self.assertEqual(zero_ok["平均Attempt耗时(分钟)"], 0)


class NightlyCohortTests(unittest.TestCase):
    def test_mixed_and_empty_schedule(self):
        entries = [{"name": "CI", "file": "e2e.yml", "comparison_name": "Nightly"},
                   {"name": "CI", "file": "gpu.yml", "comparison_name": "Nightly"}]
        runs = []
        for rid, event, attempt, conclusion, duration in [(1, "schedule", 1, "failure", 120),
                (1, "schedule", 2, None, None), (2, "pull_request", 1, "success", 600),
                (3, "workflow_dispatch", 1, "success", 600), (4, None, 1, "failure", None)]:
            run = _run(rid, "CI", duration, event=event, conclusion=conclusion)
            run.update(run_attempt=attempt, attempt_runtime_seconds=120 if rid == 1 and attempt == 1 else None)
            runs.append(run)
        other = _run(5, "CI", 600, event="pull_request")
        other.update(run_attempt=1, workflow_file="gpu.yml")
        runs.append(other)
        historical = _run(6, "CI", None, event="schedule")
        historical.update(run_attempt=None, timing_source="parent_fallback")
        runs.append(historical)
        job = _job(1, 1, "test", 120); job["run_attempt"] = 1
        rows = MODULE.analyze_workflow_stats(runs, [job], repo="o/r", workflows=entries)
        scheduled = next(r for r in rows if r["工作流文件"] == "e2e.yml" and r["统计范围"] == "定时 Nightly")
        self.assertEqual(scheduled["运行次数"], 2)
        self.assertEqual(scheduled["结论分布"], "failure: 1；unknown: 1")
        self.assertEqual(scheduled["Attempt耗时覆盖"], "1/2")
        self.assertEqual(scheduled["执行Attempt覆盖"], "1/2")
        gpu = next(r for r in rows if r["工作流文件"] == "gpu.yml" and r["统计范围"] == "定时 Nightly")
        self.assertEqual(gpu["运行次数"], 0)
        self.assertIsNone(gpu["平均Attempt耗时(分钟)"])
        self.assertEqual(sum(r["运行次数"] for r in rows), len(runs))
        report = MODULE.build_report_mode_data({"o/r": {"runs": runs, "jobs": [job]}}, {"o/r": entries})
        metrics = {r["指标"]: r for r in report["Management Metrics"]}
        self.assertEqual(metrics["定时 Nightly Attempt耗时覆盖"]["数值"], "0/0")
        self.assertEqual(metrics["定时 Nightly Attempt耗时分布 <60m"]["说明"], "无达标样本，不计算占比")

    def test_schedule_buckets_keep_success_and_duration_threshold(self):
        entries = [{"name": "CI", "file": "e2e.yml", "comparison_name": "Nightly"}]
        runs = []
        for rid, event, conclusion, duration in [(1, "schedule", "success", 600),
                (2, "schedule", "success", 60), (3, "schedule", "success", None),
                (4, "schedule", "failure", 7200), (5, "pull_request", "success", 7200)]:
            run = _run(rid, "CI", duration, event=event, conclusion=conclusion)
            run["run_attempt"] = 1
            runs.append(run)
        metrics = {r["指标"]: r for r in MODULE.build_report_mode_data(
            {"o/r": {"runs": runs, "jobs": []}}, {"o/r": entries}, 5)["Management Metrics"]}
        self.assertEqual(metrics["定时 Nightly Attempt耗时覆盖"]["数值"], "1/3")
        self.assertEqual(metrics["定时 Nightly Attempt耗时分布 <60m"]["数值"], 1)
        self.assertEqual(metrics["定时 Nightly Attempt耗时分布 <60m"]["说明"], "100.0%")
        self.assertEqual(metrics["全部触发 Attempt耗时分布 120-240m"]["数值"], 1)
        self.assertEqual(MODULE.workflow_group_key(runs[0], "o/r", [])[3], "全部触发")
