#!/usr/bin/env bash
# Enable this repo's git hooks (run once per clone): points core.hooksPath at .githooks
# so .githooks/pre-push runs the README-consistency check on every push.
set -euo pipefail
ROOT="$(git rev-parse --show-toplevel)"
git -C "$ROOT" config core.hooksPath .githooks
chmod +x "$ROOT/.githooks/"* 2>/dev/null || true
echo "git hooks enabled: core.hooksPath=.githooks (pre-push -> scripts/check_readme_consistency.py)"
