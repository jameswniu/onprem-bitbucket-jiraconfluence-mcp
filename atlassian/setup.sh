#!/usr/bin/env bash
# Installer for the Atlassian MCP server (Bitbucket + JIRA + Confluence).
#
# Install / Update, from a checkout of this repo:
#   bash atlassian/setup.sh
#
# Optional flags:
#   --verify   Skip install. Run the verifier against the current install.
#   --repair   Rebuild ~/.claude/mcp-servers from scratch (creds preserved if config intact).
#
# The server is installed from the copy next to this script, so this works from any
# checkout: a clone, a fork on any host, or an extracted tarball. Nothing is fetched
# over the network, so no host is hardcoded here.

set -euo pipefail

SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
MCP_DIR="$HOME/.claude/mcp-servers"
VENV_DIR="$MCP_DIR/.venv"
CLAUDE_JSON="$HOME/.claude.json"

MODE="install"
for arg in "$@"; do
    case "$arg" in
        --verify) MODE="verify" ;;
        --repair) MODE="repair" ;;
        *) echo "Unknown flag: $arg" >&2; exit 2 ;;
    esac
done

# === Verifier (runs at the end of install/update and as standalone --verify) ===
verify_install() {
    local fail=0

    if [ ! -f "$MCP_DIR/atlassian.py" ]; then
        echo "FAIL: $MCP_DIR/atlassian.py missing"
        fail=1
    fi
    if [ ! -x "$VENV_DIR/bin/python3" ]; then
        echo "FAIL: $VENV_DIR/bin/python3 missing or not executable"
        fail=1
    elif ! "$VENV_DIR/bin/python3" -c "import mcp, requests, websocket" >/dev/null 2>&1; then
        echo "FAIL: venv cannot import mcp/requests"
        "$VENV_DIR/bin/python3" -c "import mcp, requests, websocket" || true
        fail=1
    fi
    if [ ! -f "$CLAUDE_JSON" ]; then
        echo "FAIL: $CLAUDE_JSON missing"
        fail=1
    elif ! python3 - "$CLAUDE_JSON" "$VENV_DIR/bin/python3" <<'PYEOF' >/tmp/atlassian_verify.$$ 2>&1
import json, sys
path, expected_cmd = sys.argv[1], sys.argv[2]
try:
    cfg = json.load(open(path))
except Exception as e:
    print(f"FAIL: cannot parse {path}: {e}")
    sys.exit(1)
servers = cfg.get("mcpServers", {})
if "atlassian" not in servers:
    print(f"FAIL: 'atlassian' missing from mcpServers in {path}")
    sys.exit(1)
actual_cmd = servers["atlassian"].get("command", "")
if actual_cmd != expected_cmd:
    print(f"FAIL: mcpServers.atlassian.command is {actual_cmd!r}, expected {expected_cmd!r}")
    sys.exit(1)
PYEOF
    then
        cat /tmp/atlassian_verify.$$
        fail=1
    fi
    rm -f /tmp/atlassian_verify.$$

    if [ "$fail" -eq 0 ]; then
        echo "Verified: atlassian.py present, venv imports clean, ~/.claude.json wired."
        return 0
    fi
    echo ""
    echo "Repair with the one-liner plus the repair flag (see README)."
    return 1
}

if [ "$MODE" = "verify" ]; then
    echo "=== Atlassian MCP Server Verify ==="
    verify_install
    exit $?
fi

if [ "$MODE" = "repair" ]; then
    echo "=== Atlassian MCP Server Repair ==="
    if [ -d "$MCP_DIR" ]; then
        echo "Removing $MCP_DIR ..."
        rm -rf "$MCP_DIR"
    fi
    # Fall through to the install path. If ~/.claude.json still has the atlassian
    # entry, IS_UPDATE flips true below and we skip credential prompts.
fi

# === Bitbucket Server connection ===
if [ -z "${BITBUCKET_URL:-}" ]; then
    echo "Your Bitbucket Server / Data Center base URL, no trailing slash."
    read -rp "Bitbucket URL (e.g. https://bitbucket.example.com): " BITBUCKET_URL < /dev/tty
fi
BITBUCKET_URL="${BITBUCKET_URL%/}"
if [ -z "${BITBUCKET_PROJECT:-}" ]; then
    read -rp "Default Bitbucket project key (e.g. PROJ): " BITBUCKET_PROJECT < /dev/tty
fi
if [ -z "${BB_USER:-}" ] || [ -z "${BB_TOKEN:-}" ]; then
    echo "Create an HTTP access token at $BITBUCKET_URL (HTTP access tokens)."
    echo "Permissions needed: PROJECT READ + REPOSITORY WRITE"
    read -rp "Bitbucket username (e.g. first.last): " BB_USER < /dev/tty
    read -rsp "Bitbucket HTTP access token: " BB_TOKEN < /dev/tty
    echo ""
fi

# === Detect update vs fresh install ===
IS_UPDATE=false
if [ -f "$CLAUDE_JSON" ] && python3 -c "
import json, sys
with open(sys.argv[1]) as f:
    cfg = json.load(f)
sys.exit(0 if 'atlassian' in cfg.get('mcpServers', {}) else 1)
" "$CLAUDE_JSON" 2>/dev/null; then
    IS_UPDATE=true
fi

echo "=== Atlassian MCP Server $([ "$IS_UPDATE" = true ] && echo "Update" || echo "Setup") ==="
echo ""

# 1. Ensure target directory exists
mkdir -p "$MCP_DIR"

# 2. Install atlassian.py from the copy beside this script
echo "Installing atlassian.py ..."
if [ ! -f "$SRC_DIR/atlassian.py" ]; then
    echo "ERROR: atlassian.py not found next to setup.sh (looked in $SRC_DIR)."
    echo "Hint: run this from a checkout of the repo, not a lone copy of setup.sh."
    exit 1
fi
cp "$SRC_DIR/atlassian.py" "$MCP_DIR/atlassian.py"

if [ ! -s "$MCP_DIR/atlassian.py" ]; then
    echo "ERROR: Installed atlassian.py is empty"
    rm -f "$MCP_DIR/atlassian.py"
    exit 1
fi

# Full file HTML scan (Bitbucket error pages can have a leading XML decl that fools head -1)
if grep -qiE '<!doctype html|<html|<title>.*log ?in' "$MCP_DIR/atlassian.py"; then
    echo "ERROR: Downloaded file is HTML (likely a login page), not Python."
    echo "Check your Bitbucket credentials and try again."
    rm -f "$MCP_DIR/atlassian.py"
    exit 1
fi

echo "  -> $MCP_DIR/atlassian.py"

# 3. Create venv and install deps
if [ ! -d "$VENV_DIR" ]; then
    echo "Creating Python venv at $VENV_DIR ..."
    if ! python3 -m venv "$VENV_DIR" 2>&1; then
        echo "ERROR: Failed to create Python venv."
        echo "Hint: install Python's venv module."
        echo "  macOS:         brew install python"
        echo "  Debian/Ubuntu: sudo apt install python3-venv"
        exit 1
    fi
fi
if [ ! -x "$VENV_DIR/bin/python3" ]; then
    echo "ERROR: venv created but $VENV_DIR/bin/python3 is not executable."
    echo "Try removing $VENV_DIR and re-running with the repair flag."
    exit 1
fi

echo "Installing dependencies (mcp, requests, websocket-client) ..."
"$VENV_DIR/bin/pip" install --upgrade "mcp>=1.0" requests websocket-client

# === Update path: skip credential prompts and config rewrite, just verify ===
if [ "$IS_UPDATE" = true ]; then
    echo ""
    echo "Verifying update ..."
    verify_install
    rc=$?
    if [ "$rc" -eq 0 ]; then
        echo ""
        echo "=== Update Complete ==="
        echo "  atlassian.py updated and deps upgraded."
        echo "  Restart Claude Code to pick up changes."
    fi
    exit "$rc"
fi

# 4. Collect Atlassian Cloud credentials (fresh install only)
echo ""
echo "=== Atlassian Cloud ==="
if [ -z "${ATLASSIAN_URL:-}" ]; then
    echo "Your Atlassian Cloud site URL, no trailing slash."
    read -rp "Atlassian Cloud URL (e.g. https://yourcompany.atlassian.net): " ATLASSIAN_URL < /dev/tty
fi
ATLASSIAN_URL="${ATLASSIAN_URL%/}"
echo "Used for JIRA and Confluence. Token inherits your account permissions."
echo "Create one at: https://id.atlassian.com/manage-profile/security/api-tokens"
read -rp "Atlassian email (e.g. {user}@{domain}): " ATLASSIAN_EMAIL < /dev/tty
read -rsp "Atlassian API token: " ATLASSIAN_TOKEN < /dev/tty
echo ""

# 5. Inject MCP config into ~/.claude.json
echo ""
echo "Updating $CLAUDE_JSON ..."

if [ ! -f "$CLAUDE_JSON" ]; then
    echo '{}' > "$CLAUDE_JSON"
fi

python3 - "$CLAUDE_JSON" "$BB_USER" "$BB_TOKEN" "$ATLASSIAN_EMAIL" "$ATLASSIAN_TOKEN" "$MCP_DIR" "$VENV_DIR" "$BITBUCKET_URL" "$BITBUCKET_PROJECT" "$ATLASSIAN_URL" <<'PYEOF'
import json, sys, traceback

try:
    claude_json_path = sys.argv[1]
    bb_user = sys.argv[2]
    bb_token = sys.argv[3]
    atlassian_email = sys.argv[4]
    atlassian_token = sys.argv[5]
    mcp_dir = sys.argv[6]
    venv_dir = sys.argv[7]
    bitbucket_url = sys.argv[8]
    bitbucket_project = sys.argv[9]
    atlassian_url = sys.argv[10]

    with open(claude_json_path, "r") as f:
        config = json.load(f)

    config.setdefault("mcpServers", {})
    config["mcpServers"]["atlassian"] = {
        "type": "stdio",
        "command": f"{venv_dir}/bin/python3",
        "args": [f"{mcp_dir}/atlassian.py"],
        "env": {
            "BITBUCKET_URL": bitbucket_url,
            "BITBUCKET_PROJECT": bitbucket_project,
            "BITBUCKET_USERNAME": bb_user,
            "BITBUCKET_TOKEN": bb_token,
            "JIRA_URL": atlassian_url,
            "CONFLUENCE_URL": atlassian_url,
            "CONFLUENCE_EMAIL": atlassian_email,
            "CONFLUENCE_TOKEN": atlassian_token,
        },
    }

    with open(claude_json_path, "w") as f:
        json.dump(config, f, indent=2)
        f.write("\n")

    print("Done.")
except Exception:
    traceback.print_exc()
    sys.exit(1)
PYEOF

# 6. Final verification
echo ""
echo "Verifying install ..."
verify_install || exit 1

echo ""
echo "=== Setup Complete ==="
echo ""
echo "Configured MCP server 'atlassian' with:"
echo "  Bitbucket:   $BITBUCKET_URL (user: $BB_USER)"
echo "  JIRA:        $ATLASSIAN_URL (email: $ATLASSIAN_EMAIL)"
echo "  Confluence:  $ATLASSIAN_URL"
echo ""
echo "Restart Claude Code to pick up the new config."
