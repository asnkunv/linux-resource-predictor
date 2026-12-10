#!/usr/bin/env bash
# install_services.sh: install the systemd units and the sudo rule of the project.
#
#   lrp-collector.timer  every minute, at :00   collect one row of metrics      (collect_metrics.sh)
#   lrp-cycle.timer      every minute, at :30   predict, decide, act, log       (run_cycle.sh)
#   lrp-webapp.service   always on              the controlled test web app     (workloads/webapp.py)
#   lrp-loadgen.service  always on              random load events for testing  (generate_load.sh)
#   /etc/sudoers.d/lrp-predictor                lets the cycle run ONE root command:
#                                               systemctl restart lrp-webapp
#
# Install:  sudo ./scripts/install_services.sh
# Remove:   sudo ./scripts/install_services.sh remove
# Safe to run again: it overwrites the units with the current version.
set -euo pipefail

if [ "$EUID" -ne 0 ]; then
  echo "Run with sudo: sudo $0" >&2
  exit 1
fi

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
RUN_USER="${SUDO_USER:-student}"
UNIT_DIR=/etc/systemd/system
SUDOERS_FILE=/etc/sudoers.d/lrp-predictor
LEGACY=(lrp-webload lrp-backup lrp-leak)   # units from an older design, removed if present

# Remove old units from the earlier design
for u in "${LEGACY[@]}"; do
  systemctl disable --now "$u.timer" 2>/dev/null || true
  rm -f "$UNIT_DIR/$u.service" "$UNIT_DIR/$u.timer"
done

if [ "${1:-}" = "remove" ]; then
  systemctl disable --now lrp-collector.timer lrp-cycle.timer 2>/dev/null || true
  systemctl disable --now lrp-webapp.service lrp-loadgen.service 2>/dev/null || true
  rm -f "$UNIT_DIR"/lrp-collector.* "$UNIT_DIR"/lrp-cycle.* \
        "$UNIT_DIR"/lrp-webapp.service "$UNIT_DIR"/lrp-loadgen.service "$SUDOERS_FILE"
  systemctl daemon-reload
  echo "Removed all lrp units and the sudo rule."
  exit 0
fi

for cmd in stress-ng ab curl python3 tar flock visudo; do
  command -v "$cmd" > /dev/null || {
    echo "Missing: $cmd (sudo apt install -y stress-ng apache2-utils curl python3 util-linux sudo)" >&2
    exit 1
  }
done
SYSTEMCTL="$(command -v systemctl)"

chmod +x "$PROJECT_DIR"/scripts/*.sh
sudo -u "$RUN_USER" mkdir -p "$PROJECT_DIR/data" "$PROJECT_DIR/logs" "$PROJECT_DIR/tmp_test"

# ---------------------------------------------------------------- collector
cat > "$UNIT_DIR/lrp-collector.service" <<EOF
[Unit]
Description=Collect system metrics

[Service]
Type=oneshot
User=$RUN_USER
ExecStart=$PROJECT_DIR/scripts/collect_metrics.sh
EOF

cat > "$UNIT_DIR/lrp-collector.timer" <<EOF
[Unit]
Description=Run the metrics collector every minute

[Timer]
OnCalendar=minutely
AccuracySec=1s

[Install]
WantedBy=timers.target
EOF

# ---------------------------------------------------------------- prediction and remediation cycle
# Runs 30 s after the collector, so the newest row is always there. Slightly higher
# priority and lower OOM score than normal, so the monitor keeps working under load.
cat > "$UNIT_DIR/lrp-cycle.service" <<EOF
[Unit]
Description=Predict resource usage and remediate problems (one cycle)
After=lrp-collector.service

[Service]
Type=oneshot
User=$RUN_USER
WorkingDirectory=$PROJECT_DIR
ExecStart=/bin/bash $PROJECT_DIR/scripts/run_cycle.sh
TimeoutStartSec=5min
Nice=-5
OOMScoreAdjust=-500
EOF

cat > "$UNIT_DIR/lrp-cycle.timer" <<EOF
[Unit]
Description=Run the prediction and remediation cycle every minute

[Timer]
OnCalendar=*:*:30
AccuracySec=1s

[Install]
WantedBy=timers.target
EOF

# ---------------------------------------------------------------- test workloads
cat > "$UNIT_DIR/lrp-webapp.service" <<EOF
[Unit]
Description=Test web app (controlled test service)
After=network.target

[Service]
User=$RUN_USER
ExecStart=/usr/bin/python3 $PROJECT_DIR/workloads/webapp.py
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF

cat > "$UNIT_DIR/lrp-loadgen.service" <<EOF
[Unit]
Description=Random load generator, one event at a time
After=lrp-webapp.service

[Service]
User=$RUN_USER
ExecStart=$PROJECT_DIR/scripts/generate_load.sh
Restart=always
RestartSec=5
OOMScoreAdjust=500

[Install]
WantedBy=multi-user.target
EOF

# ---------------------------------------------------------------- sudo rule
# The cycle runs as $RUN_USER, not root. This rule allows exactly one root command,
# restarting the test web app, and nothing else. It is checked with visudo before
# it is put in place, because a broken sudoers file can lock sudo for everyone.
tmp_rule="$(mktemp)"
cat > "$tmp_rule" <<EOF
# Installed by linux-resource-predictor/scripts/install_services.sh
# Lets the remediation cycle restart the test web app, nothing else.
$RUN_USER ALL=(root) NOPASSWD: $SYSTEMCTL restart lrp-webapp, $SYSTEMCTL restart lrp-webapp.service
EOF
if visudo -cf "$tmp_rule" > /dev/null; then
  install -m 0440 -o root -g root "$tmp_rule" "$SUDOERS_FILE"
  rm -f "$tmp_rule"
else
  rm -f "$tmp_rule"
  echo "The sudo rule did not pass visudo, not installed." >&2
  exit 1
fi

# ---------------------------------------------------------------- start everything
systemctl daemon-reload
systemctl enable lrp-collector.timer lrp-cycle.timer lrp-webapp.service lrp-loadgen.service
systemctl restart lrp-collector.timer lrp-cycle.timer lrp-webapp.service lrp-loadgen.service

echo "Installed. Active timers:"
systemctl list-timers 'lrp-*' --no-pager

# ---------------------------------------------------------------- warnings
[ -x "$PROJECT_DIR/venv/bin/python3" ] ||
  echo "WARNING: no venv at $PROJECT_DIR/venv, the cycle will fall back to the system python3."
[ -f "$PROJECT_DIR/models/predictor.joblib" ] ||
  echo "WARNING: models/predictor.joblib is missing: run notebooks/train_model.ipynb first."
if grep -q '^DRY_RUN=1' "$PROJECT_DIR/config/thresholds.conf"; then
  echo "Note: DRY_RUN=1 in config/thresholds.conf, actions are only logged, not performed."
fi
