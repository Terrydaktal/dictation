#!/usr/bin/env bash
set -euo pipefail

script_path="$(readlink -f -- "${BASH_SOURCE[0]}")"
script_dir="$(cd -- "$(dirname -- "$script_path")" && pwd)"
desktop_dir="$(cd -- "$script_dir/.." && pwd)"
runtime_root="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}/rambler-desktop-dictation"
state_root="${XDG_STATE_HOME:-$HOME/.local/state}/rambler-desktop-dictation"
sock_path="$runtime_root/control.sock"
toggle_lock="$runtime_root/toggle.lock"
log_file="$state_root/dictation.log"

mkdir -p "$runtime_root" "$state_root"
exec 9>"$toggle_lock"
flock -x 9

# shellcheck source=rambler/control.sh
source "$script_dir/control.sh"

start_daemon() {
	local venv_python="$desktop_dir/.venv/bin/python"
	if [[ -x "$venv_python" ]]; then
		nohup env PYTHONPATH="$desktop_dir${PYTHONPATH:+:$PYTHONPATH}" \
			"$venv_python" "$script_dir/stream-daemon.py" \
			</dev/null >>"$log_file" 2>&1 9>&- &
	else
		nohup env PYTHONPATH="$desktop_dir${PYTHONPATH:+:$PYTHONPATH}" \
			UV_CACHE_DIR="${UV_CACHE_DIR:-/data/.cache/uv}" \
			uv run --no-sync --project "$desktop_dir" \
			python "$script_dir/stream-daemon.py" \
			</dev/null >>"$log_file" 2>&1 9>&- &
	fi

	for _ in {1..100}; do
		if rambler_command "$sock_path" status >/dev/null 2>&1; then
			return 0
		fi
		sleep 0.02
	done
	printf '%s - ERROR: Rambler live-streaming daemon did not become ready\n' \
		"$(date '+%Y-%m-%d %H:%M:%S.%3N')" >>"$log_file"
	return 1
}

if [[ "${1:-}" == --cancel ]]; then
	"$desktop_dir/whisper/toggle.sh" --cancel
	# Never start or toggle a daemon when cancelling an idle recording.
	if [[ -S "$sock_path" ]]; then
		case "$(rambler_command "$sock_path" cancel)" in
		cancelled | idle) ;;
		*) exit 1 ;;
		esac
	fi
	exit 0
fi
if (($#)); then
	exit 2
fi

status=0
handoff="$("$desktop_dir/whisper/toggle.sh" --stop-for-rambler)" || status=$?
case "$status" in
0)
	if [[ -n "$handoff" ]]; then
		nohup env UV_CACHE_DIR="${UV_CACHE_DIR:-/data/.cache/uv}" \
			uv run --no-sync --project "$desktop_dir" \
			python "$script_dir/stream-daemon.py" --transcribe-file "$handoff" \
			</dev/null >>"$log_file" 2>&1 9>&- &
	fi
	exit 0
	;;
3) ;; # No active Whisper recording.
*) exit "$status" ;;
esac

if ! rambler_command "$sock_path" toggle >/dev/null; then
	start_daemon
	rambler_command "$sock_path" toggle >/dev/null
fi
