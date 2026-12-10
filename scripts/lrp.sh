#!/usr/bin/env bash
# lrp.sh: open the live dashboard and menu of the Linux Resource Predictor.
#
# Usage:  ./scripts/lrp.sh           live dashboard, q to quit
#         ./scripts/lrp.sh --once    print one frame as plain text and exit
#
# Tip: make it a command you can type from anywhere:
#   echo "alias lrp='$HOME/projects/linux-resource-predictor/scripts/lrp.sh'" >> ~/.bashrc

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
if [ -x "$PROJECT_DIR/venv/bin/python3" ]; then
  PYTHON="$PROJECT_DIR/venv/bin/python3"
else
  PYTHON="python3"
fi
exec "$PYTHON" "$PROJECT_DIR/src/dashboard.py" "$@"
