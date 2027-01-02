# SPDX-License-Identifier: MIT
# Copyright (c) 2026 naturalTuna — https://github.com/naturalTuna/pgtune
from setuptools import setup

setup(
    name="pgtune",
    version="1.6.0",
    description="규칙엔진 기반 PostgreSQL 쿼리 튜닝 도구",
    python_requires=">=3.6",
    author="naturalTuna",
    url="https://github.com/naturalTuna/pgtune",
    license="MIT",
    classifiers=["License :: OSI Approved :: MIT License"],
    # 단일 파일 모듈 — pgtune.py 가 import 하는 것 전부 포함해야 설치 후 동작
    py_modules=["pgtune", "analyzer", "verifier", "index_check", "tunelog",
                "hint_verifier", "stats_check", "pgexec", "sqlguard", "workload", "upgrade",
                "nodes", "extstats", "planlog", "effect", "htmlreport",
                "health", "advanced", "advice", "rules",
                "rewrite", "trend", "applyscript", "lang", "compat"],
    packages=[],
    entry_points={
        "console_scripts": [
            "pgtune=pgtune:main",
        ],
    },
)
