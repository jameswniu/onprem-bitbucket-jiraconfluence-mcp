import importlib.util, os
HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("rb", os.path.join(HERE, "run_benchmark.py"))
rb = importlib.util.module_from_spec(spec); spec.loader.exec_module(rb)

P = 0; F = 0
def ck(name, cond):
    global P, F
    if cond: P += 1; print(f"  [OK] {name}")
    else: F += 1; print(f"  [XX] {name}")

class FakeMod:
    def __init__(self): self.calls = []
    def _request(self, method, url, *a, **kw): self.calls.append((method, url)); return {"ok": True}

class Ann:
    def __init__(self, h): self.readOnlyHint = h

for i in (1, 2, 3):
    print(f"===== iteration {i} =====")
    ck("bb_get_pr read", rb.is_read_tool("bb_get_pr", None))
    ck("jira_get_links read", rb.is_read_tool("jira_get_links", None))
    ck("confluence_search read", rb.is_read_tool("confluence_search", None))
    ck("bb_my_prs read", rb.is_read_tool("bb_my_prs", None))
    ck("jira_link_issues mutating", not rb.is_read_tool("jira_link_issues", None))
    ck("bb_delete_comment mutating", not rb.is_read_tool("bb_delete_comment", None))
    ck("confluence_patch_page mutating", not rb.is_read_tool("confluence_patch_page", None))
    ck("non-prefixed never read", not rb.is_read_tool("foo_get_bar", None))
    ck("category bb_", rb.category_of("bb_get_pr") == "Bitbucket")
    ck("category unknown None", rb.category_of("foo_bar") is None)
    ck("readOnlyHint True overrides verb", rb.is_read_tool("jira_link_issues", Ann(True)))
    ck("readOnlyHint False overrides verb", not rb.is_read_tool("bb_get_pr", Ann(False)))

    kw, un = rb.resolve_kwargs({"properties": {"pr_id": {}, "repo": {}, "limit": {}}, "required": ["pr_id"]},
                               {"pr_id": 123, "repo": "r"})
    ck("resolve pr_id+repo, none unresolved", kw.get("pr_id") == 123 and kw.get("repo") == "r" and not un)
    kw2, un2 = rb.resolve_kwargs({"properties": {"file_path": {}}, "required": ["file_path"]}, {"pr_id": 1})
    ck("unresolved required file_path reported", un2 == ["file_path"])
    kw3, _ = rb.resolve_kwargs({"properties": {"jql": {}, "max_results": {}}, "required": []}, {})
    ck("jql resolves to bounded query", "ORDER BY updated" in kw3.get("jql", "") and "-30d" in kw3.get("jql", "") and kw3.get("max_results") == 10)

    fm = FakeMod(); itc = rb.Interceptor(fm); itc.__enter__()
    okget = True
    try: fm._request("GET", "https://x/rest/api/1.0/foo")
    except Exception: okget = False
    ck("guard allows GET", okget)
    oksearch = True
    try: fm._request("POST", "https://x/rest/api/3/search/jql")
    except Exception: oksearch = False
    ck("guard allows /search POST", oksearch)
    for bad in ("POST", "PUT", "DELETE"):
        blocked = False
        try: fm._request(bad, "https://x/rest/api/1.0/pull-requests/1")
        except RuntimeError: blocked = True
        ck(f"guard blocks {bad}", blocked)
    itc.__exit__()
    ck("guard restores original _request", fm._request == itc._orig)

    tc = rb.TokenCounter("chars4", "m", None)
    ck("chars4 count 400->100", tc.count("a" * 400) == 100)
    ck("chars4 empty->0", tc.count("") == 0)
    ck("chars4 caches", tc.count("xyz") == tc.count("xyz"))

    st = rb._stats([10, 20, 30, 40, 50])
    ck("stats p50=30", st["p50"] == 30)
    ck("stats n=5", st["n"] == 5)
    ck("stats empty n=0", rb._stats([])["n"] == 0)

    run = {"date": "2026-06-19", "n": 5, "schema_overhead": {"n_tools": 56, "chars": 46000, "tokens": 11000},
           "ops": [
               {"status": "ok", "tool": "bb_get_pr", "platform": "Bitbucket",
                "tokens": {"raw": 4000, "mcp": 800, "savings_pct": 80.0},
                "latency_ms": {"mcp": {"p50": 150}, "raw_http": {"p50": 148}}},
               {"status": "ok", "tool": "jira_get_issue", "platform": "Jira",
                "tokens": {"raw": 5000, "mcp": 1500, "savings_pct": 70.0},
                "latency_ms": {"mcp": {"p50": 300}, "raw_http": {"p50": 298}}},
               {"status": "ok", "tool": "confluence_get_page", "platform": "Confluence",
                "tokens": {"raw": 6000, "mcp": 5600, "savings_pct": 6.7},
                "latency_ms": {"mcp": {"p50": 200}, "raw_http": {"p50": 198}}},
               {"status": "error", "tool": "x", "platform": "Jira", "error_class": "HTTPError"}]}
    snip = rb.regenerate_snippet(run)
    ck("snippet starts with case-study header", snip.startswith("## The case study"))
    ck("snippet keeps 'tools at time of benchmark'", "56 tools at time of benchmark" in snip)
    ck("snippet has NO 'tools for interacting' (checker total)", "tools for interacting" not in snip)
    ck("snippet has NO 'Exposes N tools' (checker total)", "Exposes" not in snip)
    import re as _re
    bad_cat = _re.search(r"(?<!\*)\b(Bitbucket|Jira|Confluence)\s*\(\d+\)", snip)
    ck("snippet has NO bare 'Word (N)' count token", bad_cat is None)
    bad_tok = _re.search(r"`(bb_|jira_|confluence_)\w+`", snip)
    ck("snippet has NO backticked tool tokens", bad_tok is None)
    ck("snippet break-even line present", "Break-even" in snip)

print(f"\nRESULT: PASS={P} FAIL={F} => {'ALL PASS' if F == 0 else 'SOME FAILED'}")
