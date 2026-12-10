"""features.py: data loading, features and targets shared by the notebook and predict.py.

Features are built inside continuous segments only. A gap of more than
GAP_MIN minutes (VM off, laptop asleep) starts a new segment, and no lag,
rolling window or target ever reaches across a gap.
"""
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
GAP_MIN = 3        # minutes; a longer gap starts a new segment
HORIZON = 5        # predict this many rows (minutes) ahead
HISTORY = 15       # rows of history one prediction needs (longest rolling window)
MAX_MINUTES = 60   # cap for "minutes until threshold" (also used for "not rising")
TARGETS = ["cpu_percent", "ram_percent", "disk_percent"]
THRESHOLD_KEYS = {"cpu_percent": "CPU_THRESHOLD", "ram_percent": "RAM_THRESHOLD",
                  "disk_percent": "DISK_THRESHOLD"}
NUMERIC = ["cpu_percent", "iowait_percent", "ram_percent", "swap_percent", "disk_percent",
           "load1", "load5", "load15", "process_count"]


# ---------------------------------------------------------------- config

def read_config(path=ROOT / "config" / "thresholds.conf"):
    """Read a Bash-style KEY=VALUE file into a dict of strings."""
    values = {}
    for line in Path(path).read_text().splitlines():
        line = line.split("#", 1)[0].strip()
        if "=" in line:
            key, val = line.split("=", 1)
            values[key.strip()] = val.strip().strip('"')
    return values


def thresholds(path=ROOT / "config" / "thresholds.conf"):
    """{target column: threshold in percent}"""
    conf = read_config(path)
    return {col: float(conf[key]) for col, key in THRESHOLD_KEYS.items()}


# ---------------------------------------------------------------- loading

def clean_metrics(df):
    """Fix types, drop broken rows, sort, and number the continuous segments."""
    df = df.copy()
    df["timestamp"] = pd.to_datetime(df["timestamp"], errors="coerce")
    for c in NUMERIC:
        df[c] = pd.to_numeric(df[c], errors="coerce")
    df = df.dropna(subset=["timestamp"] + NUMERIC)
    df = df.drop_duplicates("timestamp").sort_values("timestamp").reset_index(drop=True)
    if "injected" not in df:
        df["injected"] = 0
    if "injected_event" not in df:
        df["injected_event"] = ""
    df["injected_event"] = df["injected_event"].fillna("").astype(str)
    gap = df["timestamp"].diff().dt.total_seconds() / 60
    df["segment"] = (gap.isna() | (gap > GAP_MIN)).cumsum()
    return df


def load_metrics(path):
    return clean_metrics(pd.read_csv(path, on_bad_lines="skip"))


# ---------------------------------------------------------------- features

def _slope_weights(n):
    """Weights that turn n equally spaced points into their least-squares slope."""
    i = np.arange(n) - (n - 1) / 2
    return i / (i ** 2).sum()


def build_features(df, thr):
    """One feature row per metrics row; NaN where the segment has too little history.

    thr: {target column: threshold}, used for the headroom and time-to-threshold features.
    """
    g = df.groupby("segment")
    f = pd.DataFrame(index=df.index)
    for c in TARGETS:
        f[c] = df[c]
        for lag in range(1, 6):
            f[f"{c}_lag{lag}"] = g[c].shift(lag)
        f[f"{c}_d1"] = df[c] - f[f"{c}_lag1"]
        f[f"{c}_d5"] = df[c] - f[f"{c}_lag5"]
        for w in (5, HISTORY):
            f[f"{c}_mean{w}"] = g[c].transform(lambda s, w=w: s.rolling(w).mean())
            f[f"{c}_max{w}"] = g[c].transform(lambda s, w=w: s.rolling(w).max())
            f[f"{c}_std{w}"] = g[c].transform(lambda s, w=w: s.rolling(w).std())
        # trend: least-squares slope over the last 5 and 10 minutes (points per minute)
        for w in (5, 10):
            wts = _slope_weights(w)
            f[f"{c}_slope{w}"] = g[c].transform(
                lambda s, w=w, wts=wts: s.rolling(w).apply(lambda y: wts @ y, raw=True))
        f[f"{c}_accel"] = f[f"{c}_slope5"] - f[f"{c}_slope10"]    # speeding up: positive
        # how far from the threshold, and when it would be reached at the current speed
        headroom = thr[c] - df[c]
        f[f"{c}_headroom"] = headroom
        slope = f[f"{c}_slope5"]
        minutes = np.where(headroom <= 0, 0.0,
                           np.where(slope > 0.05, headroom / slope.where(slope > 0.05), MAX_MINUTES))
        f[f"{c}_minutes_to_threshold"] = pd.Series(np.clip(minutes, 0, MAX_MINUTES),
                                                   index=df.index).where(slope.notna())
    f["iowait_percent"] = df["iowait_percent"]
    f["iowait_mean5"] = g["iowait_percent"].transform(lambda s: s.rolling(5).mean())
    for c in ["load1", "load5", "load15", "process_count"]:
        f[c] = df[c]
    f["load_trend"] = df["load1"] - df["load15"]       # rising load: positive
    f["load_short_trend"] = df["load1"] - df["load5"]
    f["process_d5"] = df["process_count"] - g["process_count"].shift(5)
    return f


# ---------------------------------------------------------------- targets

def add_targets(df, thr):
    """Targets, all inside the same segment:

    {c}_future  value HORIZON rows later                       (regression)
    {c}_max5    highest value in the next HORIZON rows
    {c}_cross   1 if {c}_max5 reaches the threshold, else 0     (classification)
    """
    g = df.groupby("segment")
    for c in TARGETS:
        df[f"{c}_future"] = g[c].shift(-HORIZON)
        df[f"{c}_max5"] = g[c].transform(
            lambda s: s[::-1].rolling(HORIZON, min_periods=HORIZON).max()[::-1].shift(-1))
        df[f"{c}_cross"] = (df[f"{c}_max5"] >= thr[c]).astype(float).where(df[f"{c}_max5"].notna())
    return df
