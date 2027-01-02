# -*- coding: utf-8 -*-
# SPDX-License-Identifier: MIT
# Copyright (c) 2026 naturalTuna — https://github.com/naturalTuna/pgplanwise
"""문서가 프로그램과 맞는지.  docs/ai-guide.md 의 명령 표 다시 만들기: python3 tests/test_docs.py --write"""
import glob
import os
import re
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import pgplanwise  # noqa: E402

AI = os.path.join(ROOT, "docs", "ai-guide.md")
START, END = "<!-- commands:start -->\n", "<!-- commands:end -->"


def read(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


def parsers():
    p = pgplanwise.build_parser()
    sub = p._subparsers._group_actions[0]
    return p, sub.choices, {a.dest: a.help for a in sub._choices_actions}


def _cell(a):
    name = "/".join(a.option_strings)
    out = f"**`{name}`**" if a.required else f"`{name}`"
    if a.choices:
        out += " (" + ", ".join(map(str, a.choices)) + ")"
    h = (a.help or "").replace("|", "\\|")
    return out + (f" {h}" if h else "")


def commands():
    p, choices, helps = parsers()
    rows = ["| 명령 | 하는 일 | 옵션 |", "|---|---|---|",
            "| (명령 앞에) | 전역 옵션 | " + "<br>".join(_cell(a) for a in p._actions if a.option_strings and a.dest != "help") + " |"]
    for name, s in choices.items():
        opts = [a for a in s._actions if a.option_strings and a.dest != "help"]
        opts.sort(key=lambda a: not a.required)
        rows.append(f"| `{name}` | {helps[name]} | " + "<br>".join(map(_cell, opts)) + " |")
    return "\n".join(rows) + "\n"


class DocsTest(unittest.TestCase):
    def test_ai_guide_commands(self):
        s = read(AI)
        self.assertEqual(s[s.index(START) + len(START):s.index(END)], commands(), "python3 tests/test_docs.py --write")

    def test_ai_guide_version(self):
        self.assertIn(f"pgplanwise {pgplanwise.VERSION}", read(AI))

    def test_links(self):
        """문서 안의 상대 링크와 제목 링크가 실제로 있는지."""
        def anchors(text):
            text = re.sub(r"```.*?```", "", text, flags=re.S)
            return {re.sub(r"[^\w\- ]", "", h.strip().lower()).replace(" ", "-") for h in re.findall(r"^#+ (.+)$", text, re.M)}
        for path in [os.path.join(ROOT, "README.md")] + glob.glob(os.path.join(ROOT, "docs", "*.md")):
            for link in re.findall(r"\]\(([^)\s]+)\)", read(path)):
                if link.startswith("http"):
                    continue
                name, _, frag = link.partition("#")
                target = os.path.join(os.path.dirname(path), name) if name else path
                self.assertTrue(os.path.exists(target), f"{path}: {link}")
                if frag:
                    self.assertIn(frag, anchors(read(target)), f"{path}: {link}")

    def test_examples_use_real_options(self):
        """문서의 pgplanwise.py 예시가 실제로 있는 명령과 옵션만 쓰는지."""
        p, choices, _ = parsers()
        top = {o for a in p._actions for o in a.option_strings}
        for path in [os.path.join(ROOT, "README.md")] + glob.glob(os.path.join(ROOT, "docs", "*.md")):
            text = read(path).replace("\\\n", " ")
            for line in re.findall(r"^(?:[\d* ]+)?python3 (?:/opt/pgplanwise/)?pgplanwise\.py (.+)$", text, re.M):
                line = re.sub(r'"[^"]*"|\'[^\']*\'', "X", line.split(" #")[0])
                words = line.split()
                cmd = next((w for w in words if w in choices), None)
                known = top | ({o for a in choices[cmd]._actions for o in a.option_strings} if cmd else set())
                for w in words:
                    if w.startswith("--"):
                        self.assertIn(w.split("=")[0], known, f"{os.path.basename(path)}: {line}")


if __name__ == "__main__":
    if "--write" in sys.argv:
        s = read(AI)
        with open(AI, "w", encoding="utf-8") as f:
            f.write(s[:s.index(START) + len(START)] + commands() + s[s.index(END):])
    else:
        unittest.main()
