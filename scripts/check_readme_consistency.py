#!/usr/bin/env python3
"""Enforce README/tool-count consistency for the claude-mcp-servers repo.

Each MCP server is a top-level <name>/<name>.py that exposes @mcp.tool() tools, grouped
into categories by function-name prefix (e.g. bb_ -> Bitbucket). Three deterministic checks,
no network:

  1. consistency: the real per-category @mcp.tool() count, and the total, must equal every
     count surface that exists. A count surface is either a "<Category> (N)" token (a heading
     like "### Bitbucket (18)" or bold "**Bitbucket (18):**") OR a prose "N <Category>" token
     (e.g. "17 Bitbucket"), in the server README (<name>/README.md) and the root README; plus
     any total surface ("N tools for interacting", "Exposes N tools") in either README. Both
     phrasings are checked so a count restated in prose cannot silently drift. Runs for every
     server, changed or not: surface drift is a latent bug regardless of what the diff touched.

  2. names: in BOTH the server README and the root README, every @mcp.tool() name must be
     documented verbatim, and every tool-shaped token (`bb_*`, `jira_*`, `confluence_*`) must be
     a real tool. Catches renames, removals, and typos deterministically, no LLM. Runs for every
     server, changed or not.

  3. touch-on-change: if a server's <name>/<name>.py changed versus the base ref, BOTH that
     server README and the root README.md must also have changed. Touch the server, update
     both READMEs. A server edit can add/remove/rename tools the prose has to track.

Modes:
  default     consistency + names for all servers PLUS touch-on-change versus --base (origin/main).
  --all       consistency + names only; skip touch-on-change. Use to audit the tree.
  --base REF  base ref for touch-on-change (default: origin/main).

Exit 0 = clean, 1 = violations (printed to stderr).
"""
from __future__ import annotations
import argparse
import re
import subprocess
import sys
from pathlib import Path

MCP_TOOL_DEF = re.compile(r"@mcp\.tool\(\)\s*\n\s*def\s+([A-Za-z0-9_]+)\s*\(")
# Total-count surfaces. Specific phrasings only, so a historical figure like
# "34 tools at time of benchmark" is never mistaken for the current total.
TOTAL_PATTERNS = [
    re.compile(r"(\d+)\s+tools for interacting"),
    re.compile(r"Exposes\s+(\d+)\s+tools"),
]

# Per-server config. categories: (function-name prefix, category word used in README headings).
SERVERS = {
    "atlassian": {
        "py": "atlassian/atlassian.py",
        "readme": "atlassian/README.md",
        "categories": [("bb_", "Bitbucket"), ("jira_", "Jira"), ("confluence_", "Confluence")],
    },
}


def repo_root() -> Path:
    out = subprocess.run(["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True)
    return Path(out.stdout.strip()) if out.returncode == 0 else Path(__file__).resolve().parent.parent


def ref_exists(root: Path, ref: str) -> bool:
    return subprocess.run(["git", "-C", str(root), "rev-parse", "--verify", "--quiet", ref],
                          capture_output=True, text=True).returncode == 0


def merge_base(root: Path, ref: str):
    r = subprocess.run(["git", "-C", str(root), "merge-base", ref, "HEAD"], capture_output=True, text=True)
    return r.stdout.strip() if r.returncode == 0 else None


def changed_files(root: Path, base) -> set:
    files: set = set()
    cmds = [["git", "-C", str(root), "diff", "--name-only"],
            ["git", "-C", str(root), "diff", "--name-only", "--cached"]]
    if base:
        cmds.append(["git", "-C", str(root), "diff", "--name-only", base, "HEAD"])
    for c in cmds:
        r = subprocess.run(c, capture_output=True, text=True)
        if r.returncode == 0:
            files.update(p for p in r.stdout.splitlines() if p.strip())
    return files


def category_counts(py_text: str, categories) -> tuple[dict, int]:
    names = MCP_TOOL_DEF.findall(py_text)
    counts = {word: sum(1 for n in names if n.startswith(prefix)) for prefix, word in categories}
    return counts, len(names)


def stated_counts(text: str, word: str) -> list:
    """Every N in a '<word> (N)' or 'N <word>' token (heading, bold, or prose), case-insensitive."""
    after = re.findall(rf"{re.escape(word)}\s*\((\d+)\)", text, re.I)   # "Bitbucket (18)"
    before = re.findall(rf"(\d+)\s+{re.escape(word)}\b", text, re.I)     # "17 Bitbucket"
    return [int(m) for m in after + before]


def stated_totals(text: str) -> list:
    """Every N stated as a tool total, across the known total phrasings."""
    out: list = []
    for pat in TOTAL_PATTERNS:
        out += [int(m) for m in pat.findall(text)]
    return out


def check_consistency(root: Path, name: str, cfg: dict, root_text: str) -> list:
    v: list = []
    py = root / cfg["py"]
    if not py.exists():
        return [f"[{name}] server file {cfg['py']} is missing"]
    counts, total = category_counts(py.read_text(errors="ignore"), cfg["categories"])
    sreadme = root / cfg["readme"]
    stext = sreadme.read_text() if sreadme.exists() else ""
    for _prefix, word in cfg["categories"]:
        actual = counts[word]
        for label, text in (("server README", stext), ("root README", root_text)):
            for stated in stated_counts(text, word):
                if stated != actual:
                    v.append(f"[{name}] {label} '{word}' count {stated} != {actual} actual @mcp.tool()")
    for label, text in (("server README", stext), ("root README", root_text)):
        for stated in stated_totals(text):
            if stated != total:
                v.append(f"[{name}] {label} total '{stated} tools' != {total} actual total")
    return v


def check_names(root: Path, name: str, cfg: dict, root_text: str) -> list:
    """Deterministic name membership across BOTH the server README and the root README: every
    @mcp.tool() name must be documented verbatim, and every tool-shaped token must be a real
    tool. Catches renames, removals, and typos with no LLM."""
    py = root / cfg["py"]
    if not py.exists():
        return []
    defined = set(MCP_TOOL_DEF.findall(py.read_text(errors="ignore")))
    sreadme = root / cfg["readme"]
    if not sreadme.exists():
        return [f"[{name}] server README {cfg['readme']} is missing"]
    prefixes = "|".join(re.escape(p) for p, _ in cfg["categories"])
    token_re = re.compile(rf"`((?:{prefixes})[a-z0-9_]+)`")
    v: list = []
    for fname, text in ((cfg["readme"], sreadme.read_text()), ("README.md", root_text)):
        for tool in sorted(defined):
            if not re.search(rf"\b{re.escape(tool)}\b", text):
                v.append(f"[{name}] tool '{tool}' is defined but not documented in {fname}")
        for token in sorted(set(token_re.findall(text))):
            if token not in defined:
                v.append(f"[{name}] {fname} documents '{token}' which is not a real @mcp.tool() (renamed/removed/typo?)")
    return v


def check_touch(root: Path, name: str, cfg: dict, changed: set) -> list:
    if cfg["py"] not in changed:
        return []
    v: list = []
    if cfg["readme"] not in changed:
        v.append(f"[{name}] {cfg['py']} changed but {cfg['readme']} was not updated")
    if "README.md" not in changed:
        v.append(f"[{name}] {cfg['py']} changed but the root README.md was not updated")
    return v


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="origin/main")
    ap.add_argument("--all", action="store_true")
    args = ap.parse_args()
    root = repo_root()
    root_text = (root / "README.md").read_text() if (root / "README.md").exists() else ""

    violations: list = []
    for name in sorted(SERVERS):
        violations += check_consistency(root, name, SERVERS[name], root_text)
        violations += check_names(root, name, SERVERS[name], root_text)

    if not args.all:
        base = None
        if ref_exists(root, args.base):
            base = merge_base(root, args.base) or args.base
        else:
            print(f"note: base ref {args.base!r} not found; touch-on-change skipped.", file=sys.stderr)
        changed = changed_files(root, base)
        for name in sorted(SERVERS):
            violations += check_touch(root, name, SERVERS[name], changed)

    if violations:
        print("README-consistency check FAILED:", file=sys.stderr)
        for v in violations:
            print(f"  - {v}", file=sys.stderr)
        print("Fix: make every '<Category> (N)' / 'N <Category>' surface and the tool total in the "
              "server and root READMEs match the actual @mcp.tool() counts; document every tool name "
              "and remove any documented name that is not a real tool; if you touched a server .py, "
              "update both READMEs.", file=sys.stderr)
        return 1
    print(f"README-consistency check passed ({'consistency + names' if args.all else 'consistency + names + touch-on-change'}).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
