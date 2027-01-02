# -*- coding: utf-8 -*-
# SPDX-License-Identifier: MIT
# Copyright (c) 2026 naturalTuna — https://github.com/naturalTuna/pgplanwise
"""화면 언어와 UTF-8 이 아닌 환경."""
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import lang  # noqa: E402
import pgplanwise  # noqa: E402

DSN = os.environ.get("PGPLANWISE_TEST_DSN")
KO = re.compile("[가-힣]")
DEAD = "host=127.0.0.1 port=1 dbname=x user=y connect_timeout=2"


def run(*args, **env):
    e = {k: v for k, v in os.environ.items()
         if k not in ("LANG", "LC_ALL", "LC_CTYPE", "PGPLANWISE_LANG", "PYTHONUTF8", "PYTHONIOENCODING")}
    e.update(env)
    return subprocess.run([sys.executable, os.path.join(ROOT, "pgplanwise.py")] + [a.encode("utf-8") for a in args], env=e,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE)


class LangTest(unittest.TestCase):
    def test_detect(self):
        for env, want in (({"LANG": "ko_KR.UTF-8"}, "ko"), ({"LANG": "en_US.utf8"}, "ko"), ({}, "en"), ({"LANG": "C"}, "en"),
                          ({"LANG": "ko_KR.UTF-8", "LC_ALL": "C"}, "en"), ({"LANG": "ko_KR.eucKR"}, "en"),
                          ({"LANG": "C", "LC_CTYPE": "C.UTF-8"}, "en"), ({"LANG": "C.UTF-8"}, "ko"),
                          ({"LANG": "C", "PGPLANWISE_LANG": "ko"}, "ko"), ({"LANG": "ko_KR.UTF-8", "PGPLANWISE_LANG": "en"}, "en")):
            self.assertEqual(lang.detect(env), want, env)

    def test_option_anywhere(self):
        self.assertEqual(lang.take_option(["--lang", "en", "health"]), ("en", ["health"]))
        self.assertEqual(lang.take_option(["health", "--lang=ko", "--no-log"]), ("ko", ["health", "--no-log"]))
        self.assertEqual(lang.take_option(["--lang", "jp"]), (None, ["--lang", "jp"]))
        self.assertEqual(run("--lang", "jp", "rules").returncode, 2)

    def test_help_has_no_korean_in_english(self):
        try:
            lang.current = "en"
            p = pgplanwise.build_parser()
            subs = p._subparsers._group_actions[0]
            for name, text in [("pgplanwise", p.format_help())] + [(n, s.format_help()) for n, s in subs.choices.items()]:
                left = [x for x in text.splitlines() if KO.search(x)]
                self.assertEqual([x for x in left if "성능 점검 리포트" not in x], [], name)
        finally:
            lang.current = "ko"

    def test_help_follows_locale(self):
        for env, args, korean in (({"LC_ALL": "C"}, [], False), ({"LANG": "C.UTF-8"}, [], True),
                                  ({"LANG": "C.UTF-8"}, ["--lang", "en"], False), ({"LC_ALL": "C"}, ["--lang", "ko"], True)):
            r = run("health", "--help", *args, **env)
            self.assertEqual(bool(KO.search(r.stdout.decode("utf-8"))), korean, (env, args))

    def test_every_error_is_translated(self):
        """raise 에 한국어만 쓰면 걸림 (lang.t 로 감쌀 것)."""
        import ast
        import glob
        for path in glob.glob(os.path.join(ROOT, "*.py")):
            with open(path, encoding="utf-8") as f:
                tree = ast.parse(f.read())

            def visit(n, inside):
                if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "t" \
                        and getattr(n.func.value, "id", "") == "lang":
                    self.assertFalse(any(KO.search(str(c.value)) for c in ast.walk(n.args[1])
                                         if isinstance(c, ast.Constant)), f"{path}:{n.lineno} 영어 문구에 한글")
                    return
                if inside and isinstance(n, ast.Constant) and isinstance(n.value, str):
                    self.assertFalse(KO.search(n.value), f"{path}:{n.lineno} {n.value}")
                for c in ast.iter_child_nodes(n):
                    visit(c, inside or isinstance(n, ast.Raise))
            visit(tree, False)

    def test_connection_failure(self):
        r = run("health", "--dsn", DEAD, "--no-log", LANG="C")
        self.assertEqual(r.returncode, 1)
        self.assertIn(b"ERROR: cannot connect to the database", r.stderr)
        self.assertNotRegex(r.stderr.decode(), KO)
        self.assertIn("DB 접속 실패", run("health", "--dsn", DEAD, "--no-log", "--lang", "ko").stderr.decode())

    def test_psql_missing(self):
        r = run("health", "--dsn", DEAD, "--no-log", PATH="/nonexistent")
        self.assertEqual((r.returncode, b"psql not found" in r.stderr), (1, True))

    def test_output_never_crashes(self):
        """한글을 못 쓰는 출력 인코딩이어도 죽지 않음."""
        for env in ({"LC_ALL": "C", "PYTHONCOERCECLOCALE": "0", "PYTHONUTF8": "0"}, {"PYTHONIOENCODING": "ascii:strict"},
                    {"PYTHONIOENCODING": "latin-1"}, {"PYTHONIOENCODING": "euc-kr"}):
            for args in (["--lang", "ko", "--help"], ["rules"]):
                r = run(*args, **env)
                self.assertEqual(r.returncode, 0, (env, args, r.stderr[-300:]))
                self.assertRegex(r.stdout.decode("euc-kr" if env.get("PYTHONIOENCODING") == "euc-kr" else "utf-8"), KO)

    def test_json_is_utf8(self):
        plan = [{"Plan": {"Node Type": "Seq Scan", "Relation Name": "주문", "Alias": "주문", "Plan Rows": 1, "Total Cost": 1}}]
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "p.json")
            with open(p, "w", encoding="utf-8") as f:
                json.dump(plan, f)
            r = run("analyze", "--plan-file", p, "--format", "json", PYTHONIOENCODING="euc-kr")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("주문", json.dumps(json.loads(r.stdout.decode("utf-8")), ensure_ascii=False))


@unittest.skipUnless(DSN, "PGPLANWISE_TEST_DSN 없음")
class KoreanSqlTest(unittest.TestCase):
    def test_korean_sql_in_any_locale(self):
        """명령줄의 한글 SQL 이 로케일과 상관없이 그대로 전달됨."""
        sql = 'SELECT 1 FROM "없는테이블"'
        for env in ({"LANG": "C"}, {"LC_ALL": "C", "PYTHONCOERCECLOCALE": "0", "PYTHONUTF8": "0"}, {"LANG": "C.UTF-8"}):
            r = run("analyze", "--dsn", DSN, "--sql", sql, **env)
            self.assertEqual(r.returncode, 1)
            self.assertIn('"없는테이블"', r.stderr.decode("utf-8"), env)


if __name__ == "__main__":
    unittest.main()
