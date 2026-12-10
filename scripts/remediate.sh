#!/usr/bin/env bash
# remediate.sh: fix one resource problem with a predefined, safe action.
#
#   cpu   lower the priority (renice) of the busiest process
#   ram   restart the test web app if it is the biggest memory user,
#         or stop the biggest memory user if it is on the KILLABLE list
#   disk  delete the temporary project files in tmp_test/
#
# Safety: only processes owned by the user running this script are touched, never
# the names and command lines listed as protected in config/thresholds.conf.
# With DRY_RUN=1 in the config (the default) nothing is changed, the script only
# says what it would do.
#
# Output: KEY=VALUE lines for run_cycle.sh: ACTION, TARGET, RESULT, DETAIL
#         RESULT is one of: done, dry-run, skipped, failed
#
# Usage: remediate.sh cpu|ram|disk [--dry-run] [--replay-target NAME]
#   --dry-run         do not change anything, even if DRY_RUN=0
#   --replay-target   name of a recorded process, used instead of live processes (replay demos)

set -uo pipefail
# shellcheck source-path=SCRIPTDIR source=lib.sh
source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

RES="${1:-}"
shift || true
DRY=0
[ "${DRY_RUN:-1}" = 1 ] && DRY=1
REPLAY_TARGET=""
while [ $# -gt 0 ]; do
  case "$1" in
    --dry-run) DRY=1 ;;
    --replay-target) REPLAY_TARGET="${2:-unknown}"; shift ;;
    *) echo "unknown option: $1" >&2; exit 1 ;;
  esac
  shift
done

# report ACTION TARGET RESULT DETAIL -> quoted KEY=VALUE lines, safe for eval
report() { printf 'ACTION=%q\nTARGET=%q\nRESULT=%q\nDETAIL=%q\n' "$1" "$2" "$3" "$4"; }

# pick cpu|ram -> "PID NICE PERCENT NAME" of the busiest process we may touch
pick() {
  local pid ni pct name
  while read -r pid ni pct name; do
    [ -n "$pid" ] || continue
    if may_touch "$pid" "$name"; then
      echo "$pid $ni $pct $name"
      return 0
    fi
  done < <(candidates "$1")
  return 1
}

fix_cpu() {
  local sel pid ni pct name target
  if [ -n "$REPLAY_TARGET" ]; then
    report renice "$REPLAY_TARGET (recorded)" dry-run "would lower its priority to nice $RENICE_TO"
    return
  fi
  if ! sel=$(pick cpu); then
    report renice none skipped "no process of $RUN_USER is using much CPU"
    return
  fi
  read -r pid ni pct name <<< "$sel"
  target="$name (pid $pid, ${pct}% CPU)"
  if [ "$ni" -ge "$RENICE_TO" ] 2>/dev/null; then
    report renice "$target" skipped "already at nice $ni"
  elif [ "$DRY" = 1 ]; then
    report renice "$target" dry-run "would change nice $ni -> $RENICE_TO"
  elif renice -n "$RENICE_TO" -p "$pid" > /dev/null 2>&1; then
    report renice "$target" "done" "nice $ni -> $RENICE_TO"
  else
    report renice "$target" failed "renice was refused"
  fi
}

fix_ram() {
  local sel pid ni pct name target cmd k
  if [ -n "$REPLAY_TARGET" ]; then
    report "stop or restart" "$REPLAY_TARGET (recorded)" dry-run \
      "would restart $WEB_SERVICE if it is the web app, or stop it if it is on the kill list"
    return
  fi
  if ! sel=$(pick ram); then
    report "none" none skipped "no process of $RUN_USER uses much memory"
    return
  fi
  read -r pid ni pct name <<< "$sel"
  cmd=$(cmdline_of "$pid")
  target="$name (pid $pid, ${pct}% RAM)"

  # 1. the controlled test service: restart it (needs the sudo rule from install_services.sh)
  if [[ "$cmd" == *workloads/webapp.py* ]]; then
    if [ "$DRY" = 1 ]; then
      report "restart $WEB_SERVICE" "$target" dry-run "would run: sudo systemctl restart $WEB_SERVICE"
    elif sudo -n systemctl restart "$WEB_SERVICE" 2> /dev/null; then
      report "restart $WEB_SERVICE" "$target" "done" "service restarted"
    else
      report "restart $WEB_SERVICE" "$target" failed "sudo refused: is the sudoers rule installed?"
    fi
    return
  fi

  # 2. a process on the kill list: SIGTERM, then SIGKILL if it does not stop within 5 s
  for k in $KILLABLE; do
    [[ "$cmd" == *"$k"* ]] || continue
    if [ "$DRY" = 1 ]; then
      report "stop process" "$target" dry-run "would send SIGTERM (matches '$k')"
      return
    fi
    kill -TERM "$pid" 2> /dev/null
    for _ in 1 2 3 4 5; do
      kill -0 "$pid" 2> /dev/null || break
      sleep 1
    done
    if kill -0 "$pid" 2> /dev/null; then
      kill -KILL "$pid" 2> /dev/null
      report "stop process" "$target" "done" "did not stop on SIGTERM, sent SIGKILL"
    else
      report "stop process" "$target" "done" "stopped with SIGTERM"
    fi
    return
  done

  # 3. anything else: too risky to kill automatically, alert only
  report "alert only" "$target" skipped "not on the kill list, left running"
}

fix_disk() {
  local files mb
  if [ -n "$REPLAY_TARGET" ]; then
    report "clean tmp_test" "tmp_test/" dry-run "would delete the temporary files in tmp_test/"
    return
  fi
  if [ ! -d "$CLEAN_DIR" ]; then
    report "clean tmp_test" "tmp_test/" skipped "folder does not exist"
    return
  fi
  files=$(find "$CLEAN_DIR" -mindepth 1 | wc -l)
  mb=$(du -sm "$CLEAN_DIR" | cut -f1)
  if [ "$files" -eq 0 ]; then
    report "clean tmp_test" "tmp_test/" skipped "nothing to clean"
  elif [ "$DRY" = 1 ]; then
    report "clean tmp_test" "tmp_test/" dry-run "would delete $files files ($mb MB)"
  elif find "$CLEAN_DIR" -mindepth 1 -delete; then
    report "clean tmp_test" "tmp_test/" "done" "deleted $files files ($mb MB)"
  else
    report "clean tmp_test" "tmp_test/" failed "could not delete some files"
  fi
}

case "$RES" in
  cpu)  fix_cpu ;;
  ram)  fix_ram ;;
  disk) fix_disk ;;
  *)    echo "usage: $0 cpu|ram|disk [--dry-run] [--replay-target NAME]" >&2; exit 1 ;;
esac
