# SPDX-License-Identifier: MIT
# Copyright (c) 2026 naturalTuna — https://github.com/naturalTuna/pgplanwise
"""옛 이름(pgtune)으로 쓰던 것이 계속 동작하는지: 실행 파일, 환경변수, 예전에 만든 파일."""

import json
import os
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import pgplanwise  # noqa: E402
import trend  # noqa: E402
import upgrade  # noqa: E402

LOG = ('2027-01-01 00:00:00 UTC [1] LOG:  duration: 5000.000 ms  plan:\n'
       '\t{"Query Text": "SELECT * FROM t", "Plan": {"Node Type": "Seq Scan", "Relation Name": "t", "Alias": "t", '
       '"Startup Cost": 0.0, "Total Cost": 10.0, "Plan Rows": 1, "Plan Width": 4}}\n')


def run(script, *args, cwd=None, **env):
    e = {k: v for k, v in os.environ.items() if not k.startswith(("PGTUNE_", "PGPLANWISE_"))}
    e.update(LC_ALL="C.UTF-8", **env)
    p = subprocess.run([sys.executable, os.path.join(ROOT, script)] + list(args), env=e, cwd=cwd,
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    return p.returncode, p.stdout.decode("utf-8"), p.stderr.decode("utf-8")


class OldNameTest(unittest.TestCase):
    def test_old_script(self):
        self.assertEqual(run("pgtune.py", "--version"), (0, f"pgplanwise {pgplanwise.VERSION}\n", ""))

    def test_log_folder(self):
        for script, want in (("pgplanwise.py", "pgplanwise_log"), ("pgtune.py", "pgtune_log")):
            with tempfile.TemporaryDirectory() as d:
                with open(os.path.join(d, "pg.log"), "w") as f:
                    f.write(LOG)
                rc, _, err = run(script, "plan-log", "--file", "pg.log", cwd=d)
                self.assertEqual(rc, 0, err)
                self.assertEqual(sorted(os.listdir(d)), sorted(["pg.log", want]))

    def test_old_environment(self):
        self.assertIn("Rule-based", run("pgplanwise.py", "--help", PGTUNE_LANG="en")[1])
        self.assertIn("규칙 기반", run("pgplanwise.py", "--help", PGTUNE_LANG="en", PGPLANWISE_LANG="ko")[1])
        code = "import pgexec; print(pgexec.STATEMENT_TIMEOUT, pgexec.LOCK_TIMEOUT)"
        e = dict(os.environ, PGTUNE_STATEMENT_TIMEOUT="7s", PGTUNE_LOCK_TIMEOUT="3s", PYTHONPATH=ROOT)
        e.pop("PGPLANWISE_STATEMENT_TIMEOUT", None)
        e.pop("PGPLANWISE_LOCK_TIMEOUT", None)
        self.assertEqual(subprocess.check_output([sys.executable, "-c", code], env=e).decode().split(), ["7s", "3s"])

    def test_old_files(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "f.json")
            for load, kind, ver in ((trend.load, "capture", trend.SCHEMA_VERSION),
                                    (upgrade.load_snapshot, "snapshot", upgrade.SCHEMA_VERSION)):
                for name in ("pgtune", "pgplanwise"):
                    with open(p, "w") as f:
                        json.dump({"kind": f"{name}_{kind}", "schema_version": ver}, f)
                    self.assertEqual(load(p)["kind"], f"{name}_{kind}")


if __name__ == "__main__":
    unittest.main()
