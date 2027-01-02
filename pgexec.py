#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# SPDX-License-Identifier: MIT
# Copyright (c) 2026 naturalTuna — https://github.com/naturalTuna/pgplanwise
"""
pgexec.py  —  psql 실행 공통부

  - DSN 의 password 는 argv 대신 PGPASSWORD 환경변수로 넘긴다 (ps 로 비번 노출 방지)
  - ON_ERROR_STOP=1, statement_timeout / lock_timeout 기본 적용 (PGOPTIONS)
  - 값은 psql 변수(-v name=value)로 넘기고 스크립트에서 :'name' 으로 받는다
    → 문자열을 SQL 에 직접 이어붙이지 않음 (SQL 삽입 방지)

  설정: PGPLANWISE_STATEMENT_TIMEOUT (기본 5min), PGPLANWISE_LOCK_TIMEOUT (기본 5s)
        set_timeouts() 로 CLI 에서 변경
"""

import os
import re
import subprocess
from urllib.parse import unquote

import lang
import sqlguard

STATEMENT_TIMEOUT = os.environ.get("PGPLANWISE_STATEMENT_TIMEOUT", "5min")
LOCK_TIMEOUT = os.environ.get("PGPLANWISE_LOCK_TIMEOUT", "5s")


def set_timeouts(statement: "str | None" = None, lock: "str | None" = None) -> None:
    global STATEMENT_TIMEOUT, LOCK_TIMEOUT
    if statement:
        STATEMENT_TIMEOUT = statement
    if lock:
        LOCK_TIMEOUT = lock


def _env(dsn: str) -> tuple:
    clean, pw = sqlguard.split_password(dsn)
    env = dict(os.environ)
    if pw is not None:
        env["PGPASSWORD"] = pw
    opts = env.get("PGOPTIONS", "")
    for k, v in (("statement_timeout", STATEMENT_TIMEOUT), ("lock_timeout", LOCK_TIMEOUT)):
        if v and f"{k}=" not in opts:
            opts += f" -c {k}={v.replace(' ', '')}"
    env["PGOPTIONS"] = opts.strip()
    env["PGCLIENTENCODING"] = "UTF8"        # 로케일 / DB 인코딩과 상관없이 UTF-8 로 주고받음
    return clean, env


_DSN_OPTIONS = re.compile(r"(?:^|[\s?&])options\s*=", re.I)


def _timeout_sets(clean: str) -> str:
    """DSN 에 options= 가 있으면 libpq 가 PGOPTIONS 를 무시해 timeout 이 빠진다 → 스크립트 앞에서 SET.
    DSN 에 직접 적은 timeout 은 사용자가 정한 값이므로 그대로 둔다."""
    if not clean or not _DSN_OPTIONS.search(clean):
        return ""
    given = unquote(clean)
    return "".join("SET {} = '{}';\n".format(k, v.replace("'", "''"))
                   for k, v in (("statement_timeout", STATEMENT_TIMEOUT), ("lock_timeout", LOCK_TIMEOUT))
                   if v and f"{k}=" not in given)


def run_psql(dsn: str, script: str, variables: "dict | None" = None) -> str:
    """psql 로 스크립트 실행. 실패하면 RuntimeError(psql stderr)."""
    clean, env = _env(dsn)
    args = ["psql", "-X", "-q", "-At", "-v", "ON_ERROR_STOP=1"]
    for k, v in (variables or {}).items():
        args += ["-v", f"{k}={v}"]
    if clean:
        args += ["-d", clean]
    try:
        proc = subprocess.run(args, input=_timeout_sets(clean) + script, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
                              encoding="utf-8", errors="replace")
    except FileNotFoundError:
        raise RuntimeError(lang.t("psql 이 없음 — PostgreSQL 클라이언트를 설치하거나 PATH 에 추가",
                                  "psql not found - install the PostgreSQL client or add it to PATH"))
    if proc.returncode != 0:
        err = proc.stderr.strip()
        if proc.returncode == 2:            # psql 은 접속에 실패하거나 끊기면 2, SQL 오류면 3
            raise RuntimeError(lang.t(f"DB 접속 실패:\n{err}", f"cannot connect to the database:\n{err}"))
        raise RuntimeError(lang.t(f"psql 실패:\n{err}", f"psql failed:\n{err}"))
    return proc.stdout


def wrap_tx(body: str, readonly: bool) -> str:
    """BEGIN [READ ONLY] ... ROLLBACK 로 감싼다. 결과는 항상 롤백."""
    head = "BEGIN TRANSACTION READ ONLY;" if readonly else "BEGIN;"
    return f"{head}\n{body.rstrip()}\nROLLBACK;\n"
