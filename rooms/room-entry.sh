#!/bin/bash
# room-entry: a working room's session container's entrypoint (homelab#3998). Runs under tini, from
# session-pod.yaml. It prepares the room's home and checkout on its volume (/rooms/<room>), starts
# the harness in the tmux session `room`, and lives as long as the harness does: when it exits,
# its last screen goes to the container's log and the container ends.
#
# Input, from the pod:
#   ROOM_ID, ROOM_REPO (owner/name), ROOM_HARNESS (claude, or agy, homelab#4823)
#   ROOM_ISSUE               the issue the room is for, or empty (homelab#4021)
#   CLAUDE_CONFIG_DIR        the rooms' shared Claude login and transcripts, mounted (claude only)
#   ROOM_AGY_OAUTH_TOKEN, ROOM_AGY_USER_SCOPE  the two files of the rooms' Google login, in base64,
#                            from room-agy (agy only)
#   ROOM_KUBECONFIG          the restricted claude-agent kubeconfig, from room-access
#   ROOM_SILHOUETTE_KUBECONFIG  the read-only kubeconfig for silhouette (homelab#4613), from room-access;
#                            unset when pilot has none
#   GRAFANA_SERVICE_ACCOUNT_TOKEN  core's Grafana Viewer token, from room-access
#   ROOM_BOARD_TOKEN         the board's session-tier token, from room-access (homelab#4035)
#   GIT_{AUTHOR,COMMITTER}_{NAME,EMAIL}  the host's git identity
#   /run/gh-app              gh-app-token's hosts.yml, read-only, refreshed by the host
set -euo pipefail

: "${ROOM_ID:?}" "${ROOM_REPO:?}"
GRAFANA_URL=${GRAFANA_URL:-https://grafana.prins.id}
harness=${ROOM_HARNESS:-claude}
export ROOM_DIR=/rooms/$ROOM_ID HOME=/rooms/$ROOM_ID/home
work=$ROOM_DIR/work
config=$ROOM_DIR/config

board_token=$HOME/.config/factory-board/session-token

mkdir -p "$HOME/.config/gh" "$HOME/.kube" "$HOME/.config/factory-board" "$config"
ln -sfn /run/gh-app/hosts.yml "$HOME/.config/gh/hosts.yml"
(umask 077; printf '%s\n' "${ROOM_KUBECONFIG:?}" > "$HOME/.kube/config")
unset ROOM_KUBECONFIG
# Beside the default config, never merged into it. The home outlives the pod, so an earlier
# start's copy goes when there is none now.
if [[ -n "${ROOM_SILHOUETTE_KUBECONFIG:-}" ]]; then
  (umask 077; printf '%s\n' "$ROOM_SILHOUETTE_KUBECONFIG" > "$HOME/.kube/silhouette.yaml")
else
  rm -f "$HOME/.kube/silhouette.yaml"
fi
unset ROOM_SILHOUETTE_KUBECONFIG
# The board's launcher reads it from this file, so it is not in every command's environment.
(umask 077; printf '%s\n' "${ROOM_BOARD_TOKEN:?}" > "$board_token")
unset ROOM_BOARD_TOKEN
# The rooms' Google login (homelab#4823), where agy reads it without a keyring. Only an agy room's pod has
# it, so in any other room the copy an earlier agy start left in this home goes.
agy_state=$HOME/.gemini/antigravity-cli
agy_scope=$HOME/.config/antigravity/credential-user-scope
if [[ -n "${ROOM_AGY_OAUTH_TOKEN:-}" && -n "${ROOM_AGY_USER_SCOPE:-}" ]]; then
  mkdir -p "$agy_state" "$(dirname "$agy_scope")"
  (umask 077
   base64 -d <<<"$ROOM_AGY_OAUTH_TOKEN" > "$agy_state/antigravity-oauth-token"
   base64 -d <<<"$ROOM_AGY_USER_SCOPE" > "$agy_scope")
else
  rm -f "$agy_state/antigravity-oauth-token" "$agy_scope"
fi
unset ROOM_AGY_OAUTH_TOKEN ROOM_AGY_USER_SCOPE

# First start only: the room's checkout. A host worktree can't be used, because its .git points
# into the host's clone.
if [[ ! -d "$work/.git" ]]; then
  rm -rf "$work.tmp"
  git clone --quiet "https://github.com/$ROOM_REPO.git" "$work.tmp"
  mv "$work.tmp" "$work"
fi

case "$harness" in
  claude)
    # The host's managed settings (the connector denies, autoMode's environment) come from a mount, and
    # are in no image. Without them the session would run with fewer limits: it doesn't start.
    managed=${ROOM_MANAGED_SETTINGS:-/etc/claude-code/managed-settings.json}
    if [[ ! -s "$managed" ]]; then
      echo "room-entry: no $managed: on pilot, run room-session settings and restart the daemon" >&2
      exit 65
    fi

    # The channel's start step (homelab's docs/pilot/README.md, Working-room sessions) writes its MCP
    # server, its name and, for a hook client, its settings into $config.
    rm -f "${config:?}"/*
    /opt/room-channel/configure "$config"
    name=$(tr -d '[:space:]' < "$config/name")

    # Grafana's and the board's MCP servers join the channel's, over stdio as on the host
    # (room-mcp.jq, homelab#4035).
    jq --arg grafana_url "$GRAFANA_URL" --arg room "$ROOM_ID" --arg board_token_file "$board_token" \
      -f /usr/local/lib/room-session/room-mcp.jq "$config/mcp.json" > "$config/mcp.json.tmp"
    mv "$config/mcp.json.tmp" "$config/mcp.json"

    # --setting-sources project,local keeps the login's user settings out, as homelab#3251's spike did;
    # managed settings (mounted, checked above) still apply. dotfiles' skills come in as the image's
    # plugin instead (homelab#4155). Every start is in auto mode, a resume included (homelab#4615).
    cmd=(claude --dangerously-load-development-channels "server:$name"
         --mcp-config "$config/mcp.json" --strict-mcp-config
         --setting-sources "project,local"
         --permission-mode auto
         --plugin-dir /opt/room-plugins/dotfiles)
    [[ -s "$config/settings.json" ]] && cmd+=(--settings "$config/settings.json")
    if [[ -s "$config/allowed-tools" ]]; then
      cmd+=(--allowedTools "$(tr -s '[:space:]' ' ' < "$config/allowed-tools")")
    fi
    # The room's issue, from the lobby's `new <repo> <issue>`. On every start, a resume included:
    # --continue restores no flags.
    if [[ -n "${ROOM_ISSUE:-}" ]]; then
      cmd+=(--append-system-prompt "This working room is for $ROOM_REPO#$ROOM_ISSUE. Read it (gh issue view $ROOM_ISSUE --repo $ROOM_REPO) before you start work, and refer to it as the room's issue.")
    fi
    # Claude Code files a transcript under the working directory's path with / made -. One there
    # already makes this start a resume.
    if compgen -G "$CLAUDE_CONFIG_DIR/projects/${work//\//-}/*.jsonl" >/dev/null; then
      cmd+=(--continue)
    fi
    ;;
  agy)
    # Its permission prompts on, at every start: since 1.5.7 agy's own default is a mode that
    # approves edits and commands by itself (homelab#3410). Its other settings stay as the room has them.
    settings=$agy_state/settings.json
    mkdir -p "$agy_state"
    [[ -s "$settings" ]] || echo '{}' > "$settings"
    jq '. + {agentMode: "", toolPermission: "request-review"}' "$settings" > "$settings.tmp"
    mv "$settings.tmp" "$settings"
    cmd=(agy)
    ;;
  *)
    echo "room-entry: unknown harness $harness" >&2
    exit 64
    ;;
esac

# The last-active stamp `room-session cleanup` ages a stopped room's volume by.
touch "$ROOM_DIR/.last-active"
# `room-session stop` (podman pod rm) sends SIGTERM through tini: end the harness by closing its
# terminal, as closing a terminal window does, so its transcript is complete.
trap 'tmux kill-server 2>/dev/null; touch "$ROOM_DIR/.last-active"; exit 0' TERM

# The tmux session carries the harness's terminal. Its size is fixed so a screen read is the same
# whatever attaches later. The pane stays after the harness exits, so its last screen reaches the
# container's log (podman logs) before the container ends.
tmux new-session -d -s room -x 200 -y 50 -c "$work" -- "${cmd[@]}"
tmux set-option -t room remain-on-exit on
echo "room-entry: $ROOM_ID started $harness in tmux session room"

while [[ "$(tmux display-message -p -t room '#{pane_dead}' 2>/dev/null || echo 1)" == 0 ]]; do
  sleep 2
done
echo "room-entry: $ROOM_ID: the harness exited; its last screen:"
tmux capture-pane -p -t room 2>/dev/null | grep -v '^[[:space:]]*$' | tail -n 30 || true
tmux kill-server 2>/dev/null || true
touch "$ROOM_DIR/.last-active"
