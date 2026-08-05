"""
Atlassian MCP Server for Bitbucket, JIRA, and Confluence.

Exposes tools for interacting with Bitbucket Server, JIRA, and Confluence
REST APIs. Bakes in API quirks: reviewer preservation on PR updates, threadResolved
format, inline comment anchors, and retry with exponential backoff.

Auth: reads BITBUCKET_USERNAME/BITBUCKET_TOKEN and JIRA_USERNAME/JIRA_TOKEN from env.
Falls back to CONFLUENCE_EMAIL/CONFLUENCE_TOKEN for JIRA (same Atlassian Cloud instance).
Confluence uses CONFLUENCE_EMAIL/CONFLUENCE_TOKEN directly.
"""

import json
import logging
import os
import re
import sys
import time
from datetime import datetime, timezone
from typing import Any

import requests

# Audit lines have to be reconcilable against Atlassian's own audit log, so every
# timestamp carries a date and a UTC offset. A bare wall-clock time cannot identify
# a day, and cannot be lined up across time zones.
_LOG_DATEFMT = "%Y-%m-%dT%H:%M:%S%z"

logging.basicConfig(
    stream=sys.stderr,
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    datefmt=_LOG_DATEFMT,
)
log = logging.getLogger("atlassian-mcp")
from mcp.server.fastmcp import FastMCP

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

BB_URL = os.environ.get("BITBUCKET_URL", "")
BB_PROJECT = os.environ.get("BITBUCKET_PROJECT", "")


def _detect_repo() -> str:
    """Try to detect repo slug from git remote origin URL."""
    import subprocess
    try:
        url = subprocess.check_output(
            ["git", "remote", "get-url", "origin"],
            stderr=subprocess.DEVNULL, text=True,
        ).strip()
        # SSH: git@bitbucket.example.com
        # HTTPS: https://user@bitbucket.example.com
        slug = url.rstrip("/").rsplit("/", 1)[-1].removesuffix(".git")
        return slug
    except Exception:
        return ""  # Fail visibly — tools will require explicit repo param


BB_REPO = os.environ.get("BITBUCKET_REPO") or _detect_repo()
BB_USER = os.environ.get("BITBUCKET_USERNAME", "")
BB_TOKEN = os.environ.get("BITBUCKET_TOKEN", "")

JIRA_URL = os.environ.get("JIRA_URL", "")
JIRA_USER = os.environ.get("JIRA_USERNAME") or os.environ.get("CONFLUENCE_EMAIL", "")
JIRA_TOKEN = os.environ.get("JIRA_TOKEN") or os.environ.get("CONFLUENCE_TOKEN", "")

CONFLUENCE_URL = os.environ.get("CONFLUENCE_URL", "")
CONFLUENCE_USER = os.environ.get("CONFLUENCE_EMAIL", "")
CONFLUENCE_TOKEN = os.environ.get("CONFLUENCE_TOKEN", "")

MAX_RETRIES = 3
BACKOFF_BASE = 1.0  # seconds

# Jira Cloud's enhanced JQL search (/rest/api/3/search/jql) caps a single page and
# paginates by an opaque nextPageToken (no startAt, and it does NOT return a total).
# jira_search loops over that token until it has max_results issues or Jira reports
# isLast, so a sorted query that overflows one page no longer silently truncates.
_JIRA_PAGE_SIZE = 100         # per-request page size we ask Jira for
_JIRA_MAX_PAGES = 50          # safety stop: never follow more than this many pages
_JIRA_SEARCH_HARD_CAP = 5000  # absolute ceiling on issues returned by one call

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _parse_repo_ref(repo: str = "") -> tuple[str, str, bool]:
    """Parse a repo reference into (namespace, slug, is_personal).

    Three accepted forms:
      - bare 'slug'     gives namespace = BB_PROJECT (the default project)
      - 'PROJECT/slug'  gives namespace = PROJECT     (cross-project support)
      - '~user/slug'    gives namespace = user, is_personal = True
    Empty input falls back to the auto-detected default repo (BB_REPO).
    """
    ref = (repo or BB_REPO).strip()
    if ref.startswith("~"):
        parts = ref[1:].split("/", 1)
        if len(parts) == 2:
            return (parts[0], parts[1], True)
        return (parts[0], "", True)
    if "/" in ref:
        proj, slug = ref.split("/", 1)
        return (proj, slug, False)
    return (BB_PROJECT, ref, False)


def _bb_repo_base(repo: str = "") -> str:
    """Build Bitbucket REST base URL, handling cross-project and personal (~user/slug) repos."""
    ns, slug, personal = _parse_repo_ref(repo)
    kind = "users" if personal else "projects"
    return f"{BB_URL}/rest/api/1.0/{kind}/{ns}/repos/{slug}"


def _bb_browse_base(repo: str = "") -> str:
    """Build Bitbucket browse URL prefix for links."""
    ns, slug, personal = _parse_repo_ref(repo)
    kind = "users" if personal else "projects"
    return f"{BB_URL}/{kind}/{ns}/repos/{slug}"


def _bb_project_key(repo: str = "") -> str:
    """Return the project key for ref payloads. Personal repos use ~username."""
    ns, _slug, personal = _parse_repo_ref(repo)
    return f"~{ns}" if personal else ns


def _bb_repo_slug(repo: str = "") -> str:
    """Return the bare repo slug (strips namespace prefix for cross-project / personal repos)."""
    _ns, slug, _personal = _parse_repo_ref(repo)
    return slug


# ---------------------------------------------------------------------------
# Cross-repo PR reference resolution
#
# Bitbucket PR ids are per-repo sequences: id 43 names a different PR in every repo.
# A PR's identity is the (project, repo, id) triple. These helpers let any PR tool
# accept that full identity (a browse/REST URL or 'repo#id'), and still do the right
# thing for a bare id when the caller is on a different repo or gave no repo, by
# resolving the id against the user's cross-repo dashboard.
# ---------------------------------------------------------------------------

_PR_REF_URL_RE = re.compile(
    r"/(?:projects/(?P<proj>[^/]+)|users/(?P<user>[^/]+))/repos/(?P<slug>[^/]+)/pull-requests/(?P<id>\d+)(?=$|[/?#])"
)

_DASHBOARD_TTL = 60.0  # seconds; amortizes the dashboard fetch across a burst of calls
_DASHBOARD_CACHE: dict[str, tuple[float, list]] = {}


def _dashboard_prs(state: str = "ALL") -> list:
    """Every PR the authenticated user has a role on, across ALL repos (Bitbucket dashboard).

    Short-TTL cached. Fails safe: any error returns [] so bare-id resolution falls back
    to the default repo instead of raising.
    """
    key = state.upper()
    now = time.monotonic()
    hit = _DASHBOARD_CACHE.get(key)
    if hit and now - hit[0] < _DASHBOARD_TTL:
        return hit[1]
    try:
        params: dict[str, Any] = {}
        if key != "ALL":
            params["state"] = key
        prs, _is_last, _next = _paginate_bb(
            f"{BB_URL}/rest/api/1.0/dashboard/pull-requests", _bb_auth(), params, _PAGE_HARD_CAP
        )
    except Exception:
        return []  # do NOT cache a failed fetch: let the next call retry instead of pinning [] for the TTL
    _DASHBOARD_CACHE[key] = (now, prs)
    return prs


def _repo_ref_of(pr: dict) -> str:
    """Canonical repo ref ('slug', 'PROJECT/slug', or '~user/slug') for a dashboard PR."""
    repo_obj = (pr.get("toRef") or {}).get("repository") or {}
    slug = repo_obj.get("slug", "")
    if not slug:
        return ""
    project = repo_obj.get("project") or {}
    if project.get("type") == "PERSONAL":
        owner = (project.get("owner") or {}).get("slug") or project.get("name", "").lstrip("~")
        return f"~{owner}/{slug}" if owner else slug
    key = project.get("key", "")
    return slug if key in ("", BB_PROJECT) else f"{key}/{slug}"


def _dashboard_repos_for_id(pr_id: int) -> list[str]:
    """Distinct repos (role-scoped) that contain a PR with this id."""
    seen: list[str] = []
    for pr in _dashboard_prs("ALL"):
        if pr.get("id") == pr_id:
            ref = _repo_ref_of(pr)
            if ref and ref not in seen:
                seen.append(ref)
    return seen


def _canon_repo_ref(r: str) -> str:
    """Normalize 'PROJECT/slug' to bare 'slug' when PROJECT is the default project.

    Personal (~user/slug) and other-project refs are returned unchanged, so every
    resolution path emits the same repo string for the same repo.
    """
    r = r.strip()
    if r.startswith("~") or "/" not in r:
        return r
    proj, slug = r.split("/", 1)
    return slug if proj == BB_PROJECT else r


def _resolve_pr_ref(ref, repo: str = "") -> tuple[str, int]:
    """Resolve a PR reference (+optional repo) to (repo, pr_id).

    Accepts a bare id (int or digit string), a browse/REST PR URL, or a
    'PROJECT/slug#id' / 'slug#id' / '~user/slug#id' shorthand.

    An explicit repo (passed in `repo` or embedded in `ref`) always wins. A bare id
    with NO repo is resolved against the user's dashboard so it still works when you are
    sitting on a different repo: exactly one role-repo with that id gives that repo;
    several gives a ValueError listing them (caller re-specifies); none falls back to the
    default repo (unchanged behavior for PRs you have no role on).
    """
    if isinstance(ref, str):
        s = ref.strip()
        if s.isdigit():
            ref = int(s)
        else:
            m = _PR_REF_URL_RE.search(s)
            if m:
                pid = int(m["id"])
                if m["user"]:
                    return (f"~{m['user']}/{m['slug']}", pid)
                return (_canon_repo_ref(f"{m['proj']}/{m['slug']}"), pid)
            r, sep, i = s.rpartition("#")
            r, i = r.strip(), i.strip()
            if sep and i.isdigit() and "#" not in r:
                if r:
                    cr = _canon_repo_ref(r)
                    if not cr:
                        raise ValueError(
                            f"Unrecognized PR reference: {ref!r}. Pass a numeric id, a PR URL, or 'repo#id'."
                        )
                    return (cr, int(i))
                ref = int(i)  # bare '#43' (empty repo): treat as a bare id and disambiguate
            else:
                raise ValueError(
                    f"Unrecognized PR reference: {ref!r}. Pass a numeric id, a PR URL, or 'repo#id'."
                )
    pr_id = int(ref)
    if repo:
        cr = _canon_repo_ref(repo)
        if not cr:
            raise ValueError(f"Invalid repo {repo!r}: empty slug after the project key.")
        return (cr, pr_id)  # explicit repo: honor it, never disambiguate
    matches = _dashboard_repos_for_id(pr_id)
    if len(matches) == 1:
        return (matches[0], pr_id)
    if len(matches) > 1:
        raise ValueError(
            f"PR id {pr_id} is ambiguous across repos you have a role on: "
            f"{', '.join(matches)}. Re-call with repo='<one of these>' or pass a PR URL / 'repo#id'."
        )
    return (BB_REPO, pr_id)  # not in your dashboard; fall back to the default repo


def _bb_auth() -> tuple[str, str]:
    return (BB_USER, BB_TOKEN)


def _jira_auth() -> tuple[str, str]:
    return (JIRA_USER, JIRA_TOKEN)


def _confluence_auth() -> tuple[str, str]:
    return (CONFLUENCE_USER, CONFLUENCE_TOKEN)


_NOISE_KEYS = {
    "avatarUrls", "profilePicture", "_expandable",  # JIRA/Confluence
    "hierarchyId", "scmId", "statusMessage", "forkable", "archived",  # BB repo metadata
}


def _strip_noise(obj: Any) -> Any:
    """Recursively strip null values, avatar URLs, and API metadata from responses."""
    if isinstance(obj, dict):
        cleaned = {}
        for k, v in obj.items():
            if v is None or k in _NOISE_KEYS:
                continue
            if k == "self" and isinstance(v, str) and v.startswith("http"):
                continue
            # Strip _links (Confluence/JIRA) and links (Bitbucket) down to essentials
            if k in ("_links", "links") and isinstance(v, dict):
                webui = v.get("webui")
                if webui:
                    cleaned[k] = {"webui": webui}
                continue
            # Trim nested repository objects to slug + project key only
            if k == "repository" and isinstance(v, dict) and "slug" in v:
                proj = v.get("project", {})
                cleaned[k] = {"slug": v["slug"], "project": {"key": proj.get("key", "")}}
                continue
            cleaned[k] = _strip_noise(v)
        return cleaned
    if isinstance(obj, list):
        return [_strip_noise(item) for item in obj]
    return obj


def _request(
    method: str,
    url: str,
    auth: tuple[str, str],
    json: dict | None = None,
    params: dict | None = None,
    headers: dict | None = None,
    files: dict | None = None,
    data: dict | None = None,
) -> dict | list | str:
    """HTTP request with retry + exponential backoff on 429/5xx.

    For multipart uploads, pass files= (and optionally data= for form fields).
    When files= is set, json= is ignored (requests handles Content-Type).
    Extra headers can be passed via headers= (e.g., X-Atlassian-Token).
    """
    log.info("%s %s", method.upper(), url)
    last_exc: Exception | None = None
    # Bitbucket Server (on-prem) is authenticated with the PAT as a Bearer
    # token: Bearer auth is exempt from its CAPTCHA account lockout, whereas a
    # failed or stale Basic credential counts toward it. Atlassian Cloud
    # (Jira/Confluence) requires Basic email:api_token, so only Bitbucket URLs switch.
    req_headers = dict(headers or {})
    req_auth = auth
    if auth and auth[1] and url.startswith(BB_URL):
        req_headers.setdefault("Authorization", f"Bearer {auth[1]}")
        req_auth = None
    for attempt in range(MAX_RETRIES):
        try:
            resp = requests.request(
                method,
                url,
                auth=req_auth,
                json=json if files is None else None,
                data=data if files is not None else None,
                params=params,
                headers=req_headers,
                files=files,
                timeout=30,
            )
            if resp.status_code in (429, 500, 502, 503, 504) and attempt < MAX_RETRIES - 1:
                wait = BACKOFF_BASE * (2 ** attempt)
                time.sleep(wait)
                continue
            if 400 <= resp.status_code < 500:
                try:
                    body = resp.json()
                except ValueError:
                    body = resp.text
                raise requests.HTTPError(
                    f"{resp.status_code} {resp.reason} for url: {url}: {body}",
                    response=resp,
                )
            resp.raise_for_status()
            # Bodyless success: 204 No Content, or a 201 Created with an empty body (e.g. POST
            # issueLink). Return a status marker rather than calling resp.json() on an empty string,
            # which would raise JSONDecodeError, get caught below as a RequestException, and be
            # retried, resending the write and creating duplicates. Scoped to 201/204 so an
            # unexpectedly empty 200/GET still surfaces instead of being masked as success.
            if resp.status_code == 204 or (resp.status_code == 201 and not resp.content):
                return {"status": "ok", "code": resp.status_code}
            if resp.headers.get("content-type", "").startswith("application/json"):
                return resp.json()
            return resp.text
        except requests.RequestException as exc:
            last_exc = exc
            # 4xx is deterministic; do not retry.
            resp = getattr(exc, "response", None)
            if resp is not None and 400 <= resp.status_code < 500:
                break
            if attempt < MAX_RETRIES - 1:
                time.sleep(BACKOFF_BASE * (2 ** attempt))
    log.error("%s %s failed after %d attempts: %s", method.upper(), url, attempt + 1, last_exc)
    raise last_exc  # type: ignore[misc]


# ---------------------------------------------------------------------------
# Bitbucket attachments (browser-driven upload via the signed-in Chrome tab)
#
# Bitbucket DC restricts HTTP access tokens to /rest and /scm, but the only
# attachment-upload endpoint is the web servlet
# POST /projects/<key>/repos/<slug>/attachments, which needs a logged-in browser
# session. Uploads now run via Chrome DevTools Protocol (CDP) on the shared Chrome
# instance at http://(redacted-ip):9222 (deterministic: one browser, one Bitbucket tab).
# AppleScript is retained as a fallback when CDP is unreachable or has no Bitbucket tab.
# Requires Chrome open with a Bitbucket tab and macOS Automation permission
# for Chrome (fallback path only).
# ---------------------------------------------------------------------------

_IMAGE_EXTS = {"png", "jpg", "jpeg", "gif", "webp", "svg", "bmp"}
_MIME_BY_EXT = {
    "png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg", "gif": "image/gif",
    "webp": "image/webp", "svg": "image/svg+xml", "bmp": "image/bmp",
    "mp4": "video/mp4", "webm": "video/webm", "mov": "video/quicktime", "pdf": "application/pdf",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
}

# Hostname extracted from BB_URL once; used by CDP tab-discovery to match the Bitbucket tab.
_BB_HOST = BB_URL.split("://", 1)[-1].split("/")[0]


def _require_bb_url() -> str:
    """Return the configured Bitbucket host, or fail loudly.

    An empty BITBUCKET_URL leaves _BB_HOST empty, and an empty needle matches
    every URL, so a tab search would silently pick the first tab it saw. Fail
    instead, naming the variable to set.
    """
    if not _BB_HOST:
        raise ValueError("BITBUCKET_URL is not set; export it (for example https://bitbucket.example.com) and retry.")
    return _BB_HOST


def _cdp_find_bitbucket_tab(base_url: str) -> str | None:
    """Return the webSocketDebuggerUrl of the first CDP page tab whose URL contains the Bitbucket host.

    GETs {base_url}/json/list via urllib with a 3 s timeout. Returns None on any
    connection error, timeout, or when no matching tab is found.
    """
    import json as _json
    import urllib.error
    import urllib.request

    try:
        with urllib.request.urlopen(f"{base_url}/json/list", timeout=3) as resp:
            targets = _json.loads(resp.read())
    except (urllib.error.URLError, OSError, ValueError):
        return None
    host = _require_bb_url()
    for target in targets:
        if target.get("type") == "page" and host in target.get("url", ""):
            ws_url = target.get("webSocketDebuggerUrl")
            if ws_url:
                return ws_url
    return None


def _cdp_eval(ws_url: str, js: str, timeout: float) -> str | None:
    """Evaluate *js* in the tab identified by *ws_url* via CDP Runtime.evaluate.

    Sends Runtime.evaluate with awaitPromise=True, reads messages until the id-1
    response, and returns the string value. Raises ValueError if the JS throws
    (exceptionDetails present) or the return value cannot be read.
    """
    import json as _json
    import websocket  # websocket-client

    # suppress_origin: Chromium 136+ rejects WS upgrades carrying an Origin header
    # unless --remote-allow-origins is set; header-less connects are always allowed.
    ws = websocket.create_connection(ws_url, timeout=timeout, suppress_origin=True)
    try:
        ws.send(_json.dumps({
            "id": 1,
            "method": "Runtime.evaluate",
            "params": {"expression": js, "awaitPromise": True, "returnByValue": True},
        }))
        while True:
            raw = ws.recv()
            msg = _json.loads(raw)
            if msg.get("id") == 1:
                if "exceptionDetails" in msg.get("result", {}):
                    desc = msg["result"]["exceptionDetails"].get("text", "unknown JS error")
                    raise ValueError(f"CDP JS exception: {desc}")
                return msg.get("result", {}).get("result", {}).get("value")
    finally:
        ws.close()


def _bb_browser_upload(file_path: str, repo: str = "") -> dict:
    """Upload a file as a Bitbucket attachment through the signed-in Chrome tab.

    Tries Chrome DevTools Protocol first (CDP_BROWSER_URL env var, default
    http://(redacted-ip):9222): finds the Bitbucket tab deterministically and injects the
    upload JS directly, avoiding the multi-instance race. Falls back to AppleScript
    when the CDP endpoint is unreachable or has no Bitbucket tab open. Returns the native
    attachment ref (attachment:<repoId>/<id>) plus ready-to-paste markdown. Raises
    ValueError with an actionable message if the file is missing, no Bitbucket tab is
    open, the browser session is logged out, or Chrome cannot be driven.
    """
    import base64
    import json as _json
    import re
    import subprocess
    import tempfile

    if not os.path.isfile(file_path):
        raise ValueError(f"File not found: {file_path}")
    name = os.path.basename(file_path).replace('"', "").replace("'", "")
    ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    mime = _MIME_BY_EXT.get(ext, "application/octet-stream")
    is_image = ext in _IMAGE_EXTS
    with open(file_path, "rb") as fh:
        b64 = base64.b64encode(fh.read()).decode("ascii")

    # Relative path keeps the in-tab request same-origin on the Bitbucket host
    path = _bb_browse_base(repo)[len(BB_URL):] + "/attachments"
    js = (
        "(function(){try{"
        "var b64='%s';var bin=atob(b64),len=bin.length,bytes=new Uint8Array(len);"
        "for(var i=0;i<len;i++){bytes[i]=bin.charCodeAt(i);}"
        "var fd=new FormData();fd.append('files',new Blob([bytes],{type:'%s'}),'%s');"
        "var x=new XMLHttpRequest();x.open('POST','%s',false);"
        "x.setRequestHeader('X-Atlassian-Token','no-check');x.send(fd);"
        "return JSON.stringify({status:x.status,body:x.responseText});"
        "}catch(e){return JSON.stringify({status:'ERR',body:''+e});}})()"
    ) % (b64, mime, name, path)

    # CDP path: deterministic, targets the shared Chrome instance only.
    cdp_base = os.environ.get("CDP_BROWSER_URL", "http://(redacted-ip):9222")
    used_cdp = False
    ws_url = _cdp_find_bitbucket_tab(cdp_base)
    if ws_url is not None:
        log.info("_bb_browser_upload: using CDP path (%s)", cdp_base)
        try:
            result = _cdp_eval(ws_url, js, timeout=120)
            used_cdp = True
        except ValueError as exc:
            # JS threw inside the page; AppleScript would run the same JS in the
            # same tab and fail identically, so surface it instead of falling back.
            raise ValueError(f"CDP upload error: {exc}") from exc
        except Exception as exc:
            # Transport-level failure (websocket-client missing, socket/WS error):
            # degrade to the AppleScript path rather than breaking the upload.
            log.info("_bb_browser_upload: CDP transport failed (%s); falling back to AppleScript", exc)
    if not used_cdp:
        # AppleScript fallback: CDP endpoint down, no Bitbucket tab there, or CDP transport failed.
        log.info("_bb_browser_upload: falling back to AppleScript")
        jsf = tempfile.NamedTemporaryFile("w", suffix=".js", delete=False)
        try:
            jsf.write(js)
            jsf.close()
            scpt = (
                'on run\n'
                '  set js to (read (POSIX file "%s"))\n'
                '  tell application "Google Chrome"\n'
                '    repeat with w in windows\n'
                '      repeat with t in tabs of w\n'
                '        if (URL of t) contains "%s" then\n'
                '          return execute t javascript js\n'
                '        end if\n'
                '      end repeat\n'
                '    end repeat\n'
                '  end tell\n'
                '  return "NO_BITBUCKET_TAB"\n'
                'end run\n'
            ) % (jsf.name, _BB_HOST)
            proc = subprocess.run(["/usr/bin/osascript", "-"], input=scpt,
                                  capture_output=True, text=True, timeout=120)
        finally:
            try:
                os.unlink(jsf.name)
            except OSError:
                pass

        result = (proc.stdout or proc.stderr or "").strip()
        if result == "NO_BITBUCKET_TAB":
            raise ValueError(f"No {_BB_HOST} tab open in Chrome; open one and sign in.")
        if "Not authorized to send Apple events" in result or "(-1743)" in result:
            raise ValueError("macOS denied control of Chrome; grant Automation permission for Chrome, then retry.")

    # Shared result-parsing (identical for both paths).
    try:
        outer = _json.loads(result)
    except (ValueError, TypeError):
        raise ValueError(f"Unexpected upload response: {str(result)[:200]}")
    status, body = outer.get("status"), outer.get("body", "")
    if str(status) != "201":
        if "Log into Atlassian" in body or status in (302, 401):
            raise ValueError("Bitbucket browser session is logged out; re-login to Bitbucket in Chrome.")
        raise ValueError(f"Upload failed (status {status}): {body[:200]}")
    try:
        ref = _json.loads(body)["attachments"][0]["links"]["attachment"]["href"]
    except (ValueError, KeyError, IndexError):
        m = re.search(r"attachment:\d+/\d+", body)
        if not m:
            raise ValueError(f"Upload returned 201 but no attachment ref: {body[:200]}")
        ref = m.group(0)
    repo_id, _, attachment_id = ref.partition(":")[2].partition("/")
    image_md = f"![{name}]({ref})"
    link_md = f"[{name}]({ref})"
    return {
        "attachment_id": attachment_id,
        "repo_id": repo_id,
        "ref": ref,
        "filename": name,
        "is_image": is_image,
        "markdown_image": image_md,
        "markdown_link": link_md,
        "markdown": image_md if is_image else link_md,
    }


def _bb_embed_attachments(text: str, attachment_paths: list[str] | None, repo: str = "") -> tuple[str, list[dict]]:
    """Upload each path via the browser and append its markdown to the comment text.

    Images embed inline; other types (video, docs) embed as attachment links.
    Returns (augmented_text, uploaded_list).
    """
    if not attachment_paths:
        return text, []
    uploaded = [_bb_browser_upload(p, repo) for p in attachment_paths]
    block = "\n\n".join(u["markdown"] for u in uploaded)
    augmented = f"{text}\n\n{block}" if text.strip() else block
    return augmented, uploaded


def _compact_uploads(uploaded: list[dict]) -> list[dict]:
    """Trim upload results for returning from a comment tool."""
    return [{"filename": u["filename"], "ref": u["ref"], "attachment_id": u["attachment_id"]} for u in uploaded]


# ---------------------------------------------------------------------------
# MCP Server
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Bounded pagination helpers (shared by the list/search tools)
#
# Each follows the endpoint's native paging to collect up to `want` items, with a
# hard page/item cap so a misbehaving endpoint cannot spin. They return
# (items, is_last, next_token); next_token is None when the result is complete.
# Mechanisms differ by API: Bitbucket DC uses start + isLastPage/nextPageStart;
# Jira user-search uses startAt on a bare array; Confluence v1 content/space use a
# start offset (results + _links.next); Confluence v1 /search and ALL v2 endpoints
# use an opaque cursor in _links.next (their start offset is silently ignored).
# ---------------------------------------------------------------------------

_PAGE_MAX_PAGES = 50
_PAGE_HARD_CAP = 5000


def _paginate_bb(url: str, auth: tuple[str, str], params: dict, want: int, page_size: int = 100) -> tuple[list, bool, int | None]:
    """Bitbucket DC paged collection: values[] with isLastPage / nextPageStart (start offset)."""
    want = max(1, min(want, _PAGE_HARD_CAP))
    items: list = []
    start = int(params.get("start", 0) or 0)
    is_last = True
    next_start: int | None = None
    pages = 0
    while True:
        p = {**params, "limit": min(want - len(items), page_size), "start": start}
        r = _request("GET", url, auth, params=p)
        if not isinstance(r, dict):
            break
        items.extend(r.get("values", []))
        is_last = r.get("isLastPage", True)
        next_start = r.get("nextPageStart")
        pages += 1
        if is_last or next_start is None or len(items) >= want or pages >= _PAGE_MAX_PAGES:
            break
        start = next_start
    return items, is_last, (None if is_last else next_start)


def _paginate_confluence_offset(url: str, auth: tuple[str, str], params: dict, want: int, page_size: int = 50) -> tuple[list, bool, int | None]:
    """Confluence v1 content/space paging: results[] with a start offset; _links.next signals more."""
    want = max(1, min(want, _PAGE_HARD_CAP))
    items: list = []
    start = int(params.get("start", 0) or 0)
    has_more = False
    pages = 0
    while True:
        requested = min(want - len(items), page_size)
        p = {**params, "limit": requested, "start": start}
        r = _request("GET", url, auth, params=p)
        if not isinstance(r, dict):
            break
        page = r.get("results", [])
        items.extend(page)
        # A short page (fewer than requested) means exhausted, even if a phantom _links.next appears.
        short = len(page) < requested
        has_more = (not short) and bool((r.get("_links") or {}).get("next"))
        pages += 1
        start += len(page)
        if not page or not has_more or len(items) >= want or pages >= _PAGE_MAX_PAGES:
            break
    return items, not has_more, (start if has_more else None)


def _paginate_confluence_cursor(url: str, auth: tuple[str, str], params: dict, want: int, page_size: int = 50) -> tuple[list, bool, str | None, int | None]:
    """Confluence cursor paging (v1 /search and all v2 endpoints): results[] with an opaque cursor in
    _links.next. The start offset is IGNORED by these endpoints, so the cursor must be followed.
    Returns (items, is_last, next_cursor, total_size); total_size is None where the endpoint omits it."""
    from urllib.parse import parse_qs, urlsplit

    want = max(1, min(want, _PAGE_HARD_CAP))
    items: list = []
    cursor = params.get("cursor") or None
    next_cursor: str | None = None
    total_size: int | None = None
    has_more = False
    pages = 0
    while True:
        requested = min(want - len(items), page_size)
        p = {k: v for k, v in params.items() if k != "cursor"}
        p["limit"] = requested
        if cursor:
            p["cursor"] = cursor
        r = _request("GET", url, auth, params=p)
        if not isinstance(r, dict):
            break
        page = r.get("results", [])
        items.extend(page)
        if isinstance(r.get("totalSize"), int):
            total_size = r["totalSize"]
        nxt = (r.get("_links") or {}).get("next")
        next_cursor = parse_qs(urlsplit(nxt).query).get("cursor", [None])[0] if nxt else None
        pages += 1
        short = len(page) < requested
        stalled = next_cursor is not None and next_cursor == cursor
        has_more = (not short) and bool(next_cursor) and not stalled
        if short or not has_more or len(items) >= want or pages >= _PAGE_MAX_PAGES:
            break
        cursor = next_cursor
    return items, not has_more, (next_cursor if has_more else None), total_size


def _paginate_jira_offset(url: str, auth: tuple[str, str], params: dict, want: int, page_size: int = 50) -> tuple[list, bool, int | None]:
    """Jira user-search style: a bare JSON array response paged by startAt; done on a short page."""
    want = max(1, min(want, _PAGE_HARD_CAP))
    items: list = []
    start = int(params.get("startAt", 0) or 0)
    short = False
    pages = 0
    while True:
        req = min(want - len(items), page_size)
        p = {**params, "maxResults": req, "startAt": start}
        r = _request("GET", url, auth, params=p)
        rows = r if isinstance(r, list) else []
        items.extend(rows)
        pages += 1
        short = len(rows) < req
        start += len(rows)
        if short or len(items) >= want or pages >= _PAGE_MAX_PAGES:
            break
    return items, short, (None if short else start)


_HTTP_TRANSPORTS = ("http", "streamable-http", "streamable_http")


_ACCESS_TOKEN_CLS: Any = None


def _access_token_cls() -> Any:
    """AccessToken widened with the JWT subject, built once on first use.

    The stock model keeps only ``client_id``, which for a delegated token is the
    application. Auditing needs the ``sub`` claim beside it so a call names the
    person as well as the app they called through.
    """
    global _ACCESS_TOKEN_CLS
    if _ACCESS_TOKEN_CLS is None:
        from mcp.server.auth.provider import AccessToken

        class _AuditedAccessToken(AccessToken):
            subject: str = ""

        _ACCESS_TOKEN_CLS = _AuditedAccessToken
    return _ACCESS_TOKEN_CLS


class _Auth0TokenVerifier:
    """Validate an Auth0-issued RS256 bearer JWT for the HTTP transport.

    Matches the resource-server validation a typical FastAPI service does (PyJWKClient +
    jwt.decode with audience + issuer). Only constructed in HTTP + OAuth mode, so
    the default stdio install never imports ``jwt`` (kept out of the base deps).
    """

    def __init__(self, domain: str, audience: str, issuer: str):
        import jwt  # lazy: only needed when serving an authenticated HTTP endpoint

        self._jwt = jwt
        self._audience = audience
        self._issuer = issuer
        self._jwks = jwt.PyJWKClient(f"https://{domain}/.well-known/jwks.json")

    async def verify_token(self, token: str):
        from mcp.server.auth.provider import AccessToken

        try:
            signing_key = self._jwks.get_signing_key_from_jwt(token)
            claims = self._jwt.decode(
                token,
                signing_key.key,
                algorithms=["RS256"],
                audience=self._audience,
                issuer=self._issuer,
            )
        except Exception as exc:  # invalid signature / aud / iss / expiry -> unauthenticated
            log.info("auth0 token rejected: %s", exc.__class__.__name__)
            return None
        raw_scopes = claims.get("scope", "")
        scopes = raw_scopes.split() if isinstance(raw_scopes, str) else list(raw_scopes or [])
        return _access_token_cls()(
            token=token,
            client_id=claims.get("azp") or claims.get("client_id") or claims.get("sub", ""),
            scopes=scopes,
            expires_at=claims.get("exp"),
            resource=self._audience,
            subject=claims.get("sub", ""),
        )


def _build_mcp() -> FastMCP:
    """Construct the FastMCP server.

    Default (stdio) is unchanged. In an HTTP transport with the three Auth0 env
    vars set, the server runs as an OAuth-protected resource server: it validates
    Auth0 bearer tokens and serves /.well-known/oauth-protected-resource so a
    claude.ai custom connector can discover the authorization server.
    """
    # host/port only matter for the HTTP transports; stdio ignores them.
    # Bind to localhost by default (safe for local runs and the cloudflared/ngrok
    # tunnel POC, which connects from the same machine). Set ATLASSIAN_MCP_HOST=(redacted-ip)
    # when running inside a container / behind an ALB.
    kwargs: dict[str, Any] = {
        "host": os.environ.get("ATLASSIAN_MCP_HOST", "(redacted-ip)"),
        "port": int(os.environ.get("ATLASSIAN_MCP_PORT", "8090")),
    }
    transport = os.environ.get("ATLASSIAN_MCP_TRANSPORT", "stdio").strip().lower()
    domain = os.environ.get("ATLASSIAN_MCP_AUTH0_DOMAIN", "").strip()
    audience = os.environ.get("ATLASSIAN_MCP_AUDIENCE", "").strip()
    public_url = os.environ.get("ATLASSIAN_MCP_PUBLIC_URL", "").strip()
    if transport in _HTTP_TRANSPORTS and domain and audience and public_url:
        from mcp.server.auth.settings import AuthSettings  # lazy

        issuer = f"https://{domain}/"
        kwargs["token_verifier"] = _Auth0TokenVerifier(domain, audience, issuer)
        kwargs["auth"] = AuthSettings(
            issuer_url=issuer,
            resource_server_url=public_url,
            required_scopes=None,
        )
        # Behind a tunnel / reverse proxy / ALB the inbound Host header is the
        # public hostname, which FastMCP's DNS-rebinding guard rejects by default
        # (it only trusts localhost). Every request here is already gated by the
        # OAuth bearer token and arrives over TLS, so disable that host guard.
        from mcp.server.transport_security import TransportSecuritySettings  # lazy

        kwargs["transport_security"] = TransportSecuritySettings(enable_dns_rebinding_protection=False)
        log.info("atlassian MCP: OAuth resource-server mode (issuer=%s aud=%s)", issuer, audience)
    if transport in _HTTP_TRANSPORTS and public_url:
        # Advertise a connector icon in serverInfo (MCP spec 2025-11-25 / ABC-123).
        # src must be an absolute URL the client can fetch, so derive it from the
        # public origin and serve the bytes at /logo.png (see _logo below). Claude
        # Desktop renders this for local servers; claude.ai's custom-connector list
        # does not yet, so this is forward-prep that lights up when that ships.
        from urllib.parse import urlsplit  # lazy
        from mcp.types import Icon  # lazy

        parts = urlsplit(public_url)
        if parts.scheme and parts.netloc:
            kwargs["icons"] = [Icon(src=f"{parts.scheme}://{parts.netloc}/logo.png", mimeType="image/png", sizes=["256x256"])]
    return FastMCP("atlassian", **kwargs)


mcp = _build_mcp()


# Read tools are identified by name (deny-by-default: anything not matching is
# treated as a mutating tool and dropped when read-only mode is on).
_READ_TOOL_HINTS = ("get", "list", "search", "diff", "my_prs")


def _apply_readonly_filter(server: FastMCP) -> int:
    """Remove every mutating tool, keeping only read tools.

    Used for the public POC exposure (ATLASSIAN_MCP_READONLY=1) so the write
    tools are not reachable over the tunnel even though no auth is in front.
    """
    tm = server._tool_manager
    removed = 0
    for name in list(tm._tools.keys()):
        if not any(hint in name for hint in _READ_TOOL_HINTS):
            tm.remove_tool(name)
            removed += 1
    log.info("read-only mode: dropped %d write tools, %d read tools remain", removed, len(tm._tools))
    return removed


@mcp.custom_route("/health", methods=["GET"])
async def _health(_request):
    """Unauthenticated liveness probe for an ALB / k8s health check (no data exposed)."""
    from starlette.responses import JSONResponse

    return JSONResponse({"status": "ok"})


_LOGO_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "logo.png")


@mcp.custom_route("/logo.png", methods=["GET"])
async def _logo(_request):
    """Unauthenticated connector icon, referenced by serverInfo.icons. Served so a
    remote MCP client (a claude.ai custom connector) can fetch the logo over the
    public URL. Custom routes bypass the OAuth gate the same way /health does."""
    from starlette.responses import JSONResponse, Response

    try:
        with open(_LOGO_PATH, "rb") as fh:
            data = fh.read()
    except OSError:
        return JSONResponse({"error": "logo not found"}, status_code=404)
    return Response(content=data, media_type="image/png", headers={"Cache-Control": "public, max-age=86400"})


# Many Bitbucket Server deployments use first.last usernames; the Server API only renders a real,
# notifying @mention when the handle is double-quoted (@"first.last"). A bare
# @first.last stays dead plain text. Auto-quote dotted handles so posted comments
# tag people for real. Already-quoted mentions, email addresses, and @decorators
# (single-token, no dot) are left untouched.
_BB_MENTION_RE = re.compile(r'(?<![\w@"/])@([a-z][a-z0-9_-]*(?:\.[a-z0-9_-]+)+)')


def _quote_bb_mentions(text: str) -> str:
    if not text or "@" not in text:
        return text
    return _BB_MENTION_RE.sub(lambda m: f'@"{m.group(1)}"', text)


# Jira Cloud and Confluence Cloud render a real @mention only from a structured
# node keyed on the user's Atlassian accountId; plain text or @"name" stays dead.
# Resolve a first.last handle to its accountId via Jira user search, cache the
# result (including negative misses), and fail closed: any error/timeout/no-match
# returns None so a failed lookup just leaves the handle as plain text, never
# raising into the calling post. Jira/Confluence Cloud share one accountId
# namespace (same site), so one resolver serves both formatters.
_ACCOUNT_ID_CACHE: dict[str, str | None] = {}


def _resolve_atlassian_account_id(handle: str) -> str | None:
    if handle in _ACCOUNT_ID_CACHE:
        return _ACCOUNT_ID_CACHE[handle]
    account_id: str | None = None
    try:
        if JIRA_URL:
            results: list[dict] = []
            for query in (f"{handle}{user}@{domain}", handle):
                raw = _request(
                    "GET",
                    f"{JIRA_URL}/rest/api/2/user/search",
                    _jira_auth(),
                    params={"query": query},
                )
                if isinstance(raw, list) and raw:
                    results = raw
                    break
            if results:
                # Prefer the user whose email local-part equals the handle, else first.
                chosen = None
                for u in results:
                    email = (u.get("emailAddress") or "")
                    local = email.split("@", 1)[0].lower()
                    if local == handle.lower():
                        chosen = u
                        break
                if chosen is None:
                    chosen = results[0]
                account_id = chosen.get("accountId") or None
    except Exception as exc:  # defensive: never let a lookup break the post
        log.warning("account-id resolve failed for %r: %s", handle, exc)
        account_id = None
    _ACCOUNT_ID_CACHE[handle] = account_id
    return account_id


def _jira_mentions(text: str) -> str:
    """Replace bare @first.last handles with Jira wiki mention tokens.

    Resolves each dotted handle to an accountId and rewrites it as
    [~accountId:<id>]. Unresolved handles are left as plain text. Idempotent:
    existing [~accountId:...] tokens are not matched by _BB_MENTION_RE.
    """
    if not text or "@" not in text:
        return text

    def _sub(m: "re.Match[str]") -> str:
        handle = m.group(1)
        account_id = _resolve_atlassian_account_id(handle)
        if account_id:
            return f"[~accountId:{account_id}]"
        return m.group(0)

    return _BB_MENTION_RE.sub(_sub, text)


def _confluence_mentions(body: str) -> str:
    """Replace bare @first.last handles with Confluence storage-format mention nodes.

    Resolves each dotted handle to an accountId and rewrites it as
    <ac:link><ri:user ri:account-id="<id>"/></ac:link>. Unresolved handles are
    left as plain text. Only valid for storage (XHTML) bodies, not ADF.
    """
    if not body or "@" not in body:
        return body

    def _sub(m: "re.Match[str]") -> str:
        handle = m.group(1)
        account_id = _resolve_atlassian_account_id(handle)
        if account_id:
            return f'<ac:link><ri:user ri:account-id="{account_id}"/></ac:link>'
        return m.group(0)

    return _BB_MENTION_RE.sub(_sub, body)


# ---------------------------------------------------------------------------
# Bitbucket: Pull Requests
# ---------------------------------------------------------------------------

@mcp.tool()
def bb_list_prs(
    state: str = "OPEN",
    limit: int = 25,
    branch: str = "",
    title_filter: str = "",
    repo: str = "",
) -> dict:
    """List pull requests. Auto-paginates. Filter by state (OPEN/MERGED/DECLINED/ALL), branch name, or title substring.

    Args:
        state: PR state filter. OPEN, MERGED, DECLINED, or ALL.
        limit: Max results to return across pages (default 25). Ignored when a branch/title filter is set (the full set is scanned, then filtered).
        branch: Filter to PRs from this source branch (substring match).
        title_filter: Filter to PRs whose title contains this string (case-insensitive).
        repo: Override the default repo slug (optional).
    """
    base = _bb_repo_base(repo)
    browse = _bb_browse_base(repo)
    params: dict[str, Any] = {}
    if state != "ALL":
        params["state"] = state

    if branch or title_filter:
        # Filtering needs the full set: page through everything, then filter client-side.
        prs, is_last, _ = _paginate_bb(f"{base}/pull-requests", _bb_auth(), params, _PAGE_HARD_CAP)
        next_start: int | None = None
        if branch:
            prs = [pr for pr in prs if branch.lower() in pr.get("fromRef", {}).get("displayId", "").lower()]
        if title_filter:
            prs = [pr for pr in prs if title_filter.lower() in pr.get("title", "").lower()]
    else:
        prs, is_last, next_start = _paginate_bb(f"{base}/pull-requests", _bb_auth(), params, limit)

    out: dict[str, Any] = {
        "count": len(prs),
        "isLast": is_last,
        "truncated": not is_last,
        "prs": [
            {
                "id": pr["id"],
                "title": pr["title"],
                "state": pr["state"],
                "author": pr.get("author", {}).get("user", {}).get("slug", ""),
                "source_branch": pr.get("fromRef", {}).get("displayId", ""),
                "target_branch": pr.get("toRef", {}).get("displayId", ""),
                "reviewers": [
                    {
                        "slug": r.get("user", {}).get("slug", ""),
                        "status": r.get("status", ""),
                    }
                    for r in pr.get("reviewers", [])
                ],
                "link": f"{browse}/pull-requests/{pr['id']}",
            }
            for pr in prs
        ],
    }
    if next_start is not None:
        out["nextStart"] = next_start
    return out


@mcp.tool()
def bb_my_prs(
    role: str = "REVIEWER",
    state: str = "OPEN",
    only_unapproved: bool = True,
    limit: int = 50,
) -> dict:
    """List YOUR pull requests across ALL repos in one call (review queue, authored PRs, etc.).

    Backed by the Bitbucket per-user dashboard endpoint, which filters server-side by your role,
    so one call spans every repo instead of paging bb_list_prs per repo. Each PR carries its
    own repo and a fully-qualified link, so a result is never an ambiguous bare id.

    Args:
        role: Your relationship to the PR. REVIEWER (default), AUTHOR, or PARTICIPANT.
        state: PR state filter. OPEN (default), MERGED, DECLINED, or ALL.
        only_unapproved: When role=REVIEWER, return only PRs you have not yet approved
            (your actual review queue). Ignored for other roles. Default True.
        limit: Max PRs to return (default 50). For the reviewer queue, counts rows after the only_unapproved filter.
    """
    role_norm = role.upper()
    if role_norm not in ("REVIEWER", "AUTHOR", "PARTICIPANT"):
        raise ValueError(f"role must be REVIEWER, AUTHOR, or PARTICIPANT; got {role!r}")
    limit = max(1, limit)
    auth = _bb_auth()
    me = auth[0].lower()

    params: dict[str, Any] = {"role": role_norm}
    if state.upper() != "ALL":
        params["state"] = state.upper()
    filtering = role_norm == "REVIEWER" and only_unapproved
    # When filtering client-side, page the full set first so `limit` counts post-filter
    # rows. Otherwise a page full of APPROVED PRs could report count 0 while unapproved
    # ones sit on the next page. Per-user dashboards are small, so this is cheap.
    want = _PAGE_HARD_CAP if filtering else limit
    prs, is_last, next_start = _paginate_bb(
        f"{BB_URL}/rest/api/1.0/dashboard/pull-requests", auth, params, want
    )

    def _my_status(pr: dict) -> str:
        for r in pr.get("reviewers", []):
            if r.get("user", {}).get("slug", "").lower() == me:
                return r.get("status", "")
        return ""

    if filtering:
        kept = [pr for pr in prs if _my_status(pr) != "APPROVED"]
        is_last = is_last and len(kept) <= limit
        next_start = None  # the server cursor is meaningless once we filter the full set
        prs = kept[:limit]

    def _row(pr: dict) -> dict:
        rr = _repo_ref_of(pr)
        return {
            "id": pr["id"],
            "title": pr["title"],
            "state": pr["state"],
            "repo": rr,
            "author": pr.get("author", {}).get("user", {}).get("slug", ""),
            "source_branch": pr.get("fromRef", {}).get("displayId", ""),
            "target_branch": pr.get("toRef", {}).get("displayId", ""),
            "my_status": _my_status(pr),
            "reviewers": [
                {"slug": r.get("user", {}).get("slug", ""), "status": r.get("status", "")}
                for r in pr.get("reviewers", [])
            ],
            "link": f"{_bb_browse_base(rr)}/pull-requests/{pr['id']}" if rr else "",
        }

    out: dict[str, Any] = {
        "count": len(prs),
        "role": role_norm,
        "isLast": is_last,
        "truncated": not is_last,
        "prs": [_row(pr) for pr in prs],
    }
    if next_start is not None:
        out["nextStart"] = next_start
    return out


@mcp.tool()
def bb_get_pr(pr_id: int | str, repo: str = "") -> dict:
    """Get full PR details including reviewers, description, and merge status.

    Args:
        pr_id: PR id, or a PR URL / 'repo#id' to target another repo. A bare id with no repo is resolved across your dashboard.
        repo: Override the default repo slug (optional).
    """
    repo, pr_id = _resolve_pr_ref(pr_id, repo)
    base = _bb_repo_base(repo)
    return _strip_noise(_request("GET", f"{base}/pull-requests/{pr_id}", _bb_auth()))


@mcp.tool()
def bb_get_pr_diff(pr_id: int | str, context_lines: int = 10, repo: str = "") -> str:
    """Get the diff for a pull request.

    Args:
        pr_id: PR id, or a PR URL / 'repo#id' to target another repo. A bare id with no repo is resolved across your dashboard.
        context_lines: Number of context lines around changes (default 10).
        repo: Override the default repo slug (optional).
    """
    repo, pr_id = _resolve_pr_ref(pr_id, repo)
    base = _bb_repo_base(repo)
    return _request(
        "GET",
        f"{base}/pull-requests/{pr_id}/diff",
        _bb_auth(),
        params={"contextLines": context_lines},
        headers={"Accept": "text/plain"},
    )


@mcp.tool()
def bb_create_pr(
    title: str,
    source_branch: str,
    target_branch: str,
    description: str = "",
    reviewers: list[str] | None = None,
    draft: bool = False,
    repo: str = "",
) -> dict:
    """Create a new pull request.

    Args:
        title: PR title.
        source_branch: Source branch name.
        target_branch: Target branch name (e.g., "main" for one repo, "dev" for another). Required.
        description: PR description/body in markdown.
        reviewers: List of Bitbucket usernames to add as reviewers.
        draft: Create as draft PR (default: False).
        repo: Override the default repo slug (optional).
    """
    base = _bb_repo_base(repo)
    project_key = _bb_project_key(repo)
    slug = _bb_repo_slug(repo)
    payload: dict[str, Any] = {
        "title": title,
        "description": _quote_bb_mentions(description),
        "fromRef": {
            "id": f"refs/heads/{source_branch}",
            "repository": {
                "slug": slug,
                "project": {"key": project_key},
            },
        },
        "toRef": {
            "id": f"refs/heads/{target_branch}",
            "repository": {
                "slug": slug,
                "project": {"key": project_key},
            },
        },
    }
    if draft:
        payload["draft"] = True
    if reviewers:
        payload["reviewers"] = [{"user": {"name": r}} for r in reviewers]

    return _request("POST", f"{base}/pull-requests", _bb_auth(), json=payload, headers={"X-Atlassian-Token": "no-check"})


@mcp.tool()
def bb_update_pr(
    pr_id: int | str,
    title: str = "",
    description: str = "",
    target_branch: str = "",
    reviewers: list[str] | None = None,
    draft: bool | None = None,
    repo: str = "",
) -> dict:
    """Update a pull request. Auto-preserves existing reviewers unless explicitly overridden.

    IMPORTANT: This tool GETs the existing PR first and merges your changes on top,
    so you never accidentally wipe reviewers or other fields.

    Args:
        pr_id: PR id, or a PR URL / 'repo#id' to target another repo. A bare id with no repo is resolved across your dashboard.
        title: New title (leave empty to keep current).
        description: New description (leave empty to keep current).
        target_branch: New target branch (leave empty to keep current).
        reviewers: Explicit reviewer list to SET. If omitted, existing reviewers are preserved.
        draft: Set to false to mark ready for review, true to mark as draft. If omitted, preserves current state.
        repo: Override the default repo slug (optional).
    """
    repo, pr_id = _resolve_pr_ref(pr_id, repo)
    base = _bb_repo_base(repo)

    # Always GET existing PR first to preserve fields
    existing = _request("GET", f"{base}/pull-requests/{pr_id}", _bb_auth())

    payload: dict[str, Any] = {
        "version": existing["version"],
        "title": title or existing["title"],
        "description": _quote_bb_mentions(description if description != "" else existing.get("description", "")),
        "toRef": existing["toRef"],
        "reviewers": existing.get("reviewers", []),
    }

    if draft is not None:
        payload["draft"] = draft
    else:
        # Preserve existing draft state
        if "draft" in existing:
            payload["draft"] = existing["draft"]

    if target_branch:
        payload["toRef"] = {
            "id": f"refs/heads/{target_branch}",
            "repository": {
                "slug": _bb_repo_slug(repo),
                "project": {"key": _bb_project_key(repo)},
            },
        }

    if reviewers is not None:
        payload["reviewers"] = [{"user": {"name": r}} for r in reviewers]

    return _request("PUT", f"{base}/pull-requests/{pr_id}", _bb_auth(), json=payload, headers={"X-Atlassian-Token": "no-check"})


@mcp.tool()
def bb_approve_pr(pr_id: int | str, repo: str = "") -> dict:
    """Approve a pull request.

    Args:
        pr_id: PR id, or a PR URL / 'repo#id' to target another repo. A bare id with no repo is resolved across your dashboard.
        repo: Override the default repo slug (optional).
    """
    repo, pr_id = _resolve_pr_ref(pr_id, repo)
    base = _bb_repo_base(repo)
    return _request(
        "POST",
        f"{base}/pull-requests/{pr_id}/approve",
        _bb_auth(),
        headers={"X-Atlassian-Token": "no-check"},
    )


@mcp.tool()
def bb_unapprove_pr(pr_id: int | str, repo: str = "") -> dict:
    """Remove your approval from a pull request.

    Args:
        pr_id: PR id, or a PR URL / 'repo#id' to target another repo. A bare id with no repo is resolved across your dashboard.
        repo: Override the default repo slug (optional).
    """
    repo, pr_id = _resolve_pr_ref(pr_id, repo)
    base = _bb_repo_base(repo)
    return _request(
        "DELETE",
        f"{base}/pull-requests/{pr_id}/approve",
        _bb_auth(),
        headers={"X-Atlassian-Token": "no-check"},
    )


@mcp.tool()
def bb_decline_pr(pr_id: int | str, repo: str = "") -> dict:
    """Decline a pull request.

    Args:
        pr_id: PR id, or a PR URL / 'repo#id' to target another repo. A bare id with no repo is resolved across your dashboard.
        repo: Override the default repo slug (optional).
    """
    repo, pr_id = _resolve_pr_ref(pr_id, repo)
    base = _bb_repo_base(repo)
    existing = _request("GET", f"{base}/pull-requests/{pr_id}", _bb_auth())
    version = existing["version"]
    return _request(
        "POST",
        f"{base}/pull-requests/{pr_id}/decline?version={version}",
        _bb_auth(),
        headers={"X-Atlassian-Token": "no-check"},
    )


@mcp.tool()
def bb_set_reviewer_status(
    pr_id: int | str,
    status: str = "NEEDS_WORK",
    repo: str = "",
) -> dict:
    """Set your reviewer status on a pull request (e.g., NEEDS_WORK).

    Use this to signal that changes are requested. Unlike approve/unapprove,
    this sets the NEEDS_WORK status which shows as a yellow indicator on the PR.

    Args:
        pr_id: PR id, or a PR URL / 'repo#id' to target another repo. A bare id with no repo is resolved across your dashboard.
        status: Reviewer status to set. NEEDS_WORK or UNAPPROVED (default: NEEDS_WORK).
        repo: Override the default repo slug (optional).
    """
    repo, pr_id = _resolve_pr_ref(pr_id, repo)
    base = _bb_repo_base(repo)
    return _request(
        "PUT",
        f"{base}/pull-requests/{pr_id}/participants/{BB_USER}",
        _bb_auth(),
        json={"status": status},
        headers={"X-Atlassian-Token": "no-check"},
    )


# ---------------------------------------------------------------------------
# Bitbucket: Comments
# ---------------------------------------------------------------------------


def _bb_serialize_comment(c: dict) -> dict:
    """Serialize a PR comment and all nested replies, recursively.

    Bitbucket nests each reply under its parent's ``comments`` list, so a
    one-level walk drops replies-to-replies (and any severity/state a deep
    reply carries). Recurse so the full thread is returned.
    """
    return {
        "id": c.get("id"),
        "text": c.get("text", ""),
        "author": c.get("author", {}).get("slug", ""),
        "version": c.get("version", 0),
        "threadResolved": c.get("threadResolved", False),
        "severity": c.get("severity", ""),
        "state": c.get("state", ""),
        "anchor": c.get("anchor"),
        "replies": [_bb_serialize_comment(r) for r in c.get("comments", [])],
    }


@mcp.tool()
def bb_list_pr_comments(pr_id: int | str, limit: int = 100, start: int = 0, repo: str = "") -> dict:
    """List comments on a pull request. Auto-paginates the activity feed to collect up to `limit` comments.

    Args:
        pr_id: PR id, or a PR URL / 'repo#id' to target another repo. A bare id with no repo is resolved across your dashboard.
        limit: Max comments to return across pages (default 100).
        start: Activity-feed offset to resume from (optional; the tool auto-pages).
        repo: Override the default repo slug (optional).
    """
    repo, pr_id = _resolve_pr_ref(pr_id, repo)
    base = _bb_repo_base(repo)
    comments: list = []
    offset = max(0, start)
    is_last = True
    next_start: int | None = None
    pages = 0
    while True:
        result = _request(
            "GET",
            f"{base}/pull-requests/{pr_id}/activities",
            _bb_auth(),
            params={"limit": 100, "start": offset},
        )
        if not isinstance(result, dict):
            break
        hit_limit = False
        for i, activity in enumerate(result.get("values", [])):
            if activity.get("action") == "COMMENTED":
                comment = activity.get("comment", {})
                comments.append(_bb_serialize_comment(comment))
                if len(comments) >= limit:
                    # Resume exactly after this activity so no comment on this page is skipped.
                    next_start = offset + i + 1
                    is_last = False
                    hit_limit = True
                    break
        if hit_limit:
            break
        is_last = result.get("isLastPage", True)
        next_start = result.get("nextPageStart")
        pages += 1
        if is_last or next_start is None or pages >= _PAGE_MAX_PAGES:
            break
        offset = next_start
    truncated = not is_last
    out: dict[str, Any] = {"count": len(comments), "comments": comments, "isLast": is_last, "truncated": truncated}
    if truncated and next_start is not None:
        out["nextStart"] = next_start
    return out


@mcp.tool()
def bb_post_comment(
    pr_id: int | str,
    text: str,
    file_path: str = "",
    line: int = 0,
    line_type: str = "ADDED",
    file_type: str = "TO",
    repo: str = "",
    attachment_paths: list[str] | None = None,
) -> dict:
    """Post a comment on a pull request. Supports both general and inline (file/line) comments.

    For inline comments, provide file_path and line number. The anchor is auto-formatted.
    Pass attachment_paths (local file paths) to upload and embed files via the signed-in
    Chrome tab: images render inline, other types (video, docs) embed as attachment links.

    Args:
        pr_id: PR id, or a PR URL / 'repo#id' to target another repo. A bare id with no repo is resolved across your dashboard.
        text: Comment text (markdown supported).
        file_path: File path for inline comment (omit for general comment).
        line: Line number for inline comment.
        line_type: ADDED, REMOVED, or CONTEXT (default ADDED).
        file_type: TO (new file) or FROM (old file) (default TO).
        repo: Override the default repo slug (optional).
        attachment_paths: Local file paths to upload and embed (optional; needs Chrome open + signed in).
    """
    repo, pr_id = _resolve_pr_ref(pr_id, repo)
    base = _bb_repo_base(repo)
    browse = _bb_browse_base(repo)
    text, uploaded = _bb_embed_attachments(text, attachment_paths, repo)
    text = _quote_bb_mentions(text)
    payload: dict[str, Any] = {"text": text}

    if file_path and line:
        payload["anchor"] = {
            "path": file_path,
            "line": line,
            "lineType": line_type,
            "fileType": file_type,
        }

    result = _request(
        "POST",
        f"{base}/pull-requests/{pr_id}/comments",
        _bb_auth(),
        json=payload,
        headers={"X-Atlassian-Token": "no-check"},
    )

    comment_id = result.get("id", "") if isinstance(result, dict) else ""
    out: dict[str, Any] = {
        "comment_id": comment_id,
        "permalink": f"{browse}/pull-requests/{pr_id}/overview?commentId={comment_id}",
        "raw": result,
    }
    if uploaded:
        out["uploaded_attachments"] = _compact_uploads(uploaded)
    return out


@mcp.tool()
def bb_update_comment(
    pr_id: int | str,
    comment_id: int,
    text: str = "",
    resolve: bool | None = None,
    severity: str = "",
    state: str = "",
    version: int = -1,
    repo: str = "",
    attachment_paths: list[str] | None = None,
) -> dict:
    """Update a comment's text, resolve its thread, set severity, or complete a task.

    Auto-fetches the current version if not provided.
    To resolve a thread, set resolve=True. To unresolve, set resolve=False.
    Pass attachment_paths to upload and append files (via the signed-in Chrome tab).

    Args:
        pr_id: PR id, or a PR URL / 'repo#id' to target another repo. A bare id with no repo is resolved across your dashboard.
        comment_id: The comment ID to update.
        text: New comment text (leave empty to keep current).
        resolve: True to resolve the thread, False to unresolve it. Omit to leave unchanged.
        severity: Set comment severity. "BLOCKER" promotes to a task, "NORMAL" demotes back.
        state: Set task state. "RESOLVED" checks the task checkbox, "OPEN" unchecks it.
        version: Comment version for optimistic locking. Auto-fetched if -1.
        repo: Override the default repo slug (optional).
        attachment_paths: Local file paths to upload and append (optional; needs Chrome open + signed in).
    """
    repo, pr_id = _resolve_pr_ref(pr_id, repo)
    base = _bb_repo_base(repo)
    url = f"{base}/pull-requests/{pr_id}/comments/{comment_id}"

    # Auto-fetch version if not provided
    if version < 0:
        existing = _request("GET", url, _bb_auth())
        version = existing.get("version", 0) if isinstance(existing, dict) else 0
        if not text:
            text = existing.get("text", "") if isinstance(existing, dict) else ""

    text, uploaded = _bb_embed_attachments(text, attachment_paths, repo)
    text = _quote_bb_mentions(text)
    payload: dict[str, Any] = {"version": version, "text": text}
    if resolve is not None:
        payload["threadResolved"] = resolve
    if severity:
        payload["severity"] = severity.upper()
    if state:
        payload["state"] = state.upper()

    result = _request("PUT", url, _bb_auth(), json=payload, headers={"X-Atlassian-Token": "no-check"})
    if uploaded and isinstance(result, dict):
        result["uploaded_attachments"] = _compact_uploads(uploaded)
    return result


@mcp.tool()
def bb_reply_to_comment(
    pr_id: int | str,
    parent_comment_id: int,
    text: str,
    repo: str = "",
    attachment_paths: list[str] | None = None,
) -> dict:
    """Reply to an existing comment thread on a pull request.

    Pass attachment_paths to upload and embed files via the signed-in Chrome tab.

    Args:
        pr_id: PR id, or a PR URL / 'repo#id' to target another repo. A bare id with no repo is resolved across your dashboard.
        parent_comment_id: The ID of the comment to reply to.
        text: Reply text (markdown supported).
        repo: Override the default repo slug (optional).
        attachment_paths: Local file paths to upload and embed (optional; needs Chrome open + signed in).
    """
    repo, pr_id = _resolve_pr_ref(pr_id, repo)
    base = _bb_repo_base(repo)
    text, uploaded = _bb_embed_attachments(text, attachment_paths, repo)
    text = _quote_bb_mentions(text)
    payload = {
        "text": text,
        "parent": {"id": parent_comment_id},
    }
    result = _request(
        "POST",
        f"{base}/pull-requests/{pr_id}/comments",
        _bb_auth(),
        json=payload,
        headers={"X-Atlassian-Token": "no-check"},
    )
    if uploaded and isinstance(result, dict):
        result["uploaded_attachments"] = _compact_uploads(uploaded)
    return result


@mcp.tool()
def bb_delete_comment(
    pr_id: int | str,
    comment_id: int,
    version: int = -1,
    repo: str = "",
) -> dict:
    """Delete a comment from a pull request.

    Auto-fetches the current version if not provided. The Bitbucket API requires
    the comment version for optimistic locking on deletes.

    Args:
        pr_id: PR id, or a PR URL / 'repo#id' to target another repo. A bare id with no repo is resolved across your dashboard.
        comment_id: The comment ID to delete.
        version: Comment version for optimistic locking. Auto-fetched if -1.
        repo: Override the default repo slug (optional).
    """
    repo, pr_id = _resolve_pr_ref(pr_id, repo)
    base = _bb_repo_base(repo)
    url = f"{base}/pull-requests/{pr_id}/comments/{comment_id}"

    if version < 0:
        existing = _request("GET", url, _bb_auth())
        version = existing.get("version", 0) if isinstance(existing, dict) else 0

    return _request("DELETE", url, _bb_auth(), params={"version": version}, headers={"X-Atlassian-Token": "no-check"})


@mcp.tool()
def bb_upload_attachment(
    file_path: str,
    repo: str = "",
) -> dict:
    """Upload a local file as a Bitbucket PR attachment via the signed-in Chrome tab.

    The file is uploaded through the browser's own session (no token, no out-of-band
    cookie reuse), and a native attachment ref is returned. Embed it in a comment body:
      images   -> markdown_image (renders inline)
      video/docs -> markdown_link (attachment link)
    Or pass attachment_paths to bb_post_comment / bb_reply_to_comment / bb_update_comment
    to upload and embed in one call. Requires Chrome open with a Bitbucket tab,
    signed in, and macOS Automation permission for Chrome.

    Args:
        file_path: Absolute path to the local file (image, video, docx, xlsx, pptx, pdf, ...).
        repo: Override the default repo slug (optional).
    """
    try:
        return _bb_browser_upload(file_path, repo)
    except ValueError as exc:
        return {"error": str(exc)}


# ---------------------------------------------------------------------------
# Bitbucket: Branches & Files
# ---------------------------------------------------------------------------

@mcp.tool()
def bb_list_branches(
    filter_text: str = "",
    limit: int = 25,
    repo: str = "",
) -> dict:
    """List branches in a Bitbucket repo. Auto-paginates to `limit` (start offset; hard cap 5000).

    Args:
        filter_text: Filter branches whose name contains this string (optional).
        limit: Max branches to return across pages (default 25).
        repo: Override the default repo slug (optional).
    """
    base = _bb_repo_base(repo)
    params: dict[str, Any] = {}
    if filter_text:
        params["filterText"] = filter_text
    items, is_last, next_start = _paginate_bb(f"{base}/branches", _bb_auth(), params, limit)
    out: dict[str, Any] = {"count": len(items), "branches": items, "isLast": is_last, "truncated": not is_last}
    if next_start is not None:
        out["nextStart"] = next_start
    return out


@mcp.tool()
def bb_get_file_content(
    file_path: str,
    ref: str = "",
    repo: str = "",
) -> str:
    """Read raw file content from a Bitbucket repo without cloning.

    Args:
        file_path: Path to the file in the repo (e.g., "CLAUDE.md", "app/models/user.rb").
        ref: Branch name, tag, or commit hash (optional, defaults to default branch).
        repo: Override the default repo slug (optional).
    """
    base = _bb_repo_base(repo)
    params: dict[str, Any] = {}
    if ref:
        params["at"] = ref
    return _request("GET", f"{base}/raw/{file_path}", _bb_auth(), params=params)


# ---------------------------------------------------------------------------
# JIRA
# ---------------------------------------------------------------------------

@mcp.tool()
def jira_get_issue(issue_key: str) -> dict:
    """Get JIRA issue details by key (e.g., (internal-ticket)).

    Args:
        issue_key: The JIRA issue key (e.g., (internal-ticket)).
    """
    if not JIRA_URL:
        return {"error": "JIRA_URL not configured"}
    return _strip_noise(_request(
        "GET",
        f"{JIRA_URL}/rest/api/2/issue/{issue_key}",
        _jira_auth(),
    ))


@mcp.tool()
def jira_link_issues(from_key: str, to_key: str, link_type: str = "Blocks") -> dict:
    """Create a directional link between two JIRA issues. Reads as: from_key <link_type> to_key.

    Example: jira_link_issues(from_key, to_key) creates "from_key blocks to_key"; pass
    link_type="Relates" for a symmetric "relates to" link.

    Direction (verified against the Jira UI on this instance, which is the REVERSE of the public
    Atlassian REST doc): the "from" issue is sent as the REST inwardIssue and "to" as outwardIssue,
    so the UI renders "from <outward verb> to" ("from blocks to" / "to is blocked by from"). Always
    call through this tool in reading order; never hand-build inwardIssue/outwardIssue, that inverts.

    Args:
        from_key: subject issue. For "Blocks" this is the blocker / prerequisite.
        to_key: object issue. For "Blocks" this is the blocked / dependent issue.
        link_type: link type name as configured in Jira (e.g. "Blocks", "Relates", "Duplicate").
    """
    if not JIRA_URL:
        return {"error": "JIRA_URL not configured"}
    body = {
        "type": {"name": link_type},
        "inwardIssue": {"key": from_key},
        "outwardIssue": {"key": to_key},
    }
    _request("POST", f"{JIRA_URL}/rest/api/3/issueLink", _jira_auth(), json=body)
    return {"status": "ok", "type": link_type, "reads": f"{from_key} -> {to_key}"}


@mcp.tool()
def jira_get_links(issue_key: str) -> dict:
    """List an issue's links in human-readable direction (matches the Jira UI on this instance).

    Use to verify a link's direction or to find a link id for jira_unlink_issues. For each link, a
    counterpart under outwardIssue means this issue performs the type's outward verb on it ("blocks");
    a counterpart under inwardIssue means this issue is on the receiving end ("is blocked by").

    Args:
        issue_key: The JIRA issue key.
    """
    if not JIRA_URL:
        return {"error": "JIRA_URL not configured"}
    issue = _request("GET", f"{JIRA_URL}/rest/api/2/issue/{issue_key}", _jira_auth(), params={"fields": "issuelinks"})
    if not isinstance(issue, dict):
        return {"error": f"unexpected response: {issue!r}"}
    links = []
    for link in issue.get("fields", {}).get("issuelinks", []):
        link_type = link.get("type", {})
        if "outwardIssue" in link:
            other, verb = link["outwardIssue"].get("key"), link_type.get("outward")
        elif "inwardIssue" in link:
            other, verb = link["inwardIssue"].get("key"), link_type.get("inward")
        else:
            # Permission-hidden or malformed entry: keep the row, skip the unreadable direction.
            links.append({"id": link.get("id"), "type": link_type.get("name"), "reads": "(unreadable link)"})
            continue
        links.append({"id": link.get("id"), "type": link_type.get("name"), "reads": f"{issue_key} {verb} {other}"})
    return {"issue": issue_key, "links": links}


@mcp.tool()
def jira_unlink_issues(issue_key: str = "", other_key: str = "", link_id: str = "", link_type: str = "") -> dict:
    """Delete an issue link. Pass link_id directly, or issue_key + other_key to remove the link(s) between them.

    Args:
        issue_key: An issue whose links to inspect (required unless link_id is given).
        other_key: With issue_key, delete the link(s) between issue_key and other_key.
        link_id: Delete this specific link id directly (from jira_get_links). Takes precedence over the pair.
        link_type: Optional filter (e.g. "Blocks") so only links of that type between the pair are deleted;
            default deletes every link between them.
    """
    if not JIRA_URL:
        return {"error": "JIRA_URL not configured"}
    if link_id:
        _request("DELETE", f"{JIRA_URL}/rest/api/3/issueLink/{link_id}", _jira_auth())
        return {"status": "ok", "deleted": [link_id]}
    if not (issue_key and other_key):
        return {"error": "pass link_id, or both issue_key and other_key"}
    issue = _request("GET", f"{JIRA_URL}/rest/api/2/issue/{issue_key}", _jira_auth(), params={"fields": "issuelinks"})
    if not isinstance(issue, dict):
        return {"error": f"unexpected response: {issue!r}"}
    deleted = []
    for link in issue.get("fields", {}).get("issuelinks", []):
        other = (link.get("inwardIssue") or link.get("outwardIssue") or {}).get("key")
        if other != other_key:
            continue
        if link_type and link.get("type", {}).get("name") != link_type:
            continue
        _request("DELETE", f"{JIRA_URL}/rest/api/3/issueLink/{link['id']}", _jira_auth())
        deleted.append(link["id"])
    return {"status": "ok", "deleted": deleted}


@mcp.tool()
def jira_search(
    jql: str,
    max_results: int = 50,
    fields: str = "summary,status,assignee,priority",
    next_page_token: str = "",
) -> dict:
    """Search JIRA issues using JQL. Auto-paginates to return up to max_results issues.

    Jira Cloud's /search/jql endpoint caps a single page (~100 issues) and signals more
    via isLast / nextPageToken; it does NOT return a total. This tool follows nextPageToken
    internally until it has collected max_results issues or Jira reports isLast, so a query
    that sorts (ORDER BY) and overflows the page cap no longer silently truncates and biases
    by the sort key. ALWAYS check the returned `isLast` before trusting an aggregate (count /
    sum): if it is false the result is partial, so raise max_results (or pass the returned
    nextPageToken) to fetch the rest.

    Args:
        jql: JQL query string (e.g., 'project = BP AND status = "In Progress"').
        max_results: Max issues to return across pages (default 50; the tool pages internally
            to reach this number, with a hard safety cap of 5000).
        fields: Comma-separated field names to return.
        next_page_token: Resume from a previous response's nextPageToken (optional; normally
            unneeded because the tool auto-pages).
    """
    if not JIRA_URL:
        return {"error": "JIRA_URL not configured"}

    field_list = [f.strip() for f in fields.split(",") if f.strip()]
    want = max(1, min(max_results, _JIRA_SEARCH_HARD_CAP))
    issues: list[Any] = []
    token: str | None = next_page_token or None
    is_last = True
    pages = 0
    while True:
        body: dict[str, Any] = {
            "jql": jql,
            "maxResults": min(want - len(issues), _JIRA_PAGE_SIZE),
            "fields": field_list,
        }
        if token:
            body["nextPageToken"] = token
        result = _request("POST", f"{JIRA_URL}/rest/api/3/search/jql", _jira_auth(), json=body)
        if not isinstance(result, dict):
            return {"error": f"unexpected response: {result!r}"}
        issues.extend(result.get("issues", []))
        token = result.get("nextPageToken")
        is_last = result.get("isLast", token is None)
        pages += 1
        if is_last or not token or len(issues) >= want or pages >= _JIRA_MAX_PAGES:
            break

    # truncated = we stopped (hit max_results / page cap) while Jira still had more rows.
    truncated = not is_last and bool(token)
    out: dict[str, Any] = {
        "count": len(issues),
        "issues": issues,
        "isLast": is_last,
        "truncated": truncated,
    }
    if truncated:
        out["nextPageToken"] = token
    return _strip_noise(out)


@mcp.tool()
def jira_get_create_meta(project_key: str) -> dict:
    """Get project metadata for creating issues: available issue types and their required fields.

    Args:
        project_key: The JIRA project key (e.g., BP).
    """
    if not JIRA_URL:
        return {"error": "JIRA_URL not configured"}
    return _strip_noise(_request(
        "GET",
        f"{JIRA_URL}/rest/api/2/issue/createmeta",
        _jira_auth(),
        params={
            "projectKeys": project_key,
            "expand": "projects.issuetypes.fields",
        },
    ))


@mcp.tool()
def jira_create_issue(
    project_key: str,
    issue_type: str,
    summary: str,
    description: str = "",
    assignee: str = "",
    priority: str = "",
    labels: list[str] | None = None,
    components: list[str] | None = None,
    parent_key: str = "",
    custom_fields: dict | None = None,
) -> dict:
    """Create a new JIRA issue. Constructs the nested payload format internally.

    Args:
        project_key: Project key (e.g., BP).
        issue_type: Issue type name (e.g., Story, Bug, Task, Sub-task).
        summary: Issue summary/title.
        description: Issue description (JIRA wiki markup).
        assignee: Assignee accountId (e.g., "622616929c3cce00694db74e").
        priority: Priority name (e.g., High, Medium, Low).
        labels: List of label strings.
        components: List of component names.
        parent_key: Parent issue key for sub-tasks (e.g., (internal-ticket)).
        custom_fields: Dict of custom field IDs to values (e.g., {"customfield_10001": "value"}).
    """
    if not JIRA_URL:
        return {"error": "JIRA_URL not configured"}

    fields: dict[str, Any] = {
        "project": {"key": project_key},
        "issuetype": {"name": issue_type},
        "summary": summary,
    }
    if description:
        fields["description"] = _jira_mentions(description)
    if assignee:
        fields["assignee"] = {"accountId": assignee}
    if priority:
        fields["priority"] = {"name": priority}
    if labels:
        fields["labels"] = labels
    if components:
        fields["components"] = [{"name": c} for c in components]
    if parent_key:
        fields["parent"] = {"key": parent_key}
    if custom_fields:
        fields.update(custom_fields)

    return _request(
        "POST",
        f"{JIRA_URL}/rest/api/2/issue",
        _jira_auth(),
        json={"fields": fields},
    )


@mcp.tool()
def jira_update_issue(
    issue_key: str,
    summary: str = "",
    description: str = "",
    assignee: str = "",
    priority: str = "",
    labels: list[str] | None = None,
    components: list[str] | None = None,
    custom_fields: dict | None = None,
) -> dict | str:
    """Update fields on an existing JIRA issue.

    Only provided fields are updated; omitted fields are left unchanged.

    Args:
        issue_key: The JIRA issue key (e.g., (internal-ticket)).
        summary: New summary (leave empty to keep current).
        description: New description (leave empty to keep current).
        assignee: New assignee accountId (leave empty to keep current).
        priority: New priority name (leave empty to keep current).
        labels: New labels list (omit to keep current).
        components: New components list (omit to keep current).
        custom_fields: Dict of custom field IDs to values.
    """
    if not JIRA_URL:
        return {"error": "JIRA_URL not configured"}

    fields: dict[str, Any] = {}
    if summary:
        fields["summary"] = summary
    if description:
        fields["description"] = _jira_mentions(description)
    if assignee:
        fields["assignee"] = {"accountId": assignee}
    if priority:
        fields["priority"] = {"name": priority}
    if labels is not None:
        fields["labels"] = labels
    if components is not None:
        fields["components"] = [{"name": c} for c in components]
    if custom_fields:
        fields.update(custom_fields)

    if not fields:
        return {"error": "No fields to update"}

    return _request(
        "PUT",
        f"{JIRA_URL}/rest/api/2/issue/{issue_key}",
        _jira_auth(),
        json={"fields": fields},
    )


@mcp.tool()
def jira_get_transitions(issue_key: str) -> dict:
    """List available status transitions for an issue.

    Args:
        issue_key: The JIRA issue key (e.g., (internal-ticket)).
    """
    if not JIRA_URL:
        return {"error": "JIRA_URL not configured"}
    result = _request(
        "GET",
        f"{JIRA_URL}/rest/api/2/issue/{issue_key}/transitions",
        _jira_auth(),
    )
    transitions = result.get("transitions", []) if isinstance(result, dict) else []
    return {
        "issue_key": issue_key,
        "transitions": [
            {"id": t["id"], "name": t["name"], "to_status": t.get("to", {}).get("name", "")}
            for t in transitions
        ],
    }


@mcp.tool()
def jira_transition_issue(
    issue_key: str,
    target_status: str,
    comment: str = "",
    resolution: str = "",
    fields: dict | None = None,
) -> dict | str:
    """Transition an issue to a new status by name. Auto-resolves the transition ID.

    Args:
        issue_key: The JIRA issue key (e.g., (internal-ticket)).
        target_status: Target status name (e.g., In Progress, Done). Case-insensitive.
        comment: Optional comment to add with the transition.
        resolution: Resolution name (e.g., Done, Won't Do). Required for some transitions like Closed.
        fields: Additional fields to set during transition (e.g., {"fixVersions": [{"name": "N/A"}], "components": [{"name": "Media Strategy Generation"}], "customfield_10139": {"value": "N/A"}}).
    """
    if not JIRA_URL:
        return {"error": "JIRA_URL not configured"}

    # Fetch available transitions and find matching one
    result = _request(
        "GET",
        f"{JIRA_URL}/rest/api/2/issue/{issue_key}/transitions",
        _jira_auth(),
    )
    transitions = result.get("transitions", []) if isinstance(result, dict) else []

    target_lower = target_status.lower()
    matched = None
    for t in transitions:
        if t["name"].lower() == target_lower or t.get("to", {}).get("name", "").lower() == target_lower:
            matched = t
            break

    if not matched:
        available = [f"{t['name']} -> {t.get('to', {}).get('name', '')}" for t in transitions]
        return {"error": f"No transition to '{target_status}' found. Available: {available}"}

    payload: dict[str, Any] = {"transition": {"id": matched["id"]}}
    if resolution:
        payload.setdefault("fields", {})["resolution"] = {"name": resolution}
    if fields:
        payload.setdefault("fields", {}).update(fields)
    if comment:
        payload["update"] = {
            "comment": [{"add": {"body": _jira_mentions(comment)}}],
        }

    return _request(
        "POST",
        f"{JIRA_URL}/rest/api/2/issue/{issue_key}/transitions",
        _jira_auth(),
        json=payload,
    )


@mcp.tool()
def jira_add_comment(issue_key: str, body: str) -> dict:
    """Add a comment to a JIRA issue.

    Args:
        issue_key: The JIRA issue key (e.g., (internal-ticket)).
        body: Comment text (JIRA wiki markup).
    """
    if not JIRA_URL:
        return {"error": "JIRA_URL not configured"}
    return _request(
        "POST",
        f"{JIRA_URL}/rest/api/2/issue/{issue_key}/comment",
        _jira_auth(),
        json={"body": _jira_mentions(body)},
    )


@mcp.tool()
def jira_delete_comment(issue_key: str, comment_id: str) -> dict | str:
    """Delete a comment from a JIRA issue.

    Args:
        issue_key: The JIRA issue key (e.g., (internal-ticket)).
        comment_id: The comment ID to delete.
    """
    if not JIRA_URL:
        return {"error": "JIRA_URL not configured"}
    return _request(
        "DELETE",
        f"{JIRA_URL}/rest/api/2/issue/{issue_key}/comment/{comment_id}",
        _jira_auth(),
    )


@mcp.tool()
def jira_update_comment(issue_key: str, comment_id: str, body: str) -> dict:
    """Update (edit in-place) an existing comment on a JIRA issue.

    Args:
        issue_key: The JIRA issue key.
        comment_id: The comment ID to edit.
        body: New comment text (JIRA wiki markup). Replaces the existing body in full.
    """
    if not JIRA_URL:
        return {"error": "JIRA_URL not configured"}
    return _request(
        "PUT",
        f"{JIRA_URL}/rest/api/2/issue/{issue_key}/comment/{comment_id}",
        _jira_auth(),
        json={"body": _jira_mentions(body)},
    )


@mcp.tool()
def jira_assign_issue(issue_key: str, assignee: str) -> dict | str:
    """Assign a JIRA issue to a user.

    Args:
        issue_key: The JIRA issue key (e.g., (internal-ticket)).
        assignee: accountId to assign (e.g., "622616929c3cce00694db74e"). Use empty string to unassign.
    """
    if not JIRA_URL:
        return {"error": "JIRA_URL not configured"}
    payload = {"accountId": assignee} if assignee else {"accountId": None}
    return _request(
        "PUT",
        f"{JIRA_URL}/rest/api/2/issue/{issue_key}/assignee",
        _jira_auth(),
        json=payload,
    )


@mcp.tool()
def jira_delete_issue(issue_key: str) -> dict | str:
    """Delete a JIRA issue by key.

    Args:
        issue_key: The JIRA issue key (e.g., (internal-ticket)).
    """
    if not JIRA_URL:
        return {"error": "JIRA_URL not configured"}
    return _request(
        "DELETE",
        f"{JIRA_URL}/rest/api/2/issue/{issue_key}",
        _jira_auth(),
    )


@mcp.tool()
def jira_add_attachment(
    issue_key: str,
    file_path: str,
) -> dict:
    """Attach a local file to a JIRA issue.

    Args:
        issue_key: The JIRA issue key (e.g., (internal-ticket)).
        file_path: Absolute path to the local file to upload.
    """
    if not JIRA_URL:
        return {"error": "JIRA_URL not configured"}
    import os.path
    if not os.path.isfile(file_path):
        return {"error": f"File not found: {file_path}"}
    filename = os.path.basename(file_path)
    with open(file_path, "rb") as f:
        files = {"file": (filename, f)}
        return _request(
            "POST",
            f"{JIRA_URL}/rest/api/2/issue/{issue_key}/attachments",
            _jira_auth(),
            headers={"X-Atlassian-Token": "no-check"},
            files=files,
        )


@mcp.tool()
def jira_delete_attachment(attachment_id: str) -> dict | str:
    """Delete a JIRA attachment by id.

    Args:
        attachment_id: The attachment id (e.g., "240289"), from an issue's attachment object.
    """
    if not JIRA_URL:
        return {"error": "JIRA_URL not configured"}
    return _request(
        "DELETE",
        f"{JIRA_URL}/rest/api/2/attachment/{attachment_id}",
        _jira_auth(),
        headers={"X-Atlassian-Token": "no-check"},
    )


@mcp.tool()
def jira_list_users(
    query: str,
    project_key: str = "",
    max_results: int = 10,
) -> dict:
    """Search for JIRA users by name or email. Returns accountIds for use in assignee fields.
    Auto-paginates to `max_results` (startAt offset; hard cap 5000).

    Args:
        query: Search string (display name or email address).
        project_key: Scope search to users assignable in this project (e.g., BP). Optional.
        max_results: Max results to return across pages (default 10).
    """
    if not JIRA_URL:
        return {"error": "JIRA_URL not configured"}
    if project_key:
        url = f"{JIRA_URL}/rest/api/2/user/assignable/search"
        params: dict[str, Any] = {"query": query, "project": project_key}
    else:
        url = f"{JIRA_URL}/rest/api/2/user/search"
        params = {"query": query}
    users, is_last, next_start = _paginate_jira_offset(url, _jira_auth(), params, max_results)
    out: dict[str, Any] = {
        "count": len(users),
        "users": [
            {
                "accountId": u.get("accountId", ""),
                "displayName": u.get("displayName", ""),
                "emailAddress": u.get("emailAddress", ""),
                "active": u.get("active", True),
            }
            for u in users
        ],
        "isLast": is_last,
        "truncated": not is_last,
    }
    if next_start is not None:
        out["nextStart"] = next_start
    return out


# ---------------------------------------------------------------------------
# Confluence
# ---------------------------------------------------------------------------

@mcp.tool()
def confluence_get_page(
    page_id: str,
    expand: str = "body.storage,version,metadata.labels",
) -> dict:
    """Get a Confluence page by ID. Returns body (storage format), version, and labels by default.

    Args:
        page_id: The Confluence page ID (numeric string, e.g., "1597341723").
        expand: Comma-separated expansions (default: body.storage,version,metadata.labels).
    """
    if not CONFLUENCE_URL:
        return {"error": "CONFLUENCE_URL not configured"}
    return _strip_noise(_request(
        "GET",
        f"{CONFLUENCE_URL}/rest/api/content/{page_id}",
        _confluence_auth(),
        params={"expand": expand},
    ))


@mcp.tool()
def confluence_search(cql: str, limit: int = 25, cursor: str = "") -> dict:
    """Search Confluence pages using CQL (Confluence Query Language). Auto-paginates to `limit`.

    Confluence's /rest/api/search caps a page (~25) and paginates by an opaque cursor carried in
    `_links.next` (the `start` offset is ignored by this endpoint and silently re-serves page 1).
    This tool follows that cursor until it has collected `limit` results or the run is exhausted, so a
    broad CQL no longer stops at the first page or returns duplicates. Check the returned `isLast`
    before trusting a count: if it is false (and `truncated` is true) the result is partial; raise
    `limit`, or pass the returned `nextCursor` back in to continue.

    Examples:
        - type=page AND title~"ClaudeOS"
        - type=page AND space=ENG AND lastModified>now("-7d")
        - type=page AND label="ai"

    Args:
        cql: CQL query string.
        limit: Max results to return across pages (default 25; hard cap 5000).
        cursor: Opaque pagination cursor to resume from (optional; normally unneeded, the tool auto-pages).
    """
    if not CONFLUENCE_URL:
        return {"error": "CONFLUENCE_URL not configured"}
    params: dict[str, Any] = {"cql": cql}
    if cursor:
        params["cursor"] = cursor
    results, is_last, next_cursor, total_size = _paginate_confluence_cursor(
        f"{CONFLUENCE_URL}/rest/api/search", _confluence_auth(), params, limit
    )
    out: dict[str, Any] = {
        "count": len(results),
        "results": results,
        "isLast": is_last,
        "truncated": not is_last,
    }
    if total_size is not None:
        out["totalSize"] = total_size
    if not is_last and next_cursor:
        out["nextCursor"] = next_cursor
    return _strip_noise(out)


@mcp.tool()
def confluence_update_page(
    page_id: str,
    title: str,
    body: str,
    version_number: int = -1,
) -> dict:
    """Update a Confluence page's title and/or body content.

    Auto-fetches the current version and increments it if version_number is not provided.

    Args:
        page_id: The Confluence page ID.
        title: Page title (required by Confluence API even if unchanged).
        body: Page body in Confluence storage format (XHTML).
        version_number: The next version number. Auto-fetched if omitted or -1.
    """
    if not CONFLUENCE_URL:
        return {"error": "CONFLUENCE_URL not configured"}
    if version_number < 0:
        existing = _request(
            "GET",
            f"{CONFLUENCE_URL}/rest/api/content/{page_id}",
            _confluence_auth(),
            params={"expand": "version"},
        )
        current = existing.get("version", {}).get("number", 0) if isinstance(existing, dict) else 0
        version_number = current + 1
    payload = {
        "type": "page",
        "title": title,
        "body": {
            "storage": {
                "value": _confluence_mentions(body),
                "representation": "storage",
            },
        },
        "version": {
            "number": version_number,
        },
    }
    return _request(
        "PUT",
        f"{CONFLUENCE_URL}/rest/api/content/{page_id}",
        _confluence_auth(),
        json=payload,
    )


@mcp.tool()
def confluence_get_page_storage(page_id: str) -> dict:
    """Return a page's raw storage body (XHTML), version, and title, unmodified.

    Unlike confluence_get_page, this does NOT strip any fields, so `body` is the
    exact bytes Confluence stores. Use it to inspect content before a
    confluence_patch_page call (e.g. to find a unique substring to anchor on).
    The body is XHTML storage format, so special characters appear HTML-entity
    encoded rather than as literal characters.

    Args:
        page_id: The Confluence page ID.
    """
    if not CONFLUENCE_URL:
        return {"error": "CONFLUENCE_URL not configured"}
    page = _request(
        "GET",
        f"{CONFLUENCE_URL}/rest/api/content/{page_id}",
        _confluence_auth(),
        params={"expand": "body.storage,version"},
    )
    if not isinstance(page, dict):
        return {"error": f"unexpected response: {page!r}"}
    body = page.get("body", {}).get("storage", {}).get("value", "")
    return {
        "page_id": page_id,
        "title": page.get("title", ""),
        "version": page.get("version", {}).get("number", 0),
        "length": len(body),
        "body": body,
    }


@mcp.tool()
def confluence_patch_page(
    page_id: str,
    find: str,
    replace: str,
    expect_count: int = 1,
) -> dict:
    """Surgically edit a page by replacing an exact substring in its storage body.

    Fetches the current storage, asserts `find` occurs exactly `expect_count`
    times, replaces every occurrence with `replace`, and writes the result back
    with everything else byte-for-byte unchanged (inline comments, macros, and
    layout are preserved). This is the safe alternative to confluence_update_page
    for small edits: it never rewrites the whole body, so it cannot accidentally
    drop content, and it FAILS CLOSED (no write) if the match count is wrong.

    Args:
        page_id: The Confluence page ID.
        find: Exact substring to locate in the storage (XHTML) body. The body is
            XHTML, so special characters are HTML-entity encoded; inspect it with
            confluence_get_page_storage first if unsure. Make it unique enough to
            match exactly `expect_count` times.
        replace: Replacement text, also XHTML storage format (entity-encode any
            special characters).
        expect_count: Number of occurrences `find` must match. The patch is refused
            (no write) when the actual count differs, so set this deliberately
            (default 1). Use a higher value to replace several identical spots at once.
    """
    if not CONFLUENCE_URL:
        return {"error": "CONFLUENCE_URL not configured"}
    if not find:
        return {"error": "find must be non-empty"}
    # Resolve any @first.last handles in the replacement to storage-format mention
    # nodes before writing. find is an existing anchor, so it is left untouched.
    replace = _confluence_mentions(replace)
    if find == replace:
        return {"error": "find and replace are identical; nothing to do"}
    page = _request(
        "GET",
        f"{CONFLUENCE_URL}/rest/api/content/{page_id}",
        _confluence_auth(),
        params={"expand": "body.storage,version"},
    )
    if not isinstance(page, dict):
        return {"error": f"unexpected response fetching page: {page!r}"}
    body = page.get("body", {}).get("storage", {}).get("value", "")
    title = page.get("title", "")
    version = page.get("version", {}).get("number", 0)
    actual = body.count(find)
    if actual != expect_count:
        return {
            "error": "match count mismatch; no changes written",
            "expected": expect_count,
            "actual": actual,
            "hint": "Refine `find`, or set expect_count to the actual count.",
        }
    new_body = body.replace(find, replace)
    payload = {
        "type": "page",
        "title": title,
        "body": {"storage": {"value": new_body, "representation": "storage"}},
        "version": {"number": version + 1},
    }
    result = _request(
        "PUT",
        f"{CONFLUENCE_URL}/rest/api/content/{page_id}",
        _confluence_auth(),
        json=payload,
    )
    new_version = (
        result.get("version", {}).get("number", version + 1)
        if isinstance(result, dict) else version + 1
    )
    return {
        "status": "ok",
        "page_id": page_id,
        "replacements": actual,
        "from_version": version,
        "version": new_version,
        "bytes_before": len(body),
        "bytes_after": len(new_body),
        "link": f"{CONFLUENCE_URL}/pages/viewpage.action?pageId={page_id}",
    }


@mcp.tool()
def confluence_create_page(
    space_key: str,
    title: str,
    body: str,
    parent_id: str = "",
) -> dict:
    """Create a new Confluence page.

    Args:
        space_key: Space key (e.g., "DOCS", "TEAM").
        title: Page title.
        body: Page body in Confluence storage format (XHTML).
        parent_id: Parent page ID to nest under (optional).
    """
    if not CONFLUENCE_URL:
        return {"error": "CONFLUENCE_URL not configured"}
    payload: dict[str, Any] = {
        "type": "page",
        "title": title,
        "space": {"key": space_key},
        "body": {
            "storage": {
                "value": _confluence_mentions(body),
                "representation": "storage",
            },
        },
    }
    if parent_id:
        payload["ancestors"] = [{"id": parent_id}]
    return _request(
        "POST",
        f"{CONFLUENCE_URL}/rest/api/content",
        _confluence_auth(),
        json=payload,
    )


@mcp.tool()
def confluence_delete_page(page_id: str, purge: bool = False) -> dict:
    """Delete a Confluence page.

    By default this TRASHES the page (recoverable from the space trash). Set
    purge=True to also permanently remove it via a second DELETE with
    status=trashed. Uses the v1 content API, matching the other page tools.

    Args:
        page_id: The Confluence page ID.
        purge: When True, permanently delete the page after trashing it
            (irreversible). Default False (trash only, recoverable).
    """
    if not CONFLUENCE_URL:
        return {"error": "CONFLUENCE_URL not configured"}
    if not str(page_id).isdigit():
        return {"error": "page_id must be a numeric Confluence page ID"}
    trashed = _request(
        "DELETE",
        f"{CONFLUENCE_URL}/rest/api/content/{page_id}",
        _confluence_auth(),
    )
    if not purge:
        return {"status": "ok", "page_id": page_id, "state": "trashed", "result": trashed}
    purged = _request(
        "DELETE",
        f"{CONFLUENCE_URL}/rest/api/content/{page_id}",
        _confluence_auth(),
        params={"status": "trashed"},
    )
    return {"status": "ok", "page_id": page_id, "state": "purged", "result": purged}


@mcp.tool()
def confluence_archive_page(page_id: str) -> dict:
    """Archive a Confluence page.

    Archiving hides the page from the space tree and search while keeping it
    recoverable (an owner or admin can restore it). Use this where you lack
    delete permission (many team spaces allow archive but not delete). Confluence
    runs it as an async task. Uses the v1 content archive API.

    Args:
        page_id: The Confluence page ID.
    """
    if not CONFLUENCE_URL:
        return {"error": "CONFLUENCE_URL not configured"}
    if not str(page_id).isdigit():
        return {"error": "page_id must be a numeric Confluence page ID"}
    result = _request(
        "POST",
        f"{CONFLUENCE_URL}/rest/api/content/archive",
        _confluence_auth(),
        json={"pages": [{"id": page_id}]},
    )
    return {"status": "ok", "page_id": page_id, "state": "archiving", "result": result}


@mcp.tool()
def confluence_get_child_pages(
    page_id: str,
    limit: int = 25,
) -> dict:
    """Get child pages of a Confluence page. Auto-paginates to `limit` (start-offset; hard cap 5000).

    Args:
        page_id: The parent page ID.
        limit: Max child pages to return across pages (default 25).
    """
    if not CONFLUENCE_URL:
        return {"error": "CONFLUENCE_URL not configured"}
    items, is_last, next_start = _paginate_confluence_offset(
        f"{CONFLUENCE_URL}/rest/api/content/{page_id}/child/page",
        _confluence_auth(),
        {"expand": "version"},
        limit,
    )
    out: dict[str, Any] = {"count": len(items), "results": items, "isLast": is_last, "truncated": not is_last}
    if next_start is not None:
        out["nextStart"] = next_start
    return _strip_noise(out)


@mcp.tool()
def confluence_get_attachments(
    page_id: str,
    limit: int = 25,
) -> dict:
    """List attachments on a Confluence page. Auto-paginates to `limit` (start-offset; hard cap 5000).

    Args:
        page_id: The page ID.
        limit: Max attachments to return across pages (default 25).
    """
    if not CONFLUENCE_URL:
        return {"error": "CONFLUENCE_URL not configured"}
    items, is_last, next_start = _paginate_confluence_offset(
        f"{CONFLUENCE_URL}/rest/api/content/{page_id}/child/attachment",
        _confluence_auth(),
        {},
        limit,
    )
    out: dict[str, Any] = {"count": len(items), "results": items, "isLast": is_last, "truncated": not is_last}
    if next_start is not None:
        out["nextStart"] = next_start
    return _strip_noise(out)


@mcp.tool()
def confluence_upload_attachment(
    page_id: str,
    file_path: str,
    comment: str = "",
) -> dict:
    """Upload a file as an attachment to a Confluence page.

    Reads a file from local disk and uploads it via multipart/form-data.
    If an attachment with the same filename already exists, updates it.

    Args:
        page_id: The page ID to attach to.
        file_path: Absolute path to the local file to upload.
        comment: Optional comment for the attachment.
    """
    if not CONFLUENCE_URL:
        return {"error": "CONFLUENCE_URL not configured"}
    import os.path
    if not os.path.isfile(file_path):
        return {"error": f"File not found: {file_path}"}
    filename = os.path.basename(file_path)

    # Check if attachment already exists
    base_url = f"{CONFLUENCE_URL}/rest/api/content/{page_id}/child/attachment"
    existing = _request("GET", base_url, _confluence_auth(),
                        params={"filename": filename, "limit": 1})
    attachment_id = None
    if isinstance(existing, dict):
        results = existing.get("results", [])
        if results:
            attachment_id = results[0].get("id", "")

    # Use update endpoint if exists, create endpoint if new
    url = f"{base_url}/{attachment_id}/data" if attachment_id else base_url

    with open(file_path, "rb") as f:
        files = {"file": (filename, f)}
        data = {"comment": comment, "minorEdit": "true"} if comment else None
        return _request(
            "POST", url, _confluence_auth(),
            headers={"X-Atlassian-Token": "nocheck"},
            files=files, data=data,
        )


@mcp.tool()
def confluence_get_page_history(
    page_id: str,
) -> dict:
    """Get the edit history of a Confluence page.

    Args:
        page_id: The page ID.
    """
    if not CONFLUENCE_URL:
        return {"error": "CONFLUENCE_URL not configured"}
    return _strip_noise(_request(
        "GET",
        f"{CONFLUENCE_URL}/rest/api/content/{page_id}/history",
        _confluence_auth(),
    ))


@mcp.tool()
def confluence_add_labels(
    content_id: str,
    labels: list[str],
) -> dict:
    """Add labels to a Confluence page or content.

    Args:
        content_id: The content/page ID.
        labels: List of label names to add.
    """
    if not CONFLUENCE_URL:
        return {"error": "CONFLUENCE_URL not configured"}
    payload = [{"prefix": "global", "name": label} for label in labels]
    return _request(
        "POST",
        f"{CONFLUENCE_URL}/rest/api/content/{content_id}/label",
        _confluence_auth(),
        json=payload,
    )


@mcp.tool()
def confluence_remove_labels(
    content_id: str,
    labels: list[str],
) -> dict:
    """Remove one or more labels from a Confluence page or content.

    Args:
        content_id: The content/page ID.
        labels: List of label names to remove.
    """
    if not CONFLUENCE_URL:
        return {"error": "CONFLUENCE_URL not configured"}
    results: list[dict] = []
    for label in labels:
        try:
            resp = _request(
                "DELETE",
                f"{CONFLUENCE_URL}/rest/api/content/{content_id}/label",
                _confluence_auth(),
                params={"name": label},
            )
            results.append({"label": label, "result": resp})
        except Exception as exc:
            results.append({"label": label, "error": str(exc)})
    return {"removed": results}


@mcp.tool()
def confluence_get_spaces(
    limit: int = 25,
    space_type: str = "",
    space_keys: list[str] | None = None,
    label: str = "",
    start: int = 0,
) -> dict:
    """List available Confluence spaces. Auto-paginates to `limit` (start-offset; hard cap 5000).

    The endpoint returns spaces alphabetically by name with no built-in text search, so for any
    directory of nontrivial size (e.g. instances with one personal space per user) callers should
    narrow the result with the optional filters below.

    Args:
        limit: Max spaces to return across pages (default 25).
        space_type: Filter by type. "personal" or "global". Empty = both.
        space_keys: Exact-match filter on space keys (repeatable). E.g. ["DOCS", "TEAM"].
        label: Comma-separated label filter passed to the Confluence API.
        start: Pagination offset to resume from (default 0; normally unneeded, the tool auto-pages).
    """
    if not CONFLUENCE_URL:
        return {"error": "CONFLUENCE_URL not configured"}
    params: dict[str, Any] = {"start": start}
    if space_type:
        if space_type not in ("personal", "global"):
            return {"error": "space_type must be 'personal', 'global', or empty"}
        params["type"] = space_type
    if space_keys:
        params["spaceKey"] = space_keys
    if label:
        params["label"] = label
    items, is_last, next_start = _paginate_confluence_offset(
        f"{CONFLUENCE_URL}/rest/api/space", _confluence_auth(), params, limit
    )
    out: dict[str, Any] = {"count": len(items), "results": items, "isLast": is_last, "truncated": not is_last}
    if next_start is not None:
        out["nextStart"] = next_start
    return _strip_noise(out)


@mcp.tool()
def confluence_search_spaces(
    query: str,
    limit: int = 25,
    cursor: str = "",
) -> dict:
    """Fuzzy-match search for Confluence spaces by title using CQL. Auto-paginates to `limit`.

    Use this when you only know part of a space's display name (e.g. "data" or "platform") and need
    to find matching spaces. For exact-key lookup, use confluence_get_spaces with space_keys=[...].

    The underlying CQL is: type = "space" AND space.title ~ "<query>". This hits /rest/api/search,
    which paginates by an opaque cursor (its start offset is ignored), so the tool follows the cursor
    and returns isLast/truncated.

    Args:
        query: The text to fuzzy-match against space titles.
        limit: Max results to return across pages (default 25; hard cap 5000).
        cursor: Opaque cursor to resume from (optional; normally unneeded, the tool auto-pages).
    """
    if not CONFLUENCE_URL:
        return {"error": "CONFLUENCE_URL not configured"}
    if not query:
        return {"error": "query is required"}
    safe = query.replace('\\', '\\\\').replace('"', '\\"')
    cql = f'type = "space" AND space.title ~ "{safe}"'
    params: dict[str, Any] = {"cql": cql}
    if cursor:
        params["cursor"] = cursor
    items, is_last, next_cursor, _ = _paginate_confluence_cursor(
        f"{CONFLUENCE_URL}/rest/api/search", _confluence_auth(), params, limit
    )
    out: dict[str, Any] = {"count": len(items), "results": items, "isLast": is_last, "truncated": not is_last}
    if next_cursor:
        out["nextCursor"] = next_cursor
    return _strip_noise(out)


# ---------------------------------------------------------------------------
# Confluence: Comments (v2 API)
# ---------------------------------------------------------------------------

@mcp.tool()
def confluence_create_inline_comment(
    page_id: str,
    body: str,
    text_selection: str,
    text_selection_match_count: int = 1,
    text_selection_match_index: int = 0,
    body_format: str = "storage",
    parent_comment_id: str = "",
) -> dict:
    """Create an inline comment anchored to a text substring on a page.

    Args:
        page_id: The page ID (numeric string).
        body: Comment body in storage format (XHTML) or ADF JSON string.
            For @mentions in storage format, use:
            <ac:link><ri:user ri:account-id="ACCOUNT_ID" /></ac:link>.
        text_selection: The exact substring on the page to anchor to.
        text_selection_match_count: Total occurrences of text_selection on page.
        text_selection_match_index: Which occurrence to anchor to (0-based).
        body_format: "storage" (default, XHTML) or "atlas_doc_format" (ADF JSON).
        parent_comment_id: If set, this comment is a reply to that comment.
    """
    if not CONFLUENCE_URL:
        return {"error": "CONFLUENCE_URL not configured"}
    # Resolve @first.last handles to mention nodes only for storage (XHTML) bodies.
    # ADF (atlas_doc_format) mentions are a different JSON node and are not handled here.
    if body_format == "storage":
        body = _confluence_mentions(body)
    payload: dict[str, Any] = {
        "body": {"representation": body_format, "value": body},
        "inlineCommentProperties": {
            "textSelection": text_selection,
            "textSelectionMatchCount": text_selection_match_count,
            "textSelectionMatchIndex": text_selection_match_index,
        },
    }
    if parent_comment_id:
        payload["parentCommentId"] = parent_comment_id
    else:
        payload["pageId"] = page_id
    return _request(
        "POST",
        f"{CONFLUENCE_URL}/api/v2/inline-comments",
        _confluence_auth(),
        json=payload,
    )


@mcp.tool()
def confluence_create_footer_comment(
    page_id: str = "",
    body: str = "",
    body_format: str = "storage",
    parent_comment_id: str = "",
) -> dict:
    """Create a footer (general/page) comment, or a threaded reply.

    Exactly one of page_id or parent_comment_id must be provided.

    Args:
        page_id: The page ID. Set this for a fresh footer comment on a page.
        body: Comment body in storage format (XHTML) or ADF JSON string.
            For @mentions in storage format, use:
            <ac:link><ri:user ri:account-id="ACCOUNT_ID" /></ac:link>.
        body_format: "storage" (default, XHTML) or "atlas_doc_format" (ADF JSON).
        parent_comment_id: If set, this is a threaded reply. Mutually exclusive
            with page_id.
    """
    if not CONFLUENCE_URL:
        return {"error": "CONFLUENCE_URL not configured"}
    if bool(page_id) == bool(parent_comment_id):
        return {"error": "Provide exactly one of page_id or parent_comment_id"}
    if not body:
        return {"error": "body is required"}
    # Resolve @first.last handles to mention nodes only for storage (XHTML) bodies.
    # ADF (atlas_doc_format) mentions are a different JSON node and are not handled here.
    if body_format == "storage":
        body = _confluence_mentions(body)
    payload: dict[str, Any] = {
        "body": {"representation": body_format, "value": body},
    }
    if parent_comment_id:
        payload["parentCommentId"] = parent_comment_id
    else:
        payload["pageId"] = page_id
    return _request(
        "POST",
        f"{CONFLUENCE_URL}/api/v2/footer-comments",
        _confluence_auth(),
        json=payload,
    )


@mcp.tool()
def confluence_delete_comment(
    comment_id: str,
    comment_type: str = "footer",
) -> dict:
    """Delete a Confluence comment.

    Args:
        comment_id: The comment ID to delete.
        comment_type: "footer" (default) or "inline".
    """
    if not CONFLUENCE_URL:
        return {"error": "CONFLUENCE_URL not configured"}
    if comment_type not in ("footer", "inline"):
        return {"error": "comment_type must be 'footer' or 'inline'"}
    return _request(
        "DELETE",
        f"{CONFLUENCE_URL}/api/v2/{comment_type}-comments/{comment_id}",
        _confluence_auth(),
    )


@mcp.tool()
def confluence_get_inline_comments(
    page_id: str,
    limit: int = 50,
) -> dict:
    """List inline comments on a page (id, anchor text, resolution status). Auto-paginates to `limit`.

    Args:
        page_id: The page ID.
        limit: Max comments to return across pages (default 50).
    """
    if not CONFLUENCE_URL:
        return {"error": "CONFLUENCE_URL not configured"}
    items, is_last, next_cursor, _ = _paginate_confluence_cursor(
        f"{CONFLUENCE_URL}/api/v2/pages/{page_id}/inline-comments", _confluence_auth(), {}, limit
    )
    out: dict[str, Any] = {"count": len(items), "results": items, "isLast": is_last, "truncated": not is_last}
    if next_cursor:
        out["nextCursor"] = next_cursor
    return _strip_noise(out)


@mcp.tool()
def confluence_resolve_inline_comment(
    comment_id: str,
    resolved: bool = True,
) -> dict:
    """Resolve or unresolve an inline comment thread.

    Use after the page rewrite has addressed the reviewer's concern, or when
    reopening a previously closed thread.

    The Confluence Cloud v2 API quirk: the PUT body uses the boolean field
    ``resolved`` (not ``resolutionStatus``). Setting ``resolutionStatus``
    in the body is silently ignored.

    Args:
        comment_id: The inline comment ID to resolve.
        resolved: True to resolve (default), False to reopen.
    """
    if not CONFLUENCE_URL:
        return {"error": "CONFLUENCE_URL not configured"}
    return _request(
        "PUT",
        f"{CONFLUENCE_URL}/api/v2/inline-comments/{comment_id}",
        _confluence_auth(),
        json={"resolved": bool(resolved)},
    )


@mcp.tool()
def confluence_get_footer_comments(
    page_id: str,
    limit: int = 50,
) -> dict:
    """List footer (general/page) comments on a page. Auto-paginates to `limit` (cursor; hard cap 5000).

    Args:
        page_id: The page ID.
        limit: Max comments to return across pages (default 50).
    """
    if not CONFLUENCE_URL:
        return {"error": "CONFLUENCE_URL not configured"}
    items, is_last, next_cursor, _ = _paginate_confluence_cursor(
        f"{CONFLUENCE_URL}/api/v2/pages/{page_id}/footer-comments", _confluence_auth(), {}, limit
    )
    out: dict[str, Any] = {"count": len(items), "results": items, "isLast": is_last, "truncated": not is_last}
    if next_cursor:
        out["nextCursor"] = next_cursor
    return _strip_noise(out)


# ---------------------------------------------------------------------------
# Audit log
# ---------------------------------------------------------------------------


def _audit_identity() -> tuple[str, str]:
    """(subject, client_id) of the caller. Both empty under stdio, which has no bearer."""
    try:
        from mcp.server.auth.middleware.auth_context import get_access_token

        token = get_access_token()
    except Exception:
        return "", ""
    if token is None:
        return "", ""
    return getattr(token, "subject", "") or "", getattr(token, "client_id", "") or ""


def _audit_client(context: Any) -> tuple[str, str]:
    """(name, version) the MCP client sent at initialize, which is what tells the vendors apart."""
    try:
        info = context.session.client_params.clientInfo
    except Exception:
        return "", ""
    return getattr(info, "name", "") or "", getattr(info, "version", "") or ""


def _install_audit_log(server: FastMCP) -> None:
    """Emit one JSON line per tool call: when, who, through which client, what, and how it went.

    Wraps the tool manager rather than ``server.call_tool``, because FastMCP binds that
    handler during construction; replacing the attribute afterwards is never reached.

    Arguments are deliberately not recorded. Tool inputs carry ticket bodies, page
    contents and search terms, so logging them would turn an audit trail into a second
    copy of the data it is meant to describe.
    """
    manager = server._tool_manager
    inner = manager.call_tool

    async def _audited(name: str, arguments: Any, *args: Any, **kwargs: Any) -> Any:
        started = time.monotonic()
        outcome = "ok"
        try:
            return await inner(name, arguments, *args, **kwargs)
        except Exception as exc:
            outcome = f"error:{exc.__class__.__name__}"
            raise
        finally:
            subject, client_id = _audit_identity()
            client_name, client_version = _audit_client(kwargs.get("context"))
            log.info(
                "AUDIT %s",
                json.dumps(
                    {
                        "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
                        "event": "tool_call",
                        "tool": name,
                        "subject": subject,
                        "client_id": client_id,
                        "mcp_client": client_name,
                        "mcp_client_version": client_version,
                        "outcome": outcome,
                        "duration_ms": round((time.monotonic() - started) * 1000, 1),
                    },
                    separators=(",", ":"),
                ),
            )

    manager.call_tool = _audited  # type: ignore[method-assign]


def _timestamp_access_logs() -> None:
    """Put the same ISO 8601 stamp on uvicorn access lines, which ship without one."""
    try:
        from uvicorn.config import LOGGING_CONFIG
    except Exception:
        return
    for formatter in LOGGING_CONFIG.get("formatters", {}).values():
        fmt = formatter.get("fmt", "")
        if fmt and "%(asctime)s" not in fmt:
            formatter["fmt"] = "%(asctime)s " + fmt
            formatter["datefmt"] = _LOG_DATEFMT


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    # Transport selection. Default "stdio" keeps the local Claude Code / Claude
    # Desktop integration unchanged. Set ATLASSIAN_MCP_TRANSPORT=streamable-http to
    # serve a remote MCP endpoint (the tunnel POC, then the hosted claude.ai custom
    # connector). The endpoint is served at /mcp on ATLASSIAN_MCP_HOST:ATLASSIAN_MCP_PORT
    # (default (redacted-ip):8090).
    transport = os.environ.get("ATLASSIAN_MCP_TRANSPORT", "stdio").strip().lower()
    _install_audit_log(mcp)
    if transport in _HTTP_TRANSPORTS:
        if os.environ.get("ATLASSIAN_MCP_READONLY", "").strip().lower() in ("1", "true", "yes", "on"):
            _apply_readonly_filter(mcp)
        _timestamp_access_logs()
        mcp.run(transport="streamable-http")
    else:
        mcp.run()
