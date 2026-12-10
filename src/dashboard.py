#!/usr/bin/env python3
"""dashboard.py: live terminal dashboard and menu for the Linux Resource Predictor.

Start it with ./scripts/lrp.sh (or python3 src/dashboard.py). One screen that
redraws itself in place every 2 seconds:

  - services       status of the collector, the cycle, the web app and the load generator
  - now            CPU, RAM and disk usage read straight from the kernel (/proc, statvfs)
  - in 5 min       the forecast and alert of the latest prediction cycle (logs/predictions.log)
  - last 30 min    sparklines from data/metrics.csv
  - actions        the latest lines of logs/actions.log

Keys:  r run a cycle now     d dry-run on/off     t test loads     s services
       l action log          q quit

Plain text, no curses:  python3 src/dashboard.py --once   (prints one frame and exits)
"""
import argparse
import curses
import locale
import os
import re
import socket
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from features import ROOT, read_config  # noqa: E402

CONF = ROOT / "config" / "thresholds.conf"
METRICS = ROOT / "data" / "metrics.csv"
PREDICTIONS = ROOT / "logs" / "predictions.log"
ACTIONS = ROOT / "logs" / "actions.log"
TMP_DIR = ROOT / "tmp_test"
RUN_CYCLE = ROOT / "scripts" / "run_cycle.sh"
LEAKY_APP = ROOT / "workloads" / "leaky_app.py"

REFRESH_S = 2            # live values
SERVICES_EVERY_S = 5     # systemctl is-active
FRESH_S = 150            # a forecast older than this is shown as outdated
RESOURCES = [("CPU", "cpu", "cpu_percent"), ("RAM", "ram", "ram_percent"),
             ("Disk", "disk", "disk_percent")]
UNITS = [("collector", "lrp-collector.timer"), ("cycle", "lrp-cycle.timer"),
         ("webapp", "lrp-webapp.service"), ("loadgen", "lrp-loadgen.service")]

UNICODE = "utf" in (locale.getpreferredencoding(False) or "").lower()
FULL, EMPTY, MARK = ("█", "░", "│") if UNICODE else ("#", ".", "|")
SPARK = " ▁▂▃▄▅▆▇█" if UNICODE else " .:-=+*#%"
ARROW, DOT_ON, DOT_OFF, RULE = ("→", "●", "○", "─") if UNICODE else ("->", "*", "o", "-")


# ====================================================================== data

def tail_lines(path, n, block=16384):
    """Last n lines of a text file, without reading the whole file."""
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - block * max(1, n // 100 + 1)))
            lines = f.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return []
    return [ln for ln in lines if ln.strip()][-n:]


def csv_rows(path, n):
    """Last n rows of a CSV file as dicts (the header is read from the first line)."""
    try:
        with open(path, encoding="utf-8") as f:
            header = f.readline().strip().split(",")
    except OSError:
        return []
    rows = []
    for line in tail_lines(path, n + 1):
        values = line.split(",")
        if values and values[0] != header[0] and len(values) == len(header):
            rows.append(dict(zip(header, values)))
    return rows[-n:]


def num(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


class Live:
    """Current usage straight from the kernel; falls back to the newest collected row."""

    def __init__(self):
        self.prev = self._cpu_counters()

    @staticmethod
    def _cpu_counters():
        try:
            with open("/proc/stat") as f:
                values = [int(v) for v in f.readline().split()[1:9]]
            return sum(values), values[3] + values[4]          # total, idle + iowait
        except (OSError, ValueError, IndexError):
            return None

    def read(self, fallback_row):
        out = {"source": "kernel"}
        cur = self._cpu_counters()
        if cur and self.prev and cur[0] > self.prev[0]:
            dt, di = cur[0] - self.prev[0], cur[1] - self.prev[1]
            out["cpu"] = (dt - di) * 100 / dt
        self.prev = cur or self.prev
        try:
            mem = {}
            with open("/proc/meminfo") as f:
                for line in f:
                    key, val = line.split(":", 1)
                    mem[key] = int(val.split()[0])
            out["ram"] = (mem["MemTotal"] - mem["MemAvailable"]) * 100 / mem["MemTotal"]
        except (OSError, KeyError, ValueError):
            pass
        try:
            st = os.statvfs("/")
            used = (st.f_blocks - st.f_bfree) * st.f_frsize
            avail = st.f_bavail * st.f_frsize
            out["disk"] = used * 100 / (used + avail)            # same formula as df
        except (AttributeError, OSError, ZeroDivisionError):
            pass
        if fallback_row:                                         # not on Linux: newest row
            for _, key, col in RESOURCES:
                if out.get(key) is None:
                    out[key] = num(fallback_row.get(col))
                    out["source"] = "last collected row"
        return out


def service_states():
    names = [u for _, u in UNITS]
    try:
        res = subprocess.run(["systemctl", "is-active", *names], capture_output=True,
                             text=True, timeout=3)
        states = res.stdout.split()
        return dict(zip(names, states)) if len(states) == len(names) else {}
    except (OSError, subprocess.SubprocessError):
        return {}


def parse_action(line):
    """A line of logs/actions.log as a dict (fields separated by ' | ')."""
    p = [s.strip() for s in line.split(" | ")]
    if len(p) < 10:
        return None
    return {"time": p[0], "res": p[1], "trigger": p[2], "action": p[3], "target": p[4],
            "result": p[5], "detail": p[6], "before": p[7], "after": p[8], "outcome": p[9]}


class State:
    """Everything shown on the screen, refreshed by update()."""

    def __init__(self):
        self.live = Live()
        self.services, self.services_at = {}, 0.0
        self.message, self.message_style = "Press a key: r, d, t, s, l or q.", "dim"
        self.cycle = None            # running Popen of run_cycle.sh
        self.loads = []              # test loads started from this dashboard
        self.update()

    def update(self):
        self.conf = read_config(CONF)
        self.thr = {k: float(self.conf.get(f"{k.upper()}_THRESHOLD", 90)) for _, k, _ in RESOURCES}
        self.dry = self.conf.get("DRY_RUN", "1") == "1"
        self.history = csv_rows(METRICS, 30)
        self.now = self.live.read(self.history[-1] if self.history else None)
        preds = csv_rows(PREDICTIONS, 1)
        self.pred = preds[-1] if preds else None
        self.pred_age = None
        if self.pred:
            try:
                ts = datetime.strptime(self.pred["timestamp"], "%Y-%m-%d %H:%M:%S")
                self.pred_age = (datetime.now() - ts).total_seconds()
            except (KeyError, ValueError):
                pass
        self.actions = [a for a in map(parse_action, tail_lines(ACTIONS, 200)) if a]
        if time.time() - self.services_at > SERVICES_EVERY_S:
            self.services, self.services_at = service_states(), time.time()
        self.loads = [p for p in self.loads if p.poll() is None]
        if self.cycle is not None and self.cycle.poll() is not None:
            self._cycle_finished()

    def say(self, text, style="normal"):
        self.message, self.message_style = text, style

    # ---------------------------------------------------------------- actions
    def run_cycle(self):
        if self.cycle is not None:
            self.say("A cycle is already running.", "warn")
            return
        self.cycle = subprocess.Popen(["bash", str(RUN_CYCLE)], cwd=ROOT, stdout=subprocess.PIPE,
                                      stderr=subprocess.STDOUT, text=True)
        self.say("Running a prediction cycle (a few seconds, longer if it acts)...", "warn")

    def _cycle_finished(self):
        lines = [ln.strip() for ln in self.cycle.stdout.read().splitlines() if ln.strip()]
        self.cycle = None
        important = [ln for ln in lines if ln.startswith("->") or "no prediction" in ln
                     or "warning" in ln or "cooldown" in ln or "skipping" in ln]
        if important:
            self.say("Cycle: " + "  ".join(important[-2:]), "warn")
        elif lines:
            self.say("Cycle done, nothing to do: all resources are fine.", "ok")
        else:
            self.say("Cycle finished without output.", "warn")

    def set_dry_run(self, on):
        text = CONF.read_text()
        text = re.sub(r"(?m)^DRY_RUN=\d", f"DRY_RUN={1 if on else 0}", text, count=1)
        CONF.write_text(text)
        self.update()
        self.say("Dry-run ON: actions are only logged." if on else
                 "LIVE: the next cycles really renice, stop processes and clean tmp_test/.",
                 "ok" if on else "bad")

    def start_leak(self):
        self.loads.append(subprocess.Popen(
            [sys.executable, str(LEAKY_APP), "--peak", "90", "--minutes", "6"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True))
        self.say("Started a memory leak: RAM grows to about 90% over 6 minutes.", "warn")

    def start_cpu(self):
        for _ in range(os.cpu_count() or 1):
            self.loads.append(subprocess.Popen(["timeout", "300", "yes"], stdout=subprocess.DEVNULL,
                                               stderr=subprocess.DEVNULL, start_new_session=True))
        self.say(f"Started CPU load on {os.cpu_count()} cores for 5 minutes (processes named 'yes').",
                 "warn")

    def fill_disk(self, target=92):
        st = os.statvfs("/")
        used = (st.f_blocks - st.f_bfree) * st.f_frsize
        total = used + st.f_bavail * st.f_frsize
        need = int(total * target / 100 - used)
        if need <= 0:
            self.say(f"The disk is already above {target}%.", "warn")
            return
        TMP_DIR.mkdir(exist_ok=True)
        res = subprocess.run(["fallocate", "-l", str(need), str(TMP_DIR / "fill.bin")],
                             capture_output=True, text=True)
        if res.returncode == 0:
            self.say(f"Wrote tmp_test/fill.bin ({need / 2**30:.1f} GB): disk is now at about {target}%.",
                     "warn")
        else:
            self.say(f"fallocate failed: {res.stderr.strip()}", "bad")

    def stop_loads(self):
        for p in self.loads:
            try:
                os.killpg(p.pid, 15)
            except OSError:
                pass
        self.loads = []
        try:      # also leaks started from an earlier dashboard session
            subprocess.run(["pkill", "-f", f"{LEAKY_APP.name} --peak"], capture_output=True)
        except OSError:
            pass
        fill = TMP_DIR / "fill.bin"
        removed = fill.exists()
        fill.unlink(missing_ok=True)
        self.say("Stopped the test loads" + (" and removed tmp_test/fill.bin." if removed else "."), "ok")


# ====================================================================== frame
# A frame is a list of lines; a line is a list of (text, style) segments.
# Styles: normal, dim, bold, title, ok, warn, bad, info

def bar(pct, thr, width):
    """Usage bar with a marker at the threshold."""
    filled = 0 if pct is None else max(0, min(width, round(pct / 100 * width)))
    cells = [FULL] * filled + [EMPTY] * (width - filled)
    mark = min(width - 1, round(thr / 100 * width))
    cells[mark] = MARK
    return "".join(cells)


def spark(values, width):
    vals = [v for v in values if v is not None][-width:]
    return "".join(SPARK[min(len(SPARK) - 1, int(v / 100 * (len(SPARK) - 1) + 0.5))] for v in vals)


def status_of(s, key):
    thr, now = s.thr[key], s.now.get(key)
    fresh = s.pred is not None and s.pred_age is not None and s.pred_age < FRESH_S
    pred = num(s.pred.get(f"{key}_pred")) if fresh else None
    risk = num(s.pred.get(f"{key}_risk")) if fresh else None
    alert = fresh and s.pred.get(f"{key}_alert") == "1"
    if now is not None and now >= thr:
        return pred, f"HIGH NOW (threshold {thr:.0f}%)", "bad"
    if alert:
        return pred, f"ALERT: {thr:.0f}% within 5 min (risk {risk:.2f})", "bad"
    if pred is not None and pred >= thr - 10:
        return pred, f"WATCH: forecast close to {thr:.0f}%", "warn"
    return pred, "OK", "ok"


def build_frame(s, width, action_rows):
    W = max(60, width)
    f = []
    host, clock = socket.gethostname(), datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    narrow = W < 100
    if s.dry:
        mode = ("DRY-RUN" if narrow else "DRY-RUN: actions are only logged", "warn")
    else:
        mode = ("LIVE ACTIONS" if narrow else "LIVE: actions are performed", "bad")
    left = f" Linux Resource Predictor   {host}   {clock}"
    f.append([(" Linux Resource Predictor ", "title"), (f"  {host}   {clock}", "normal"),
              (" " * max(1, W - len(left) - len(mode[0]) - 3), "normal"), (mode[0], mode[1])])
    f.append([(RULE * (W - 1), "dim")])

    line = [(" Services ", "bold")]
    for name, unit in UNITS:
        st = s.services.get(unit)
        if st is None:
            line.append((f"  {name} ? ", "dim"))
        elif st == "active":
            line.append((f"  {name} {DOT_ON} active", "ok"))
        elif st == "failed":
            line.append((f"  {name} {DOT_ON} failed", "bad"))
        else:
            line.append((f"  {name} {DOT_OFF} {st}", "dim"))
    f.append(line)
    f.append([])

    bw = max(12, min(40, W - 80))
    f.append([(f" {'':<6}{'now':<{bw + 9}}{'in 5 min':>10}   status", "dim")])
    for label, key, _ in RESOURCES:
        now = s.now.get(key)
        pred, text, style = status_of(s, key)
        f.append([(f" {label:<6}", "bold"), (bar(now, s.thr[key], bw), style),
                  (f" {now:5.1f}%" if now is not None else "    n/a", "bold"),
                  (f"   {ARROW} {pred:5.1f}%" if pred is not None else f"   {ARROW}   n/a ", "normal"),
                  (f"   {text}", style)])
    thr_txt = ", ".join(f"{lab} {s.thr[k]:.0f}%" for lab, k, _ in RESOURCES)
    f.append([(f" {'':<6}{MARK} = alert threshold ({thr_txt})", "dim")])
    if s.pred is None:
        f.append([(" Forecast: no prediction yet. Is lrp-cycle.timer running? Press r to run one now.",
                   "warn")])
    elif s.pred_age is None or s.pred_age >= FRESH_S:
        f.append([(f" Forecast: the last one is from {s.pred.get('timestamp', '?')}, outdated. "
                   "Is lrp-cycle.timer running?", "warn")])
    else:
        f.append([(f" Forecast made on data of {s.pred['timestamp'][11:]} ({s.pred_age:.0f} s ago)."
                   f" Live values: {s.now['source']}.", "dim")])
    f.append([])

    sw = max(20, min(60, W - 30))
    f.append([(" Last 30 minutes", "bold"), ("  (one mark per minute, 0 to 100%)", "dim")])
    for label, key, col in RESOURCES:
        vals = [num(r.get(col)) for r in s.history]
        known = [v for v in vals if v is not None]
        rng = f"  min {min(known):5.1f}  max {max(known):5.1f}" if known else "  no data yet"
        f.append([(f" {label:<6}", "bold"), (spark(vals, sw).ljust(sw), "info"), (rng, "dim")])
    f.append([])

    f.append([(" Recent actions", "bold"),
              (f"  ({len(s.actions)} in the log, press l for all)" if s.actions else
               "  none yet", "dim")])
    for a in reversed(s.actions[-action_rows:]) if action_rows > 0 else []:   # newest first
        res_style = {"done": "ok", "failed": "bad", "skipped": "warn"}.get(
            a["result"].split()[0], "info")
        outcome = a["outcome"] if a["outcome"] != "-" else ""
        what = a["action"] if a["target"].rstrip("/") in a["action"] else f"{a['action']} {a['target']}"
        aw = max(16, W - 60)
        f.append([(f" {a['time'][5:16]}  ", "dim"), (f"{a['res']:<4} ", "bold"),
                  (what[:aw].ljust(aw), "normal"),
                  (f" {a['result']:<18}", res_style), (f" {outcome}", "dim")])
    return f


def footer(s, width=100):
    run = "running..." if s.cycle else "run cycle"
    keys = [("r", run), ("d", "dry-run on/off"), ("t", "test loads"), ("s", "services"),
            ("l", "action log"), ("q", "quit")]
    if width < 100:
        keys = [("r", "running" if s.cycle else "cycle"), ("d", "dry-run"), ("t", "tests"),
                ("s", "services"), ("l", "log"), ("q", "quit")]
    line = []
    for k, text in keys:
        line += [(f" {k} ", "title"), (f" {text}  ", "normal")]
    return line


# ====================================================================== curses

STYLES = {}


def init_styles():
    curses.start_color()
    try:
        curses.use_default_colors()
        bg = -1
    except curses.error:
        bg = curses.COLOR_BLACK
    pairs = {"ok": curses.COLOR_GREEN, "warn": curses.COLOR_YELLOW, "bad": curses.COLOR_RED,
             "info": curses.COLOR_CYAN}
    for i, (name, color) in enumerate(pairs.items(), start=1):
        curses.init_pair(i, color, bg)
        STYLES[name] = curses.color_pair(i)
    curses.init_pair(10, curses.COLOR_BLACK, curses.COLOR_CYAN)
    STYLES.update({"normal": curses.A_NORMAL, "dim": curses.A_DIM, "bold": curses.A_BOLD,
                   "title": curses.color_pair(10) | curses.A_BOLD})
    STYLES["bad"] |= curses.A_BOLD


def put(win, y, x, text, style="normal"):
    h, w = win.getmaxyx()
    if y < 0 or y >= h or x >= w - 1:
        return x
    text = text[: w - 1 - x]
    try:
        win.addstr(y, x, text, STYLES.get(style, curses.A_NORMAL))
    except curses.error:
        pass
    return x + len(text)


def draw_line(win, y, segments, x=0):
    for text, style in segments:
        x = put(win, y, x, text, style)


def draw(win, s):
    win.erase()
    h, w = win.getmaxyx()
    if h < 20 or w < 70:
        put(win, 0, 0, f"Make the terminal at least 70 x 20 (now {w} x {h}). Press q to quit.", "warn")
        win.refresh()
        return
    fixed = len(build_frame(s, w, 0))
    frame = build_frame(s, w, h - fixed - 3)
    for y, segments in enumerate(frame[: h - 2]):
        draw_line(win, y, segments)
    put(win, h - 2, 1, s.message, s.message_style)
    draw_line(win, h - 1, footer(s, w))
    win.refresh()


def dialog(win, title, lines, keys):
    """A box in the middle of the screen; returns the key pressed (one of keys)."""
    h, w = win.getmaxyx()
    bw = min(w - 4, max(len(title) + 6, *(len(t) + 4 for t, _ in lines)))
    bh = len(lines) + 4
    y0, x0 = max(0, (h - bh) // 2), max(0, (w - bw) // 2)
    box = curses.newwin(bh, bw, y0, x0)
    box.keypad(True)
    box.erase()
    box.box()
    put(box, 0, 2, f" {title} ", "title")
    for i, (text, style) in enumerate(lines, start=2):
        put(box, i, 2, text, style)
    box.refresh()
    while True:
        ch = box.getch()
        key = chr(ch).lower() if 0 <= ch < 256 else ""
        if ch == 27:
            key = "esc"
        if key in keys:
            del box
            win.touchwin()
            return key


def confirm(win, title, text):
    lines = [(t, "normal") for t in text] + [("", "normal"), ("y  yes      n  no", "bold")]
    return dialog(win, title, lines, {"y", "n", "esc"}) == "y"


def run_in_terminal(win, cmd):
    """Leave curses, run a command that may ask for a password, come back."""
    curses.def_prog_mode()
    curses.endwin()
    print("$ " + " ".join(cmd))
    code = subprocess.call(cmd)
    input(f"\n(exit code {code}) Press Enter to go back to the dashboard...")
    curses.reset_prog_mode()
    win.refresh()
    return code


def test_menu(win, s):
    key = dialog(win, "Test loads", [
        ("Create a real problem and watch the system react:", "normal"), ("", "normal"),
        ("1  memory leak up to about 90% RAM over 6 minutes", "normal"),
        ("2  CPU load on all cores for 5 minutes", "normal"),
        ("3  fill the disk to 92% (one file in tmp_test/)", "normal"),
        ("4  stop all test loads", "normal"), ("", "normal"),
        ("Esc  back", "dim")], {"1", "2", "3", "4", "esc"})
    if key == "1" and confirm(win, "Memory leak", [
            "Starts workloads/leaky_app.py --peak 90 --minutes 6.",
            "The model should warn a few minutes before RAM reaches 85%."]):
        s.start_leak()
    elif key == "2" and confirm(win, "CPU load", [
            f"Starts {os.cpu_count()} 'yes' processes for 5 minutes.",
            "CPU jumps straight to 100%: a sudden problem, handled by renice."]):
        s.start_cpu()
    elif key == "3" and confirm(win, "Fill the disk", [
            "Writes one large file to tmp_test/ until the disk is at 92%.",
            "Remediation should delete it within a minute (when dry-run is off)."]):
        s.fill_disk()
    elif key == "4":
        s.stop_loads()


def services_menu(win, s):
    s.services, s.services_at = service_states(), time.time()
    lines = [(f"{name:<10} {unit:<22} {s.services.get(unit, 'n/a')}", "normal") for name, unit in UNITS]
    loadgen_on = s.services.get("lrp-loadgen.service") == "active"
    cycle_on = s.services.get("lrp-cycle.timer") == "active"
    lines += [("", "normal"),
              (f"1  {'stop' if loadgen_on else 'start'} the random load generator", "normal"),
              (f"2  {'stop' if cycle_on else 'start'} the automatic prediction cycle", "normal"),
              ("3  restart the web app", "normal"), ("", "normal"),
              ("These use sudo: you may be asked for your password.", "dim"), ("Esc  back", "dim")]
    key = dialog(win, "Services", lines, {"1", "2", "3", "esc"})
    if key == "1":
        run_in_terminal(win, ["sudo", "systemctl", "stop" if loadgen_on else "start", "lrp-loadgen"])
    elif key == "2":
        run_in_terminal(win, ["sudo", "systemctl", "stop" if cycle_on else "start", "lrp-cycle.timer"])
    elif key == "3":
        run_in_terminal(win, ["sudo", "systemctl", "restart", "lrp-webapp"])
    s.services_at = 0


def log_view(win, s):
    """Full action log, scrollable; newest at the bottom."""
    lines = tail_lines(ACTIONS, 2000) or ["(the action log is empty)"]
    top = None
    win.timeout(-1)
    while True:
        h, w = win.getmaxyx()
        page = h - 2
        top = max(0, len(lines) - page) if top is None else max(0, min(top, len(lines) - page))
        win.erase()
        put(win, 0, 0, f" Action log: {ACTIONS.relative_to(ROOT)} ({len(lines)} lines) ", "title")
        for i, ln in enumerate(lines[top: top + page], start=1):
            style = "ok" if "| done" in ln else "bad" if "| failed" in ln else \
                    "info" if "dry-run" in ln else "normal"
            put(win, i, 0, ln, style)
        put(win, h - 1, 0, " Up/Down, PgUp/PgDn, Home/End to scroll    q or Esc back ", "title")
        win.refresh()
        ch = win.getch()
        if ch in (ord("q"), ord("Q"), 27):
            break
        top += {curses.KEY_UP: -1, curses.KEY_DOWN: 1, curses.KEY_PPAGE: -page,
                curses.KEY_NPAGE: page, curses.KEY_HOME: -10**9, curses.KEY_END: 10**9}.get(ch, 0)
    win.timeout(250)


def main_loop(win, s):
    curses.curs_set(0)
    init_styles()
    win.keypad(True)
    win.timeout(250)
    last = 0.0
    while True:
        if time.time() - last >= REFRESH_S:
            s.update()
            last = time.time()
        draw(win, s)
        ch = win.getch()
        if ch == -1:
            continue
        key = chr(ch).lower() if 0 <= ch < 256 else ""
        if key == "q":
            break
        if key == "r":
            s.run_cycle()
        elif key == "d":
            if s.dry:
                if confirm(win, "Switch to LIVE actions?", [
                        "Remediation will really renice processes, stop leaking",
                        "processes, restart the web app and delete tmp_test/ files."]):
                    s.set_dry_run(False)
            else:
                s.set_dry_run(True)
        elif key == "t":
            test_menu(win, s)
        elif key == "s":
            services_menu(win, s)
        elif key == "l":
            log_view(win, s)
        last = 0.0                          # refresh right after any key


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--once", action="store_true", help="print one frame as plain text and exit")
    ap.add_argument("--width", type=int, default=100, help="frame width for --once")
    args = ap.parse_args()
    locale.setlocale(locale.LC_ALL, "")
    s = State()
    if args.once:
        time.sleep(0.5)                     # a short CPU sample
        s.update()
        for line in build_frame(s, args.width, 5):
            print("".join(text for text, _ in line).rstrip())
        print("".join(text for text, _ in footer(s, args.width)).rstrip())
        return
    try:
        curses.wrapper(main_loop, s)
    except KeyboardInterrupt:
        pass
    print("Dashboard closed. Test loads you started keep running until they end "
          "(or start the dashboard again and use t, 4).")


if __name__ == "__main__":
    main()
