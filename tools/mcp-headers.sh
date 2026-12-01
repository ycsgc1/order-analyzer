#!/bin/sh
# Claude Code `headersHelper` for the Order Analyzer connector: prints the Authorization header.
# The key lives in AI-Sandbox/_secrets/llc-books/tokens.env as ORDER_ANALYZER_MCP_KEY=oa_…
# (made on the app's Claude page). Nothing secret is stored in this repo or in .mcp.json.
f="$HOME/AI-Sandbox/_secrets/llc-books/tokens.env"
key=$(sed -n 's/^ORDER_ANALYZER_MCP_KEY=//p' "$f" 2>/dev/null | tail -n 1 | tr -d "\"' \r")
if [ -z "$key" ]; then
  echo "order-analyzer: ORDER_ANALYZER_MCP_KEY is missing from $f" >&2
  exit 1
fi
printf '{"Authorization": "Bearer %s"}\n' "$key"
