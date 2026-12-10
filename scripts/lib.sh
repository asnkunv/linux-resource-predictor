#!/usr/bin/env bash
# lib.sh: shared settings and helpers for run_cycle.sh and remediate.sh.
# It is sourced, not run:  source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"
# shellcheck disable=SC2034  # variables defined here are used by the scripts that source it

export LC_ALL=C
PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
CONF_FILE="$PROJECT_DIR/config/thresholds.conf"
LOG_DIR="$PROJECT_DIR/logs"
STATE_DIR="$LOG_DIR/state"
ACTIONS_LOG="$LOG_DIR/actions.log"
PREDICTIONS_LOG="$LOG_DIR/predictions.log"
CLEAN_DIR="$PROJECT_DIR/tmp_test"
RUN_USER="$(id -un)"

# Python of the project venv (Linux layout first, Windows layout for testing on a laptop)
if [ -x "$PROJECT_DIR/venv/bin/python3" ]; then
  PYTHON="$PROJECT_DIR/venv/bin/python3"
elif [ -x "$PROJECT_DIR/venv/Scripts/python.exe" ]; then
  PYTHON="$PROJECT_DIR/venv/Scripts/python.exe"
else
  PYTHON="python3"
fi

# shellcheck source-path=SCRIPTDIR source=../config/thresholds.conf
source "$CONF_FILE"
mkdir -p "$STATE_DIR"

now() { date '+%Y-%m-%d %H:%M:%S'; }

# upper cpu -> CPU
upper() { echo "$1" | tr '[:lower:]' '[:upper:]'; }

# threshold_of cpu|ram|disk -> the threshold from thresholds.conf
threshold_of() {
  local var
  var="$(upper "$1")_THRESHOLD"
  echo "${!var}"
}

# measure cpu|ram|disk -> usage in percent right now (same formulas as collect_metrics.sh)
measure() {
  case "$1" in
    cpu)
      local u1 n1 s1 i1 w1 q1 sq1 st1 u2 n2 s2 i2 w2 q2 sq2 st2
      read -r _ u1 n1 s1 i1 w1 q1 sq1 st1 _ < /proc/stat
      sleep 1
      read -r _ u2 n2 s2 i2 w2 q2 sq2 st2 _ < /proc/stat
      awk -v t1=$((u1 + n1 + s1 + i1 + w1 + q1 + sq1 + st1)) \
          -v t2=$((u2 + n2 + s2 + i2 + w2 + q2 + sq2 + st2)) \
          -v d1=$((i1 + w1)) -v d2=$((i2 + w2)) \
          'BEGIN { dt = t2 - t1; if (dt > 0) printf "%.1f", (dt - (d2 - d1)) * 100 / dt; else print 0 }'
      ;;
    ram)  awk '/MemTotal/ {t=$2} /MemAvailable/ {a=$2} END {printf "%.1f", (t - a) * 100 / t}' /proc/meminfo ;;
    disk) df / | awk 'NR==2 {gsub("%", "", $5); print $5}' ;;
  esac
}

# candidates cpu|ram -> lines "PID NICE PERCENT NAME", busiest first.
# CPU uses the second sample of top: current usage (ps would show the lifetime average).
candidates() {
  if [ "$1" = cpu ]; then
    top -b -n 2 -d 1 -w 512 2>/dev/null \
      | awk '/^ *PID / {frame++; next} frame == 2 && NF >= 12 {print $1, $4, $9, $12}' \
      | sort -k3 -rn | head -n 10
  else
    ps -eo pid=,ni=,pmem=,comm= --sort=-pmem 2>/dev/null | head -n 10
  fi
}

# cmdline_of PID -> the full command line (empty if the process is gone)
cmdline_of() { tr '\0' ' ' < "/proc/$1/cmdline" 2>/dev/null; }

# may_touch PID NAME -> true if remediation is allowed to act on this process:
# owned by the user running the cycle (never root, never other users), and not protected
may_touch() {
  local pid=$1 name=$2 owner cmd p
  [ "$pid" -gt 1 ] 2>/dev/null || return 1
  owner=$(stat -c %U "/proc/$pid" 2>/dev/null) || return 1
  [ "$owner" = "$RUN_USER" ] || return 1
  for p in $PROTECTED_NAMES; do [ "$name" = "$p" ] && return 1; done
  cmd=$(cmdline_of "$pid")
  for p in $PROTECTED_CMDS; do [[ "$cmd" == *"$p"* ]] && return 1; done
  return 0
}

# log_journal MESSAGE -> system journal, read it with: journalctl -t lrp-predictor
log_journal() {
  if command -v logger > /dev/null; then logger -t lrp-predictor -p user.warning -- "$*"; fi
  return 0
}
