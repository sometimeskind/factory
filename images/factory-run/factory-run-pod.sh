#!/bin/bash
# The launcher of a factory run's pod on silhouette (homelab#4666), as the user factory. **Nothing
# starts such a pod yet.** README.md beside this file is what the code that starts one goes by.
#
#   factory-run-pod run <run>                      the container's command, under tini
#
# and by `exec` into the container:
#
#   factory-run-pod put <run> <bytes> <sha256>     the kit, a tar on stdin
#   factory-run-pod state <run>                    where the run is, one JSON object on stdout
#   factory-run-pod stop <run>                     stop the harness and keep what it left
#   factory-run-pod collect <run>                  a tar of what the run left, on stdout
#   factory-run-pod out <run> <harness.out|comment.md>   the end of that file, on stdout
#
# The run itself is factory-run-unit's, the launcher the dev box's units run, a copy of which is
# beside this one: the kubeconfig check, the clones, an assess run's probes, the harness, the
# result files. What is here is what systemd and factory-run, the dev box's root wrapper, do around
# it: hand over the kit and the credentials, stop the harness, end every process it left, and hand
# back the results. `collect` and `out` take the names and the sizes factory-run takes.
#
# Everything in the container runs as one user, so nothing here can be kept from the agent as the
# dev box's root keeps it: README.md, "What the agent could do".
set -euo pipefail

RUN_ID_RE='^(assess|incident|plan|work|review|deploy-check|retro|health|digest|approver|postmortem)-[0-9]{8}T[0-9]{6}Z-[0-9a-f]{6}$'
# The FACTORY_TEST_* are the tests'; a pod sets none of them.
export HOME=${FACTORY_TEST_HOME:-/var/home/factory}
# The mount of the run's Secret, under the name factory-run-unit and the wrappers know it by. A
# value from outside is not believed.
export CREDENTIALS_DIRECTORY=${FACTORY_TEST_CREDENTIALS:-/run/credentials/factory-run}
UNIT=${FACTORY_TEST_UNIT_LAUNCHER:-/usr/local/libexec/factory/factory-run-unit}
# How long the kit may take to arrive, and the setup to finish (the unit's TimeoutStartSec).
KIT_SECONDS=${FACTORY_TEST_KIT_SECONDS:-300}
SETUP_SECONDS=240
# From a stop's SIGTERM to its SIGKILL (the unit's TimeoutStopSec).
STOP_SECONDS=${FACTORY_TEST_STOP_SECONDS:-30}
# factory-run-unit's exit when it is stopped.
STOPPED_EXIT=143
# factory-run.sh's bounds: the kit, a collected file, a file of the run's egress record, and `out`.
# All the collected files together stay under its COLLECT_MAX.
KIT_MAX=$((8 * 1024 * 1024))
FILE_MAX=$((256 * 1024))
EGRESS_MAX=$((512 * 1024))
OUT_MAX=$((16 * 1024 * 1024))
COLLECTED=(result.json harness.tail stopped.json)
EGRESS=(egress/critical.bin egress/other.bin egress/full)
# collect's exit when the run left one of those names as something else, or too big.
REFUSED=3
# What `state` answers with: outside the run's directory, whose files are the run's.
STATE="$HOME/.factory-run.json"
# Not the harness's PATH, which has a directory the agent can write.
PATH=/usr/local/bin:/usr/bin:/bin
umask 077

die() { echo "factory-run-pod: $*" >&2; exit 2; }

setup_failed() {
  echo "factory-run-pod: $id: setup failed at $1" >&2
  exit 1
}

# --- The container's command --------------------------------------------------------------------

# waiting: no kit yet. between: no child of ours is running the run. child: one is, `$child`.
# held: the run is over and its results are kept.
phase=waiting
child=
stopping=0
status=0

# Whether every other process of this PID namespace is the run's: tini is PID 1 and started this
# shell. Only then may a signal go to all of them.
alone() { [[ "$PPID" == 1 && "$(< /proc/1/comm)" == tini ]]; }

# Send a signal to every process of the run, as KillMode=control-group does for a unit. kill -1
# reaches all but PID 1 and this shell, those that left the harness's process group included. It
# reaches an `exec` in the container too.
signal() {
  if alone; then
    kill -s "$1" -- -1
  else
    kill -s "$1" -- "-$child" || kill -s "$1" "$child"
  fi 2>/dev/null || true
}

stop_child() {
  local deadline=$((SECONDS + STOP_SECONDS))
  signal TERM
  while kill -0 "$child" 2>/dev/null; do
    if (( SECONDS >= deadline )); then
      signal KILL
      break
    fi
    sleep 0.2
  done
}

on_stop() {
  if [[ "$phase" == waiting ]]; then
    echo "factory-run-pod: $id: stopped" >&2
    exit "$STOPPED_EXIT"
  fi
  stopping=1
  if [[ "$phase" == child ]]; then stop_child; fi
}

# SIGTERM is the pod's end (it is deleted, or past its deadline): a run that is going is stopped,
# and its results are kept for the pod's grace period. SIGUSR1 is `stop`, which never ends the
# keeping of a run that is over.
on_term() {
  if [[ "$phase" == held ]]; then
    kill "$!" 2>/dev/null || true
    exit "$status"
  fi
  on_stop
}
on_usr1() { if [[ "$phase" != held ]]; then on_stop; fi; }

# Run a command in a process group of its own and answer its exit status. A stop that comes at any
# moment reaches it: before `phase` says so by the check after, and from then on by the handler.
with_child() {
  local rc
  setsid "$@" < /dev/null &
  child=$!
  phase=child
  if (( stopping )); then stop_child; fi
  while :; do
    rc=0
    wait "$child" || rc=$?
    # A signal ends the wait as well; the child is then still there.
    kill -0 "$child" 2>/dev/null || break
  done
  phase=between
  return "$rc"
}

# What `state` answers, replaced whole. One that can't be written (a full volume) ends the pod, and
# not with the exit of a failed setup.
say() {
  local new
  if [[ -d "$STATE" && ! -L "$STATE" ]]; then
    chmod -R u+rwX -- "$STATE" || true
    rm -rf -- "$STATE" || true
  fi
  { new=$(mktemp "$STATE.XXXXXXXX") && printf '%s\n' "$1" > "$new" && mv -fT -- "$new" "$STATE"; } \
    || die "$id: its state can't be written"
}

run() {
  (( $# == 0 )) || die "usage: run <run>"
  trap on_term TERM
  trap on_usr1 USR1
  mkdir -p "$dir" "$HOME/.local/bin"
  say '{"state":"waiting"}'
  echo "factory-run-pod: $id: waiting for the kit"
  local deadline=$((SECONDS + KIT_SECONDS))
  # `put` makes kit/ by a rename, so it is there whole or not at all.
  until [[ -d "$dir/kit" ]]; do
    (( SECONDS < deadline )) || setup_failed kit
    sleep 0.5
  done
  phase=between
  say '{"state":"setup"}'

  # Antigravity is not in the image, and what it may have is not checked here (homelab#3410).
  local harness
  harness=$(jq -r '.harness // empty' "$dir/kit/agent.json" 2>/dev/null) || harness=
  [[ "$harness" == claude || "$harness" == claude-bg ]] || setup_failed harness
  [[ -d "$CREDENTIALS_DIRECTORY" ]] || setup_failed credentials
  # Where factory-run-unit looks for them. The home is empty when the pod mounts a volume there.
  [[ -e "$HOME/.local/bin/claude" ]] || ln -s /usr/local/bin/claude "$HOME/.local/bin/claude"
  if [[ -f "$CREDENTIALS_DIRECTORY/kubeconfig" && ! -e "$HOME/.kube/config" ]]; then
    mkdir -p "$HOME/.kube"
    ln -s "$CREDENTIALS_DIRECTORY/kubeconfig" "$HOME/.kube/config"
  fi
  # The kit is read-only to the run but for the probes' results, as in a unit.
  if [[ -f "$dir/kit/probes.json" ]]; then install -m 600 /dev/null "$dir/kit/probe-results.json"; fi
  chmod -R a-w -- "$dir/kit"
  if [[ -f "$dir/kit/probe-results.json" ]]; then chmod u+w -- "$dir/kit/probe-results.json"; fi

  local rc=0
  with_child timeout -k 10 "$SETUP_SECONDS" bash "$UNIT" setup "$id" || rc=$?
  if (( stopping )); then
    echo "factory-run-pod: $id: stopped" >&2
    exit "$STOPPED_EXIT"
  fi
  (( rc == 0 )) || setup_failed "factory-run-unit's setup ($rc)"

  say '{"state":"running"}'
  with_child bash "$UNIT" start "$id" || status=$?
  local stopped=false result=success
  if (( stopping )); then
    stopped=true
    status=$STOPPED_EXIT
  fi
  # As systemd says it to ExecStopPost, with the stop's status counted as clean.
  (( status == 0 || status == STOPPED_EXIT )) || result=exit-code
  SERVICE_RESULT=$result EXIT_CODE=exited EXIT_STATUS=$status \
    timeout -k 5 30 bash "$UNIT" stopped "$id" < /dev/null || true
  # What the harness left running dies here, so nothing changes the results from now on.
  signal KILL
  say "{\"state\":\"ended\",\"exit_status\":$status,\"stopped\":$stopped}"
  phase=held
  echo "factory-run-pod: $id: ended with $status; its results are kept until the pod is deleted"
  while :; do
    sleep infinity &
    wait "$!" || true
    kill "$!" 2>/dev/null || true
  done
}

# --- By exec ------------------------------------------------------------------------------------

# The kit, once. Its size is an argument because an `exec` may not pass on the end of stdin, and
# its digest because a tar that was cut between two files still unpacks.
put() {
  (( $# == 2 )) || die "usage: put <run> <bytes> <sha256>"
  [[ "$1" =~ ^[1-9][0-9]{0,8}$ ]] && (( $1 <= KIT_MAX )) || die "a kit is 1 to $KIT_MAX bytes"
  [[ "$2" =~ ^[0-9a-f]{64}$ ]] || die "not a SHA-256"
  mkdir -p "$dir"
  [[ ! -e "$dir/kit" && ! -L "$dir/kit" ]] || die "$id has its kit"
  new=$(mktemp -d "$dir/.kit.XXXXXXXX")
  trap 'rm -rf -- "$new"' EXIT
  head -c "$1" > "$new/kit.tar"
  [[ "$(sha256sum < "$new/kit.tar")" == "$2  -" ]] || die "the kit did not arrive whole"
  mkdir "$new/kit"
  tar -x --no-same-owner --no-same-permissions -C "$new/kit" -f "$new/kit.tar" || die "the kit did not unpack"
  local name
  for name in manifest.json agent.json; do
    [[ -f "$new/kit/$name" && ! -L "$new/kit/$name" ]] || die "the kit has no $name"
  done
  mv -T -- "$new/kit" "$dir/kit" || die "$id has its kit"
}

state() {
  (( $# == 0 )) || die "usage: state <run>"
  local now='{"state":"waiting"}'
  if [[ -f "$STATE" && ! -L "$STATE" ]]; then now=$(head -c 200 -- "$STATE"); fi
  # The file is the agent's to write too, so the end is believed only once the process that runs
  # the harness is gone. Ending that one ends the run.
  if [[ "$now" == *'"ended"'* ]] && pgrep -f -- "factory-run-unit(\.sh)? start $id" > /dev/null; then
    now='{"state":"running"}'
  fi
  printf '%s\n' "$now"
}

ended() { [[ "$(state)" == '{"state":"ended",'* ]]; }

stop() {
  (( $# == 0 )) || die "usage: stop <run>"
  if ended; then return; fi
  # The launcher's SIGTERM to the run reaches this process too.
  trap '' TERM
  local launcher
  # The oldest is tini, which passes the signal on.
  launcher=$(pgrep -o -f -- "factory-run-pod(\.sh)? run $id") || die "$id has no launcher"
  kill -s USR1 "$launcher"
}

collect() {
  (( $# == 0 )) || die "usage: collect <run>"
  ended || die "$id has not ended"
  local name max found=() refused=()
  # The run may have taken its own directories' permissions away.
  if [[ -d "$dir" ]]; then chmod u+rwx -- "$dir"; fi
  if [[ -L "$dir/egress" || ( -e "$dir/egress" && ! -d "$dir/egress" ) ]]; then
    echo "factory-run-pod: $id left egress that is not a directory" >&2
    exit "$REFUSED"
  fi
  if [[ -d "$dir/egress" ]]; then chmod u+rwx -- "$dir/egress"; fi
  for name in "${COLLECTED[@]}" "${EGRESS[@]}"; do
    [[ -e "$dir/$name" || -L "$dir/$name" ]] || continue
    max=$FILE_MAX
    if [[ "$name" == egress/* ]]; then max=$EGRESS_MAX; fi
    if [[ -L "$dir/$name" || ! -f "$dir/$name" ]] || (( $(stat -c %s -- "$dir/$name") > max )); then
      refused+=("$name")
    else
      found+=("$name")
    fi
  done
  if (( ${#refused[@]} > 0 )); then
    echo "factory-run-pod: $id left ${refused[*]} that is not a regular file within its size" >&2
    exit "$REFUSED"
  fi
  if (( ${#found[@]} == 0 )); then
    tar -c -f - --files-from /dev/null
  else
    tar -c -f - -C "$dir" --ignore-failed-read --no-recursion -- "${found[@]}" 2>/dev/null
  fi
}

out() {
  (( $# == 1 )) || die "usage: out <run> <harness.out|comment.md>"
  [[ "$1" == harness.out || "$1" == comment.md ]] || die "out hands back harness.out or comment.md"
  ended || die "$id has not ended"
  if [[ -d "$dir" ]]; then chmod u+rwx -- "$dir"; fi
  if [[ -L "$dir/$1" || ! -f "$dir/$1" ]]; then return; fi
  tail -c "$OUT_MAX" -- "$dir/$1"
}

(( $# >= 2 )) || die "usage: run|put|state|stop|collect|out <run> ..."
mode=$1
id=$2
shift 2
[[ "$id" =~ $RUN_ID_RE ]] || die "not a run ID"
dir="$HOME/runs/$id"
case "$mode" in
  run|put|state|stop|collect|out) "$mode" "$@" ;;
  *) die "unknown command: ${mode:0:40}" ;;
esac
