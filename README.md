<p align="center">
  <img src="assets/hero.svg" alt="Self-hosted Bitbucket MCP server for AI agents, plus a leaner Jira and Confluence: 58 tools over FastMCP stdio or one OAuth 2.1 connector URL, every call audit-logged; measured median token savings of 60.5 percent against the raw REST it wraps, at latency parity" width="100%">
</p>

<div align="center">

<b><font size="6">On-Prem Atlassian MCP</font></b>

<br/>

<img alt="golden repo" src="https://img.shields.io/badge/%E2%98%85-golden_repo-d4a017?style=flat-square&labelColor=0c1013">
<img alt="server FastMCP" src="https://img.shields.io/badge/server-FastMCP-dfe3e0?style=flat-square&labelColor=0c1013">
<img alt="transports stdio plus OAuth 2.1" src="https://img.shields.io/badge/transports-stdio_+_OAuth_2.1-8f9491?style=flat-square&labelColor=0c1013">
<img alt="58 tools across 3 products" src="https://img.shields.io/badge/tools-58_across_3_products-8f9491?style=flat-square&labelColor=0c1013">
<img alt="measured 23 ops vs raw REST" src="https://img.shields.io/badge/measured-23_ops_vs_raw_REST-8f9491?style=flat-square&labelColor=0c1013">
<img alt="license GPL-3.0" src="https://img.shields.io/badge/license-GPL--3.0-8f9491?style=flat-square&labelColor=0c1013">

<br/><br/>

<strong>Self-hosted Bitbucket for AI agents, the server the official MCP left out.</strong><br/>
One codebase, two transports, three products: responses trimmed to what a model<br/>
needs, pagination that cannot lie, and every call attributable to a person and a tool.

<br/>

<code>one server -> two transports -> three products</code>

</div>

---

Atlassian's official Model Context Protocol (MCP) server requires an Atlassian Cloud site, so **Bitbucket Data Center and Server cannot reach it at all**, which leaves self-hosted teams on raw REST. This repo closes that gap, and on the Cloud products Atlassian does cover it adds auto-pagination, verbatim error detail, static auth and an audit trail.

This repo is a server and a case study. The official MCP's limits come from Atlassian's own docs and issue tracker: no Bitbucket Data Center, OAuth that expires in under an hour, silent truncation. The token, latency and reliability numbers are measured, against the raw REST this server wraps. `atlassian` is the worked example, but the argument generalizes to any API you'd wrap.

Use this if any of the following is true:

- **Bitbucket Data Center or Server.** No official MCP reaches it, because self-hosted speaks a different API (`/rest/api/1.0`) that Cloud support does not carry over to.
- **Context burn on Atlassian reads.** A typical read here is **60 to 78% smaller** than the same read over raw REST, which is 2,013 input tokens saved per call.
- **No answer for who used what.** Every call logs the person, the AI client and version, the tool, and an ISO 8601 timestamp.

**Skip it** if you are all-Cloud and the official server already fits you.

One codebase, two transports, so the same 58 tools reach two very different audiences:

- **stdio** for coding agents on your own machine, which is how Claude Code and other local clients connect.
- **remote OAuth 2.1** for one container you deploy once, exposing `/mcp` as an RS256 bearer resource server so the whole org connects with a single URL.

**Verified on Claude Code, claude.ai and ChatGPT.** Latency matches calling REST directly (median per read: Bitbucket 151.2 vs 151.1 ms, Jira 292.1 vs 292.1 ms, Confluence 114.0 vs 114.0 ms), because the same upstream HTTP call runs either way and the trimming is sub-millisecond and in-process.

## Architecture

<p align="center">
  <img src="assets/architecture.svg" alt="Architecture: local agents over stdio and org clients over an OAuth 2.1 connector URL reach one server that wraps Bitbucket Data Center, Jira, and Confluence, trimming responses, auto-paginating, and audit-logging every call; the official Cloud-only MCP cannot reach Data Center at all" width="100%">
</p>

## Two gaps, not one

### Bitbucket Data Center: no official server reaches it

The [official Atlassian MCP][official] does support Bitbucket, but [Bitbucket Cloud only][supported], and it requires an Atlassian Cloud site as a prerequisite. Data Center and Server are not covered, and are not mentioned anywhere in its documentation. Self-hosted Bitbucket speaks `/rest/api/1.0`, a different API, so Cloud support does not carry over.

Community Bitbucket MCP servers do exist, and a few target Data Center. Three things separate this one, and the rest of this README measures them: responses trimmed to what a model needs, pagination that cannot hand you a partial answer silently, and one server across all three products. A task touching a ticket, a PR and a runbook is one integration, not three.

**Per-repo PR ids.** A Bitbucket PR id is unique only within its repo, so a bare number is ambiguous across repos. Every PR tool also accepts a PR URL or `repo#id`. A bare id resolves against your cross-repo dashboard: one match wins, several ask, and none falls back to the default repo. `bb_my_prs` lists your review queue across every repo in one call.

### Jira and Confluence: the official server exists, and it costs you

Four things a custom server does better on the two products Atlassian does cover:

- **Noisy responses.** Avatar URLs, null fields, metadata. This server strips them, saving ~60% tokens against raw REST.
- **Auth expires fast.** OAuth lasts 10-55 min ([issue][1], [thread][2]). This server uses static tokens.
- **Opaque 4xx errors.** A generic `400 Bad Request` drops the actionable detail on the floor. This server returns the response body verbatim (for example `Issue '(internal-ticket)' must be of type 'Epic'`) and skips the retry loop on 4xx.
- **Silent truncation.** Official list and search tools, and raw curl, return one page and stop, so large pulls quietly drop results. Every list and search tool here auto-paginates to `limit` and returns `isLast` and `truncated`, so a partial result is never mistaken for a complete one.

[official]: https://github.com/atlassian/atlassian-mcp-server
[supported]: https://support.atlassian.com/atlassian-rovo-mcp-server/docs/supported-tools/
[1]: https://github.com/atlassian/atlassian-mcp-server/issues/75
[2]: https://community.atlassian.com/forums/Rovo-questions/The-MCP-Auth-expires-too-fast/qaq-p/3124036

## The case study: custom MCP vs raw curl

If the official MCP doesn't fit, the next question is whether a custom server beats calling the REST API directly. It does.

The measurement: 23 read operations, 5 runs each, medians per op, taken 2026-06-20 against a live instance. Both arms are this server against the raw upstream REST it wraps. `benchmarks/run_benchmark.py` regenerates the tables; the prose here is what they mean for you.

<p align="center">
  <img src="assets/token_savings.svg" alt="Token savings per operation, MCP versus raw REST, across 23 measured operations on Bitbucket, Jira, and Confluence: most reads save 20 to 99 percent, two operations save nothing and are reported anyway" width="100%">
</p>

### What you actually save

A tool result is data the model has to read, so a cleaned result is a cheaper result. What "cheaper" buys you depends on how you pay:

- **Per token (metered API):** a typical read is ~60% smaller, so it costs ~60% less.
- **Flat subscription (for example Claude Code Pro/Max):** no per-token charge, so the win is throughput, not cash. Leaner results stretch your rolling 5-hour usage budget, about 2.5x more reads before you are rate-limited.

### What it costs in dollars

A typical read drops from ~3,328 to ~1,315 input tokens (2,013 saved). At current API input pricing:

| You pay with | Saved per read | Saved per 1,000 reads |
|---|---|---|
| Opus 4.8 API ($5 / 1M in) | ~$0.010 | ~$10 |
| Sonnet 4.6 API ($3 / 1M in) | ~$0.006 | ~$6 |
| Haiku 4.5 API ($1 / 1M in) | ~$0.002 | ~$2 |
| Flat subscription | $0 in cash | ~2.5x more reads per rolling 5-hour usage window |

Most interactive coding runs on Sonnet (the $3 row), so figure ~$0.006 saved per read, ~$6 per 1,000. Pennies a call, real money at team scale, and on a subscription it is the difference between finishing a session and hitting the wall.

### Break-even is one task, not ten calls

The tool schema costs ~19,000 tokens once per conversation, repaid after about 10 reads. That only sounds steep if you picture one task as one call. It isn't: one task is many calls, so you clear break-even inside the first task or two and bank ~60% on everything after.

### What a task actually costs

Five workflows a software engineer runs constantly, ranked by frequency. Each is one task, and each is many calls.

**1. Review a teammate's PR, ~6 calls**

<img src="benchmarks/diagrams/review-pr.png" width="665" alt="Review a PR: bb_my_prs, bb_get_pr, bb_get_pr_diff, bb_list_pr_comments, bb_post_comment, bb_approve_pr">

**2. Open a PR for your change, ~5 calls**

<img src="benchmarks/diagrams/open-pr.png" width="667" alt="Open a PR: bb_list_branches, bb_get_pr_diff, jira_get_issue, bb_create_pr, jira_transition_issue">

**3. Pick up a Jira ticket, ~6 calls**

<img src="benchmarks/diagrams/pick-up-ticket.png" width="719" alt="Pick up a ticket: jira_search, jira_get_issue, jira_get_links, jira_get_transitions, jira_transition_issue, jira_add_comment">

**4. Investigate a bug across PR, ticket, and docs, ~6 calls**

<img src="benchmarks/diagrams/investigate-bug.png" width="673" alt="Investigate a bug: jira_get_issue, jira_get_links, bb_list_prs, bb_get_pr_diff, confluence_search, confluence_get_page">

**5. Update a runbook, ~4 calls**

<img src="benchmarks/diagrams/update-runbook.png" width="498" alt="Update a runbook: confluence_search, confluence_get_page, confluence_get_page_storage, confluence_patch_page">

About 27 calls across five everyday tasks. The schema pays for itself in the first one; the rest run ~60% leaner the whole way.

### The measured detail

Token usage, median tokens per read op:

| Platform | Raw | MCP | Savings |
|---|---|---|---|
| **Bitbucket** (7 ops) | 8,955 | 2,423 | **73%** |
| **Jira** (6 ops) | 5,564 | 1,223 | **78%** |
| **Confluence** (10 ops) | 1,434 | 562 | **61%** |
| **Overall** (23 ops) | **3,328** | **1,315** | **60%** |

Medians, not means: a handful of heavy reads (project create-metadata, paginated search, large lists) return far more and would skew an average, so absolute savings on those calls run much larger than the median row suggests.

Break-even in raw tokens (schema repaid around call 10):

| Calls | Raw tokens | MCP tokens (incl. schema) | Net savings |
|---|---|---|---|
| 0 | 0 | 19,023 | -19,023 |
| 1 | 3,328 | 20,338 | -17,010 |
| 10 | 33,280 | 32,173 | +1,107 |
| 20 | 66,560 | 45,323 | +21,237 |

Latency, median per op: the same upstream HTTP runs through the server's `_request`, so it is effectively identical, the MCP path adds only sub-millisecond in-process stripping. Bitbucket 151.2 vs 151.1 ms, Jira 292.1 vs 292.1 ms, Confluence 114.0 vs 114.0 ms. This measures HTTP transport, not the end-to-end model loop.

Identical transport latency is the only possible result, not a disappointing one. Both arms issue the same upstream call, so the wrapper cannot outrun itself.

A leaner response plausibly does save wall-clock time in the model's prefill, since 2,013 fewer input tokens per read still have to be read by something. That is unmeasured, and this README does not claim it. Every call records its own `duration_ms` in the [audit log](#governance-who-called-from-which-ai-and-when), which is the server half of that measurement.

Reliability: 23/23 read ops succeeded on both paths (0 errored, 0 skipped). All ops are read-only; no mutating tool is exercised. The asymmetry that matters historically is on writes: raw curl has caused data loss (a partial PR PUT wiped reviewers) and stale-version 409s, while the MCP tools retry safely and never silently truncate paginated reads.

## The server: atlassian (Bitbucket + JIRA + Confluence)

58 tools for interacting with Bitbucket Server, JIRA, and Confluence. The full per-tool reference, auth scheme, pagination behavior, and API quirks live in [`atlassian/README.md`](atlassian/README.md).

### Where it runs

Remote mode is a standards play, not a per-vendor integration. Set `ATLASSIAN_MCP_TRANSPORT=streamable-http` plus the Auth0 env vars and the server exposes `/mcp` as an OAuth 2.1 resource server (RS256 bearer validation, `/health` and `/logo.png` routes, and an optional read-only mode). Any client that speaks MCP Streamable HTTP with OAuth registers that one URL, so nothing below needed client-specific code.

| Client | Transport | Status |
|---|---|---|
| Claude Code | stdio | Verified |
| claude.ai | remote connector | Verified |
| ChatGPT | remote connector | Verified |
| Other MCP-spec clients | either | Expected to work, untested |
| Grok | none available | Not possible today. xAI currently exposes function calling, web search, structured outputs and a batch API, with no custom MCP connector surface to register against. |

Verified means the connector was registered in that client and served real authenticated tool calls, not just an auth handshake.

One caveat on parity: 57 of the 58 tools are plain HTTP and behave identically on both transports. `bb_upload_attachment` is the exception, because it drives a browser session on the machine the server runs on. See [Attachments](#attachments-uploaded-through-your-browser-session) below.

### Why the remote transport matters

stdio serves people who already live in a terminal. The remote connector is what reaches everyone else: a product manager asking which tickets slipped this sprint, a support lead pulling the last five comments on an incident page, an analyst who wants a runbook summarized before a handover. Same tools, same permissions, no install, no venv, no config file to edit.

The on-prem constraint is what makes this worth building. Those users cannot reach a Cloud-only MCP at all, and handing a non-engineer raw REST is not an answer. One connector URL puts the whole toolset in a chat box they already have open.

The comment and page-body tools also auto-format a bare `@first.last` handle into each product's real notifying mention (Bitbucket `@"first.last"`, Jira and Confluence by resolved accountId). Transport setup and mention handling are both documented in [`atlassian/README.md`](atlassian/README.md).

### Hosting it for a whole org

Nothing about the remote transport is tied to one laptop. It is an ordinary containerized HTTP service: [`atlassian/Dockerfile`](atlassian/Dockerfile) builds it, every setting is injected at runtime, no secrets are baked into the image, and it runs as a non-root user. Deploy it once wherever your org already runs containers, then hand everyone the same connector URL.

Four pieces you supply, none of them cloud-specific:

| Piece | What it does | Notes |
|---|---|---|
| Container host | Runs the image | ECS, Cloud Run, AKS, Kubernetes, or a plain VM. No provider APIs are used, so the choice is yours. |
| Public HTTPS endpoint | Where clients register the connector | Terminate TLS at the load balancer, not in this process. Keeps the pre-auth surface thin. An ngrok reserved domain is the quickest way to pilot one before committing DNS. |
| OIDC provider | Mints the RS256 bearer tokens the server validates | Built and tested against Auth0. Any provider issuing RS256 JWTs with a matching audience should work. |
| Network path to Atlassian | Lets the server reach your on-prem instances | Usually the constraint that decides where it runs. |

#### The constraint that surprises people

**The endpoint cannot be VPN-only.** The chat vendor's cloud calls your server; the user's browser does not. Anthropic [states it plainly](https://support.claude.com/en/articles/11175166):

> your MCP server must be reachable over the public internet from Anthropic's IP ranges. Servers hosted on a private corporate network, behind a VPN, or blocked by a firewall won't connect.

So the service has to sit close enough to your network to reach on-prem Atlassian, while still terminating TLS somewhere a vendor's cloud can reach. That tension is the whole deployment problem, and it is worth settling with a security reviewer before building anything.

Two things to raise with that reviewer before they find them:

- **An IP allowlist is not an authentication boundary.** Anthropic publishes an outbound range ([`160.79.104.0/21`](https://platform.claude.com/docs/en/api/ip-addresses)), but it is a shared egress pool across all of their tenants, so anyone who learns your URL reaches your endpoint from an allowlisted IP. OpenAI publishes no connector egress ranges at all. The bearer token is the real gate on both; allowlisting only removes open-internet scanning.
- **Not every endpoint needs the same exposure.** `/mcp` must face the vendor's range. The browser-driven `/authorize` leg does not, and can stay VPN-locked, which RFC 9728 permits by letting the authorization server sit on a different origin from the resource server. That split is spec-legal; pilot-test it rather than promising it.

#### Why hosting it centrally is the safer posture, not the riskier one

The reflex is that a hosted endpoint is more exposure than a local install. Compare it to the status quo it replaces. The local path puts a long-lived Atlassian access token in plaintext on every laptop that wants access, with no central revocation, no audit trail, and one stolen laptop equal to that user's full scope. OWASP's MCP guidance names long-lived tokens as the pattern to move away from. A central deployment gives you one place to revoke, one audit log, and one kill switch.

Be honest about the limit: this design still holds long-lived Atlassian credentials server-side, so the gain is **revocation and audit**, not short-lived tokens.

#### Governance: who called, from which AI, and when

Handing an org one shared endpoint raises a fair question: who actually used this, and through what. Every tool call writes a single structured line to stderr, ready to ship to a SIEM without parsing:

```json
AUDIT {"ts":"2026-08-05T09:11:28.977+00:00","event":"tool_call","tool":"bb_get_pr","subject":"auth0|000000","client_id":"abc123XYZ","mcp_client":"claude-ai","mcp_client_version":"0.1.0","outcome":"ok","duration_ms":151.2}
```

| Field | Where it comes from | Answers |
|---|---|---|
| `ts` | Server clock, ISO 8601 with UTC offset | When, precisely enough to reconcile against Atlassian's own audit log |
| `subject` | `sub` claim on the validated JWT | Which person |
| `client_id` | `azp` / `client_id` claim | Which registered application |
| `mcp_client`, `mcp_client_version` | The MCP `initialize` handshake | Which AI vendor and build: Claude Code, claude.ai, ChatGPT, or anything else that connects |
| `tool` | The invoked tool name | What they did |
| `outcome`, `duration_ms` | The call itself | Whether it worked, and how long upstream took |

`mcp_client` is the field worth dwelling on. One deployment serving several vendors is otherwise opaque: the requests arrive as anonymous HTTPS from a cloud IP range, and nothing in the transport says which assistant a human was actually sitting in front of. The handshake does, and recording it is the difference between "someone read that pull request" and "someone read that pull request through ChatGPT at 09:11 UTC."

Two honest limits. `subject` and `client_id` are populated only in remote OAuth mode, since stdio has no bearer token to read them from; under stdio the caller is whoever owns the shell, and the line still records the client, tool, outcome and timing. And **arguments are deliberately never logged**: tool inputs carry ticket bodies, page contents and search terms, so recording them would turn an audit trail into a second copy of the data it exists to describe.

#### The permissions limit, stated plainly

The OAuth layer decides *who may call the server*. It does not decide *what they may do in Atlassian*. Credentials are read once from the process environment (`BITBUCKET_TOKEN`, `JIRA_TOKEN`, `CONFLUENCE_TOKEN`), so every caller acts as that one account, with that account's permissions, and Atlassian attributes every action to it. Per-user credential passthrough is the obvious next step and is not implemented. Three ways to bound it today:

- **Read-only shared account.** Set `ATLASSIAN_MCP_READONLY` and give the service account read scopes only. Safest, and it covers most non-engineer use.
- **One deployment per team.** Separate instance, separate service account, scoped to that team's projects.
- **Writes stay on stdio.** Non-engineers get the hosted read path; engineers who need to write run the server locally under their own token.

#### Why a local install does not cover this

"Everyone can just run it locally" is the common counter, and it is architecturally false for the people this is aimed at. Local stdio servers are a separate mechanism, and per Anthropic's docs they "aren't available in Cowork or claude.ai." Mobile cannot run one at all. A local install covers a laptop, with setup, and none of browser, mobile, or a hosted chat client. If your non-engineers work in a browser, the remote connector is the only path.

---

### Install (stdio, for coding agents)

Clone the repo first. The installer copies the server from the checkout beside it, so nothing is fetched over the network and no host is baked in.

Collect three things before you start. The installer prompts for each and cannot continue without them.

- Your Bitbucket Server base URL, for example `https://bitbucket.example.com`, and the project key you work in most.

- Bitbucket username and an HTTP access token. Create it under **HTTP access tokens** in your Bitbucket profile settings, with **PROJECT READ** and **REPOSITORY WRITE**.
- Atlassian email and [API token](https://id.atlassian.com/manage-profile/security/api-tokens). It inherits your account permissions and covers both JIRA and Confluence.

Python 3 with the `venv` module has to be present. Setup builds a virtualenv and fails if it is missing.

Run the installer. It copies the server, builds the venv, and wires your client config:

```bash
git clone https://github.com/jameswniu/onprem-prod-bitbucket-atlassian-mcp
cd onprem-prod-bitbucket-atlassian-mcp
bash atlassian/setup.sh
```

Restart your MCP client. Tools do not appear until it reconnects.

### Update

Pull the latest and re-run the installer. It reinstalls `atlassian.py` and upgrades dependencies, and preserves credentials, because setup detects an existing install and skips those prompts.

```bash
git pull && bash atlassian/setup.sh
```

### Troubleshooting

**Setup said "Complete" but your client does not see the MCP?** Run the verifier. It checks `~/.claude/mcp-servers/atlassian.py`, the venv, the imports, and the `~/.claude.json` wiring, and prints the missing piece. Those paths are the Claude Code layout; another stdio client will have its own config file, but the venv and import checks apply either way.

```bash
bash atlassian/setup.sh --verify
```

**Want to nuke and rebuild?** This deletes `~/.claude/mcp-servers/` and runs the full install. If `~/.claude.json` still has the `atlassian` entry, credential prompts are skipped.

```bash
bash atlassian/setup.sh --repair
```

**Common errors:**

| Error | Cause | Fix |
|-|-|-|
| `HTTP 401` from a tool | Bitbucket token expired or wrong | Generate a new HTTP access token on your Bitbucket server |
| `HTTP 403` from a tool | Token missing PROJECT READ | Recreate token with PROJECT READ + REPOSITORY WRITE |
| `atlassian.py not found` | setup.sh copied out of the repo | Run it from a checkout, so the server sits beside the script |
| `Failed to create Python venv` | `python3-venv` module missing | macOS: `brew install python`. Debian/Ubuntu: `sudo apt install python3-venv` |
| pip TLS / proxy error | Corp proxy blocks PyPI | Set `PIP_INDEX_URL` to your internal index server before running setup |
| `venv cannot import mcp/requests` | pip install partially failed | Re-run setup with the repair flag |

### Customize

Fork the repo and run `setup.sh` from your fork. It installs the `atlassian.py` sitting beside it, so a fork needs no other change and works on any host.

### Tools

**Bitbucket (18):** `bb_list_prs` `bb_my_prs` (your review queue across all repos) `bb_get_pr` `bb_get_pr_diff` `bb_create_pr` `bb_update_pr` `bb_approve_pr` `bb_unapprove_pr` `bb_decline_pr` `bb_set_reviewer_status` `bb_list_pr_comments` (replies nested to full depth, per-node severity/state) `bb_post_comment` `bb_update_comment` (resolve/unresolve, severity, task state) `bb_delete_comment` `bb_reply_to_comment` `bb_list_branches` `bb_get_file_content` `bb_upload_attachment` (uses your open browser session, see Attachments below). `bb_post_comment` / `bb_reply_to_comment` / `bb_update_comment` also accept an `attachment_paths` arg to upload and embed files in one call.

**JIRA (18):** `jira_get_issue` `jira_search` `jira_get_create_meta` `jira_create_issue` `jira_update_issue` `jira_transition_issue` `jira_get_transitions` `jira_add_comment` `jira_update_comment` (in-place body replacement) `jira_delete_comment` `jira_assign_issue` `jira_delete_issue` `jira_add_attachment` `jira_delete_attachment` `jira_list_users` `jira_link_issues` `jira_get_links` `jira_unlink_issues`

**Confluence (22):** `confluence_get_page` `confluence_search` `confluence_update_page` `confluence_create_page` `confluence_delete_page` (trash; `purge=True` permanent) `confluence_archive_page` (recoverable; where delete is not permitted) `confluence_get_child_pages` `confluence_get_attachments` `confluence_upload_attachment` `confluence_get_page_history` `confluence_add_labels` `confluence_remove_labels` `confluence_get_spaces` (server-side filters: type, keys, label) `confluence_search_spaces` (CQL fuzzy title) `confluence_create_inline_comment` `confluence_create_footer_comment` (fresh + threaded reply) `confluence_delete_comment` `confluence_get_inline_comments` `confluence_resolve_inline_comment` `confluence_get_footer_comments` `confluence_patch_page` (surgical find/replace, fails closed) `confluence_get_page_storage` (raw storage inspector)

---

### Attachments (uploaded through your browser session)

Bitbucket Data Center restricts HTTP access tokens to `/rest` and `/scm`, but the only attachment-upload endpoint is a web servlet that takes a logged-in session instead. So `bb_upload_attachment`, and the `attachment_paths` argument on the comment tools, borrow one you already have.

It looks for a tab already open on your Bitbucket host and evaluates a same-origin `XMLHttpRequest` inside it. The POST rides the browser's own cookies, so no token is involved. Two ways in, tried in order:

- **Chrome DevTools Protocol**, against `CDP_BROWSER_URL`. One websocket call into the existing tab.
- **AppleScript**, only if CDP is unreachable. Runs the identical JavaScript through `osascript`, and is the one path needing macOS Automation permission.

Nothing is clicked, no window opens, and focus never moves. You will not see it happen.

This is also why it does not flake. There is no element to locate and no page transition to wait on, so the usual failure modes of UI automation do not apply. The upload is one synchronous request that returns its real HTTP status: a `201` yields the attachment ref, a `302` or `401` reports the session as logged out, and anything else surfaces the status and body verbatim.

Returns a native `attachment:<repoId>/<id>` ref. Images render inline, video as a player, and documents (docx/xlsx/pptx/pdf) as download links. No artifacts branch is needed.

Requirements: a signed-in Bitbucket tab open in **Chrome**. There is no delete-attachment tool, since orphaned attachments are harmless and a repo admin can purge them. Very large files may hit an AppleScript size limit on the fallback path.

**Transport note:** this is the one tool that is not portable across transports. It reaches a browser on the machine where the server process runs, which under stdio is also your own machine. Over the remote connector those are two different machines, so the caller has no browser for the server to drive. Treat `bb_upload_attachment`, and the `attachment_paths` argument on the comment tools, as stdio-only. Every other tool is plain HTTP and behaves identically on both transports.

## Contributing (git hooks)

Change a server's tools and you update the tool counts and tool list in this README and the server's README. A committed pre-push hook enforces it, and blocks the push on three conditions:

- A server's `@mcp.tool()` count drifts from either README, in any phrasing: a `Category (N)` heading, a prose `N Category`, or the `N tools` total.
- A documented tool name is not a real tool, or a real tool is undocumented. Catches renames, removals and typos.
- A server `.py` changes without both READMEs changing.

It self-arms; no external bootstrap needed. Run once per clone:

```bash
bash scripts/setup-hooks.sh   # points this clone's core.hooksPath at .githooks
```

That arms `.githooks/pre-push`, which also chains your personal `.git/hooks/pre-push` first if you have one. Git deliberately won't auto-run a fresh clone's hooks, so this one command is the floor. Audit anytime: `python3 scripts/check_readme_consistency.py --all`.
