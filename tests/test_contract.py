# -*- coding: utf-8 -*-
# SPDX-License-Identifier: MIT
# Copyright (c) 2026 naturalTuna — https://github.com/naturalTuna/pgplanwise
"""1.x 에서 바뀌면 안 되는 것 (docs/compat.md). 여기 적힌 항목을 지워야 통과한다면 2.0 이 필요하다는 뜻."""
import ast
import glob
import io
import json
import os
import re
import subprocess
import sys
import unittest
from contextlib import redirect_stderr

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import pgexec  # noqa: E402
import pgplanwise  # noqa: E402

DSN = os.environ.get("PGPLANWISE_TEST_DSN")

OPTIONS = {
    "tune": "--dsn --sql --format --analyze --no-analyze --no-hint --no-hypo --no-stats --no-log",
    "workload": "--dsn --format --top --sort --min-calls --db --search-path --write-cost-us --node --no-log",
    "snapshot": "--dsn --out --force --queries --top --sort --min-calls --db --search-path",
    "compare": "--before --dsn --after --db --search-path --all --format --no-log",
    "analyze": "--dsn --sql --plan-file --format --analyze --no-analyze",
    "verify": "--dsn --sql --format --index",
    "hint": "--dsn --sql --format --analyze --no-analyze --hint --advice --expect",
    "stats": "--dsn --sql --format",
    "index-check": "--dsn --format --min-scans --exact-bloat --node",
    "plan-log": "--file --dsn --top --min-ms --log-db --search-path --write-cost-us --format --no-log",
    "effect": "--before --dsn --min-calls --format --no-log",
    "health": "--dsn --format --ram --only --no-log",
    "rules": "--dump --check",
    "rewrite": "--dsn --sql --top --sort --min-calls --db --search-path --format",
    "script": "--in --out --index --with-cleanup --force",
    "capture": "--dsn --dir --db",
    "trend": "--dir --file --db --format",
    "report": "--in --out --title --author --force",
}
FIELDS = {
    "tune": "diagnosis stats extended_statistics index_verified recommended_indexes index_failed experiments",
    "analyze": "planning_time_ms execution_time_ms analyzed settings relations findings hotspots index_candidates "
               "hint_experiments",
    "verify": "index_ddl baseline_cost indexed_cost improvement_pct adopted_by_planner scan_before scan_after",
    "stats": "tables",
    "index-check": "database server_version stats_since nodes nodes_missing issues",
    "health": "database server_version standby stats_since ram_bytes ram_source summary findings skipped",
}
HEAD = ["schema_version", "command", "generated_at"]


def read(name):
    with open(os.path.join(ROOT, name), encoding="utf-8") as f:
        return f.read()


class ContractTest(unittest.TestCase):
    def test_commands_and_options_kept(self):
        subs = pgplanwise.build_parser()._subparsers._group_actions[0].choices
        for cmd, opts in OPTIONS.items():
            have = {o for a in subs[cmd]._actions for o in a.option_strings}
            self.assertEqual(set(opts.split()) - have, set(), cmd)

    def test_versions_match(self):
        self.assertIn(f'version="{pgplanwise.VERSION}"', read("setup.py"))
        self.assertEqual(json.loads(read("manifest.json"))["version"], pgplanwise.VERSION)
        self.assertIn(f"## [{pgplanwise.VERSION}] - ", read("CHANGELOG.md"))

    def test_all_modules_packaged(self):
        """설치(pip) 했을 때 빠지는 모듈이 없어야 함."""
        mods = {os.path.basename(p)[:-3] for p in glob.glob(os.path.join(ROOT, "*.py"))} - {"setup"}
        self.assertEqual(mods, set(re.findall(r'"(\w+)"', re.search(r"py_modules=\[(.*?)\]", read("setup.py"), re.S).group(1))))

    def test_python36_syntax(self):
        """RHEL / Rocky 8 의 기본 python3 (3.6) 에서 읽히는 문법인지. 실제 실행은 CI 의 EL8 작업에서 확인."""
        for p in glob.glob(os.path.join(ROOT, "*.py")):
            with open(p, encoding="utf-8") as f:
                src = f.read()
            self.assertNotRegex(src, r"(?m)^from __future__ import annotations", p)
            if sys.version_info >= (3, 8):
                ast.parse(src, p, feature_version=(3, 6))

    def test_usage_error_is_2(self):
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as cm:
            pgplanwise.build_parser().parse_args(["workload"])
        self.assertEqual(cm.exception.code, 2)

    @unittest.skipUnless(DSN, "PGPLANWISE_TEST_DSN 미설정")
    def test_json(self):
        pgexec.run_psql(DSN, "DROP SCHEMA IF EXISTS pgplanwise_ct CASCADE; CREATE SCHEMA pgplanwise_ct;"
                             "CREATE TABLE pgplanwise_ct.t AS SELECT g AS a, g AS b FROM generate_series(1, 20000) g;"
                             "CREATE EXTENSION IF NOT EXISTS hypopg; ANALYZE pgplanwise_ct.t;")
        sql = ["--sql", "SELECT * FROM pgplanwise_ct.t WHERE a = 5"]
        args = {"tune": sql + ["--no-log"], "analyze": sql, "stats": sql, "index-check": [], "health": ["--no-log"],
                "verify": sql + ["--index", "CREATE INDEX ON pgplanwise_ct.t (a)"]}
        doc = read("docs/json.md")
        try:
            for cmd, extra in args.items():
                out = subprocess.run([sys.executable, os.path.join(ROOT, "pgplanwise.py"), cmd, "--dsn", DSN,
                                      "--format", "json"] + extra, stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8")
                self.assertEqual(out.returncode, 0, out.stderr)
                r = json.loads(out.stdout)                       # stdout 에는 JSON 만
                self.assertEqual(list(r)[:3], HEAD)
                self.assertEqual((r["schema_version"], r["command"]), (1, cmd))
                self.assertEqual(set(FIELDS[cmd].split()) - set(r), set(), cmd)
                self.assertEqual([k for k in r if f"`{k}`" not in doc], [], cmd)
        finally:
            pgexec.run_psql(DSN, "DROP SCHEMA pgplanwise_ct CASCADE;")

    @unittest.skipUnless(DSN, "PGPLANWISE_TEST_DSN 미설정")
    def test_failure_is_1_and_stdout_empty(self):
        out = subprocess.run([sys.executable, os.path.join(ROOT, "pgplanwise.py"), "analyze", "--dsn", DSN, "--format", "json",
                              "--sql", "SELECT * FROM no_such_table"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8")
        self.assertEqual((out.returncode, out.stdout), (1, ""))
        self.assertIn("no_such_table", out.stderr)


if __name__ == "__main__":
    unittest.main()
