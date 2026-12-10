# Linux Resource Predictor

A monitoring tool for an Ubuntu server that **predicts CPU, RAM and disk usage 5 minutes ahead** with machine learning and **fixes problems before they happen** with predefined Bash remediation actions. It runs on its own in the background with systemd, and comes with a live terminal dashboard.

Project for CSCI 3274 Linux System Administration, Fall 2026.

The dashboard (`./scripts/lrp.sh`), during a memory leak:

```
 Linux Resource Predictor   server2   2026-12-10 16:08:12          DRY-RUN: actions are only logged
 ────────────────────────────────────────────────────────────────────────────────────────────────
 Services   collector ● active   cycle ● active   webapp ● active   loadgen ● active

       now                                      in 5 min   status
 CPU   ███░░░░░░░░░░░░░░░░░░░░░░░░░░░░░│░░░░   7.1%   →   6.6%   OK
 RAM   ███████████████████████░░░░░░░░░│░░░░  72.3%   →  84.7%   ALERT: 85% within 5 min (risk 0.99)
 Disk  ██████████████░░░░░░░░░░░░░░░░░░░░░│░  36.0%   →  36.0%   OK
```

---

## Contents

1. [How it works](#how-it-works)
2. [Repository layout](#repository-layout)
3. [Setup on the VM](#setup-on-the-vm)
4. [Using it](#using-it)
5. [Configuration](#configuration)
6. [Remediation and safety](#remediation-and-safety)
7. [The data](#the-data)
8. [Models and results](#models-and-results)
9. [Limitations and future work](#limitations-and-future-work)
10. [Troubleshooting](#troubleshooting)

---

## How it works

A closed loop that repeats every minute:

| Step | What happens | Where |
|---|---|---|
| 1. **Collect** | read `/proc` and standard commands, append one row to the metrics file | `scripts/collect_metrics.sh` (timer, at :00) |
| 2. **Predict** | forecast CPU, RAM and disk 5 minutes ahead, and the risk of crossing a threshold | `src/predict.py` |
| 3. **Decide** | act if a resource is already above its threshold, or if a crossing was predicted 2 cycles in a row | `scripts/run_cycle.sh` (timer, at :30) |
| 4. **Act** | renice a CPU hog, stop a leaking process or restart the test web app, clean temporary files | `scripts/remediate.sh` |
| 5. **Verify and log** | wait 30 s, measure again, log prediction, problem, action, before and after | `logs/`, system journal |

```
          every minute, started by systemd timers
 ┌──────────────────────┐  :00  ┌───────────────────┐
 │ collect_metrics.sh   │ ────► │ data/metrics.csv  │
 └──────────────────────┘       └─────────┬─────────┘
                                          │ :30
                               ┌──────────▼─────────────┐
                               │ run_cycle.sh           │
                               │  1 predict.py (ML) ────┼──► logs/predictions.log
                               │  2 decide              │
                               │  3 remediate.sh ───────┼──► logs/actions.log
                               │  4 verify              │    journalctl -t lrp-predictor
                               └────────────────────────┘
      scripts/lrp.sh  (live dashboard: reads all of the above)
```

Python does the machine learning, Bash does the system administration. They talk through plain `KEY=VALUE` lines, so the Bash side never needs to know anything about the models.

---

## Repository layout

```
linux-resource-predictor/
  config/thresholds.conf        alert thresholds and remediation settings
  data/
    metrics.csv                 real measurements, one row per minute (about 63 hours)
    metrics_augmented.csv       the same rows plus labeled injected events (see "The data")
    injected_events.csv         list of the injected events
  logs/
    load_events.log             diary of the load generator
    predictions.log             one row per prediction cycle      (created at run time)
    actions.log                 one line per remediation action   (created at run time)
  models/predictor.joblib       the trained models (created by the notebook, not in git)
  notebooks/train_model.ipynb   training and evaluation, with explanations of every metric
  reports/                      result tables (metrics.md) and charts (figures/)
  scripts/
    collect_metrics.sh          collector
    run_cycle.sh                one cycle: predict, decide, act, verify, log
    remediate.sh                the remediation actions
    lib.sh                      shared helpers of the two scripts above
    lrp.sh                      starts the live dashboard
    install_services.sh         installs the systemd units and the sudo rule
    generate_load.sh            random load events for testing (service lrp-loadgen)
  src/
    predict.py                  loads the models and makes one prediction
    features.py                 features and targets, shared by training and prediction
    augment.py                  creates the augmented dataset
    dashboard.py                the live terminal dashboard
  workloads/
    webapp.py                   small test web app (service lrp-webapp)
    leaky_app.py                memory leak simulator
```

---

## Setup on the VM

Tested setup: Ubuntu in VirtualBox, user `student`, project in `~/projects/linux-resource-predictor`.

**1. Packages and code**

```bash
sudo apt install -y git python3-venv stress-ng apache2-utils curl
git clone git@github.com:asnkunv/linux-resource-predictor.git ~/projects/linux-resource-predictor
cd ~/projects/linux-resource-predictor
```

**2. Python environment**

```bash
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
```

**3. Train the models** (5 to 15 minutes on 2 cores)

```bash
python3 -m nbconvert --to notebook --execute --inplace --ExecutePreprocessor.timeout=-1 notebooks/train_model.ipynb
ls -lh models/          # expected: predictor.joblib, about 9 MB
```

The model file is not in git: it is built on the machine that uses it, so it always matches the installed scikit-learn version. If Jupyter reports `No such kernel named python3`, run `python3 -m ipykernel install --user` and try again.

**4. Install the services and the sudo rule**

```bash
sudo ./scripts/install_services.sh
```

Expected: a list of two timers, `lrp-collector.timer` (next run at :00) and `lrp-cycle.timer` (next run at :30), and the note that `DRY_RUN=1`.

| Unit | When | What |
|---|---|---|
| `lrp-collector.timer` | every minute at :00 | collects one row of metrics |
| `lrp-cycle.timer` | every minute at :30 | runs `run_cycle.sh` as `student` |
| `lrp-webapp.service` | always | the controlled test web app on `127.0.0.1:8080` |
| `lrp-loadgen.service` | always | random load events, for testing |
| `/etc/sudoers.d/lrp-predictor` | | allows `student` exactly one root command: `systemctl restart lrp-webapp` |

Remove everything again with `sudo ./scripts/install_services.sh remove`.

**5. Check it**

```bash
sudo -n systemctl restart lrp-webapp && echo restart-ok    # expected: restart-ok, no password
journalctl -u lrp-cycle -f                                 # one line per minute (Ctrl+C to stop)
./scripts/lrp.sh                                           # the dashboard (q to quit)
```

During the first 15 minutes after a boot the cycle reports `no prediction: insufficient_history`: the features need 15 minutes of data. That is expected.

---

## Using it

### The dashboard

```bash
./scripts/lrp.sh
```

One screen that redraws itself every 2 seconds. Live bars come straight from the kernel, the forecast and status from the latest prediction cycle, and the bottom part shows sparklines of the last 30 minutes and the latest actions. Colors: green OK, yellow WATCH (forecast close to the threshold), red ALERT (crossing predicted) or HIGH NOW.

| Key | Action |
|---|---|
| `r` | run a prediction cycle now |
| `d` | switch dry-run on or off (asks for confirmation before going live) |
| `t` | test loads: memory leak to 90%, CPU load on all cores, fill the disk to 92%, stop all |
| `s` | services: status, start or stop the load generator and the cycle, restart the web app |
| `l` | the full action log, scrollable |
| `q` | quit |

`./scripts/lrp.sh --once` prints a single frame as plain text (for screenshots).

Tip: `echo "alias lrp='$HOME/projects/linux-resource-predictor/scripts/lrp.sh'" >> ~/.bashrc`, then just type `lrp`.

### A live demo

1. Open the dashboard, press `d` and confirm, so actions are really performed.
2. Press `t`, then `1`: a memory leak starts and RAM grows towards 90% over 6 minutes.
3. Watch the RAM line go from OK to WATCH to ALERT a few minutes before 85%, then see the leaking process stopped in "Recent actions", with RAM back to normal.
4. Press `d` again to return to dry-run.

### A demo without the VM: replay

`run_cycle.sh` can replay recorded minutes. It always runs in dry-run and keeps its own state, so it changes nothing:

```bash
bash scripts/run_cycle.sh --replay "2026-11-12 16:03" --until "2026-11-12 16:15" --data data/metrics_augmented.csv
```

```
2026-11-12 16:07:02  CPU   7.1% ->   6.7% (risk 0.000)   RAM  69.1% ->  82.7% (risk 0.942)   DISK 36.0% ->  36.0% (risk 0.000)
    RAM early warning (1 of 2 cycles), waiting for confirmation
2026-11-12 16:08:02  CPU   7.1% ->   6.6% (risk 0.000)   RAM  72.3% ->  84.7% (risk 0.986)   DISK 36.0% ->  36.0% (risk 0.000)
    RAM predicted to reach 85% within 5 min (now 72.3%, forecast 84.7%, risk 0.986)
      -> stop or restart python3 (recorded): dry-run (replay), would restart lrp-webapp if it is the web app, ...
    ...
2026-11-12 16:12:02  ...  RAM  85.8% -> ...
    RAM already at 85.8% (threshold 85%): in cooldown, 6 min left
```

The alert comes at 16:07 and the action at 16:08, four minutes before RAM actually crosses 85% at 16:12. (The final model was trained on this event, so the replay shows how the system works, not how accurate the model is; accuracy is measured in the notebook with cross-validation.)

### The pieces on their own

```bash
python3 src/predict.py                         # one prediction from the newest rows
eval "$(python3 src/predict.py)"; echo "$RAM_PRED $RAM_RISK $RAM_ALERT"
bash scripts/run_cycle.sh                       # one cycle, by hand
bash scripts/remediate.sh disk --dry-run        # what would the disk action do?
tail -f logs/actions.log                        # every action, one line each
journalctl -t lrp-predictor                     # alerts and actions in the system journal
```

`predict.py` prints `KEY=VALUE` lines (`RAM_NOW`, `RAM_PRED`, `RAM_RISK`, `RAM_ALERT`, `RAM_HIGH_NOW`, the same for CPU and DISK, and `STATUS`). Exit code 0 means a prediction was made, 2 means stale data or not enough history, 1 means an error.

A line of `logs/actions.log` (example):

```
time | resource | trigger | action | target | result | detail | before | after | outcome
2026-12-10 16:08:31 | RAM | predicted to reach 85% within 5 min (now 72.3%, forecast 84.7%, risk 0.986) | stop process | python3 (pid 4242, 61.2% RAM) | done | stopped with SIGTERM | before 72.3% | after 31.0% | resolved, below 85%
```

---

## Configuration

Everything is in `config/thresholds.conf`. Bash sources it, Python reads it, and each cycle reads it again, so changes apply from the next minute without restarting anything.

| Setting | Default | Meaning |
|---|---|---|
| `CPU_THRESHOLD`, `RAM_THRESHOLD`, `DISK_THRESHOLD` | 85, 85, 90 | alert levels in percent (the models are trained for these values: retrain after changing them) |
| `DRY_RUN` | 1 | 1: only log what would be done; 0: really do it |
| `CONFIRM_CYCLES` | 2 | a *predicted* problem must appear this many cycles in a row before acting (a problem that is already there is handled at once) |
| `COOLDOWN_MIN` | 10 | minutes before the same resource may be remediated again |
| `VERIFY_WAIT_SEC` | 30 | wait after an action before measuring again |
| `RENICE_TO` | 10 | nice value given to a CPU hog |
| `KILLABLE` | `leaky_app.py stress-ng` | processes that may be stopped when RAM runs out |
| `PROTECTED_NAMES`, `PROTECTED_CMDS` | sshd, bash, VS Code server, the project's own scripts, ... | never touched |

---

## Remediation and safety

| Resource | Action | Details |
|---|---|---|
| CPU | lower the priority of the busiest process (`renice` to 10) | uses `top`'s second sample: current usage, not the lifetime average `ps` shows. Renice does not lower the usage itself, it makes the process give way to everything else |
| RAM | restart `lrp-webapp` if it is the biggest memory user; stop the biggest user if it is on the kill list (SIGTERM, SIGKILL after 5 s); otherwise alert only | an unknown process is never killed automatically |
| Disk | delete the contents of the project's `tmp_test/` folder | nothing outside the project is deleted |

Safeguards:

- **Dry-run by default.** Real actions only after `DRY_RUN=0` (or `d` in the dashboard).
- **Never root.** The cycle runs as `student` and can only touch `student`'s processes. The single root command it may run is restarting the test web app, allowed by a sudo rule that `install_services.sh` checks with `visudo` before installing.
- **Protected processes** (`sshd`, shells, the VS Code server, the project's own scripts) are never touched.
- **Confirmation, cooldown and a lock.** A predicted problem must show up in 2 cycles in a row, the same resource is not touched again for 10 minutes, and `flock` makes sure two cycles never overlap.
- **Everything is logged**: to `logs/actions.log` and to the system journal.
- The cycle service runs with a slightly higher priority (`Nice=-5`) and a lower OOM score than normal, so the monitor keeps working when the machine is overloaded.

---

## The data

**Real measurements.** `collect_metrics.sh` ran for about 63 hours of uptime (November 11 to 14, 2026): 3,784 rows in 8 continuous segments (gaps are times when the VM was off). Meanwhile `generate_load.sh` produced 363 random load events.

**A problem found in the data.** Measuring how long each event lasted showed that four of the eight event types never ran:

| Event | Count | Average duration | |
|---|---|---|---|
| leak, web_traffic, backup, disk_io | 175 | 96 to 466 s | worked |
| cpu_ramp, mem_ramp, mixed, burst | 188 | under 3 s | `stress-ng --cpu` and `--vm` exited at once under systemd |

So the real data never reached the alert thresholds: RAM peaked at 55% (from the real leaks), and only 0.5% of minutes had CPU above 85%.

**Augmentation.** `src/augment.py` adds synthetic load events on top of real quiet periods:

- 45 events: memory leaks, runaway CPU jobs, slowly growing web traffic, sudden CPU spikes and disks filling up.
- Leaks grow at the speed measured from the 51 real leaks (median 2.8 RAM points per minute).
- A quarter of the events sit on top of real activity, because real servers do several things at once.
- Every row that differs from the real measurement is marked `injected=1`; `data/metrics.csv` is never modified.
- Results are also reported on real rows only.

![The augmented dataset](reports/figures/dataset_overview.png)

---

## Models and results

All details, with an explanation of every metric, are in [`notebooks/train_model.ipynb`](notebooks/train_model.ipynb); all tables are in [`reports/metrics.md`](reports/metrics.md).

**Two questions, two models per resource.**

| Question | Type | Chosen models |
|---|---|---|
| What will the value be in 5 minutes? | regression | CPU: gradient boosting, RAM and disk: random forest |
| Will it reach the threshold within the next 5 minutes? | classification | CPU and RAM: random forest, disk: gradient boosting |

Each was chosen against simple baselines ("no change", "the trend continues") and other models (ridge regression, logistic regression). Features (66 per row) are computed from the past only: current values, lags, rolling statistics, slopes, and "minutes until the threshold at the current speed".

**Fair evaluation.** Blocked time-series cross-validation: 5 time blocks, 20 minutes purged around each test block, so every event is predicted by a model that never saw it. Extra augmented copies are used for training only.

**Results** (cross-validated):

| | CPU | RAM | Disk |
|---|---|---|---|
| Forecast error when the value is moving (MAE, points) | 19.3 (baseline 34.0) | 7.8 (baseline 17.3) | 7.3 (baseline 21.3) |
| Forecast R² | 0.30 | 0.73 | 0.85 |
| Alert precision / recall / F1 | 0.35 / 0.36 / 0.35 | 0.59 / 1.00 / 0.74 | 0.55 / 0.93 / 0.69 |
| Threshold crossings warned in advance | 9 of 19 | 7 of 7 | 6 of 6 |
| Median warning time | 4 min | 5 min | 5 min |
| False alarms per day on real data | 11.6 | 0.0 | 0.0 |

![Forecast examples](reports/figures/forecast_examples.png)

**What the results show.**

- **Gradual problems can be predicted.** Every memory leak, every disk fill, all growing web traffic and 5 of 6 runaway CPU jobs were warned about, usually 4 to 5 minutes ahead.
- **Sudden problems cannot.** No model caught the sudden CPU spikes (0 of 5) or the real CPU bursts (0 of 4). The current CPU value says almost nothing about CPU 5 minutes later (correlation 0.02 on real data), so those are handled when they happen.
- **Accuracy is meaningless here**: problems are 1 to 3% of minutes, so "never alert" already scores 97 to 99%. Precision, recall, F1 and the event counts are the meaningful numbers.
- **The simple trend rule is a strong competitor** on RAM and disk, which grow almost in a straight line (F1 0.70 and 0.71). On CPU the classifier is clearly better, with about a quarter of the trend rule's false alarms.

---

## Limitations and future work

- The threshold crossings for RAM and disk come from **injected** events, because the real data never reached the thresholds. There are only 6 to 7 of them, so the scores have wide uncertainty.
- CPU is measured for 1 second per minute, which adds noise.
- About 63 hours of data from one VM.

Next steps: fix `stress-ng` under systemd, measure CPU over the whole minute (store the previous `/proc/stat` reading between runs), collect new real data with real threshold crossings, and run the notebook again; everything is recomputed automatically.

---

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| `no prediction: stale` | the newest metrics row is older than 3 minutes: is the collector running? `systemctl status lrp-collector.timer` |
| `no prediction: insufficient_history` | fewer than 15 minutes of data since boot: wait |
| `STATUS=error ... predictor.joblib` | the model is missing: run the notebook (setup step 3) |
| dashboard says "Forecast: no prediction yet" | the cycle timer is not running: `sudo ./scripts/install_services.sh`, or press `r` |
| web app restart `failed` in the log | the sudo rule is missing or broken: `sudo visudo -cf /etc/sudoers.d/lrp-predictor` |
| errors of the cycle | `journalctl -u lrp-cycle -n 30 --no-pager` |
| scripts fail with `$'\r': command not found` | Windows line endings: the repository forces Linux endings (`.gitattributes`); check out the file again with `git checkout -- <file>` |
