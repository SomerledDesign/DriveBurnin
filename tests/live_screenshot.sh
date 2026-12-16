#!/usr/bin/env bash
# Runs a REAL simulated burn-in (4 sparse-file "drives", fake SMART, paced fake badblocks) inside
# an 80x25 tmux pane and captures PNG screenshots of the live dashboard at a few moments.
# usage: tests/live_screenshot.sh [outdir]      (needs tmux + python3-pil)
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
OUT="${1:-$ROOT/docs}"; W="$(mktemp -d /tmp/burnin-live.XXXX)"; mkdir -p "$OUT"
for i in 1 2 3 4; do truncate -s 64M "$W/disk$i.img"; done
export FAKE_SMART_DIR="$W/fake-smart" FAKE_LONG_S=25 FAKE_SHORT_S=3 FAKE_BB_MBPS=3
export BADBLOCKS="python3 $ROOT/tests/fake_badblocks.py"
shot() { tmux capture-pane -t live -e -p > "$W/$1.ansi"; python3 "$ROOT/tests/ansi2png.py" "$W/$1.ansi" "$OUT/$1.png"; }
tmux kill-session -t live 2>/dev/null || true
tmux -f /dev/null new-session -d -x 80 -y 25 -s live \
  "python3 $ROOT/burnin.py --config $ROOT/tests/sim.conf --log-dir $W/logs start --simulate --yes --mode full --drives $W/disk1.img,$W/disk2.img,$W/disk3.img,$W/disk4.img; sleep 5"
sleep 22;  shot live-sim-selftests
sleep 38
python3 "$ROOT/tests/fake_smartctl.py" --fake-set "$W/disk3.img" attrs.realloc=6 attrs.pending=2 >/dev/null
python3 "$ROOT/tests/fake_smartctl.py" --fake-set "$W/disk2.img" attrs.temp=53 >/dev/null
sleep 12;  shot live-sim-badblocks
sleep 60;  shot live-sim-late || true
tmux send-keys -t live 3 l; sleep 2; shot live-sim-logview || true      # 'l' = log of drive 3 (the failed one)
tmux kill-session -t live 2>/dev/null || true
echo "screenshots in $OUT ; logs in $W/logs"
