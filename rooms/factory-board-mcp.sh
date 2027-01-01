#!/bin/bash
# Agent-agnostic stdio MCP launcher for the Factory Board on pilot (#3001, #3626) and in
# working rooms' containers (#4035).
# Installed to ~/.local/bin/factory-board-mcp by pilot-bootstrap.sh and registered
# as a stdio server in every installed agent CLI (Claude Code, agy, etc.).
#
# Token selection matches factory-board-headers.sh:
#   - interactive session (AGENT_LOOP_NAME unset): session-token + X-Factory-Board-Session
#   - nightly loop (AGENT_LOOP_NAME=nightly):      nightly-token (process:nightly)
#   - any other loop:                              fails closed
#
# Session ID resolution for interactive sessions:
#   - In a working room (ROOM_ID set, #4035): room-<room>, one ID per room, so an item the
#     room writes stays its own across a resume, /clear and compaction. No hook is needed,
#     and the token comes from FACTORY_BOARD_TOKEN or the file FACTORY_BOARD_TOKEN_FILE
#     (room-entry writes it from the podman secret room-access), never from 1Password:
#     a room holds no service-account token. Fails closed without one.
#   - Under Claude Code (claude process in ancestors): fails closed unless the
#     SessionStart hook .claude/hooks/board-session-id.sh wrote a valid file
#     matching the claude process's start time (same contract as factory-board-headers.sh).
#   - Outside Claude Code (agy and other MCP clients): uses ANTIGRAVITY_CONVERSATION_ID
#     when exported, else a per-server-process ID (mcp-<pid>-<utc-ts>).
set -euo pipefail

MCP_HTTP_URL="https://board-ext.prins.id/mcp"
BRIDGE="${MCP_HTTP_STDIO_BIN:-$HOME/.local/bin/mcp-http-stdio}"
OP_VAULT_ITEM="op://pilot-infra/Factory Board tokens"

fail() { echo "factory-board-mcp: $*" >&2; exit 1; }

session_id=""
token=""
case "${AGENT_LOOP_NAME:-}" in
  "")      field=session-token ;;
  nightly) field=nightly-token ;;
  *)       fail "the ${AGENT_LOOP_NAME} loop has no board token" ;;
esac

if [[ "$field" == session-token && -n "${ROOM_ID:-}" ]]; then
  # A working room: its session ID is the room's, and its token is the room's.
  session_id="room-$ROOM_ID"
  [[ "$session_id" =~ ^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$ ]] \
    || fail "ROOM_ID is not a room name: no session ID for this room"
  token=${FACTORY_BOARD_TOKEN:-}
  if [[ -z "$token" && -n "${FACTORY_BOARD_TOKEN_FILE:-}" && -r "$FACTORY_BOARD_TOKEN_FILE" ]]; then
    token=$(tr -d '[:space:]' < "$FACTORY_BOARD_TOKEN_FILE")
  fi
  [[ -n "$token" ]] \
    || fail "room $ROOM_ID has no board token in FACTORY_BOARD_TOKEN or FACTORY_BOARD_TOKEN_FILE: run room-session access on pilot and start the room again"
elif [[ "$field" == session-token ]]; then
  # Detect whether a Claude Code process is among our ancestors.
  pid=$PPID
  claude_pid=""
  for _ in 1 2 3 4 5 6; do
    if [[ "$(cat "/proc/$pid/comm" 2>/dev/null)" == claude ]]; then
      claude_pid=$pid
      break
    fi
    pid=$(sed 's/^.*) //' "/proc/$pid/stat" 2>/dev/null | awk '{print $2}')
    [[ "$pid" =~ ^[0-9]+$ && "$pid" -gt 1 ]] || break
  done

  if [[ -n "$claude_pid" ]]; then
    # Under Claude Code: fail closed if the SessionStart hook file never arrives,
    # rather than silently assigning a random board session identity.
    start=$(sed 's/^.*) //' "/proc/$claude_pid/stat" 2>/dev/null | awk '{print $20}')
    file="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}/factory-board-session/$claude_pid"
    for _ in $(seq 50); do
      if [[ -r "$file" ]]; then
        read -r file_start file_id < "$file" || true
        if [[ "${file_start:-}" == "$start" && -n "${file_id:-}" ]]; then
          session_id=$file_id
          break
        fi
      fi
      sleep 0.1
    done
    [[ "$session_id" =~ ^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$ ]] \
      || fail "no session ID at $file. The SessionStart hook .claude/hooks/board-session-id.sh writes it: is this checkout older than the hook (rebase onto trunk), or was the session started outside the homelab project?"
  else
    # Non-Claude harness (agy, Codex, etc.): use ANTIGRAVITY_CONVERSATION_ID if set,
    # else a per-server-process ID.
    if [[ -n "${ANTIGRAVITY_CONVERSATION_ID:-}" ]]; then
      cand="agy-${ANTIGRAVITY_CONVERSATION_ID}"
      [[ "$cand" =~ ^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$ ]] && session_id=$cand
    fi
    if [[ -z "$session_id" ]]; then
      session_id="mcp-$$-$(date -u +%Y%m%dT%H%M%SZ)"
    fi
  fi
fi

if [[ -z "$token" ]]; then
  OP_TOKEN_FILE="$HOME/.config/op/service-account-token"
  if [[ -z "${OP_SERVICE_ACCOUNT_TOKEN:-}" && -f "$OP_TOKEN_FILE" ]]; then
    OP_SERVICE_ACCOUNT_TOKEN="$(<"$OP_TOKEN_FILE")"
    export OP_SERVICE_ACCOUNT_TOKEN
  fi

  if ! token=$(op read "$OP_VAULT_ITEM/$field" 2>/dev/null); then
    fail "cannot read $OP_VAULT_ITEM/$field: is the 1Password service account token at $OP_TOKEN_FILE valid?"
  fi
fi

MCP_HTTP_HEADERS_JSON=$(
  BOARD_TOKEN="$token" BOARD_SESSION="$session_id" jq -cn '
    {Authorization: ("Bearer " + env.BOARD_TOKEN)}
    + (if env.BOARD_SESSION == "" then {} else {"X-Factory-Board-Session": env.BOARD_SESSION} end)'
)

export MCP_HTTP_URL MCP_HTTP_HEADERS_JSON
exec "$BRIDGE"
