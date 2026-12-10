#!/usr/bin/env bash
# run_cycle.sh: one monitoring cycle: predict, decide, act, verify, log.
#
#   1. predict  src/predict.py forecasts CPU, RAM and disk 5 minutes ahead
#   2. decide   a resource needs action if it is already above its threshold, or if
#               a crossing was predicted in CONFIRM_CYCLES cycles in a row
#   3. act      scripts/remediate.sh, unless that resource is in its cooldown
#   4. verify   wait VERIFY_WAIT_SEC seconds and measure again
#   5. log      logs/predictions.log  one CSV row per cycle
#               logs/actions.log      one line per action
#               system journal        alerts and actions (journalctl -t lrp-predictor)
#
# The systemd timer lrp-cycle.timer runs it every minute. Settings: config/thresholds.conf
#
# Usage:
#   run_cycle.sh                                    one live cycle
#   run_cycle.sh --replay "2026-11-12 16:05" [--until "2026-11-12 16:15"] [--data FILE]
#       replay recorded minutes: always dry-run, nothing is changed, and the replay
#       keeps its own streak and cooldown state

set -uo pipefail
# shellcheck source-path=SCRIPTDIR source=lib.sh
source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

REPLAY="" UNTIL="" DATA=""
while [ $# -gt 0 ]; do
  case "$1" in
    --replay) REPLAY="${2:?time missing}"; shift ;;
    --until)  UNTIL="${2:?time missing}"; shift ;;
    --data)   DATA="${2:?file missing}"; shift ;;
    -h|--help) sed -n '2,22p' "$0"; exit 0 ;;
    *) echo "unknown option: $1 (try --help)" >&2; exit 1 ;;
  esac
  shift
done
[ -n "$UNTIL" ] && [ -z "$REPLAY" ] && { echo "--until needs --replay" >&2; exit 1; }
[ -n "$REPLAY" ] && STATE_DIR="$STATE_DIR/replay" && mkdir -p "$STATE_DIR"

# Only one cycle at a time (a cycle that is verifying an action can take longer than a minute)
if command -v flock > /dev/null; then
  exec 9> "$STATE_DIR/cycle.lock"
  if ! flock -n 9; then
    echo "$(now) another cycle is still running, skipping this one"
    exit 0
  fi
fi

get() { echo "${!1:-}"; }      # get NAME -> value of the variable NAME (empty if unset)

# epoch seconds of "now": the real clock, or the replayed data time
clock() {
  if [ -n "$REPLAY" ]; then date -d "$TIMESTAMP" +%s; else date +%s; fi
}

log_prediction() {
  [ -n "$REPLAY" ] && return
  if [ ! -s "$PREDICTIONS_LOG" ]; then
    echo "timestamp,cpu_now,cpu_pred,cpu_risk,cpu_alert,ram_now,ram_pred,ram_risk,ram_alert,disk_now,disk_pred,disk_risk,disk_alert" \
      > "$PREDICTIONS_LOG"
  fi
  echo "$TIMESTAMP,$CPU_NOW,$CPU_PRED,$CPU_RISK,$CPU_ALERT,$RAM_NOW,$RAM_PRED,$RAM_RISK,$RAM_ALERT,$DISK_NOW,$DISK_PRED,$DISK_RISK,$DISK_ALERT" \
    >> "$PREDICTIONS_LOG"
}

# handle cpu|ram|disk: decide, act, verify and log for one resource
handle() {
  local res=$1 R nowv predv risk alert high thr streak=0 trigger last=0 t left
  R=$(upper "$res")
  nowv=$(get "${R}_NOW"); predv=$(get "${R}_PRED"); risk=$(get "${R}_RISK")
  alert=$(get "${R}_ALERT"); high=$(get "${R}_HIGH_NOW"); thr=$(threshold_of "$res")

  # streak: how many cycles in a row this resource was in trouble
  [ -f "$STATE_DIR/streak_$res" ] && streak=$(cat "$STATE_DIR/streak_$res")
  if [ "$high" = 1 ] || [ "$alert" = 1 ]; then streak=$((streak + 1)); else streak=0; fi
  echo "$streak" > "$STATE_DIR/streak_$res"

  if [ "$high" = 1 ]; then
    trigger="already at ${nowv}% (threshold ${thr}%)"
  elif [ "$alert" = 1 ] && [ "$streak" -ge "$CONFIRM_CYCLES" ]; then
    trigger="predicted to reach ${thr}% within 5 min (now ${nowv}%, forecast ${predv}%, risk ${risk})"
  elif [ "$alert" = 1 ]; then
    echo "    $R early warning ($streak of $CONFIRM_CYCLES cycles), waiting for confirmation"
    return
  else
    return
  fi
  [ -z "$REPLAY" ] && log_journal "ALERT $R $trigger"

  # cooldown: do not repeat an action on the same resource too often
  t=$(clock)
  [ -f "$STATE_DIR/last_action_$res" ] && last=$(cat "$STATE_DIR/last_action_$res")
  if [ $((t - last)) -lt $((COOLDOWN_MIN * 60)) ]; then
    left=$(( (COOLDOWN_MIN * 60 - (t - last) + 59) / 60 ))
    echo "    $R $trigger: in cooldown, $left min left"
    return
  fi

  local args=() out ACTION TARGET RESULT DETAIL after="-" outcome="" mode="" when
  if [ -n "$REPLAY" ]; then
    args+=(--dry-run)
    [ "$res" = cpu ] && args+=(--replay-target "${TOP_CPU_PROC:-unknown}")
    [ "$res" = ram ] && args+=(--replay-target "${TOP_MEM_PROC:-unknown}")
    [ "$res" = disk ] && args+=(--replay-target "tmp_test/")
    mode=" (replay)"
  fi
  out=$(bash "$PROJECT_DIR/scripts/remediate.sh" "$res" "${args[@]}")
  eval "$out"
  echo "$t" > "$STATE_DIR/last_action_$res"

  # verify: measure again after the action had time to work
  if [ "$RESULT" = "done" ]; then
    sleep "$VERIFY_WAIT_SEC"
    after="$(measure "$res")"
    if awk -v a="$after" -v t="$thr" 'BEGIN { exit !(a < t) }'; then
      outcome="resolved, below ${thr}%"
    else
      outcome="still high"
    fi
    after="${after}%"
  fi

  if [ -n "$REPLAY" ]; then when="$TIMESTAMP"; else when="$(now)"; fi
  echo "$when | $R | $trigger | $ACTION | $TARGET | $RESULT$mode | $DETAIL | before ${nowv}% | after $after | ${outcome:--}" \
    >> "$ACTIONS_LOG"
  echo "    $R $trigger"
  echo "      -> $ACTION $TARGET: $RESULT$mode, $DETAIL${outcome:+ | $outcome}"
  [ -z "$REPLAY" ] && log_journal "ACTION $R $ACTION $TARGET: $RESULT ($DETAIL) $outcome"
}

# one_cycle [TIME] -> predict (live, or as of TIME in replay) and handle each resource
one_cycle() {
  local args=() out rc
  [ -n "${1:-}" ] && args+=(--at "$1")
  [ -n "$DATA" ] && args+=(--data "$DATA")
  out=$("$PYTHON" "$PROJECT_DIR/src/predict.py" "${args[@]}")
  rc=$?
  STATUS="" ERROR=""
  eval "$out"
  if [ "$rc" -ne 0 ] || [ "$STATUS" != ok ]; then
    echo "$(now) no prediction: ${STATUS:-error} ${ERROR:-}"
    return
  fi
  printf '%s  CPU %5s%% -> %5s%% (risk %s)   RAM %5s%% -> %5s%% (risk %s)   DISK %3s%% -> %5s%% (risk %s)\n' \
    "$TIMESTAMP" "$CPU_NOW" "$CPU_PRED" "$CPU_RISK" "$RAM_NOW" "$RAM_PRED" "$RAM_RISK" \
    "$DISK_NOW" "$DISK_PRED" "$DISK_RISK"
  log_prediction
  for res in cpu ram disk; do handle "$res"; done
}

if [ -z "$REPLAY" ]; then
  one_cycle
elif [ -z "$UNTIL" ]; then
  one_cycle "$REPLAY"
else
  rm -f "$STATE_DIR"/streak_* "$STATE_DIR"/last_action_*     # a replay range starts fresh
  t=$(date -d "$REPLAY" +%s)
  end=$(date -d "$UNTIL" +%s)
  while [ "$t" -le "$end" ]; do
    one_cycle "$(date -d "@$t" '+%Y-%m-%d %H:%M:%S')"
    t=$((t + 60))
  done
fi
