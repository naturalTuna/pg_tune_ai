#!/bin/bash
# SPDX-License-Identifier: MIT
# Copyright (c) 2026 naturalTuna — https://github.com/naturalTuna/pgplanwise
# =============================================================
# 릴리스 tarball + sha256 생성  [naturalTuna]  (naturalTuna/pgmon 과 같은 방식)
#   사용: bash scripts/make_release.sh            → dist/pgplanwise-X.Y.Z.tar.gz, .sha256
#         bash scripts/make_release.sh --version  → 버전만 출력
#   버전은 setup.py, 파일 시각은 CHANGELOG.md 의 해당 버전 날짜를 쓴다.
#   → 같은 내용이면 언제 어디서 만들어도 sha256 이 같음 (pg_project 의 modules.lock 과 대조하는 값)
#   git 에 커밋된 내용만 담는다 → pgplanwise_log/(실행한 SQL 기록) 같은 실행 산출물이 섞이지 않음
# =============================================================
set -euo pipefail
cd "$(dirname "$0")/.."
die() { echo "[make_release] $*" >&2; exit 1; }

VER=$(sed -nE 's/^ *version="([^"]+)",$/\1/p' setup.py)
[[ "$VER" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || die "setup.py version 이 X.Y.Z 형식이 아님: $VER"
MVER=$(python3 -c 'import json; print(json.load(open("manifest.json"))["version"])')
[[ "$MVER" == "$VER" ]] || die "manifest.json version($MVER) 이 setup.py($VER) 과 다름"
[[ "${1:-}" == --version ]] && { echo "$VER"; exit 0; }
DATE=$(sed -nE "s/^## \[${VER//./\\.}\] - ([0-9]{4}-[0-9]{2}-[0-9]{2})\$/\1/p" CHANGELOG.md)
[[ -n "$DATE" ]] || die "CHANGELOG.md 에 '## [$VER] - YYYY-MM-DD' 항목이 없음"
[[ -z "$(git status --porcelain)" ]] || die "커밋하지 않은 변경이 있음 — 커밋 후 다시 실행"

NAME="pgplanwise-$VER"
W=$(mktemp -d); trap 'rm -rf "$W"' EXIT
mkdir -p "$W/$NAME" dist
# 레포 관리용 파일(.github, .gitignore, scripts)은 빼고 담는다
git archive HEAD -- . ':(exclude).github' ':(exclude).gitignore' ':(exclude)scripts' | tar -xf - -C "$W/$NAME"
find "$W/$NAME" -type d -exec chmod 755 {} +
find "$W/$NAME" -type f -exec chmod 644 {} +

# 순서 / 시각 / 소유자를 고정하고 gzip 헤더의 시각도 제거 (재현 가능한 tarball)
LC_ALL=C tar --sort=name --format=ustar --mtime="$DATE 00:00:00Z" --owner=0 --group=0 --numeric-owner \
    -C "$W" -cf - "$NAME" | gzip -n -9 > "dist/$NAME.tar.gz"
( cd dist && sha256sum "$NAME.tar.gz" > "$NAME.tar.gz.sha256" && cat "$NAME.tar.gz.sha256" )
