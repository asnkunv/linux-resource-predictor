#!/usr/bin/env python3
"""predict.py: predict CPU, RAM and disk usage 5 minutes ahead from the latest metrics.

Uses models/predictor.joblib (created by notebooks/train_model.ipynb) and prints
KEY=VALUE lines that a Bash script can load with:  eval "$(python3 src/predict.py)"

    STATUS=ok
    TIMESTAMP="2026-11-12 16:05:02"
    RAM_NOW=62.7        current value (percent)
    RAM_PRED=74.1       predicted value in 5 minutes
    RAM_RISK=0.912      probability of reaching the threshold within 5 minutes
    RAM_ALERT=1         1 if RAM_RISK >= the alert cut-off and RAM is still below the threshold
    RAM_HIGH_NOW=0      1 if RAM is already at or above the threshold
    ... the same for CPU and DISK ...
    ALERT=1             1 if any resource raised an alert
    HIGH_NOW=0          1 if any resource is already at or above its threshold
    TOP_CPU_PROC=...    busiest processes in the newest row (from the collector)

STATUS is one of:
    ok                     prediction made (exit code 0)
    insufficient_history   the current segment has fewer than 15 minutes of rows (exit code 2)
    stale                  the newest row is more than 3 minutes old: is the collector running? (exit code 2)
Other errors exit with code 1.

Usage:
    python3 src/predict.py                              live: latest rows of data/metrics.csv
    python3 src/predict.py --at "2026-11-12 16:05"      replay: predict as if it were that time
    python3 src/predict.py --data data/metrics_augmented.csv --at "2026-11-12 16:05"
"""
import argparse
import shlex
import sys
from datetime import datetime
from pathlib import Path

import joblib
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
from features import ROOT, TARGETS, build_features, load_metrics  # noqa: E402

MODEL = ROOT / "models" / "predictor.joblib"
NAMES = {"cpu_percent": "CPU", "ram_percent": "RAM", "disk_percent": "DISK"}
STALE_MIN = 3


def emit(**pairs):
    # shlex.quote makes every value safe for Bash `eval`, whatever characters it contains
    for key, val in pairs.items():
        print(f"{key}={shlex.quote(str(val))}")


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--data", default=str(ROOT / "data" / "metrics.csv"))
    ap.add_argument("--at", help="replay mode: use only rows up to this time")
    args = ap.parse_args()

    bundle = joblib.load(MODEL)
    thr, horizon = bundle["thresholds"], bundle["horizon"]

    df = load_metrics(args.data)
    if args.at:
        df = df[df["timestamp"] <= pd.Timestamp(args.at)]
    if df.empty:
        emit(STATUS="insufficient_history")
        return 2
    last_ts = df["timestamp"].iloc[-1]
    if not args.at and (datetime.now() - last_ts).total_seconds() > STALE_MIN * 60:
        emit(STATUS="stale", TIMESTAMP=f"{last_ts:%Y-%m-%d %H:%M:%S}")
        return 2

    seg = df[df["segment"] == df["segment"].iloc[-1]].reset_index(drop=True)
    X = build_features(seg, thr).iloc[[-1]][bundle["features"]]
    if X.isna().any(axis=1).iloc[0]:
        emit(STATUS="insufficient_history", TIMESTAMP=f"{last_ts:%Y-%m-%d %H:%M:%S}",
             ROWS_IN_SEGMENT=len(seg), ROWS_NEEDED=bundle["history"])
        return 2

    out = {"STATUS": "ok", "TIMESTAMP": f"{last_ts:%Y-%m-%d %H:%M:%S}", "HORIZON_MIN": horizon}
    any_alert = any_high = 0
    for col in TARGETS:
        name = NAMES[col]
        now = float(seg[col].iloc[-1])
        pred = min(max(now + float(bundle["regressors"][col].predict(X)[0]), 0.0), 100.0)
        risk = float(bundle["classifiers"][col].predict_proba(X)[0, 1])
        high_now = int(now >= thr[col])
        alert = int(not high_now and risk >= bundle["cutoffs"][col])
        any_alert |= alert
        any_high |= high_now
        out.update({f"{name}_NOW": f"{now:.1f}", f"{name}_PRED": f"{pred:.1f}",
                    f"{name}_RISK": f"{risk:.3f}", f"{name}_ALERT": alert,
                    f"{name}_HIGH_NOW": high_now, f"{name}_THRESHOLD": f"{thr[col]:.0f}"})
    out.update({"ALERT": any_alert, "HIGH_NOW": any_high})
    # busiest processes in the newest row (informational, used by replay mode)
    last = seg.iloc[-1]
    out.update({"TOP_CPU_PROC": last.get("top_cpu_proc", ""), "TOP_CPU_PCT": last.get("top_cpu_pct", ""),
                "TOP_MEM_PROC": last.get("top_mem_proc", ""), "TOP_MEM_PCT": last.get("top_mem_pct", "")})
    emit(**out)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:  # noqa: BLE001  (one clear line for the calling Bash script)
        emit(STATUS="error", ERROR=f"{type(exc).__name__}: {exc}")
        sys.exit(1)
