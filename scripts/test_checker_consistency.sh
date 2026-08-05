#!/usr/bin/env bash
# Unit-level edge cases for the README-consistency checker (scripts/check_readme_consistency.py),
# the load-bearing pre-push gate. It runs the checker (--all) against deliberately broken copies of
# the two READMEs and asserts the checker PASSES on clean input and FAILS (would block a push) on
# each kind of drift. It snapshots the CURRENT files first and restores from that snapshot (never
# from git), so it is safe to run even with uncommitted edits in the tree. Each case runs 3x.
cd "$HOME/claude-mcp-servers" || exit 2
ROOT="README.md"; SRV="atlassian/README.md"
cp "$ROOT" /tmp/_root_edited.md; cp "$SRV" /tmp/_srv_edited.md
restore() { cp /tmp/_root_edited.md "$ROOT"; cp /tmp/_srv_edited.md "$SRV"; }
run() { python3 scripts/check_readme_consistency.py --all 2>&1; }
PASS=0; FAIL=0

# replace the FIRST occurrence of a string in a file (fail loud if the anchor is gone)
mut() {
  python3 - "$1" "$2" "$3" <<'PY'
import sys
f, old, new = sys.argv[1:4]
t = open(f).read()
if old not in t: sys.exit("ANCHOR MISSING: %r in %s" % (old, f))
open(f, "w").write(t.replace(old, new, 1))
PY
}

# replace EVERY occurrence (used to strip all mentions of a tool)
mut_all() {
  python3 - "$1" "$2" "$3" <<'PY'
import sys
f, old, new = sys.argv[1:4]
t = open(f).read()
if old not in t: sys.exit("ANCHOR MISSING: %r in %s" % (old, f))
open(f, "w").write(t.replace(old, new))
PY
}

# The breakage each case introduces. The checker must catch all of them except E0 (clean)
# and E6 (a benchmark figure that is deliberately NOT counted as a tool total).
s_noop()   { :; }                                                                        # E0: nothing changed -> checker PASSES
s_prose()  { mut "$SRV" "## Tools" "## Tools (19 Bitbucket helpers listed here)"; }       # E1: prose count '19 Bitbucket' != 18 listed
s_total()  { mut "$SRV" "Exposes 56 tools" "Exposes 55 tools"; }                          # E2: total-count prose drift 55 != 56
s_rename() { mut "$SRV" '`bb_my_prs`' '`bb_my_przs`'; }                                   # E3: bogus tool token, and a real tool now missing
s_remove() { mut_all "$SRV" 'bb_get_file_content' 'omitted_tool'; }                       # E4: a real tool left fully undocumented
s_head()   { mut "$SRV" "### Bitbucket (18)" "### Bitbucket (17)"; }                      # E5: '(N)' heading count drift
s_bench()  { printf '\n\nMeasured against 99 tools at time of benchmark.\n' >> "$ROOT"; } # E6: 'N tools at time of benchmark' is benchmark prose, must NOT count as a total -> still PASSES
s_root()   { mut "$ROOT" '`bb_my_prs`' '`bb_my_prx`'; }                                   # E7: typo in the ROOT README tool list

check() { # name expect needle setupfn
  local name="$1" expect="$2" needle="$3" setupfn="$4"
  for i in 1 2 3; do
    restore; "$setupfn"
    out="$(run)"; code=$?
    got=PASS; [ "$code" -ne 0 ] && got=FAIL
    ok=1; [ "$got" = "$expect" ] || ok=0
    [ -n "$needle" ] && { grep -qi "$needle" <<<"$out" || ok=0; }
    if [ "$ok" = 1 ]; then PASS=$((PASS+1)); printf '  %-24s run %s: %-4s [OK]\n' "$name" "$i" "$got"
    else FAIL=$((FAIL+1)); printf '  %-24s run %s: %-4s [XX]  %s\n' "$name" "$i" "$got" "$(grep -i -m1 "$needle\|FAILED\|ANCHOR" <<<"$out")"; fi
  done
  restore
}

check "E0 clean"             PASS "names"          s_noop
check "E1 prose N-Word"      FAIL "Bitbucket"      s_prose
check "E2 total prose"       FAIL "total"          s_total
check "E3 tool rename"       FAIL "not a real"     s_rename
check "E4 tool undocumented" FAIL "not documented" s_remove
check "E5 (N) heading"       FAIL "Bitbucket"      s_head
check "E6 benchmark figure"  PASS "names"          s_bench
check "E7 root README typo"  FAIL "not a real"     s_root

restore
echo "RESULT: PASS=$PASS FAIL=$FAIL => $([ $FAIL -eq 0 ] && echo ALL PASS || echo SOME FAILED)"
echo "edited files intact: $(diff -q "$ROOT" /tmp/_root_edited.md >/dev/null && diff -q "$SRV" /tmp/_srv_edited.md >/dev/null && echo yes || echo NO)"
