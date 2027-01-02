#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# SPDX-License-Identifier: MIT
# Copyright (c) 2026 naturalTuna — https://github.com/naturalTuna/pgplanwise
"""
pgtune.py  —  옛 이름으로 실행하는 경우를 위한 연결 (1.7.0 에서 pgplanwise 로 이름 변경)

pgmon, cron 등에서 pgtune.py 를 부르던 것이 그대로 동작하게 한다. 로그 폴더도 예전처럼 pgtune_log/.
"""

import tunelog
from pgplanwise import main

if __name__ == "__main__":
    tunelog.LOG_DIR = "pgtune_log"
    raise SystemExit(main())
