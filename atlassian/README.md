# Atlassian MCP server

The worked example behind this repo's [case study](../README.md): a custom Model Context Protocol server for Bitbucket Data Center, Jira Cloud, and Confluence Cloud. Exposes 58 tools across the three products; the per-category breakdown is under Tools below.

## Setup

```bash
cd /Users/{user}/claude-mcp-servers/atlassian
./setup.sh
```

Configure credentials in `~/.claude.json` under `mcpServers.atlassian.env`:

| Var | Purpose |
|---|---|
| `BITBUCKET_URL` | Base URL of the Bitbucket Data Center instance |
| `BITBUCKET_PROJECT` | Default project key |
| `BITBUCKET_USERNAME` | Bitbucket username |
| `BITBUCKET_TOKEN` | Bitbucket personal access token |
| `JIRA_URL` | Base URL of the Jira Cloud instance |
| `CONFLUENCE_URL` | Base URL of the Confluence Cloud instance |
| `CONFLUENCE_EMAIL` | Atlassian account email (basic auth) |
| `CONFLUENCE_TOKEN` | Atlassian API token (basic auth) |

The Jira tools reuse `CONFLUENCE_EMAIL` / `CONFLUENCE_TOKEN` for Atlassian Cloud basic auth.

**Auth scheme.** Bitbucket Server requests send the PAT as an HTTP `Authorization: Bearer` token, scoped by `url.startswith(BB_URL)`. Bearer auth is exempt from Bitbucket Server's CAPTCHA account lockout (which guards the password-login path), so a failed or stale token cannot lock the account; a Basic credential would otherwise count toward it. Jira and Confluence (Atlassian Cloud) stay on Basic `email:api_token`, which Cloud requires.

## Tools

### Bitbucket (18)

- `bb_list_prs`: list pull requests in a repo
- `bb_my_prs`: your review queue across every repo in one call
- `bb_get_pr`: full PR details (reviewers, description, merge status)
- `bb_create_pr`: open a new PR
- `bb_update_pr`: edit PR title, description, reviewers
- `bb_decline_pr`: decline an open PR
- `bb_approve_pr`, `bb_unapprove_pr`, `bb_set_reviewer_status`: reviewer actions
- `bb_list_pr_comments`: list comments + threads, replies nested to full depth with per-node severity and task state (paginated)
- `bb_post_comment`: general or inline (file/line) comment
- `bb_reply_to_comment`: threaded reply
- `bb_update_comment`: edit text, resolve thread, set severity / task state
- `bb_delete_comment`: delete (uses version for optimistic locking)
- `bb_get_pr_diff`: raw diff
- `bb_get_file_content`: file at a ref
- `bb_list_branches`: branch list
- `bb_upload_attachment`: upload binary to a PR via signed-in Chrome tab

### Confluence (22)

- `confluence_get_page`: page body (storage format) + version + labels
- `confluence_create_page`: new page in a space
- `confluence_update_page`: replace body / title (auto-fetches version)
- `confluence_delete_page`: trash a page (recoverable); `purge=True` permanently removes it
- `confluence_archive_page`: archive a page (recoverable); use where you lack delete permission (many team spaces allow archive but not delete)
- `confluence_get_page_storage`: raw, unstripped storage body + version + title (find a unique anchor before patching)
- `confluence_patch_page`: surgical find/replace on the storage body; asserts the match count and fails closed on mismatch, leaving everything else byte-exact (inline comments, macros, and layout preserved)
- `confluence_get_child_pages`: sub-pages
- `confluence_get_page_history`: version history
- `confluence_search`: CQL search
- `confluence_get_spaces`, `confluence_search_spaces`: space lookup
- `confluence_add_labels`, `confluence_remove_labels`: page labels
- `confluence_get_attachments`: list attachments
- `confluence_upload_attachment`: upload binary attachment
- `confluence_get_footer_comments`, `confluence_create_footer_comment`: page-level / threaded reply comments
- `confluence_get_inline_comments`, `confluence_create_inline_comment`: anchored inline comments
- `confluence_resolve_inline_comment`: flip inline comment to resolved / reopened (see API quirk below)
- `confluence_delete_comment`: delete inline or footer comment

### Jira (18)

- `jira_search`: JQL search
- `jira_get_issue`: full issue details
- `jira_create_issue`, `jira_update_issue`, `jira_delete_issue`
- `jira_assign_issue`, `jira_transition_issue`, `jira_get_transitions`
- `jira_add_comment`, `jira_update_comment`, `jira_delete_comment`
- `jira_add_attachment`, `jira_delete_attachment`
- `jira_get_create_meta`: required-field metadata for new issues
- `jira_list_users`: Atlassian user search
- `jira_link_issues`, `jira_get_links`, `jira_unlink_issues`: dependency links. `jira_link_issues(from_key, to_key)` reads "from blocks to" (pass `link_type="Relates"` for symmetric); direction is encoded so the call site can't invert it. `jira_get_links` reads links back in UI-faithful direction; `jira_unlink_issues` removes by pair (optional `link_type` filter) or `link_id`

## Mentions

Comment and page-body tools auto-convert a bare `@first.last` handle into the real, notifying mention each product expects, so a mention written once renders as a live tag instead of dead text:

- **Bitbucket** (`bb_post_comment`, `bb_reply_to_comment`, `bb_update_comment`, `bb_create_pr`, `bb_update_pr`): a dotted handle is quoted to `@"first.last"`, the only form the Server API renders as a tag. Already-quoted handles, email addresses, and single-token `@` decorators are left untouched.
- **Jira** (`jira_add_comment`, `jira_update_comment`, `jira_create_issue`, `jira_update_issue`, `jira_transition_issue`): the handle is resolved to an Atlassian accountId and rewritten to the wiki token `[~accountId:<id>]`.
- **Confluence** (`confluence_create_page`, `confluence_update_page`, `confluence_patch_page`, and the storage-format comment tools): the handle is rewritten to the storage node `<ac:link><ri:user ri:account-id="<id>"/></ac:link>`. Storage bodies only, not ADF.

Resolution runs through a Jira user search, is cached (misses included), and fails closed: an unresolved handle is left as plain text and never raises into the post. Jira and Confluence Cloud share one accountId namespace, so a single resolver serves both.

## Remote transport (claude.ai custom connector)

The default transport is stdio, which is what Claude Code and Claude Desktop use; that path is unchanged. Set `ATLASSIAN_MCP_TRANSPORT=streamable-http` to serve the same server as a remote MCP endpoint at `/mcp` on `ATLASSIAN_MCP_HOST:ATLASSIAN_MCP_PORT` (default `(redacted-ip):8090`), which a claude.ai custom connector can reach over a tunnel or load balancer.

| Var | Purpose |
|---|---|
| `ATLASSIAN_MCP_TRANSPORT` | `stdio` (default) or `streamable-http` |
| `ATLASSIAN_MCP_HOST` / `ATLASSIAN_MCP_PORT` | bind address for the HTTP transport |
| `ATLASSIAN_MCP_AUTH0_DOMAIN` | Auth0 tenant domain; enables OAuth resource-server mode when set together with the two below |
| `ATLASSIAN_MCP_AUDIENCE` | expected JWT audience (the public endpoint URL) |
| `ATLASSIAN_MCP_PUBLIC_URL` | externally reachable URL, advertised in the protected-resource discovery doc |
| `ATLASSIAN_MCP_READONLY` | when truthy, drop every mutating tool and serve only the read tools |

With the three Auth0 vars set, the server runs as an OAuth 2.1 resource server: it validates the inbound RS256 bearer JWT (signature via the tenant JWKS, plus audience and issuer) and advertises `/.well-known/oauth-protected-resource` so the connector can discover the authorization server. The DNS-rebinding host guard is disabled in this mode, since the inbound Host header behind a tunnel or load balancer is the public hostname and every request is already gated by the bearer token over TLS. An unauthenticated `GET /health` returns `{"status":"ok"}` for a load-balancer or container liveness probe, and `GET /logo.png` serves the connector icon that the server advertises in `serverInfo.icons` (MCP spec 2025-11-25 / ABC-123). Claude Desktop renders that icon for local servers; claude.ai's custom-connector list does not yet (it shows a default placeholder for every custom connector), so the declaration is forward-prep. Swap the logo by replacing `logo.png`. The `Dockerfile` builds the containerized remote image; no secrets are baked in (all creds are injected at runtime).

## Setting up the remote connector

The server validates RS256 bearer tokens; it does not issue them. You supply an OIDC provider
that does. This was built and tested against Auth0, and any provider that issues RS256 JWTs with
a matching audience should work.

### Before you start

- **A public HTTPS URL** for `/mcp`. The vendor's cloud calls your server, not the user's
  browser, so a VPN-only or localhost address cannot work. An `ngrok` reserved domain or
  `cloudflared tunnel --url http://localhost:8099` is enough to pilot; a stable hostname behind
  a load balancer is what you want permanently.
- **Network line of sight** from wherever the server runs to your on-prem Bitbucket.
- **An OIDC provider** you can create an application and an API in.

### One value ties it all together

`ATLASSIAN_MCP_PUBLIC_URL` is load-bearing in two places at once, and they must agree exactly:

1. It becomes the host in the `WWW-Authenticate` `resource_metadata` pointer, so it has to be
   publicly reachable.
2. The client forwards it to your provider as the RFC 8707 `resource` parameter, so it must
   equal the provider's API identifier character for character.

Set `ATLASSIAN_MCP_AUDIENCE` to that same value.

### Provider setup, using Auth0 as the worked example

1. **Create an Application**, type Regular Web Application. Add the callback URL for each client
   you plan to connect (see the table below). Its Client ID and Secret go into the client's
   connector settings. The server never sees the secret; it only needs the domain and audience.
2. **Create an API** whose Identifier is exactly your public `/mcp` URL, signing algorithm RS256.
3. **Grant the application access to that API.** In Auth0 this is the API's Application Access
   tab, toggling the app row on. Newer tenants enforce this for authorization-code flows too, and
   skipping it produces gotcha 2 below.

Then run the server with `ATLASSIAN_MCP_TRANSPORT=streamable-http` plus the three Auth0 vars.

### Client callbacks

| Client | Callback URL to allow |
|---|---|
| claude.ai | `https://claude.ai/api/mcp/auth_callback` |
| ChatGPT | `https://chatgpt.com/connector/oauth/<connectorId>`, unique per connector |

The ChatGPT one has a trap worth knowing about. The `<connectorId>` is case sensitive, it
changes whenever you delete and recreate the connector, and a capital `I` and a lowercase `l`
are indistinguishable in most fonts. Do not retype it. Copy the exact URI out of the provider's
callback-mismatch error, which echoes the `redirect_uri` it received, and paste that. A single
wrong character fails while looking correct.

Also set ChatGPT's permission prompt to at least "Important changes." Its "Never" setting lets a
read-write server fire mutating tools unprompted under one identity, which is why
`ATLASSIAN_MCP_READONLY` exists.

### Three failures, in the order you will meet them

| Symptom | Cause | Fix |
|---|---|---|
| Provider rejects with "Service not found: `<url>`" | No API matches the requested resource | Create an API whose identifier equals your public `/mcp` URL exactly |
| "Client `<id>` is not authorized to access resource server `<url>`" | The app was never granted access to that API | Grant it on the API's Application Access tab |
| Client says it authorized but the connector errored, and the server logs `Invalid Host header` with a 421 | The DNS-rebinding guard rejects the public Host header behind a proxy | Already handled: the server disables that guard in OAuth mode, since the bearer token over TLS is the real gate |

### Debugging without a browser

Check what the server advertises, and that it challenges correctly:

```bash
curl -v https://<your-host>/mcp                                     # expect 401 + WWW-Authenticate
curl -s https://<your-host>/.well-known/oauth-protected-resource/mcp | jq .
curl -s https://<your-host>/health                                  # {"status":"ok"}
```

Replay the client's own authorize call to see the provider's verbatim rejection. A `Location`
carrying `?error=...&error_description=...` is your answer; one pointing at the login page means
the authorize step is clean:

```bash
curl -s -o /dev/null -w "%{redirect_url}\n" \
  "https://<AUTH0_DOMAIN>/authorize?response_type=code\
&client_id=<CLIENT_ID>\
&redirect_uri=https://claude.ai/api/mcp/auth_callback\
&resource=<your public /mcp URL>\
&scope=openid+profile+email\
&code_challenge=<S256_CHALLENGE>&code_challenge_method=S256&state=test"
```

## Audit log

Every tool call emits one structured JSON line to stderr, on both transports:

```
AUDIT {"ts":"2026-08-05T09:11:28.977+00:00","event":"tool_call","tool":"bb_get_pr","subject":"auth0|000000","client_id":"abc123XYZ","mcp_client":"claude-ai","mcp_client_version":"0.1.0","outcome":"ok","duration_ms":151.2}
```

| Field | Source | Empty when |
|---|---|---|
| `ts` | server clock, ISO 8601 with UTC offset | never |
| `subject` | `sub` claim of the validated JWT | stdio (no bearer token) |
| `client_id` | `azp` or `client_id` claim | stdio (no bearer token) |
| `mcp_client` / `mcp_client_version` | `clientInfo` from the MCP `initialize` handshake | client sent none |
| `tool` | invoked tool name | never |
| `outcome` | `ok`, or `error:<ExceptionClass>` | never |
| `duration_ms` | wall clock around the call | never |

Tool arguments are never recorded: they carry ticket bodies, page contents and search terms, and an audit trail should not become a second copy of the data it describes.

Two implementation notes. The wrapper sits on the tool manager rather than on `FastMCP.call_tool`, because FastMCP binds that handler during construction and a later patch of the attribute is never reached. And all timestamps use `%Y-%m-%dT%H:%M:%S%z`, including uvicorn's access lines, which ship with no timestamp at all by default; a bare wall-clock time cannot identify a day or line up across time zones.

## Pagination

Every list/search tool auto-paginates: instead of returning a single page capped at `limit`, it follows the endpoint's native paging until it has collected `limit` results (or the set is exhausted), deduplicated by page, and returns a uniform envelope:

```json
{ "count": 80, "results": [ ... ], "isLast": false, "truncated": true, "nextCursor": "..." }
```

- `isLast`: `true` only when the full result set was returned. Check it before trusting a count or sum.
- `truncated`: `true` when more results exist beyond `limit` (you hit the cap, not the end).
- resume token when truncated: `nextCursor` (cursor endpoints), `nextStart` (offset endpoints), or `nextPageToken` (`jira_search`). Pass it back, or just raise `limit`. A hard cap of 5000 items / 50 pages bounds every call.

Auto-paginated: `jira_search`, `jira_list_users`, `confluence_search`, `confluence_search_spaces`, `confluence_get_spaces`, `confluence_get_child_pages`, `confluence_get_attachments`, `confluence_get_inline_comments`, `confluence_get_footer_comments`, `bb_list_branches`. (`bb_list_pr_comments` forwards `isLastPage` / `nextPageStart` for caller-driven paging.) Four mechanisms are handled, one per API family: Bitbucket `start` / `isLastPage`, Jira `startAt`, Confluence v1 content/space `start` offset, and Confluence v1 `/search` + all v2 endpoints by opaque `cursor` (see quirk below).

## API quirks worth knowing

### `confluence_search` / `confluence_search_spaces`: cursor paging, `start` is ignored

Confluence Cloud's `GET /rest/api/search` ignores the `start` offset entirely (passing `start=25` silently re-serves page 1) and paginates only by an opaque `cursor` carried in `_links.next`. Both tools follow that cursor rather than incrementing `start`. One further wrinkle: a `type=space` search returns a phantom `_links.next` even when the result set is exhausted, so the paginator stops on a short page (fewer rows than requested) or a non-advancing cursor, not on the mere presence of a next-link. Confluence v1 content/space endpoints and all v2 endpoints honor `start` / `cursor` normally.

### `confluence_resolve_inline_comment`: `resolved` boolean, not `resolutionStatus` string

Confluence Cloud's `PUT /api/v2/inline-comments/{id}` endpoint accepts `{"resolved": true|false}` as the body to flip a thread's resolution state. The seemingly-natural `{"resolutionStatus": "resolved"}` is silently accepted but ignored. The GET after such a request will still report `resolutionStatus: "open"`.

This tool sends the correct shape. After a resolve, `resolutionStatus` returns `"resolved"`. After a subsequent unresolve, it returns `"reopened"` (Confluence's distinct state for "previously resolved, now active") rather than `"open"`.

### Standing rule: don't resolve Confluence comments without explicit user approval

Per `~/.claude/CLAUDE.local.md`, the default behaviour is to leave Confluence inline-comment threads alone. Replies only, no auto-resolve. `confluence_resolve_inline_comment` exists for the cases where the user explicitly directs a resolve (e.g. the anchored text has been removed by a rewrite and the thread is orphaned).

### `confluence_patch_page` vs `confluence_update_page`

`confluence_update_page` does a full-body replace: the entire page body must be supplied, so the model re-emits the whole storage XHTML (slow, and a transcription risk on large pages). `confluence_patch_page` is the surgical alternative: it fetches the current storage, asserts `find` occurs exactly `expect_count` times, replaces only that substring, and writes back with everything else byte-for-byte unchanged. It fails closed (no write) on a count mismatch, so a wrong or ambiguous anchor cannot silently corrupt the page. Use patch for small edits (a typo, punctuation, one attribute); use `confluence_update_page` only when rewriting most of the page. For whole-page rewrites where re-emitting the body inline is awkward, the Confluence REST API (`CONFLUENCE_EMAIL` / `CONFLUENCE_TOKEN`) with a file-based fetch -> edit -> PUT is the byte-exact fallback.

### `confluence_create_inline_comment` text anchoring

The `text_selection` must appear verbatim on the page. For substrings that appear multiple times, set `text_selection_match_index` (0-based) plus `text_selection_match_count` (total occurrences) to pin the anchor.

### `bb_post_comment` attachments

`attachment_paths` requires a signed-in Chrome tab open against the Bitbucket instance. The tool drives that tab via AppleScript to upload binaries, which Bitbucket's REST API does not directly accept for PR comments.

### Jira issue links: REST `inwardIssue` is the *blocker* (reverse of the public doc)

On this instance, `POST /rest/api/3/issueLink` renders the issue sent as `inwardIssue` as the one performing the link type's outward verb. To create "X blocks Y", X (the blocker) goes in `inwardIssue` and Y in `outwardIssue`, the opposite of Atlassian's documented example, which is why hand-built payloads invert. Use `jira_link_issues(from_key, to_key)` (maps `from` to `inwardIssue`) and `jira_get_links` (reads back in the same UI-faithful direction) instead of building the payload by hand. Verified against the live UI. Separately, `POST issueLink` returns `201` with an empty body; `_request` treats any empty `201`/`204` as success, since parsing the empty body as JSON would otherwise raise, get retried, and resend the POST, creating duplicate links.

## Local testing

There is no CI; tests run manually. Smoke-test the import after edits:

The repo's manual test suite (no CI gate, run by hand):
- `python3 benchmarks/test_run_benchmark.py` runs unit checks for the benchmark harness: read vs mutating classification, input resolution, the read-only `_request` guard, and snippet-vs-checker safety.
- `bash scripts/test_push_e2e.sh` is an end to end proof the pre-push hook gates a real push (needs a clean tree at origin/main; pushes only to a throwaway local remote).
- `bash scripts/verify_all.sh` runs the checker, the unit suite, and the hook test together.

To smoke-test after edits:

```bash
cd /Users/{user}/claude-mcp-servers/atlassian
.venv/bin/python3 -c "import atlassian; print('OK')"
```

For end-to-end verification of a single tool, the safest pattern is to create a probe object (page, ticket, comment), exercise the tool, and clean up. Example for `confluence_resolve_inline_comment`:

```python
import sys, os, json; sys.path.insert(0, '.')
for k, v in json.load(open(os.path.expanduser('~/.claude.json')))['mcpServers']['atlassian']['env'].items():
    os.environ[k] = v
import atlassian as A
created = A.confluence_create_inline_comment(page_id=PAGE, body='<p>probe</p>', text_selection='unique-anchor')
cid = created['id']
r = A.confluence_resolve_inline_comment(comment_id=cid, resolved=True)
assert r['resolutionStatus'] == 'resolved'
A.confluence_delete_comment(comment_id=cid, comment_type='inline')
```

## Repo

`https://github.com/jameswniu/onprem-bitbucket-jiraconfluence-mcp

Push to `origin/main` after editing.
