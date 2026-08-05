#!/usr/bin/env bash
# End to end proof that the armed pre-push hook gates a real git push.
# Every push targets a throwaway local bare remote, never the real origin.
# Drift commits are created locally, blocked by the hook, then reset away.
cd "$HOME/claude-mcp-servers" || { echo "no repo"; exit 2; }

BARE="/tmp/mcp-push-test-remote.git"
PERSONAL=".git/hooks/pre-push"
PASS=0; FAIL=0

record() { # ok label run extra
  if [ "$1" = 1 ]; then PASS=$((PASS+1)); printf '    %-16s run %s: [OK] %s\n' "$2" "$3" "$4"
  else FAIL=$((FAIL+1)); printf '    %-16s run %s: [XX] %s\n' "$2" "$3" "$4"; fi
}

mut() { # file old new  (one occurrence, fail loud if anchor missing)
  python3 - "$1" "$2" "$3" <<'PYEOF'
import sys
f, old, new = sys.argv[1:4]
t = open(f).read()
if old not in t:
    sys.exit("ANCHOR MISSING: %r in %s" % (old, f))
open(f, "w").write(t.replace(old, new, 1))
PYEOF
}

add_tool() {
  python3 - <<'PYEOF'
f = "atlassian/atlassian.py"
t = open(f).read()
a = 'mcp = FastMCP("atlassian")'
assert a in t, "anchor missing in atlassian.py"
probe = a + '\n\n\n@mcp.tool()\ndef bb_zz_probe() -> dict:\n    """probe."""\n    return {}\n'
open(f, "w").write(t.replace(a, probe, 1))
PYEOF
}

touch_satisfied() {
  python3 - <<'PYEOF'
def ins(f, anchor, addition):
    t = open(f).read()
    assert anchor in t, "anchor missing in %s" % f
    open(f, "w").write(t.replace(anchor, anchor + addition, 1))
# benign py edit that adds NO new @mcp.tool(), so counts stay equal
ins("atlassian/atlassian.py", 'mcp = FastMCP("atlassian")', '\n# probe touch, no new tool')
ins("README.md", "## The server: atlassian (Bitbucket + JIRA + Confluence)", "\nProbe touch line.")
ins("atlassian/README.md", "## Tools", "\nProbe touch line.")
PYEOF
}

# ===== preflight: refuse to run from an unexpected state =====
git fetch -q origin
BASE="$(git rev-parse origin/main)"
HEADQ="$(git rev-parse HEAD)"
HOOKS="$(git config core.hooksPath || true)"
echo "baseline: HEAD=${HEADQ:0:7} origin/main=${BASE:0:7} hooksPath=$HOOKS"
[ "$HOOKS" = ".githooks" ] || { echo "ABORT: hook not armed"; exit 2; }
[ "$HEADQ" = "$BASE" ]    || { echo "ABORT: HEAD not at origin/main"; exit 2; }
[ -z "$(git status -s)" ] || { echo "ABORT: working tree dirty"; exit 2; }
[ -e "$PERSONAL" ] && { echo "ABORT: a personal hook already exists, not clobbering"; exit 2; }

# ===== throwaway remote =====
rm -rf "$BARE"; git init --bare -q "$BARE"
git remote remove testremote 2>/dev/null
git remote add testremote "$BARE"

reset_repo() { git reset --hard -q "$BASE"; }
push_probe() { git push testremote "HEAD:refs/heads/$1" 2>&1; }

echo "== A clean push: hook fires, passes, push proceeds (expect PASS) =="
for i in 1 2 3; do
  reset_repo
  out="$(push_probe clean-$i)"; code=$?
  ok=0; { [ "$code" -eq 0 ] && grep -qi "consistency check passed" <<<"$out"; } && ok=1
  record "$ok" "A clean" "$i" "exit=$code"
done

echo "== B add tool, READMEs untouched (expect BLOCK) =="
for i in 1 2 3; do
  reset_repo; add_tool; git add -A; git commit -q -m "probe add tool"
  out="$(push_probe drift-tool-$i)"; code=$?
  ok=0; { [ "$code" -ne 0 ] && grep -qi "check FAILED" <<<"$out"; } && ok=1
  record "$ok" "B add-tool" "$i" "exit=$code blocked"
done
reset_repo

echo "== C root README Bitbucket count drift (expect BLOCK) =="
for i in 1 2 3; do
  reset_repo; mut "README.md" "**Bitbucket (18):**" "**Bitbucket (17):**"
  git add -A; git commit -q -m "probe count drift"
  out="$(push_probe drift-bb-$i)"; code=$?
  ok=0; { [ "$code" -ne 0 ] && grep -qi "check FAILED" <<<"$out"; } && ok=1
  record "$ok" "C count-drift" "$i" "exit=$code blocked"
done
reset_repo

echo "== D root README total headline drift (expect BLOCK) =="
for i in 1 2 3; do
  reset_repo; mut "README.md" "56 tools for interacting" "55 tools for interacting"
  git add -A; git commit -q -m "probe total drift"
  out="$(push_probe drift-total-$i)"; code=$?
  ok=0; { [ "$code" -ne 0 ] && grep -qi "check FAILED" <<<"$out"; } && ok=1
  record "$ok" "D total-drift" "$i" "exit=$code blocked"
done
reset_repo

echo "== E touch-on-change satisfied: py + both READMEs, counts equal (expect PASS) =="
for i in 1 2 3; do
  reset_repo; touch_satisfied; git add -A; git commit -q -m "probe touch satisfied"
  out="$(push_probe touch-ok-$i)"; code=$?
  ok=0; { [ "$code" -eq 0 ] && grep -qi "consistency check passed" <<<"$out"; } && ok=1
  record "$ok" "E touch-ok" "$i" "exit=$code"
done
reset_repo

echo "== G chaining: personal hook FAILS, push blocked before README check (expect BLOCK) =="
for i in 1 2 3; do
  reset_repo
  printf '#!/bin/bash\necho "[personal ran]"\nexit 7\n' > "$PERSONAL"; chmod +x "$PERSONAL"
  out="$(push_probe chain-fail-$i)"; code=$?
  ok=0
  if [ "$code" -ne 0 ] && grep -q "\[personal ran\]" <<<"$out" && ! grep -qi "consistency" <<<"$out"; then ok=1; fi
  record "$ok" "G chain-fail" "$i" "exit=$code short-circuit"
  rm -f "$PERSONAL"
done

echo "== H chaining: personal hook PASSES, then README check runs (expect PASS) =="
for i in 1 2 3; do
  reset_repo
  printf '#!/bin/bash\necho "[personal ran]"\nexit 0\n' > "$PERSONAL"; chmod +x "$PERSONAL"
  out="$(push_probe chain-pass-$i)"; code=$?
  ok=0
  if [ "$code" -eq 0 ] && grep -q "\[personal ran\]" <<<"$out" && grep -qi "consistency check passed" <<<"$out"; then ok=1; fi
  record "$ok" "H chain-pass" "$i" "exit=$code"
  rm -f "$PERSONAL"
done

# ===== teardown + restore verification =====
rm -f "$PERSONAL"
git remote remove testremote 2>/dev/null
rm -rf "$BARE"
reset_repo
echo "----"
echo "final: HEAD=$(git rev-parse --short HEAD)  origin/main=$(git rev-parse --short origin/main)  status=[$(git status -s | tr '\n' ' ')]  testremote=[$(git remote | grep -c '^testremote$')]  personal=[$([ -e "$PERSONAL" ] && echo present || echo none)]"
echo "RESULT: PASS=$PASS FAIL=$FAIL  =>  $([ "$FAIL" -eq 0 ] && echo ALL PASS || echo SOME FAILED)"