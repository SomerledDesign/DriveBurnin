#!/usr/bin/env bash
# burnin.sh - thin wrapper around burnin.py (see README.md).
#
#   ./burnin.sh list              show disks and whether they are safe to wipe
#   ./burnin.sh start [--dry-run] validate, confirm, start (then opens the dashboard)
#   ./burnin.sh attach            open the dashboard on the running/last run  (q = detach)
#   ./burnin.sh status            plain-text status (good over a slow SSH link)
#   ./burnin.sh resume            continue after a reboot / crash / abort
#   ./burnin.sh abort             stop all workers (state kept)
#   ./burnin.sh report            (re)write report.txt / .md / .html
#   ./burnin.sh notify-test       send a test alert to every configured backend
#   ./burnin.sh notify-test --event fail    preview a drive-failure alert
#
# Config: $BURNIN_CONF, or burnin.conf next to this script, or --config FILE.
set -euo pipefail
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PY="${PYTHON:-python3}"
command -v "$PY" >/dev/null 2>&1 || { echo "python3 not found (apt install python3)" >&2; exit 127; }

# No argument: re-attach if something is running, else show help.
if [ $# -eq 0 ]; then
    if "$PY" "$DIR/burnin.py" status >/dev/null 2>&1; then exec "$PY" "$DIR/burnin.py" attach; fi
    exec "$PY" "$DIR/burnin.py" --help
fi

# Console tip: keep the VGA screen awake (the dashboard also tries this itself).
if [ "${TERM:-}" = "linux" ] && command -v setterm >/dev/null 2>&1; then
    case "${1:-}" in start|attach|resume) setterm -blank 0 -powersave off 2>/dev/null || true ;; esac
fi

exec "$PY" "$DIR/burnin.py" "$@"
