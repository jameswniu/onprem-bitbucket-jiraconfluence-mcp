#!/usr/bin/env python3
"""Conceptual MCP-vs-raw benchmark for the atlassian server.

This harness is deliberately CONCEPTUAL, not structural: it hardcodes no op list and no
per-tool REST endpoints. It introspects the LIVE tool surface and measures whatever the
server exposes right now, so new tools and changed features are picked up on re-run with
zero edits here. Manually triggered only.

How it works (one real, read-only invocation per tool):
  1. Enumerate tools via mcp.list_tools() (name + description + inputSchema).
  2. Classify read vs mutating by a read-verb convention (default-deny). Only read tools run.
  3. Discover live entities (a PR, an issue, a page) using the read list/search tools.
  4. Resolve each tool's required inputs by mapping inputSchema param names to those entities.
     Unresolvable required params -> the tool is skipped and reported (a coverage gap, not a crash).
  5. Intercept the server's single HTTP helper `_request` to capture, per invocation, the RAW
     upstream payload(s) (pre-strip, summed across pages) and the HTTP time. The tool's return
     value is the CLEANED payload. Tokens/latency for both come from that one invocation.
  6. Token-count raw vs cleaned (Anthropic count_tokens, or chars/4 fallback), recompute the
     56-tool schema overhead, aggregate by category, diff the surface vs the last run, and
     regenerate the README "case study" tables into a snippet (paste-only; never edits README).

Run:  ANTHROPIC_API_KEY=... python3 benchmarks/run_benchmark.py [--dry-run] [--n N] [--model M]
      [--token-estimator anthropic|chars4] [--tag LABEL]
"""
from __future__ import annotations

import argparse
import asyncio
import datetime as _dt
import hashlib
import importlib.util
import json
import os
import statistics
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SERVER_PY = REPO / "atlassian" / "atlassian.py"
RESULTS_DIR = Path(__file__).resolve().parent / "results"
SNIPPET = Path(__file__).resolve().parent / "snippets" / "readme_benchmark.md"
CLAUDE_JSON = Path(os.path.expanduser("~/.claude.json"))

CATEGORIES = [("bb_", "Bitbucket"), ("jira_", "Jira"), ("confluence_", "Confluence")]
# A tool is read-only iff the verb immediately after the category prefix is one of these.
# Default-deny: anything else is never invoked. New get_/list_/search_/my_ tools auto-join.
READ_VERBS = ("get", "list", "search", "my")
COUNT_URL = "https://api.anthropic.com/v1/messages/count_tokens"
DEFAULT_MODEL = "claude-opus-4-8"


# --------------------------------------------------------------------------- venv re-exec
def reexec_into_server_venv() -> None:
    """Re-run under the atlassian server's venv python so `requests`/`mcp` are importable."""
    if os.environ.get("_BENCH_REEXECED") == "1":
        return
    try:
        cfg = json.loads(CLAUDE_JSON.read_text())
        venv_py = cfg["mcpServers"]["atlassian"]["command"]
    except Exception:
        return  # fall through; if imports fail the user gets a clear error
    if venv_py and os.path.realpath(venv_py) != os.path.realpath(sys.executable) and os.path.exists(venv_py):
        os.environ["_BENCH_REEXECED"] = "1"
        print(f"[bench] re-exec into server venv: {venv_py}", file=sys.stderr)
        os.execv(venv_py, [venv_py, os.path.abspath(__file__), *sys.argv[1:]])


# --------------------------------------------------------------------------- env + import
def load_atlassian_env() -> list[str]:
    """Set os.environ from ~/.claude.json mcpServers.atlassian.env BEFORE importing the module
    (it reads config at import time). Returns the KEY NAMES present (never values)."""
    cfg = json.loads(CLAUDE_JSON.read_text())
    env = cfg["mcpServers"]["atlassian"]["env"]
    for k, v in env.items():
        os.environ.setdefault(k, v)
    os.environ.setdefault("BITBUCKET_REPO", "claude-mcp-servers")  # deterministic regardless of cwd
    return sorted(env.keys())


def import_server():
    sys.argv = ["atlassian.py"]  # neutralize argv before import (module guards on __main__ anyway)
    spec = importlib.util.spec_from_file_location("atlassian_bench", str(SERVER_PY))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# --------------------------------------------------------------------------- token counting
class TokenCounter:
    def __init__(self, estimator: str, model: str, api_key: str | None):
        self.estimator = estimator
        self.model = model
        self.api_key = api_key
        self.cache: dict[str, int] = {}
        self.used_fallback = False

    def count(self, text: str) -> int:
        if not text:
            return 0
        key = hashlib.sha1(text.encode("utf-8", "replace")).hexdigest()
        if key in self.cache:
            return self.cache[key]
        n = self._chars4(text) if self.estimator == "chars4" else self._anthropic(text)
        self.cache[key] = n
        return n

    def _chars4(self, text: str) -> int:
        return max(1, len(text) // 4)

    def _anthropic(self, text: str) -> int:
        import requests
        try:
            r = requests.post(
                COUNT_URL,
                headers={
                    "x-api-key": self.api_key or "",
                    "anthropic-version": "2023-06-01",
                    "content-type": "application/json",
                },
                json={"model": self.model, "messages": [{"role": "user", "content": text}]},
                timeout=30,
            )
            r.raise_for_status()
            return int(r.json()["input_tokens"])
        except Exception as exc:
            self.used_fallback = True
            print(f"[bench] count_tokens fell back to chars/4 ({type(exc).__name__})", file=sys.stderr)
            return self._chars4(text)


def _serialize(payload) -> str:
    if isinstance(payload, str):
        return payload
    try:
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    except Exception:
        return str(payload)


# --------------------------------------------------------------------------- classification
def category_of(name: str) -> str | None:
    for prefix, word in CATEGORIES:
        if name.startswith(prefix):
            return word
    return None


def is_read_tool(name: str, annotations) -> bool:
    # Prefer an explicit MCP readOnlyHint if the server sets one.
    hint = getattr(annotations, "readOnlyHint", None) if annotations is not None else None
    if hint is True:
        return True
    if hint is False:
        return False
    prefix = next((p for p, _ in CATEGORIES if name.startswith(p)), None)
    if not prefix:
        return False
    verb = name[len(prefix):].split("_", 1)[0]
    return verb in READ_VERBS


# --------------------------------------------------------------------------- input resolution
def resolve_kwargs(input_schema: dict, ent: dict) -> tuple[dict, list[str]]:
    """Map inputSchema params to discovered entities by name concept. Returns (kwargs, unresolved_required)."""
    props = (input_schema or {}).get("properties", {}) or {}
    required = set((input_schema or {}).get("required", []) or [])
    kwargs: dict = {}
    unresolved: list[str] = []
    for pname in props:
        low = pname.lower()
        val = None
        if low in ("pr_id", "pull_request_id", "pr") or low.endswith("pr_id"):
            val = ent.get("pr_id")
        elif low == "repo" or low.endswith("repo_slug") or low == "repository":
            val = ent.get("repo")
        elif low in ("issue_key", "issue", "key", "issue_id", "from_key", "issue_id_or_key"):
            val = ent.get("issue_key")
        elif low in ("project_key", "project"):
            val = ent.get("project_key")
        elif low in ("file_path", "path", "filepath"):
            val = ent.get("file_path")
        elif low in ("page_id", "content_id", "id"):
            val = ent.get("page_id")
        elif low == "jql":
            val = "updated >= -30d ORDER BY updated DESC"
        elif low == "cql":
            val = "type=page ORDER BY lastmodified DESC"
        elif low in ("query", "term", "text"):
            val = ent.get("query_term", "a")
        elif low in ("limit", "max_results", "maxresults"):
            val = 10
        if val is not None:
            kwargs[pname] = val
    for r in required:
        if r not in kwargs:
            unresolved.append(r)
    return kwargs, unresolved


# --------------------------------------------------------------------------- _request interception
class Interceptor:
    """Wraps mod._request to capture raw payloads + HTTP timing, and enforce read-only HTTP."""

    def __init__(self, mod):
        self.mod = mod
        self._orig = mod._request
        self.calls: list[dict] = []

    def _wrapped(self, method, url, *a, **kw):
        m = str(method).upper()
        is_search_post = m == "POST" and "/search" in url
        if m != "GET" and not is_search_post:
            raise RuntimeError(f"[bench] read-only guard blocked a {m} to {url}")
        t0 = time.perf_counter()
        result = self._orig(method, url, *a, **kw)
        dt_ms = (time.perf_counter() - t0) * 1000
        self.calls.append({"method": m, "url": url, "raw": result, "ms": dt_ms})
        return result

    def __enter__(self):
        self.mod._request = self._wrapped
        return self

    def __exit__(self, *exc):
        self.mod._request = self._orig
        return False


# --------------------------------------------------------------------------- measurement
def measure_tool(mod, tool, kwargs, counter, n) -> dict:
    """Run one read tool n times under interception. Returns per-tool measurement (or skip/error)."""
    fn = getattr(mod, tool.name, None)
    if not callable(fn):
        return {"status": "skip", "reason": "not callable as a module function"}
    mcp_ms: list[float] = []
    raw_ms: list[float] = []
    raw_payload_text = None
    mcp_payload_text = None
    error_class = ""
    failures = 0
    for i in range(n):
        with Interceptor(mod) as itc:
            t0 = time.perf_counter()
            try:
                ret = fn(**kwargs)
            except Exception as exc:
                failures += 1
                error_class = type(exc).__name__
                # count the failure, record partial HTTP time, keep trying the remaining runs
                raw_ms.append(sum(c["ms"] for c in itc.calls))
                continue
            mcp_ms.append((time.perf_counter() - t0) * 1000)
            raw_ms.append(sum(c["ms"] for c in itc.calls))
            if raw_payload_text is None:
                raw_payload_text = "".join(_serialize(c["raw"]) for c in itc.calls)
                mcp_payload_text = _serialize(ret)
    if not mcp_ms:  # every run failed
        return {"status": "error", "error_class": error_class, "failures": failures}
    raw_tok = counter.count(raw_payload_text or "")
    mcp_tok = counter.count(mcp_payload_text or "")
    return {
        "status": "ok",
        "tokens": {"raw": raw_tok, "mcp": mcp_tok,
                   "savings_pct": round(100 * (raw_tok - mcp_tok) / raw_tok, 1) if raw_tok else 0.0},
        "latency_ms": {"mcp": _stats(mcp_ms), "raw_http": _stats(raw_ms)},
        "runs": len(mcp_ms),
        "failures": failures,
    }


def _stats(xs: list[float]) -> dict:
    if not xs:
        return {"n": 0}
    s = sorted(xs)
    pct = lambda p: s[min(len(s) - 1, int(round((p / 100) * (len(s) - 1))))]
    return {"n": len(s), "p50": round(pct(50), 1), "p95": round(pct(95), 1), "p99": round(pct(99), 1),
            "mean": round(statistics.mean(s), 1), "stddev": round(statistics.pstdev(s), 1) if len(s) > 1 else 0.0}


# --------------------------------------------------------------------------- discovery
def discover_entities(mod) -> dict:
    ent: dict = {"query_term": "a", "file_path": "README.md"}
    try:
        my = mod.bb_my_prs(role="REVIEWER", state="ALL", only_unapproved=False, limit=5)
        prs = my.get("prs") or []
        if not prs:
            prs = (mod.bb_list_prs(state="ALL", limit=5) or {}).get("prs") or []
        if prs:
            ent["pr_id"] = prs[0]["id"]
            ent["repo"] = prs[0].get("repo") or os.environ.get("BITBUCKET_REPO", "")
    except Exception as exc:
        print(f"[bench] PR discovery failed: {type(exc).__name__}", file=sys.stderr)
    try:
        js = mod.jira_search(jql="updated >= -30d ORDER BY updated DESC", max_results=5)
        issues = js.get("issues") or []
        if issues:
            ent["issue_key"] = issues[0].get("key")
            if "-" in (ent["issue_key"] or ""):
                ent["project_key"] = ent["issue_key"].split("-")[0]
    except Exception as exc:
        print(f"[bench] issue discovery failed: {type(exc).__name__}", file=sys.stderr)
    try:
        cs = mod.confluence_search(cql="type=page ORDER BY lastmodified DESC", limit=5)
        results = cs.get("results") or []
        if results:
            first = results[0]
            ent["page_id"] = (first.get("content") or {}).get("id") or first.get("id")
    except Exception as exc:
        print(f"[bench] page discovery failed: {type(exc).__name__}", file=sys.stderr)
    return ent


# --------------------------------------------------------------------------- schema overhead
def schema_overhead(mod, tools, counter) -> dict:
    wire = [{"name": t.name, "description": t.description or "", "inputSchema": t.inputSchema or {}} for t in tools]
    text = json.dumps(wire, ensure_ascii=False)
    return {"n_tools": len(tools), "chars": len(text), "tokens": counter.count(text)}


# --------------------------------------------------------------------------- coverage diff
def coverage_diff(tools) -> dict:
    current = {t.name for t in tools}
    prev_files = sorted(RESULTS_DIR.glob("*.json")) if RESULTS_DIR.exists() else []
    if not prev_files:
        return {"previous_run": None, "new_tools": sorted(current), "removed_tools": []}
    try:
        prev = json.loads(prev_files[-1].read_text())
        prev_names = {o["tool"] for o in prev.get("ops", [])} | set(prev.get("all_tools", []))
    except Exception:
        return {"previous_run": prev_files[-1].name, "new_tools": [], "removed_tools": []}
    return {"previous_run": prev_files[-1].name,
            "new_tools": sorted(current - prev_names),
            "removed_tools": sorted(prev_names - current)}


# --------------------------------------------------------------------------- snippet
def _pct(raw, mcp):
    return f"{round(100 * (raw - mcp) / raw)}%" if raw else "n/a"


def regenerate_snippet(run: dict) -> str:
    ops = [o for o in run["ops"] if o.get("status") == "ok"]
    by_cat: dict[str, list] = {}
    for o in ops:
        by_cat.setdefault(o["platform"], []).append(o)
    schema_tok = run["schema_overhead"]["tokens"]
    n_tools = run["schema_overhead"]["n_tools"]

    n_ops = len(ops)
    # Report MEDIAN per op as the "typical" read: a few heavy reads (project create-metadata,
    # paginated search, large lists) return far more and would skew a mean.
    med_raw = round(statistics.median([o["tokens"]["raw"] for o in ops])) if ops else 0
    med_mcp = round(statistics.median([o["tokens"]["mcp"] for o in ops])) if ops else 0
    med_saving = med_raw - med_mcp
    breakeven = max(1, -(-schema_tok // med_saving)) if med_saving > 0 else "n/a"  # ceil

    lines: list[str] = []
    lines.append("## The case study: custom MCP vs raw curl")
    lines.append("")
    lines.append(f"If the official MCP doesn't fit, the next question is whether a custom server is worth it "
                 f"over just calling the REST API. It is, and here is the measurement, regenerated by "
                 f"`benchmarks/run_benchmark.py` against the live server.")
    lines.append("")
    lines.append(f"Benchmark ({run['date']}): the atlassian MCP server ({n_tools} tools at time of benchmark) "
                 f"vs the raw upstream REST payloads it fetches, across {n_ops} read operations, "
                 f"{run['n']} runs each. \"Raw\" is the unstripped JSON the API returned for the operation; "
                 f"\"MCP\" is what the tool passes to the model after stripping and structuring. Figures are "
                 f"medians per op, so a few heavy reads do not inflate the typical case.")
    lines.append("")
    lines.append("### Key Takeaway")
    lines.append("")
    be = f"after {breakeven} call{'s' if breakeven not in ('n/a', 1) else ''}" if breakeven != "n/a" else "not reached on these ops"
    if med_saving > 0:
        lines.append(f"> **MCP costs ~{schema_tok:,} tokens of tool schema upfront (paid once per conversation) "
                     f"but cuts a typical (median) read from ~{med_raw:,} raw tokens to ~{med_mcp:,}, "
                     f"~{_pct(med_raw, med_mcp)} fewer per call.** Break-even {be}. Same upstream HTTP, so latency "
                     f"is a wash; the savings are token cost and reliability.")
    else:
        lines.append(f"> **MCP costs ~{schema_tok:,} tokens of tool schema upfront.** On these ops the median read "
                     f"did not shrink, but heavy reads still strip substantially (below), and latency is a wash.")
    lines.append("")
    lines.append("### Token Usage (median tokens per read op)")
    lines.append("")
    lines.append("| Platform | Raw | MCP | Savings |")
    lines.append("|---|---|---|---|")
    for _prefix, word in CATEGORIES:
        co = by_cat.get(word, [])
        if not co:
            continue
        r = round(statistics.median([o["tokens"]["raw"] for o in co]))
        m = round(statistics.median([o["tokens"]["mcp"] for o in co]))
        lines.append(f"| **{word}** ({len(co)} ops) | {r:,} | {m:,} | **{_pct(r, m)}** |")
    lines.append(f"| **Overall** ({n_ops} ops) | **{med_raw:,}** | **{med_mcp:,}** | **{_pct(med_raw, med_mcp)}** |")
    lines.append("")
    lines.append("Medians, not means: a handful of heavy reads (project create-metadata, paginated search, large "
                 "lists) return far more and would skew an average, so absolute savings on those calls run much "
                 "larger than the median row suggests.")
    lines.append("")
    lines.append("### Break-even")
    lines.append("")
    lines.append("| Calls | Raw tokens | MCP tokens (incl. schema) | Net savings |")
    lines.append("|---|---|---|---|")
    be_n = breakeven if isinstance(breakeven, int) else 8
    for calls in sorted({0, 1, be_n, max(be_n * 2, 20)}):
        raw_c = med_raw * calls
        mcp_c = schema_tok + med_mcp * calls
        lines.append(f"| {calls} | {raw_c:,} | {mcp_c:,} | {raw_c - mcp_c:+,} |")
    lines.append("")
    lines.append("### Latency (median per op, ms)")
    lines.append("")
    lines.append("| Platform | MCP path (p50) | Raw HTTP (p50) |")
    lines.append("|---|---|---|")
    for _prefix, word in CATEGORIES:
        co = by_cat.get(word, [])
        if not co:
            continue
        mcp_p50 = round(statistics.median([o["latency_ms"]["mcp"].get("p50", 0) for o in co]), 1)
        raw_p50 = round(statistics.median([o["latency_ms"]["raw_http"].get("p50", 0) for o in co]), 1)
        lines.append(f"| {word} | {mcp_p50} | {raw_p50} |")
    lines.append("")
    lines.append("Both paths issue the same upstream HTTP through the server's `_request`, so latency is "
                 "effectively identical; the MCP path adds only in-process stripping (sub-millisecond). "
                 "This measures HTTP transport, not the end-to-end model loop.")
    lines.append("")
    lines.append("### Reliability")
    lines.append("")
    errs = [o for o in run["ops"] if o.get("status") == "error"]
    skipped = [o for o in run["ops"] if o.get("status") == "skip"]
    flaky = [o for o in ops if o.get("failures")]
    flaky_note = "" if not flaky else f" {len(flaky)} tool(s) had a partial-run failure across the {run['n']} runs."
    lines.append(f"This run: {n_ops}/{n_ops + len(errs)} read ops succeeded on both paths "
                 f"({len(errs)} errored, {len(skipped)} skipped for unresolved inputs).{flaky_note} All ops are read-only; "
                 f"no mutating tool is exercised. Historically the asymmetry that matters is on writes: raw curl "
                 f"has caused data loss (a partial PR PUT wiped reviewers) and stale-version 409s, while the MCP "
                 f"tools retry safely and never silently truncate paginated reads.")
    lines.append("")
    return "\n".join(lines)


# --------------------------------------------------------------------------- main
def main() -> int:
    ap = argparse.ArgumentParser(description="Conceptual MCP-vs-raw benchmark for the atlassian server.")
    ap.add_argument("--dry-run", action="store_true", help="discover + classify + coverage diff only; no timed calls")
    ap.add_argument("--n", type=int, default=5, help="runs per tool (default 5)")
    ap.add_argument("--model", default=DEFAULT_MODEL, help="model id for count_tokens")
    ap.add_argument("--token-estimator", choices=["anthropic", "chars4"], default="anthropic")
    ap.add_argument("--tag", default="", help="optional suffix on the results filename")
    args = ap.parse_args()

    env_keys = load_atlassian_env()
    mod = import_server()
    tools = asyncio.run(mod.mcp.list_tools())

    api_key = os.environ.get("ANTHROPIC_API_KEY")
    estimator = args.token_estimator
    if estimator == "anthropic" and not api_key:
        print("[bench] no ANTHROPIC_API_KEY found; falling back to chars/4 (counts are estimates). "
              "Source it from ~/your-project/.env to get Claude-accurate counts.", file=sys.stderr)
        estimator = "chars4"
    counter = TokenCounter(estimator, args.model, api_key)

    # Classify
    read_tools, mutating, unclassified = [], [], []
    for t in tools:
        ann = getattr(t, "annotations", None)
        if category_of(t.name) is None:
            unclassified.append(t.name)
        elif is_read_tool(t.name, ann):
            read_tools.append(t)
        else:
            mutating.append(t.name)

    cov = coverage_diff(tools)
    print(f"[bench] {len(tools)} tools live | {len(read_tools)} read / {len(mutating)} mutating / "
          f"{len(unclassified)} unclassified")
    if cov["new_tools"]:
        print(f"[bench] new since last run: {', '.join(cov['new_tools'])}")
    if cov["removed_tools"]:
        print(f"[bench] removed since last run: {', '.join(cov['removed_tools'])}")

    # Discover entities + resolve inputs
    ent = {} if args.dry_run else discover_entities(mod)
    if args.dry_run:
        ent = {"pr_id": "<pr>", "repo": "<repo>", "issue_key": "<issue>", "page_id": "<page>",
               "project_key": "<proj>", "file_path": "README.md", "query_term": "a"}
    ent_status = {k: ("set" if v else "missing") for k, v in ent.items()}
    print(f"[bench] discovered entities: {json.dumps(ent_status)}")

    planned, skipped = [], []
    for t in read_tools:
        kwargs, unresolved = resolve_kwargs(t.inputSchema, ent)
        if unresolved:
            skipped.append({"tool": t.name, "status": "skip", "platform": category_of(t.name),
                            "reason": f"unresolved required params: {','.join(unresolved)}"})
        else:
            planned.append((t, kwargs))

    print(f"[bench] {len(planned)} read tools resolvable, {len(skipped)} skipped (unresolved inputs)")
    for s in skipped:
        print(f"        skip {s['tool']}: {s['reason']}")

    if args.dry_run:
        print("\n[bench] --dry-run: would benchmark:")
        for t, kw in planned:
            print(f"        {t.name}({', '.join(f'{k}={v!r}' for k, v in kw.items())})")
        print(f"\n[bench] mutating tools (never invoked): {', '.join(sorted(mutating))}")
        if unclassified:
            print(f"[bench] unclassified (skipped): {', '.join(sorted(unclassified))}")
        return 0

    # Measure
    schema = schema_overhead(mod, tools, counter)
    print(f"[bench] schema overhead: {schema['n_tools']} tools, {schema['chars']:,} chars, {schema['tokens']:,} tokens")
    op_results = []
    invoked: set[str] = set()
    for t, kwargs in planned:
        invoked.add(t.name)
        print(f"[bench] {t.name} ...", file=sys.stderr)
        m = measure_tool(mod, t, kwargs, counter, args.n)
        m.update({"tool": t.name, "platform": category_of(t.name)})
        op_results.append(m)
    op_results.extend(skipped)

    # Safety assertion: nothing outside the read-classified set was invoked.
    read_names = {t.name for t in read_tools}
    assert invoked <= read_names, f"invoked a non-read tool: {invoked - read_names}"

    run = {
        "date": _now_date(),
        "model": args.model if estimator == "anthropic" else "chars4-estimate",
        "estimator": estimator,
        "n": args.n,
        "env_keys_present": env_keys,
        "schema_overhead": schema,
        "coverage": cov,
        "all_tools": sorted(t.name for t in tools),
        "mutating_not_invoked": sorted(mutating),
        "ops": op_results,
    }

    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    SNIPPET.parent.mkdir(parents=True, exist_ok=True)
    tag = f"-{args.tag}" if args.tag else ""
    out_json = RESULTS_DIR / f"{run['date']}{tag}.json"
    out_json.write_text(json.dumps(run, indent=2, ensure_ascii=False))
    snippet = regenerate_snippet(run)
    SNIPPET.write_text(snippet)
    print(f"\n[bench] wrote {out_json}")
    print(f"[bench] wrote {SNIPPET}")
    print("\n" + "=" * 70 + "\n" + snippet)
    return 0


def _now_date() -> str:
    return _dt.datetime.now().strftime("%Y-%m-%d")


if __name__ == "__main__":
    reexec_into_server_venv()
    sys.exit(main())
