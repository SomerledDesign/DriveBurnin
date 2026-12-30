# drive-burnin - destructive burn-in for new hard drives

One Python 3 script (standard library only) plus a thin `burnin.sh` wrapper. It runs a SMART baseline,
short test, long test, `badblocks -wsv` (write + read-verify), a second long test, and then compares the
SMART counters with the baseline and prints **PASS / FAIL** per drive. All drives run **in parallel**,
each in its own detached background process, and a full-screen console dashboard (made for the 80x25
VGA text console) shows progress. Closing the dashboard or dropping SSH never stops the tests.

More from Somerled Design, including electronics kits, at [shop.somerled.design](https://shop.somerled.design).

> **It erases the drives.** It refuses disks that are mounted, partitioned, carry ZFS/LVM/md signatures,
> are in a zpool or hold the running system, unless you type that drive's serial number (the system disk
> is never allowed). Read "Safety" below once.

<p align="center">
<a href="docs/dashboard-80x25-demo-with-failure.png"><img src="docs/dashboard-80x25-demo-with-failure.png" width="408" alt="drive-burnin dashboard on an 80x25 console with one drive marked FAILED while the other three keep running (simulated run, demo serials)"></a>
</p>

## 1. Install

On the Linux machine that will hold the drives (Debian 12/13 or similar), as root:

```bash
apt update && apt install -y smartmontools e2fsprogs python3 tmux     # tmux is optional (see section 6)
```

Copy the folder over (from the machine that has the tarball):

```bash
scp drive-burnin.tar.gz root@<host>:
ssh root@<host> 'mkdir -p ~/drive-burnin && tar xzf ~/drive-burnin.tar.gz -C ~/drive-burnin --strip-components=1'
```

Then on that machine:

```bash
cd ~/drive-burnin
./burnin.sh list                 # shows every disk and whether it is safe to wipe
```

`burnin.sh list` marks each disk **blank - candidate**, **needs serial confirmation** (and why) or **SYSTEM DISK**.
Your system/boot disk will be the last kind.

## 2. Configure (`burnin.conf`)

The file is commented line by line. The settings you will actually touch:

| Section / key | What it does | Default |
|---|---|---|
| `[drives] drives` | The drives to test: `/dev/disk/by-id/ata-<MODEL>_<serial>` (best), a bare serial, or `/dev/sdX`. Always whole disks. | empty |
| `[drives] auto_detect` / `--auto` | Lists rotating disks matching `auto_model_filter` (a substring of the model name) with no partitions, signatures, mounts or pools. Never picks the boot disk. You still get the final summary prompt. | no |
| `[test] mode` | `full` = 4 patterns (0xaa 0x55 0xff 0x00, 8 sweeps). `quick` = one pattern (`quick_pattern`, 2 sweeps). | full |
| `[test] phases` | Any subset of `baseline, short, long, badblocks, final_long`. Baseline always runs. | all five |
| `[badblocks] block_size / blocks_at_once` | `-b` and `-c`. Keep 4096 for these drives; `-c 16384` uses about 128 MiB RAM per drive. | 4096 / 16384 |
| `[temperature]` | Warn at 50 C. At 60 C either `pause` (SIGSTOP until 55 C, then continue; a self-test is aborted and restarted) or `abort` (FAIL). | 50 / 60 / pause |
| `[criteria]` | Tolerated *increase* vs. baseline for reallocated, pending, offline-uncorrectable, CRC, reported-uncorrect, badblocks errors. `0` = any increase fails, `-1` = ignore. Also max pending at the end and "SMART health must be PASSED". | all 0 |
| `[test] fail_fast` | `yes`: stop a drive at its first failed criterion (saves days, you can RMA early). `no`: run everything, judge at the end. | yes |
| `[paths] log_dir` | Logs, state and reports. | `/var/log/drive-burnin` |
| `[smart] device_type` | e.g. `sat` if the drives sit behind a SAS HBA / RAID card in JBOD mode. | auto |

Minimal change to get going: fill in `drives =` (copy the by-id names from `./burnin.sh list`) and choose `mode`.

## 3. Run it

```bash
cd ~/drive-burnin
./burnin.sh start --dry-run      # prints the plan, estimates and the exact commands; touches nothing
./burnin.sh start                # safety checks -> summary (model, serial, size) -> type YES -> dashboard
```

Other commands (all safe to run from any terminal, also over SSH):

| Command | Meaning |
|---|---|
| `./burnin.sh attach` (or just `./burnin.sh`) | Open the dashboard on the running or most recent run. `q` = detach, tests keep running. |
| `./burnin.sh status` | Plain-text status (no curses), good for a slow SSH link. |
| `./burnin.sh resume` | After a reboot / crash / abort: restart workers for unfinished drives (see "Resume"). |
| `./burnin.sh abort [--serial S]` | Stop the workers (and their badblocks). State is kept; `resume` continues. |
| `./burnin.sh report [--print]` | Rewrite `report.txt/.md/.html`. Written automatically when a drive finishes. |
| `./burnin.sh notify-test` | Send a test alert to every configured backend (see section 4). |
| `./burnin.sh notify-test --event fail` | Preview what a drive-failure alert will look like, and send it. |

To watch the run from another computer (for example over a VPN), SSH in and run `./burnin.sh attach`. `q` detaches
and the tests keep going. A UPS is recommended: a power loss restarts the current badblocks pattern (up to about
40 hours of work) until you `resume`.

Dashboard keys: `q` detach, `l` log of the selected drive (arrows/PgUp/PgDn scroll), `d` detail view (phase times,
SMART baseline vs now), `1`-`9` or arrows select a drive, `r` redraw.

**VGA screen blanking:** the dashboard sends the console "never blank" sequence when it opens. To do it yourself
(on the local console): `setterm -blank 0 -powersave off`. To make it permanent for the session:
`setterm -blank 0 -powersave off </dev/tty1 >/dev/tty1`.

### Reading the dashboard (80x25)

```
 DRIVE BURN-IN  FULL  4 drives  started Tue 12-01 17:49         total ETA 4d19h
 elapsed 3d00h  running 4  pass 0  fail 0                 ends ~Wed 12-09 13:36
 1  2PJ7X9KD      WUH721816ALE6L4   16.0TB  sda                        RUNNING
   base OK  short OK  long OK  bblk 43%  final --     P2/4 0x55 RD 221MB/s  41C
   Phase  [#########-----------------------]  43%  ETA 3d13h
   Total  [###############-----------------]  62%  ETA 4d08h   el 3d00h
   SMART realloc +0  pend +0  offl +0  crc +0  bb 0/0/0  PoH 192h
```

* Line 2: phase chips (`OK`, `FAIL`, running %, `--` = not yet), then `P2/4 0x55 RD` = pattern 2 of 4 (`0x55`), currently
  **R**ea**D**-verifying (`WR` = writing), live MB/s and drive temperature.
* `Phase` bar = the current phase, `Total` bar = the whole run for that drive, each with its ETA; `el` = elapsed.
* `SMART` line = change since the baseline (`+0` is what you want). `bb r/w/c` = badblocks read/write/corruption errors.
* Colours: **green** fine, **yellow** warning (temperature >= warn, or a non-zero counter still inside tolerance),
  **red** a criterion is exceeded / FAILED / STALLED. A `STALLED` drive means its worker process is gone (reboot or crash): run `resume`.
* On screens taller than 25 rows drives get blank lines between them; shorter than 25 rows (or more than 4 drives) it
  switches to a 3-line, then a 1-line layout per drive automatically.
* **ETAs start as a guess** (`assumed_mb_s`) and switch to the measured sweep time once the first full sweep has
  finished. Drives are faster at the outer edge, so the first estimate can be optimistic by 10-20 %.

Screenshots in `docs/`: `dashboard-80x25-demo.png` and `dashboard-80x25-demo-with-failure.png` (synthetic 16 TB mid-run,
made by `tests/make_demo_state.py`), `dashboard-detail-view.png`, `dashboard-log-view.png`, and `live-sim-*.png` (a real simulated run, 4 sparse-file drives). `docs/sample-report-simulated.{txt,md,html}` is a real report
from a simulated run with one PASS and one FAIL.

<p align="center">
<a href="docs/dashboard-80x25-demo.png"><img src="docs/dashboard-80x25-demo.png" width="204" alt="drive-burnin dashboard, four drives mid-run (simulated run, demo serials)"></a>
<a href="docs/dashboard-detail-view.png"><img src="docs/dashboard-detail-view.png" width="204" alt="drive-burnin detail view for one failed drive"></a>
<a href="docs/live-sim-logview.png"><img src="docs/live-sim-logview.png" width="204" alt="drive-burnin log view for one drive from a simulated run"></a>
</p>


## 4. Get alerts on your phone

Alerts are **off by default**. Nothing is sent until you turn them on and run a test. You can enable any number of
backends at once; if one of them is down, the others still go out and the failed send is retried from disk. The
tests themselves never wait on a notification.

### The easiest two options

**ntfy** (no account required):

1. Install the [ntfy](https://ntfy.sh) app on your phone and invent a hard-to-guess topic name (treat it like a password).
2. Subscribe to that topic in the app.
3. In `burnin.conf`, under `[notify]`:

```
enabled = yes
name = Kitchen NAS          # shows up at the start of every message
ntfy = yes
ntfy_url = https://ntfy.sh/your-hard-to-guess-topic
```

4. Run `./burnin.sh notify-test`. You should get a message on the phone within a few seconds.
   If your own ntfy server needs a login, put `ntfy_token = ...` in `notify.secrets` (see below).

**Email:**

1. In `[notify]`, set `enabled = yes`, `email = yes`, `email_from`, `email_to`, `email_smtp_host`,
   `email_smtp_port` (usually 587), `email_smtp_tls = starttls`, and `email_smtp_user`.
2. Copy `notify.secrets.example` to `notify.secrets`, add `smtp_password = ...`, then `chmod 600 notify.secrets`.
3. Run `./burnin.sh notify-test`. If you already have a local mailer, set `email_sendmail = /usr/sbin/sendmail`
   instead of the SMTP fields.

### Other backends

The same `[notify]` section has copy-paste examples for Pushover, Telegram, Discord, Slack-compatible webhooks,
Home Assistant (a webhook trigger, or a notify service with a long-lived token), Uptime Kuma (push monitor),
and a generic JSON webhook. Put tokens and webhook URLs in `notify.secrets` (`chmod 600`), never in `burnin.conf`.
Environment variables such as `BURNIN_NTFY_TOKEN` or `BURNIN_SMTP_PASSWORD` also work and override the file.

`./burnin.sh notify-test --event fail` previews the high-priority "drive failed" wording and sends it, so you can
see exactly what will land on your phone.

### ServerStatus status light (coming soon)

If you run ServerStatus on the same machine, you can optionally let the node's status light show that a burn-in
is underway. Turn it on with `serverstatus = yes` in `[notify]`. It is off by default, and does nothing (a log
line, no error) if ServerStatus is not installed. A public release of ServerStatus is coming soon; this hook
will be ready when it is.

### What you get, and when

| Event | Default | When |
|---|---|---|
| Drive FAIL | on | The moment a drive's verdict is FAIL (high priority) |
| Temperature warn / pause / abort | on | Drive hits the warn or abort temperature |
| Stall | on | A worker dies, or there is no progress for `stall_minutes` (default 30) |
| Worker crash | on | The worker exits with an unexpected error |
| Pattern done | on | A badblocks pattern (write+verify) finished |
| Phase done | off | Each SMART/badblocks phase finished |
| Run finished | on | Every drive has a PASS or FAIL; email attaches `report.txt` |
| Progress digest | on | Daily at `digest_at` (local time), or every `digest_every_h` hours |

Messages are short: the `name` label, hostname, drive serial, the event, and the key numbers (percent, ETA, temperature).

**Uptime Kuma:** create a monitor of type "Push", put the Push URL in `notify.secrets` as `kuma_push_url`, and set
`kuma = yes`. Set the monitor's heartbeat interval to about three times `kuma_heartbeat_minutes` (default 5 minutes)
and retries to 2 or 3. While the run is healthy a heartbeat is pushed on that interval; a failure or stall pushes
"down". If the whole machine dies, Kuma notices because the heartbeats stop.

A small supervisor process is started with the workers, so alerts still go out when nobody has the dashboard open.
Failed sends are written to disk and retried with backoff. Temperature and stall alerts are rate-limited (default:
at most once per 30 minutes per drive).

## 5. Timings (example: a 16 TB, 7200 rpm enterprise drive)

One *sweep* = one pass over the whole disk: a write pass, a read-verify pass, or a SMART long test (a read pass).
At 180-260 MB/s (fast outer tracks, slow inner tracks) a sweep takes **17-25 h** (about 19 h at 230 MB/s).
All four drives run at the same time, so four drives take as long as one. Estimates from `./burnin.sh start --dry-run`:

| Mode | Sweeps | at 260 MB/s | at 230 MB/s | at 200 MB/s | at 180 MB/s |
|---|---|---|---|---|---|
| **full** (4 patterns + 2 long tests) | 10 | 7.1 d | 8.1 d | 9.3 d | 10.3 d |
| full, without the first long test | 9 | 6.4 d | 7.2 d | 8.3 d | 9.3 d |
| **quick** (1 pattern + 2 long tests) | 4 | 2.8 d | 3.2 d | 3.7 d | 4.1 d |
| quick, without the first long test | 3 | 2.1 d | 2.4 d | 2.8 d | 3.1 d |

Plus a few minutes for baseline, short test and the verdict. (The earlier "5-6 days full / about 2 days quick" figures
were optimistic: 8 badblocks sweeps alone are 128 TB of I/O per drive.) To trim time, drop the first `long` phase:
`phases = baseline, short, badblocks, final_long`. Drives that finish earlier simply wait for the others.

## 6. Safety

* Only whole disks are accepted. A partition path is refused.
* **Refused outright** (cannot be overridden): any disk holding `/`, `/boot`, `/boot/efi` (also LVM-on-disk) or part of the
  root ZFS pool.
* **Needs you to type that drive's serial** (otherwise it is skipped): mounted or swap active, has partitions or a
  partition table, any filesystem/RAID/LVM/ZFS signature, member of an imported zpool, LVM PV, used by an md array.
  In a script use `--confirm-serial SERIAL` (repeatable); there is no "confirm all".
* Before anything is written, a summary lists model, serial, size and device for every drive and wants `YES`
  (`--yes` skips only this last prompt).
* A worker re-identifies its drive by serial on every start (letters like `sda` may change after a reboot) and refuses
  if the serial does not match, or the drive has been mounted/pooled meanwhile.
* `--dry-run` prints the plan and the exact commands and writes nothing.
* While a run is active `start` refuses to start another.

## 7. Resume, abort, detaching

* **Detaching:** workers are separate processes started in their own session (`setsid`); the dashboard only reads
  `state.json` files. `q`, closing the terminal, or an SSH drop does not affect the tests. You do not need tmux, but
  running the dashboard inside `tmux` is convenient on a bench: `tmux new -s burn './burnin.sh start'`, detach with `Ctrl-b d`.
* **Remote viewing:** SSH into the machine (for example over a VPN) and run `./burnin.sh attach`. You do not need
  the BMC or a remote console. `q` leaves the tests running.
* **UPS:** a UPS is recommended for unattended runs. A power loss (or a reboot) restarts the current badblocks
  pattern, which can cost up to about 40 hours of work, until you `./burnin.sh resume`.
* **After a reboot / power cut:** the dashboard shows `STALLED`. Run `./burnin.sh resume`. Each drive continues at the
  start of the phase that was interrupted: finished phases and finished badblocks patterns are kept (badblocks runs
  once per pattern, so only the interrupted pattern restarts), a SMART self-test that is still running on the drive is
  re-attached instead of restarted, and the original baseline is kept so deltas stay meaningful.
* Optional auto-resume at boot: a systemd unit with `ExecStart=<install-dir>/burnin.sh resume --no-attach`,
  `After=multi-user.target`, `Type=oneshot` (not installed by default).
* **abort** sends SIGTERM to the workers; their badblocks children are stopped too. Aborted drives are not failed,
  they show `ABORTED` and `resume` continues them. Finished drives (PASSED/FAILED) are never touched by `resume`.

## 8. Verdict and output files

Each run gets `<log_dir>/run-YYYYmmdd-HHMMSS/` (and `<log_dir>/current` points to the newest):

```
run.json                       settings and drive list of this run
report.txt  report.md  report.html   verdict per drive + baseline-vs-final SMART tables
<SERIAL>/state.json            live state read by the dashboard
<SERIAL>/worker.log            timestamped events (phases, polls, warnings)
<SERIAL>/badblocks.log         condensed badblocks progress; badblocks-badlist-<pattern>.txt = bad block numbers
<SERIAL>/smart-baseline.txt    smartctl -x before; smart-final.txt after
<SERIAL>/verdict.json
```

**PASS** = every phase finished, every self-test "Completed without error", badblocks found 0 errors, no counter
(reallocated, pending, offline-uncorrectable, CRC, reported-uncorrect) rose above its tolerance, nothing pending at the end,
SMART health PASSED. **FAIL** = anything else; the report lists every reason, e.g. `Reallocated_Sector_Ct increased by 8 (allowed 0)`.
For recertified drives, also look at `Power_On_Hours` in the baseline table (it shows how used they are), and note that
an existing non-zero reallocated count is *not* a failure by itself - only growth is (raise `max_new_reallocated` if you want to tolerate some, or look at the baseline table yourself).
A FAIL is a reason to return that drive. Re-run with fresh drives, not by ignoring the report.

## 9. Testing (no real disks needed)

```bash
python3 tests/test_burnin.py        # parsers, pass/fail rules, disk-safety logic
python3 tests/test_notify.py        # alert formatting, redaction, rate limits, retry queue, each backend
python3 tests/test_serverstatus.py  # ServerStatus flag hook (temp directory only)
python3 tests/test_notify_e2e.py    # fail / stall / finish alerts in a simulated run (local fake servers only)
python3 tests/scenarios.py          # 12 end-to-end scenarios, about 5 minutes (see below)
tests/live_screenshot.sh docs       # real simulated run in an 80x25 tmux pane -> PNG screenshots
python3 burnin.py --config tests/sim.conf start --simulate --drives a.img,b.img   # try it yourself
```

`--simulate` makes the "drives" ordinary files, replaces smartctl with `tests/fake_smartctl.py` (same output layout as
smartmontools 7.x, with a fault-injection CLI) and runs the real `badblocks` on the files. Scenarios cover: parallel pass,
one-drive failure without affecting the other, badblocks errors, `fail_fast=no`, kill -9 then `resume`, re-attaching to a
running self-test, thermal pause/resume, thermal abort, `abort` then `resume`, a failed self-test, the safety prompts and
`--dry-run`. `tests/ansi2png.py` renders `tmux capture-pane -e -p` output to a VGA-style PNG. Notification tests talk only to local fake HTTP and SMTP servers; they never contact real services.

## 10. Limitations

* Not tested on real hardware or a real Linux VGA console; the curses layout was verified in tmux at 80x25.
* `badblocks` cannot resume inside a pattern; an interrupted pattern restarts (about 40 h of work lost at worst).
* SAS/SCSI drives are supported only loosely (the SMART parsing targets ATA/SATA).
* With drives behind a RAID controller set `[smart] device_type`/`extra_args`; the by-id/serial identification may then differ.
* badblocks' 32-bit block counter limits `block_size` to >= 4096 for 16 TB (checked at start).
* `-c blocks_at_once` memory: about 2 x block_size x blocks_at_once per drive.
* Notifications need `[notify] enabled = yes` and at least one backend; they are off as shipped. Secrets belong in
  `notify.secrets` (`chmod 600`), not in `burnin.conf`. The finish email can attach `report.txt`; the other backends
  get a short text body (and the path of the report).

## License

drive-burnin is free software, licensed under the GNU General Public License, version 3 or
(at your option) any later version (GPL-3.0-or-later). See the LICENSE file.
