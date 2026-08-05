#!/usr/bin/env bash
# Manual verification runner for this repo (no CI; run by hand).
#   1. README-consistency checker (whole-tree audit)
#   2. checker edge-case suite (drift the READMEs, confirm the checker catches it)
#   3. benchmark harness unit suite
#   4. pre-push hook end-to-end (needs a clean tree at origin/main)
cd "$HOME/claude-mcp-servers" || exit 2
echo "######## VERIFY ALL ########"
echo "== 1. checker --all (whole-tree audit) =="
python3 scripts/check_readme_consistency.py --all; echo "  exit=$?"
echo
echo "== 2. checker edge-case suite (8 cases x3) =="
bash scripts/test_checker_consistency.sh | tail -2
echo
echo "== 3. benchmark harness unit suite =="
python3 benchmarks/test_run_benchmark.py | tail -1
echo
echo "== 4. pre-push hook end-to-end =="
bash scripts/test_push_e2e.sh | tail -1
