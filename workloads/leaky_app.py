#!/usr/bin/env python3
"""Slow memory leak simulator: grows memory step by step, holds, then exits.

Default (used by generate_load.sh): grows for 5 to 8 minutes up to 20 to 40% of
the memory that was available at start, holds 30 s, exits.

Demo mode: grow until total RAM usage reaches a target, to trigger an alert:
    python3 workloads/leaky_app.py --peak 90 --minutes 8
Without swap, very high targets can wake the kernel's OOM killer; 90 is safe on the VM.
"""
import argparse
import random
import time

INTERVAL_S = 10


def meminfo_mb(key):
    with open("/proc/meminfo") as f:
        for line in f:
            if line.startswith(key + ":"):
                return int(line.split()[1]) // 1024
    return 1000


ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
ap.add_argument("--peak", type=float, help="target total RAM usage in percent (demo mode)")
ap.add_argument("--minutes", type=float, help="how long to grow (default: random 5 to 8)")
ap.add_argument("--hold", type=float, default=30, help="seconds to hold at the peak (default 30)")
args = ap.parse_args()

duration_s = (args.minutes if args.minutes else random.randint(5, 8)) * 60
steps = max(1, int(duration_s // INTERVAL_S))
if args.peak:
    total, available = meminfo_mb("MemTotal"), meminfo_mb("MemAvailable")
    used_now = total - available
    target_mb = max(0, int(total * min(args.peak, 95) / 100) - used_now)
    print(f"growing by {target_mb} MB over {duration_s / 60:.0f} min "
          f"(RAM {used_now * 100 / total:.0f}% -> about {min(args.peak, 95):.0f}%)", flush=True)
else:
    target_mb = int(meminfo_mb("MemAvailable") * random.uniform(0.20, 0.40))
step_mb = max(1, target_mb // steps)

hog = []
for _ in range(steps):
    hog.append(bytearray(b"x") * (step_mb * 1024 * 1024))  # filled, so it really uses RAM
    time.sleep(INTERVAL_S)

time.sleep(args.hold)
