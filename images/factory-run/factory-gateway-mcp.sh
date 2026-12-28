#!/bin/bash
# The tool gateway's MCP inside a factory run's unit (#3991, chunk 2 of #3699). Installed
# root-owned to /usr/local/libexec/factory/bin/gateway-mcp by pilot-bootstrap.sh, and named
# as the `gateway` server in the kit's mcp.json by the runner (sometimeskind/factory) for a
# stage with `gateway = true`.
#
# A stdio MCP server to the harness: it hands the run's gateway token to the stdio-to-HTTP
# bridge (ucore/mcp-http-stdio.py, installed beside it) as the bearer for
# https://gateway.prins.id/mcp. The token is the run's credential
# (LoadCredential=gateway-token, factory-run.sh): minted by the board at the run's claim,
# good at the gateway only, and dead when the claim ends. It is read here on demand and is
# never in the kit, the unit's properties or the harness's environment. The endpoint is
# fixed here, not taken from the kit or an argument.
#
# The run's board token never comes to the unit, so it can't be sent from here.
set -euo pipefail

URL=https://gateway.prins.id/mcp
bridge=${FACTORY_GATEWAY_BRIDGE:-/usr/local/libexec/factory/mcp-http-stdio}

fail() { echo "gateway-mcp: $*" >&2; exit 1; }

token_file=${CREDENTIALS_DIRECTORY:-/nonexistent}/gateway-token
[[ -r "$token_file" ]] || fail "this run has no gateway token: its claim came without one, or its stage has no gateway"
token=$(tr -d '[:space:]' < "$token_file")
# The board's tokens are URL-safe base64. Anything else is not put into a header.
[[ "$token" =~ ^[A-Za-z0-9_-]{20,512}$ ]] || fail "the gateway token is not a token the board mints"
[[ -x "$bridge" ]] || fail "no bridge at $bridge: re-run ucore/pilot-bootstrap.sh"

MCP_HTTP_URL=$URL
MCP_HTTP_HEADERS_JSON=$(printf '{"Authorization":"Bearer %s"}' "$token")
export MCP_HTTP_URL MCP_HTTP_HEADERS_JSON
exec "$bridge"
