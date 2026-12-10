#!/usr/bin/env python3
"""augment.py: inject labeled synthetic load events into the real measurements.

Reads   data/metrics.csv            real measurements (never modified)
        logs/load_events.log        where the real load events were
Writes  data/metrics_augmented.csv  all real rows, some of them with injected load,
                                    plus columns `injected` (0/1) and `injected_event`
        data/injected_events.csv    one line per injected event

Why: four of the eight load generator events (cpu_ramp, mem_ramp, mixed, burst)
exited after less than 3 seconds because stress-ng failed under systemd, so the
real data never gets close to the alert thresholds. Each injected event is added
on top of the real values of its rows, so the background noise stays real.

- Memory leaks grow at speeds measured from the 51 real leaks in the data.
- Most events go into quiet periods; a share of them (OVERLAP_SHARE) is placed
  on top of real activity (a leak during a backup, for example), because real
  servers do several things at once.
- A row is marked injected=1 if ANY of its values differs from the real measurement.

The training notebook also calls augment() with other seeds to create extra
training examples; those copies are used for training only, never for testing.

Usage: python src/augment.py [--seed 42] [--every 45]
"""
import argparse
import re
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
CSV_IN = ROOT / "data" / "metrics.csv"
LOG = ROOT / "logs" / "load_events.log"
CSV_OUT = ROOT / "data" / "metrics_augmented.csv"
EVENTS_OUT = ROOT / "data" / "injected_events.csv"

GAP_MIN = 3          # a gap longer than this (minutes) starts a new segment
CORES = 2            # the VM looks like 2 cores (gzip on one core shows about 50% CPU)
TAIL = 20            # rows after an event where the load averages are still decaying
PRE_FREE = 3         # quiet rows required before an event
POST_FREE = 5        # rows after the tail kept free of other injected events
SEG_WARMUP = 15      # never inject in the first rows of a segment (boot noise)
OVERLAP_SHARE = 0.25 # share of events allowed on top of real activity
# Per-minute decay of the kernel load averages (1, 5 and 15 minute windows)
LOAD_DECAY = {"load1": np.exp(-1 / 1), "load5": np.exp(-1 / 5), "load15": np.exp(-1 / 15)}

KINDS = ["leak", "cpu_hog", "web_overload", "cpu_spike", "disk_fill"]
WEIGHTS = [0.30, 0.20, 0.15, 0.10, 0.25]


# ---------------------------------------------------------------- real data

def load_real():
    df = pd.read_csv(CSV_IN)
    df["timestamp"] = pd.to_datetime(df["timestamp"])
    df = df.drop_duplicates("timestamp").sort_values("timestamp").reset_index(drop=True)
    gap = df["timestamp"].diff().dt.total_seconds() / 60
    df["segment"] = (gap.isna() | (gap > GAP_MIN)).cumsum()
    return df


def real_event_windows():
    """(name, start, end) of every real load event in the load generator diary."""
    pat = re.compile(r"^(\S+ \S+) (START|END) (\w+)")
    windows, open_ev = [], None
    for line in LOG.read_text().splitlines():
        m = pat.match(line.strip())
        if not m:
            continue
        ts, kind, name = pd.Timestamp(m.group(1)), m.group(2), m.group(3)
        if kind == "START":
            open_ev = (name, ts)
        elif open_ev and open_ev[0] == name:
            windows.append((name, open_ev[1], ts))
            open_ev = None
    return windows


def busy_mask(df):
    """True for rows that are not quiet: real events that ran, their cool-down, real spikes.

    Events that lasted under 10 s (the broken cpu_ramp, mem_ramp, mixed, burst)
    created no load, so their minutes count as quiet.
    """
    busy = np.zeros(len(df), dtype=bool)
    ts = df["timestamp"]
    for _, start, end in real_event_windows():
        if (end - start).total_seconds() < 10:
            continue
        busy |= ((ts >= start - pd.Timedelta(minutes=1)) &
                 (ts <= end + pd.Timedelta(minutes=3))).to_numpy()
    busy |= (df["cpu_percent"] > 40).to_numpy()
    busy |= (df["ram_percent"] > 30).to_numpy()   # tails of real leaks
    return busy


def real_leak_rates(df):
    """RAM growth speed (points per minute) of each real leak, from start to peak."""
    rates = []
    for name, start, end in real_event_windows():
        if name != "leak":
            continue
        win = df[(df["timestamp"] >= start) & (df["timestamp"] <= end + pd.Timedelta(minutes=1))]
        before = df[(df["timestamp"] < start) & (df["timestamp"] >= start - pd.Timedelta(minutes=5))]
        if len(win) < 3 or before.empty:
            continue
        rise = win["ram_percent"].max() - before["ram_percent"].median()
        minutes = (win.loc[win["ram_percent"].idxmax(), "timestamp"] - start).total_seconds() / 60
        if minutes >= 2 and rise >= 5:
            rates.append(rise / minutes)
    return np.array(rates)


# ---------------------------------------------------------------- event shapes
# Each builder returns a dict of per-row arrays (length = event rows):
#   cpu_frac   extra CPU as a fraction of the idle part (0..1)
#   ram_shape  0..1 curve, scaled to (ram_peak - baseline)
#   disk_shape 0..1 curve, scaled to (disk_peak - baseline)
#   iowait_add extra iowait points
#   runnable   extra runnable processes (feeds the load averages)
#   procs_add  extra processes in `ps -e`

def _empty(n):
    z = np.zeros(n)
    return {"cpu_frac": z.copy(), "ram_shape": z.copy(), "disk_shape": z.copy(),
            "iowait_add": z.copy(), "runnable": z.copy(), "procs_add": z.copy()}


def leak(rng, ctx):
    """Memory leak: RAM grows at a real leak's speed, holds, then the process exits."""
    big = rng.random() < 0.65
    peak = rng.uniform(84, 94) if big else rng.uniform(55, 78)
    rate = rng.choice(ctx["leak_rates"]) * rng.uniform(0.8, 1.5)   # points per minute
    ramp = int(np.clip(round((peak - ctx["ram_base"]) / rate), 5, 25))
    hold = rng.integers(2, 6)
    n = ramp + hold
    ev = _empty(n)
    p = rng.uniform(0.8, 1.3)                                       # slightly curved growth
    ev["ram_shape"] = np.concatenate([(np.arange(1, ramp + 1) / ramp) ** p, np.ones(hold)])
    ev["cpu_frac"] = rng.uniform(0.02, 0.06, n)
    ev["runnable"] += 0.1
    ev["procs_add"] += 1
    ev["ram_peak"] = peak
    ev["top_mem"] = "python3"
    return ev


def cpu_hog(rng, ctx):
    """Runaway job: CPU climbs in 3 to 5 steps of 2 to 4 minutes, then holds high."""
    steps = rng.integers(3, 6)
    peak = rng.uniform(0.88, 1.0) if rng.random() < 0.7 else rng.uniform(0.60, 0.80)
    start = rng.uniform(0.25, 0.45)
    cum = np.cumsum(rng.uniform(0.10, 0.25, steps - 1))
    levels = np.concatenate([[start], start + (peak - start) * cum / cum[-1]])
    rows = np.concatenate([np.full(rng.integers(2, 5), lv) for lv in levels]
                          + [np.full(rng.integers(2, 7), peak)])
    ev = _empty(len(rows))
    ev["cpu_frac"] = np.clip(rows + rng.normal(0, 0.03, len(rows)), 0, 1)
    ev["runnable"] = ev["cpu_frac"] * CORES
    ev["procs_add"] += 2
    ev["top_cpu"] = "cpu_hog"
    return ev


def web_overload(rng, ctx):
    """Traffic to the web app grows slowly for 8 to 15 minutes, then stays high."""
    ramp, hold = rng.integers(8, 16), rng.integers(2, 6)
    n = ramp + hold
    lo, hi = rng.uniform(0.15, 0.30), rng.uniform(0.70, 0.95)
    s = np.concatenate([(np.arange(1, ramp + 1) / ramp) ** rng.uniform(1.0, 2.0), np.ones(hold)])
    ev = _empty(n)
    ev["cpu_frac"] = np.clip(lo + (hi - lo) * s + rng.normal(0, 0.04, n), 0, 1)
    ev["runnable"] = ev["cpu_frac"] * CORES
    ev["ram_shape"] = s
    ev["ram_peak_add"] = rng.uniform(0.5, 2.0)   # threads and buffers, small
    ev["procs_add"] += 1
    ev["top_cpu"] = "python3"
    return ev


def cpu_spike(rng, ctx):
    """Sudden full CPU for 2 to 4 minutes with no warning (should be hard to predict)."""
    n = rng.integers(2, 5)
    ev = _empty(n)
    ev["cpu_frac"] = rng.uniform(0.92, 1.0, n)
    ev["runnable"] = ev["cpu_frac"] * CORES
    ev["procs_add"] += 2
    ev["top_cpu"] = "burst"
    return ev


def disk_fill(rng, ctx):
    """Temp files grow for 8 to 20 minutes, then the job deletes them."""
    ramp, hold = rng.integers(8, 21), rng.integers(2, 6)
    n = ramp + hold
    steps = np.cumsum(rng.uniform(0.5, 1.5, ramp))     # uneven write speed
    ev = _empty(n)
    ev["disk_shape"] = np.concatenate([steps / steps[-1], np.ones(hold)])
    ev["iowait_add"] = np.concatenate([rng.uniform(3, 20, ramp), rng.uniform(0, 3, hold)])
    ev["cpu_frac"] = np.concatenate([rng.uniform(0.05, 0.15, ramp), rng.uniform(0, 0.03, hold)])
    ev["runnable"] += 1.0                               # writer in D state counts as load
    ev["procs_add"] += 1
    big = rng.random() < 0.7
    ev["disk_peak"] = rng.uniform(88, 96) if big else rng.uniform(62, 80)
    ev["top_cpu"] = "dd"
    return ev


BUILDERS = {"leak": leak, "cpu_hog": cpu_hog, "web_overload": web_overload,
            "cpu_spike": cpu_spike, "disk_fill": disk_fill}


# ---------------------------------------------------------------- injection

def apply_event(df, start, kind, ev, rng):
    n = len(ev["cpu_frac"])
    idx = np.arange(start, start + n)
    tail_idx = np.arange(start, start + n + TAIL)
    before = df.iloc[max(0, start - 5):start]

    # CPU: fill part of the idle share, plus sampling noise (the collector samples 1 s)
    cpu = df.loc[idx, "cpu_percent"].to_numpy()
    new_cpu = cpu + (100 - cpu) * ev["cpu_frac"] + rng.normal(0, 1.0, n)
    df.loc[idx, "cpu_percent"] = np.clip(new_cpu, 0, 100).round(1)

    # RAM
    ram_base = before["ram_percent"].median()
    if "ram_peak" in ev:
        ram_add = max(ev["ram_peak"] - ram_base, 0) * ev["ram_shape"]
    else:
        ram_add = ev.get("ram_peak_add", 0.0) * ev["ram_shape"]
    if np.any(ram_add):
        ram = df.loc[idx, "ram_percent"].to_numpy()
        df.loc[idx, "ram_percent"] = np.clip(ram + ram_add + rng.normal(0, 0.25, n), 0, 97.5).round(1)

    # Disk (integer percent, never shrinks while the files grow)
    if "disk_peak" in ev:
        disk_base = before["disk_percent"].median()
        target = np.round(disk_base + (ev["disk_peak"] - disk_base) * ev["disk_shape"])
        real = df.loc[idx, "disk_percent"].to_numpy()
        df.loc[idx, "disk_percent"] = np.maximum.accumulate(np.maximum(real, target)).astype(int)

    # iowait, kept so that cpu + iowait <= 100
    if np.any(ev["iowait_add"]):
        io = df.loc[idx, "iowait_percent"].to_numpy() + ev["iowait_add"]
        io = np.minimum(io, 100 - df.loc[idx, "cpu_percent"].to_numpy())
        df.loc[idx, "iowait_percent"] = np.clip(io, 0, 100).round(1)

    # Load averages: exponential moving averages of the extra runnable processes,
    # continued into a tail after the event and tapered to zero at its end
    runnable = np.concatenate([ev["runnable"], np.zeros(TAIL)])
    taper = np.concatenate([np.ones(n), 1 - (np.arange(1, TAIL + 1) / TAIL) ** 2])
    for col, f in LOAD_DECAY.items():
        extra, out = 0.0, []
        for r in runnable:
            extra = extra * f + r * (1 - f)
            out.append(extra)
        add = np.array(out) * taper
        df.loc[tail_idx, col] = (df.loc[tail_idx, col].to_numpy() + add).round(2)

    df.loc[idx, "process_count"] = (df.loc[idx, "process_count"] + ev["procs_add"]).astype(int)

    # Informational process columns (not model features)
    if "top_cpu" in ev:
        pct = (ev["cpu_frac"] * CORES * 100 * 0.9).round(1)
        win = pct > df.loc[idx, "top_cpu_pct"].to_numpy()
        df.loc[idx[win], "top_cpu_proc"] = ev["top_cpu"]
        df.loc[idx[win], "top_cpu_pct"] = pct[win]
    if "top_mem" in ev:
        pct = (ram_add + 0.5).round(1)
        win = pct > df.loc[idx, "top_mem_pct"].to_numpy()
        df.loc[idx[win], "top_mem_proc"] = ev["top_mem"]
        df.loc[idx[win], "top_mem_pct"] = pct[win]

    df.loc[tail_idx, "injected_event"] = kind
    ev_rows = df.loc[idx]
    return {
        "event": kind,
        "start": ev_rows["timestamp"].iloc[0],
        "end": ev_rows["timestamp"].iloc[-1],
        "rows": n,
        "peak_cpu": ev_rows["cpu_percent"].max(),
        "peak_ram": ev_rows["ram_percent"].max(),
        "peak_disk": ev_rows["disk_percent"].max(),
    }


def augment(real, seed=42, every=45, overlap_share=OVERLAP_SHARE):
    """Return (augmented copy of `real`, table of injected events).

    `real` is the output of load_real(). The same seed always gives the same result.
    """
    rng = np.random.default_rng(seed)
    df = real.copy()
    df["injected_event"] = ""
    busy = busy_mask(df)
    seg = df["segment"].to_numpy()
    seg_start = df.groupby("segment").cumcount().to_numpy()   # position inside segment
    taken = np.zeros(len(df), dtype=bool)
    ctx = {"leak_rates": real_leak_rates(real),
           "ram_base": float(real.loc[~busy, "ram_percent"].median())}

    # Draw all events first (exact mix), then place the longest ones first:
    # long events need long quiet stretches, short spikes fit in what is left
    n_target = int((~busy).sum() / every)
    planned = []
    for kind, w in zip(KINDS, WEIGHTS):
        planned += [(kind, BUILDERS[kind](rng, ctx)) for _ in range(round(n_target * w))]
    planned.sort(key=lambda p: -len(p[1]["cpu_frac"]))

    events = []
    for kind, ev in planned:
        n = len(ev["cpu_frac"])
        overlap = rng.random() < overlap_share
        for start in rng.permutation(len(df)):
            lo, hi = start - PRE_FREE, start + n + TAIL + POST_FREE
            if lo < 0 or hi > len(df) or seg[lo] != seg[hi - 1] or seg_start[start] < SEG_WARMUP:
                continue
            if taken[lo:hi].any():
                continue
            # normally the event needs quiet rows; overlap events may sit on real activity
            if not overlap and busy[lo:start + n + 2].any():
                continue
            info = apply_event(df, start, kind, ev, rng)
            info["on_real_activity"] = bool(busy[start:start + n].any())
            events.append(info)
            taken[lo:hi] = True
            break

    # injected = any value differs from the real measurement
    value_cols = [c for c in real.columns if c not in ("timestamp", "segment")]
    changed = (df[value_cols].astype(str) != real[value_cols].astype(str)).any(axis=1)
    df["injected"] = changed.astype(int)
    df.loc[df["injected"] == 0, "injected_event"] = ""
    ev_df = pd.DataFrame(events).sort_values("start").reset_index(drop=True)
    return df, ev_df


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--seed", type=int, default=42, help="random seed (same seed, same file)")
    ap.add_argument("--every", type=float, default=45,
                    help="one injected event per this many quiet minutes (default 45)")
    args = ap.parse_args()

    real = load_real()
    rates = real_leak_rates(real)
    print(f"real leaks measured: {len(rates)}, RAM growth {np.median(rates):.1f} points/min "
          f"(range {rates.min():.1f} to {rates.max():.1f})")
    df, ev_df = augment(real, seed=args.seed, every=args.every)

    out = df.drop(columns="segment")
    out["timestamp"] = out["timestamp"].dt.strftime("%Y-%m-%d %H:%M:%S")
    out.to_csv(CSV_OUT, index=False)
    ev_df.to_csv(EVENTS_OUT, index=False)

    print(f"real rows: {len(real)}, injected events: {len(ev_df)} "
          f"({ev_df['on_real_activity'].sum()} on top of real activity), "
          f"injected rows: {df['injected'].sum()} ({df['injected'].mean():.0%})")
    print(ev_df["event"].value_counts().to_string())
    print("\nshare of rows above alert levels   real   augmented")
    for col, lim in [("cpu_percent", 85), ("ram_percent", 85), ("disk_percent", 90)]:
        print(f"  {col:13s} > {lim:3d}           {(real[col] > lim).mean():6.1%}   {(df[col] > lim).mean():8.1%}")
    print(f"\nwrote {CSV_OUT.relative_to(ROOT)} and {EVENTS_OUT.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
