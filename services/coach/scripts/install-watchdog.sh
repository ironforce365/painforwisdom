#!/usr/bin/env bash
# Install (or update) the coach watchdog as a systemd --user service.
#
# Run from the release folder: by deploy-live.sh after a healthy deploy, or by hand
# as ~/.coach-releases/current/scripts/install-watchdog.sh. The unit runs
# current/watchdog/runner.py. The restart is what moves the watchdog to the new
# release: a running process keeps the old release's code.
#
# Env: COACH_RELEASES_DIR (default ~/.coach-releases), COACH_ENV_FILE (default
# .env.coach in the live checkout), for the checks here only. The installed unit does not
# get them: it names the default release folder, and runner.py the default env file.
set -euo pipefail

UNIT_NAME="painforwisdom-coach-watchdog.service"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
UNIT_SRC="$SCRIPT_DIR/../systemd/$UNIT_NAME"
UNIT_DIR="$HOME/.config/systemd/user"

RUNNER="${COACH_RELEASES_DIR:-$HOME/.coach-releases}/current/watchdog/runner.py"
ENV_FILE="${COACH_ENV_FILE:-${COACH_LIVE_DIR:-$HOME/workspace/painforwisdom-live}/services/coach/.env.coach}"

# Everything is checked before anything is installed.
if [[ ! -f "$RUNNER" ]]; then
    echo "ERROR: $RUNNER not found. Deploy a coach release first." >&2
    exit 1
fi
if [[ ! -f "$ENV_FILE" ]]; then
    echo "ERROR: $ENV_FILE not found (Telegram token for the watchdog's alerts)." >&2
    exit 1
fi
if [[ ! -f "$UNIT_SRC" ]]; then
    echo "ERROR: $UNIT_SRC not found. Run this script from a release folder." >&2
    exit 1
fi

mkdir -p "$UNIT_DIR"
cp "$UNIT_SRC" "$UNIT_DIR/$UNIT_NAME"
systemctl --user daemon-reload
systemctl --user enable "$UNIT_NAME"
systemctl --user restart "$UNIT_NAME"
sleep 2
if ! systemctl --user is-active --quiet "$UNIT_NAME"; then
    echo "ERROR: $UNIT_NAME is not running. See: journalctl --user -u $UNIT_NAME" >&2
    exit 1
fi
echo "Watchdog installed and running. Logs: journalctl --user -u $UNIT_NAME -f"
