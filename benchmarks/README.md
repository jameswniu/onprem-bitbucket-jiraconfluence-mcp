# Benchmark: custom MCP vs raw REST

This is the harness behind the root README's case study. It re-measures how the `atlassian` MCP server compares to the raw upstream REST it wraps, on token cost, latency, and reliability.

## Provenance of the committed results

`results/2026-06-20.json` is a fixed historical measurement, taken against a live Bitbucket Data Center instance and an Atlassian Cloud site the author had credentials for at the time. Those credentials are gone, so that run cannot be reproduced or extended here. The numbers stand as recorded; they are not a claim that you can re-run them without an instance of your own.

To reproduce on your own systems, point the environment variables at your Bitbucket, Jira and Confluence, then run the harness. It introspects whatever tools are live and measures those, so it does not depend on the op list from any earlier run.

**Both arms are this server against the raw upstream REST it wraps.** The official Atlassian MCP is not an arm and never was: it is Cloud-only, so it cannot reach Bitbucket Data Center at all, which is the case this repo exists to make. Read every token and latency figure here as "versus raw REST," never as "versus the official server."

## Why it's conceptual, not a fixed op list

A benchmark that hardcodes a list of operations and their REST equivalents goes stale the instant the tool surface changes, recreating the very staleness it's meant to fix. So this harness hardcodes nothing about the tools. It introspects the live server and measures whatever is there now:

1. **Enumerate** the current tools via `mcp.list_tools()` (name + description + inputSchema).
2. **Classify** read vs mutating by a read-verb convention (`get_`/`list_`/`search_`/`my_`, or an explicit `readOnlyHint`). Default-deny: anything not positively a read is never invoked.
3. **Discover** live entities (a PR, an issue, a page) using the read list/search tools.
4. **Resolve** each tool's inputSchema parameters to those entities by name concept (`pr_id`->PR, `issue_key`->issue, `page_id`->page, `jql`/`cql`/`query`->a broad query, `limit`->small). A tool whose required params can't be resolved is skipped and reported, a visible coverage gap, not a crash.
5. **Intercept** the server's single HTTP helper `_request`. For one real invocation of each read tool it captures the raw upstream payload(s) (pre-strip, summed across pages) and the HTTP time; the tool's return value is the cleaned payload.
6. **Diff** the current tool surface against the previous run and report new / removed tools.
7. **Regenerate** the README case-study tables into `snippets/readme_benchmark.md` (paste-only; the harness never edits `README.md`).

So when you add a tool or change a feature, you don't edit this harness, you re-run it and it picks up the change. The coverage diff tells you exactly what's newly covered.

## Run it (manually only)

```bash
# Dry run: introspect + classify + show the plan + coverage diff. No live calls, no tokens counted.
python3 benchmarks/run_benchmark.py --dry-run

# Full run: Claude-accurate token counts need an Anthropic API key (your personal dev key).
ANTHROPIC_API_KEY=$(grep '^ANTHROPIC_API_KEY' ~/your-project/.env | cut -d= -f2-) \
  python3 benchmarks/run_benchmark.py
```

The script re-execs itself into the atlassian server's venv automatically, so a bare `python3` works. Flags: `--n` (runs per tool, default 5), `--model`, `--token-estimator anthropic|chars4`, `--tag`.

After a run, merge the refreshed figures from `snippets/readme_benchmark.md` into the root `README.md` case study. The dollar framing and the workflow diagrams there are hand-maintained, so update the table numbers in place, do not wholesale-paste over the section. Then run `python3 scripts/check_readme_consistency.py --all` and commit.

This is NOT wired into the pre-push hook. Re-run it when the tool surface or a tool's behavior changes.

## Regenerating the workflow diagrams

The case-study workflow diagrams live in `diagrams/` as mermaid `.mmd` sources. After editing one, re-render it to PNG with mermaid-cli:

```bash
cd benchmarks/diagrams
for n in review-pr open-pr pick-up-ticket investigate-bug update-runbook; do
  mmdc -i "$n.mmd" -o "$n.png" -c mermaid-config.json -b white -s 2
done
```

`mermaid-config.json` carries the shared theme plus `securityLevel: loose` (the styled node labels use inline HTML). Commit each regenerated `.png` next to its `.mmd`.

Two rules keep these legible, and both are easy to undo by accident.

**Three nodes per row, not six.** A README image is capped at GitHub's content column, about 1012 px, so anything wider is downscaled to fit and the render font cancels out: raising the font widens the diagram, which then downscales harder, and the text arrives the same size. Fewer nodes per row is the only lever that moves it. Mermaid will not wrap a linear chain, so each flow is written as two disconnected chains (`A ==> B ==> C` on one line, `D ==> E ==> F` on the next, with no edge between them), which mermaid stacks as two rows. Do not join them with a subgraph: mermaid ignores `direction` when a link crosses subgraph boundaries and the layout collapses to vertical.

**Rendered at 2x, displayed at 1x.** Each PNG is rendered with `-s 2` and referenced from the root README with an explicit `width` equal to half its pixel width, so it maps one image pixel to one device pixel on a high-DPI screen instead of being resampled. Re-rendering at a different scale means updating those `width` attributes to match.

## What it measures, honestly

- **Tokens (the real win):** "Raw" is the unstripped JSON the API returned for the operation; "MCP" is what the tool passes to the model after stripping and structuring. Counted with Anthropic `count_tokens` (or `chars/4` if no key, labeled as estimates).
- **Schema overhead:** the token cost of advertising all tools (`tools/list`), recomputed live, this drives break-even.
- **Latency:** both paths issue the same upstream HTTP through `_request`, so this is HTTP-transport-only and effectively a tie; the MCP path adds only sub-millisecond in-process stripping. It does NOT measure the end-to-end model loop.
- **Reliability:** read ops are expected to succeed on both sides; the asymmetry that matters historically is on writes (raw curl has caused data loss and stale-version 409s), which this read-only harness does not exercise.

## Safety

Read-only by construction: only positively-classified read tools run; the `_request` interceptor blocks any non-GET method (except the search POSTs) at the HTTP layer; a post-run assertion confirms no non-read tool was invoked. Credentials and the API key are never printed; `results/*.json` records env key *names* only, never values. It hits the live production Bitbucket and Atlassian read endpoints with a modest number of calls.
