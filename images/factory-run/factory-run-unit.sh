#!/bin/bash
# The launcher inside a factory run's unit (#3001, build step 4), as the user factory.
# Installed root-owned to /usr/local/libexec/factory/factory-run-unit by pilot-bootstrap.sh,
# so a run can't change what the next one starts. factory-run (the root wrapper) is the only
# thing that names it in a unit:
#
#   factory-run-unit setup <run>     ExecStartPre: the kubeconfig check and the clones
#   factory-run-unit start <run>     ExecStart: run the harness (an assess run's probes first)
#   factory-run-unit stopped <run>   ExecStopPost: record how the unit stopped
#
# Its run directory, ~/runs/<run>, holds kit/ (core's, read-only in the unit: manifest.json,
# item.json, agent.json with the harness's command line, the role, the result check),
# repos/ (the clones made by the setup), claude/ (Claude Code's state, this run's alone) and
# what the run leaves: result.json, harness.out (the harness's stdout), harness.tail (its
# last 64 KiB, which the runner reads) and stopped.json. The setup runs before the agent exists: when it fails, the unit's start
# fails and the agent never runs, so the runner never has to believe a file about it.
#
# The harness is named in agent.json and must be one of this file's list, which maps it to
# factory's own binary: core picks the arguments (the adapters in
# factory/orchestrator/claude_code.py, claude_bg.py and agy.py), never the program. A
# `claude-bg` run is a background session (#3242): the launcher waits for it (run_bg, below).
set -euo pipefail

RUN_ID_RE='^(assess|incident|plan|work|review|deploy-check|retro|health|digest|approver|postmortem)-[0-9]{8}T[0-9]{6}Z-[0-9a-f]{6}$'
REPO_RE='^[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9._-]{1,100}$'
TAIL_BYTES=65536
# gh with the run's token, from the credentials directory (factory-gh.sh).
FACTORY_GH=/usr/local/libexec/factory/bin/gh

(( $# == 2 )) || { echo "usage: factory-run-unit setup|start|stopped <run>" >&2; exit 2; }
mode=$1
id=$2
[[ "$id" =~ $RUN_ID_RE ]] || { echo "not a run ID" >&2; exit 2; }
dir="$HOME/runs/$id"
if ! cd "$dir"; then
  # A stop of a unit whose directory is gone has nothing to record.
  [[ "$mode" == stopped ]] && exit 0
  exit 1
fi
umask 077
export PATH="${FACTORY_GH%/gh}:$HOME/.local/bin:/usr/bin:/bin:/home/linuxbrew/.linuxbrew/bin"
# The binary is read-only in the unit; factory-claude-update.timer updates it between runs.
export DISABLE_AUTOUPDATER=1
# Claude Code's state is the run's own, empty at the start and removed with the run (the
# wrapper keeps its transcripts). Its config file goes inside it too, not to ~/.claude.json.
# Factory's own ~/.claude, with its stored login, is not in the unit.
export CLAUDE_CONFIG_DIR="$dir/claude"
# Home is the unit's own tmpfs, and ~/.local and ~/.kube are only mount points in it.
export XDG_STATE_HOME=/tmp/state KUBECACHEDIR=/tmp/kube-cache
# No git or gh config from a file: git's comes from here, and gh's directory is in the
# unit's own home, gone with it. Both read the token from the credentials directory when
# they need it (git through gh's credential helper); none is in the environment.
export GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null GIT_TERMINAL_PROMPT=0
export GIT_CONFIG_COUNT=2
export GIT_CONFIG_KEY_0=credential.https://github.com.helper GIT_CONFIG_VALUE_0=
export GIT_CONFIG_KEY_1=credential.https://github.com.helper GIT_CONFIG_VALUE_1="!$FACTORY_GH auth git-credential"
export GH_CONFIG_DIR="$HOME/.config/gh" GH_PROMPT_DISABLED=1 GH_NO_UPDATE_NOTIFIER=1
# Where a renewed token is, once the run is past its first hour (#3482): a path, never a
# token. The wrapper writes the file into the run's read-only kit (factory-run.sh, token), and
# gh reads it on every call, before the unit's credential (factory-gh.sh).
export FACTORY_GITHUB_TOKEN_FILE="$dir/kit/github-token"
unset GH_TOKEN GITHUB_TOKEN
# The harness's credential comes from the credentials directory, below, and from nowhere else.
unset CLAUDE_CODE_OAUTH_TOKEN ANTHROPIC_API_KEY ANTHROPIC_AUTH_TOKEN CLAUDE_CODE_SUBPROCESS_ENV_SCRUB
unset GEMINI_API_KEY GOOGLE_API_KEY GOOGLE_APPLICATION_CREDENTIALS AGY_CLI_DISABLE_AUTO_UPDATE

harness_bin() {
  case "$1" in
    claude|claude-bg) echo "$HOME/.local/bin/claude" ;;
    agy) echo "$HOME/.local/bin/agy" ;;
    *) return 1 ;;
  esac
}

setup_failed() {
  echo "factory-run-unit: $id: setup failed at $1" >&2
  exit 1
}

start_failed() {
  echo "factory-run-unit: $id: agy kit check failed at $1" >&2
  exit 2
}

# AGENTS.md Exception #3410: no MCP server and no cluster access ever reach Google, and agy
# needs the kit's system prompt and permissions file in HOME. Shared by setup and start so the
# two checks can't drift apart.
check_agy_kit() {
  local fail=$1
  [[ ! -e kit/mcp.json && ! -L kit/mcp.json ]] || "$fail" mcp
  [[ "$(jq -r '.kubectl // false' kit/manifest.json 2>/dev/null || echo true)" != true ]] || "$fail" kubectl
  [[ -s kit/system-prompt.md && ! -L kit/system-prompt.md ]] || "$fail" system-prompt
  [[ -s kit/role/agy-settings.json && ! -L kit/role/agy-settings.json ]] || "$fail" settings
}

# A background session (#3242, factory/orchestrator/claude_bg.py). `claude --bg` starts a
# supervisor in this unit and returns once the session is started, so this waits for the
# session's end, stops it and appends one `bg-end` line to harness.out, which the runner reads
# (kit/check/bg_end.py sums the transcript up). The supervisor and the session are this unit's:
# they die with it, at the end and at the cap (seen in the spike's units, 2026-12-11). Only
# the start, the stop and the removal carry the token. The FACTORY_TEST_* periods are the
# tests'; the wrapper's unit sets none of them.
BG_POLL=${FACTORY_TEST_BG_POLL:-10}
# The state once stayed `working` 29 minutes after the turn had ended: a new turn_duration
# line in the transcript and this long without a write ends the wait too.
BG_QUIET=${FACTORY_TEST_BG_QUIET:-300}
# A state that ends the run is believed once the session was seen working, its turn ended,
# or this long after the start: not a row an earlier start left behind.
BG_SETTLE=${FACTORY_TEST_BG_SETTLE:-60}
# Claude Code writes the session's cost-state line when it is stopped.
BG_COST_WAIT=${FACTORY_TEST_BG_COST_WAIT:-30}
UUID_RE='^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$'

with_token() {
  # Without whitespace: a line break in it makes an invalid header, and every run ends `login`.
  CLAUDE_CODE_OAUTH_TOKEN="$(tr -d '[:space:]' < "$token_file")" "$@"
}

count_in() {
  # Lines of the transcript, from line $2 on, that hold $3.
  [[ -n "$1" && -f "$1" ]] || { echo 0; return; }
  tail -n +"$2" "$1" | grep -c -F -- "$3" || true
}

bg_end() {
  # state, session, transcript, lines before: the summary, or the state and session alone.
  python3 -I kit/check/bg_end.py "$@" >> harness.out 2>/dev/null \
    || jq -n -c --arg st "$1" --arg s "$2" '{type: "bg-end", state: $st, session_id: (if $s == "" then null else $s end)}' >> harness.out
}

run_bg() {
  local cfg="$CLAUDE_CONFIG_DIR/.claude.json" resumed="" named="" transcript="" before=0 out short
  local state="" row listed missing=0 size last_size="" turns=0 seen_working=0 t0 quiet_since costs waited=0
  # The directory's trust, which --bg asks for and -p does not, written before the start into
  # whatever earlier starts left in a parked directory's file.
  rm -f -- "$cfg.new"
  if ! { [[ -f "$cfg" && ! -L "$cfg" ]] && jq --arg d "$PWD" '.projects[$d].hasTrustDialogAccepted = true' "$cfg" > "$cfg.new" 2>/dev/null; }; then
    jq -n --arg d "$PWD" '{projects: {($d): {hasTrustDialogAccepted: true}}}' > "$cfg.new"
  fi
  mv -f -- "$cfg.new" "$cfg"
  # A resumed session: its transcript's lines so far are an earlier run's.
  if [[ "$(jq -r '.resume // false' kit/manifest.json)" == true ]]; then
    resumed=$(jq -r '.session_id // empty' kit/manifest.json)
    [[ "$resumed" =~ $UUID_RE ]] || resumed=""
  fi
  if [[ -n "$resumed" ]]; then
    transcript=$(find "$CLAUDE_CONFIG_DIR/projects" -type f -name "$resumed.jsonl" 2>/dev/null | head -1)
    [[ -n "$transcript" ]] && before=$(wc -l < "$transcript")
  fi
  # Sessions an earlier start left listed (one killed at its cap) are removed first.
  while read -r listed; do
    [[ "$listed" =~ ^[0-9a-f]{8}$ ]] && with_token "$bin" rm "$listed" >/dev/null 2>&1
  done < <("$bin" agents --json --all 2>/dev/null | jq -r '.[]? | .id // empty' 2>/dev/null)

  out=$(with_token "${argv[@]}" 2>&1 </dev/null)
  local start_rc=$?
  printf '%s\n' "$out" > harness.out
  # "backgrounded · <short ID> · <name>": the ID the session is listed under.
  short=$(grep -oE '· [0-9a-f]{8} ·' <<<"$out" | head -1 | grep -oE '[0-9a-f]{8}' || true)
  if (( start_rc != 0 )) || [[ -z "$short" ]]; then
    echo "factory-run-unit: $id: the background session did not start ($start_rc)" >&2
    bg_end not-started "" "" 0
    return 1
  fi
  t0=$SECONDS quiet_since=$SECONDS
  while :; do
    sleep "$BG_POLL"
    row=$("$bin" agents --json --all 2>/dev/null | jq -c --arg id "$short" '[.[]? | select(.id == $id)][0] // empty' 2>/dev/null)
    if [[ -z "$row" ]]; then
      (( ++missing >= 3 )) && { state=gone; break; }
      continue
    fi
    missing=0
    state=$(jq -r '.state // empty' <<<"$row")
    [[ "$state" == working ]] && seen_working=1
    listed=$(jq -r '.sessionId // empty' <<<"$row")
    if [[ -z "$named" && "$listed" =~ $UUID_RE ]]; then
      # Named at once, so that a run killed at its cap still says which session it was.
      # lines_before: the transcript's lines that are an earlier run's, which `factory-run
      # progress` leaves out of the running run's counts (#4268).
      named=$listed
      [[ "$named" == "$resumed" ]] || { transcript="" before=0; }
      jq -n -c --arg s "$named" --argjson n "${before:-0}" '{type: "bg-start", session_id: $s, lines_before: $n}' >> harness.out
    fi
    if [[ -n "$named" && -z "$transcript" ]]; then
      transcript=$(find "$CLAUDE_CONFIG_DIR/projects" -type f -name "$named.jsonl" 2>/dev/null | head -1)
    fi
    if [[ -n "$transcript" ]]; then
      size=$(stat -c %s "$transcript" 2>/dev/null || echo 0)
      [[ "$size" == "$last_size" ]] || { last_size=$size; quiet_since=$SECONDS; }
      turns=$(count_in "$transcript" "$((before + 1))" '"subtype":"turn_duration"')
    fi
    case "$state" in
      done|failed|stopped|blocked)
        (( seen_working || turns > 0 || SECONDS - t0 >= BG_SETTLE )) && break ;;
    esac
    if (( turns > 0 && SECONDS - quiet_since >= BG_QUIET )); then
      state=quiet
      break
    fi
  done
  echo "factory-run-unit: $id: the background session ended: ${state:-none}"
  costs=$(count_in "$transcript" 1 '"type":"cost-state"')
  with_token "$bin" stop "$short" >/dev/null 2>&1
  while [[ -n "$transcript" ]] && (( waited < BG_COST_WAIT )) \
    && (( $(count_in "$transcript" 1 '"type":"cost-state"') <= costs )); do
    sleep 1
    waited=$((waited + 1))
  done
  with_token "$bin" rm "$short" >/dev/null 2>&1
  bg_end "$state" "$named" "$transcript" "$before"
  # `blocked` and `failed` are Claude Code's reading of the last message, whose turn ended
  # (claude_bg.py): the run's own result says how it went.
  [[ "$state" == "done" || "$state" == "quiet" || "$state" == "blocked" || "$state" == "failed" ]]
}

case "$mode" in
  stopped)
    # systemd sets these for ExecStopPost; each is a short word or number.
    jq -n --arg result "${SERVICE_RESULT:-}" --arg code "${EXIT_CODE:-}" --arg status "${EXIT_STATUS:-}" \
      --arg at "$(date -u +%FT%TZ)" '{service_result: $result, exit_code: $code, exit_status: $status, at: $at}' \
      > stopped.json
    [[ -e harness.tail || ! -e harness.out ]] || tail -c "$TAIL_BYTES" harness.out > harness.tail
    exit 0
    ;;
  setup)
    harness=$(jq -r '.harness' kit/agent.json)
    harness_bin "$harness" >/dev/null || setup_failed harness
    if [[ "$harness" == claude-bg ]]; then
      [[ -f kit/check/bg_end.py && ! -L kit/check/bg_end.py ]] || setup_failed bg-end
    fi
    [[ "$(jq -r '.argv[0]' kit/agent.json)" == "$harness" ]] || setup_failed harness
    if [[ "$harness" == agy ]]; then
      check_agy_kit setup_failed
    fi
    if [[ "$(jq -r '.kubectl' kit/manifest.json)" == true ]]; then
      # The loops' preflight (scripts/agent-loop.sh), against factory's read-only kubeconfig.
      timeout 20 kubectl get --raw /readyz >/dev/null 2>&1 || setup_failed kubeconfig
    fi
    mkdir -p repos
    while IFS= read -r repo; do
      [[ "$repo" =~ $REPO_RE ]] || setup_failed clone
      # Partial clones: the history without the blobs, fetched as they are read. The unit's
      # TimeoutStartSec bounds the whole setup.
      # A parked run's directory (factory-run.sh) has its clones already, as the agent left
      # them: the working tree and the branches are its own, and it fetches what it needs.
      [[ -e "repos/${repo#*/}" || -L "repos/${repo#*/}" ]] && continue
      git clone -q --filter=blob:none "https://github.com/$repo.git" "repos/${repo#*/}" || setup_failed clone
    done < <(jq -r '.clone[]' kit/manifest.json)
    # The repositories the run only reads (#4306: the repository of a work item's issue,
    # when the change is in another one). Cloned with a token of their own, contents: read
    # on that repository alone (LoadCredential=github-read-token), named to gh for this one
    # command through the path it reads first (factory-gh.sh). A shallow clone of the default
    # branch with every file in it, not a partial one: nothing is fetched later, so that token
    # is never renewed, and the run's own token does not reach the repository. A clone that is already there is left, as above.
    read_token="${CREDENTIALS_DIRECTORY:-/nonexistent}/github-read-token"
    while IFS= read -r repo; do
      [[ "$repo" =~ $REPO_RE ]] || setup_failed clone-read
      [[ -e "repos/${repo#*/}" || -L "repos/${repo#*/}" ]] && continue
      [[ -f "$read_token" && -s "$read_token" ]] || setup_failed clone-read
      FACTORY_GITHUB_TOKEN_FILE="$read_token" git clone -q --depth=1 "https://github.com/$repo.git" "repos/${repo#*/}" || setup_failed clone-read
    done < <(jq -r '.clone_read // [] | .[]' kit/manifest.json)
    exit 0
    ;;
  start) ;;
  *) echo "unknown mode" >&2; exit 2 ;;
esac

# A stop of the unit (the operator's `systemctl stop`, a shutdown, #3161): systemd sends
# SIGTERM to every process of the unit. This launcher is PID 1 of the unit's PID namespace,
# which a signal reaches only through a handler: without this one a --bg run's wait went on
# until systemd's SIGKILL, which it records as a timeout, read like the cap. The handler runs
# once the command in hand has ended (the harness got the SIGTERM too), keeps the tail of
# what the harness said and exits STOPPED_EXIT. The unit counts that as clean
# (SuccessExitStatus, factory-run.sh), so a stopped unit ends inactive and is unloaded, and the
# runner releases the claim as `stopped`, which counts as no expiry. The agent can send PID 1
# a SIGTERM too, but its own end never unloads the unit: only a stop job does (RemainAfterExit).
STOPPED_EXIT=143
on_stop() {
  trap '' TERM
  echo "factory-run-unit: $id: stopped" >&2
  [[ ! -e harness.out ]] || tail -c "$TAIL_BYTES" harness.out > harness.tail || true
  exit "$STOPPED_EXIT"
}
trap on_stop TERM

harness=$(jq -r '.harness' kit/agent.json)
bin=$(harness_bin "$harness") || exit 2
mapfile -d '' -t argv < <(jq -j '.argv[] | (., "\u0000")' kit/agent.json)
(( ${#argv[@]} >= 1 )) && [[ "${argv[0]}" == "$harness" ]] || exit 2
argv[0]=$bin

case "$harness" in
  claude|claude-bg)
    # The runs' Claude credential (LoadCredential=claude-token, a long-lived token from
    # `claude setup-token`): in the harness's own environment only, never exported here, so the
    # setup, the stop hook and this shell's other children don't carry it.
    # Claude Code's guard for what the session starts, CLAUDE_CODE_SUBPROCESS_ENV_SCRUB=1, is
    # left off on purpose: it runs every Bash command in a bubblewrap sandbox, which can't mount
    # /proc inside this unit, so a run had no working Bash (seen live, 2026-11-27). Without it
    # the Bash tool's shell still had no token in its environment (seen live the same day; hooks
    # and MCP servers were not looked at). The agent can read the credential file either way,
    # as it can its GitHub token.
    token_file="${CREDENTIALS_DIRECTORY:-}/claude-token"
    [[ -s "$token_file" ]] || { echo "factory-run-unit: $id: no claude-token credential" >&2; exit 2; }
    mkdir -p "$CLAUDE_CONFIG_DIR"

    # An assess run's probes (#3680): with kit/probes.json (the runner's, for an issue whose
    # latest closed work item carries probes), the role's probe script runs them before the
    # harness starts, in this unit, with the run's kubeconfig and through the Grafana gate,
    # and writes kit/probe-results.json (the one writable file of the kit, factory-run.sh).
    # It has no model and no Claude token. A probe's error is a row of the file; the step's
    # own failure is a line in the journal, and the harness starts either way.
    if [[ -f kit/probes.json && ! -L kit/probes.json && -f kit/role/probes.py && ! -L kit/role/probes.py ]]; then
      echo "factory-run-unit: $id: running the probes"
      probes_rc=0
      timeout 360 python3 -I kit/role/probes.py kit/probes.json kit/probe-results.json </dev/null || probes_rc=$?
      (( probes_rc == 0 )) || echo "factory-run-unit: $id: the probe step exited $probes_rc" >&2
    fi

    echo "factory-run-unit: $id: starting $harness"
    set +e
    if [[ "$harness" == claude ]]; then
      with_token "${argv[@]}" > harness.out
      rc=$?
    else
      run_bg
      rc=$?
    fi
    set -e
    ;;
  agy)
    check_agy_kit start_failed
    oauth_file="${CREDENTIALS_DIRECTORY:-}/agy-oauth-token"
    scope_file="${CREDENTIALS_DIRECTORY:-}/agy-user-scope"
    [[ -s "$oauth_file" ]] || { echo "factory-run-unit: $id: no agy-oauth-token credential" >&2; exit 2; }
    [[ -s "$scope_file" ]] || { echo "factory-run-unit: $id: no agy-user-scope credential" >&2; exit 2; }
    # Home is this unit's own tmpfs: install copies of the login (mode 600, since systemd
    # mounts CREDENTIALS_DIRECTORY read-only and agy may refresh its local copy), the kit's
    # system prompt (agy.SYSTEM_PROMPT_PATH) and the role's permissions (agy.SETTINGS_PATH),
    # and clear any pre-existing ~/.gemini/config (no MCP config or global rules).
    rm -rf "$HOME/.gemini/config"
    mkdir -p "$HOME/.gemini/antigravity-cli" "$HOME/.config/antigravity"
    install -m 600 "$oauth_file" "$HOME/.gemini/antigravity-cli/antigravity-oauth-token"
    install -m 600 "$scope_file" "$HOME/.config/antigravity/credential-user-scope"
    install -m 600 kit/system-prompt.md "$HOME/.gemini/AGENTS.md"
    install -m 600 kit/role/agy-settings.json "$HOME/.gemini/antigravity-cli/settings.json"

    echo "factory-run-unit: $id: starting $harness"
    set +e
    # The binary is read-only in the unit; factory-claude-update.timer updates it between runs.
    AGY_CLI_DISABLE_AUTO_UPDATE=true "${argv[@]}" > harness.out
    rc=$?
    set -e
    ;;
  *)
    exit 2
    ;;
esac
tail -c "$TAIL_BYTES" harness.out > harness.tail
echo "factory-run-unit: $id: $harness exited $rc"
exit "$rc"
