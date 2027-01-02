#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# SPDX-License-Identifier: MIT
# Copyright (c) 2026 naturalTuna — https://github.com/naturalTuna/pgplanwise
"""
lang.py  —  화면 언어 (ko / en) 와 UTF-8 이 아닌 환경 처리

  언어 결정 순서: --lang → PGPLANWISE_LANG → 로케일이 UTF-8 이면 ko, 아니면 en
  지금은 오류 / 안내 / --help 만 두 언어. 리포트 본문은 한국어.

  로케일이 UTF-8 이 아니면 Python 을 UTF-8 모드(3.6 은 C.UTF-8 로케일)로 다시 실행한다. 그대로 두면 한글 출력에서
  UnicodeEncodeError 로 죽고, 명령줄의 SQL 과 psql 출력의 한글도 잘못 읽는다.
"""

import io
import locale
import os
import re
import sys

LANGS = ("ko", "en")
# 옛 이름(pgtune)의 환경변수도 받음. 둘 다 있으면 새 이름이 우선
for _k in ("LANG", "RULES", "STATEMENT_TIMEOUT", "LOCK_TIMEOUT"):
    if "PGTUNE_" + _k in os.environ:
        os.environ.setdefault("PGPLANWISE_" + _k, os.environ["PGTUNE_" + _k])
current = "ko"


def t(ko: str, en: str) -> str:
    return en if current == "en" else ko


def charset(env) -> str:
    """환경변수로 본 로케일의 문자셋. 정하지 않았거나 C / POSIX 면 빈 값."""
    lc_all, ctype, base = (env.get(k) or "" for k in ("LC_ALL", "LC_CTYPE", "LANG"))
    if not lc_all and ctype in ("C.UTF-8", "C.utf8", "UTF-8") and base in ("", "C", "POSIX"):
        ctype = ""          # LANG 이 C 면 Python 이 시작하면서 LC_CTYPE 을 이 값으로 바꿔 둠 (PEP 538)
    name = lc_all or ctype or base
    return name.split(".", 1)[1].split("@")[0].lower() if "." in name else ""


def detect(env) -> str:
    want = (env.get("PGPLANWISE_LANG") or "").lower()
    if want in LANGS:
        return want
    return "ko" if charset(env).replace("-", "") == "utf8" else "en"


def take_option(argv: list) -> tuple:
    """--lang 은 어느 위치에 와도 됨. (값, 나머지 인자)"""
    out, val, i = [], None, 0
    while i < len(argv):
        a = argv[i]
        if a == "--lang" and i + 1 < len(argv) and argv[i + 1] in LANGS:
            val, i = argv[i + 1], i + 2
            continue
        m = re.fullmatch(r"--lang=(\w+)", a)
        if m and m.group(1) in LANGS:
            val, i = m.group(1), i + 1
            continue
        out.append(a)
        i += 1
    return val, out


def utf8_mode() -> None:
    """로케일이 UTF-8 이 아니면 UTF-8 로 다시 실행 (한 번만)."""
    enc = locale.getpreferredencoding(False).lower().replace("-", "").replace("_", "")
    if enc == "utf8" or getattr(sys.flags, "utf8_mode", 0) or os.environ.get("_PGPLANWISE_REEXEC"):
        return
    env = dict(os.environ, PYTHONUTF8="1", _PGPLANWISE_REEXEC="1")
    if sys.version_info < (3, 7):           # UTF-8 모드가 없으므로 로케일을 바꾼다. 화면 언어는 원래 로케일로 정해 둠
        env.update(PGPLANWISE_LANG=detect(os.environ), LC_ALL="C.UTF-8")
    sys.stdout.flush()
    sys.stderr.flush()
    os.execve(sys.executable, [sys.executable] + sys.argv, env)


def _reset(name: str, encoding: str, errors: str) -> None:
    s = getattr(sys, name)
    if hasattr(s, "reconfigure"):
        s.reconfigure(encoding=encoding, errors=errors)
    elif hasattr(s, "buffer"):              # 3.6
        s.flush()
        setattr(sys, name, io.TextIOWrapper(s.detach(), encoding=encoding, errors=errors, line_buffering=True))


def fix_streams(json_output: bool = False) -> None:
    """출력할 수 없는 글자 때문에 죽지 않게. 한글을 못 쓰는 인코딩이면 UTF-8 로, EUC-KR 등은 못 쓰는 글자만 ? 로."""
    for name in ("stdout", "stderr"):
        s = getattr(sys, name)
        if not hasattr(s, "buffer") or not s.encoding:
            continue
        if json_output and name == "stdout":
            _reset(name, "utf-8", "strict")     # JSON 은 항상 UTF-8
            continue
        try:
            "가".encode(s.encoding)
            _reset(name, s.encoding, "replace")
        except UnicodeEncodeError:
            _reset(name, "utf-8", "replace")


def setup(argv: list) -> list:
    """언어를 정하고 --lang 을 뺀 인자를 돌려준다."""
    global current
    utf8_mode()
    val, rest = take_option(argv)
    current = val or detect(os.environ)
    fix_streams(any(a == "--format=json" or (a == "--format" and b == "json") for a, b in zip(rest, rest[1:] + [""])))
    return rest
