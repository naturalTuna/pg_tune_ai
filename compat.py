#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# SPDX-License-Identifier: MIT
# Copyright (c) 2026 naturalTuna — https://github.com/naturalTuna/pgplanwise
"""
compat.py  —  Python 3.6 (RHEL / Rocky 8 기본 python3) 에 없는 것 채우기

  3.6 에서도 돌게 하려면: `from __future__ import annotations` 를 쓰지 말고,
  `str | None` 같은 타입 표시는 따옴표로 감쌀 것 ('str | None').
"""

import copy
import re
from datetime import datetime

try:
    from dataclasses import asdict, dataclass, field
except ImportError:             # 3.6. 이 도구가 쓰는 만큼만 (값 나열 + default_factory)
    class _Field:
        def __init__(self, default_factory):
            self.default_factory = default_factory

    def field(default_factory):
        return _Field(default_factory)

    def dataclass(cls):
        names = list(cls.__annotations__)

        def init(self, *args, **kw):
            if len(args) > len(names):
                raise TypeError(f"{cls.__name__}() takes {len(names)} arguments, got {len(args)}")
            vals = dict(zip(names, args))
            for k, v in kw.items():
                if k not in names or k in vals:
                    raise TypeError(f"{cls.__name__}(): unexpected or repeated argument {k}")
                vals[k] = v
            for n in names:
                if n not in vals:
                    d = getattr(cls, n, None)
                    if not isinstance(d, _Field):
                        raise TypeError(f"{cls.__name__}(): missing argument {n}")
                    vals[n] = d.default_factory()
                setattr(self, n, vals[n])

        cls.__init__ = init
        cls.__repr__ = lambda self: f"{cls.__name__}({', '.join(f'{n}={getattr(self, n)!r}' for n in names)})"
        cls.__eq__ = lambda self, o: type(o) is cls and all(getattr(self, n) == getattr(o, n) for n in names)
        cls.__hash__ = None
        return cls

    def asdict(obj):
        return {n: copy.deepcopy(getattr(obj, n)) for n in type(obj).__annotations__}


def from_iso(s: str) -> datetime:
    """datetime.fromisoformat (3.7+). 3.6 의 %z 는 +09:00 의 콜론을 못 읽음."""
    if hasattr(datetime, "fromisoformat"):
        return datetime.fromisoformat(s)
    s = re.sub(r"([+-]\d\d):(\d\d)$", r"\1\2", s.replace(" ", "T"))
    fmt = "%Y-%m-%dT%H:%M:%S" + (".%f" if "." in s else "") + ("%z" if re.search(r"[+-]\d{4}$", s) else "")
    return datetime.strptime(s, fmt)
