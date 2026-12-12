#!/usr/bin/env bash
# Usage: source tools/env_from_mcp.sh   -> exports SPACERACE_API_URL/TOKEN from the gitignored spacerace-docs/.mcp.json
# (the token is never printed)
_f="$(dirname "${BASH_SOURCE[0]:-$0}")/../spacerace-docs/.mcp.json"
export SPACERACE_API_TOKEN="$(python3 -I -c "import json,re,sys;s=open(sys.argv[1]).read();m=re.search(r'sr-[A-Za-z0-9_\-\.]+',s);print(m.group(0) if m else '')" "$_f")"
export SPACERACE_API_URL="${SPACERACE_API_URL:-https://space-race.durableintel.com}"
echo "SPACERACE_API_URL=$SPACERACE_API_URL token_loaded=$([ -n "$SPACERACE_API_TOKEN" ] && echo yes || echo no)"
